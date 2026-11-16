"""EXPERIMENTAL chat add-on that reuses your Codex (ChatGPT) login.

UNOFFICIAL and off by default. It reads the access token the Codex CLI / app
already stored in ``~/.codex/auth.json`` (or ``$CODEX_HOME/auth.json``) and
calls the same private endpoint Codex uses,
``https://chatgpt.com/backend-api/codex/responses``, with the Responses API
format. OpenAI does not document this endpoint; it can change or stop working
at any time, and whether this use fits your plan's terms is your call.

Design rules:
* read-only: we never refresh, rewrite or copy the Codex credentials (refresh
  tokens rotate, so refreshing here could log Codex itself out). When the
  token is expired or rejected, the user opens Codex or runs ``codex login``.
* tokens are never logged, stored or returned; error texts are scrubbed.
* the model can call the same service-layer operations as the MCP tools,
  except delete. Garmin upload only on explicit request (tool description).

Protocol reference: the open-source llm-openai-via-codex plugin and the
Codex CLI (openai/codex). Enable with ``trailplanner-web --chat``.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx

from . import __version__
from .service import ServiceError, TrailService

log = logging.getLogger(__name__)

CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
DEFAULT_MODEL = "gpt-5.4-mini"
MAX_TOOL_ROUNDS = 6
EXPIRY_SKEW_S = 60
_JWT = re.compile(r"eyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]*|[\w-]{10,}\.[\w-]{20,}\.[\w-]{5,}")

INSTRUCTIONS = """You are the trailplanner assistant: you help a runner plan running loops, mostly in Switzerland.
Use the tools; never invent routes or metrics. Preferences are 0..1 (0.5 = neutral): flatness (1 = flat),
trail_preference (share of unpaved surface wanted), nature_preference (green and quiet surroundings).
When planning, summarise the best 1-3 loops briefly (distance, climb, trail %, green %, quiet %) with their ids.
Only call send_to_garmin when the user explicitly asks to send or upload a route to Garmin.
Answer in the user's language and keep answers short."""


class ChatError(RuntimeError):
    """Problems with the Codex login or backend, with a user-facing message."""


# --------------------------------------------------------------------------- credentials
def codex_auth_path() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"


