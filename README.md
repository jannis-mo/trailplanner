# trailplanner

Plan running **loops** from a start point and a target distance, ranked by what
you like to run: flat or hilly, trail or asphalt, green and quiet or don't care.
Routes come from OpenStreetMap via [OpenRouteService](https://openrouteservice.org)
and are exported as **GPX** and **Garmin FIT course** files, with optional
automatic upload to Garmin Connect.

It ships as an **MCP server**, so you plan by chatting with Claude Desktop (or
another MCP client):

> "Plan me a 12 km loop from Uster Bahnhof, mostly trails, not too hilly, and send the best one to my Garmin."

Built with Switzerland in mind but works wherever OSM data is good.

## How it works

1. `plan_loop` geocodes the start (or takes `lat,lon`) and asks ORS for 1–5
   round trips (`foot-hiking` profile, `options.round_trip` with different
   seeds and point counts). ORS treats the length as a hint, so a loop that
   misses the target by more than ±5 % is re-requested with the length scaled
   by target/actual, at most twice per candidate; the closest one is kept.
   With `nature_preference` ≥ 0.7 the planner adds two candidates (max 5)
   and uses rounder loops, so the nature score has more to choose from.
2. Each candidate is scored 0–100 from weighted criteria:
   | criterion | measured from | preference |
   |-----------|---------------|------------|
   | elevation | ascent per km vs. your flat/hilly target | `flatness` (1 = flat, 0 = hills) |
   | surface   | share unpaved / path / track (ORS `surface` + `waytype`) | `trail_preference` = target trail share |
   | nature    | share near green and share away from busy roads, from OpenStreetMap (see below) | `nature_preference` = weight |
   | distance  | error vs. target distance | always on |

   **Nature data.** The public ORS API offers neither green/noise data nor
   green/quiet routing weightings (both are rejected with HTTP 400), so
   trailplanner measures nature itself from OpenStreetMap via the
   [Overpass API](https://wiki.openstreetmap.org/wiki/Overpass_API):
   - one bbox query per `plan_loop` call, covering all candidates: woods/forest,
     parks, meadows/grass, nature reserves, water (lakes, rivers, streams), and
     motorway/trunk/primary/secondary roads (tunnels excluded)
   - `green %` = share of the route within 30 m of green or water;
     `quiet %` = share more than 100 m from those busy roads (computed with shapely)
   - responses are cached for 30 days in `output/cache/overpass/`, so replanning
     in the same area doesn't query again
   - if Overpass is slow or down (45 s budget over two public instances),
     nature is left out of the score and the tool output says so

   The public Overpass instances are run by volunteers and are sometimes at capacity
   (HTTP 502/504 or timeouts). Please keep usage light: no
   scripted bulk planning. Running your own ORS with green/noise graphs? Set
   `ORS_GREEN_QUIET=1` to use ORS's own data and weightings instead.
3. Results are compact text such as
   `1. [a3f9c1] 10.3 km, +180 m, 62% trail, 71% green, 80% quiet, score 84`
   (no coordinates, so it stays cheap on tokens). Routes are stored in `output/routes/`.
4. `export_route` writes `output/*.gpx` / `output/*.fit`; `send_to_garmin`
   tries to create a Garmin Connect course and otherwise tells you how to import it.

### MCP tools

| tool | what it does |
|------|--------------|
| `plan_loop(start, distance_km, flatness=0.5, trail_preference=0.5, nature_preference=0.5, candidates=3)` | plan and rank loops |
| `list_routes(limit=10)` | recent routes with ids and metrics |
| `export_route(route_id, format="both")` | `gpx`, `fit` or `both` into `output/` |
| `send_to_garmin(route_id)` | upload as a course (optional), always also exports files |

## Setup (Windows, Python 3.11+)

```powershell
git clone <this repo> trailplanner
cd trailplanner
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -e ".[garmin,dev]"     # drop "garmin" if you don't want auto-upload
copy .env.example .env
```

(macOS/Linux: `python3 -m venv .venv && source .venv/bin/activate`, `cp .env.example .env`.
[uv](https://docs.astral.sh/uv/) works too: `uv venv && uv pip install -e ".[garmin,dev]"`.)

Get a free OpenRouteService key at <https://openrouteservice.org/dev/#/signup>
(free plan: 2000 directions/day, 40/min) and put it into `.env`:

```dotenv
ORS_API_KEY=your-key-here
TRAILPLANNER_GEOCODE_COUNTRY=CH     # optional: only look up addresses in Switzerland
# ORS_GREEN_QUIET=1                # only for a self-hosted ORS with green/noise data
# GARMIN_EMAIL=you@example.com     # optional, see Garmin section
# GARMIN_PASSWORD=...
```

Check everything works:

```powershell
pytest                       # offline tests, no key needed
python scripts\smoke.py      # plans one real loop near Zürich and writes output\*.gpx/.fit
python scripts\smoke.py "Uster Bahnhof" 8
```

## Claude Desktop

Edit `%APPDATA%\Claude\claude_desktop_config.json` (Claude Desktop → Settings →
Developer → Edit Config) and add the server. Use the full path to *your* clone;
backslashes must be doubled in JSON:

```json
{
  "mcpServers": {
    "trailplanner": {
      "command": "C:\\path\\to\\trailplanner\\.venv\\Scripts\\trailplanner-mcp.exe",
      "env": {
        "TRAILPLANNER_HOME": "C:\\path\\to\\trailplanner"
      }
    }
  }
}
```

Restart Claude Desktop fully (quit from the tray icon). `TRAILPLANNER_HOME` tells
the server where `.env` and `output/` live; with an editable install it is found
automatically, but setting it is more robust. Logs: `%APPDATA%\Claude\logs\mcp-server-trailplanner.log`.

## ChatGPT

ChatGPT can't start local stdio servers; it connects to MCP servers over HTTPS
(custom connectors in developer mode, depending on your plan). You can run

```powershell
trailplanner-mcp --http --port 8765     # streamable HTTP at http://127.0.0.1:8765/mcp
```

and expose it with a tunnel (e.g. `cloudflared tunnel --url http://127.0.0.1:8765`
or ngrok), then add the public `https://…/mcp` URL as a connector. The server has
**no authentication**, so anyone with the URL can use your ORS quota and Garmin
upload. Only run the tunnel while you use it. This path is untested.

## Garmin

**Always works:** the exported files.
- Garmin Connect web → *Training & Planning → Courses → Import* → choose the `.gpx`
  or `.fit` → save → *Send to Device*.
- Or plug the watch in via USB and copy the `.fit` into `GARMIN\NewFiles`.

**Automatic upload (optional, best effort):** `send_to_garmin` uses the unofficial
[python-garminconnect](https://github.com/cyberjunky/python-garminconnect) library
(`pip install -e ".[garmin]"`) to call Garmin Connect's course import. Things to know:
- It uses Garmin's private web API. Garmin changes it without notice, and it can
  break at any time. When it fails you get the reason plus the file paths and the manual steps above.
- It needs `GARMIN_EMAIL` / `GARMIN_PASSWORD` in `.env`. **Accounts with 2FA are not supported.**
- After the first login, tokens are cached in `.garmin_tokens/` (gitignored) and reused,
  so you can remove the password from `.env` afterwards. Delete the folder to log out.
- Credentials are never logged or returned in tool output.
- Use at your own risk; automated logins might violate Garmin's terms.

## Development

```
src/trailplanner/
  config.py    .env + paths (TRAILPLANNER_HOME)
  models.py    Route, Preferences, geometry helpers
  routing.py   ORS geocoding + round-trip requests
  scoring.py   metrics, weighted scorers, register_scorer() + prepare() hooks
  nature.py    Overpass client, green/quiet measurement, OSMNatureScorer
  export.py    GPX + FIT course
  garmin.py    optional Garmin Connect upload with fallback
  store.py     route persistence in output/routes/
  server.py    MCP tools (stdio, or --http)
tests/         offline tests with a fixture ORS response
scripts/       smoke.py (live), make_fixture.py
```

Adding a criterion: write a `Scorer` (or `FunctionScorer(name, weight_fn, score_fn)`)
and call `scoring.register_scorer(...)`. A scorer that needs external data can
also define `prepare(routes, prefs)`: `rank()` calls it once per planning call,
so it can fetch data for all candidates in one batch (see `nature.py`). Its weight can come from
`Preferences.practical`, e.g. `{"lit": 0.3}`, so it costs nothing until used.

## Roadmap

- [ ] Leaflet web frontend: map preview of candidates, drag start point, download buttons
- [ ] "Practical" preferences (low priority, hook exists): lit paths, drinking
      fountains, safety, via Overpass API (`lit=yes`, `amenity=drinking_water`)
- [ ] Avoid repeating the same street twice (out-and-back detection)
- [ ] Point-to-point and "start here, end at a train station" routes
- [ ] Self-hosted ORS / GraphHopper backend option

## License

MIT, see [LICENSE](LICENSE).

Map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), available under the ODbL.
Routing and geocoding by [openrouteservice](https://openrouteservice.org) (HeiGIT).
Nature data through the [Overpass API](https://overpass-api.de) (overpass-api.de and
[private.coffee](https://overpass.private.coffee) public instances).
