// Generic indicator settings fields. The chart owns reruns and persistence; this module only
// lays out declared inputs and reads an edit. Script metadata must already be sanitized, but
// every string is still escaped here (including labels, tooltips, options and saved values).
import { esc } from './util.js';

const HEX_COLOR = /^#[0-9a-f]{6}$/i;
const CLOCK_TIME = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
const TEXT_LIMIT = 1000;

/** Group/row ids are local to a section; first declaration determines the display order. */
export function settingsLayout(params = []) {
  const sections = [];
  const groups = new Map();
  const grouped = params.some((p) => p.group || p.inline);
  for (const p of params) {
    const group = p.group || '';
    let section = groups.get(group);
    if (!section) {
      section = { group, rows: [], inlineRows: new Map() };
      groups.set(group, section);
      sections.push(section);
    }
    let row = p.inline ? section.inlineRows.get(p.inline) : null;
    if (!row) {
      row = { inline: p.inline || '', params: [] };
      section.rows.push(row);
      if (p.inline) section.inlineRows.set(p.inline, row);
    }
    row.params.push(p);
  }
  return { grouped, sections: sections.map(({ group, rows }) => ({ group, rows })) };
}

// Native swatches only accept opaque #RRGGBB. The host normalizes saved color strings; a final
// hex check keeps the native control usable even with an invalid saved value or default.
function swatchValue(value, fallback, normalize) {
  const base = HEX_COLOR.test(fallback) ? fallback : '#000000';
  const color = normalize ? normalize(value) || normalize(fallback) : value;
  return HEX_COLOR.test(color) ? color : base;
}

/** Render real param definitions (scripts or built-ins), with the same data-param edit contract. */
export function renderSettingsInputs(params = [], values = {}, { optionLabel = (_p, o) => o, normalizeColorInput } = {}) {
  const layout = settingsLayout(params);
  const indexes = new Map(params.map((p, i) => [p, i]));
  const field = (p) => {
    const v = (Object.hasOwn(values, p.key) ? values[p.key] : undefined) ?? p.def;
    const index = indexes.get(p);
    const id = `study-setting-${index}`;
    const label = p.label ?? p.title ?? p.key;
    const attrs = `id="${id}" data-param="${esc(p.key)}" aria-label="${esc(label)}" title="${esc(p.tooltip || label)}"${p.tooltip ? ` aria-describedby="${id}-hint"` : ''}`;
    let input;
    if (p.type === 'select') {
      input = `<select ${attrs}>${(p.options || []).map((o) => `<option value="${esc(o)}"${o === v ? ' selected' : ''}>${esc(optionLabel(p, o))}</option>`).join('')}</select>`;
    } else if (p.type === 'bool') {
      input = `<input type="checkbox" ${attrs}${v ? ' checked' : ''}>`;
    } else if (p.type === 'color') {
      input = `<input type="color" ${attrs} value="${esc(swatchValue(v, p.def, normalizeColorInput))}">`;
    } else if (p.type === 'time') {
      input = `<input type="time" ${attrs} value="${esc(CLOCK_TIME.test(v) ? v : p.def)}" step="60" required>`;
    } else if (p.type === 'textarea') {
      input = `<textarea ${attrs} maxlength="${TEXT_LIMIT}" rows="4" spellcheck="false">${esc(String(v).slice(0, TEXT_LIMIT))}</textarea>`;
    } else if (p.type === 'text') {
      input = `<input type="text" ${attrs} value="${esc(String(v).slice(0, TEXT_LIMIT))}" maxlength="${TEXT_LIMIT}">`;
    } else {
      input = `<input type="number" ${attrs} value="${esc(v)}"${Number.isFinite(p.min) ? ` min="${p.min}"` : ''}${Number.isFinite(p.max) ? ` max="${p.max}"` : ''} step="${Number.isFinite(p.step) && p.step > 0 ? p.step : 'any'}">`;
    }
    const type = ['bool', 'color', 'time', 'textarea', 'text', 'select'].includes(p.type) ? p.type : 'number';
    return `<label class="pop-field ss-field ss-${type}${p.hideLabel ? ' ss-unlabelled' : ''}" for="${id}"><span class="ss-label${p.hideLabel ? ' ss-sr-only' : ''}">${esc(label)}</span>${input}${p.tooltip ? `<span class="ss-sr-only" id="${id}-hint">${esc(p.tooltip)}</span>` : ''}</label>`;
  };
  if (!layout.grouped) return params.map(field).join('');
  return layout.sections.map((section) => {
    const rows = section.rows.map((row) => `<div class="ss-row${row.inline ? ' ss-inline' : ''}">${row.params.map(field).join('')}</div>`).join('');
    return section.group
      ? `<fieldset class="ss-group"><legend>${esc(section.group)}</legend>${rows}</fieldset>`
      : `<div class="ss-group ss-ungrouped">${rows}</div>`;
  }).join('');
}

/** An invalid/incomplete edit returns undefined, so it never replaces a previously saved value. */
export function readSettingsInput(spec, control, { normalizeColorInput, textLimit = TEXT_LIMIT } = {}) {
  if (spec.type === 'bool') return !!control.checked;
  const raw = control.value;
  if (typeof raw !== 'string') return undefined;
  if (spec.type === 'select') return spec.options?.includes(raw) ? raw : undefined;
  if (spec.type === 'time') return CLOCK_TIME.test(raw) ? raw : undefined; // HH:MM, not a Date/timezone
  if (spec.type === 'color') {
    const color = normalizeColorInput ? normalizeColorInput(raw) : raw;
    return HEX_COLOR.test(color) ? color : undefined;
  }
  if (spec.type === 'text' || spec.type === 'textarea') return raw.slice(0, Math.min(TEXT_LIMIT, textLimit));
  let value = Number(raw);
  if (!raw.trim() || !Number.isFinite(value) || value < spec.min || value > spec.max) return undefined;
  if (spec.step >= 1) value = Math.round(value);
  if (value < spec.min || value > spec.max) return undefined;
  return value;
}

/** Clamp after opening and on viewport resize, so a formerly wide window cannot strand the panel. */
export function positionSettingsPanel(panel, anchor, { width, height }) {
  const r = anchor.getBoundingClientRect();
  panel.style.left = `${Math.max(8, Math.min(r.left, width - panel.offsetWidth - 12))}px`;
  panel.style.top = `${Math.max(8, Math.min(r.bottom + 6, height - panel.offsetHeight - 12))}px`;
}

/** Popover keyboard handling: no chart shortcuts, native controls/textarea keys remain native. */
export function settingsKeydown(event, panel, close) {
  event.stopPropagation();
  if (event.key === 'Escape') {
    event.preventDefault();
    close();
  } else if (event.key === 'Tab') {
    const fields = [...panel.querySelectorAll('input, select, textarea, button')].filter((el) => !el.disabled && !el.hidden);
    const first = fields[0], last = fields[fields.length - 1];
    if (event.shiftKey && event.target === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && event.target === last) { event.preventDefault(); first.focus(); }
  }
}