def _jwt_claims(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:
        return {}


def read_codex_login(path: Path | None = None, *, now: float | None = None) -> tuple[str, str | None, dict[str, Any]]:
    """Return (access_token, account_id, info) from the Codex login, read-only.

    ``info`` holds only non-secret facts (plan type, expiry) for diagnostics.
    """
    path = path or codex_auth_path()
    if not path.is_file():
        raise ChatError(f"No Codex login found at {path}. Install Codex (npm i -g @openai/codex) "
                        "and run `codex login` (choose 'Sign in with ChatGPT').")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ChatError(f"Could not read {path}: {type(exc).__name__}") from exc
    if data.get("auth_mode") not in (None, "chatgpt") or not data.get("tokens"):
        raise ChatError("Codex is logged in with an API key, not with ChatGPT. Run `codex login` and choose "
                        "'Sign in with ChatGPT' (or use an OpenAI API key integration instead).")
    tokens = data["tokens"]
    token = tokens.get("access_token")
    if not token:
        raise ChatError("The Codex login has no access token. Run `codex login`.")
    claims = _jwt_claims(token)
    auth = claims.get("https://api.openai.com/auth") or {}
    account_id = tokens.get("account_id") or auth.get("chatgpt_account_id")
    exp = claims.get("exp")
    now = time.time() if now is None else now
    info = {"plan_type": auth.get("chatgpt_plan_type"), "expires_in_h": round((exp - now) / 3600, 1) if exp else None,
            "has_account_id": bool(account_id)}
    if exp and exp - EXPIRY_SKEW_S < now:
        raise ChatError("The Codex login has expired. Open Codex (or run any `codex` command) so it refreshes "
                        "its token, then try again. trailplanner never refreshes the token itself.")
    return token, account_id, info


# --------------------------------------------------------------------------- tools
def _prop(type_: str, description: str, **extra: Any) -> dict[str, Any]:
    return {"type": type_, "description": description, **extra}


TOOLS: list[dict[str, Any]] = [
    {"type": "function", "name": "plan_loop", "strict": False,
     "description": "Plan running loops starting and ending at a place; returns ranked candidates (saved to the library).",
     "parameters": {"type": "object", "required": ["start", "distance_km"], "properties": {
         "start": _prop("string", 'Address/place ("Uster Bahnhof") or "lat,lon"'),
         "distance_km": _prop("number", "Target length in km", minimum=1, maximum=100),
         "flatness": _prop("number", "1 = flat, 0 = hilly", minimum=0, maximum=1),
         "trail_preference": _prop("number", "target unpaved share", minimum=0, maximum=1),
         "nature_preference": _prop("number", "weight of green/quiet", minimum=0, maximum=1),
         "candidates": _prop("integer", "1-5 alternatives", minimum=1, maximum=5),
         "avoid_repeats": _prop("boolean", "prefer loops unlike known routes"),
         "region": _prop("string", "optional label, e.g. holidays")}}},
    {"type": "function", "name": "list_routes", "strict": False,
     "description": "Search the route library (newest first).",
     "parameters": {"type": "object", "properties": {
         "query": _prop("string", "text in name/start/tags/region"),
         "status": _prop("string", "favorite | one-off | unmarked", enum=["favorite", "one-off", "unmarked"]),
         "tag": _prop("string", "tag"), "region": _prop("string", "region text"),
         "near": _prop("string", 'address or "lat,lon"'), "limit": _prop("integer", "max rows", minimum=1, maximum=20)}}},
    {"type": "function", "name": "get_route", "strict": False,
     "description": "Details of one route by id.",
     "parameters": {"type": "object", "required": ["route_id"], "properties": {"route_id": _prop("string", "id")}}},
    {"type": "function", "name": "update_route", "strict": False,
     "description": "Mark (favorite/one-off/unmarked), rename, tag or set the region of a route.",
     "parameters": {"type": "object", "required": ["route_id"], "properties": {
         "route_id": _prop("string", "id"),
         "status": _prop("string", "new status", enum=["favorite", "one-off", "unmarked"]),
         "name": _prop("string", "new name"), "tags": {"type": "array", "items": {"type": "string"}},
         "region": _prop("string", "region label")}}},
    {"type": "function", "name": "export_route", "strict": False,
     "description": "Write GPX and/or FIT course files to the local output folder.",
     "parameters": {"type": "object", "required": ["route_id"], "properties": {
         "route_id": _prop("string", "id"), "format": _prop("string", "gpx | fit | both", enum=["gpx", "fit", "both"])}}},
    {"type": "function", "name": "send_to_garmin", "strict": False,
     "description": "Create the route as a course in the user's Garmin Connect account. "
                    "ONLY when the user explicitly asks to send/upload to Garmin.",
     "parameters": {"type": "object", "required": ["route_id"], "properties": {"route_id": _prop("string", "id")}}},
]


def _compact(summary: dict[str, Any]) -> dict[str, Any]:
    keep = ("distance_km", "ascent_m", "trail_pct", "green_pct", "quiet_pct", "repeat_pct", "distance_error_pct")
    return {"id": summary["id"], "name": summary["name"], "status": summary.get("status"),
            "score": summary.get("score"), **{k: summary["metrics"].get(k) for k in keep if k in summary["metrics"]},
            **({"region": summary["region"]} if summary.get("region") else {}),
            **({"tags": summary["tags"]} if summary.get("tags") else {}),
            **({"on_garmin": True} if summary.get("garmin") else {})}


def tool_handlers(service: TrailService) -> dict[str, Callable[..., Any]]:
    def plan_loop(**a: Any) -> Any:
        r = service.plan(a.pop("start"), float(a.pop("distance_km")), **a)
        return {"start": r["start"], "routes": [_compact(s) for s in r["routes"]], "notes": r["notes"]}

    def export_route(route_id: str, format: str = "both") -> Any:
        return {"files": [str(p) for p in service.export(route_id, format)]}

    def send_to_garmin(route_id: str) -> Any:
        r = service.send_to_garmin(route_id)
        return {k: r.get(k) for k in ("ok", "already_synced", "url", "name", "message")}

    return {
        "plan_loop": plan_loop,
        "list_routes": lambda **a: [_compact(s) for s in service.search(
            text=a.get("query"), status=a.get("status"), tag=a.get("tag"), region=a.get("region"),
            near=a.get("near"), limit=int(a.get("limit", 10)))],
        "get_route": lambda route_id: _compact(service.get(route_id)),
        "update_route": lambda route_id, **a: _compact(service.update(route_id, **a)),
        "export_route": export_route,
        "send_to_garmin": send_to_garmin,
    }


# --------------------------------------------------------------------------- backend
def iter_sse(lines: Iterator[str]) -> Iterator[dict[str, Any]]:
    """Parse Server-Sent Events: yield the JSON of each ``data:`` payload."""
    buf: list[str] = []
    for line in lines:
        if line.startswith("data:"):
            buf.append(line[5:].strip())
        elif not line.strip() and buf:
            payload = "\n".join(buf)
            buf = []
            if payload and payload != "[DONE]":
                try:
                    yield json.loads(payload)
                except ValueError:
                    continue
    if buf and buf[0] not in ("", "[DONE]"):
        try:
            yield json.loads("\n".join(buf))
        except ValueError:
            pass


class CodexChat:
    def __init__(self, service: TrailService, *, http: httpx.Client | None = None, model: str | None = None,
                 auth_path: Path | None = None):
        self.service = service
        self.model = model or os.environ.get("TRAILPLANNER_CHAT_MODEL") or DEFAULT_MODEL
        self.auth_path = auth_path
        self._http = http or httpx.Client(timeout=httpx.Timeout(120, connect=15))
        self.handlers = tool_handlers(service)

    def _headers(self) -> dict[str, str]:
        token, account_id, _ = read_codex_login(self.auth_path)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "originator": "trailplanner",
            "User-Agent": f"trailplanner/{__version__}",
        }
        if account_id:
            headers["ChatGPT-Account-ID"] = account_id
        return headers

    def _scrub(self, text: str) -> str:
        """Remove the token, the account id and anything JWT-shaped from error texts."""
        try:
            token, account_id, _ = read_codex_login(self.auth_path)
        except ChatError:
            token = account_id = None
        for secret in (token, account_id):
            if secret:
                text = text.replace(secret, "***")
        return _JWT.sub("***", text)[:500]

    def _call(self, input_items: list[dict[str, Any]]) -> dict[str, Any]:
        body = {
            "model": self.model,
            "instructions": INSTRUCTIONS,
            "input": input_items,
            "tools": TOOLS,
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "store": False,  # required by the Codex backend
            "stream": True,  # required by the Codex backend
        }
        text: list[str] = []
        calls: list[dict[str, Any]] = []
        usage = None
        with self._http.stream("POST", f"{CODEX_BASE_URL}/responses", json=body, headers=self._headers()) as resp:
            if resp.status_code in (401, 403):
                resp.read()
                raise ChatError(f"Codex backend rejected the login (HTTP {resp.status_code}). Open Codex or run "
                                "`codex login`, then retry. For ChatGPT Business/Enterprise workspaces an admin "
                                f"may have to allow Codex. Details: {self._scrub(resp.text)}")
            if resp.status_code >= 400:
                resp.read()
                raise ChatError(f"Codex backend error HTTP {resp.status_code}: {self._scrub(resp.text)}")
            for event in iter_sse(resp.iter_lines()):
                kind = event.get("type", "")
                if kind == "response.output_text.delta":
                    text.append(event.get("delta", ""))
                elif kind == "response.output_item.done":
                    item = event.get("item") or {}
                    if item.get("type") == "function_call":
                        calls.append(item)
                elif kind == "response.completed":
                    usage = (event.get("response") or {}).get("usage")
                elif kind in ("response.failed", "error", "response.error"):
                    err = event.get("response", {}).get("error") or event.get("error") or event
                    raise ChatError(f"Codex backend reported an error: {self._scrub(json.dumps(err))}")
        return {"text": "".join(text), "calls": calls, "usage": usage}

    def _run_tool(self, call: dict[str, Any]) -> tuple[str, bool]:
        name = call.get("name", "")
        try:
            args = json.loads(call.get("arguments") or "{}")
        except ValueError:
            return json.dumps({"error": "arguments were not valid JSON"}), False
        handler = self.handlers.get(name)
        if handler is None:
            return json.dumps({"error": f"unknown tool {name}"}), False
        try:
            return json.dumps(handler(**args), ensure_ascii=False, default=str), True
        except (ServiceError, TypeError, ValueError) as exc:
            return json.dumps({"error": str(exc)}), False

    def run(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        """One chat turn. ``messages`` is [{role: user|assistant, content: str}, ...]."""
        items: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role")
            if role in ("user", "assistant") and isinstance(m.get("content"), str):
                items.append({"role": role, "content": m["content"]})
        if not items or items[-1]["role"] != "user":
            raise ServiceError("messages must end with a user message")
        trace = []
        usage = None
        for _ in range(MAX_TOOL_ROUNDS):
            result = self._call(items)
            usage = result["usage"] or usage
            if not result["calls"]:
                return {"reply": result["text"], "tool_calls": trace, "model": self.model, "usage": usage}
            for call in result["calls"]:
                output, ok = self._run_tool(call)
                trace.append({"name": call.get("name"), "arguments": call.get("arguments"), "ok": ok})
                # store=false: the backend keeps no state, so we resend the call and its result.
                items.append({"type": "function_call", "call_id": call.get("call_id"), "name": call.get("name"),
                              "arguments": call.get("arguments") or "{}"})
                items.append({"type": "function_call_output", "call_id": call.get("call_id"), "output": output})
        return {"reply": "Stopped after too many tool calls.", "tool_calls": trace, "model": self.model,
                "usage": usage}

    def list_models(self) -> list[str]:
        resp = self._http.get(f"{CODEX_BASE_URL}/models", params={"client_version": "1.0.0"}, headers=self._headers())
        if resp.status_code >= 400:
            raise ChatError(f"Model list failed HTTP {resp.status_code}: {self._scrub(resp.text)}")
        data = resp.json()
        models = data.get("models") or data.get("data") or []
        return [m.get("slug") or m.get("id") for m in models if isinstance(m, dict)]


def diagnose(auth_path: Path | None = None) -> dict[str, Any]:
    """Non-secret status of the Codex login, for the README/health checks."""
    try:
        _, _, info = read_codex_login(auth_path)
        return {"ok": True, **info, "auth_file": str(auth_path or codex_auth_path())}
    except ChatError as exc:
        return {"ok": False, "error": str(exc), "auth_file": str(auth_path or codex_auth_path())}
