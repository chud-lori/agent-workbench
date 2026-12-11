// Every value from the server is untrusted text: it reaches the page through textContent only.

export function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

export function link(href, text, className) {
  const anchor = el('a', text, className);
  anchor.href = href;
  return anchor;
}

const absolute = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
const clock = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' });
const relative = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' });
const STEPS = [[60, 'second'], [3600, 'minute'], [86400, 'hour'], [604800, 'day'], [2629800, 'week'], [31557600, 'month'], [Infinity, 'year']];
const SIZES = { second: 1, minute: 60, hour: 3600, day: 86400, week: 604800, month: 2629800, year: 31557600 };

export function ago(epoch) {
  const delta = epoch - Date.now() / 1000;
  const [, unit] = STEPS.find(([limit]) => Math.abs(delta) < limit);
  return relative.format(Math.round(delta / SIZES[unit]), unit);
}

export function clockTime(ms) {
  return clock.format(new Date(ms));
}

// A <time> carrying the absolute local time, with the relative time beside it.
export function when(epoch) {
  if (!epoch) return el('span', 'never', 'muted');
  const at = new Date(epoch * 1000);
  const time = el('time', absolute.format(at));
  time.dateTime = at.toISOString();
  const box = el('span', undefined, 'when');
  box.append(time, ' ', el('small', ago(epoch), 'muted'));
  return box;
}

const cache = new Map();

// GET with If-None-Match, so a poll that finds nothing new costs a 304 and no re-render.
export async function getJSON(url) {
  const known = cache.get(url);
  const headers = known ? { 'If-None-Match': known.etag } : {};
  const response = await fetch(url, { headers, cache: 'no-store' });
  if (response.status === 304 && known) return { data: known.data, changed: false };
  if (response.status === 403) throw new Error('the server no longer accepts this browser: open the link run_cli.py bench printed');
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || 'HTTP ' + response.status);
  cache.set(url, { etag: response.headers.get('ETag'), data });
  return { data, changed: true };
}

export function count(n, word, plural) {
  return n.toLocaleString() + ' ' + (n === 1 ? word : plural || word + 's');
}

export function empty(text, ...extra) {
  const box = el('p', text, 'empty');
  if (extra.length) box.append(' ', ...extra);
  return box;
}

// columns: [{label, cell(row) -> Node|string, className?}]; the first column is the row header.
export function table(caption, columns, rows, hrefOf) {
  const tableEl = el('table', undefined, 'grid');
  tableEl.append(el('caption', caption, 'visually-hidden'));
  const head = el('tr');
  for (const column of columns) {
    const th = el('th', column.label, column.className);
    th.scope = 'col';
    head.append(th);
  }
  const thead = el('thead');
  thead.append(head);
  const tbody = el('tbody');
  for (const row of rows) {
    const tr = el('tr');
    if (hrefOf) {
      tr.dataset.href = hrefOf(row);
      tr.tabIndex = -1;
    }
    columns.forEach((column, i) => {
      const cell = el(i === 0 ? 'th' : 'td', undefined, column.className);
      if (i === 0) cell.scope = 'row';
      const value = column.cell(row);
      cell.append(value instanceof Node ? value : String(value ?? ''));
      tr.append(cell);
    });
    tbody.append(tr);
  }
  tableEl.append(thead, tbody);
  return tableEl;
}

// ARIA tabs whose activation changes the route; Left and Right move between them.
export function tabs(label, entries, current) {
  const list = el('div', undefined, 'tabs');
  list.setAttribute('role', 'tablist');
  list.setAttribute('aria-label', label);
  const buttons = entries.map(([key, text, href]) => {
    const button = el('button', text);
    button.type = 'button';
    button.id = 'tab-' + key;
    button.setAttribute('role', 'tab');
    button.setAttribute('aria-selected', String(key === current));
    button.setAttribute('aria-controls', 'tabpanel');
    button.tabIndex = key === current ? 0 : -1;
    button.addEventListener('click', () => { location.hash = href; });
    return button;
  });
  list.addEventListener('keydown', (event) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (!step) return;
    const at = buttons.indexOf(document.activeElement);
    const next = buttons[(at + step + buttons.length) % buttons.length];
    next.focus();
    next.click();
  });
  list.append(...buttons);
  const panel = el('div');
  panel.id = 'tabpanel';
  panel.setAttribute('role', 'tabpanel');
  panel.setAttribute('aria-labelledby', 'tab-' + current);
  return [list, panel];
}

export function hashFor(base, params) {
  const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value !== undefined && value !== null));
  const text = query.toString();
  return base + (text ? '?' + text : '');
}
