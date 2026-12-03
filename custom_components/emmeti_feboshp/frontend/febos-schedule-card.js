// Lovelace editor for the daily program stored on the FEBOS controller.
const labels = {
  it: {
    title: "Programma ambiente", comfort: "Comfort", eco: "Attenuazione",
    start: "Inizio comfort", end: "Inizio attenuazione", save: "Salva", saving: "Salvataggio…",
    unavailable: "Orari FEBOS non disponibili", order: "L’inizio comfort deve precedere l’attenuazione.",
    confirmed: "Orari confermati dal FEBOS.", changed: "Orari aggiornati dal FEBOS. Verifica le modifiche.",
    effect: "In attenuazione", invalidTime: "Inserisci un orario tra 00:00 e 23:59.",
  },
  en: {
    title: "Room schedule", comfort: "Comfort", eco: "Setback",
    start: "Comfort start", end: "Setback start", save: "Save", saving: "Saving…",
    unavailable: "FEBOS schedule unavailable", order: "Comfort must start before setback.",
    confirmed: "Times confirmed by FEBOS.", changed: "Times updated by FEBOS. Review your changes.",
    effect: "During setback", invalidTime: "Enter a time between 00:00 and 23:59.",
  },
};

const QUARTER = 15;
const LAST_QUARTER = 24 * 60 - QUARTER;

function formatTime(minutes) {
  return [Math.floor(minutes / 60), minutes % 60].map(n => String(n).padStart(2, "0")).join(":");
}

function parseTime(text) {
  // Accept 20:30 and 2030 so numeric phone keyboards do not need a colon.
  const match = /^([01]?\d|2[0-3]):?([0-5]\d)$/.exec(text);
  return match ? Number(match[1]) * 60 + Number(match[2]) : null;
}

class FebosScheduleCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
  }

  setConfig(config) {
    if (!config.entity?.startsWith("climate.")) throw new Error("Specify a FEBOS climate entity.");
    this.entity = config.entity;
    this.base = null;
    this.lang = null;
    this.message = "";
    this.update();
  }

  getCardSize() { return 3; }

  set hass(value) {
    this.ha = value;
    this.update();
  }

  update() {
    if (!this.ha || !this.entity) return;
    const lang = this.ha.language?.startsWith("it") ? "it" : "en";
    if (this.lang !== lang) {
      this.lang = lang;
      this.words = labels[lang];
      this.build();
    }
    const entity = this.ha.states[this.entity];
    const attrs = entity?.attributes ?? {};
    const times = [attrs.comfort_start_minutes, attrs.attenuation_start_minutes];
    const ready = entity && !["unavailable", "unknown"].includes(entity.state) &&
      times.every(t => Number.isInteger(t) && t >= 0 && t < 1440) && times[0] <= times[1];
    if (!ready) {
      this.editingField = null;
      this.base = null;
      this.draft = [null, null];
    } else if (!this.base || times.some((t, i) => t !== this.base[i])) {
      this.editingField = null;
      const wasEditing = this.base && this.draft.some((t, i) => t !== this.base[i]);
      const matchesDraft = this.draft && times.every((t, i) => t === this.draft[i]);
      if (!matchesDraft) this.message = wasEditing && !this.busy ? this.words.changed : "";
      this.base = times;
      this.draft = [...times];
    }
    this.draw(attrs);
  }

  build() {
    const w = this.words;
    this.shadowRoot.innerHTML = `
      <style>
        :host {display:block}
        ha-card {padding:20px;color:var(--primary-text-color);font-family:var(--paper-font-body1_-_font-family,inherit)}
        h2 {margin:0 0 16px;font-size:1.2rem;font-weight:500}
        .key,.scale,.actions {display:flex;align-items:center;gap:12px}
        .key,.scale,.message,.effect {font-size:.875rem;color:var(--secondary-text-color)}
        .key span::before {content:"";display:inline-block;width:.7em;height:.7em;margin-inline-end:.4em;border-radius:50%;background:var(--primary-color)}
        .key span:last-child::before {background:var(--disabled-text-color)}
        .scale,.actions {justify-content:space-between}
        .bar {position:relative;margin:10px 9px 0;height:32px;--left:0%;--right:0%}
        .track {position:absolute;inset:10px 0;border-radius:6px;background:var(--disabled-text-color)}
        .window {position:absolute;left:var(--left);right:calc(100% - var(--right));height:100%;background:var(--primary-color)}
        input[type=range] {appearance:none;-webkit-appearance:none;position:absolute;left:-9px;top:0;width:calc(100% + 18px);height:32px;margin:0;background:transparent;pointer-events:none}
        input[type=range]::-webkit-slider-thumb {appearance:none;width:18px;height:26px;border-radius:6px;background:var(--card-background-color,white);border:2px solid var(--primary-color);pointer-events:auto;cursor:ew-resize}
        input[type=range]::-moz-range-thumb {width:15px;height:23px;border-radius:6px;background:var(--card-background-color,white);border:2px solid var(--primary-color);pointer-events:auto;cursor:ew-resize}
        input[type=range]:focus-visible {z-index:1;outline:2px solid var(--primary-color)}
        .fields {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin:16px 0 10px}
        label {display:grid;gap:4px;font-size:.875rem}
        .fields input {min-width:0;padding:7px;color:inherit;background:var(--secondary-background-color);border:1px solid var(--divider-color);border-radius:6px;font:inherit;font-variant-numeric:tabular-nums}
        button {border:0;border-radius:8px;padding:8px 16px;color:var(--text-primary-color,white);background:var(--primary-color);font:inherit;cursor:pointer}
        button:disabled {opacity:.5;cursor:default}
        .effect {margin:0 0 8px}
        [hidden] {display:none!important}
      </style>
      <ha-card>
        <h2>${w.title}</h2>
        <div class="editor">
          <div class="key"><span>${w.comfort}</span><span>${w.eco}</span></div>
          <div class="bar">
            <div class="track"><div class="window"></div></div>
            <input type="range" min="0" max="1439" step="15" aria-label="${w.start}">
            <input type="range" min="0" max="1439" step="15" aria-label="${w.end}">
          </div>
          <div class="scale"><span>00:00</span><span>12:00</span><span>24:00</span></div>
          <div class="fields">
            <label>${w.start}<input type="text" inputmode="numeric" placeholder="HH:MM" maxlength="5" autocomplete="off"></label>
            <label>${w.end}<input type="text" inputmode="numeric" placeholder="HH:MM" maxlength="5" autocomplete="off"></label>
          </div>
          <p class="effect"></p>
        </div>
        <div class="actions"><span class="message" role="status"></span><button>${w.save}</button></div>
      </ha-card>`;
    this.ranges = [...this.shadowRoot.querySelectorAll("input[type=range]")];
    this.times = [...this.shadowRoot.querySelectorAll(".fields input")];
    this.ranges.forEach((input, i) => {
      input.oninput = () => this.moveSlider(i, Math.round(Number(input.value) / QUARTER));
      input.onkeydown = event => {
        const minute = Number(input.value);
        if (["ArrowRight", "ArrowUp"].includes(event.key)) {
          event.preventDefault();
          this.moveSlider(i, Math.floor(minute / QUARTER) + 1);
        } else if (["ArrowLeft", "ArrowDown"].includes(event.key)) {
          event.preventDefault();
          this.moveSlider(i, Math.ceil(minute / QUARTER) - 1);
        }
      };
    });
    this.times.forEach((input, i) => {
      input.oninput = () => {
        this.editingField = i;
        this.edit(i, parseTime(input.value));
      };
      input.onblur = () => {
        this.editingField = null;
        if (this.draft[i] != null) input.value = formatTime(this.draft[i]);
      };
    });
    this.shadowRoot.querySelector("button").onclick = () => this.save();
  }

  moveSlider(index, quarter) {
    const [start, end] = this.draft;
    const first = index === 1 && start != null ? (Math.floor(start / QUARTER) + 1) * QUARTER : 0;
    const last = index === 0 && end != null ? (Math.ceil(end / QUARTER) - 1) * QUARTER : LAST_QUARTER;
    if (first > last) {
      this.update(); // No quarter fits on this side of the other boundary.
      return;
    }
    this.edit(index, Math.max(first, Math.min(last, quarter * QUARTER)));
  }

  edit(index, value) {
    this.draft[index] = value == null ? null : Math.max(0, Math.min(1439, value));
    this.message = "";
    this.update();
  }

  draw(attrs) {
    const el = selector => this.shadowRoot.querySelector(selector);
    el(".editor").hidden = !this.base;
    const [start, end] = this.draft;
    const valid = start != null && end != null && start < end;
    this.ranges.forEach((range, i) => {
      const value = this.draft[i];
      range.disabled = this.times[i].disabled = !this.base || !!this.busy;
      const position = value ?? this.base?.[i] ?? 0;
      // Keep an exact manual/device time visible until this particular thumb is moved.
      range.step = position % QUARTER ? "1" : String(QUARTER);
      range.value = position;
      range.setAttribute("aria-valuetext", value == null ? "" : formatTime(value));
      const field = this.times[i];
      field.setAttribute("aria-invalid", String(!!this.base && value == null));
      if (!this.base) field.value = "";
      else if (this.editingField !== i && value != null) field.value = formatTime(value);
    });
    const bar = el(".bar");
    bar.style.setProperty("--left", (100 * start / 1439) + "%");
    bar.style.setProperty("--right", (100 * end / 1439) + "%");
    const { comfort_temperature_c: comfort, attenuation_c: delta, winter_mode: winter } = attrs;
    const effect = el(".effect");
    effect.hidden = !Number.isFinite(comfort) || !Number.isFinite(delta) || typeof winter !== "boolean";
    if (!effect.hidden) {
      const fmt = new Intl.NumberFormat(this.lang, {maximumFractionDigits: 1});
      effect.textContent = this.words.effect + " · " + fmt.format(comfort) + " → " +
        fmt.format(comfort + (winter ? -delta : delta)) + " °C";
    }
    el(".message").textContent = !this.base ? this.words.unavailable :
      this.message || (start == null || end == null ? this.words.invalidTime : !valid ? this.words.order : "");
    const button = el("button");
    button.disabled = !valid || !this.base || !!this.busy || this.draft.every((t,i) => t === this.base[i]);
    button.textContent = this.busy ? this.words.saving : this.words.save;
  }

  async save() {
    if (this.shadowRoot.querySelector("button").disabled) return;
    const [comfort, setback] = this.draft.map(formatTime);
    this.busy = true;
    this.update();
    try {
      await this.ha.callService("emmeti_feboshp", "set_daily_schedule", {
        entity_id: this.entity, comfort_start: comfort, attenuation_start: setback,
      });
      this.message = this.words.confirmed;
    } catch (error) {
      this.message = error.message || String(error);
    } finally {
      this.busy = false;
      this.update();
    }
  }
}

if (!customElements.get("febos-schedule-card")) {
  customElements.define("febos-schedule-card", FebosScheduleCard);
}
