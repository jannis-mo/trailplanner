// Place search with suggestions (ORS autocomplete via /api/places), as an ARIA combobox.
// Used by the top search pill and by every stop field of a custom route.

const ICON_PIN = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s-6.5-6-6.5-11a6.5 6.5 0 0 1 13 0c0 5-6.5 11-6.5 11Z"/><circle cx="12" cy="10" r="2.3"/></svg>';
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const shortPlace = (label) => (label || "").split(",")[0].trim();
let uid = 0;

/** Swiss grid (LV95 or LV03, east then north) to WGS84, swisstopo's approximate formulas (about 1 m). */
function swissToWgs(e, n) {
  const lv95 = e > 2e6;
  const y = (e - (lv95 ? 2600000 : 600000)) / 1e6, x = (n - (lv95 ? 1200000 : 200000)) / 1e6;
  const lon = 2.6779094 + 4.728982 * y + 0.791484 * y * x + 0.1306 * y * x * x - 0.0436 * y ** 3;
  const lat = 16.9023892 + 3.238272 * x - 0.270978 * y * y - 0.002528 * x * x - 0.0447 * y * y * x - 0.014 * x ** 3;
  return { lat: (lat * 100) / 36, lon: (lon * 100) / 36 };
}

/**
 * Coordinates typed into a search field, or null. Understands
 *   47.0168, 9.4466   ·   N 47.0168 E 9.4466   ·   47°01'00.5"N 9°26'47.8"E
 *   Swiss grid: 2'749'500, 1'208'300 (LV95) or 749500 / 208300 (LV03).
 */
