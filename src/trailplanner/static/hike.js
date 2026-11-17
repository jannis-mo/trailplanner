// Extras for the shown route:
//   multi-day hikes  the hike split into day stages that end at mountain huts or youth hostels
//                    (GET /api/routes/{id}/stages?days=N), listed under the elevation chart and
//                    marked on the map and the chart
//   snow line        measured snow depth at MeteoSwiss stations (GET /api/snow), the snow line
//                    they suggest on the chart, and the parts of the route above it on the map
//                    (a toggle in the map settings)

const EMPTY = { type: "FeatureCollection", features: [] };
const MAX_DAYS = 7;
const KIND_LABEL = { hut: "Mountain hut", hostel: "Youth hostel", inn: "Mountain inn", hut_unconfirmed: "Hut, beds not confirmed: check before you go" };

export function initHike(ctx) {
  const { map, state, api, store, toast, esc, $, profile, fmtTime } = ctx;
  let days = Math.max(1, Math.min(MAX_DAYS, +store.get("hike.days", 1) || 1));
  let snowOn = !!store.get("layer.snow", false);
  let route = null, geo = null;
  let stagesFor = null, stageSeq = 0, stagesData = null;
  let snowFor = null, snowSeq = 0, snowData = null;
  let nightMarkers = [];
  let ready = false;

  // ---------------------------------------------------------------- map layers
  function setup() {
    if (ready) return;
    ready = true;
    map.addSource("snow-route", { type: "geojson", data: EMPTY });
    map.addSource("snow-stations", { type: "geojson", data: EMPTY });
    // the snowy part of the route: white dashes on a blue band, on top of the route line
    map.addLayer({ id: "snow-route-band", type: "line", source: "snow-route", layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#1565c0", "line-width": ["interpolate", ["linear"], ["zoom"], 10, 6, 15, 10] } });
    map.addLayer({ id: "snow-route", type: "line", source: "snow-route", layout: { "line-cap": "butt", "line-join": "round" },
      paint: { "line-color": "#ffffff", "line-width": ["interpolate", ["linear"], ["zoom"], 10, 3, 15, 5], "line-dasharray": [1.5, 1] } });
    const hasSnow = [">=", ["get", "cm"], 5];
    map.addLayer({ id: "snow-stations", type: "circle", source: "snow-stations",
      paint: { "circle-radius": ["interpolate", ["linear"], ["zoom"], 7, 4, 12, 7],
        "circle-color": ["case", hasSnow, ["interpolate", ["linear"], ["get", "cm"], 5, "#90caf9", 50, "#1e88e5", 150, "#0d47a1"], "#cfd8dc"],
        "circle-stroke-color": "#1c2a31", "circle-stroke-width": 1 } });
    map.addLayer({ id: "snow-stations-label", type: "symbol", source: "snow-stations", minzoom: 8.5,
      layout: { "text-field": ["concat", ["to-string", ["get", "cm"]], " cm · ", ["to-string", ["get", "altitude"]], " m"],
        "text-font": ["Noto Sans Bold"], "text-size": 11, "text-offset": [0, 1.1], "text-anchor": "top", "text-optional": true },
      paint: { "text-color": ["case", hasSnow, "#0d47a1", "#455a64"], "text-halo-color": "#ffffff", "text-halo-width": 1.6 } });
    map.on("click", "snow-stations", (e) => {
      const p = e.features?.[0]?.properties;
      if (!p) return;
      e.preventDefault();
      const when = p.time ? new Date(p.time).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "";
      new maplibregl.Popup({ className: "poi-popup", offset: 10, maxWidth: "min(17rem, 80vw)" })
        .setLngLat(e.features[0].geometry.coordinates)
        .setHTML(`<div class="poi-head"><i style="--c:#1e88e5"></i><div><b>${esc(p.name)}</b><small>MeteoSwiss station, ${esc(p.altitude)} m</small></div></div>
          <p class="poi-facts">${esc(p.cm)} cm of snow${when ? ` · measured ${esc(when)}` : ""}</p>`)
        .addTo(map);
    });
    map.on("mouseenter", "snow-stations", () => (map.getCanvas().style.cursor = "pointer"));
    map.on("mouseleave", "snow-stations", () => (map.getCanvas().style.cursor = ""));
    drawSnow();
  }
  if (map.getSource("sel")) setup(); else map.on("load", setup);

  // ---------------------------------------------------------------- days
  const isHike = () => state.sport === "hike";
  function renderDays() {
    for (const out of document.querySelectorAll("[data-days-val]")) out.textContent = days;
    for (const b of document.querySelectorAll("[data-days-step]")) b.disabled = (+b.dataset.daysStep < 0 ? days <= 1 : days >= MAX_DAYS);
    $("#pref-days").hidden = !isHike();
    $("#dist-label").textContent = isHike() ? (days > 1 ? "Time per day" : "Time") : "Distance";
    $("#days-hint").textContent = days > 1
      ? `Split into ${days} days, each ending at a mountain hut or youth hostel.`
      : "Add days to split the hike into stages that end at a hut.";
  }
  for (const b of document.querySelectorAll("[data-days-step]")) {
    b.addEventListener("click", () => {
      days = Math.max(1, Math.min(MAX_DAYS, days + +b.dataset.daysStep));
      store.set("hike.days", days);
      renderDays();
      if (days > 1) ctx.layers?.showSleep();
      update(route, geo);
    });
  }

  // ---------------------------------------------------------------- stages
  async function loadStages() {
    const key = `${route.id}:${days}:${route.metrics?.distance_km}:${route.metrics?.ascent_m}`;   // an edit keeps the id
    if (stagesFor === key) return renderStages();
    stagesFor = key;
    stagesData = null;
    const seq = ++stageSeq;
    const list = $("#stages-list");
    list.hidden = false;
    list.innerHTML = `<li class="stage-loading">Finding huts along the route…</li>`;
    try {
      const res = await api(`/api/routes/${route.id}/stages?days=${days}`);
      if (seq !== stageSeq) return;
      stagesData = res;
    } catch (err) {
      if (seq !== stageSeq) return;
      stagesData = { error: err.message };
    }
    renderStages();
  }
  function renderStages() {
    const list = $("#stages-list");
    clearNights();
    const show = isHike() && days > 1 && route && stagesData;
    if (!show) {
      list.hidden = !(isHike() && days > 1 && route);
      if (!(isHike() && days > 1 && route)) list.innerHTML = "";
      profile.setMarks({ nights: [] });
      return;
    }
    if (stagesData.error) {
      list.innerHTML = `<li class="stage-error">${esc(stagesData.error)}</li>`;
      profile.setMarks({ nights: [] });
      return;
    }
    const rows = stagesData.stages.map((s) => {
      const end = s.end
        ? `<b>${esc(s.end.name)}</b><small>${esc(KIND_LABEL[s.end.kind] || "Place to sleep")}${s.end.off_route_m > 80 ? `, ${s.end.off_route_m} m off the route` : ""}${s.end.beds ? `, ${esc(s.end.beds)} beds` : ""}</small>`
        : s.last ? `<b>${route.loop === false ? "End of the route" : "Back at the start"}</b>`
          : `<b>No hut near here</b><small>Plan this night yourself (camping, a valley village)</small>`;
      return `<li class="stage${s.on_trail ? " is-open" : ""}"><span class="stage-day">Day ${s.day}</span>
        <span class="stage-body">${end}<span class="stage-stats">${fmtTime(s.minutes)} · ${s.km.toFixed(1)} km · +${s.ascent_m} m / −${s.descent_m} m</span></span>
        ${s.end ? `<button type="button" class="stage-go" data-lon="${s.end.lon}" data-lat="${s.end.lat}" aria-label="Show ${esc(s.end.name)} on the map">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s-6.5-6-6.5-11a6.5 6.5 0 0 1 13 0c0 5-6.5 11-6.5 11Z"/><circle cx="12" cy="10" r="2.3"/></svg></button>` : ""}</li>`;
    });
    const note = stagesData.note ? `<li class="stage-note">${esc(stagesData.note)}</li>`
      : !stagesData.places_considered ? `<li class="stage-note">No mountain huts or youth hostels within 1.5 km of this route.</li>` : "";
    list.innerHTML = rows.join("") + note;
    list.hidden = false;
    for (const b of list.querySelectorAll(".stage-go")) {
      b.addEventListener("click", () => map.easeTo({ center: [+b.dataset.lon, +b.dataset.lat], zoom: Math.max(map.getZoom(), 14), offset: ctx.centerOffset(), duration: 600 }));
    }
    const nights = stagesData.stages.filter((s) => !s.last);
    profile.setMarks({ nights: nights.map((s) => s.to_km) });
    nightMarkers = nights.map((s, i) => {
      const el = document.createElement("div");
      el.className = `pin-night${s.end ? "" : " is-open"}`;
      el.textContent = `N${i + 1}`;
      el.title = `Night ${i + 1}: ${s.end?.name || "no hut near here"}`;
      return new maplibregl.Marker({ element: el }).setLngLat(s.end ? [s.end.lon, s.end.lat] : s.at).addTo(map);
    });
  }
  function clearNights() { nightMarkers.forEach((m) => m.remove()); nightMarkers = []; }

  // ---------------------------------------------------------------- snow
  function center() {
    const t = geo?.properties?.profile_track;
    if (t?.length) {
      const lons = t.map((r) => r[2]), lats = t.map((r) => r[3]);
      return [(Math.min(...lats) + Math.max(...lats)) / 2, (Math.min(...lons) + Math.max(...lons)) / 2];
    }
    const c = map.getCenter();
    return [c.lat, c.lng];
  }
  async function loadSnow() {
    const [lat, lon] = center();
    const key = `${lat.toFixed(2)},${lon.toFixed(2)}`;
    if (snowFor === key) return drawSnow();
    snowFor = key;
    const seq = ++snowSeq;
    try {
      const res = await api(`/api/snow?lat=${lat.toFixed(4)}&lon=${lon.toFixed(4)}`);
      if (seq !== snowSeq) return;
      snowData = res;
    } catch (err) {
      if (seq !== snowSeq) return;
      snowData = { error: err.message };
    }
    drawSnow();
  }
  function snowSegments(line) {
    const t = geo?.properties?.profile_track || [];
    const feats = [];
    let cur = null;
    for (const r of t) {
      if (r[1] != null && r[1] >= line) { (cur ||= []).push([r[2], r[3]]); }
      else if (cur) { if (cur.length > 1) feats.push(cur); cur = null; }
    }
    if (cur?.length > 1) feats.push(cur);
    return { type: "FeatureCollection", features: feats.map((c) => ({ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: c } })) };
  }
  function kmAbove(line) {
    const t = geo?.properties?.profile_track || [];
    let km = 0;
    for (let i = 1; i < t.length; i++) if (t[i - 1][1] != null && t[i][1] != null && (t[i - 1][1] + t[i][1]) / 2 >= line) km += t[i][0] - t[i - 1][0];
    return km;
  }
  function drawSnow() {
    const note = $("#snow-note");
    const d = snowOn ? snowData : null;
    const line = d && !d.error ? d.altitude : null;
    if (ready) {
      map.getSource("snow-stations")?.setData(d?.stations ? { type: "FeatureCollection", features: d.stations.map((s) => ({
        type: "Feature", geometry: { type: "Point", coordinates: [s.lon, s.lat] }, properties: s })) } : EMPTY);
      map.getSource("snow-route")?.setData(line != null && route ? snowSegments(line) : EMPTY);
      for (const id of ["snow-stations", "snow-stations-label", "snow-route-band", "snow-route"]) map.setLayoutProperty(id, "visibility", snowOn ? "visible" : "none");
    }
    profile.setMarks({ snowLine: route ? line : null });
    if (!note) return;
    note.hidden = !(snowOn && route && d);
    if (note.hidden) return;
    const snowy = (d.stations || []).filter((s) => s.cm >= d.snow_cm).length;
    const src = `MeteoSwiss, ${d.stations?.length || 0} stations within ${d.radius_km} km`;
    if (d.error) note.textContent = `Snow data: ${d.error}`;
    else if (d.status === "no-data") note.textContent = "No snow measurements near this route (MeteoSwiss covers Switzerland only).";
    else if (d.status === "above") note.innerHTML = `<b>No snow measured</b> at any station up to ${d.above_m} m. Higher up there may still be snow. <small>${esc(src)}</small>`;
    else {
      const km = kmAbove(line);
      note.innerHTML = `<b>Snow line about ${line} m</b>${d.status === "below" ? " or lower" : ""}: ${km >= 0.1 ? `${km.toFixed(1)} km of this route lie above it (white and blue on the map).` : "this route stays below it."} <small>${esc(src)}, ${snowy} with snow.</small>`;
    }
  }
  const snowBox = $("#layer-snow");
  if (snowBox) {
    snowBox.checked = snowOn;
    snowBox.addEventListener("change", () => {
      snowOn = snowBox.checked;
      store.set("layer.snow", snowOn);
      if (snowOn) loadSnow(); else drawSnow();
    });
  }

  // ---------------------------------------------------------------- the shown route
  function update(r, g) {
    route = r || null;
    geo = r ? g : null;
    $("#hike-extra").hidden = !route;
    $("#days-row").hidden = !isHike();
    renderDays();
    if (route && isHike() && days > 1) loadStages(); else { stageSeq++; stagesFor = null; renderStages(); }
    if (snowOn) loadSnow(); else drawSnow();
  }
  renderDays();
  if (snowOn) loadSnow();
  map.on("moveend", () => { if (snowOn && !route) loadSnow(); });

  return {
    update,
    /** Total planned time for an auto hike: hours per day times days. */
    totalHours: (perDay) => perDay * (isHike() ? days : 1),
    days: () => (isHike() ? days : 1),
    refresh: () => update(route, geo),
  };
}
