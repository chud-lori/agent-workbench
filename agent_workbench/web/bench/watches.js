import { el, when, empty, table, badge, listPage, pick, countLinks, hashFor } from './ui.js';

const STATUS_LABELS = { active: 'Active', paused: 'Paused', noisy: 'Noisy (changes too often)', unreadable: 'Unreadable (needs you)' };
const CHANGED_LABELS = { yes: 'Changed in the last 24 h', no: 'No change in 24 h' };
const METRICS = [
  ['cued_share', 'Work started by a cue (target 80% or more)'],
  ['wake_precision', 'Wakes that led to action (target 90% or more)'],
  ['uncued_reads', 'Source reads with nothing new'],
];

function percent(value) {
  return typeof value === 'number' && value <= 1 ? Math.round(value * 100) + '%' : String(value ?? '—');
}

function render(params, data) {
  const box = el('div');
  if (data.metrics) {
    const list = el('dl', undefined, 'metrics');
    for (const [key, label] of METRICS) {
      if (!(key in data.metrics)) continue;
      list.append(el('dt', label), el('dd', percent(data.metrics[key])));
    }
    box.append(list);
  }
  box.append(
    countLinks('Status', '#/watches', params, 'status', data.counts.status, STATUS_LABELS),
    countLinks('Changes', '#/watches', params, 'changed_24h', data.counts.changed_24h, CHANGED_LABELS),
  );
  if (!data.items.length) {
    box.append(empty('No watches. A watch follows one source item, such as a file, a git ref or a pull request, and wakes its owner when it changes.'));
    return box;
  }
  box.append(table('Watches', [
    { label: 'Watch', cell: (row) => '#' + row.id },
    { label: 'Source', className: 'wide', cell: (row) => [row.source, row.item_key].filter(Boolean).join(': ') || '—' },
    { label: 'Owner', cell: (row) => row.owner_member || '—' },
    { label: 'Status', cell: (row) => {
      const cell = el('span');
      cell.append(badge(STATUS_LABELS[row.status] || row.status, row.status === 'active' ? '' : 'warn'));
      if (row.last_error) cell.append(el('small', row.last_error, 'muted block'));
      return cell;
    } },
    { label: 'Last change', cell: (row) => when(row.last_change_at) },
    { label: 'Last checked', cell: (row) => when(row.last_polled_at) },
  ], data.items));
  return box;
}

const page = listPage({
  name: 'watches',
  title: 'Watches',
  loading: 'Loading watches…',
  view(target) {
    const params = pick(target.params, ['status', 'changed_24h']);
    return { tab: null, url: hashFor('/api/watches', params), render: (data) => render(params, data) };
  },
});

export const { show, refresh } = page;
