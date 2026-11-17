# Putting trailplanner on a VPS

Context for whoever does the deployment (a person or a coding agent). Nothing here has
been run on a server yet: it is the plan, plus what the code already provides.

## What is being deployed

- One Python process: `trailplanner-web` (FastAPI + uvicorn). It serves the web app at `/`
  and the JSON API under `/api`. No database server, no build step, no Node.
- State lives in files under `TRAILPLANNER_HOME` (the repo folder by default):
  - `.env`: ORS key, password, allowed hosts, optionally Garmin credentials
  - `data/library.sqlite3`: the route library (back this up)
  - `data/nature`, `data/trails`, `data/pois`, `data/roads`: offline OpenStreetMap indexes,
    rebuilt from Geofabrik extracts with `scripts/build_*_index.py` (not backed up)
  - `.garmin_tokens/`: Garmin Connect login tokens (secret)
  - `output/`: exported GPX/FIT files and caches (disposable)
- Outbound connections: api.heigit.org (OpenRouteService routing and search), Overpass (map layers
  outside indexed regions), Garmin Connect (course upload). The browser additionally
  loads map tiles (OpenFreeMap, swisstopo), MapLibre from unpkg, Google Fonts, Wikipedia.

## Target setup

```
Internet --443--> Caddy (TLS, HTTP/2) --127.0.0.1:8000--> trailplanner-web (user "trailplanner")
```

1. **Server**: any small Linux VPS (1 vCPU, 1-2 GB RAM is enough to run; building the
   indexes for a country needs 2-8 GB, so build them on the PC and copy the `.sqlite3`
   files over). Python 3.11+.
2. **User and code**: create a system user `trailplanner` without sudo and without a login
   shell. Clone the repo to `/opt/trailplanner`, create a venv, `pip install -e ".[garmin]"`.
3. **Configuration** in `/opt/trailplanner/.env` (mode `600`, owned by `trailplanner`):
   ```
   ORS_API_KEY=...
   TRAILPLANNER_PASSWORD=<16+ random characters, from a password manager>
   TRAILPLANNER_ALLOWED_HOSTS=run.example.org
   ```
   Sign-in user name is `trailplanner` (change with `TRAILPLANNER_USER`).
4. **Garmin**: do not put the Garmin password on the server. Log in once on the PC (any
   "Send to Garmin" does it), then copy `.garmin_tokens/` to the server (mode `700`).
   When the tokens expire, repeat. Leave `GARMIN_EMAIL` / `GARMIN_PASSWORD` unset there.
5. **Service**: `deploy/trailplanner.service`, a systemd unit running
   `/opt/trailplanner/.venv/bin/trailplanner-web --host 127.0.0.1 --port 8000 --proxy-headers`
   with `User=trailplanner`, `Restart=on-failure` and the hardening options
   `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=strict`,
   `ReadWritePaths=/opt/trailplanner/data /opt/trailplanner/output /opt/trailplanner/.garmin_tokens`,
   `ProtectHome=true`.
6. **Caddy** (`/etc/caddy/Caddyfile`), which gets and renews the certificate by itself:
   ```
   run.example.org {
       encode zstd gzip
       header Strict-Transport-Security "max-age=31536000"
       reverse_proxy 127.0.0.1:8000
   }
   ```
7. **Firewall**: allow 22 (or the SSH port), 80 and 443; nothing else. Port 8000 must not
   be reachable from outside (the app listens on 127.0.0.1 only).
8. **Data**: copy `data/library.sqlite3` and the index files from the PC with `rsync`.
9. **Check**: `https://run.example.org/api/health/live` answers `{"ok": true}` without a
   password; everything else asks for one; `curl -H "Host: evil.example" ...` gets 400.
10. **Updates**: automatic, see `deploy/README.md` (the server pulls each new commit on
    `main`, runs the tests, restarts and rolls back if anything fails). By hand:
    `git pull && pip install -e ".[garmin]" && systemctl restart trailplanner`.
    **Backup**: a nightly copy of `data/library.sqlite3` off the server.

