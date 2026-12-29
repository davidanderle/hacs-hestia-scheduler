/**
 * hestia-schedule-card.js
 * Lovelace card for Hestia Scheduler.
 */

const DOMAIN = "hestia_scheduler";
const WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const WEEKDAY_LABELS = {
  mon: "Monday", tue: "Tuesday", wed: "Wednesday", thu: "Thursday",
  fri: "Friday", sat: "Saturday", sun: "Sunday",
};
const PRESET_LABELS = {
  home: "Home", away: "Away", eco: "Eco",
  sleep: "Sleep", boost: "Boost", comfort: "Comfort",
};
const PRESET_MDI = {
  home: "mdi:home", away: "mdi:account-arrow-right", eco: "mdi:leaf",
  sleep: "mdi:bed", boost: "mdi:rocket-launch", comfort: "mdi:white-balance-sunny",
};
const TOTAL_MINS = 1440;
const LABEL_W = 80;
const MARKER_W = 3;
const ROW_GAP = 8;

function timeToMinutes(t) {
  const [h, m] = t.split(":").map(Number);
  return h * 60 + m;
}
function minutesToTime(m) {
  const h = Math.floor(m / 60) % 24;
  const min = m % 60;
  return `${String(h).padStart(2,"0")}:${String(min).padStart(2,"0")}`;
}
// ---- Server time ----
// Slot times are server wall-clock times, so every "now", weekday and
// date shown or computed by the card uses the Home Assistant server's time
// zone, never the viewing device's (nor the user-profile time zone option).

let SERVER_TZ;
const PARTS_FORMATTERS = new Map();
const SHORT_WEEKDAYS = {Mon:"mon", Tue:"tue", Wed:"wed", Thu:"thu", Fri:"fri", Sat:"sat", Sun:"sun"};
const pad2 = v => String(v).padStart(2, "0");

function setServerTimeZone(tz) {
  if (!tz || tz === SERVER_TZ) return;
  try {
    new Intl.DateTimeFormat("en-US", {timeZone: tz});
    SERVER_TZ = tz;
  } catch {
    console.warn(`Hestia Scheduler: unknown server time zone ${tz}, using the browser's`);
  }
}

function browserTimeZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone; } catch { return undefined; }
}

// "(Europe/London)" when the viewer is in another time zone, else "".
function serverTzLabel() {
  return SERVER_TZ && SERVER_TZ !== browserTimeZone() ? `(${SERVER_TZ})` : "";
}

// Robust timestamp parsing (iOS Safari rejects "YYYY-MM-DD HH:MM", >3
// fractional digits and "+0000" offsets).  Returns a Date or null.
function parseTimestamp(value) {
  if (value instanceof Date) return isNaN(value.getTime()) ? null : value;
  if (typeof value === "number") { const d = new Date(value); return isNaN(d.getTime()) ? null : d; }
  if (typeof value !== "string" || !value.trim()) return null;
  const s = value.trim()
    .replace(/^(\d{4}-\d{2}-\d{2})[ ]+(?=\d)/, "$1T")
    .replace(/(\.\d{3})\d+/, "$1")
    .replace(/([+-]\d{2})(\d{2})$/, "$1:$2");
  const d = new Date(s);
  return isNaN(d.getTime()) ? null : d;
}

// {year, month, day, weekday ("mon".."sun"), hour, minute, second} of an
// instant in the server time zone.
function serverParts(instant = new Date()) {
  const d = parseTimestamp(instant);
  if (!d) return null;
  const key = SERVER_TZ ?? "";
  let fmt = PARTS_FORMATTERS.get(key);
  if (!fmt) {
    fmt = new Intl.DateTimeFormat("en-US", {
      timeZone: SERVER_TZ, hourCycle: "h23", weekday: "short",
      year: "numeric", month: "numeric", day: "numeric",
      hour: "numeric", minute: "numeric", second: "numeric",
    });
    PARTS_FORMATTERS.set(key, fmt);
  }
  const p = {};
  for (const part of fmt.formatToParts(d)) p[part.type] = part.value;
  return {
    year: Number(p.year), month: Number(p.month), day: Number(p.day),
    weekday: SHORT_WEEKDAYS[p.weekday],
    hour: Number(p.hour) % 24, minute: Number(p.minute), second: Number(p.second),
  };
}

function serverMinutesNow() {
  const p = serverParts();
  return p.hour * 60 + p.minute;
}

// Server UTC offset in minutes at an instant (e.g. 60 during BST).
function serverOffsetMinutes(instant) {
  const p = serverParts(instant);
  const wall = Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second);
  return Math.round((wall - Math.floor(instant.getTime() / 1000) * 1000) / 60000);
}

// Calendar date arithmetic without any time zone: returns {year, month, day}.
function addDays(year, month, day, days) {
  const d = new Date(Date.UTC(year, month - 1, day + days));
  return {year: d.getUTCFullYear(), month: d.getUTCMonth() + 1, day: d.getUTCDate()};
}

// Absolute instant of a server wall-clock time; `minutes` may exceed 1440.
// DST gap (e.g. 01:30 on the last Sunday of March in London): shifted
// forward by the gap (→ 02:30 BST).  DST overlap (01:30 on the last Sunday
// of October): the first occurrence (BST) is used.
function serverWallToInstant(year, month, day, minutes) {
  const wall = Date.UTC(year, month - 1, day, 0, minutes);
  const hour = 3600000;
  const before = serverOffsetMinutes(new Date(wall - 24 * hour));
  const after = serverOffsetMinutes(new Date(wall + 24 * hour));
  const target = new Date(wall);
  const matches = [...new Set([before, after])]
    .map(offset => new Date(wall - offset * 60000))
    .filter(candidate => {
      const p = serverParts(candidate);
      return p.year === target.getUTCFullYear() && p.month === target.getUTCMonth() + 1 &&
        p.day === target.getUTCDate() && p.hour === target.getUTCHours() &&
        p.minute === target.getUTCMinutes();
    })
    .sort((a, b) => a - b);
  return matches[0] ?? new Date(wall - before * 60000);
}

// ISO 8601 with the server's UTC offset, e.g. "2026-03-29T02:30:00+01:00".
function formatServerIso(instant) {
  const p = serverParts(instant);
  const offset = serverOffsetMinutes(instant);
  const sign = offset < 0 ? "-" : "+";
  const abs = Math.abs(offset);
  return `${p.year}-${pad2(p.month)}-${pad2(p.day)}T${pad2(p.hour)}:${pad2(p.minute)}:${pad2(p.second)}` +
    `${sign}${pad2(Math.floor(abs / 60))}:${pad2(abs % 60)}`;
}

