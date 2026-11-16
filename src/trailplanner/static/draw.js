// Freehand drawing (phase 3): draw on the map with a finger or the mouse, the line is
// turned into stops and routed on real paths through POST /api/route (one ORS request).
//
// "Same way back" on: draw only the way out. A line that crosses back over itself is a
// lollipop (stem + loop, the stem is walked back); otherwise an out-and-back.
// Off: a line that ends near its start is a loop, anything else a one-way route.

const MIN_LENGTH_M = 80;          // shorter than this is a slip of the finger, not a route
const MAX_STOPS = 12;          // enough to follow the drawing; few enough to edit by hand
const CLOSE_M = 70;            // a lollipop's loop closes within this distance
const LOOP_END_M = 150;        // a drawing that ends this close to its start is a loop

class Local {
  constructor(lat0, lon0) { this.lat0 = lat0; this.lon0 = lon0; this.kx = 111320 * Math.cos(lat0 * Math.PI / 180); }
  xy(p) { return [(p.lon - this.lon0) * this.kx, (p.lat - this.lat0) * 111320]; }
}
const dist = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);

/** Ramer-Douglas-Peucker on [x, y] points; returns kept indices. */
function simplify(pts, eps) {
  if (pts.length < 3) return pts.map((_, i) => i);
  const keep = new Uint8Array(pts.length);
  keep[0] = keep[pts.length - 1] = 1;
  const stack = [[0, pts.length - 1]];
  while (stack.length) {
    const [a, b] = stack.pop();
    const [ax, ay] = pts[a], [bx, by] = pts[b];
    const len = Math.hypot(bx - ax, by - ay) || 1;
    let worst = -1, wd = 0;
    for (let i = a + 1; i < b; i++) {
      const d = Math.abs((bx - ax) * (ay - pts[i][1]) - (ax - pts[i][0]) * (by - ay)) / len;
      if (d > wd) { wd = d; worst = i; }
    }
    if (wd > eps && worst > 0) { keep[worst] = 1; stack.push([a, worst], [worst, b]); }
  }
  return [...keep.keys()].filter((i) => keep[i]);
}

/** Points every `step` metres along a polyline of {lat, lon, x, y}; first and last included. */
function sampleAlong(line, step) {
  if (line.length < 2) return line.slice();
  const out = [line[0]];
  let carry = 0;
  for (let i = 1; i < line.length; i++) {
    const a = line[i - 1], b = line[i];
    const seg = dist([a.x, a.y], [b.x, b.y]);
    let d = step - carry;
    while (d < seg) {
      const t = d / seg;
      out.push({ lat: a.lat + t * (b.lat - a.lat), lon: a.lon + t * (b.lon - a.lon), x: a.x + t * (b.x - a.x), y: a.y + t * (b.y - a.y) });
      d += step;
    }
    carry = (carry + seg) % step;
  }
  const last = line[line.length - 1], prev = out[out.length - 1];
  if (dist([last.x, last.y], [prev.x, prev.y]) > step * 0.35) out.push(last);
  else out[out.length - 1] = last;
  return out;
}

function lengthOf(line) {
  let m = 0;
  for (let i = 1; i < line.length; i++) m += dist([line[i - 1].x, line[i - 1].y], [line[i].x, line[i].y]);
  return m;
}

/**
 * Turn a drawn line ([{lat, lon}]) into stops for /api/route.
 * Returns {stops: [{lat, lon, turn?}], mode: "mirror"|"loop"|"none", shape, km} or {error}.
 */
export function analyseDrawing(raw, { sameWayBack }) {
  if (raw.length < 2) return { error: "Draw a longer line." };
  const local = new Local(raw[0].lat, raw[0].lon);
  const pts = raw.map((p) => { const [x, y] = local.xy(p); return { ...p, x, y }; });
  const kept = simplify(pts.map((p) => [p.x, p.y]), 6).map((i) => pts[i]);
  const total = lengthOf(kept);
  if (total < MIN_LENGTH_M) return { error: "That line is very short. Zoom out a little or draw a longer line." };
  const step = (len, n) => Math.max(60, len / n);

  if (sameWayBack) {
    // lollipop: the earliest point where the line comes back to where it has been
    const dense = sampleAlong(kept, 20);
    const cum = [0];
    for (let i = 1; i < dense.length; i++) cum.push(cum[i - 1] + dist([dense[i - 1].x, dense[i - 1].y], [dense[i].x, dense[i].y]));
    const minLoop = Math.max(400, 0.2 * total);
    let close = null;
    for (let j = 0; j < dense.length && !close; j++) {
      for (let i = 0; i < j; i++) {
        if (cum[j] - cum[i] < minLoop) break;
        if (dist([dense[i].x, dense[i].y], [dense[j].x, dense[j].y]) <= CLOSE_M) { close = [i, j]; break; }
      }
    }
    if (close) {
      const [i, j] = close;
      const stemLine = dense.slice(0, i + 1), loopLine = dense.slice(i, j + 1);
      const stemLen = cum[i], loopLen = cum[j] - cum[i];
      const each = step(stemLen + loopLen, MAX_STOPS - 1);
      const stem = stemLen > 30 ? sampleAlong(stemLine, each) : [dense[0], dense[i]];
      const loop = sampleAlong(loopLine, each).slice(1, -1);   // without both ends: the turn stop closes it
      const stops = [...stem.map((p) => ({ lat: p.lat, lon: p.lon }))];
      stops[stops.length - 1].turn = true;
      stops.push(...loop.map((p) => ({ lat: p.lat, lon: p.lon })));
      if (stops.length >= 3 && stem.length >= 2) {
        return { stops, mode: "mirror", shape: "lollipop", km: (2 * stemLen + loopLen) / 1000 };
      }
    }
    const stops = sampleAlong(kept, step(total, MAX_STOPS)).map((p) => ({ lat: p.lat, lon: p.lon }));
    return { stops, mode: "mirror", shape: "out-and-back", km: 2 * total / 1000 };
  }

  const first = kept[0], last = kept[kept.length - 1];
  if (dist([first.x, first.y], [last.x, last.y]) <= LOOP_END_M && total >= 600) {
    const s = sampleAlong(kept, step(total, MAX_STOPS));
    return { stops: s.slice(0, -1).map((p) => ({ lat: p.lat, lon: p.lon })), mode: "loop", shape: "loop", km: total / 1000 };
  }
  const stops = sampleAlong(kept, step(total, MAX_STOPS)).map((p) => ({ lat: p.lat, lon: p.lon }));
  return { stops, mode: "none", shape: "a-to-b", km: total / 1000 };
}

