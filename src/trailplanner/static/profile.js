// Elevation profile on a canvas: area filled by surface class, ink line on top,
// pointer/touch scrubbing reports the nearest track point.
//
// track rows: [km, elevation_m | null, lon, lat, run_class]

// One colour per "run class": the surface, split by surroundings where that changes the run.
export const SURFACE_COLORS = {
  roadside: "#d32f2f",     // right next to a busy road
  paved: "#5d6b74",        // quiet street, cycle path, housing area
  paved_green: "#1f8a9e",  // paved, but through woods, parks or along water
  gravel: "#c27c0e",
  trail: "#1d7a45",
  unknown: "#8a959b",
  // road bike (sports.py BIKE_CLASSES)
  fast: "#d32f2f",            // fast road, no cycle lane
  main: "#ef7d1a",            // main road, no cycle lane
  lane: "#5d6b74",            // road with a cycle lane
  quiet: "#4a7fb5",           // quiet road
  cycleway: "#1f8a9e",        // separate cycle path
  cycleway_green: "#1d7a45",  // cycle path in nature
  unpaved: "#8d5a2b",         // not for a road bike
};

const PAD = { l: 40, r: 10, t: 10, b: 22 };

function niceStep(range, target) {
  const raw = range / Math.max(1, target);
  const mag = 10 ** Math.floor(Math.log10(raw));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * mag >= raw) return m * mag;
  return 10 * mag;
}

export class Profile {
  constructor(canvas, { onScrub, onLeave } = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.track = [];
    this.cursor = null;
    this.marks = { snowLine: null, nights: [] };
    this.onScrub = onScrub;
    this.onLeave = onLeave;
    this.font = getComputedStyle(document.body).fontFamily;
    new ResizeObserver(() => this.draw()).observe(canvas);

    const at = (ev) => {
      const rect = canvas.getBoundingClientRect();
      return this.indexAt(ev.clientX - rect.left);
    };
    const move = (ev) => {
      if (!this.track.length) return;
      const i = at(ev);
      if (i == null) return;
      this.cursor = i;
      this.draw();
      this.onScrub?.(this.track[i], i);
    };
    canvas.addEventListener("pointerdown", (ev) => { this.active = true; move(ev); });
    canvas.addEventListener("pointermove", (ev) => {
      // mouse: follow the pointer; touch/pen: only while pressed
      if (ev.pointerType === "mouse" || this.active) move(ev);
    });
    const end = (ev) => {
      this.active = false;
      if (ev.type === "pointerleave" && ev.pointerType === "mouse") this.clearCursor();
    };
    canvas.addEventListener("pointerup", end);
    canvas.addEventListener("pointercancel", end);
    canvas.addEventListener("pointerleave", end);

    // keyboard: arrows move the cursor along the route
    canvas.tabIndex = 0;
    canvas.addEventListener("keydown", (ev) => {
      if (!this.track.length) return;
      const step = ev.shiftKey ? 10 : 2;
      let i = this.cursor ?? 0;
      if (ev.key === "ArrowRight") i = Math.min(this.track.length - 1, i + step);
      else if (ev.key === "ArrowLeft") i = Math.max(0, i - step);
      else if (ev.key === "Home") i = 0;
      else if (ev.key === "End") i = this.track.length - 1;
      else if (ev.key === "Escape") { this.clearCursor(); return; }
      else return;
      ev.preventDefault();
      this.cursor = i;
      this.draw();
      this.onScrub?.(this.track[i], i);
    });
  }

  clearCursor() {
    this.cursor = null;
    this.draw();
    this.onLeave?.();
  }

  /** Extra marks: the estimated snow line (m, or null) and the overnight stops of a multi-day hike (km). */
  setMarks({ snowLine = this.marks.snowLine, nights = this.marks.nights } = {}) {
    this.marks = { snowLine, nights };
    this.draw();
  }

  setTrack(track) {
    this.track = track || [];
    this.cursor = null;
    const els = this.track.map((t) => t[1]).filter((e) => e != null);
    if (els.length) {
      const lo = Math.min(...els), hi = Math.max(...els);
      const span = Math.max(40, hi - lo);
      this.yMin = Math.floor((lo - span * 0.12) / 10) * 10;
      this.yMax = Math.ceil((hi + span * 0.12) / 10) * 10;
    }
    this.xMax = this.track.length ? this.track[this.track.length - 1][0] : 1;
    this.draw();
  }

  x(km, w) { return PAD.l + (km / (this.xMax || 1)) * (w - PAD.l - PAD.r); }
  y(ele, h) { return PAD.t + (1 - (ele - this.yMin) / (this.yMax - this.yMin || 1)) * (h - PAD.t - PAD.b); }

  indexAt(px) {
    const w = this.canvas.clientWidth;
    const km = ((px - PAD.l) / (w - PAD.l - PAD.r)) * this.xMax;
    let best = null, bestD = Infinity;
    for (let i = 0; i < this.track.length; i++) {
      const d = Math.abs(this.track[i][0] - km);
      if (d < bestD) { bestD = d; best = i; }
    }
    return best;
  }