function todayWeekday() {
  return serverParts().weekday;
}
// Server calendar date ({year, month, day}) of `day` in the current week.
function dateForWeekday(day) {
  const now = serverParts();
  return addDays(now.year, now.month, now.day, WEEKDAYS.indexOf(day) - WEEKDAYS.indexOf(now.weekday));
}
function holidayAffectsSegment(day, startMinutes, endMinutes, holiday) {
  if (!holiday?.active || !holiday?.affected || !holiday.set_at || !holiday.until) return false;
  const base = dateForWeekday(day);
  const start = serverWallToInstant(base.year, base.month, base.day, startMinutes);
  const end = serverWallToInstant(base.year, base.month, base.day, endMinutes);
  const holidayStart = parseTimestamp(holiday.set_at);
  const holidayEnd = parseTimestamp(holiday.until);
  return !!holidayStart && !!holidayEnd && start < holidayEnd && end > holidayStart;
}
function formatHolidayDateTime(value) {
  const d = parseTimestamp(value);
  if (!d) return value ?? "";
  return new Intl.DateTimeFormat(undefined, {
    timeZone: SERVER_TZ,
    weekday: "short", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit",
  }).format(d);
}
// datetime-local value in SERVER wall-clock time: `value`, or tomorrow 18:00.
function dateTimeLocalValue(value) {
  let date, hour, minute;
  if (value) {
    const p = serverParts(value);
    if (!p) return "";
    date = p; hour = p.hour; minute = p.minute;
  } else {
    const now = serverParts();
    date = addDays(now.year, now.month, now.day, 1);
    hour = 18; minute = 0;
  }
  return `${date.year}-${pad2(date.month)}-${pad2(date.day)}T${pad2(hour)}:${pad2(minute)}`;
}
// datetime-local value (server wall-clock time) → ISO 8601 with offset.
function serverInputToIso(value) {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?$/.exec(value ?? "");
  if (!m) return null;
  const [year, month, day, hour, minute] = m.slice(1).map(Number);
  if (month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59) return null;
  return formatServerIso(serverWallToInstant(year, month, day, hour * 60 + minute));
}
function lerp(v, lo, hi, oLo, oHi) {
  return oLo + ((v - lo) / (hi - lo)) * (oHi - oLo);
}
function tempColor(temp) {
  const c = Math.max(6, Math.min(25, temp));
  const hue = lerp(c, 6, 25, 240, 0);
  const lig = Math.max(40, Math.min(58, lerp(c, 6, 25, 40, 58)));
  return `hsl(${hue.toFixed(0)},80%,${lig.toFixed(0)}%)`;
}
// The room temperature a slot aims for: while the thermostat is cooling that is
// the slot's upper temperature, if it has one.
function resolveTemp(slot, zone) {
  if (slot.temperature != null) return zone?.cooling ? slot.temperature_high ?? slot.temperature : slot.temperature;
  const value = zone?.preset_temperatures?.[slot.preset];
  return Number.isFinite(Number(value)) ? Number(value) : 15;
}
function slotColor(slot, zone) { return tempColor(resolveTemp(slot, zone)); }
// "20.0°C", or "20.0–25.0°C" for a target with an upper temperature.
function targetLabel(target) {
  const high = target.temperature_high;
  return `${Number(target.temperature).toFixed(1)}${high != null ? `–${Number(high).toFixed(1)}` : ""}°C`;
}
// A second, "cool above" temperature only makes sense if the thermostat does both.
function hasTwoTargets(zone) { return !!(zone?.can_heat && zone?.can_cool); }

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
}
function presetLabel(preset) {
  return PRESET_LABELS[preset] ?? preset.charAt(0).toUpperCase() + preset.slice(1).replace(/_/g, " ");
}
// <option>s for the presets the zone's thermostat supports.  A selected preset
// it no longer supports stays listed, so that opening the editor cannot change it.
function presetOptions(zone, selected) {
  const modes = zone?.preset_modes ?? [];
  const all = selected == null || modes.includes(selected) ? modes : [selected, ...modes];
  return all.map(p =>
    `<option value="${escapeHtml(p)}"${selected === p ? " selected" : ""}>${escapeHtml(presetLabel(p))}</option>`
  ).join("");
}
// Preset to start from when switching from a direct temperature.
function defaultPreset(zone, preferred) {
  const modes = zone?.preset_modes ?? [];
  return modes.includes(preferred) ? preferred : modes[0] ?? null;
}

function presetIcon(preset, size, color) {
  if (!preset) return "";
  const icon = PRESET_MDI[preset] ?? "mdi:thermostat";
  return `<ha-icon icon="${icon}" style="--mdc-icon-size:${size}px;color:${color};vertical-align:middle;"></ha-icon>`;
}

function actionIcon(cooling, size) {
  return `<ha-icon icon="${cooling ? "mdi:snowflake" : "mdi:fire"}" style="--mdc-icon-size:${size}px;color:${cooling ? "#4FC3F7" : "var(--error-color,#ef5350)"};"></ha-icon>`;
}

function buildSegments(slots) {
  if (!slots.length) return [];
  const sorted = [...slots].sort((a,b) => timeToMinutes(a.time) - timeToMinutes(b.time));
  return sorted.map((slot, i) => {
    const start = timeToMinutes(slot.time);
    const end = i + 1 < sorted.length ? timeToMinutes(sorted[i+1].time) : TOTAL_MINS;
    return {
      slot, startMinutes: start, endMinutes: end,
      widthPct: ((end - start) / TOTAL_MINS) * 100,
      leftPct: (start / TOTAL_MINS) * 100,
    };
  });
}

// The part of a pre-heat band (server start weekday/minutes → target slot)
// drawn on `rowDay`.  A band may span several days (long Holiday-return
// leads); the crossing is decided by weekday, not by start > target time.
// Fractions locate the piece within the whole band for colour blending.
function preheatPiece(startDay, startMins, targetDay, targetMins, rowDay) {
  const startIdx = WEEKDAYS.indexOf(startDay);
  const daySpan = (WEEKDAYS.indexOf(targetDay) - startIdx + 7) % 7;
  const total = daySpan * TOTAL_MINS + targetMins - startMins;
  if (startIdx < 0 || total <= 0) return null;
  const rowOffset = (WEEKDAYS.indexOf(rowDay) - startIdx + 7) % 7;
  if (rowOffset > daySpan) return null;
  const startMinutes = rowOffset === 0 ? startMins : 0;
  const endMinutes = rowOffset === daySpan ? targetMins : TOTAL_MINS;
  const before = rowOffset * TOTAL_MINS - startMins;
  return {
    startMinutes, endMinutes, showFire: rowOffset === 0,
    fromFraction: (before + startMinutes) / total,
    toFraction: (before + endMinutes) / total,
  };
}

function activePresetNow(zone) {
  const day = todayWeekday();
  const slots = zone.days?.[day] ?? [];
  if (!WEEKDAYS.some(d => (zone.days?.[d] ?? []).length)) return null;
  const nowMins = serverMinutesNow();
  const sorted = [...slots].sort((a, b) => timeToMinutes(a.time) - timeToMinutes(b.time));
  let active = null;
  for (const s of sorted) {
    if (timeToMinutes(s.time) <= nowMins) active = s;
  }
  if (!active) {
    // Before today's first slot: the last slot of the most recent earlier
    // day is still active (was: today's last slot).
    const dayIdx = WEEKDAYS.indexOf(day);
    for (let back = 1; back <= 7 && !active; back++) {
      const prev = zone.days?.[WEEKDAYS[(dayIdx - back + 7) % 7]] ?? [];
      if (prev.length) {
        active = [...prev].sort((a, b) => timeToMinutes(a.time) - timeToMinutes(b.time))[prev.length - 1];
      }
    }
  }
  return active?.preset ?? null;
}

