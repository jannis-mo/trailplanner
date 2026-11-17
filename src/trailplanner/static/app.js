// trailplanner web UI (phase 1). Plain ES module, no build step.
import { Profile, SURFACE_COLORS } from "./profile.js";
import { Autocomplete } from "./places.js";
import { initCustom } from "./custom.js";
import { initDraw } from "./draw.js";
import { initLayers } from "./layers.js";
import { initHike } from "./hike.js";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const store = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(`tp.${key}`)) ?? fallback; } catch { return fallback; } },
  set(key, value) { try { localStorage.setItem(`tp.${key}`, JSON.stringify(value)); } catch { /* private mode */ } },
};
// Side panel vs bottom sheet; keep in sync with the @media rule in app.css.
const PANEL_QUERY = "(min-width: 900px), (pointer: fine) and (min-width: 640px), (orientation: landscape) and (max-height: 540px) and (min-width: 560px)";
const desktop = matchMedia(PANEL_QUERY);
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
// The CSS is sized in rem (fluid root size); layout maths here uses the same unit.
const rem = (n = 1) => n * (parseFloat(getComputedStyle(document.documentElement).fontSize) || 16);

// ------------------------------------------------------------------ API
async function api(path, { method = "GET", body, signal } = {}) {
  const res = await fetch(path, {
    method, signal,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  if (!res.ok) {
    let msg = data?.detail ?? `Request failed (${res.status})`;
    if (Array.isArray(msg)) msg = msg.map((d) => d.msg).join("; ");
    throw new Error(msg);
  }
  return data;
}

// ------------------------------------------------------------------ state
const state = {
  start: store.get("start", null),       // {lat, lon, label}
  routes: [],                            // route summaries currently shown
  geo: {},                               // id -> GeoJSON
  selected: null,
  source: "plan",                        // "plan" | "library"
  planning: false,
  health: null,
  mode: store.get("mode", "loop"),       // "loop" (auto loops) | "custom" (waypoints)
  sport: store.get("sport", "run"),      // "run" | "bike" (road bike) | "hike"
};
// What changes with the sport: the size control (hikes are planned by time) and the wording.
const SPORT = {
  run: { label: "Running", plan: "Plan loop", unit: "km", min: 1, max: 60, lo: 2, hi: 42, step: 1 },
  bike: { label: "Road cycling", plan: "Plan ride", unit: "km", min: 10, max: 100, lo: 10, hi: 100, step: 5 },
  hike: { label: "Hiking", plan: "Plan hike", unit: "h", min: 1, max: 12, lo: 1, hi: 10, step: 0.5 },
};
if (!SPORT[state.sport]) state.sport = "run";
const modeViews = { loop: { routes: [], selected: null, source: "plan" }, custom: { routes: [], selected: null, source: "custom" } };
let custom = null;   // waypoint editor, set up at boot (custom.js)
let layers = null;   // optional map layers: sights, toilets and water, lit streets (layers.js)
let hike = null;     // multi-day stages and the snow line for the shown route (hike.js)

// ------------------------------------------------------------------ helpers
const fmt1 = (n) => (Math.round(n * 10) / 10).toLocaleString("en", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const shortPlace = (label) => (label || "").split(",")[0].trim();
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
/** 135 -> "2 h 15", 45 -> "45 min" */
const fmtTime = (min) => (min >= 60 ? `${Math.floor(min / 60)} h ${String(Math.round(min % 60)).padStart(2, "0")}` : `${Math.round(min)} min`);
const SHAPE_LABEL = { loop: "Loop", "out-and-back": "Out and back", lollipop: "Lollipop", "a-to-b": "A to B" };
const ICON_TRASH = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 7h14M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg>';
const ICON_STAR = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3.5 2.6 5.3 5.9.9-4.3 4.1 1 5.8L12 16.9l-5.2 2.7 1-5.8-4.3-4.1 5.9-.9L12 3.5Z"/></svg>';
const ICON_WATCH = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6" y="5" width="12" height="14" rx="5"/><path d="M9 2.5h6M9 21.5h6M12 9v3l2 1.5"/></svg>';
const ICON_ONEOFF = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.5"/><path d="M10.5 9.5 12.5 8v8"/></svg>';
const ICON_PIN = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s-6.5-6-6.5-11a6.5 6.5 0 0 1 13 0c0 5-6.5 11-6.5 11Z"/><circle cx="12" cy="10" r="2.3"/></svg>';

function announce(text) {
  const el = $("#sr-live");
  el.textContent = "";
  setTimeout(() => (el.textContent = text), 30);
}

// A gesture that starts on a marker (start/via/end pin, km label) belongs to that marker:
// map tap, long-press and line-drag handlers must ignore it.
const onMarker = (e) => !!e?.originalEvent?.target?.closest?.(".maplibregl-marker, .maplibregl-popup");

let toastTimer;
function toast(message, { error = false, action, onAction, ms = 4500 } = {}) {
  const el = $("#toast");
  el.textContent = message;
  el.classList.toggle("is-error", error);
  if (action) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = action;
    b.onclick = () => { el.hidden = true; onAction?.(); };
    el.append(b);
  }
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.hidden = true), ms);
}

// ------------------------------------------------------------------ map
const OSM = '© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a>';
const OFM = '<a href="https://openfreemap.org" target="_blank" rel="noopener">OpenFreeMap</a>';
const TOPO = '© <a href="https://www.swisstopo.admin.ch" target="_blank" rel="noopener">swisstopo</a>';
const BASEMAPS = {
  outdoor: { attribution: `${OFM} ${OSM}` },
  swisstopo: { raster: "ch.swisstopo.pixelkarte-farbe", ext: "jpeg", maxzoom: 18, attribution: `${TOPO} ${OSM}` },
  aerial: { raster: "ch.swisstopo.swissimage", ext: "jpeg", maxzoom: 19, attribution: `${TOPO} ${OSM}` },
};
const SWISS_BOUNDS = [5.14, 45.39, 11.48, 48.23];
const wmts = (layer, ext) => `https://wmts.geo.admin.ch/1.0.0/${layer}/default/current/3857/{z}/{x}/{y}.${ext}`;

const start0 = state.start ? [state.start.lon, state.start.lat] : [8.7128, 47.3486]; // Uster
const map = new maplibregl.Map({
  container: "map",
  style: "https://tiles.openfreemap.org/styles/liberty",
  center: start0,
  zoom: state.start ? 14 : 12.5,
  attributionControl: false,
  dragRotate: false,
  pitchWithRotate: false,
});
map.touchZoomRotate.disableRotation();

const markers = { start: null, km: [], scrub: null, me: null };
let mapReady = false;