export function initDraw(ctx) {
  const { map, $, toast, store } = ctx;
  const surface = $("#draw-surface");
  const bar = $("#draw-bar");
  const same = $("#draw-same");
  same.checked = store.get("drawSameWay", true);
  same.addEventListener("change", () => store.set("drawSameWay", same.checked));
  let active = false, stroke = null, pointerId = null;

  const setLine = (pts) => {
    const src = map.getSource("draw");
    if (src) src.setData({ type: "Feature", properties: {}, geometry: { type: "LineString", coordinates: pts.map((p) => [p.lon, p.lat]) } });
  };

  function enter() {
    if (active) return;
    active = true;
    ctx.beforeDraw();
    document.body.classList.add("is-drawing");
    surface.hidden = false;
    bar.hidden = false;
    $("#draw-btn").setAttribute("aria-pressed", "true");
    setLine([]);
    ctx.announce("Draw mode. Draw your route on the map with one finger or the mouse. Press Escape to stop.");
    $("#draw-cancel").focus({ preventScroll: true });
  }
  function exit() {
    if (!active) return;
    active = false;
    stroke = null;
    document.body.classList.remove("is-drawing");
    surface.hidden = true;
    bar.hidden = true;
    $("#draw-btn").setAttribute("aria-pressed", "false");
    setLine([]);
  }

  // Screen position inside the map, whatever the event target or pointer capture says.
  const at = (e) => {
    const r = map.getContainer().getBoundingClientRect();
    return [e.clientX - r.left, e.clientY - r.top];
  };
  surface.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    if (stroke && e.pointerId !== pointerId && e.isPrimary === false) return;  // second finger: ignore
    e.preventDefault();
    pointerId = e.pointerId;
    try { surface.setPointerCapture(e.pointerId); } catch { /* not capturable: events still reach the surface */ }
    const xy = at(e), ll = map.unproject(xy);
    stroke = { px: [xy], ll: [{ lat: ll.lat, lon: ll.lng }] };   // a new press always starts a new line
    setLine(stroke.ll);
  });
  surface.addEventListener("pointermove", (e) => {
    if (!stroke || e.pointerId !== pointerId) return;
    const xy = at(e), last = stroke.px[stroke.px.length - 1];
    if (Math.hypot(xy[0] - last[0], xy[1] - last[1]) < 4) return;
    const ll = map.unproject(xy);
    stroke.px.push(xy);
    stroke.ll.push({ lat: ll.lat, lon: ll.lng });
    setLine(stroke.ll);
  });
  const finish = (e) => {
    if (!stroke || e.pointerId !== pointerId) return;
    const drawn = stroke.ll, px = stroke.px;
    stroke = null;
    let screen = 0;
    for (let i = 1; i < px.length; i++) screen += Math.hypot(px[i][0] - px[i - 1][0], px[i][1] - px[i - 1][1]);
    if (screen < 24) { setLine([]); return; }   // a tap, not a drawing: stay in draw mode quietly
    const result = analyseDrawing(drawn, { sameWayBack: same.checked });
    if (result.error) { toast(result.error, { error: true }); setLine([]); return; }
    exit();
    ctx.useDrawing(result);
    toast(`Snapping your ${result.shape.replace(/-/g, " ")} to paths…`, { ms: 2500 });
    ctx.announce(`Drawn: ${result.shape.replace(/-/g, " ")}, about ${result.km.toFixed(1)} km. Snapping it to paths.`);
  };
  surface.addEventListener("pointerup", finish);
  // The browser took the gesture away (e.g. a system swipe): keep what was drawn if it is a line.
  surface.addEventListener("pointercancel", (e) => { if (stroke && stroke.px.length > 8) finish(e); else { stroke = null; setLine([]); } });

  $("#draw-cancel").addEventListener("click", exit);
  $("#draw-btn").addEventListener("click", () => (active ? exit() : enter()));
  $("#draw-start").addEventListener("click", enter);
  document.addEventListener("keydown", (e) => { if (active && e.key === "Escape") exit(); });

  return { enter, exit, get active() { return active; } };
}