// ---- Day Row ----

class HestiaScheduleDayRow extends HTMLElement {
  set day(d) { this._day = d; this._render(); }
  set zone(z) { this._zone = z; this._render(); }
  set isToday(v) { this._isToday = v; this._render(); this._startNowTimer(); }
  set disabled(v) { this._disabled = v; this._render(); }
  set holiday(v) {
    const key = v ? `${v.active}|${v.set_at}|${v.until}|${JSON.stringify(v.target)}` : "";
    if (key === this._holidayKey) return;
    this._holidayKey = key;
    this._holiday = v;
    this._render();
  }
  set preheat(p) {
    const key = JSON.stringify(p ?? []);
    if (key === this._preheatKey) return;
    this._preheatKey = key;
    this._preheat = p ?? [];
    this._render();
  }
  // "heating", "cooling" or anything else the thermostat reports.
  set action(v) {
    if (v === this._action) return;
    this._action = v;
    this._render();
  }

  connectedCallback() {
    this.addEventListener("click", () => {
      if (this._day) this.dispatchEvent(new CustomEvent("hestia-edit-day",
        { detail: { day: this._day }, bubbles: true, composed: true }));
    });
    this.addEventListener("mouseenter", () => {
      this.style.background = "rgba(var(--rgb-primary-color, 255,152,0), .08)";
    });
    this.addEventListener("mouseleave", () => {
      this.style.background = "";
    });
  }

  disconnectedCallback() { this._stopNowTimer(); }

  _startNowTimer() {
    this._stopNowTimer();
    if (!this._isToday) return;
    this._nowTimer = setInterval(() => {
      const el = this.querySelector(".now-needle");
      if (!el) return;
      el.style.left = (serverMinutesNow() / TOTAL_MINS * 100).toFixed(2) + "%";
    }, 60000);
  }

  _stopNowTimer() {
    if (this._nowTimer) { clearInterval(this._nowTimer); this._nowTimer = null; }
  }

  _render() {
    if (!this._day || !this._zone) return;
    const slots = this._zone.days[this._day] ?? [];
    const segs = buildSegments(slots);
    const label = WEEKDAY_LABELS[this._day];
    const barOpacity = this._disabled ? 0.3 : 1;

    const overrides = this._zone?.slot_overrides ?? {};
    const segHtml = segs.length > 0
      ? segs.map((s, i) => {
          const color = slotColor(s.slot, this._zone);
          const overrideKey = `${this._day}:${s.slot.time}`;
          const override = overrides[overrideKey];
          const holidayAffected = holidayAffectsSegment(
            this._day, s.startMinutes, s.endMinutes, this._holiday
          );
          let lbl, bell;
          if (holidayAffected) {
            const holidayTarget = this._holiday?.target ?? this._zone.holiday_target ?? {preset:"away"};
            const holidayColor = "#CE93D8";
            lbl = holidayTarget.preset
              ? presetIcon(holidayTarget.preset, 15, holidayColor)
              : `<span style="font-size:.72em;font-weight:600;color:${holidayColor};">${targetLabel(holidayTarget)}</span>`;
            bell = "";
          } else if (override) {
            const restoredPreset = override.restored_preset;
            const restoredTemp = override.restored_temp;
            const overrideColor = "var(--error-color,#ef5350)";
            if (restoredPreset) {
              lbl = presetIcon(restoredPreset, 15, overrideColor);
            } else if (restoredTemp != null) {
              lbl = `<span style="font-size:.72em;font-weight:600;color:${overrideColor};">${Number(restoredTemp).toFixed(1)}°C</span>`;
            } else {
              lbl = `<ha-icon icon="mdi:undo" style="--mdc-icon-size:15px;color:${overrideColor};vertical-align:middle;"></ha-icon>`;
            }
            bell = "";
          } else {
            const icon = s.slot.preset ? presetIcon(s.slot.preset, 15, "#fff") : "";
            lbl = s.slot.preset
              ? icon
              : `<span style="font-size:.72em;font-weight:600;">${targetLabel(s.slot)}</span>`;
            bell = s.slot.preemptable
              ? `<ha-icon icon="mdi:bell-alert" style="--mdc-icon-size:12px;color:#FFD54F;vertical-align:middle;margin-left:2px;"></ha-icon>` : "";
          }
          const show = s.widthPct > 4;
          const divider = i > 0
            ? "border-left:2px solid var(--card-background-color, #1c1c1c);" : "";
          return `<div style="position:absolute;top:0;height:100%;left:${s.leftPct.toFixed(3)}%;width:${s.widthPct.toFixed(3)}%;background:${color};display:flex;align-items:center;justify-content:center;overflow:hidden;box-sizing:border-box;${divider}">${show ? `<span style="color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.4);white-space:nowrap;display:inline-flex;align-items:center;position:relative;z-index:4;">${lbl}${bell}</span>` : ""}</div>`;
        }).join("")
      : `<div style="height:100%;display:flex;align-items:center;justify-content:center;font-size:.72em;color:var(--secondary-text-color);">Click to edit</div>`;

    const todayColor = this._isToday
      ? "color:var(--primary-color, #03a9f4);font-weight:700;"
      : "color:var(--primary-text-color);font-weight:400;";

    this.style.cssText = `display:flex;align-items:center;gap:${ROW_GAP}px;cursor:pointer;border-radius:6px;padding:1px 0;transition:background .12s;`;
    this.title = "Click to edit";

    const sepHtml = segs.length > 1
      ? segs.slice(1).map(s =>
          `<div style="position:absolute;top:0;width:1px;height:100%;left:${s.leftPct.toFixed(3)}%;background:rgba(0,0,0,0.2);z-index:4;pointer-events:none;"></div>`
        ).join("")
      : "";

    const preheatHtml = (this._preheat ?? []).map(ph => {
      if (!ph.active || ph.startMinutes >= ph.endMinutes) return "";
      const gradLeft = (ph.startMinutes / TOTAL_MINS * 100).toFixed(3);
      const gradWidth = ((ph.endMinutes - ph.startMinutes) / TOTAL_MINS * 100).toFixed(3);
      const fireLeft = (ph.startMinutes / TOTAL_MINS * 100).toFixed(3);
      const fire = ph.showFire
        ? `<div style="position:absolute;bottom:0;left:${fireLeft}%;z-index:5;pointer-events:none;line-height:0;transform:translateX(-50%);filter:drop-shadow(0 0 1px rgba(0,0,0,.9));">${actionIcon(ph.cooling, 10)}</div>`
        : "";
      return `<div style="position:absolute;top:0;height:100%;left:${gradLeft}%;width:${gradWidth}%;background:linear-gradient(to right, ${ph.currentSlotColor}, ${ph.nextSlotColor});z-index:3;pointer-events:none;opacity:1;"></div>${fire}`;
    }).join("");

    let timeIndicator = "";
    if (this._isToday) {
      const nowPct = (serverMinutesNow() / TOTAL_MINS * 100).toFixed(2);
      const fireIcon = this._action === "heating" || this._action === "cooling"
        ? `<div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);line-height:0;filter:drop-shadow(0 0 2px rgba(0,0,0,.8)) drop-shadow(0 0 4px rgba(0,0,0,.4));">${actionIcon(this._action === "cooling", 16)}</div>`
        : "";
      timeIndicator = `<div class="now-needle" style="position:absolute;top:-1px;bottom:-1px;left:${nowPct}%;width:2px;background:var(--primary-color,#03a9f4);z-index:6;border-radius:1px;box-shadow:0 0 3px var(--primary-color,#03a9f4);overflow:visible;">${fireIcon}</div>`;
    }

    this.innerHTML = `
      <span style="width:${LABEL_W}px;font-size:.82em;flex-shrink:0;${todayColor}">${label}</span>
      <div style="width:${MARKER_W}px;height:26px;border-radius:2px;background:var(--primary-color,#03a9f4);flex-shrink:0;visibility:${this._isToday?"visible":"hidden"};"></div>
      <div class="tl" style="position:relative;height:26px;flex:1;min-width:0;background:var(--secondary-background-color,#333);border-radius:5px;overflow:hidden;opacity:${barOpacity};">${segHtml}${sepHtml}${preheatHtml}${timeIndicator}</div>`;
  }
}
customElements.define("hestia-day-row", HestiaScheduleDayRow);