export function parseCoords(text) {
  const t = text.trim().replace(/[′’']{2}|″/g, '"').replace(/[′’]/g, "'");
  const grid = t.replace(/['\u2019\s]/g, (c) => (c.trim() ? "" : " ")).match(/^(\d{6,7}(?:\.\d+)?)\s*[,;/ ]\s*(\d{6,7}(?:\.\d+)?)$/);
  if (grid) {
    let [a, b] = [+grid[1], +grid[2]];
    if (a < b) [a, b] = [b, a];   // east is the larger number in both Swiss grids
    const ok = (a > 2.4e6 && a < 2.9e6 && b > 1.05e6 && b < 1.35e6) || (a > 4.4e5 && a < 9e5 && b > 5e4 && b < 3.5e5);
    if (ok) return done(swissToWgs(a, b));
  }
  const part = String.raw`([NSEWO])?\s*(-?\d+(?:\.\d+)?)\s*°?\s*(?:(\d+(?:\.\d+)?)\s*'\s*)?(?:(\d+(?:\.\d+)?)\s*"\s*)?([NSEWO])?`;
  const m = t.match(new RegExp(`^${part}\s*[,; ]\s*${part}$`, "i"));
  if (!m) return null;
  const val = (deg, min, sec, h1, h2) => {
    const h = (h1 || h2 || "").toUpperCase();
    let v = Math.abs(+deg) + (+min || 0) / 60 + (+sec || 0) / 3600;
    if (String(deg).startsWith("-") || h === "S" || h === "W") v = -v;
    return { v, h, frac: min != null || sec != null || String(deg).includes(".") };
  };
  let a = val(m[2], m[3], m[4], m[1], m[5]), b = val(m[7], m[8], m[9], m[6], m[10]);
  if (!a.frac && !b.frac && !a.h && !b.h) return null;   // "12 15": rather a house number than a place on earth
  if ("EWO".includes(a.h || "-") && "NS".includes(b.h || "-")) [a, b] = [b, a];
  if (Math.abs(a.v) > 90 || Math.abs(b.v) > 180) return null;
  return done({ lat: a.v, lon: b.v });

  function done({ lat, lon }) {
    const label = `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
    return { lat: +lat.toFixed(6), lon: +lon.toFixed(6), label, name: label, coords: true };
  }
}

export class Autocomplete {
  /**
   * @param {HTMLInputElement} input
   * @param {HTMLElement} list  a <ul> used as the listbox
   * @param {{onPick: (place) => void, near?: () => string|null, onInput?: () => void}} opts
   */
  constructor(input, list, { onPick, near, onInput } = {}) {
    this.input = input;
    this.list = list;
    this.onPick = onPick;
    this.near = near;
    this.results = [];
    this.active = -1;
    this.shownFor = null;   // the text the listed matches belong to
    this.prefix = `pl${++uid}-`;
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-expanded", "false");
    if (!list.id) list.id = `${this.prefix}list`;
    input.setAttribute("aria-controls", list.id);
    list.setAttribute("role", "listbox");

    input.addEventListener("input", () => { onInput?.(); this.search(); });
    input.addEventListener("keydown", (e) => this.key(e));
    input.addEventListener("blur", () => setTimeout(() => { if (!list.matches(":hover")) this.close(); }, 150));
    list.addEventListener("pointerdown", (e) => e.preventDefault()); // keep focus in the input
    list.addEventListener("click", (e) => {
      const li = e.target.closest("li[data-i]");
      if (li) this.pick(this.results[+li.dataset.i]);
    });
  }

  close() {
    this.list.hidden = true;
    this.input.setAttribute("aria-expanded", "false");
    this.input.removeAttribute("aria-activedescendant");
    this.active = -1;
  }

  render(items, message) {
    this.results = items;
    this.active = -1;
    this.list.innerHTML = message
      ? `<li class="p-empty" role="option" aria-disabled="true">${esc(message)}</li>`
      : items.map((p, i) => {
        const name = p.name || shortPlace(p.label);
        const rest = p.sub ?? ((p.label || "").startsWith(name) ? p.label.slice(name.length).replace(/^,\s*/, "") : p.label);
        return `<li role="option" id="${this.prefix}${i}" data-i="${i}" aria-selected="false">${ICON_PIN}<span><span class="p-name">${esc(name)}</span><span class="p-sub">${esc(rest)}</span></span></li>`;
      }).join("");
    this.list.hidden = false;
    this.input.setAttribute("aria-expanded", "true");
  }

  /** Ask the server for matches. Returns [] when nothing matches, null when a newer lookup took over. */
  async lookup(text) {
    this.abort?.abort();
    const at = parseCoords(text);
    if (at) {   // coordinates need no search
      this.shownFor = text;
      this.render([{ ...at, sub: "Coordinates" }]);
      return [at];
    }
    const ctl = (this.abort = new AbortController());
    const near = this.near?.();
    const url = `/api/places?q=${encodeURIComponent(text)}&limit=6${near ? `&near=${near}` : ""}`;
    try {
      const res = await fetch(url, { signal: ctl.signal });
      const data = await res.json();
      if (!res.ok) { this.render([], data?.detail || "Search failed. Try again."); return null; }
      this.shownFor = text;
      data.results.length ? this.render(data.results)
        : this.render([], `No place found for “${text}”. Check the spelling or try a nearby town.`);
      return data.results;
    } catch (err) {
      if (err.name !== "AbortError") this.render([], "Search failed. Check the connection.");
      return null;
    }
  }

  search() {
    clearTimeout(this.timer);
    const text = this.input.value.trim();
    if (text.length < 2) return this.close();
    this.timer = setTimeout(() => {
      if (this.input.value.trim() === text) this.lookup(text);
    }, 260);
  }

  /** Enter / the keyboard's search key: take the highlighted match, or the best one. */
  async submit() {
    clearTimeout(this.timer);
    const text = this.input.value.trim();
    if (text.length < 2) return;
    let results = this.results;
    if (this.list.hidden || this.shownFor !== text) {
      this.input.setAttribute("aria-busy", "true");
      results = await this.lookup(text);
      this.input.removeAttribute("aria-busy");
      if (!results) return;
    }
    const pick = results[this.active >= 0 ? this.active : 0];
    if (pick) this.pick(pick);
  }

  key(e) {
    if (e.key === "Enter") {
      e.preventDefault();
      this.submit();
      return;
    }
    if (this.list.hidden) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!this.results.length) return;
      this.active = (this.active + (e.key === "ArrowDown" ? 1 : -1) + this.results.length) % this.results.length;
      [...this.list.children].forEach((li, i) => li.setAttribute("aria-selected", String(i === this.active)));
      this.input.setAttribute("aria-activedescendant", `${this.prefix}${this.active}`);
    } else if (e.key === "Escape") {
      e.stopPropagation();
      this.close();
    }
  }

  pick(place) {
    this.close();
    this.input.blur();
    this.onPick?.(place);
  }
}