map.on("load", () => {
  for (const key of ["swisstopo", "aerial"]) {
    const b = BASEMAPS[key];
    map.addSource(`bm-${key}`, { type: "raster", tiles: [wmts(b.raster, b.ext)], tileSize: 256, maxzoom: b.maxzoom, bounds: SWISS_BOUNDS });
    map.addLayer({ id: `bm-${key}`, type: "raster", source: `bm-${key}`, layout: { visibility: "none" } });
  }
  map.addSource("hiking", { type: "raster", tiles: [wmts("ch.swisstopo.swisstlm3d-wanderwege", "png")], tileSize: 256, maxzoom: 18, bounds: SWISS_BOUNDS });
  map.addLayer({ id: "hiking", type: "raster", source: "hiking", layout: { visibility: "none" }, paint: { "raster-opacity": 0.9 } });

  // Paths and tracks: the base style draws them as thin white dashes (paths) or not at all
  // below z15.5 (tracks), so trails were hard to see while planning. Same vector tiles.
  const trailFilter = (cls) => ["all", ["==", ["get", "class"], cls], ["!=", ["get", "brunnel"], "tunnel"]];
  const trailWidth = ["interpolate", ["linear"], ["zoom"], 12, 0.8, 14, 1.6, 17, 3];
  map.addLayer({ id: "trails-track", type: "line", source: "openmaptiles", "source-layer": "transportation", minzoom: 12,
    filter: trailFilter("track"), layout: { "line-cap": "round", visibility: "none" },
    paint: { "line-color": "#9b6a2f", "line-width": trailWidth, "line-opacity": 0.75 } });
  map.addLayer({ id: "trails-path", type: "line", source: "openmaptiles", "source-layer": "transportation", minzoom: 12,
    filter: trailFilter("path"), layout: { visibility: "none" },
    paint: { "line-color": "#8a4b1c", "line-width": trailWidth, "line-dasharray": [2, 1.2], "line-opacity": 0.9 } });

  const empty = { type: "FeatureCollection", features: [] };
  map.addSource("draw", { type: "geojson", data: empty });
  map.addSource("others", { type: "geojson", data: empty });
  map.addSource("sel", { type: "geojson", data: empty });
  const round = { "line-join": "round", "line-cap": "round" };
  map.addLayer({ id: "others-line", type: "line", source: "others", layout: round,
    paint: { "line-color": "#1c2a31", "line-opacity": 0.55, "line-width": 3, "line-dasharray": [1.6, 1.4] } });
  map.addLayer({ id: "others-hit", type: "line", source: "others", layout: round,
    paint: { "line-color": "#000", "line-opacity": 0, "line-width": 22 } });
  map.addLayer({ id: "sel-hit", type: "line", source: "sel", layout: round,
    paint: { "line-color": "#000", "line-opacity": 0, "line-width": 26 } });
  map.addLayer({ id: "sel-casing", type: "line", source: "sel", layout: round,
    paint: { "line-color": "#ffffff", "line-width": ["interpolate", ["linear"], ["zoom"], 11, 7, 16, 11] } });
  map.addLayer({ id: "sel-line", type: "line", source: "sel", layout: round,
    paint: { "line-color": ["match", ["coalesce", ["get", "run_class"], ["get", "surface_class"]],
               ...Object.entries(SURFACE_COLORS).flatMap(([k, c]) => (k === "unknown" ? [] : [k, c])), SURFACE_COLORS.unknown],
             "line-width": ["interpolate", ["linear"], ["zoom"], 11, 4, 16, 7] } });

  map.addLayer({ id: "draw-casing", type: "line", source: "draw", layout: round,
    paint: { "line-color": "#ffffff", "line-width": 9, "line-opacity": 0.9 } });
  map.addLayer({ id: "draw-line", type: "line", source: "draw", layout: round,
    paint: { "line-color": "#1c2a31", "line-width": 4.5 } });

  map.on("click", "others-hit", (e) => {
    const id = e.features?.[0]?.properties?.id;
    if (id) { e.preventDefault(); select(id, { scrollCard: true }); }
  });
  map.on("mouseenter", "others-hit", () => (map.getCanvas().style.cursor = "pointer"));
  map.on("mouseleave", "others-hit", () => (map.getCanvas().style.cursor = ""));

  mapReady = true;
  applyBasemap(store.get("basemap", "outdoor"), store.get("hiking", false), store.get("trails", true));
  if (state.routes.length) drawRoutes();
});

map.on("error", (e) => console.warn("map:", e.error?.message || e));

function applyBasemap(name, hiking, trails = true) {
  if (!BASEMAPS[name]) name = "outdoor";
  $(`input[name=basemap][value=${name}]`).checked = true;
  $("#hiking").checked = !!hiking;
  $("#trails").checked = !!trails;
  store.set("basemap", name);
  store.set("hiking", !!hiking);
  store.set("trails", !!trails);
  if (mapReady) {
    for (const key of ["swisstopo", "aerial"]) map.setLayoutProperty(`bm-${key}`, "visibility", key === name ? "visible" : "none");
    map.setLayoutProperty("hiking", "visibility", hiking ? "visible" : "none");
    for (const id of ["trails-track", "trails-path"]) if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", trails ? "visible" : "none");
  }
  $("#attribution").innerHTML = name === "outdoor" && hiking ? `${OFM} ${TOPO} ${OSM}` : BASEMAPS[name].attribution;
}

// Start marker (draggable)
function startEl() {
  const el = document.createElement("div");
  el.className = "pin-start";
  el.setAttribute("role", "img");
  el.setAttribute("aria-label", "Start and finish");
  return el;
}
function placeStartMarker() {
  if (!state.start || state.mode === "custom") { markers.start?.remove(); markers.start = null; return; }
  const ll = [state.start.lon, state.start.lat];
  if (!markers.start) {
    markers.start = new maplibregl.Marker({ element: startEl(), draggable: true }).setLngLat(ll).addTo(map);
    markers.start.on("dragend", () => {
      const p = markers.start.getLngLat();
      setStart({ lat: +p.lat.toFixed(6), lon: +p.lng.toFixed(6), label: null }, { fly: false, reverse: true });
    });
  } else markers.start.setLngLat(ll);
  markers.start.getElement().classList.toggle("is-busy", state.planning);
}

// Long-press (touch) / right-click (mouse) sets the start
let pressTimer = null, pressPoint = null, lastPressAt = 0;
map.on("touchstart", (e) => {
  if (e.originalEvent.touches.length !== 1 || onMarker(e)) return clearTimeout(pressTimer);
  pressPoint = e.point;
  const ll = e.lngLat;
  clearTimeout(pressTimer);
  if (state.mode === "custom" && custom?.overRoute(e.point)) return;  // that press drags the line
  pressTimer = setTimeout(() => {
    lastPressAt = Date.now();
    navigator.vibrate?.(12);
    if (state.mode === "custom") custom.onMapPress(ll);
    else setStart({ lat: +ll.lat.toFixed(6), lon: +ll.lng.toFixed(6), label: null }, { fly: false, reverse: true });
  }, 550);
});
map.on("touchmove", (e) => { if (pressPoint && e.point.dist(pressPoint) > 8) clearTimeout(pressTimer); });
map.on("touchend", () => clearTimeout(pressTimer));
map.on("touchcancel", () => clearTimeout(pressTimer));
map.on("movestart", () => clearTimeout(pressTimer));
map.on("contextmenu", (e) => {
  if (onMarker(e)) return;
  if (state.mode === "custom") custom.onMapPress(e.lngLat);
  else setStart({ lat: +e.lngLat.lat.toFixed(6), lon: +e.lngLat.lng.toFixed(6), label: null }, { fly: false, reverse: true });
});
// A plain tap sets the start while there is none yet. With a start in place it asks first,
// so a stray tap never moves it, but a tap is never silently ignored either.
let startPopup = null;
function askStartHere(ll) {
  startPopup?.remove();
  const el = document.createElement("div");
  el.className = "role-choice";
  el.innerHTML = '<button type="button" class="btn role-start" data-role="start">Start here</button>' +
    '<button type="button" class="btn btn-quiet" data-role="cancel" aria-label="Cancel"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg></button>';
  el.addEventListener("click", (ev) => {
    const b = ev.target.closest("button[data-role]");
    if (!b) return;
    startPopup?.remove();
    if (b.dataset.role === "start") setStart({ lat: +ll.lat.toFixed(6), lon: +ll.lng.toFixed(6), label: null }, { fly: false, reverse: true });
  });
  el.addEventListener("keydown", (ev) => { if (ev.key === "Escape") startPopup?.remove(); });
  startPopup = new maplibregl.Popup({ closeButton: false, className: "role-pop", offset: 14, maxWidth: "none" })
    .setLngLat(ll).setDOMContent(el).addTo(map);
  startPopup.on("close", () => { startPopup = null; });
}
// A tap on something that handles taps itself (another candidate, a place marker) is not a tap on the map.
function onInteractive(point) {
  const ids = ["others-hit", ...(layers?.hitLayers() || [])].filter((id) => map.getLayer(id));
  return ids.length > 0 && map.queryRenderedFeatures(point, { layers: ids }).length > 0;
}
map.on("click", (e) => {
  if (e.defaultPrevented || onMarker(e) || onInteractive(e.point)) return;
  if (Date.now() - lastPressAt < 900) return;   // tail end of a long-press
  if (state.mode === "custom") { custom.onMapClick(e); return; }
  if (state.planning) return;
  if (state.start) { askStartHere(e.lngLat); return; }
  setStart({ lat: +e.lngLat.lat.toFixed(6), lon: +e.lngLat.lng.toFixed(6), label: null }, { fly: false, reverse: true });
});