// ---- Editor Dialog ----

class HestiaScheduleEditor extends HTMLElement {
  constructor() { super(); this._slots = []; this._copyDays = new Set(); }

  open(zone, day) {
    this._zone = zone; this._day = day;
    this._slots = (zone.days[day] ?? []).map(s => ({...s}));
    this._copyDays = new Set();
    this._render();
    this.style.display = "block";
  }
  close() { this.style.display = "none"; }
  connectedCallback() {
    this.style.display = "none";
    this.style.position = "fixed";
    this.style.inset = "0";
    this.style.zIndex = "9999";
  }

  _sortedSlots() {
    return [...this._slots].sort((a,b) => timeToMinutes(a.time) - timeToMinutes(b.time));
  }

  _renderTimeline() {
    const sorted = this._sortedSlots();
    if (!sorted.length) return "";
    return sorted.map((slot, i) => {
      const start = timeToMinutes(slot.time);
      const end = i+1 < sorted.length ? timeToMinutes(sorted[i+1].time) : TOTAL_MINS;
      const l = (start/TOTAL_MINS*100).toFixed(2);
      const w = ((end-start)/TOTAL_MINS*100).toFixed(2);
      const divider = i > 0 ? "border-left:2px solid var(--card-background-color,#1c1c1c);" : "";
      return `<div style="position:absolute;top:0;height:100%;left:${l}%;width:${w}%;background:${slotColor(slot, this._zone)};${divider}box-sizing:border-box;"></div>`;
    }).join("");
  }

  _render() {
    if (!this._day || !this._zone) return;
    const sorted = this._sortedSlots();
    const twoTargets = hasTwoTargets(this._zone);
    const inputStyle = "padding:4px 6px;border-radius:4px;border:1px solid var(--divider-color,#555);background:var(--card-background-color,#1c1c1c);color:var(--primary-text-color);";

    const headerHtml = `
      <div style="display:grid;grid-template-columns:84px 1fr auto 32px;align-items:center;gap:8px;padding:0 8px 2px;font-size:.7em;font-weight:600;color:var(--secondary-text-color);text-transform:uppercase;letter-spacing:.04em;">
        <span>Time</span>
        <span>Target</span>
        <span title="Notification lead time before this transition fires">Notify before</span>
        <span></span>
      </div>`;

    const slotsHtml = sorted.map((slot, i) => {
      const isPreset = slot.preset != null;
      const color = slotColor(slot, this._zone);
      const presetOpts = presetOptions(this._zone, slot.preset);
      const canToggle = isPreset || defaultPreset(this._zone, "home") != null;

      const valHtml = isPreset
        ? `<div style="display:inline-flex;align-items:center;gap:4px;">${presetIcon(slot.preset,18,"var(--primary-text-color)")}<select data-idx="${i}" data-field="preset" style="${inputStyle}">${presetOpts}</select></div>`
        : `<input type="number" data-idx="${i}" data-field="temperature" value="${slot.temperature??20}" min="5" max="30" step="0.5" title="${twoTargets ? "Heat below" : "Target temperature"}" style="width:${twoTargets ? 56 : 72}px;${inputStyle}">${twoTargets
          ? `<span>–</span><input type="number" data-idx="${i}" data-field="temperature_high" value="${slot.temperature_high ?? ""}" min="5" max="35" step="0.5" placeholder="cool" title="Cool above (optional)" style="width:56px;${inputStyle}">` : ""}`;

      const toggleLabel = isPreset ? "°C" : "Preset";
      const toggleTitle = isPreset ? "Switch to direct temperature" : "Switch to preset mode";

      const preemptOpacity = slot.preemptable ? 1 : 0.3;
      const preemptHtml = `
        <div style="display:flex;align-items:center;gap:3px;white-space:nowrap;">
          <input type="checkbox" data-idx="${i}" data-field="preemptable"${slot.preemptable?" checked":""} title="Notify before this transition" style="width:15px;height:15px;accent-color:var(--primary-color,#03a9f4);cursor:pointer;flex-shrink:0;">
          <input type="number" data-idx="${i}" data-field="preempt_lead_minutes" value="${slot.preempt_lead_minutes ?? 15}" min="1" max="120" step="1" title="Minutes before transition" style="width:38px;padding:2px 3px;font-size:.78em;border-radius:4px;border:1px solid var(--divider-color,#555);background:var(--card-background-color,#1c1c1c);color:var(--primary-text-color);opacity:${preemptOpacity};text-align:center;">
          <span style="font-size:.68em;color:var(--secondary-text-color);opacity:${preemptOpacity};">m</span>
        </div>`;

      return `
        <div style="display:grid;grid-template-columns:84px 1fr auto 32px;align-items:center;gap:8px;background:var(--secondary-background-color,#333);border-radius:8px;padding:8px;">
          <input type="time" data-idx="${i}" data-field="time" value="${slot.time}" style="width:78px;${inputStyle}">
          <div style="display:flex;align-items:center;gap:6px;">
            <div style="width:12px;height:12px;border-radius:3px;background:${color};flex-shrink:0;"></div>
            ${valHtml}
            ${canToggle ? `<button data-idx="${i}" data-action="toggle-type" title="${toggleTitle}" style="font-size:.72em;padding:2px 8px;border:1px solid var(--divider-color,#555);border-radius:12px;cursor:pointer;background:transparent;color:var(--primary-text-color);white-space:nowrap;">→ ${toggleLabel}</button>` : ""}
          </div>
          ${preemptHtml}
          <button data-idx="${i}" data-action="remove" title="Remove slot" style="background:none;border:none;cursor:pointer;color:var(--error-color,#c00);padding:2px;display:flex;align-items:center;justify-content:center;">
            <ha-icon icon="mdi:delete" style="--mdc-icon-size:20px;"></ha-icon>
          </button>
        </div>`;
    }).join("");

    const copyHtml = WEEKDAYS.filter(d => d !== this._day).map(d => {
      const sel = this._copyDays.has(d) ? "background:var(--primary-color,#03a9f4);color:#fff;border-color:var(--primary-color,#03a9f4);" : "";
      return `<span data-day="${d}" style="padding:3px 10px;border-radius:12px;border:1px solid var(--divider-color,#555);cursor:pointer;font-size:.82em;color:var(--primary-text-color);${sel}">${WEEKDAY_LABELS[d].slice(0,3)}</span>`;
    }).join("");

    this.innerHTML = `
      <div style="position:absolute;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;" id="overlay">
        <div style="background:var(--card-background-color,#1c1c1c);border-radius:12px;padding:20px 24px;width:min(620px,95vw);max-height:90vh;overflow-y:auto;box-shadow:0 8px 32px rgba(0,0,0,.3);display:flex;flex-direction:column;gap:12px;color:var(--primary-text-color);">
          <h2 style="margin:0;font-size:1.1em;">${WEEKDAY_LABELS[this._day]} – ${this._zone.name}</h2>
          <div style="position:relative;height:28px;background:var(--secondary-background-color,#333);border-radius:6px;overflow:hidden;">${this._renderTimeline()}</div>
          ${headerHtml}
          <div id="slots" style="display:flex;flex-direction:column;gap:6px;">${slotsHtml}</div>
          <button id="add-btn" style="align-self:flex-start;background:var(--primary-color,#03a9f4);color:#fff;border:none;border-radius:6px;padding:6px 14px;cursor:pointer;font-size:.85em;">+ Add slot</button>
          <div><strong style="font-size:.85em;">Copy to days:</strong><div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px;" id="copy-days">${copyHtml}</div></div>
          <div style="display:flex;justify-content:flex-end;gap:10px;">
            <button id="cancel-btn" style="padding:8px 18px;border:1px solid var(--divider-color,#555);border-radius:6px;background:none;cursor:pointer;color:var(--primary-text-color);">Cancel</button>
            <button id="save-btn" style="padding:8px 18px;background:var(--primary-color,#03a9f4);color:#fff;border:none;border-radius:6px;cursor:pointer;">Save</button>
          </div>
        </div>
      </div>`;

    this.querySelector("#overlay").addEventListener("click", e => { if(e.target.id==="overlay") this.close(); });
    this.querySelector("#cancel-btn").addEventListener("click", () => this.close());
    this.querySelector("#save-btn").addEventListener("click", () => this._save());
    this.querySelector("#add-btn").addEventListener("click", () => {
      const last = this._slots[this._slots.length-1];
      const newMin = last ? (timeToMinutes(last.time)+60)%TOTAL_MINS : 480;
      this._slots.push({ time: minutesToTime(newMin), temperature: 20, preset: null, preemptable: false, preempt_lead_minutes: 15 });
      this._render();
    });
    this.querySelector("#copy-days").querySelectorAll("[data-day]").forEach(el => {
      el.addEventListener("click", () => {
        const day = el.dataset.day;
        if (this._copyDays.has(day)) {
          this._copyDays.delete(day);
          el.style.background = ""; el.style.color = "var(--primary-text-color)"; el.style.borderColor = "var(--divider-color,#555)";
        } else {
          this._copyDays.add(day);
          el.style.background = "var(--primary-color,#03a9f4)"; el.style.color = "#fff"; el.style.borderColor = "var(--primary-color,#03a9f4)";
        }
      });
    });
    this.querySelector("#slots").addEventListener("change", e => this._onChange(e));
    this.querySelector("#slots").addEventListener("input", e => this._onInput(e));
    this.querySelector("#slots").addEventListener("click", e => this._onAction(e));
  }

