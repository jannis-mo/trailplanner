// Custom routes (phase 2): Start / Via / End stops, loop toggle, reorder, drag to reshape, undo.
// Routing goes through POST /api/route; only after an edit is committed (drop, pick, delete),
// debounced, so dragging never fires ORS requests.
import { Autocomplete } from "./places.js";

const GRIP = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="9" cy="6" r="1.4"/><circle cx="15" cy="6" r="1.4"/><circle cx="9" cy="12" r="1.4"/><circle cx="15" cy="12" r="1.4"/><circle cx="9" cy="18" r="1.4"/><circle cx="15" cy="18" r="1.4"/></svg>';
const CROSS = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>';
const ROUTE_DELAY_MS = 450;
const MAX_STOPS = 24;
let keySeq = 0;
const plain = ({ lat, lon, label, turn }) => (turn ? { lat, lon, label, turn: true } : { lat, lon, label });
const newKey = () => `s${++keySeq}`;

const round6 = (x) => Math.round(x * 1e6) / 1e6;

export function initCustom(ctx) {
  const { map, state, api, toast, store, esc, $, onMarker } = ctx;
  const saved = store.get("custom", { stops: [], mode: "loop", id: null });
  let stops = (saved.stops || []).map((s) => ({ ...s, key: newKey() }));
  // how the route ends: "loop" back to the start, "mirror" the same way back, "none" at the last stop
  let mode = saved.mode || (saved.loop === false ? "none" : "loop");
  let routeId = saved.id || null;
  let active = false;
  let lastSnap = snapshot();
  const undoStack = [], redoStack = [];
  let markers = [];
  let routeTimer = null, routeSeq = 0;
  let snapNext = false;   // a fresh drawing: let the server put the stops onto trails
  let popup = null;
  let suppressClickUntil = 0;
  let markerDragging = false;

  const list = $("#stops");
  const modeInputs = [...document.querySelectorAll("input[name=return-mode]")];

  // ---------------------------------------------------------------- model helpers
  function snapshot() {
    return JSON.stringify({ stops: stops.map(plain), mode });
  }
  function persist() {
    store.set("custom", { stops: stops.filter((s) => s.lat != null).map(plain), mode, id: routeId });
  }
  const filled = () => stops.filter((s) => s.lat != null);
  function roleOf(i) {
    if (i === 0) return { name: "Start", badge: "S", cls: "start" };
    if (mode === "none" && i === stops.length - 1) return { name: "End", badge: "E", cls: "end" };
    if (mode === "mirror" && stops[i].turn && i < stops.length - 1) return { name: `Via ${i}, the loop starts here`, badge: String(i), cls: "via turn" };
    return { name: `Via ${i}`, badge: String(i), cls: "via" };
  }

  /** Record an edit: undo step, save, redraw, route (debounced). */
  function commit({ route = true } = {}) {
    const now = snapshot();
    if (now === lastSnap) { render(); return; }
    undoStack.push(lastSnap);
    if (undoStack.length > 60) undoStack.shift();
    redoStack.length = 0;
    lastSnap = now;
    persist();
    render();
    if (route) scheduleRoute();
  }
  function restore(snap) {
    const d = JSON.parse(snap);
    stops = d.stops.map((s) => ({ ...s, key: newKey() }));
    mode = d.mode;
    lastSnap = snap;
    persist();
    render();
    scheduleRoute();
  }
  function undo() {
    if (!undoStack.length) return;
    redoStack.push(lastSnap);
    restore(undoStack.pop());
    ctx.announce("Undone.");
  }
  function redo() {
    if (!redoStack.length) return;
    undoStack.push(lastSnap);
    restore(redoStack.pop());
    ctx.announce("Redone.");
  }

  // Label a point that came from the map (pin drop, drag); not an undo step on its own.
  async function nameStop(stop) {
    try {
      const r = await api(`/api/reverse?lat=${stop.lat}&lon=${stop.lon}`);
      if (!r.label || !stops.includes(stop)) return;
      stop.label = r.label;
      lastSnap = snapshot();
      persist();
      renderList();
      if (stops[0] === stop) ctx.renderSearch();
    } catch { /* keep coordinates */ }
  }

  // ---------------------------------------------------------------- adding points
  /** A new via gets the next number: after the last via (before the end of a one-way route).
   *  To put a point between two others, drag the line there instead. */
  function nextViaIndex() {
    return mode === "none" && filled().length >= 2 ? stops.length - 1 : stops.length;
  }
  function addPoint(role, place, { reverse = false } = {}) {
    if (filled().length >= MAX_STOPS) { toast(`A route can have up to ${MAX_STOPS} stops.`, { error: true }); return; }
    const stop = { key: newKey(), lat: round6(place.lat), lon: round6(place.lon), label: place.label || null };
    if (role === "start") {
      if (stops.length && stops[0].lat == null) stops[0] = stop;
      else if (stops.length) stops[0] = stop;        // a new start replaces the old one
      else stops.push(stop);
    } else if (role === "end") {
      const last = stops.length - 1;
      if (stops.length >= 2 && mode === "none") stops[last] = stop;
      else stops.push(stop);
    } else {
      const empty = stops.findIndex((s, i) => i > 0 && s.lat == null);
      if (empty > 0) stops[empty] = stop;
      else stops.splice(Math.max(1, nextViaIndex()), 0, stop);
    }
    commit();
    if (reverse && !stop.label) nameStop(stop);
  }

  // ---------------------------------------------------------------- map popover
  function closePopup() { popup?.remove(); popup = null; }
  function openRolePopup(ll) {
    closePopup();
    const n = filled().length;
    const roles = [["start", "Start"], ...(n ? [["via", "Via"]] : []), ...(mode === "none" && n ? [["end", "End"]] : [])];
    const el = document.createElement("div");
    el.className = "role-choice";
    el.setAttribute("role", "group");
    el.setAttribute("aria-label", "Add this point as");
    el.innerHTML = roles.map(([v, l]) => `<button type="button" class="btn role-${v}" data-role="${v}">${l}</button>`).join("") +
      `<button type="button" class="btn btn-quiet" data-role="cancel" aria-label="Cancel">${CROSS}</button>`;
    el.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-role]");
      if (!b) return;
      closePopup();
      if (b.dataset.role !== "cancel") addPoint(b.dataset.role, { lat: ll.lat, lon: ll.lng }, { reverse: true });
    });
    el.addEventListener("keydown", (e) => { if (e.key === "Escape") closePopup(); });
    popup = new maplibregl.Popup({ closeButton: false, className: "role-pop", offset: 14, maxWidth: "none", focusAfterOpen: true })
      .setLngLat(ll).setDOMContent(el).addTo(map);
    popup.on("close", () => { popup = null; });
    el.querySelector("button")?.focus({ preventScroll: true });
  }
  function openStopPopup(stop) {
    closePopup();
    const i = stops.indexOf(stop);
    if (i < 0) return;
    const role = roleOf(i);
    const el = document.createElement("div");
    el.className = "role-choice";
    const canTurn = mode === "mirror" && i > 0 && i < stops.length - 1;
    el.innerHTML = `<span class="role-title">${esc(role.name)}${stop.label ? `: ${esc(stop.label.split(",")[0])}` : ""}</span>` +
      (canTurn ? `<button type="button" class="btn" data-act="turn">${stop.turn ? "No loop here" : "Loop starts here"}</button>` : "") +
      `<button type="button" class="btn" data-act="remove">Remove</button>`;
    el.addEventListener("click", (e) => {
      if (e.target.closest("[data-act=remove]")) { closePopup(); removeStop(stop); }
      if (e.target.closest("[data-act=turn]")) {
        closePopup();
        const on = !stop.turn;
        stops.forEach((s) => delete s.turn);
        if (on) stop.turn = true;
        commit();
      }
    });
    popup = new maplibregl.Popup({ closeButton: true, className: "role-pop", offset: 20, maxWidth: "none" })
      .setLngLat([stop.lon, stop.lat]).setDOMContent(el).addTo(map);
    popup.on("close", () => { popup = null; });
  }

  // ---------------------------------------------------------------- markers
  function renderMarkers() {
    markers.forEach((m) => m.remove());
    markers = [];
    markerDragging = false;   // the dragged marker (if any) is gone; never leave taps blocked
    if (!active) return;
    stops.forEach((stop, i) => {
      if (stop.lat == null) return;
      const role = roleOf(i);
      const el = document.createElement("div");
      el.className = role.cls === "start" ? "pin-start" : role.cls === "end" ? "pin-end" : `pin-via${role.cls.includes("turn") ? " is-turn" : ""}`;
      if (role.cls.startsWith("via")) el.textContent = role.badge;
      if (role.cls === "end") el.textContent = "E";
      el.setAttribute("role", "img");
      el.setAttribute("aria-label", role.cls === "start" && mode !== "none" ? "Start and finish" : role.name);
      let dragged = false;
      const m = new maplibregl.Marker({ element: el, draggable: true }).setLngLat([stop.lon, stop.lat]).addTo(map);
      m.on("dragstart", () => { dragged = true; markerDragging = true; clearTimeout(holdTimer); closePopup(); });
      m.on("dragend", () => {
        markerDragging = false;
        const p = m.getLngLat();
        stop.lat = round6(p.lat); stop.lon = round6(p.lng); stop.label = null;
        suppressClickUntil = Date.now() + 400;
        // rebuild the markers after MapLibre has finished its own drag handling
        setTimeout(() => { commit(); nameStop(stop); }, 0);
      });
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        if (dragged) { dragged = false; return; }
        openStopPopup(stop);
      });
      markers.push(m);
    });
  }

  // ---------------------------------------------------------------- the list
  function renderList() {
    modeInputs.forEach((i) => { i.checked = i.value === mode; });
    list.innerHTML = "";
    stops.forEach((stop, i) => {
      const role = roleOf(i);
      const li = document.createElement("li");
      li.className = `stop ${role.cls.split(" ").map((c) => `stop-${c}`).join(" ")}`;
      li.dataset.key = stop.key;
      const value = stop.label ? stop.label.replace(/, (Switzerland|Schweiz)$/, "") : stop.lat != null ? `${stop.lat.toFixed(5)}, ${stop.lon.toFixed(5)}` : "";
      li.innerHTML = `
        <button type="button" class="stop-grip" aria-label="Move ${esc(role.name)}. Use the up and down arrow keys." ${stops.length < 2 ? "disabled" : ""}>${GRIP}</button>
        <span class="stop-badge" aria-hidden="true">${role.badge}</span>
        <div class="stop-field">
          <input type="search" enterkeyhint="search" spellcheck="false" aria-label="${esc(role.name)}"
                 placeholder="${role.cls === "start" ? "Search the start, or tap the map" : role.cls === "end" ? "Search the end" : "Search a stop"}" value="${esc(value)}">
          ${role.cls.includes("turn") ? '<span class="stop-note">The loop starts here</span>' : ""}
          <ul class="places stop-places" hidden></ul>
        </div>
        <button type="button" class="stop-del" aria-label="Remove ${esc(role.name)}">${CROSS}</button>`;
      const input = li.querySelector("input");
      new Autocomplete(input, li.querySelector("ul"), {
        near: ctx.nearCenter,
        onPick: (p) => {
          const idx = stops.indexOf(stop);
          if (idx < 0) return;
          Object.assign(stop, { lat: round6(p.lat), lon: round6(p.lon), label: p.coords ? null : p.label });
          commit();
          if (p.coords) nameStop(stop);
          map.easeTo({ center: [p.lon, p.lat], offset: ctx.centerOffset(), duration: ctx.reducedMotion.matches ? 0 : 600 });
        },
      });
      input.addEventListener("blur", () => setTimeout(() => {
        if (document.activeElement !== input && input.value !== value && li.querySelector("ul").hidden) input.value = value;
      }, 250));
      li.querySelector(".stop-del").addEventListener("click", () => removeStop(stop));
      wireGrip(li.querySelector(".stop-grip"), stop);
      list.append(li);
    });
    if (mode !== "none" && filled().length) {
      const li = document.createElement("li");
      li.className = "stop stop-finish";
      const text = mode === "loop" ? "Back to the start"
        : stops.some((s, i) => s.turn && i < stops.length - 1) ? "Round the loop, then the same way back" : "Back the same way";
      li.innerHTML = `<span class="stop-grip" aria-hidden="true"></span><span class="stop-badge" aria-hidden="true">S</span><span class="stop-finish-text">${text}</span>`;
      list.append(li);
    }
    $("#add-stop").disabled = stops.length >= MAX_STOPS;
    $("#clear-stops").disabled = !stops.length && !routeId;
  }

  /** Ride the route the other way round. A loop keeps its start; a one-way route swaps start and
   *  end; same way back turns only the loop at the far end (without one it is the same route). */
  function reverse() {
    const pts = filled();
    if (pts.length < 2) return;
    if (mode === "mirror") {
      const t = stops.findIndex((s, i) => s.turn && i < stops.length - 1);
      if (t < 0 || stops.length - t < 3) { toast("Out and back is the same route both ways."); return; }
      stops = [...stops.slice(0, t + 1), ...stops.slice(t + 1).reverse()];
    } else if (mode === "loop") {
      stops = [stops[0], ...stops.slice(1).reverse()];
    } else {
      stops = [...stops].reverse();
    }
    commit();
    ctx.announce("Route reversed.");
  }

  function removeStop(stop) {
    const i = stops.indexOf(stop);
    if (i < 0) return;
    stops.splice(i, 1);
    commit();
    ctx.announce("Stop removed.");
  }

  function moveStop(from, to) {
    if (to < 0 || to >= stops.length || from === to) return;
    const [s] = stops.splice(from, 1);
    stops.splice(to, 0, s);
    commit();
  }

  // drag-to-reorder with pointer events (touch and mouse), arrow keys on the grip
  function wireGrip(grip, stop) {
    grip.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
      e.preventDefault();
      const i = stops.indexOf(stop);
      const to = i + (e.key === "ArrowUp" ? -1 : 1);
      if (to < 0 || to >= stops.length) return;
      moveStop(i, to);
      list.querySelector(`[data-key="${stop.key}"] .stop-grip`)?.focus();
      ctx.announce(`Moved to position ${to + 1} of ${stops.length}, now ${roleOf(to).name}.`);
    });
    grip.addEventListener("pointerdown", (e) => {
      if (e.button > 0 || stops.length < 2) return;
      e.preventDefault();
      const li = grip.closest("li");
      const rows = [...list.querySelectorAll("li.stop:not(.stop-finish)")];
      const from = rows.indexOf(li);
      const rects = rows.map((r) => r.getBoundingClientRect());
      const h = rects[from].height + 8;
      let to = from;
      grip.setPointerCapture(e.pointerId);
      li.classList.add("is-dragging");
      const move = (ev) => {
        const dy = ev.clientY - e.clientY;
        li.style.transform = `translateY(${dy}px)`;
        const y = rects[from].top + rects[from].height / 2 + dy;
        to = rects.filter((r) => r.top + r.height / 2 < y).length - (rects[from].top + rects[from].height / 2 < y ? 1 : 0);
        to = Math.max(0, Math.min(rows.length - 1, to));
        rows.forEach((r, k) => {
          if (k === from) return;
          const shift = from < to && k > from && k <= to ? -h : from > to && k < from && k >= to ? h : 0;
          r.style.transform = shift ? `translateY(${shift}px)` : "";
        });
      };
      const up = () => {
        grip.removeEventListener("pointermove", move);
        grip.removeEventListener("pointerup", up);
        grip.removeEventListener("pointercancel", up);
        rows.forEach((r) => { r.style.transform = ""; });
        li.classList.remove("is-dragging");
        if (to !== from) moveStop(from, to);
      };
      grip.addEventListener("pointermove", move);
      grip.addEventListener("pointerup", up);
      grip.addEventListener("pointercancel", up);
    });
  }

  function render() {
    renderList();
    if (!markerDragging) renderMarkers();   // mid-drag the markers are rebuilt on drop
    $("#undo-btn").disabled = !undoStack.length;
    $("#redo-btn").disabled = !redoStack.length;
    const n = filled().length;
    $("#reverse-btn").disabled = n < 2;
    $("#custom-hint").textContent = !n
      ? "Tap the map or search to set the start."
      : n === 1
        ? (mode === "loop" ? "Now tap the map to add a via point. The route returns to the start."
          : mode === "mirror" ? "Now tap the map to add the turnaround point. The route comes back the same way."
            : "Now tap the map to add the end or a via point.")
        : "Drag a marker or the line to reshape. Tap a marker to remove it.";
    ctx.renderSearch();
    ctx.resnap();
  }

  // ---------------------------------------------------------------- routing
  function scheduleRoute() {
    clearTimeout(routeTimer);
    if (filled().length < 2) {
      routeSeq++;
      showStatus(false);
      ctx.showRoute(null);
      return;
    }
    showStatus(true, "Waiting for your edit…");
    routeTimer = setTimeout(doRoute, ROUTE_DELAY_MS);
  }
  function showStatus(on, text = "Routing…") {
    $("#custom-status").hidden = !on;
    $("#custom-status-text").textContent = text;
  }
  async function doRoute(retry = true) {
    const seq = ++routeSeq;
    showStatus(true, "Routing…");
    const body = {
      waypoints: filled().map(plain),
      loop: mode !== "none", return_mode: mode, ...ctx.prefs(), replace_id: routeId,
      snap_to_trails: snapNext,
    };
    try {
      const res = await api("/api/route", { method: "POST", body });
      if (seq !== routeSeq) return;   // a newer edit is on its way
      const first = !state.routes.length;
      routeId = res.route.id;
      if (snapNext) {
        // adopt the snapped positions (part of the drawing, not a separate undo step)
        snapNext = false;
        const w = res.route.waypoints || [];
        if (w.length === stops.length) stops.forEach((s, i) => { s.lat = w[i].lat; s.lon = w[i].lon; });
        lastSnap = snapshot();
        render();
      }
      persist();
      await ctx.showRoute(res.route, { fit: first, fresh: true, notes: res.notes });
      if (seq === routeSeq) showStatus(false);
    } catch (err) {
      if (seq !== routeSeq) return;
      if (retry && routeId && /Unknown route id/.test(err.message)) { routeId = null; return doRoute(false); }
      showStatus(false);
      toast(err.message, { error: true, ms: 8000 });
    }
  }

  // ---------------------------------------------------------------- dragging the line inserts a via
  let lineDrag = null, holdTimer = null, holdPoint = null;
  const ghostEl = document.createElement("div");
  ghostEl.className = "pin-via is-ghost";
  ghostEl.setAttribute("aria-hidden", "true");
  const ghost = new maplibregl.Marker({ element: ghostEl });

  function routeCoords() {
    const g = state.geo[state.selected];
    const out = [];
    for (const f of g?.features || []) out.push(...(out.length ? f.geometry.coordinates.slice(1) : f.geometry.coordinates));
    return { coords: out, idx: g?.properties?.waypoint_indices || [] };
  }
  function legAt(ll) {
    const { coords, idx } = routeCoords();
    let best = 0, bestD = Infinity;
    coords.forEach((c, k) => {
      const d = (c[0] - ll.lng) ** 2 + (c[1] - ll.lat) ** 2;
      if (d < bestD) { bestD = d; best = k; }
    });
    let leg = 0;
    for (let j = 0; j < idx.length - 1; j++) if (idx[j] <= best) leg = j;
    return leg;
  }
  function startLineDrag(ll) {
    closePopup();
    lineDrag = { leg: legAt(ll) };
    ghost.setLngLat(ll).addTo(map);
    map.getCanvas().style.cursor = "grabbing";
  }
  function endLineDrag(ll) {
    if (!lineDrag) return;
    const { leg } = lineDrag;
    lineDrag = null;
    ghost.remove();
    map.getCanvas().style.cursor = "";
    map.dragPan.enable();
    suppressClickUntil = Date.now() + 400;
    const fill = stops.map((s, i) => ({ s, i })).filter((x) => x.s.lat != null);
    const after = fill[Math.min(leg, fill.length - 1)];
    const stop = { key: newKey(), lat: round6(ll.lat), lon: round6(ll.lng), label: null };
    stops.splice(after.i + 1, 0, stop);
    commit();
    nameStop(stop);
  }
  const overRoute = (point) => active && state.selected && map.getLayer("sel-hit") &&
    map.queryRenderedFeatures(point, { layers: ["sel-hit"] }).length > 0;

  map.on("mousedown", "sel-hit", (e) => {
    if (!active || e.originalEvent.button !== 0 || onMarker(e) || markerDragging) return;
    e.preventDefault();   // no map panning for this gesture
    startLineDrag(e.lngLat);
  });
  map.on("mousemove", (e) => { if (lineDrag) ghost.setLngLat(e.lngLat); });
  map.on("mouseup", (e) => { if (lineDrag) endLineDrag(e.lngLat); });
  map.on("mouseenter", "sel-hit", () => { if (active && !lineDrag) map.getCanvas().style.cursor = "grab"; });
  map.on("mouseleave", "sel-hit", () => { if (!lineDrag) map.getCanvas().style.cursor = ""; });
  // touch: press and hold on the line, then drag
  map.on("touchstart", "sel-hit", (e) => {
    if (!active || e.originalEvent.touches.length !== 1 || onMarker(e) || markerDragging) return;
    holdPoint = e.point;
    const ll = e.lngLat;
    clearTimeout(holdTimer);
    holdTimer = setTimeout(() => {
      map.dragPan.disable();
      navigator.vibrate?.(15);
      startLineDrag(ll);
    }, 320);
  });
  map.on("touchmove", (e) => {
    if (lineDrag) { e.preventDefault(); ghost.setLngLat(e.lngLat); return; }
    if (holdPoint && e.point.dist(holdPoint) > 8) clearTimeout(holdTimer);
  });
  map.on("touchend", (e) => { clearTimeout(holdTimer); if (lineDrag) endLineDrag(ghost.getLngLat() || e.lngLat); });
  map.on("touchcancel", () => { clearTimeout(holdTimer); if (lineDrag) { lineDrag = null; ghost.remove(); map.dragPan.enable(); } });

  // ---------------------------------------------------------------- wiring
  modeInputs.forEach((i) => i.addEventListener("change", () => { if (i.checked) { mode = i.value; commit(); } }));
  $("#undo-btn").addEventListener("click", undo);
  $("#reverse-btn").addEventListener("click", reverse);
  $("#redo-btn").addEventListener("click", redo);
  $("#add-stop").addEventListener("click", () => {
    const stop = { key: newKey(), lat: null, lon: null, label: null };
    const at = mode === "none" && stops.length >= 2 ? stops.length - 1 : stops.length;
    stops.splice(at, 0, stop);
    renderList();
    ctx.resnap("half");
    list.querySelector(`[data-key="${stop.key}"] input`)?.focus();
  });
  $("#clear-stops").addEventListener("click", () => {
    if (!stops.length && !routeId) return;
    stops = [];
    routeId = null;
    commit();
    toast("Started a new route.", { action: "Undo", onAction: undo });
  });
  document.addEventListener("keydown", (e) => {
    if (!active || !(e.ctrlKey || e.metaKey) || e.key.toLowerCase() !== "z") return;
    if (e.target.closest("input, textarea, select")) return;
    e.preventDefault();
    e.shiftKey ? redo() : undo();
  });

  return {
    activate() {
      active = true;
      render();
      if (state.routes.length) return;
      if (routeId && filled().length >= 2) {
        api(`/api/routes/${routeId}`).then((r) => {
          // the library is the source of truth (the route may have been edited on another device)
          if (r.waypoints?.length >= 2 && JSON.stringify(r.waypoints) !== JSON.stringify(filled().map(plain))) {
            stops = r.waypoints.map((w) => ({ ...w, key: newKey() }));
            mode = r.return_mode || (r.loop === false ? "none" : "loop");
            lastSnap = snapshot();
            persist();
            render();
          }
          return ctx.showRoute(r, { fit: true });
        }).catch(() => { routeId = null; scheduleRoute(); });
      }
    },
    deactivate() {
      active = false;
      closePopup();
      clearTimeout(routeTimer);
      renderMarkers();
    },
    /** Tap on the empty map. Returns true when handled. */
    onMapClick(e) {
      if (!active || Date.now() < suppressClickUntil || markerDragging) return active;
      if (!filled().length) addPoint("start", { lat: e.lngLat.lat, lon: e.lngLat.lng }, { reverse: true });
      else openRolePopup(e.lngLat);
      return true;
    },
    onMapPress(ll) { if (active) openRolePopup(ll); },
    overRoute,
    /** A place picked from a map layer: the start if there is none, otherwise a via stop. */
    addPlace(place) { addPoint(filled().length ? "via" : "start", place, { reverse: !place.label }); },
    setStart(place) { addPoint("start", place, { reverse: !place.label }); map.easeTo({ center: [place.lon, place.lat], zoom: Math.max(map.getZoom(), 14), offset: ctx.centerOffset(), duration: ctx.reducedMotion.matches ? 0 : 700 }); },
    clearStart() { if (stops.length) { stops.shift(); commit(); } },
    startLabel() { const s = stops[0]; return s?.lat != null ? (s.label || `${s.lat.toFixed(4)}, ${s.lon.toFixed(4)}`) : ""; },
    open(summary) {
      stops = (summary.waypoints || []).map((w) => ({ ...w, key: newKey() }));
      mode = summary.return_mode || (summary.loop === false ? "none" : "loop");
      routeId = summary.id;
      undoStack.length = 0;
      redoStack.length = 0;
      lastSnap = snapshot();
      persist();
      render();
    },
    reroute: scheduleRoute,
    /** The route was deleted from the library: the next edit starts a new one. */
    forget(id) { if (routeId === id) { routeId = null; persist(); } },
    /** A freehand drawing becomes the new stop list (an undoable edit, a new library route). */
    loadDrawn(points, drawnMode) {
      stops = points.map((p) => ({ key: newKey(), lat: round6(p.lat), lon: round6(p.lon), label: null, ...(p.turn ? { turn: true } : {}) }));
      mode = drawnMode;
      routeId = null;
      snapNext = true;
      commit();
      if (stops[0]) nameStop(stops[0]);
    },
  };
}
