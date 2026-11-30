# trailplanner

Plan running **loops** from a start point and a target distance, ranked by what
you like to run: flat or hilly, trail or asphalt, green and quiet or don't care.
Routes come from OpenStreetMap via [OpenRouteService](https://openrouteservice.org),
land in a local **route library**, and are exported as **GPX** and **Garmin FIT
course** files, with optional automatic upload to Garmin Connect.

![trailplanner web app: five 10 km candidates from Uster Bahnhof, ranked by score, with the selected loop colored by surface on the map](docs/screenshot.png)

Three ways to use it, all on one shared service layer:

- **MCP server** for Claude Desktop (or any MCP client):
  > "Plan me a 12 km loop from Uster Bahnhof, mostly trails, not too hilly, something I haven't run yet."
- **Web app** for phone and desktop: full-screen map, search, bottom sheet with your
  preferences, swipeable loop candidates, elevation profile, library, Garmin upload
- **Experimental chat** in that web API that reuses your Codex/ChatGPT login (off by default)

Built with Switzerland in mind but works wherever OSM data is good.

## How it works

1. **Planning.** `plan_loop` geocodes the start (or takes `lat,lon`) and asks ORS
   for 1–5 round trips (`foot-hiking` profile, `options.round_trip` with
   different seeds and point counts). ORS treats the length as a hint, so a loop
   that misses the target by more than ±5 % is re-requested with the length
   scaled by target/actual, at most twice per candidate; the closest one is kept.
   With `nature_preference` ≥ 0.7 the planner adds two candidates (max 5) and
   uses rounder loops; with `avoid_repeats` it adds one more.
2. **Scoring.** Each candidate is scored 0–100 from weighted criteria:

   | criterion | measured from | preference |
   |-----------|---------------|------------|
   | elevation | ascent per km vs. your flat/hilly target | `flatness` (1 = flat, 0 = hills) |
   | surface   | share unpaved / path / track (ORS `surface` + `waytype`) | `trail_preference` = target trail share |
   | nature    | share near green/water and share away from busy roads (OpenStreetMap, see below) | `nature_preference` = weight |
   | distance  | error vs. target distance | always on |
   | novelty   | share overlapping routes you already know (`repeat %`) | only with `avoid_repeats` |

3. **Library.** Every planned route is saved to `data/library.sqlite3` with its
   geometry, metrics, preferences, start, creation time and an auto name such as
   *Uster 8.0k flat trail* (also the Garmin course name). You can mark routes as
   **favorite** or **one-off** (ran it once, e.g. on holiday), rename them, tag
   them, give them a region, and see whether they are on Garmin.
4. **No repeats.** `repeat %` is the share of a candidate within 25 m of routes you
   already know nearby: favourites, one-offs and routes sent to Garmin. Plain
   unmarked candidates don't count, otherwise every replan would penalise itself.
   It is always shown; it lowers the score only when you ask for something new.
5. **Output.** Tool results are compact text, e.g.
   `1. [a3f9c1] Uster 8.0k green: 8.0 km, +149 m, 39% trail, 61% green, 68% quiet, score 81`
   (no coordinates, so it stays cheap on tokens). `export_route` writes
   `output/*.gpx` / `output/*.fit`; `send_to_garmin` creates a Garmin Connect course.

### Nature data

The public ORS API offers neither green/noise data nor green/quiet routing
weightings (both are rejected with HTTP 400), so trailplanner measures nature
itself from OpenStreetMap:

- `green %` = share of the route within 30 m of forest/wood, parks, meadows/grass,
  nature reserves or water (lakes, riverbanks, rivers, streams)
- `quiet %` = share more than 100 m from motorway/trunk/primary/secondary roads
  (tunnels excluded)

**Offline index (recommended).** Build it once per region; afterwards nature
scoring needs no network at all:

```powershell
pip install -e ".[offline]"                              # pyosmium, only for building
python scripts\build_nature_index.py                     # Switzerland: ~550 MB download, ~4 min, 235 MB index
python scripts\build_nature_index.py austria             # add holiday regions by name ...
python scripts\build_nature_index.py europe/italy/nord-ovest   # ... or by Geofabrik path
```

The script downloads `<region>-latest.osm.pbf` from
[Geofabrik](https://download.geofabrik.de) into `data/osm/` and writes
`data/nature/<region>.sqlite3` (WKB geometries simplified to ~3 m plus an SQLite
R-tree). Both are gitignored. Re-run with `--refresh` to update the data. Large
countries need lots of RAM; prefer Geofabrik sub-regions for holidays.

**Overpass fallback.** Outside every local index, the planner sends one bbox
query per plan to the public [Overpass API](https://wiki.openstreetmap.org/wiki/Overpass_API)
(overpass-api.de, then private.coffee), caches it for 30 days in
`output/cache/overpass/`, and gives up after 45 s. Those servers are run by
volunteers and are sometimes at capacity (HTTP 502/504 or timeouts); then nature
is left out of the score and the output says so. Please keep usage light.
Running your own ORS with green/noise graphs? Set `ORS_GREEN_QUIET=1` to use ORS's own data.

### Trails and route shapes

ORS round trips only *rank* well for trails: where the loop goes is up to ORS. The
offline **trail index** lets the planner steer instead:

```powershell
python scripts\build_trail_index.py                      # Switzerland: same extract, ~1 min, ~200 MB
```

It stores a point every 40 m along every `highway=path/footway/track/bridleway`
(not `access/foot=no|private`), flagged paved or part of a hiking route relation,
in `data/trails/<region>.sqlite3` (gitignored). With it, each plan scores 16
straight "corridors" around the start by trail quality (unpaved paths and hiking
routes best, paved footways least) and adds:

- a **trail-guided loop** (instead of one round trip) when the trail preference is
  60 % or more: start -> a trail point in the best direction -> a trail near the
  other corner -> start
- an **out-and-back**: out along the best trail corridor to a turnaround point, back
  the same way (the way back is the mirrored outbound path, no extra request)
- a **lollipop**: out along a trail, a small ORS loop at the far end, back along the stem

All candidates are ranked by the same score; the card shows the shape. Shapes can
be switched off in the plan form (`shapes` in `/api/plan`). The surface score is
one-sided (more trail than asked never hurts) and weighs up to 2x when the trail
preference is strong. **ORS budget: at most 16 directions requests per plan**
(round loops get 9, shapes the rest; typically 10 to 13).

The map highlights OSM paths (dashed brown) and tracks (brown) from zoom 12; the
base style draws them as thin white lines or not at all below zoom 15.5. Toggle it
in the map settings (gear icon in the search bar), next to the swisstopo hiking-trail overlay.

### Sports

The sport button at the left of the search bar switches between three sports:

| Sport | Routing | Size | Extras |
|---|---|---|---|
| **Running** | foot paths, trails first | distance | route shapes: loop, out and back, lollipop |
| **Road cycling** | ORS `cycling-road`, tarmac only | distance (10 to 100 km) | time estimate; line coloured by traffic: fast road without a cycle lane (red), main road without one (orange), road with a cycle lane (grey), quiet road (blue), separate cycle path (teal), cycle path in nature (green), unpaved (brown) |
| **Hiking** | foot paths | **time** (1 to 12 h per day) | time after the Swiss hiking rule (4 km/h, 300 m/h up, 500 m/h down), hardest SAC grade (T1 to T6) where OpenStreetMap has it; **multi-day hikes** (see below) |

**Multi-day hikes.** Set *Days* to 2 or more (in the plan form, or under the elevation chart of
any hike). The hike is split into day stages of about equal walking time, each ending at a
place to sleep within 1.5 km of the route: mountain huts (SAC), youth hostels, mountain inns
(Berggasthaus), and huts that OpenStreetMap only knows as a restaurant (marked "beds not
confirmed"). Unstaffed shelters do not count. Where no such place is in reach, the day ends on
the trail and says so. The nights are marked on the map (N1, N2, ...) and on the elevation chart
(`GET /api/routes/{id}/stages?days=N`). An auto-planned hike gets *hours per day x days* in
total, up to 60 km; for longer tours draw a custom route.

The road-bike colours use the offline road index (`python scripts/build_road_index.py switzerland`,
about half a minute). Without it only OpenRouteService's road class is known, so cycle lanes
cannot be told apart. Routes are exported and sent to Garmin as running, cycling or hiking courses.

### Map layers and route colours

Optional layers, each a toggle in the map settings (gear icon in the search bar):

| Layer | Shows | Use |
|---|---|---|
| **Sights and nice places** | viewpoints, summits, lakes, waterfalls, bathing spots, parks, castles and ruins | holidays: see what is worth running past. Places within 350 m of the shown route are highlighted and listed under it ("On the way"); notable ones up to 1.5 km away are listed as "A short detour away". A tap on a place shows a Wikipedia summary and adds it as a stop. |
| **Toilets and drinking water** | public toilets, drinking fountains | long runs. The route detail counts those within 150 m of the route. |
| **Huts and hostels** | mountain huts, youth hostels, mountain inns (red, with names) | multi-day hikes: where to sleep. Listed under the route ("Places to sleep"). |
| **Restaurants** | restaurants, cafés, mountain inns that serve food (teal); town restaurants only when zoomed in | food and drink on the way, no beds |
| **Lit streets** | ways tagged `lit=yes` in OpenStreetMap, yellow with a dark edge | runs after dark in winter |
| **Snow line** | today's snow depth at MeteoSwiss stations (Switzerland), the snow line they suggest as a dashed line on the elevation chart, and the parts of the route above it as white dashes on the map | hikes in spring and autumn. The snow line is the altitude that best separates nearby stations with 5 cm of snow or more from those without (`GET /api/snow?lat=..&lon=..`). Stations reach about 2500 m; above that it is an estimate. |

The data is OpenStreetMap. Build the offline places index once per region, then the layers are instant
and need no network:

```powershell
pip install -e ".[offline]"
python scripts/build_poi_index.py switzerland     # reuses data\osm\*.osm.pbf, about 3 minutes, 30 MB
python scripts/build_poi_index.py austria          # any Geofabrik region, as for the nature index
```

Without an index for the area (abroad) the app asks the public Overpass API, cached for 30 days.
Overpass is often slow or overloaded; the sights layer then shows places from Wikipedia's geosearch
(called from the browser) until OpenStreetMap answers. Toilets, water and lit streets have no such
fallback: they need Overpass or an index.

The route line is coloured by what a stretch is like to run on:

| Colour | Meaning |
|---|---|
| red | right next to a busy road (within 25 m of a motorway, trunk, primary or secondary road) |
| grey | quiet street, cycle path or other paved way |
| teal | paved, but through woods, parks, meadows or along water |
| amber | gravel |
| green | trail / dirt |

The surroundings come from the offline nature index (or Overpass). Without either, only the
road class from OpenRouteService marks busy roads.

## Setup (Windows, Python 3.11+)

```powershell
git clone https://github.com/jannis-mo/trailplanner.git
cd trailplanner
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -e ".[garmin,offline,dev]"   # drop extras you don't need
```

(macOS/Linux: `python3 -m venv .venv && source .venv/bin/activate`.
[uv](https://docs.astral.sh/uv/) works too: `uv venv && uv pip install -e ".[garmin,offline,dev]"`.)

Get a free OpenRouteService key at <https://openrouteservice.org/dev/#/signup>
(free plan: 2000 directions/day, 40/min) and put it into a new file `.env` in the trailplanner folder:

```dotenv
ORS_API_KEY=your-key-here
TRAILPLANNER_GEOCODE_COUNTRY=CH,LI,DE,AT,FR,IT,GB   # optional: countries the place search covers (this is the default; * = worldwide)
# GARMIN_EMAIL=you@example.com     # optional, see Garmin section
# GARMIN_PASSWORD=...
```

Check everything works:

```powershell
pytest                                     # offline tests, no key needed
python scripts\build_nature_index.py       # optional but recommended, see above
python scripts\smoke.py "Uster Bahnhof" 8 3  # 3 real candidates, exports the best
```

A plan costs 1 geocoding request plus 1–3 directions requests per candidate
(live: 12 directions requests for 5 candidates), well within the free quota.

## Claude Desktop (MCP)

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
the server where `.env`, `data/` and `output/` live. Logs:
`%APPDATA%\Claude\logs\mcp-server-trailplanner.log`.

| tool | what it does |
|------|--------------|
| `plan_loop(start, distance_km, flatness, trail_preference, nature_preference, candidates=3, avoid_repeats=False, region=None)` | plan, rank and save loops |
| `list_routes(query, status, tag, region, near, limit=10)` | list / search the library |
| `mark_route(route_id, status)` | `favorite`, `one-off` or `unmarked` |
| `rename_route(route_id, name)` | own name (empty = auto name) |
| `tag_route(route_id, tags, region)` | tags and region label, e.g. holidays |
| `delete_route(route_id)` | remove from the library |
| `export_route(route_id, format="both")` | `gpx`, `fit` or `both` into `output/` |
| `send_to_garmin(route_id, force=False)` | create a Garmin Connect course (skips routes already synced) |

## Web app and API

```powershell
trailplanner-web                 # map UI at http://127.0.0.1:8000, API docs at /docs
trailplanner-web --port 8080
```

It binds to `127.0.0.1` by default. The API has **no authentication** and can
spend your ORS quota and upload to your Garmin account, so only bind it
elsewhere (`--host`) on a network you trust.

The UI is plain HTML/CSS/ES modules in `src/trailplanner/static/` (no build step;
MapLibre GL 4.7.1 and the Signika font load from pinned CDNs). Mobile first: a
full-screen map with a search pill, a draggable bottom sheet (a side panel on
wide screens) and round map buttons.

- **Start point**: search (several suggestions, nearest first), tap the empty map,
  long-press (right-click on desktop), drag the yellow pin, or use your location.
- **Map styles**: OpenFreeMap (OpenStreetMap), swisstopo national map, swisstopo
  aerial, plus an optional swisstopo hiking-trail overlay.
- **Plan**: distance stepper/slider, terrain (hilly to flat), surface (roads to
  trails), surroundings (green and quiet), avoid repeats. Planning takes 5 to 15 s.
- **Custom route** (switch at the top of Plan): a Start / Via / End list; the route
  ends as a **Loop**, comes back the **Same way back** (out-and-back, or a lollipop
  when a stop is marked "Loop starts here") or goes **One way**. Each stop is a search field; tap the map to add a
  point and pick Start, Via or End; drag the grips (or use the arrow keys) to
  reorder; drag a marker to move it; press and hold the line (or drag it with the
  mouse) to pull in a new via. Undo/redo (also Ctrl+Z / Ctrl+Shift+Z). The route is
  recalculated once per edit, after you let go, and saved to the library; edits
  update the same library route unless it is already on your Garmin.
- **Draw** (pencil button, or Draw in the custom route): draw the route with a finger
  or the mouse; the map does not move while drawing, Done leaves draw mode. The line
  becomes up to 12 stops, each moved onto a trail within 60 m (trail index), and is
  routed with one ORS request. With "Same way back" on you only draw the way out: a
  line that comes back to itself is a lollipop (the stem is walked back), any other
  line an out-and-back. Off: a line that ends near its start is a loop, anything
  else one way. Afterwards it is an ordinary custom route: undo, drag, edit, redraw.
- **Results**: swipe the cards (or tap a dashed alternative on the map). The
  selected loop is coloured by surface (paved / gravel / trail / unknown) with km
  markers; drag across the elevation profile to follow it on the map.
- **Actions** (pinned to the bottom of the panel): Send to Garmin (asks first, since it creates a real course), GPX/FIT
  download, favourite / one-off, rename.
- **Library** tab: saved, favourites, one-offs, on Garmin or all, filtered by region or tag.

| method | path | |
|--------|------|-|
| GET | `/api/health` | key present, nature indexes, library size, chat on/off |
| GET | `/api/geocode?q=` | `{lat, lon, label}` (best match) |
| GET | `/api/places?q&limit&near` | `{results: [{lat, lon, label, name, layer}]}` for a search box; `near=lat,lon` ranks close places first |
| GET | `/api/reverse?lat&lon` | label for a point (used for dropped pins) |
| POST | `/api/plan` | body like `plan_loop` (+ `tags`, `start_label` for a picked `lat,lon`); returns ranked route summaries |
| POST | `/api/route` | custom route: `{waypoints: [{lat, lon, label?, turn?}], return_mode: loop/mirror/none, snap_to_trails, flatness, trail_preference, nature_preference, avoid_repeats, replace_id?}` (`loop` still works); foot-hiking through the stops in order (150 m snapping, so a stop on a park path stays on it), scored and saved like a loop; returns `{route, notes}` |
| GET | `/api/routes?query&status&tag&region&near&radius_km&limit&garmin` | library search (`garmin=true`: only routes on Garmin) |
| GET / PATCH / DELETE | `/api/routes/{id}` | summary / `{status, name, tags, region}` / delete |
| GET | `/api/routes/{id}/geojson` | FeatureCollection: one LineString per run of equal surface + way type (with names and a `surface_class`: paved / gravel / trail / unknown); `properties` adds the elevation profile `[[km, m], ...]`, `profile_track` `[[km, m, lon, lat, surface_class], ...]`, `km_markers` `[[km, lon, lat], ...]`, `surface_legend` and `bbox` |
| GET | `/api/routes/{id}/export/{gpx\|fit}` | file download |
| POST | `/api/routes/{id}/garmin` | `{force}`; same result as `send_to_garmin` |
| POST | `/api/chat` | experimental, see below (404 while disabled) |

## Chat in the web app (experimental, unofficial)

`trailplanner-web --chat` enables `POST /api/chat`: send
`{"messages": [{"role": "user", "content": "Plan 10 km from Uster, flat"}]}` and the
model answers, calling the same tools as the MCP server (plan, list, get,
mark/rename/tag, export, send to Garmin; not delete).

**How:** it reuses the login of the [Codex CLI](https://github.com/openai/codex)
or Codex app: it reads the access token from `~/.codex/auth.json` (or
`$CODEX_HOME/auth.json`) and calls the private endpoint Codex itself uses,
`https://chatgpt.com/backend-api/codex/responses`, like the open-source
[llm-openai-via-codex](https://github.com/simonw/llm-openai-via-codex) plugin
and several local proxies. Model: `gpt-5.4-mini` by default, change it with
`TRAILPLANNER_CHAT_MODEL` (e.g. `gpt-5.5`).

**Caveats, please read:**
- This is **not an official API**. OpenAI can change or block it at any time, and
  whether this use fits your plan's terms is your responsibility.
- trailplanner only **reads** the Codex login. It never refreshes, rewrites or
  copies the token (refresh tokens rotate, so refreshing here could log Codex
  out). When the token has expired, open Codex or run any `codex` command, then retry.
- Tokens are never logged, stored or returned; error messages are scrubbed.
- ChatGPT Business/Enterprise: the token belongs to your workspace
  (`ChatGPT-Account-ID`); an admin may have to allow Codex for it. Usage counts
  against your plan's Codex limits.

**Setup** (you do the login yourself):

```powershell
npm install -g @openai/codex     # or install the Codex app
codex login                      # choose "Sign in with ChatGPT"
trailplanner-web --chat
```

**Official alternative (recommended for sharing):** use ChatGPT's own MCP support.
In ChatGPT developer mode (Settings → Apps & Connectors → Advanced → Developer
mode; on Business an admin may have to enable it) you can add a custom MCP
connector. ChatGPT connects from the cloud, so the server must be reachable over HTTPS:

```powershell
trailplanner-mcp --http --port 8765          # streamable HTTP at http://127.0.0.1:8765/mcp
cloudflared tunnel --url http://127.0.0.1:8765   # or ngrok; gives an https://… URL
```

Add `https://…/mcp` as the connector URL. The MCP server has **no
authentication**: anyone with the URL can use your ORS key and Garmin upload, so
only run the tunnel while you use it. This path is untested.

## Garmin

**Always works:** the exported files.
- Garmin Connect web → *Training & Planning → Courses → Import* → choose the `.gpx`
  or `.fit` → save → *Send to Device*.
- Or plug the watch in via USB and copy the `.fit` into `GARMIN\NewFiles`.

**Automatic upload (optional, best effort):** `send_to_garmin` uses the unofficial
[python-garminconnect](https://github.com/cyberjunky/python-garminconnect) library
(`pip install -e ".[garmin]"`) to create a course in Garmin Connect, named after
the route (e.g. *Uster 8.0k flat trail*); you then send it to the watch from
Connect. The course id and link are stored in the library, and a route that is
already on Garmin is not uploaded again unless you pass `force`. Things to know:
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
  config.py        .env + paths (TRAILPLANNER_HOME)
  models.py        Route, Preferences, geometry helpers
  routing.py       ORS geocoding + round-trip requests, distance correction
  scoring.py       metrics, weighted scorers, register_scorer() + prepare() hooks
  nature.py        green/quiet measurement, Overpass client, OSMNatureScorer
  nature_index.py  offline index: build from .osm.pbf, R-tree queries
  library.py       SQLite route library, repeat_share / annotate_repeats
  service.py       TrailService: the one place with application logic
  export.py        GPX + FIT course, auto names
  garmin.py        optional Garmin Connect upload with fallback
  server.py        MCP tools (stdio, or --http)
  web.py           FastAPI app (trailplanner-web)
  trail_index.py   offline trail points (paths, tracks, hiking routes) for steering
  shapes.py        trail corridors, trail-guided loop, out-and-back, lollipop, route mirroring
  static/          the web UI, no build step: index.html, app.css, app.js (map, sheet, loops,
                   library), custom.js (waypoint editor), draw.js (freehand), places.js
                   (search), profile.js (chart)
  chat.py          experimental Codex-login chat
tests/             offline tests: ORS/Overpass/Codex mocks, .osm fixture
scripts/           smoke.py (live), build_nature_index.py, build_trail_index.py, make_fixture.py
```

Local state (all gitignored): `.env`, `data/` (library, OSM extracts, nature
indexes), `output/` (exports, Overpass cache), `.garmin_tokens/`.

Adding a criterion: write a `Scorer` (or `FunctionScorer(name, weight_fn, score_fn)`)
and call `scoring.register_scorer(...)`. A scorer that needs external data can
also define `prepare(routes, prefs)`: `rank()` calls it once per planning call,
so it can fetch data for all candidates in one batch (see `nature.py`). Its weight can come from
`Preferences.practical`, e.g. `{"lit": 0.3}`, so it costs nothing until used.

## Deployment and security

The app listens on this computer only. To reach it from other devices or put it on a server,
read [docs/DEPLOY_VPS.md](docs/DEPLOY_VPS.md): it needs `TRAILPLANNER_PASSWORD`, HTTPS and
`TRAILPLANNER_ALLOWED_HOSTS`, and lists what the code protects against and what is still open.
Automatic updates after every push to `main` (the server pulls, tests, restarts and rolls back on
failure; GitHub holds no key to the server) are set up as described in [deploy/README.md](deploy/README.md).

## Roadmap

- [x] Web UI, phase 1: map, search, bottom sheet, candidates, surface colours, elevation, library
- [x] Web UI, phase 2: Start/Via/End waypoints, reorder, drag the route to reshape it, undo
- [x] Web UI, phase 3: freehand drawing snapped to paths, same way back
- [ ] Deploy behind HTTPS + auth; ChatGPT connector
- [ ] "Practical" preferences (low priority, hook exists): lit paths, drinking
      fountains, safety (`lit=yes`, `amenity=drinking_water`, offline index or Overpass)
- [ ] Avoid repeating the same street twice within one loop (out-and-back detection)
- [ ] Self-hosted ORS / GraphHopper backend option

## License

MIT, see [LICENSE](LICENSE).

Map data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), available under the ODbL.
Extracts by [Geofabrik](https://download.geofabrik.de). Routing and geocoding by
[openrouteservice](https://openrouteservice.org) (HeiGIT). Fallback nature data
through the [Overpass API](https://overpass-api.de) (overpass-api.de and
[private.coffee](https://overpass.private.coffee) public instances).