  _onChange(e) {
    const t = e.target;
    const idx = parseInt(t.dataset.idx);
    if (isNaN(idx)) return;
    const field = t.dataset.field;
    const sortedMap = this._sortedSlots().map((s,i) => this._slots.indexOf(s));
    const actual = sortedMap[idx];
    const slot = {...this._slots[actual]};
    if (field === "time") {
      // Changing a time can change the sort order; the rows' data-idx values
      // refer to the OLD order, so later edits hit the wrong slot unless the
      // editor is re-rendered.
      if (!t.value) { this._render(); return; }
      slot.time = t.value; this._slots[actual] = slot; this._render(); return;
    }
    else if (field === "temperature") {
      const v = parseFloat(t.value);
      if (isNaN(v)) { t.value = slot.temperature ?? 20; return; }
      slot.temperature = v;
      if (slot.temperature_high != null && slot.temperature_high < v) {
        slot.temperature_high = v; this._slots[actual] = slot; this._render(); return;
      }
    }
    else if (field === "temperature_high") {
      const v = parseFloat(t.value);
      slot.temperature_high = isNaN(v) ? null : Math.max(v, slot.temperature ?? v);
      if (slot.temperature_high !== v) t.value = slot.temperature_high ?? "";
    }
    else if (field === "preset") slot.preset = t.value;
    else if (field === "preemptable") { slot.preemptable = t.checked; this._slots[actual]=slot; this._render(); return; }
    else if (field === "preempt_lead_minutes") { slot.preempt_lead_minutes = parseInt(t.value) || 15; this._slots[actual]=slot; return; }
    this._slots[actual] = slot;
    const swatches = this.querySelectorAll("[style*='width:12px']");
    if (swatches[idx]) swatches[idx].style.background = slotColor(slot, this._zone);
    const tl = this.querySelector("[style*='position:relative;height:28px']");
    if (tl) tl.innerHTML = this._renderTimeline();
  }

  _onInput(e) {
    const t = e.target;
    if (t.dataset.field === "preempt_lead_minutes") {
      const idx = parseInt(t.dataset.idx);
      if (isNaN(idx)) return;
      const sortedMap = this._sortedSlots().map(s => this._slots.indexOf(s));
      const actual = sortedMap[idx];
      this._slots[actual] = {...this._slots[actual], preempt_lead_minutes: parseInt(t.value) || 15};
    }
  }

  _onAction(e) {
    let t = e.target;
    while (t && !t.dataset.action && t !== this) t = t.parentElement;
    if (!t || !t.dataset.action) return;
    const idx = parseInt(t.dataset.idx);
    const sortedMap = this._sortedSlots().map(s => this._slots.indexOf(s));
    const actual = sortedMap[idx];
    if (t.dataset.action === "remove") {
      this._slots.splice(actual, 1);
      this._render();
    } else if (t.dataset.action === "toggle-type") {
      const s = this._slots[actual];
      if (s.preset != null) this._slots[actual] = {
        ...s,
        preset: null,
        temperature: resolveTemp(s, this._zone),
      };
      else this._slots[actual] = {...s, temperature: null, temperature_high: null, preset: defaultPreset(this._zone, "home")};
      this._render();
    }
  }

  _save() {
    if (!this._day || !this._zone) return;
    const finalSlots = this._sortedSlots();
    const targetDays = [this._day, ...this._copyDays];
    this.dispatchEvent(new CustomEvent("hestia-save-schedule",
      { detail: { zone_id: this._zone.zone_id, days: targetDays, slots: finalSlots }, bubbles: true, composed: true }));
    this.close();
  }
}
customElements.define("hestia-schedule-editor", HestiaScheduleEditor);

// ---- Main card ----