function visibleSheetPx() {
  if (desktop.matches) return 0;
  return Math.max(0, sheet.offsetHeight - snapY(snap));  // where the sheet is going, not mid-animation
}
function mapPadding() {
  const el = map.getContainer(), W = el.clientWidth, H = el.clientHeight;
  // desktop: right of the side panel; phone: above the half-height sheet (where results open)
  const p = desktop.matches
    ? { top: 50, bottom: 50, left: sheet.offsetWidth + 40, right: 90 }
    : { top: 84, bottom: Math.round(Math.min(visibleSheetPx() || H, H * 0.56)) + 36, left: 28, right: 72 };
  // always leave the map some room, or fitBounds gives up
  p.bottom = Math.max(0, Math.min(p.bottom, H - p.top - 140));
  p.left = Math.max(0, Math.min(p.left, W - p.right - 140));
  return p;
}

// Centre points in the free map area. An offset, not `padding`: padding passed to
// flyTo/easeTo sticks to the map and would be added to every later fitBounds.
function centerOffset() {
  const p = mapPadding();
  return [Math.round((p.left - p.right) / 2), Math.round((p.top - p.bottom) / 2)];
}

// ------------------------------------------------------------------ start point
function setStart(p, { fly = true, reverse = false } = {}) {
  startPopup?.remove();
  state.start = p;
  store.set("start", p);
  placeStartMarker();
  renderStart();
  if (fly && p) map.flyTo({ center: [p.lon, p.lat], zoom: Math.max(map.getZoom(), 14), offset: centerOffset(), essential: true, duration: reducedMotion.matches ? 0 : 900 });
  if (p && state.routes.length && state.source === "plan") clearResults();
  if (p && reverse) {
    api(`/api/reverse?lat=${p.lat}&lon=${p.lon}`).then((r) => {
      if (state.start !== p || !r.label) return;
      p.label = r.label;
      store.set("start", p);
      renderStart();
    }).catch(() => { /* keep coordinates */ });
  }
}
function renderStart() {
  if (state.mode === "custom") { renderCustomSearch(); return; }
  const p = state.start;
  const q = $("#q");
  if (document.activeElement !== q) q.value = p ? (p.label?.replace(/, (Switzerland|Schweiz)$/, "") || `Pin at ${p.lat.toFixed(4)}, ${p.lon.toFixed(4)}`) : "";
  $("#q-clear").hidden = !p && !q.value;
  updatePlanButton();
}

// ------------------------------------------------------------------ search with suggestions
const q = $("#q");
const nearCenter = () => { const c = map.getCenter(); return `${c.lat.toFixed(4)},${c.lng.toFixed(4)}`; };
new Autocomplete(q, $("#places"), {
  near: nearCenter,
  onInput: () => { $("#q-clear").hidden = !q.value && !state.start; },
  onPick: (p) => {
    // typed coordinates get the name of the place they point at
    const place = { lat: p.lat, lon: p.lon, label: p.coords ? null : p.label };
    if (state.mode === "custom") custom.setStart(place);
    else setStart(place, { reverse: !!p.coords });
  },
});
q.addEventListener("focus", () => { if (q.value) q.select(); });
q.addEventListener("blur", () => setTimeout(() => { if ($("#places").hidden) renderStart(); }, 200));
$("#search").addEventListener("submit", (e) => e.preventDefault());
$("#q-clear").addEventListener("click", () => {
  q.value = "";
  if (state.mode === "custom") custom.clearStart();
  else setStart(null);
  q.focus();
});

// ------------------------------------------------------------------ fabs
// map settings: style and overlays, in a dialog behind the gear in the search bar
const settingsDialog = $("#settings-dialog"), layersPop = $("#layers");
$("#settings-btn").addEventListener("click", () => {
  settingsDialog.showModal();
  layersPop.scrollTop = 0;
});
layersPop.addEventListener("change", () => applyBasemap($("input[name=basemap]:checked").value, $("#hiking").checked, $("#trails").checked));
settingsDialog.addEventListener("click", (e) => { if (e.target === settingsDialog) settingsDialog.close(); });  // tap on the backdrop

$("#locate-btn").addEventListener("click", () => {
  if (!navigator.geolocation) return toast("This browser can't share your location.", { error: true });
  const btn = $("#locate-btn");
  btn.classList.add("is-on");
  navigator.geolocation.getCurrentPosition((pos) => {
    const { latitude: lat, longitude: lon } = pos.coords;
    if (!markers.me) {
      const el = document.createElement("div");
      el.className = "pin-me";
      el.setAttribute("role", "img");
      el.setAttribute("aria-label", "You are here");
      markers.me = new maplibregl.Marker({ element: el }).setLngLat([lon, lat]).addTo(map);
    } else markers.me.setLngLat([lon, lat]);
    map.flyTo({ center: [lon, lat], zoom: Math.max(map.getZoom(), 14.5), offset: centerOffset(), duration: reducedMotion.matches ? 0 : 900 });
    const here = { lat: +lat.toFixed(6), lon: +lon.toFixed(6), label: null };
    if (!state.start) setStart(here, { fly: false, reverse: true });
    else toast("Found you.", { action: "Start here", onAction: () => setStart(here, { fly: false, reverse: true }) });
  }, (err) => {
    btn.classList.remove("is-on");
    toast(err.code === 1 ? "Location is blocked. Allow it in your browser settings." : "Couldn't get your location. Try again outside.", { error: true });
  }, { enableHighAccuracy: true, timeout: 12000, maximumAge: 30000 });
});

// ------------------------------------------------------------------ bottom sheet
const sheet = $("#sheet"), head = $("#sheet-head"), handle = $("#handle"), body = $("#sheet-body");
let snap = "peek";
function snapY(name) {
  const H = sheet.offsetHeight;
  if (name === "full") return 0;
  if (name === "half") return Math.max(0, H - Math.round(window.innerHeight * 0.56));
  return Math.max(0, H - peekHeight());
}
function peekHeight() {
  const panel = $$("[role=tabpanel]").find((p) => !p.hidden);
  const target = $$("[data-peek]", panel).find((el) => el.offsetParent !== null);
  const safeB = Math.max(0, parseFloat(getComputedStyle(body).paddingBottom) - rem(1.5)) || 0;
  if (!target) return rem(11.25) + safeB;
  const bottom = target.getBoundingClientRect().bottom - sheet.getBoundingClientRect().top + body.scrollTop;
  return Math.round(bottom + rem(1) + safeB);
}
function setSnap(name, { animate = true } = {}) {
  if (desktop.matches) { sheet.classList.remove("is-full", "is-peek"); body.style.removeProperty("--body-h"); return; }
  snap = name;
  if (name === "peek") body.scrollTop = 0;
  const y = snapY(name);
  sheet.classList.toggle("is-dragging", !animate);
  sheet.style.setProperty("--sheet-y", `${y}px`);
  sheet.classList.toggle("is-full", name === "full");
  sheet.classList.toggle("is-peek", name === "peek");
  body.style.setProperty("--body-h", `${sheet.offsetHeight - y - head.offsetHeight}px`);
  handle.setAttribute("aria-label", name === "full" ? "Collapse panel" : "Expand panel");
  handle.setAttribute("aria-expanded", String(name !== "peek"));
  if (!animate) setTimeout(() => sheet.classList.remove("is-dragging"), 30);
}
function cycleSnap() { setSnap(snap === "peek" ? "half" : snap === "half" ? "full" : "peek"); }