Do not use `--chat` on the server (it reads a personal ChatGPT login from the home
folder; the app refuses it on a public address anyway). The ChatGPT connector route is
the MCP server (`trailplanner-mcp --http`), a separate step with its own authentication.

## Security: what the code does today

| Risk | Protection in the code |
|---|---|
| Strangers using the app (ORS quota, Garmin uploads, route library) | `TRAILPLANNER_PASSWORD` turns on HTTP Basic sign-in for every page and API call; compared in constant time; 10 wrong attempts lock that address out for 5 minutes. The app refuses to listen on a public address without a password (unless `--no-password`). |
| DNS rebinding and wrong Host headers | Requests must name a host from `TRAILPLANNER_ALLOWED_HOSTS` (default: this computer only). |
| Cross-site request forgery (another site planning routes or uploading with your session) | State-changing requests with a foreign `Origin` or `Sec-Fetch-Site: cross-site` are refused. |
| Injected scripts, clickjacking, MIME sniffing, referrer leaks | Content-Security-Policy (scripts only from the app and the pinned MapLibre build), `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`. MapLibre is loaded with Subresource Integrity hashes. Text from OpenStreetMap, Wikipedia and the geocoder is escaped before it reaches the page; links must be `https`. |
| Oversized or malformed input | Length limits on every text field and list; coordinates, sport, layer names and numeric ranges are validated; SQL is parameterised; the Overpass queries are built from numbers only. |
| Leaking details through errors | Unexpected errors return a generic JSON message; details go to the server log. Garmin credentials and chat tokens are scrubbed from messages. |
| Secrets in git | `.env`, `.garmin_tokens/`, `data/` and `output/` are gitignored. |

## Security: what still needs thought before going public

1. **HTTPS is mandatory.** Basic sign-in sends the password with every request; without
   TLS it is readable on the network. Caddy provides it; never expose port 8000.
2. **One shared password, no accounts.** Fine for one person. For several users it needs
   real accounts, per-user libraries and per-user Garmin logins: a redesign, not a setting.
3. **The lockout is per IP and in memory.** It resets on restart and does not stop a
   distributed guess. Use a long random password; consider `fail2ban` on Caddy's log or a
   rate limit in Caddy.
4. **No rate limit on planning.** A signed-in client can spend the ORS day quota (2000
   routes). With one user that is acceptable; otherwise add a limit per session.
5. **Garmin tokens on the server** allow full access to the Garmin Connect account until
   they expire. Keep the folder at mode `700`, never in backups that leave the server
   unencrypted, and revoke by changing the Garmin password if the server is compromised.
6. **The ORS key** in `.env` is a free-tier key; if it leaks, regenerate it in the ORS
   dashboard.
7. **Third-party scripts and tiles.** The page loads MapLibre from unpkg (integrity
   checked), fonts from Google, tiles from OpenFreeMap and swisstopo, and it calls
   Wikipedia from the browser. Those services see the visitor's IP address and the map
   area being viewed. To avoid that, vendor MapLibre and the font into `static/`.
8. **Location privacy.** The library holds start points (often a home address) and the
   routes someone runs. Treat `data/library.sqlite3` and its backups as personal data.
9. **Dependencies.** `pyproject.toml` gives minimum versions only. For a server, pin
   exact versions (`pip freeze > requirements.lock`) and update on purpose; run
   `pip-audit` now and then. The Garmin library is unofficial and changes often.
10. **`/docs` and `/openapi.json`** (the interactive API pages) are behind the password
    but have no Content-Security-Policy. Disable them in `create_app` if they are not wanted.
11. **Server basics**: SSH keys only, no root login, automatic security updates
    (`unattended-upgrades`), the firewall above, and logs that are rotated.
12. **The MCP endpoint for ChatGPT** (`trailplanner-mcp --http`) has no authentication
    of its own today. Do not expose it until it has (OAuth or at least a secret path
    behind Caddy with its own credentials).
