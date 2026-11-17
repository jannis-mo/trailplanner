// Optional map layers, each a simple toggle in the layers menu:
//   sights     viewpoints, castles, lakes, parks ... (holiday mode)
//   amenities  public toilets and drinking water
//   huts       places to sleep on a multi-day hike (mountain huts, youth hostels) and places
//              that only serve food and drink (restaurants, cafés, mountain inns)
//   lit        ways with street lights, for runs after dark
// Data comes from GET /api/mapdata/{layer}?bbox=... (offline index in Switzerland, Overpass +
// Wikipedia elsewhere). Places close to the shown route are highlighted and listed under it.

const KIND_COLORS = {
  viewpoint: "#e65100", peak: "#5d4037", water: "#1565c0", swim: "#00838f",
  park: "#2e7d32", historic: "#6a1b9a", attraction: "#ad1457",
  toilets: "#37474f", "water-tap": "#0288d1",
  hut: "#c62828", hostel: "#c62828", inn: "#c62828", hut_unconfirmed: "#e57373", food: "#00897b",
};
// one data layer, several toggles in the settings: which kinds each toggle shows
const SUBS = {
  amenities: { toilets: (k) => k === "toilets", water: (k) => k !== "toilets" },
  huts: { sleep: (k) => k !== "food", food: (k) => k === "food" },
};
const SUB_NAMES = { toilets: "toilets", water: "drinking water", sleep: "huts and hostels", food: "restaurants" };
const MIN_ZOOM = { sights: 10.5, amenities: 12, huts: 10, lit: 13 };
// Largest box (degrees) the server answers per layer (mapdata.MAX_SPAN_DEG). A wide screen
// shows more than that: the request is then cut to this size around the visible centre and
// loaded again as you pan.
const MAX_SPAN = { sights: 0.6, amenities: 0.35, huts: 0.6, lit: 0.16 };
const LAYER_NAMES = { sights: "sights", amenities: "toilets and drinking water", huts: "huts and restaurants", lit: "lit streets" };
const ON_ROUTE_M = { sights: 350, amenities: 150, huts: 400 };   // "on the way"
const DETOUR_M = 1500;                                // "a short detour away" (notable sights only)
const EMPTY = { type: "FeatureCollection", features: [] };

// Wikipedia geosearch, called from the browser, fills the sights layer where OpenStreetMap data
// is thin or Overpass is down (abroad). Articles are kept only when their short description
// says what kind of place they are; towns, stations, companies etc. are dropped.
const WIKI_LANGS = ["en", "de", "fr", "it", "es", "nl"];
const WIKI_KINDS = [
  ["historic", /castle|burg\b|schloss|ruin|ch[âa]teau|castello|\bfort\b|fortress|festung|monastery|kloster|abbey|abtei|abbaye|cathedral|kathedrale|cathédrale|münster|monument|denkmal|palace|palast|palazzo|\btower\b|turm\b|\btour\b|bridge|brücke|\bpont\b|\bponte\b|archaeolog|archäolog|archéolog|old town|altstadt|basili/i],
  ["water", /\blake\b|\bsee\b|stausee|waterfall|wasserfall|\blac\b|\blago\b|cascade|cascata|reservoir|\bpond\b|weiher|glacier|gletscher|ghiacciaio/i],
  ["peak", /mountain|\bberg\b|gipfel|\bpeak\b|summit|sommet|\bhill\b|hügel|montagne|\bmonte\b|\bmont\b|aiguille|\bpass\b|\bcol\b|aussichts|viewpoint|belvédère|belvedere/i],
  ["park", /\bpark\b|\bparc\b|garden|garten|jardin|giardino|nature reserve|naturschutz|réserve|riserva|\bforest\b|\bwald\b|forêt|gorge|schlucht|\bisland\b|\binsel\b|\bîle\b|\bisola\b|\bcave\b|höhle|grotte|\bvalley\b|\btal\b|vallée|beach|strand|plage|spiaggia|peninsula|halbinsel|\bmoor\b|wetland/i],
];
const WIKI_SKIP = /municipal|gemeinde|commune|comune|\bvillage\b|\bdorf\b|ortsteil|ortschaft|stadtteil|district|bezirk|kanton|canton|railway|bahnhof|\bgare\b|station|company|unternehmen|entreprise|school|schule|école|football|fussball|fußball|stadium|stadion|stade|\bstreet\b|strasse|straße|airport|flughafen|aéroport|hospital|spital|hôpital|politician|olympi|édition|tournament|election/i;
const WIKI_LABELS = { historic: "Castle, ruin or monument", water: "Lake or waterfall", peak: "Summit", park: "Park or nature reserve" };