let drag = null, suppressClick = false;
head.addEventListener("pointerdown", (e) => {
  if (desktop.matches || e.button > 0) return;
  drag = { y0: e.clientY, base: snapY(snap), moved: false, t: performance.now(), lastY: e.clientY, v: 0, id: e.pointerId };
});
head.addEventListener("pointermove", (e) => {
  if (!drag) return;
  const dy = e.clientY - drag.y0;
  if (!drag.moved && Math.abs(dy) < 6) return;
  if (!drag.moved) { drag.moved = true; head.setPointerCapture(drag.id); sheet.classList.add("is-dragging"); }
  const now = performance.now();
  drag.v = (e.clientY - drag.lastY) / Math.max(1, now - drag.t);
  drag.t = now; drag.lastY = e.clientY;
  const y = Math.min(snapY("peek"), Math.max(0, drag.base + dy));
  sheet.style.setProperty("--sheet-y", `${y}px`);
});
const endDrag = (e) => {
  if (!drag) return;
  const d = drag; drag = null;
  sheet.classList.remove("is-dragging");
  if (!d.moved) return;
  suppressClick = true;
  setTimeout(() => (suppressClick = false), 50);
  const y = d.base + (e.clientY - d.y0) + d.v * 180;   // a flick carries on a bit
  const order = ["full", "half", "peek"];
  const best = order.reduce((a, b) => (Math.abs(snapY(a) - y) <= Math.abs(snapY(b) - y) ? a : b));
  setSnap(best);
};
head.addEventListener("pointerup", endDrag);
head.addEventListener("pointercancel", endDrag);
head.addEventListener("click", (e) => { if (suppressClick) { e.stopPropagation(); e.preventDefault(); } }, true);
handle.addEventListener("click", cycleSnap);
addEventListener("resize", () => setSnap(snap, { animate: false }));
desktop.addEventListener("change", () => {
  // switching layout live (rotation, window resize, external screen): reset sheet state and re-fit
  sheet.style.removeProperty("--sheet-y");
  setSnap(desktop.matches ? snap : (state.routes.length ? "half" : "peek"), { animate: false });
  if (state.routes.length) setTimeout(() => fitRoutes(state.routes.map((r) => r.id)), 50);
});
// fields inside a peeking sheet: lift it so the keyboard/focus target is visible
body.addEventListener("focusin", (e) => {
  if (snap === "peek" && !e.target.closest("[data-peek]")) setSnap("half");
});

// tabs
const tabs = $$("[role=tab]");
function showTab(id, { focus = false } = {}) {
  for (const t of tabs) {
    const on = t.getAttribute("aria-controls") === id;
    t.setAttribute("aria-selected", String(on));
    t.tabIndex = on ? 0 : -1;
    $(`#${t.getAttribute("aria-controls")}`).hidden = !on;
    if (on && focus) t.focus();
  }
  if (id === "tab-library") loadLibrary();
  setSnap(snap === "peek" && id === "tab-library" ? "half" : snap);
}
tabs.forEach((t, i) => {
  t.addEventListener("click", () => showTab(t.getAttribute("aria-controls")));
  t.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const next = tabs[(i + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
    showTab(next.getAttribute("aria-controls"), { focus: true });
  });
});

// ------------------------------------------------------------------ plan form
const prefsIds = ["flatness", "trail", "nature"];
const saved = store.get("prefs", { distance: 10, flatness: 50, trail: 50, nature: 50, avoid: false });
const pickedShapes = () => $$("input[name=shape]:checked").map((i) => i.value);
for (const box of $$("input[name=shape]")) {
  box.checked = (saved.shapes || ["loop", "out-and-back", "lollipop"]).includes(box.value);
  box.addEventListener("change", () => {
    if (!pickedShapes().length) box.checked = true;  // at least one shape
    savePrefs();
  });
}
// one size per sport: km for running and cycling, hours for hiking
const sizes = { run: saved.distance || 10, bike: 50, hike: 3, ...store.get("sizes", {}) };
let distance = sizes[state.sport];
function setDistance(value) {
  const c = SPORT[state.sport];
  distance = Math.max(c.min, Math.min(c.max, Math.round(value / c.step) * c.step));
  sizes[state.sport] = distance;
  store.set("sizes", sizes);
  $("#dist-val").textContent = distance;
  const r = $("#distance");
  r.min = c.lo; r.max = c.hi; r.step = c.step;
  r.value = Math.min(c.hi, Math.max(c.lo, distance));
  paintRange(r);
  updatePlanButton();
  savePrefs();
}
function paintRange(r) {
  const pct = ((r.value - r.min) / (r.max - r.min)) * 100;
  r.style.setProperty("--pct", `${pct}%`);
  if (r.dataset.ends) {
    const [lo, hi] = r.dataset.ends.split("|");
    const v = +r.value;
    r.setAttribute("aria-valuetext", v === 50 ? "balanced" : v < 50 ? `towards ${lo.toLowerCase()} (${100 - v}%)` : `towards ${hi.toLowerCase()} (${v}%)`);
  }
}
function savePrefs() {
  store.set("prefs", { distance: sizes.run, avoid: $("#avoid").checked, shapes: pickedShapes(),
    ...Object.fromEntries(prefsIds.map((id) => [id, +$(`#${id}`).value])) });
}
for (const id of prefsIds) {
  const r = $(`#${id}`);
  r.value = saved[id] ?? 50;
  paintRange(r);
  r.addEventListener("input", () => { paintRange(r); savePrefs(); });
}
$("#avoid").checked = !!saved.avoid;
$("#avoid").addEventListener("change", savePrefs);
$("#distance").addEventListener("input", (e) => setDistance(+e.target.value));
$$(".step").forEach((b) => b.addEventListener("click", () => setDistance(distance + +b.dataset.step * SPORT[state.sport].step)));
setDistance(distance);

function updatePlanButton() {
  const btn = $("#plan-btn"), hint = $("#plan-hint");
  $("#plan-label").textContent = state.planning ? "Planning…" : SPORT[state.sport].plan;
  btn.setAttribute("aria-busy", String(state.planning));
  hint.classList.remove("is-error");
  if (state.health && !state.health.ors_key) {
    btn.disabled = true;
    hint.textContent = "Add your free ORS_API_KEY to the .env file to plan loops.";
    hint.classList.add("is-error");
  } else {
    btn.disabled = false;
    hint.textContent = state.start
      ? `Start and finish at ${shortPlace(state.start.label) || "the pin"}. Drag the pin to move it.`
      : "Search a place, tap the map or use your location to set the start.";
  }
}

