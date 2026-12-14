import { el, link, when, getJSON, count, empty, table } from './ui.js';

const SEVERITY_LABELS = { high: 'High', medium: 'Medium', low: 'Low', info: 'Info' };

let state = null;

function size(bytes) {
  if (bytes === null || bytes === undefined) return '—';
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return (unit ? value.toFixed(1) : String(value)) + ' ' + units[unit];
}

function samples(ids) {
  const box = el('span');
  (ids || []).forEach((id, i) => {
    if (i) box.append(', ');
    box.append(link('#/brain/note/' + id, '#' + id, 'ref'));
  });
  if (!box.childNodes.length) box.append('—');
  return box;
}

function list(values) {
  return Array.isArray(values) ? values.join(', ') : values ?? '—';
}

function checksSection(data) {
  const box = el('section');
  const heading = el('h2', 'Health checks');
  box.append(heading);
  if (data.checked_at) {
    const line = el('p', 'Checked ', 'summary');
    line.append(when(data.checked_at));
    box.append(line);
  }
  if (!data.items.length) {
    box.append(empty(data.warning ? 'No health checks ran: ' + data.warning + '.' : 'No health checks ran, so there is nothing to report.'));
    return box;
  }
  box.append(table('Health checks', [
    { label: 'Check', cell: (row) => row.check },
    { label: 'Severity', cell: (row) => SEVERITY_LABELS[row.severity] || row.severity || '—' },
    { label: 'Found', className: 'num', cell: (row) => (row.count ?? 0).toLocaleString() },
    { label: 'Sample notes', cell: (row) => samples(row.sample_ids) },
    { label: 'Took', className: 'num', cell: (row) => (row.cost_ms ?? 0).toLocaleString() + ' ms' },
    { label: 'Suppressed', cell: (row) => (row.suppressed ? 'Yes: ' + (row.reason || 'no reason given') : 'No') },
  ], data.items));
  return box;
}

function storesSection(data) {
  const box = el('section');
  box.append(el('h2', 'Store map'), el('p', count(data.total, 'store') + ': what each one answers, who writes it and who reads it.', 'summary'));
  if (!data.items.length) {
    box.append(empty('No stores were found in the state directory yet. They appear as agents first write to them.'));
    return box;
  }
  box.append(table('Store map', [
    { label: 'Store', cell: (row) => row.store },
    { label: 'Group', cell: (row) => row.group || '—' },
    { label: 'Answers', className: 'wide', cell: (row) => row.answers || '—' },
    { label: 'Writers', cell: (row) => list(row.writers) },
    { label: 'Readers', cell: (row) => list(row.readers) },
    { label: 'When', cell: (row) => row.when || '—' },
    { label: 'Path', cell: (row) => el('code', row.path || '—') },
    { label: 'Size', className: 'num', cell: (row) => size(row.size_bytes) },
    { label: 'Items', className: 'num', cell: (row) => (row.items ?? '—').toLocaleString() },
  ], data.items));
  return box;
}

function paint(section, checks, stores, error) {
  const heading = el('h1', 'Brain health');
  heading.id = 'b-health-title';
  const parts = [heading];
  if (error) {
    parts.push(empty('Could not load brain health: ' + error.message + '. It will retry on the next update.'));
  } else if (checks.available === false || stores.available === false) {
    const reason = (checks.available === false ? checks : stores).reason;
    parts.push(empty('Nothing to show: ' + reason + '. This page reads the brain health checks and the store map once this workbench version includes them.'));
  } else {
    parts.push(checksSection(checks), storesSection(stores));
  }
  section.replaceChildren(...parts);
}

async function load(status, quiet) {
  const mine = state;
  try {
    const [checks, stores] = await Promise.all([getJSON('/api/health/checks'), getJSON('/api/health/stores')]);
    if (mine !== state) return;
    status.ok(checks.data.stale_after_s);
    if (checks.changed || stores.changed || !quiet) paint(state.section, checks.data, stores.data, null);
  } catch (error) {
    if (mine !== state) return;
    status.fail(error);
    if (!quiet) paint(state.section, null, null, error);
  }
}

export function show(section, target, status) {
  state = { section };
  section.replaceChildren(el('p', 'Loading brain health…', 'empty'));
  load(status, false);
}

export function refresh(status) {
  if (state) load(status, true);
}