async function wikiSights(box, lang, signal) {
  const [w, s, e, n] = box;
  const lat = (s + n) / 2, lon = (w + e) / 2;
  const radius = Math.round(Math.max(500, Math.min(10000, 0.5 * Math.hypot((e - w) * 111320 * Math.cos(lat * Math.PI / 180), (n - s) * 110540))));
  const params = new URLSearchParams({ action: "query", format: "json", formatversion: "2", origin: "*", generator: "geosearch",
    ggscoord: `${lat.toFixed(5)}|${lon.toFixed(5)}`, ggsradius: String(radius), ggslimit: "50",
    prop: "coordinates|description|pageimages", colimit: "50", piprop: "thumbnail", pithumbsize: "240", pilimit: "50" });
  const wl = WIKI_LANGS.includes(lang) ? lang : "en";
  const res = await fetch(`https://${wl}.wikipedia.org/w/api.php?${params}`, { signal });
  if (!res.ok) throw new Error(`Wikipedia answered ${res.status}`);
  const out = [];
  for (const page of (await res.json()).query?.pages || []) {
    const c = page.coordinates?.[0], text = page.description || "";
    if (!c || !text || WIKI_SKIP.test(text)) continue;
    const kind = WIKI_KINDS.find(([, re]) => re.test(text))?.[0];
    if (!kind) continue;
    out.push({ type: "Feature", geometry: { type: "Point", coordinates: [c.lon, c.lat] },
      properties: { kind, label: WIKI_LABELS[kind], name: page.title, rank: 2, wikipedia: `${wl}:${page.title}`,
        description: text, thumbnail: page.thumbnail?.source || null } });
  }
  return out;
}

/** OSM places plus the Wikipedia ones OSM does not already have (same article, or within 120 m). */
function mergeSights(osm, wiki) {
  const titles = new Set(osm.map((f) => String(f.properties.wikipedia || "").split(":").slice(1).join(":").toLowerCase()).filter(Boolean));
  const extra = wiki.filter((w) => {
    if (titles.has(w.properties.name.toLowerCase())) return false;
    const [lon, lat] = w.geometry.coordinates, kx = 111320 * Math.cos(lat * Math.PI / 180);
    return !osm.some((f) => Math.hypot((f.geometry.coordinates[0] - lon) * kx, (f.geometry.coordinates[1] - lat) * 110540) < 120);
  });
  return [...osm, ...extra];
}

/** Distance in metres from a point to a polyline, and how far along the line (km) that is. */
function toRoute(lon, lat, line) {
  const kx = 111320 * Math.cos(lat * Math.PI / 180), ky = 110540;
  let best = Infinity, bestKm = 0, run = 0;
  for (let i = 1; i < line.length; i++) {
    const ax = (line[i - 1][0] - lon) * kx, ay = (line[i - 1][1] - lat) * ky;
    const bx = (line[i][0] - lon) * kx, by = (line[i][1] - lat) * ky;
    const dx = bx - ax, dy = by - ay, len2 = dx * dx + dy * dy;
    const t = len2 ? Math.max(0, Math.min(1, -(ax * dx + ay * dy) / len2)) : 0;
    const d = Math.hypot(ax + t * dx, ay + t * dy), seg = Math.sqrt(len2);
    if (d < best) { best = d; bestKm = (run + t * seg) / 1000; }
    run += seg;
  }
  return { m: best, km: bestKm };
}