let planTimer;
$("#plan-btn").addEventListener("click", plan);
async function plan() {
  if (state.planning) return;
  if (!state.start) {
    const hint = $("#plan-hint");
    hint.textContent = "Set a start first: search above or tap the map.";
    hint.classList.add("is-error");
    q.focus();
    return;
  }
  state.planning = true;
  updatePlanButton();
  placeStartMarker();
  $("#planning").hidden = false;
  $("#prefs").hidden = true;
  const t0 = Date.now();
  planTimer = setInterval(() => {
    const s = Math.round((Date.now() - t0) / 1000);
    $("#planning-sub").textContent = s < 4
      ? "Asking OpenRouteService for a few candidates. This takes 5 to 15 seconds."
      : `Scoring candidates for terrain, surface and greenery. ${s} s so far.`;
  }, 1000);
  const p = state.start;
  try {
    const res = await api("/api/plan", {
      method: "POST",
      body: {
        start: `${p.lat},${p.lon}`, start_label: p.label || null, sport: state.sport,
        ...(state.sport === "hike" ? { duration_h: Math.min(24, hike ? hike.totalHours(distance) : distance) } : { distance_km: distance }),
        flatness: +$("#flatness").value / 100, trail_preference: +$("#trail").value / 100,
        nature_preference: +$("#nature").value / 100, candidates: 3, avoid_repeats: $("#avoid").checked,
        shapes: state.sport === "bike" ? ["loop"] : pickedShapes(),
      },
    });
    await showResults(res.routes, {
      title: `${res.routes.length} ${res.routes.length === 1 ? "route" : "routes"} from ${shortPlace(p.label) || "your pin"}`,
      source: "plan", notes: res.notes,
    });
  } catch (err) {
    toast(err.message, { error: true, ms: 8000 });
  } finally {
    clearInterval(planTimer);
    state.planning = false;
    $("#planning").hidden = true;
    $("#prefs").hidden = false;
    $("#planning-sub").textContent = "Asking OpenRouteService for a few candidates. This takes 5 to 15 seconds.";
    updatePlanButton();
    placeStartMarker();
  }
}

// ------------------------------------------------------------------ results
async function showResults(routes, { title, source, notes = [] }) {
  const geos = await Promise.all(routes.map((r) => state.geo[r.id] ? state.geo[r.id] : api(`/api/routes/${r.id}/geojson`)));
  routes.forEach((r, i) => (state.geo[r.id] = geos[i]));
  state.routes = routes;
  state.source = source;
  $("#results-title").textContent = title;
  $("#back-label").textContent = source === "library" ? "Library" : "Settings";
  const note = $("#results-note");
  note.hidden = !notes.length;
  note.textContent = notes.join(" ");
  $("#view-form").hidden = true;
  $("#view-results").hidden = false;
  if ($("#tab-plan").hidden) showTab("tab-plan");
  renderCards();
  if (!desktop.matches) setSnap("half");
  select(routes[0].id, { fit: true });
  $("#results-title").focus({ preventScroll: true });
}
function clearResults() {
  state.routes = [];
  state.selected = null;
  $("#view-results").hidden = true;
  $("#view-form").hidden = false;
  drawRoutes();
  setSnap(snap === "full" ? "half" : snap);
}
$("#back-btn").addEventListener("click", () => {
  const from = state.source;
  clearResults();
  if (from === "library") { showTab("tab-library"); placeStartMarker(); }
  else if (state.start) map.easeTo({ center: [state.start.lon, state.start.lat], offset: centerOffset(), duration: reducedMotion.matches ? 0 : 600 });
});

function cardHTML(r) {
  const m = r.metrics || {};
  const stat = (label, v) => (v == null ? "" : `<div><dt>${label}</dt><dd>${v}%</dd></div>`);
  const flags = [
    r.status === "favorite" ? `<span class="is-fav" title="Favourite">${ICON_STAR}</span>` : "",
    r.status === "one-off" ? `<span title="One-off">${ICON_ONEOFF}</span>` : "",
    r.garmin ? `<span title="On Garmin">${ICON_WATCH}</span>` : "",
  ].join("");
  return `
    <span class="card-main">
      <span class="card-km">${fmt1(m.distance_km ?? 0)}<small> km</small></span>
      <span class="card-gain">+${m.ascent_m ?? 0}<small> m</small></span>
    </span>
    ${r.kind === "custom" ? `<span class="card-kind">${SHAPE_LABEL[r.shape] || (r.loop ? "Loop" : "A to B")}</span>` : `<span class="card-score" title="Match score">${Math.round(r.score ?? 0)}</span>`}
    <dl class="card-stats">${r.sport && r.sport !== "run" && m.time_min ? `<div><dt>time</dt><dd class="card-time">${fmtTime(m.time_min)}</dd></div>` : ""}${m.difficulty ? `<div><dt>grade</dt><dd title="${esc(m.difficulty.label)}">T${m.difficulty.sac}</dd></div>` : ""}${r.sport === "bike" ? `${stat("main rd", m.busy_road_pct)}${stat("bike lane", m.cycle_path_pct)}${stat("green", m.green_pct)}` : `${stat("trail", m.trail_pct)}${stat("green", m.green_pct)}${stat("quiet", m.quiet_pct)}`}${m.repeat_pct ? stat("repeat", m.repeat_pct) : ""}</dl>
    <span class="card-name">${r.kind !== "custom" && r.shape ? `<span class="shape-tag">${esc(SHAPE_LABEL[r.shape] || r.shape)}</span>` : ""}${flags ? `<span class="card-flags">${flags}</span>` : ""}${esc(r.name)}</span>`;
}
function cardLabel(r) {
  const m = r.metrics || {};
  const parts = [`${fmt1(m.distance_km ?? 0)} km`, `${m.ascent_m ?? 0} m climbing`];
  if (r.sport && r.sport !== "run" && m.time_min) parts.push(`about ${fmtTime(m.time_min)}`);
  if (m.difficulty) parts.push(m.difficulty.label);
  const keys = r.sport === "bike"
    ? [["busy_road_pct", "on main roads without a cycle lane"], ["cycle_path_pct", "on cycle paths or lanes"], ["green_pct", "green"], ["repeat_pct", "repeated"]]
    : [["trail_pct", "trail"], ["green_pct", "green"], ["quiet_pct", "quiet"], ["repeat_pct", "repeated"]];
  for (const [k, l] of keys) if (m[k] != null) parts.push(`${m[k]}% ${l}`);
  if (r.kind !== "custom") parts.push(`score ${Math.round(r.score ?? 0)}`);
  return `${SHAPE_LABEL[r.shape] && r.kind !== "custom" ? `${SHAPE_LABEL[r.shape]}, ` : ""}${r.name}: ${parts.join(", ")}`;
}
function renderCards() {
  const wrap = $("#cards");
  wrap.innerHTML = "";
  for (const r of state.routes) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "card";
    b.setAttribute("role", "option");
    b.dataset.id = r.id;
    b.setAttribute("aria-label", cardLabel(r));
    b.innerHTML = cardHTML(r);
    b.addEventListener("click", () => select(r.id));
    wrap.append(b);
  }
  syncCards();
}
function syncCards() {
  for (const c of $$(".card")) {
    const on = c.dataset.id === state.selected;
    c.setAttribute("aria-selected", String(on));
    c.tabIndex = on ? 0 : -1;
  }
}
$("#cards").addEventListener("keydown", (e) => {
  if (!["ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp"].includes(e.key)) return;
  e.preventDefault();
  const i = state.routes.findIndex((r) => r.id === state.selected);
  const n = state.routes[(i + (e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : -1) + state.routes.length) % state.routes.length];
  select(n.id, { scrollCard: true });
  $(`.card[data-id="${n.id}"]`)?.focus({ preventScroll: true });  // a native focus scroll would cancel ours
});
// swiping the cards selects the one that snaps into place
let scrollTimer, programmaticScroll = false;
$("#cards").addEventListener("scroll", () => {
  if (desktop.matches) return;
  clearTimeout(scrollTimer);
  scrollTimer = setTimeout(() => {
    if (programmaticScroll) { programmaticScroll = false; return; }
    const wrap = $("#cards"), left = wrap.getBoundingClientRect().left + rem(1);
    const best = $$(".card", wrap).reduce((a, c) => (Math.abs(c.getBoundingClientRect().left - left) < Math.abs(a.getBoundingClientRect().left - left) ? c : a));
    if (best && best.dataset.id !== state.selected) select(best.dataset.id);
  }, 110);
}, { passive: true });