class HestiaScheduleCard extends HTMLElement {
  setConfig(config) { this._config = config; if (!this._hass) this._renderSkeleton(); }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    setServerTimeZone(hass?.config?.time_zone);
    if (first) { this._loadZones(); this._subscribe(); }
    else if (this._zones) this._refreshTodayRow();
  }

  connectedCallback() { this._subscribe(); this._bindCardEvents(); }
  disconnectedCallback() { if (this._unsub) { this._unsub(); this._unsub = null; } }

  async _loadZones() {
    if (!this._hass) return;
    try {
      let zones = await this._ws("zones");
      if (this._config?.zone_id) {
        zones = zones.filter(z => z.zone_id === this._config.zone_id);
      }
      this._zones = zones;
      if (!this._activeZoneId || !this._zones.find(z => z.zone_id === this._activeZoneId)) {
        this._activeZoneId = this._config?.default_zone ?? this._zones[0]?.zone_id ?? null;
      }
      this._render();
    } catch(e) { console.error("Hestia Scheduler: load error", e); }
  }

  async _subscribe() {
    if (!this._hass || this._unsub) return;
    try {
      this._unsub = await this._hass.connection.subscribeMessage(
        () => this._loadZones(),
        { type: `${DOMAIN}/subscribe` }
      );
    } catch {}
  }

  _renderSkeleton() {
    this.innerHTML = `<ha-card><div style="padding:16px;color:var(--secondary-text-color)">Loading Hestia Scheduler…</div></ha-card>`;
  }

  async _ws(type, data = {}) {
    try {
      return await this._hass.callWS({type: `${DOMAIN}/${type}`, ...data});
    } catch (err) {
      const message = err?.message || String(err) || "Hestia Scheduler request failed";
      this.dispatchEvent(new CustomEvent("hass-notification", {
        detail: {message}, bubbles: true, composed: true,
      }));
      throw err;
    }
  }

  _setHolidayError(message = "") {
    const el = this.querySelector("#holiday-error");
    if (el) el.textContent = message;
  }

  _render() {
    const zones = this._zones ?? [];
    const zone = zones.find(z => z.zone_id === this._activeZoneId) ?? zones[0];
    const holiday = zone?.holiday;
    const today = todayWeekday();
    this._renderedToday = today;
    const tzLabel = serverTzLabel();
    const tzLabelHtml = tzLabel
      ? ` <span title="Times are in the Home Assistant server's time zone" style="font-size:.85em;color:var(--secondary-text-color);font-weight:400;">${tzLabel}</span>`
      : "";
    const multiZone = zones.length > 1;

    const tabsHtml = zones.map(z => {
      const active = z.zone_id === this._activeZoneId;
      const tempColor = active ? "rgba(255,255,255,.8)" : "var(--secondary-text-color)";
      const tempStr = (this._config?.show_current_temp !== false && z.current_temperature != null)
        ? `<ha-icon icon="mdi:thermometer" style="--mdc-icon-size:16px;vertical-align:middle;color:${tempColor};"></ha-icon> <span style="font-size:.85em;color:${tempColor};">${z.current_temperature.toFixed(1)}°C</span>` : "";
      const disabledBadge = !z.enabled
        ? `<span style="font-size:.65em;color:var(--error-color,#ef5350);font-weight:600;text-transform:uppercase;letter-spacing:.03em;">off</span>` : "";
      const curPreset = z.holiday?.active && z.holiday?.affected
        ? z.holiday.target?.preset
        : activePresetNow(z);
      const presetIconColor = active ? "rgba(255,255,255,.85)" : "var(--secondary-text-color)";
      const curPresetIcon = curPreset ? presetIcon(curPreset, 16, presetIconColor) : "";

      if (!multiZone) {
        return `<div style="display:inline-flex;align-items:center;gap:6px;padding:4px 2px;font-size:.92em;font-weight:600;color:var(--primary-text-color);">${curPresetIcon} ${z.name} ${disabledBadge} ${tempStr}</div>`;
      }
      const activeStyle = active
        ? "font-weight:700;color:var(--primary-text-color);background:var(--primary-color,#03a9f4);color:#fff;border-radius:8px;"
        : "font-weight:400;color:var(--secondary-text-color);background:none;border-radius:8px;";
      const opacity = !z.enabled ? "opacity:.55;" : "";
      return `<button data-zone="${z.zone_id}" style="display:inline-flex;align-items:center;gap:4px;padding:5px 12px;border:none;${activeStyle}${opacity}cursor:pointer;font-size:.92em;white-space:nowrap;transition:background .15s,color .15s;">${curPresetIcon} ${z.name} ${disabledBadge} ${tempStr}</button>`;
    }).join("");

    const tickHtml = Array.from({length: 25}, (_, h) => {
      const pct = (h / 24 * 100).toFixed(2);
      return `<span style="position:absolute;left:${pct}%;transform:translateX(-50%);font-size:.58em;color:var(--secondary-text-color);user-select:none;bottom:1px;">${h}</span>`;
    }).join("");
    const axisRow = `
      <div style="display:flex;align-items:flex-end;gap:${ROW_GAP}px;padding:1px 0;">
        <span style="width:${LABEL_W}px;flex-shrink:0;"></span>
        <div style="width:${MARKER_W}px;flex-shrink:0;"></div>
        <div style="flex:1;min-width:0;position:relative;height:16px;">${tickHtml}</div>
      </div>`;

    const rowsHtml = WEEKDAYS.map(day =>
      `<hestia-day-row data-day="${day}" data-today="${day===today}"></hestia-day-row>`
    ).join("");

    const disabledLabel = zone && !zone.enabled
      ? `<span style="font-size:.78em;color:var(--error-color,#ef5350);font-weight:600;margin-right:auto;">Schedule disabled</span>` : "";
    const enableBtn = zone
      ? `<button data-zone="${zone.zone_id}" data-enabled="${zone.enabled}" style="font-size:.8em;padding:4px 12px;border:1px solid var(--divider-color,#555);border-radius:6px;background:none;cursor:pointer;color:var(--primary-text-color);">${zone.enabled?"Disable zone":"Enable zone"}</button>`
      : "";

    const holidayBanner = holiday?.active
      ? `<div style="margin:4px 16px 6px;padding:8px 10px;border-radius:8px;background:rgba(156,39,176,.14);border:1px solid rgba(206,147,216,.45);display:flex;align-items:center;gap:8px;font-size:.82em;">
          <ha-icon icon="mdi:palm-tree" style="--mdc-icon-size:18px;color:#CE93D8;"></ha-icon>
          <span style="flex:1;"><strong>Holiday until ${formatHolidayDateTime(holiday.until)}</strong>${holiday.return_preheat_start ? ` · return pre-heat from ~${formatHolidayDateTime(holiday.return_preheat_start)}` : ""}${tzLabelHtml}</span>
          <button id="holiday-cancel" style="padding:3px 10px;border:1px solid var(--divider-color,#555);border-radius:6px;background:none;color:var(--primary-text-color);cursor:pointer;">Cancel</button>
        </div>` : "";

    const holidayTarget = zone?.holiday_target ?? {preset:"away", temperature:null};
    const holidayIsPreset = holidayTarget.preset != null;
    const holidayPresetOptions = presetOptions(zone, holidayTarget.preset);
    const holidayCanToggle = holidayIsPreset || defaultPreset(zone, "away") != null;
    const holidayValueControl = holidayIsPreset
      ? `<select id="holiday-target-preset" style="padding:3px 5px;border-radius:5px;border:1px solid var(--divider-color,#555);background:var(--card-background-color,#1c1c1c);color:var(--primary-text-color);">${holidayPresetOptions}</select>`
      : `<input id="holiday-target-temperature" type="number" value="${holidayTarget.temperature ?? 12}" min="5" max="30" step="0.5" style="width:58px;padding:3px 5px;border-radius:5px;border:1px solid var(--divider-color,#555);background:var(--card-background-color,#1c1c1c);color:var(--primary-text-color);">`;
    const holidayHighControl = !holidayIsPreset && hasTwoTargets(zone)
      ? `<span>–</span><input id="holiday-target-high" type="number" value="${holidayTarget.temperature_high ?? ""}" min="5" max="35" step="0.5" placeholder="cool" title="Cool above (optional)" style="width:58px;padding:3px 5px;border-radius:5px;border:1px solid var(--divider-color,#555);background:var(--card-background-color,#1c1c1c);color:var(--primary-text-color);">` : "";
    const holidayControl = zone
      ? `<div style="display:inline-flex;align-items:center;gap:5px;margin-right:auto;font-size:.8em;">
          <span>Holiday mode:</span>${holidayValueControl}${holidayHighControl}
          ${holidayCanToggle ? `<button id="holiday-target-toggle" title="Switch between preset and direct temperature" style="font-size:.9em;padding:2px 7px;border:1px solid var(--divider-color,#555);border-radius:10px;background:none;color:var(--primary-text-color);cursor:pointer;">→ ${holidayIsPreset ? "°C" : "Preset"}</button>` : ""}
        </div>` : "";
    const holidayUntilValue = dateTimeLocalValue(holiday?.active ? holiday.until : null);
    const holidaySetControl = zone
      ? `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;justify-content:flex-end;">
          <input id="holiday-until" type="datetime-local" value="${holidayUntilValue}" aria-label="Holiday return date and time${tzLabel ? ` ${tzLabel}` : ""}" style="padding:4px 6px;border-radius:6px;border:1px solid var(--divider-color,#555);background:var(--card-background-color,#1c1c1c);color:var(--primary-text-color);font-size:.78em;">${tzLabel ? `<span title="Times are in the Home Assistant server's time zone" style="font-size:.7em;color:var(--secondary-text-color);">${tzLabel}</span>` : ""}
          <button id="holiday-apply" style="display:inline-flex;align-items:center;gap:4px;padding:4px 10px;border:none;border-radius:6px;background:var(--primary-color,#03a9f4);color:#fff;cursor:pointer;font-size:.78em;"><ha-icon icon="mdi:palm-tree" style="--mdc-icon-size:16px;"></ha-icon>${holiday?.active ? "Update" : "Holiday"}</button>
          <span id="holiday-error" role="alert" style="width:100%;text-align:right;color:var(--error-color,#ef5350);font-size:.7em;min-height:1em;"></span>
        </div>` : "";

    this.innerHTML = zones.length === 0
      ? `<ha-card><div style="padding:24px;text-align:center;color:var(--secondary-text-color)">No zones configured. Add zones via the integration settings.</div></ha-card>
         <hestia-schedule-editor id="editor"></hestia-schedule-editor>`
      : `<ha-card>
          <div style="padding:12px 16px 0;display:flex;align-items:flex-start;justify-content:space-between;gap:12px;flex-wrap:wrap;">
            <span style="font-size:1.1em;font-weight:600;line-height:30px;">Heating Schedule</span>
            ${holidaySetControl}
          </div>
          ${holidayBanner}
          <div style="display:flex;gap:4px;padding:8px 16px 6px;overflow-x:auto;scrollbar-width:none;">${tabsHtml}</div>
          <div style="padding:2px 16px 0;">${axisRow}</div>
          <div id="week-grid" style="display:flex;flex-direction:column;gap:1px;padding:2px 16px 10px;position:relative;isolation:isolate;">
            ${rowsHtml}
            <div id="hover-cursor" style="position:absolute;top:2px;bottom:10px;width:1px;background:rgba(255,255,255,0.4);pointer-events:none;z-index:20;display:none;">
              <div id="hover-label" style="position:absolute;top:2px;left:50%;transform:translateX(-50%);font-size:.6em;color:rgba(255,255,255,0.9);background:rgba(0,0,0,0.7);padding:1px 5px;border-radius:3px;white-space:nowrap;"></div>
            </div>
          </div>
          <div style="display:flex;align-items:center;justify-content:flex-end;gap:8px;padding:0 16px 12px;flex-wrap:wrap;">${holidayControl}${disabledLabel}${enableBtn}</div>
        </ha-card>
        <hestia-schedule-editor id="editor"></hestia-schedule-editor>`;

    if (zone) {
      const climateState = this._hass?.states?.[zone.climate_entity];
      const action = climateState?.attributes?.hvac_action;
      this.querySelectorAll("hestia-day-row").forEach(el => {
        el.zone = zone;
        el.day = el.dataset.day;
        el.isToday = el.dataset.today === "true";
        el.disabled = !zone.enabled;
        el.holiday = zone.holiday;
        el.preheat = this._buildPreheatInfos(zone, el.dataset.day);
        if (el.dataset.today === "true") el.action = action;
      });
    }

    this._bindEvents();
  }

  _refreshTodayRow() {
    const zones = this._zones ?? [];
    const zone = zones.find(z => z.zone_id === this._activeZoneId) ?? zones[0];
    if (!zone) return;
    const today = todayWeekday();
    // Server midnight passed: the highlighted row, needle and tab icons move.
    if (today !== this._renderedToday) { this._render(); return; }
    const row = this.querySelector(`hestia-day-row[data-day="${today}"]`);
    if (!row) return;
    const climateState = this._hass?.states?.[zone.climate_entity];
    row.action = climateState?.attributes?.hvac_action;
  }

  _activeSlotAt(zone, day, atMinutes) {
    const dayIdx = WEEKDAYS.indexOf(day);
    for (let back = 0; back <= 6; back++) {
      const candidateDay = WEEKDAYS[(dayIdx - back + 7) % 7];
      const slots = [...(zone.days[candidateDay] ?? [])]
        .sort((a, b) => timeToMinutes(a.time) - timeToMinutes(b.time));
      const candidates = back === 0
        ? slots.filter(slot => timeToMinutes(slot.time) <= atMinutes)
        : slots;
      if (candidates.length) return candidates[candidates.length - 1];
    }
    return null;
  }

  _buildPreheatGradient(zone, targetDay, rowDay, marker) {
    const start = serverParts(marker.start_time);
    if (!start) return null;
    const startMins = start.hour * 60 + start.minute;

    const nextSlotMins = timeToMinutes(marker.target_slot_time);
    const targetSlots = [...(zone.days[targetDay] ?? [])]
      .sort((a, b) => timeToMinutes(a.time) - timeToMinutes(b.time));
    const nxtSlot = targetSlots.find(slot => timeToMinutes(slot.time) === nextSlotMins);
    if (!nxtSlot) return null;

    const piece = preheatPiece(start.weekday, startMins, targetDay, nextSlotMins, rowDay);
    if (!piece) return null;

    const curSlot = this._activeSlotAt(zone, start.weekday, startMins) ?? nxtSlot;
    const fromTemp = resolveTemp(curSlot, zone);
    const toTemp = resolveTemp(nxtSlot, zone);
    const colorAt = fraction => tempColor(fromTemp + (toTemp - fromTemp) * fraction);
    return {
      active: true,
      startMinutes: piece.startMinutes, endMinutes: piece.endMinutes, showFire: piece.showFire,
      currentSlotColor: colorAt(piece.fromFraction), nextSlotColor: colorAt(piece.toFraction),
      targetDay, targetSlotTime: marker.target_slot_time, cooling: !!marker.cooling,
    };
  }

  // Pre-heat bands to draw on a row.  The markers come from the backend, which
  // writes one as soon as a pre-heat starts and drops it after a week.
  _buildPreheatInfos(zone, rowDay) {
    const gradients = [];
    for (const [targetDay, dayMarkers] of Object.entries(zone.preheat_markers ?? {})) {
      for (const marker of Object.values(dayMarkers ?? {})) {
        if (!marker?.start_time || !marker?.target_slot_time) continue;
        const gradient = this._buildPreheatGradient(zone, targetDay, rowDay, marker);
        if (gradient) gradients.push(gradient);
      }
    }
    return gradients;
  }

  _bindEvents() {
    this.querySelectorAll("button[data-zone]").forEach(btn => {
      btn.addEventListener("click", async () => {
        if (btn.dataset.enabled !== undefined) {
          const zoneId = btn.dataset.zone;
          const cur = btn.dataset.enabled === "true";
          try { await this._ws("enable_zone", {zone_id: zoneId, enabled: !cur}); }
          catch {}
        } else {
          this._activeZoneId = btn.dataset.zone;
          this._render();
        }
      });
    });

    this._bindCardEvents();

    const activeZone = (this._zones ?? []).find(z => z.zone_id === this._activeZoneId) ?? (this._zones ?? [])[0];
    this.querySelector("#holiday-apply")?.addEventListener("click", async () => {
      const value = this.querySelector("#holiday-until")?.value;
      if (!value) { this._setHolidayError("Choose a return date and time."); return; }
      // The picker shows server wall-clock time; never parse it with new Date().
      const until = serverInputToIso(value);
      if (!until) { this._setHolidayError("The return date/time is invalid."); return; }
      this._setHolidayError();
      try { await this._ws("set_holiday", {until}); }
      catch (err) { this._setHolidayError(err?.message || "Could not set Holiday mode."); }
    });
    this.querySelector("#holiday-cancel")?.addEventListener("click", async () => {
      try { await this._ws("clear_holiday"); }
      catch {}
    });
    this.querySelector("#holiday-target-preset")?.addEventListener("change", async e => {
      if (!activeZone) return;
      try {
        await this._ws("set_holiday_target", {zone_id: activeZone.zone_id, preset: e.target.value});
      } catch {}
    });
    const holidayLow = this.querySelector("#holiday-target-temperature");
    const holidayHigh = this.querySelector("#holiday-target-high");
    const saveHolidayTemperatures = async () => {
      if (!activeZone) return;
      const temperature = parseFloat(holidayLow.value);
      if (isNaN(temperature)) return;
      const request = {zone_id: activeZone.zone_id, temperature};
      const high = parseFloat(holidayHigh?.value);
      if (!isNaN(high)) request.temperature_high = Math.max(high, temperature);
      try { await this._ws("set_holiday_target", request); } catch {}
    };
    holidayLow?.addEventListener("change", saveHolidayTemperatures);
    holidayHigh?.addEventListener("change", saveHolidayTemperatures);
    this.querySelector("#holiday-target-toggle")?.addEventListener("click", async () => {
      if (!activeZone) return;
      const target = activeZone.holiday_target ?? {preset:"away"};
      const presetTemperature = Number(activeZone.preset_temperatures?.[target.preset]);
      if (target.preset != null && !Number.isFinite(presetTemperature)) {
        this.dispatchEvent(new CustomEvent("hass-notification", {
          detail: {message: `The thermostat does not expose a temperature for ${target.preset}.`},
          bubbles: true, composed: true,
        }));
        return;
      }
      const request = target.preset != null ? {temperature: presetTemperature} : {preset: defaultPreset(activeZone, "away")};
      try {
        await this._ws("set_holiday_target", {zone_id: activeZone.zone_id, ...request});
      } catch {}
    });

    const weekGrid = this.querySelector('#week-grid');
    const cursor = this.querySelector('#hover-cursor');
    const hoverLabel = this.querySelector('#hover-label');
    if (weekGrid && cursor && hoverLabel) {
      weekGrid.addEventListener('mousemove', e => {
        const tl = weekGrid.querySelector('.tl');
        if (!tl) return;
        const tlRect = tl.getBoundingClientRect();
        const gridRect = weekGrid.getBoundingClientRect();
        const x = e.clientX - tlRect.left;
        if (x < 0 || x > tlRect.width) { cursor.style.display = 'none'; return; }
        const mins = Math.round(x / tlRect.width * TOTAL_MINS);
        const h = Math.floor(mins / 60);
        const m = mins % 60;
        cursor.style.display = 'block';
        cursor.style.left = (tlRect.left - gridRect.left + x) + 'px';
        hoverLabel.textContent = `${String(h).padStart(2,'0')}:${String(m).padStart(2,'0')}`;
      });
      weekGrid.addEventListener('mouseleave', () => { cursor.style.display = 'none'; });
    }
  }

  // Card-level listeners are attached to the card element itself, which
  // survives re-renders.  They used to be added on every _render(), so after
  // N renders a single Save sent N x days update_schedule calls.
  _bindCardEvents() {
    if (this._cardEventsBound) return;
    this._cardEventsBound = true;
    this.addEventListener("hestia-edit-day", e => {
      const zone = (this._zones??[]).find(z => z.zone_id === this._activeZoneId);
      if (!zone) return;
      this.querySelector("#editor")?.open(zone, e.detail.day);
    });
    this.addEventListener("hestia-save-schedule", async e => {
      const { zone_id, days, slots } = e.detail;
      for (const day of days) {
        try {
          await this._ws("update_schedule", {zone_id, day, slots});
        } catch {}
      }
    });
  }

  static getStubConfig() { return { type: "custom:hestia-schedule-card" }; }
}

customElements.define("hestia-schedule-card", HestiaScheduleCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "hestia-schedule-card",
  name: "Hestia Schedule Card",
  description: "Nest-style weekly heating schedule with learning thermostat",
  preview: true,
  // Offered in the card picker for this integration's own sensors (HA 2026.6+).
  getEntitySuggestion: (hass, entityId) => {
    const zoneId = hass.states?.[entityId]?.attributes?.zone_id;
    if (hass.entities?.[entityId]?.platform !== DOMAIN || !zoneId) return null;
    return {config: {type: "custom:hestia-schedule-card", zone_id: zoneId}};
  },
});