  draw() {
    const { canvas, ctx } = this;
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (!w || !h) return;
    const dpr = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const pts = this.track.filter((t) => t[1] != null);
    ctx.font = `500 11px ${this.font}`;
    ctx.fillStyle = "#4b5b63";
    if (pts.length < 2) {
      ctx.fillText("No elevation data for this route", PAD.l, h / 2);
      return;
    }
    const base = h - PAD.b;

    // grid + y labels
    ctx.strokeStyle = "#e3e8e5";
    ctx.lineWidth = 1;
    const yStep = niceStep(this.yMax - this.yMin, 3);
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let e = Math.ceil(this.yMin / yStep) * yStep; e <= this.yMax; e += yStep) {
      const yy = Math.round(this.y(e, h)) + 0.5;
      ctx.beginPath(); ctx.moveTo(PAD.l, yy); ctx.lineTo(w - PAD.r, yy); ctx.stroke();
      ctx.fillText(`${e} m`, PAD.l - 6, yy);
    }
    // x labels
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const xStep = niceStep(this.xMax, w < 420 ? 4 : 6);
    for (let k = 0; k <= this.xMax + 1e-6; k += xStep) {
      ctx.fillText(k === 0 ? "0 km" : `${+k.toFixed(1)}`, this.x(k, w), base + 6);
    }

    // area fills, one run per surface class
    let runStart = 0;
    for (let i = 1; i <= pts.length; i++) {
      if (i < pts.length && pts[i][4] === pts[runStart][4]) continue;
      const end = Math.min(i, pts.length - 1);
      ctx.beginPath();
      ctx.moveTo(this.x(pts[runStart][0], w), base);
      for (let j = runStart; j <= end; j++) ctx.lineTo(this.x(pts[j][0], w), this.y(pts[j][1], h));
      ctx.lineTo(this.x(pts[end][0], w), base);
      ctx.closePath();
      ctx.fillStyle = SURFACE_COLORS[pts[runStart][4]] || SURFACE_COLORS.unknown;
      ctx.globalAlpha = 0.8;
      ctx.fill();
      ctx.globalAlpha = 1;
      runStart = i;
    }
    // outline
    ctx.beginPath();
    pts.forEach((p, j) => (j ? ctx.lineTo : ctx.moveTo).call(ctx, this.x(p[0], w), this.y(p[1], h)));
    ctx.strokeStyle = "#1c2a31";
    ctx.lineWidth = 1.75;
    ctx.lineJoin = "round";
    ctx.stroke();

    // overnight stops of a multi-day hike
    ctx.setLineDash([3, 3]);
    ctx.strokeStyle = "#8e1b1b";
    ctx.fillStyle = "#8e1b1b";
    ctx.lineWidth = 1.25;
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.font = `600 10px ${this.font}`;
    this.marks.nights.forEach((km, n) => {
      const nx = Math.round(this.x(km, w)) + 0.5;
      ctx.beginPath(); ctx.moveTo(nx, PAD.t + 12); ctx.lineTo(nx, base); ctx.stroke();
      ctx.fillText(`Night ${n + 1}`, Math.min(w - PAD.r - 18, Math.max(PAD.l + 18, nx)), PAD.t);
    });
    // estimated snow line: dashed, with the route above it tinted
    const snow = this.marks.snowLine;
    if (snow != null && snow < this.yMax) {
      const sy = Math.round(this.y(Math.max(snow, this.yMin), h)) + 0.5;
      ctx.save();
      ctx.beginPath();
      ctx.rect(PAD.l, PAD.t, w - PAD.l - PAD.r, sy - PAD.t);
      ctx.clip();
      ctx.beginPath();
      ctx.moveTo(this.x(pts[0][0], w), base);
      pts.forEach((p) => ctx.lineTo(this.x(p[0], w), this.y(p[1], h)));
      ctx.lineTo(this.x(pts[pts.length - 1][0], w), base);
      ctx.closePath();
      ctx.fillStyle = "rgba(255, 255, 255, 0.7)";
      ctx.fill();
      ctx.restore();
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = "#1565c0";
      ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(PAD.l, sy); ctx.lineTo(w - PAD.r, sy); ctx.stroke();
      ctx.font = `600 10px ${this.font}`;
      ctx.fillStyle = "#1565c0";
      ctx.textAlign = "right";
      ctx.textBaseline = "bottom";
      ctx.fillText(`snow line ~${snow} m`, w - PAD.r - 2, sy - 2);
    }
    ctx.setLineDash([]);

    // cursor
    if (this.cursor != null && this.track[this.cursor]) {
      const t = this.track[this.cursor];
      const cx = this.x(t[0], w);
      ctx.strokeStyle = "#1c2a31";
      ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(cx, PAD.t); ctx.lineTo(cx, base); ctx.stroke();
      if (t[1] != null) {
        ctx.beginPath();
        ctx.arc(cx, this.y(t[1], h), 5, 0, Math.PI * 2);
        ctx.fillStyle = "#ffffff"; ctx.fill();
        ctx.lineWidth = 2.5; ctx.stroke();
      }
    }
  }
}