function select(id, { fit = false, scrollCard = false } = {}) {
  state.selected = id;
  syncCards();
  if (scrollCard) {
    const c = $(`.card[data-id="${id}"]`);
    if (c) {
      programmaticScroll = !desktop.matches;
      const wrap = $("#cards");
      if (desktop.matches) c.scrollIntoView({ block: "nearest" });
      else wrap.scrollTo({ left: c.offsetLeft - wrap.offsetLeft - rem(1), behavior: reducedMotion.matches ? "auto" : "smooth" });
    }
  }
  drawRoutes();
  renderDetail();
  if (fit) fitRoutes(state.routes.map((r) => r.id));
}

function bboxOf(ids) {
  let b = null;
  for (const id of ids) {
    const bb = state.geo[id]?.properties?.bbox;
    if (!bb) continue;
    b = b ? [Math.min(b[0], bb[0]), Math.min(b[1], bb[1]), Math.max(b[2], bb[2]), Math.max(b[3], bb[3])] : [...bb];
  }
  return b;
}
function fitRoutes(ids) {
  const b = bboxOf(ids);
  if (!b) return;
  map.fitBounds([[b[0], b[1]], [b[2], b[3]]], { padding: mapPadding(), duration: reducedMotion.matches ? 0 : 800, maxZoom: 16 });
}

function drawRoutes() {
  if (!mapReady) return;
  const others = [];
  for (const r of state.routes) {
    if (r.id === state.selected) continue;
    const coords = [];
    for (const f of state.geo[r.id]?.features || []) coords.push(...(coords.length ? f.geometry.coordinates.slice(1) : f.geometry.coordinates));
    if (coords.length) others.push({ type: "Feature", properties: { id: r.id }, geometry: { type: "LineString", coordinates: coords } });
  }
  map.getSource("others").setData({ type: "FeatureCollection", features: others });
  const sel = state.selected && state.geo[state.selected];
  map.getSource("sel").setData(sel || { type: "FeatureCollection", features: [] });
  const selCoords = [];
  for (const f of sel?.features || []) selCoords.push(...(selCoords.length ? f.geometry.coordinates.slice(1) : f.geometry.coordinates));
  layers?.setRoute(sel ? selCoords : null);

  markers.km.forEach((m) => m.remove());
  markers.km = [];
  if (sel) {
    const all = sel.properties.km_markers || [];
    const every = all.length > 24 ? 5 : all.length > 12 ? 2 : 1;
    for (const [km, lon, lat] of all) {
      if (km % every) continue;
      const el = document.createElement("div");
      el.className = "pin-km";
      el.textContent = `${km} km`;
      el.setAttribute("aria-hidden", "true");
      markers.km.push(new maplibregl.Marker({ element: el }).setLngLat([lon, lat]).addTo(map));
    }
    // during "library" browsing the start pin follows the shown route
    if (state.source === "library" && state.mode === "loop") {
      const s = state.routes.find((r) => r.id === state.selected)?.start;
      if (s) { state.start = { lat: s.lat, lon: s.lon, label: s.label }; placeStartMarker(); renderStart(); }
    }
  }
  hideScrub();
}

// ------------------------------------------------------------------ detail: profile, legend, actions
const profile = new Profile($("#profile"), {
  onScrub: (t) => {
    const [km, ele, lon, lat, cls] = t;
    $("#readout").innerHTML = `<b>${fmt1(km)} km</b>${ele != null ? `, <b>${Math.round(ele)} m</b>` : ""}: ${(SURFACE_LABEL[cls] || "unknown surface").toLowerCase()}`;
    if (!markers.scrub) {
      const el = document.createElement("div");
      el.className = "pin-scrub";
      el.setAttribute("aria-hidden", "true");
      markers.scrub = new maplibregl.Marker({ element: el }).setLngLat([lon, lat]).addTo(map);
    } else markers.scrub.setLngLat([lon, lat]).addTo(map);
  },
  onLeave: hideScrub,
});
const SURFACE_LABEL = { roadside: "Next to a busy road", paved: "Quiet street or paved path", paved_green: "Paved, in nature",
  gravel: "Gravel", trail: "Trail / dirt", unknown: "Unknown surface" };
function hideScrub() {
  markers.scrub?.remove();
  $("#readout").textContent = "Drag across the chart to follow the route";
}

function current() { return state.routes.find((r) => r.id === state.selected); }

/** The elevation chart and the route buttons are shared by both modes: move them into place.
 *  A custom route has its editing buttons between the two and the stop list below. */
function placeDetail() {
  const m = state.mode === "custom" ? "custom" : "loop";
  for (const [id, slot] of [["#detail", `#detail-slot-${m}`], ["#detail-actions", `#actions-slot-${m}`]]) {
    const el = $(id), into = $(slot);
    if (el.parentElement !== into) into.append(el);
    el.hidden = !current();
  }
}

function renderDetail() {
  placeDetail();
  const r = current();
  const g = r && state.geo[r.id];
  if (!r || !g) { hike?.update(null); return; }
  profile.setTrack(g.properties.profile_track || []);
  const m = r.metrics || {};
  $("#profile").setAttribute("aria-label", `Elevation profile: ${m.ascent_m ?? 0} m up and ${m.descent_m ?? 0} m down over ${fmt1(m.distance_km ?? 0)} km. Use the arrow keys to follow the route on the map.`);
  $("#legend").innerHTML = (g.properties.surface_legend || [])
    .filter((x) => x.km > 0)
    .map((x) => `<li><i style="--c:${SURFACE_COLORS[x.class] || SURFACE_COLORS.unknown}"></i>${esc(SURFACE_LABEL[x.class] || x.label)} <b>${x.pct}%</b></li>`)
    .join("");
  $("#gpx-btn").href = `/api/routes/${r.id}/export/gpx`;
  $("#fit-btn").href = `/api/routes/${r.id}/export/fit`;
  $("#gpx-btn").setAttribute("aria-label", `Download GPX of ${r.name}`);
  $("#fit-btn").setAttribute("aria-label", `Download FIT of ${r.name}`);
  $("#fav-btn").setAttribute("aria-pressed", String(r.status === "favorite"));
  $("#oneoff-btn").setAttribute("aria-pressed", String(r.status === "one-off"));
  $("#garmin-label").textContent = r.garmin ? "Open in Garmin Connect" : "Send to Garmin";
  $("#garmin-result").hidden = true;
  hike?.update(r, g);
}

function replaceRoute(updated) {
  state.routes = state.routes.map((r) => (r.id === updated.id ? updated : r));
  const card = $(`.card[data-id="${updated.id}"]`);
  if (card) { card.innerHTML = cardHTML(updated); card.setAttribute("aria-label", cardLabel(updated)); }
  if (state.source === "library" && state.routes.length === 1) $("#results-title").textContent = updated.name;
  if (state.mode === "custom") renderCustomCard();
  renderDetail();
}

async function setStatus(status) {
  const r = current();
  if (!r) return;
  const next = r.status === status ? "unmarked" : status;
  try {
    replaceRoute(await api(`/api/routes/${r.id}`, { method: "PATCH", body: { status: next } }));
    toast(next === "favorite" ? "Saved as favourite." : next === "one-off" ? "Saved as one-off." : "Removed the mark.");
  } catch (err) { toast(err.message, { error: true }); }
}
$("#fav-btn").addEventListener("click", () => setStatus("favorite"));
$("#oneoff-btn").addEventListener("click", () => setStatus("one-off"));

const renameDialog = $("#rename-dialog");
$("#rename-btn").addEventListener("click", () => {
  const r = current();
  if (!r) return;
  $("#rename-input").value = r.name;
  renameDialog.returnValue = "";
  renameDialog.showModal();
  $("#rename-input").select();
});
renameDialog.addEventListener("close", async () => {
  const r = current();
  const name = $("#rename-input").value.trim();
  if (renameDialog.returnValue !== "save" || !r || !name || name === r.name) return;
  try {
    replaceRoute(await api(`/api/routes/${r.id}`, { method: "PATCH", body: { name } }));
    toast("Name saved.");
  } catch (err) { toast(err.message, { error: true }); }
});

