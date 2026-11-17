// Optional map layers, each a simple toggle in the layers menu:
//   sights     viewpoints, castles, lakes, parks ... (holiday mode)
//   amenities  public toilets and drinking water
//   lit        ways with street lights, for runs after dark
// Data comes from GET /api/mapdata/{layer}?bbox=... (offline index in Switzerland, Overpass +
// Wikipedia elsewhere). Places close to the shown route are highlighted and listed under it.

const KIND_COLORS = {
  viewpoint: "#e65100", peak: "#5d4037", water: "#1565c0", swim: "#00838f",
  park: "#2e7d32", historic: "#6a1b9a", attraction: "#ad1457",
  toilets: "#37474f", "water-tap": "#0288d1",
};
const MIN_ZOOM = { sights: 10.5, amenities: 12, lit: 12.5 };
const LAYER_NAMES = { sights: "sights", amenities: "toilets and drinking water", lit: "lit streets" };
const ON_ROUTE_M = { sights: 350, amenities: 150 };   // "on the way"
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
  // toilets and drinking water are two toggles on one data layer ("amenities")
  const show = { toilets: store.get("layer.toilets", store.get("layer.amenities", false)), water: store.get("layer.water", store.get("layer.amenities", false)) };
  const on = { sights: store.get("layer.sights", false), amenities: show.toilets || show.water, lit: store.get("layer.lit", false) };
  const data = { sights: EMPTY, amenities: EMPTY, lit: EMPTY };
  const loaded = { sights: null, amenities: null, lit: null };   // bbox the data covers
  const pending = { sights: null, amenities: null, lit: null };
  const complained = {};
  let route = null;       // [[lon, lat], ...] of the shown route, thinned
  let popup = null;
  let ready = false;
  const lang = (navigator.language || "en").split("-")[0];

  // ---------------------------------------------------------------- map layers
  function setup() {
    if (ready) return;
    ready = true;
    for (const id of ["lit", "poi-amenities", "poi-sights"]) map.addSource(id, { type: "geojson", data: EMPTY });
    const below = map.getLayer("others-line") ? "others-line" : undefined;   // lit ways sit under the routes
    map.addLayer({ id: "lit-glow", type: "line", source: "lit", layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#ffb300", "line-width": ["interpolate", ["linear"], ["zoom"], 12, 3, 16, 9], "line-opacity": 0.35, "line-blur": 3 } }, below);
    map.addLayer({ id: "lit-line", type: "line", source: "lit", layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#ffd54f", "line-width": ["interpolate", ["linear"], ["zoom"], 12, 1, 16, 2.6] } }, below);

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

    for (const id of ["poi-sights", "poi-amenities"]) {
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
  const inside = (inner, outer) => outer && inner[0] >= outer[0] && inner[1] >= outer[1] && inner[2] <= outer[2] && inner[3] <= outer[3];

  async function load(name) {
    if (!ready || !on[name]) return;
    status(name, "");
    if (map.getZoom() < MIN_ZOOM[name]) { status(name, "zoom in"); return; }
    const b = map.getBounds();
    if (inside([b.getWest(), b.getSouth(), b.getEast(), b.getNorth()], loaded[name])) return;
    const box = viewBox();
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
    const ids = name === "amenities" ? ["toilets", "water"].filter((k) => show[k]) : [name];
    for (const id of name === "amenities" ? ["toilets", "water"] : [name]) {
      const el = $(`#layer-${id}-status`);
      if (el) el.textContent = text && ids.includes(id) ? ` (${text})` : "";
    }
  }

  // ---------------------------------------------------------------- near the route
  function annotate(name) {
    if (name === "lit") return data.lit;
    const limit = ON_ROUTE_M[name];
    const wanted = name !== "amenities" ? data[name].features
      : data[name].features.filter((f) => (f.properties.kind === "toilets" ? show.toilets : show.water));
    return { ...data[name], features: wanted.map((f) => {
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
    box.hidden = !rows.length;
    box.innerHTML = rows.length ? `<h3>Along this route</h3>${rows.join("")}` : "";
    for (const b of box.querySelectorAll("button[data-lon]")) {
      b.addEventListener("click", () => {
        const ll = [+b.dataset.lon, +b.dataset.lat];
        const f = data.sights.features.find((x) => x.geometry.coordinates[0] === ll[0] && x.geometry.coordinates[1] === ll[1]);
        map.easeTo({ center: ll, zoom: Math.max(map.getZoom(), 14.5), offset: ctx.centerOffset(), duration: 600 });
        if (f) openPopup(annotate("sights").features.find((x) => x.geometry.coordinates[0] === ll[0] && x.geometry.coordinates[1] === ll[1]).properties, ll);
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
    if (on[name]) { loaded[name] = inside(viewBox(), loaded[name]) ? loaded[name] : null; refresh(name); load(name); }
    else { pending[name]?.abort(); status(name, ""); refresh(name); }
  }
  for (const kind of ["toilets", "water"]) {
    const box = $(`#layer-${kind}`);
    if (!box) continue;
    box.checked = show[kind];
    box.addEventListener("change", () => {
      show[kind] = box.checked;
      store.set(`layer.${kind}`, show[kind]);
      on.amenities = show.toilets || show.water;
      apply("amenities");
      if (box.checked && map.getZoom() < MIN_ZOOM.amenities) toast(`Zoom in to see ${kind === "toilets" ? "toilets" : "drinking water"}.`);
    });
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
    },
    /** Map layer ids that take clicks, so a tap on a place is not also a tap on the map. */
    hitLayers: () => ["poi-sights", "poi-amenities"].filter((id) => ready && map.getLayer(id)),
  };
}
