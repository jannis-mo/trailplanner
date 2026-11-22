"""Security middleware for the web app.

The app was written for one person on their own machine. These guards make that
assumption explicit and let it be put on a server behind HTTPS:

* **Host check**: requests must name a host we expect. Stops DNS-rebinding, where a web
  page makes the browser talk to ``127.0.0.1:8000`` under the attacker's domain name.
* **Origin check**: state-changing requests from a browser must come from the app's own
  pages. Stops cross-site request forgery (another site planning routes or uploading to
  Garmin with your session).
* **Password** (optional, ``TRAILPLANNER_PASSWORD``): HTTP Basic auth, compared in
  constant time, with a lockout after repeated failures. Only safe over HTTPS.
* **Headers**: Content-Security-Policy, no sniffing, no framing, no referrer leaks.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = logging.getLogger(__name__)

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1", "testserver")
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
MAX_FAILURES, FAILURE_WINDOW_S = 10, 300
MAX_TRACKED_CLIENTS = 2048
DEFAULT_PORTS = {"http": 80, "https": 443}

# Everything the page loads: its own files, the pinned MapLibre build, Google Fonts,
# map tiles (several hosts, some chosen by the style), Wikipedia summaries and pictures.
CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' https://unpkg.com",
    "style-src 'self' 'unsafe-inline' https://unpkg.com https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data: blob: https:",
    "connect-src 'self' https:",
    "worker-src 'self' blob:",
    "child-src blob:",
    "object-src 'none'",
    "base-uri 'none'",
    "frame-ancestors 'none'",
    "form-action 'self'",
])
HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(self), camera=(), microphone=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}
DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")  # Swagger UI loads its own scripts: no CSP there


def is_loopback(host: str) -> bool:
    host = host.strip("[]")
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _hostname(value: str) -> str:
    """Host without the port, lower-case: "Example.org:8000" -> "example.org", "[::1]:8000" -> "::1"."""
    value = value.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


class Guard:
    """One ASGI middleware for all checks, so they run in a fixed order."""

    def __init__(self, app: ASGIApp, *, allowed_hosts: Iterable[str] | None = None, password: str | None = None,
                 user: str = "trailplanner"):
        self.app = app
        # None = any host (LAN use by IP address); a list = exactly those names
        self.allowed_hosts = None if allowed_hosts is None else {_hostname(h) for h in allowed_hosts}
        self.password = password or None
        self.user = user
        self._failures: OrderedDict[str, deque[float]] = OrderedDict()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host = _hostname(headers.get("host", ""))
        if self.allowed_hosts is not None and host not in self.allowed_hosts:
            await self._deny(scope, receive, send, 400, "Unknown host. Add it to TRAILPLANNER_ALLOWED_HOSTS.")
            return
        if scope["method"] in UNSAFE_METHODS and not self._same_origin(headers, scope.get("scheme", "http")):
            await self._deny(scope, receive, send, 403, "Cross-site request refused.")
            return
        if self.password and scope["path"] != "/api/health/live":
            client = (scope.get("client") or ("?", 0))[0]
            if self._locked_out(client):
                await self._deny(scope, receive, send, 429, "Too many failed sign-ins. Try again in a few minutes.")
                return
            if not self._authorised(headers):
                if headers.get("authorization"):
                    self._record_failure(client)
                response = PlainTextResponse("Sign in to use trailplanner.", status_code=401, headers={
                    "WWW-Authenticate": 'Basic realm="trailplanner", charset="UTF-8"', **HEADERS})
                await response(scope, receive, send)
                return
            self._failures.pop(client, None)

        docs = scope["path"].startswith(DOCS_PATHS)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw = message.setdefault("headers", [])
                present = {k.lower() for k, _ in raw}
                for name, value in HEADERS.items():
                    if docs and name == "Content-Security-Policy":
                        continue
                    if name.lower().encode() not in present:
                        raw.append((name.lower().encode(), value.encode()))
            await send(message)

        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _same_origin(headers: Headers, scheme: str) -> bool:
        """Browsers send Origin on cross-site and on same-site unsafe requests. No Origin and no
        Sec-Fetch-Site means a script or the MCP server, not a browser being tricked."""
        if headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
            return False
        origin = headers.get("origin")
        if origin is None:
            return True
        try:
            source = urlsplit(origin)
            target = urlsplit(f"{scheme}://{headers.get('host', '')}")
            if any(part.path or part.query or part.fragment or part.username is not None
                   for part in (source, target)):
                return False
            default_port = DEFAULT_PORTS.get(scheme)
            return bool(default_port and source.scheme == scheme and source.hostname
                        and source.hostname == target.hostname
                        and (source.port if source.port is not None else default_port)
                        == (target.port if target.port is not None else default_port))
        except ValueError:
            return False

    def _authorised(self, headers: Headers) -> bool:
        scheme, _, token = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "basic" or not token:
            return False
        try:
            user, _, password = base64.b64decode(token, validate=True).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return False
        # compare both, always, in constant time
        ok_user = hmac.compare_digest(user.encode(), self.user.encode())
        ok_pass = hmac.compare_digest(password.encode(), (self.password or "").encode())
        return ok_user and ok_pass

    def _locked_out(self, client: str) -> bool:
        recent = self._failures.get(client)
        if recent is None:
            return False
        cutoff = time.monotonic() - FAILURE_WINDOW_S
        while recent and recent[0] < cutoff:
            recent.popleft()
        if not recent:
            del self._failures[client]
        return len(recent) >= MAX_FAILURES

    def _record_failure(self, client: str) -> None:
        now = time.monotonic()
        while self._failures:
            oldest = next(iter(self._failures.values()))
            if oldest[-1] >= now - FAILURE_WINDOW_S:
                break
            self._failures.popitem(last=False)
        failures = self._failures.setdefault(client, deque(maxlen=MAX_FAILURES))
        failures.append(now)
        self._failures.move_to_end(client)
        if len(self._failures) > MAX_TRACKED_CLIENTS:
            self._failures.popitem(last=False)
        if len(failures) == MAX_FAILURES:
            log.warning("Temporarily locked out failed sign-ins from %s", client)

    @staticmethod
    async def _deny(scope: Scope, receive: Receive, send: Send, status: int, text: str) -> None:
        await PlainTextResponse(text, status_code=status, headers=HEADERS)(scope, receive, send)