const garminDialog = $("#garmin-dialog");
$("#garmin-btn").addEventListener("click", () => {
  const r = current();
  if (!r) return;
  if (r.garmin?.url) { window.open(r.garmin.url, "_blank", "noopener"); return; }
  $("#garmin-name").textContent = r.name;
  garminDialog.returnValue = "";
  garminDialog.showModal();
});
garminDialog.addEventListener("close", async () => {
  if (garminDialog.returnValue !== "send") return;
  const r = current();
  const btn = $("#garmin-btn"), out = $("#garmin-result");
  btn.disabled = true;
  $("#garmin-label").textContent = "Sending to Garmin…";
  try {
    const res = await api(`/api/routes/${r.id}/garmin`, { method: "POST", body: { force: false } });
    out.hidden = false;
    if (res.ok) {
      out.innerHTML = `Sent as <b>${esc(res.name || r.name)}</b>. <a href="${esc(res.url)}" target="_blank" rel="noopener">Open in Garmin Connect</a>`;
      replaceRoute(await api(`/api/routes/${r.id}`));
      out.hidden = false;
    } else {
      const steps = Array.isArray(res.manual_steps) ? res.manual_steps : res.manual_steps ? String(res.manual_steps).split(/\n+/).filter(Boolean) : [];
      out.innerHTML = `${esc(res.message || "Upload didn't work.")} The FIT and GPX files are ready, so you can import the course yourself:` +
        (steps.length ? `<ol>${steps.map((s) => `<li>${esc(s.replace(/^\s*\d+[.)]\s*/, ""))}</li>`).join("")}</ol>` : "");
    }
  } catch (err) {
    out.hidden = false;
    out.textContent = err.message;
  } finally {
    btn.disabled = false;
    $("#garmin-label").textContent = current()?.garmin ? "Open in Garmin Connect" : "Send to Garmin";
  }
});

// ------------------------------------------------------------------ library
let libraryAll = [];
async function loadLibrary() {
  const filter = $("input[name=lib-filter]:checked").value;
  const group = $("#lib-group").value;
  const params = new URLSearchParams({ limit: "200" });
  if (filter === "favorite" || filter === "one-off") params.set("status", filter);
  if (filter === "garmin") params.set("garmin", "true");
  if (group.startsWith("region:")) params.set("region", group.slice(7));
  if (group.startsWith("tag:")) params.set("tag", group.slice(4));
  try {
    const [rows, all] = await Promise.all([
      api(`/api/routes?${params}`),
      libraryAll.length ? libraryAll : api("/api/routes?limit=200"),
    ]);
    libraryAll = all;
    renderGroups();
    const shown = filter === "saved" ? rows.filter((r) => r.status || r.garmin) : rows;
    renderLibrary(shown, filter);
  } catch (err) {
    toast(err.message, { error: true });
  }
}
function renderGroups() {
  const sel = $("#lib-group"), cur = sel.value;
  const regions = [...new Set(libraryAll.map((r) => r.region).filter(Boolean))].sort();
  const tags = [...new Set(libraryAll.flatMap((r) => r.tags || []))].sort();
  sel.innerHTML = `<option value="">Any region or tag</option>` +
    (regions.length ? `<optgroup label="Region">${regions.map((x) => `<option value="region:${esc(x)}">${esc(x)}</option>`).join("")}</optgroup>` : "") +
    (tags.length ? `<optgroup label="Tag">${tags.map((x) => `<option value="tag:${esc(x)}">${esc(x)}</option>`).join("")}</optgroup>` : "");
  sel.value = cur;
  sel.disabled = !regions.length && !tags.length;
}
function renderLibrary(rows, filter) {
  const ul = $("#library"), empty = $("#library-empty");
  ul.innerHTML = rows.map((r) => {
    const m = r.metrics || {};
    const date = r.created_at ? new Date(r.created_at).toLocaleDateString("en-GB", { day: "numeric", month: "short" }) : "";
    const flags = [
      r.status === "favorite" ? `<span class="is-fav" title="Favourite">${ICON_STAR}</span>` : "",
      r.status === "one-off" ? `<span title="One-off">${ICON_ONEOFF}</span>` : "",
      r.garmin ? `<span title="On Garmin">${ICON_WATCH}</span>` : "",
    ].join("");
    const label = `${r.name}, ${fmt1(m.distance_km ?? 0)} km, ${m.ascent_m ?? 0} m climbing${r.status === "favorite" ? ", favourite" : r.status === "one-off" ? ", one-off" : ""}${r.garmin ? ", on Garmin" : ""}`;
    return `<li class="lib-row"><button type="button" class="lib-item${r.id === state.selected ? " is-current" : ""}" data-id="${r.id}" aria-label="${esc(label)}">
      <span class="lib-name">${esc(r.name)}</span>
      <span class="lib-flags" aria-hidden="true">${flags}</span>
      <span class="lib-meta" aria-hidden="true">${r.sport && r.sport !== "run" ? `<span class="lib-sport">${SPORT[r.sport]?.label || ""}, </span>` : ""}${fmt1(m.distance_km ?? 0)} km, +${m.ascent_m ?? 0} m${date ? `, ${date}` : ""}${r.region ? `, ${esc(r.region)}` : ""}</span>
    </button><button type="button" class="lib-del" data-id="${r.id}" aria-label="Delete ${esc(r.name)}" title="Delete">${ICON_TRASH}</button></li>`;
  }).join("");
  const msgs = {
    saved: "Nothing saved yet. Plan a loop and mark it as favourite or one-off to keep it here.",
    favorite: "No favourites yet. Tap Favourite on a loop you'd run again.",
    "one-off": "No one-offs yet.",
    garmin: "No routes on your Garmin yet.",
    all: "No routes yet. Plan your first loop.",
  };
  empty.hidden = rows.length > 0;
  empty.textContent = msgs[filter] || msgs.all;
  for (const b of $$(".lib-del", ul)) {
    b.addEventListener("click", () => askDelete(rows.find((x) => x.id === b.dataset.id)));
  }
  for (const b of $$(".lib-item", ul)) {
    b.addEventListener("click", () => {
      const r = rows.find((x) => x.id === b.dataset.id);
      if (r.sport && r.sport !== state.sport) setSport(r.sport, { quiet: true });
      if (r.kind === "custom") {
        setMode("custom", { keep: true });
        custom.open(r);
        showRoute(r, { fit: true }).catch((err) => toast(err.message, { error: true }));
        showTab("tab-plan");
        return;
      }
      if (state.mode !== "loop") setMode("loop");
      showResults([r], { title: r.name, source: "library" }).catch((err) => toast(err.message, { error: true }));
    });
  }
}
const deleteDialog = $("#delete-dialog");
let deleting = null;
function askDelete(r) {
  if (!r) return;
  deleting = r;
  $("#delete-name").textContent = r.name;
  $("#delete-garmin").hidden = !r.garmin;
  deleteDialog.returnValue = "";
  deleteDialog.showModal();
}
deleteDialog.addEventListener("close", async () => {
  const r = deleting;
  deleting = null;
  if (deleteDialog.returnValue !== "delete" || !r) return;
  try {
    await api(`/api/routes/${r.id}`, { method: "DELETE" });
    libraryAll = libraryAll.filter((x) => x.id !== r.id);
    if (state.routes.some((x) => x.id === r.id)) {
      // it is on the map: take it off
      if (state.mode === "custom") { custom.forget(r.id); showRoute(null); }
      else if (state.source === "library") clearResults();
      else { state.routes = state.routes.filter((x) => x.id !== r.id); state.selected = state.routes[0]?.id || null; renderCards(); drawRoutes(); renderDetail(); }
    }
    toast(`Deleted ${r.name}.`);
    loadLibrary();
  } catch (err) { toast(err.message, { error: true }); }
});
$$("input[name=lib-filter]").forEach((i) => i.addEventListener("change", loadLibrary));
$("#lib-group").addEventListener("change", loadLibrary);

