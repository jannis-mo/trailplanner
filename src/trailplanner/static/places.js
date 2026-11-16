// Place search with suggestions (ORS autocomplete via /api/places), as an ARIA combobox.
// Used by the top search pill and by every stop field of a custom route.

const ICON_PIN = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 21s-6.5-6-6.5-11a6.5 6.5 0 0 1 13 0c0 5-6.5 11-6.5 11Z"/><circle cx="12" cy="10" r="2.3"/></svg>';
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const shortPlace = (label) => (label || "").split(",")[0].trim();
let uid = 0;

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
        const rest = (p.label || "").startsWith(name) ? p.label.slice(name.length).replace(/^,\s*/, "") : p.label;
        return `<li role="option" id="${this.prefix}${i}" data-i="${i}" aria-selected="false">${ICON_PIN}<span><span class="p-name">${esc(name)}</span><span class="p-sub">${esc(rest)}</span></span></li>`;
      }).join("");
    this.list.hidden = false;
    this.input.setAttribute("aria-expanded", "true");
  }

  search() {
    clearTimeout(this.timer);
    const text = this.input.value.trim();
    if (text.length < 2) return this.close();
    this.timer = setTimeout(async () => {
      this.abort?.abort();
      this.abort = new AbortController();
      const near = this.near?.();
      const url = `/api/places?q=${encodeURIComponent(text)}&limit=6${near ? `&near=${near}` : ""}`;
      try {
        const res = await fetch(url, { signal: this.abort.signal });
        const data = await res.json();
        if (this.input.value.trim() !== text) return;
        if (!res.ok) return this.render([], data?.detail || "Search failed. Try again.");
        data.results.length ? this.render(data.results)
          : this.render([], `No place found for “${text}”. Try a street or village name.`);
      } catch (err) {
        if (err.name !== "AbortError") this.render([], "Search failed. Check the connection.");
      }
    }, 260);
  }

  key(e) {
    if (this.list.hidden) {
      if (e.key === "Enter") e.preventDefault();
      return;
    }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!this.results.length) return;
      this.active = (this.active + (e.key === "ArrowDown" ? 1 : -1) + this.results.length) % this.results.length;
      [...this.list.children].forEach((li, i) => li.setAttribute("aria-selected", String(i === this.active)));
      this.input.setAttribute("aria-activedescendant", `${this.prefix}${this.active}`);
    } else if (e.key === "Enter") {
      e.preventDefault();
      const pick = this.results[this.active >= 0 ? this.active : 0];
      if (pick) this.pick(pick);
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
