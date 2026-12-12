import { el, link, when, getJSON, empty, table, badge, actionButton, postJSON, writesAllowed, pick, countLinks } from './ui.js';

const KIND_LABELS = {
  ask: 'Question for you',
  unconfirmed_ask: 'Default applied, please confirm',
  failed_run: 'Run failed',
  proof_warning: 'Done without proof',
  chain_limit: 'Chain at its limit',
  external_cue: 'Outside source, needs a yes',
  reminder: 'Reminder due',
  session: 'Session waiting on a person',
};
const CARDS = [
  ['asks_on_you', 'Questions for you', '#/asks'],
  ['reminders_due', 'Reminders due', '#/cues/reminders?due=due'],
  ['failed_24h', 'Runs failed (24 h)', '#/cues/runs?status=failed'],
  ['runs_24h', 'Runs (24 h)', '#/cues/runs'],
  ['queue_open', 'Queued or running', '#/cues/queue'],
  ['cues_active', 'Active cues', '#/cues'],
  ['sessions_working', 'Sessions working', '#/crew?state=working'],
  ['sessions_waiting', 'Sessions waiting on a person', '#/crew'],
];

let view = null;

function stopBox(stop) {
  const box = el('section', undefined, stop.engaged ? 'stopbox engaged' : 'stopbox');
  box.setAttribute('aria-label', 'Stop switch');
  if (!stop.engaged) {
    box.append(el('p', stop.scopes.length
      ? 'Self-started work is running, with these parts paused: ' + stop.scopes.join(', ') + '.'
      : 'Self-started work is allowed to run. Use "Stop all self-started work" at the top to halt it.'));
    return box;
  }
  const line = el('p');
  line.append(el('strong', 'Stopped: '), 'no self-started work will start' + (stop.set_by ? ', set by ' + stop.set_by : '') + ' ');
  if (stop.set_at) line.append(when(stop.set_at));
  box.append(line);
  const label = el('label', 'Type resume to confirm ');
  const input = el('input');
  input.autocomplete = 'off';
  input.disabled = !writesAllowed();
  label.append(input);
  box.append(label, ' ', actionButton('Resume', () => postJSON('/api/actions/resume', { confirm: input.value.trim() }), {
    needsWrites: true,
    done: () => view && view.reload(),
  }));
  return box;
}

function cards(data) {
  const list = el('ul', undefined, 'cards');
  for (const [key, label, href] of CARDS) {
    const value = data.cards[key];
    if (value === undefined) continue;
    const item = el('li');
    const anchor = link(href, '');
    anchor.append(el('span', value === null ? 'not installed' : value.toLocaleString(), 'card-value'), el('span', label, 'card-label'));
    item.append(anchor);
    list.append(item);
  }
  return list;
}

function strip(items) {
  const list = el('ul', undefined, 'strip');
  list.setAttribute('aria-label', 'Health');
  for (const item of items) {
    const entry = el('li');
    entry.append(badge(item.ok ? 'OK' : 'Check', item.ok ? 'ok' : 'warn'), ' ', el('strong', item.name + ': '), item.text);
    list.append(entry);
  }
  return list;
}

function render(data, params) {
  const box = el('div');
  box.append(stopBox(data.stop));
  box.append(el('h2', 'Needs you now'));
  box.append(countLinks('Show', '#/overview', params, 'kind', data.counts.kind, KIND_LABELS));
  if (!data.items.length) {
    box.append(empty(params.kind
      ? 'Nothing of this kind needs you.'
      : 'Nothing needs you. This list fills with questions from agents, failed runs, runs claiming done without proof, reminders that are due, and sessions waiting at a prompt.'));
  } else {
    box.append(table('Needs you now', [
      { label: 'What', cell: (row) => badge(KIND_LABELS[row.kind] || row.kind, row.kind === 'reminder' ? 'info' : 'warn') },
      { label: 'Item', className: 'wide', cell: (row) => {
        const cell = el('span');
        cell.append(link(row.href, row.title || '(no text)'));
        if (row.detail) cell.append(el('small', row.detail, 'muted block'));
        return cell;
      } },
      { label: 'Deadline', cell: (row) => (row.deadline_at ? when(row.deadline_at) : el('span', 'none', 'muted')) },
      { label: 'Since', cell: (row) => when(row.at) },
    ], data.items, (row) => row.href));
  }
  box.append(el('h2', 'Summary'), cards(data), el('h2', 'Health'), strip(data.strip));
  return box;
}

function paint(section, data, error) {
  const heading = el('h1', 'Overview');
  heading.id = 'b-overview-title';
  const body = error
    ? empty('Could not load the overview: ' + error.message + '. It will retry on the next update.')
    : render(data, view.params);
  section.replaceChildren(heading, body);
}

async function load(status, quiet) {
  const mine = view;
  try {
    const { data, changed } = await getJSON(view.url);
    if (mine !== view) return;
    status.ok(data.stale_after_s);
    const busy = quiet && view.section.contains(document.activeElement) && document.activeElement.matches('input');
    if ((changed || !quiet) && !busy) paint(view.section, data, null);
  } catch (error) {
    if (mine !== view) return;
    status.fail(error);
    if (!quiet) paint(view.section, null, error);
  }
}

export const pollMs = 15000;

export function show(section, target, status) {
  const params = pick(target.params, ['kind']);
  view = { section, status, params, url: '/api/overview' + (params.kind ? '?kind=' + encodeURIComponent(params.kind) : '') };
  view.reload = () => load(status, false);
  section.replaceChildren(el('p', 'Loading what needs you…', 'empty'));
  load(status, false);
}

export function refresh(status) {
  if (view) load(status, true);
}

// The header switch: allowed on a read-only bench, since stopping is the safe direction.
export function stopAll() {
  return postJSON('/api/actions/stop', {}).then((data) => {
    if (view) view.reload();
    return data;
  });
}