// ------------------------------------------------------------------ modes: auto loop / custom route
function setMode(mode, { keep = false } = {}) {
  if (mode !== "loop" && mode !== "custom") mode = "loop";
  if (state.mode !== mode) {
    modeViews[state.mode] = { routes: state.routes, selected: state.selected, source: state.source };
    state.mode = mode;
    store.set("mode", mode);
    const v = keep ? { routes: [], selected: null, source: mode === "custom" ? "custom" : "plan" } : modeViews[mode];
    state.routes = v.routes;
    state.selected = v.selected;
    state.source = v.source;
  }
  $(`input[name=mode][value=${mode}]`).checked = true;
  const isCustom = mode === "custom";
  $("#view-custom").hidden = !isCustom;
  $("#view-form").hidden = isCustom || state.routes.length > 0;
  $("#view-results").hidden = isCustom || state.routes.length === 0;
  if (isCustom) { custom.activate(); renderCustomCard(); } else custom.deactivate();
  placeStartMarker();
  renderStart();
  drawRoutes();
  renderDetail();
  if (!isCustom && state.routes.length) renderCards();
  setSnap(snap, { animate: false });
}
$$("input[name=mode]").forEach((r) => r.addEventListener("change", () => setMode(r.value)));

function renderCustomCard() {
  const r = state.mode === "custom" && current();
  const box = $("#custom-card");
  box.hidden = !r;
  box.innerHTML = r ? `<div class="card" aria-selected="true" aria-label="${esc(cardLabel(r))}">${cardHTML(r)}</div>` : "";
}

/** Show one custom route (or none) on the map and in the sheet. */
async function showRoute(route, { fit = false, fresh = false, notes = [] } = {}) {
  if (!route) {
    state.routes = [];
    state.selected = null;
    drawRoutes();
    renderCustomCard();
    renderDetail();
    $("#custom-note").hidden = true;
    return;
  }
  if (fresh || !state.geo[route.id]) state.geo[route.id] = await api(`/api/routes/${route.id}/geojson`);
  if (state.mode !== "custom") return;
  state.routes = [route];
  state.source = "custom";
  if (snap === "peek") setSnap("half");   // first, so the fit leaves room for the sheet
  select(route.id, { fit });
  renderCustomCard();
  const note = $("#custom-note");
  note.hidden = !notes.length;
  note.textContent = notes.join(" ");
  announce(`Route ready: ${cardLabel(route)}`);
}

function renderCustomSearch() {
  if (!custom) return;
  if (document.activeElement !== q) q.value = custom.startLabel().replace(/, (Switzerland|Schweiz)$/, "");
  $("#q-clear").hidden = !q.value;
}

function customPrefs() {
  return {
    flatness: +$("#flatness").value / 100, trail_preference: +$("#trail").value / 100,
    nature_preference: +$("#nature").value / 100, avoid_repeats: $("#avoid").checked,
    sport: state.sport,
  };
}

// ------------------------------------------------------------------ sport
const SPORT_ICON = Object.fromEntries($$(".sport-menu label").map((l) => [$("input", l).value, $("svg", l).outerHTML]));
const sportBtn = $("#sport-btn"), sportMenu = $("#sport-menu");
function setSport(sport, { quiet = false } = {}) {
  if (!SPORT[sport]) sport = "run";
  const changed = sport !== state.sport;
  state.sport = sport;
  store.set("sport", sport);
  const c = SPORT[sport];
  $(`input[name=sport][value=${sport}]`).checked = true;
  $("#sport-icon").innerHTML = SPORT_ICON[sport] || "";
  sportBtn.setAttribute("aria-label", `Sport: ${c.label.toLowerCase()}. Change sport`);
  $("#dist-label").textContent = sport === "hike" ? "Time" : "Distance";
  $("#dist-unit").textContent = c.unit;
  $("#distance-sr").textContent = sport === "hike" ? "Time in hours" : "Distance in km";
  $("#dist-min").textContent = `${c.lo} ${c.unit}`;
  $("#dist-max").textContent = `${c.hi} ${c.unit}`;
  $("#pref-trail").hidden = sport === "bike";     // a road bike stays on tarmac
  $("#shape-pick").hidden = sport === "bike";
  setDistance(sizes[sport]);
  hike?.refresh();
  if (!changed || quiet) return;
  if (state.mode === "loop" && state.routes.length && state.source === "plan") clearResults();
  if (state.mode === "custom") custom?.reroute();   // same stops, the other sport's ways
  announce(`${c.label}.`);
  setSnap(snap, { animate: false });
}
function closeSportMenu() { sportMenu.hidden = true; sportBtn.setAttribute("aria-expanded", "false"); }
sportBtn.addEventListener("click", () => {
  const open = sportMenu.hidden;
  sportMenu.hidden = !open;
  sportBtn.setAttribute("aria-expanded", String(open));
  if (open) $("input:checked", sportMenu)?.focus({ preventScroll: true });
});
sportMenu.addEventListener("change", (e) => { if (e.target.name === "sport") setSport(e.target.value); });
sportMenu.addEventListener("click", (e) => { if (e.target.closest("label")) setTimeout(closeSportMenu, 120); });
sportMenu.addEventListener("keydown", (e) => { if (e.key === "Escape" || e.key === "Enter") { closeSportMenu(); sportBtn.focus(); } });
document.addEventListener("pointerdown", (e) => { if (!sportMenu.hidden && !e.target.closest("#sport-menu, #sport-btn")) closeSportMenu(); });

// ------------------------------------------------------------------ boot
const draw = initDraw({
  map, $, toast, store, announce,
  beforeDraw() {
    if (settingsDialog.open) settingsDialog.close();
    document.querySelectorAll(".maplibregl-popup").forEach((p) => p.remove());
    if (!desktop.matches) setSnap("peek");
  },
  useDrawing(result) {
    if (state.mode !== "custom") setMode("custom", { keep: true });
    else showRoute(null);
    if ($("#tab-plan").hidden) showTab("tab-plan");
    custom.loadDrawn(result.stops, result.mode);
  },
});
custom = initCustom({
  map, state, api, toast, store, esc, $, announce, reducedMotion, centerOffset, nearCenter, onMarker,
  prefs: customPrefs,
  showRoute,
  renderSearch: renderCustomSearch,
  resnap: (to) => setSnap(to && snap === "peek" ? to : snap, { animate: !!to }),
});
layers = initLayers({
  map, $, api, store, toast, esc, centerOffset,
  isCustom: () => state.mode === "custom",
  usePlace(place) {
    if (state.mode === "custom") custom.addPlace(place);
    else setStart(place, { fly: false, reverse: !place.label });
  },
  onNearbyChange: () => setSnap(snap, { animate: false }),
});
hike = initHike({ map, state, api, store, toast, esc, $, profile, fmtTime, centerOffset, layers });
applyBasemap(store.get("basemap", "outdoor"), store.get("hiking", false), store.get("trails", true));
setSport(state.sport, { quiet: true });
setMode(state.mode);
updatePlanButton();
setSnap("peek", { animate: false });
document.fonts?.ready.then(() => setSnap(snap, { animate: false }));
api("/api/health").then((h) => { state.health = h; updatePlanButton(); }).catch(() => {});
window.trailplanner = { map, state, mapPadding, draw };  // handy from the browser console