export function initLayers(ctx) {
  const { map, $, api, store, toast, esc } = ctx;
  // toilets / drinking water, and huts / restaurants, are two toggles on one data layer each (SUBS)
  const show = {
    toilets: store.get("layer.toilets", store.get("layer.amenities", false)), water: store.get("layer.water", store.get("layer.amenities", false)),
    sleep: store.get("layer.sleep", false), food: store.get("layer.food", false),
  };
  const anyOn = (layer) => Object.keys(SUBS[layer]).some((k) => show[k]);
  const on = { sights: store.get("layer.sights", false), amenities: anyOn("amenities"), huts: anyOn("huts"), lit: store.get("layer.lit", false) };
  const data = { sights: EMPTY, amenities: EMPTY, huts: EMPTY, lit: EMPTY };
  const loaded = { sights: null, amenities: null, huts: null, lit: null };   // bbox the data covers
  const pending = { sights: null, amenities: null, huts: null, lit: null };
  const wanted = (layer, kind) => !SUBS[layer] || Object.entries(SUBS[layer]).some(([k, test]) => show[k] && test(kind));
  const complained = {};
  let route = null;       // [[lon, lat], ...] of the shown route, thinned
  let popup = null;
  let ready = false;
  const lang = (navigator.language || "en").split("-")[0];

  // ---------------------------------------------------------------- map layers
  function setup() {
    if (ready) return;
    ready = true;
    for (const id of ["lit", "poi-amenities", "poi-huts", "poi-sights"]) map.addSource(id, { type: "geojson", data: EMPTY });
    const below = map.getLayer("others-line") ? "others-line" : undefined;   // lit ways sit under the routes
    // light on a dark edge: plain yellow vanishes among the yellow roads of the outdoor map
    map.addLayer({ id: "lit-glow", type: "line", source: "lit", layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#1a237e", "line-width": ["interpolate", ["linear"], ["zoom"], 12, 3, 16, 7.5], "line-opacity": 0.85 } }, below);
    map.addLayer({ id: "lit-line", type: "line", source: "lit", layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#ffee58", "line-width": ["interpolate", ["linear"], ["zoom"], 12, 1.2, 16, 3.2] } }, below);

    const kindColor = (fallback) => ["match", ["get", "kind"],
      ...Object.entries(KIND_COLORS).flatMap(([k, c]) => [k === "water-tap" ? "__tap" : k, c]), fallback];
    map.addLayer({ id: "poi-amenities", type: "circle", source: "poi-amenities",
      paint: { "circle-radius": ["case", ["boolean", ["get", "near"], false], 7, 5],
        "circle-color": ["match", ["get", "kind"], "toilets", KIND_COLORS.toilets, KIND_COLORS["water-tap"]],
        "circle-stroke-color": "#ffffff", "circle-stroke-width": ["case", ["boolean", ["get", "near"], false], 2.5, 1.5] } });
    map.addLayer({ id: "poi-amenities-label", type: "symbol", source: "poi-amenities", minzoom: 14.5,
      layout: { "text-field": ["match", ["get", "kind"], "toilets", "WC", "Water"], "text-font": ["Noto Sans Bold"], "text-size": 11,
        "text-offset": [0, 1.1], "text-anchor": "top", "text-optional": true },
      paint: { "text-color": ["match", ["get", "kind"], "toilets", KIND_COLORS.toilets, "#01579b"], "text-halo-color": "#ffffff", "text-halo-width": 1.6 } });
    // places to sleep always, with their names; restaurants once zoomed in (mountain inns a bit earlier)
    const isSleep = ["!=", ["get", "kind"], "food"];
    const nearP = ["boolean", ["get", "near"], false];
    map.addLayer({ id: "poi-huts", type: "circle", source: "poi-huts",
      filter: ["any", isSleep, nearP, [">=", ["zoom"], 15], ["all", [">=", ["get", "rank"], 1], [">=", ["zoom"], 12.5]]],
      paint: { "circle-radius": ["case", isSleep, ["case", nearP, 8.5, 7], ["case", nearP, 6.5, 5]],
        "circle-color": ["match", ["get", "kind"], "food", KIND_COLORS.food, "hut_unconfirmed", KIND_COLORS.hut_unconfirmed, KIND_COLORS.hut],
        "circle-stroke-color": ["case", nearP, "#1c2a31", "#ffffff"], "circle-stroke-width": ["case", nearP, 2.5, 2] } });
    map.addLayer({ id: "poi-huts-label", type: "symbol", source: "poi-huts",
      filter: ["any", ["all", isSleep, [">=", ["zoom"], 11]], ["all", nearP, [">=", ["zoom"], 12]], [">=", ["zoom"], 15]],
      layout: { "text-field": ["coalesce", ["get", "name"], ""], "text-font": ["Noto Sans Bold"], "text-size": ["case", isSleep, 12, 11],
        "text-max-width": 9, "text-offset": [0, 1.0], "text-anchor": "top", "text-optional": true },
      paint: { "text-color": ["case", isSleep, "#8e1b1b", "#00695c"], "text-halo-color": "#ffffff", "text-halo-width": 1.8 } });
    map.addLayer({ id: "poi-sights", type: "circle", source: "poi-sights",
      // minor places only once zoomed in; notable ones from far out
      filter: ["any", [">=", ["get", "rank"], 2], ["all", [">=", ["get", "rank"], 1], [">=", ["zoom"], 12.5]], [">=", ["zoom"], 14.5], ["boolean", ["get", "near"], false]],
      paint: { "circle-radius": ["case", ["boolean", ["get", "near"], false], 7.5, [">=", ["get", "rank"], 2], 6.5, 5],
        "circle-color": kindColor("#ad1457"),
        "circle-stroke-color": ["case", ["boolean", ["get", "near"], false], "#1c2a31", "#ffffff"],
        "circle-stroke-width": ["case", ["boolean", ["get", "near"], false], 2.5, 2] } });
    map.addLayer({ id: "poi-sights-label", type: "symbol", source: "poi-sights", minzoom: 12,
      filter: ["any", [">=", ["get", "rank"], 2], [">=", ["zoom"], 14], ["boolean", ["get", "near"], false]],
      layout: { "text-field": ["coalesce", ["get", "name"], ""], "text-font": ["Noto Sans Bold"], "text-size": 12, "text-max-width": 9,
        "text-offset": [0, 1.0], "text-anchor": "top", "text-optional": true },
      paint: { "text-color": "#1c2a31", "text-halo-color": "#ffffff", "text-halo-width": 1.8 } });

    for (const id of ["poi-sights", "poi-amenities", "poi-huts"]) {
      map.on("click", id, (e) => { const f = e.features?.[0]; if (f) { e.preventDefault(); openPopup(f.properties, f.geometry.coordinates); } });
      map.on("mouseenter", id, () => (map.getCanvas().style.cursor = "pointer"));
      map.on("mouseleave", id, () => (map.getCanvas().style.cursor = ""));
    }
    map.on("moveend", schedule);
    for (const name of Object.keys(on)) apply(name);
  }

  function visible(name) {
    const ids = name === "lit" ? ["lit-glow", "lit-line"] : [`poi-${name}`, `poi-${name}-label`];
    for (const id of ids) if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", on[name] ? "visible" : "none");
  }

  // ---------------------------------------------------------------- loading
  let timer = null;
  function schedule() { clearTimeout(timer); timer = setTimeout(() => { for (const n of Object.keys(on)) load(n); }, 350); }

  function viewBox() {
    const b = map.getBounds();
    const padX = (b.getEast() - b.getWest()) * 0.2, padY = (b.getNorth() - b.getSouth()) * 0.2;
    return [b.getWest() - padX, b.getSouth() - padY, b.getEast() + padX, b.getNorth() + padY];
  }
  /** The box to ask the server for: the padded view, cut to the layer's maximum size. */
  function requestBox(name) {
    const box = viewBox(), max = MAX_SPAN[name] * 0.98;
    if (box[2] - box[0] <= max && box[3] - box[1] <= max) return box;
    const canvas = map.getCanvas(), [ox, oy] = ctx.centerOffset();
    const c = map.unproject([canvas.clientWidth / 2 + ox, canvas.clientHeight / 2 + oy]);   // centre of the part not under the panel
    const half = (lo, hi, mid) => (hi - lo <= max ? [lo, hi] : [mid - max / 2, mid + max / 2]);
    const [w, e] = half(box[0], box[2], c.lng), [s, n] = half(box[1], box[3], c.lat);
    return [w, s, e, n];
  }
  /** The part of the view that has to be covered for the loaded data to count as current. */
  function neededBox(name) {
    const b = map.getBounds(), v = [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()];
    const r = requestBox(name);
    return [Math.max(v[0], r[0]), Math.max(v[1], r[1]), Math.min(v[2], r[2]), Math.min(v[3], r[3])];
  }
  const inside = (inner, outer) => outer && inner[0] >= outer[0] && inner[1] >= outer[1] && inner[2] <= outer[2] && inner[3] <= outer[3];

  async function load(name) {
    if (!ready || !on[name]) return;
    status(name, "");
    if (map.getZoom() < MIN_ZOOM[name]) { status(name, "zoom in"); return; }
    if (inside(neededBox(name), loaded[name])) return;
    const box = requestBox(name);
    pending[name]?.abort();
    const ctl = (pending[name] = new AbortController());
    status(name, "loading…");
    try {
      // Abroad the server may wait a long time for Overpass. If it has not answered after a
      // moment, show Wikipedia's places in the meantime.
      let wikiEarly = null, early = null;
      if (name === "sights") {
        early = setTimeout(() => {
          wikiEarly = wikiSights(box, lang, ctl.signal).then((wiki) => {
            if (pending[name] === ctl && !ctl.signal.aborted && on[name] && loaded[name] !== box && wiki.length) {
              data[name] = { type: "FeatureCollection", features: wiki, properties: { source: "wikipedia" } };
              refresh(name);
            }
            return wiki;
          }).catch(() => null);
        }, 2500);
      }
      let fc;
      try {
        fc = await api(`/api/mapdata/${name}?bbox=${box.map((v) => v.toFixed(5)).join(",")}&lang=${lang}`, { signal: ctl.signal });
      } catch (err) {
        clearTimeout(early);
        if (name !== "sights" || err.name === "AbortError") throw err;
        fc = { type: "FeatureCollection", features: [], properties: { source: "none", failed: err.message } };
      }
      clearTimeout(early);
      if (ctl.signal.aborted || !on[name]) return;
      if (name === "sights" && !String(fc.properties?.source).startsWith("osm-offline")) {
        // no offline index here (abroad): add Wikipedia's places, and rely on them if OSM did not answer
        const wiki = (wikiEarly ? await wikiEarly : null) ?? await wikiSights(box, lang, ctl.signal).catch(() => null);
        if (ctl.signal.aborted || !on[name]) return;
        if (!wiki && fc.properties.failed) throw new Error(fc.properties.failed);
        fc = { ...fc, features: mergeSights(fc.features, wiki || []),
          properties: { ...fc.properties, note: fc.properties.failed ? "OpenStreetMap places are not available right now. Showing places from Wikipedia." : null } };
      }
      data[name] = fc;
      loaded[name] = box;
      complained[name] = false;
      status(name, fc.features.length ? "" : "none here");
      if (fc.properties?.note && !complained[`${name}-note`]) { complained[`${name}-note`] = true; toast(fc.properties.note, { ms: 7000 }); }
      refresh(name);
    } catch (err) {
      if (err.name === "AbortError") return;
      status(name, "unavailable");
      if (!complained[name]) { complained[name] = true; toast(`Couldn't load ${LAYER_NAMES[name]}: ${err.message}`, { error: true, ms: 7000 }); }
    }
  }

  function status(name, text) {
    const all = SUBS[name] ? Object.keys(SUBS[name]) : [name];
    const ids = SUBS[name] ? all.filter((k) => show[k]) : all;
    for (const id of all) {
      const el = $(`#layer-${id}-status`);
      if (el) el.textContent = text && ids.includes(id) ? ` (${text})` : "";
    }
  }

  // ---------------------------------------------------------------- near the route
  function annotate(name) {
    if (name === "lit") return data.lit;
    const limit = ON_ROUTE_M[name];
    const shown = data[name].features.filter((f) => wanted(name, f.properties.kind));
    return { ...data[name], features: shown.map((f) => {
      const [lon, lat] = f.geometry.coordinates;
      const p = { ...f.properties };
      if (p.kind === "water" && name === "amenities") p.kind = "water-tap";   // not the lakes' colour
      delete p.near; delete p.route_m; delete p.route_km;
      if (route) {
        const d = toRoute(lon, lat, route);
        p.route_m = Math.round(d.m);
        p.route_km = +d.km.toFixed(1);
        if (d.m <= limit) p.near = true;
      }
      return { ...f, properties: p };
    }) };
  }

  function refresh(name) {
    if (!ready) return;
    const src = map.getSource(name === "lit" ? "lit" : `poi-${name}`);
    src?.setData(on[name] ? annotate(name) : EMPTY);
    if (name !== "lit") renderNearby();
  }

  function renderNearby() {
    const box = $("#nearby");
    if (!box) return;
    const rows = [];
    if (route && on.sights) {
      const sights = annotate("sights").features.map((f) => ({ ...f.properties, lngLat: f.geometry.coordinates }));
      const onWay = sights.filter((p) => p.near && (p.name || p.rank >= 1)).sort((a, b) => a.route_km - b.route_km).slice(0, 8);
      const detour = sights.filter((p) => !p.near && p.rank >= 2 && p.name && p.route_m <= DETOUR_M).sort((a, b) => a.route_m - b.route_m).slice(0, 5);
      if (onWay.length) rows.push(`<h4>On the way</h4><ul>${onWay.map((p) => item(p, `km ${p.route_km}`)).join("")}</ul>`);
      if (detour.length) rows.push(`<h4>A short detour away</h4><ul>${detour.map((p) => item(p, `${p.route_m} m off the route`)).join("")}</ul>`);
      if (!onWay.length && !detour.length && data.sights.features.length) rows.push(`<p class="nearby-none">No notable places right next to this route.</p>`);
    }
    if (route && on.amenities) {
      const near = annotate("amenities").features.filter((f) => f.properties.near);
      const water = near.filter((f) => f.properties.kind === "water-tap").length, wc = near.length - water;
      if (data.amenities.features.length) {
        const parts = [];
        if (show.water) parts.push(`<b>${water}</b> drinking ${water === 1 ? "fountain" : "fountains"}`);
        if (show.toilets) parts.push(`<b>${wc}</b> public ${wc === 1 ? "toilet" : "toilets"}`);
        rows.push(`<p class="nearby-count">${parts.join(" and ")} within ${ON_ROUTE_M.amenities} m of this route.</p>`);
      }
    }
    if (route && on.huts) {
      const near = annotate("huts").features.map((f) => ({ ...f.properties, lngLat: f.geometry.coordinates }))
        .filter((p) => p.route_m <= (p.kind === "food" ? ON_ROUTE_M.huts : DETOUR_M) && p.name);
      const sleep = near.filter((p) => p.kind !== "food").sort((a, b) => a.route_km - b.route_km).slice(0, 10);
      const food = near.filter((p) => p.kind === "food").sort((a, b) => a.route_km - b.route_km).slice(0, 8);
      const where = (p) => (p.near ? `km ${p.route_km}` : `km ${p.route_km}, ${p.route_m} m off the route`);
      if (sleep.length) rows.push(`<h4>Places to sleep</h4><ul>${sleep.map((p) => item(p, where(p))).join("")}</ul>`);
      if (food.length) rows.push(`<h4>Food and drink only</h4><ul>${food.map((p) => item(p, where(p))).join("")}</ul>`);
    }
    box.hidden = !rows.length;
    box.innerHTML = rows.length ? `<h3>Along this route</h3>${rows.join("")}` : "";
    for (const b of box.querySelectorAll("button[data-lon]")) {
      b.addEventListener("click", () => {
        const ll = [+b.dataset.lon, +b.dataset.lat];
        const same = (x) => x.geometry.coordinates[0] === ll[0] && x.geometry.coordinates[1] === ll[1];
        map.easeTo({ center: ll, zoom: Math.max(map.getZoom(), 14.5), offset: ctx.centerOffset(), duration: 600 });
        const f = ["sights", "huts"].map((n) => on[n] && annotate(n).features.find(same)).find(Boolean);
        if (f) openPopup(f.properties, ll);
      });
    }
    ctx.onNearbyChange?.();
  }
  const item = (p, where) => `<li><button type="button" data-lon="${p.lngLat[0]}" data-lat="${p.lngLat[1]}">
      <i style="--c:${KIND_COLORS[p.kind] || "#ad1457"}"></i><span><b>${esc(p.name || p.label)}</b><small>${esc(p.label)}, ${esc(where)}</small></span></button></li>`;

  // ---------------------------------------------------------------- popup
  function wikiLink(p) {
    if (!p.wikipedia || !String(p.wikipedia).includes(":")) return null;
    const [wl, ...rest] = String(p.wikipedia).split(":");
    const title = rest.join(":");
    if (!/^[a-z-]{2,12}$/.test(wl)) return null;
    return { lang: wl, title, url: `https://${wl}.wikipedia.org/wiki/${encodeURIComponent(title.replace(/ /g, "_"))}` };
  }

  function openPopup(p, lngLat) {
    popup?.remove();
    const el = document.createElement("div");
    el.className = "poi-pop";
    const facts = [];
    if (p.ele) facts.push(`${esc(String(p.ele).replace(/\s*m$/, ""))} m above sea level`);
    if (p.area_ha) facts.push(`${esc(p.area_ha)} ha`);
    if (p.kind === "hut_unconfirmed") facts.push("listed as a restaurant: check that it has beds before you plan a night here");
    else if (p.kind !== "food" && ["hut", "hostel", "inn"].includes(p.kind)) facts.push(p.beds || p.capacity ? `places to sleep (${esc(p.beds || p.capacity)} beds)` : "places to sleep");
    if (p.kind === "food") facts.push("food and drink, no beds");
    if (p.operator && p.kind !== "food") facts.push(esc(p.operator));
    if (p.opening_hours && ["hut", "hostel", "inn", "hut_unconfirmed", "food"].includes(p.kind)) facts.push(esc(p.opening_hours));
    if (p.kind === "toilets" || p.kind === "water-tap") {
      if (p.fee === "yes") facts.push("fee"); else if (p.fee === "no") facts.push("free");
      if (p.wheelchair === "yes") facts.push("wheelchair accessible");
      if (p.opening_hours) facts.push(esc(p.opening_hours));
    }
    if (p.route_m != null) facts.push(p.near ? `on your route at km ${p.route_km}` : `${p.route_m >= 1000 ? `${(p.route_m / 1000).toFixed(1)} km` : `${p.route_m} m`} from your route`);
    const wiki = wikiLink(p);
    const label = p.kind === "water-tap" ? "Drinking water" : p.label;
    el.innerHTML = `
      <div class="poi-head"><i style="--c:${KIND_COLORS[p.kind] || "#ad1457"}"></i><div><b>${esc(p.name || label)}</b>${p.name ? `<small>${esc(label)}</small>` : ""}</div></div>
      ${p.thumbnail && /^https:\/\//.test(p.thumbnail) ? `<img class="poi-img" src="${esc(p.thumbnail)}" alt="" loading="lazy">` : '<div class="poi-img-slot"></div>'}
      <p class="poi-text">${p.description ? esc(p.description) : ""}</p>
      ${facts.length ? `<p class="poi-facts">${facts.join(" · ")}</p>` : ""}
      <div class="poi-actions">
        <button type="button" class="btn" data-act="go">${ctx.isCustom() ? "Add as stop" : "Start here"}</button>
        ${wiki ? `<a class="btn" href="${esc(wiki.url)}" target="_blank" rel="noopener">Wikipedia</a>` : p.website && /^https?:\/\//.test(p.website) ? `<a class="btn" href="${esc(p.website)}" target="_blank" rel="noopener">Website</a>` : ""}
      </div>`;
    el.querySelector("[data-act=go]").addEventListener("click", () => {
      popup?.remove();
      ctx.usePlace({ lat: lngLat[1], lon: lngLat[0], label: p.name || null });
    });
    popup = new maplibregl.Popup({ closeButton: true, className: "poi-popup", offset: 12, maxWidth: "min(19rem, 82vw)" })
      .setLngLat(lngLat).setDOMContent(el).addTo(map);
    popup.on("close", () => { popup = null; });
    if (wiki && !p.description) {
      // a sentence and a picture from Wikipedia, only when the popup is opened
      fetch(`https://${wiki.lang}.wikipedia.org/api/rest_v1/page/summary/${encodeURIComponent(wiki.title.replace(/ /g, "_"))}`)
        .then((r) => (r.ok ? r.json() : null))
        .then((s) => {
          if (!s || !el.isConnected) return;
          const text = (s.extract || "").split(/(?<=[.!?])\s/).slice(0, 2).join(" ");
          if (text) el.querySelector(".poi-text").textContent = text.length > 260 ? `${text.slice(0, 257)}…` : text;
          const src = s.thumbnail?.source;
          if (src && /^https:\/\//.test(src)) {
            const img = document.createElement("img");
            img.className = "poi-img"; img.alt = ""; img.loading = "lazy"; img.src = src;
            el.querySelector(".poi-img-slot")?.replaceWith(img);
          }
        }).catch(() => { /* the popup works without it */ });
    }
  }

  // ---------------------------------------------------------------- toggles
  function apply(name) {
    const box = $(`#layer-${name}`);
    if (box) box.checked = on[name];
    visible(name);
    if (on[name]) { loaded[name] = inside(neededBox(name), loaded[name]) ? loaded[name] : null; refresh(name); load(name); }
    else { pending[name]?.abort(); status(name, ""); refresh(name); }
  }
  for (const [layer, subs] of Object.entries(SUBS)) {
    for (const kind of Object.keys(subs)) {
      const box = $(`#layer-${kind}`);
      if (!box) continue;
      box.checked = show[kind];
      box.addEventListener("change", () => {
        show[kind] = box.checked;
        store.set(`layer.${kind}`, show[kind]);
        on[layer] = anyOn(layer);
        apply(layer);
        if (box.checked && map.getZoom() < MIN_ZOOM[layer]) toast(`Zoom in to see ${SUB_NAMES[kind]}.`);
      });
    }
  }
  for (const name of Object.keys(on)) {
    const box = $(`#layer-${name}`);
    if (!box) continue;
    box.checked = on[name];
    box.addEventListener("change", () => {
      on[name] = box.checked;
      store.set(`layer.${name}`, on[name]);
      apply(name);
      if (on[name] && map.getZoom() < MIN_ZOOM[name]) toast(`Zoom in to see ${LAYER_NAMES[name]}.`);
    });
  }

  if (map.getSource("sel")) setup(); else map.on("load", setup);

  return {
    /** Tell the layers which route is shown ([[lon, lat], ...] or null). */
    setRoute(coords) {
      if (!coords || coords.length < 2) route = null;
      else { const step = Math.max(1, Math.floor(coords.length / 600)); route = coords.filter((_, i) => i % step === 0 || i === coords.length - 1); }
      refresh("sights");
      refresh("amenities");
      refresh("huts");
    },
    /** Turn the places to sleep on (for multi-day hikes). */
    showSleep() {
      if (show.sleep) return;
      const box = $("#layer-sleep");
      if (box) { box.checked = true; box.dispatchEvent(new Event("change")); }
    },
    /** Map layer ids that take clicks, so a tap on a place is not also a tap on the map. */
    hitLayers: () => ["poi-sights", "poi-amenities", "poi-huts"].filter((id) => ready && map.getLayer(id)),
  };
}
