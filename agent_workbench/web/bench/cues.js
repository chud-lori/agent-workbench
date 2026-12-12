import { el, link, when, count, empty, table, badge, actionButton, postJSON, listPage, pick, countLinks, hashFor } from './ui.js';

const GROUP_LABELS = { 'one-off': 'One-off', recurring: 'Recurring', command: 'Command (declared by you)', upkeep: 'Upkeep (built in)' };
const BY_LABELS = { human: 'A person', agent: 'An agent', file: 'A declared file', watch: 'A watch' };
const TRUST_LABELS = { internal: 'Internal', external: 'Outside source' };
const QUEUE_LABELS = {
  waiting: 'Waiting', ready: 'Ready to start', running: 'Running', done: 'Done', done_unproven: 'Done, no proof',
  failed: 'Failed', cancelled: 'Cancelled', expired: 'Expired (missed)',
};
const STAGE_LABELS = { open: 'Queued or running', finished: 'Finished', all: 'All' };
const WAIT_LABELS = {
  paused: 'Paused: the stop switch is on',
  'paused: chain': 'Paused: its chain is paused',
  'paused: member': 'Paused: its crew member is paused',
  not_before: 'Not yet time',
  depends_on: 'Waiting on other items to finish',
  guard: 'The unattended guard is not ready',
  target_busy: 'Another run is using the same folder',
  capacity: 'All run slots are busy',
  budget: 'Over the daily budget',
  missed: 'Missed its time',
};
const RUN_LABELS = {
  running: 'Running', ok: 'Succeeded', no_report: 'Ended, no result reported', failed: 'Failed', timeout: 'Timed out',
  stuck_start: 'Never started properly', lost: 'Lost track of it', missed: 'Missed',
};
const PROOF_LABELS = { 'n/a': 'Not required', warning: 'Done without proof', no_report: 'No result to check' };
const DUE_LABELS = { due: 'Due now', upcoming: 'Upcoming' };

function schedule(row) {
  const spec = row.schedule || {};
  if (spec.at) return 'once';
  if (spec.every) return 'every ' + count(Math.round(spec.every / 60), 'minute');
  if (spec.cron) return 'cron ' + spec.cron + (row.tz ? ' (' + row.tz + ')' : '');
  return '—';
}

function waitReason(reason) {
  if (!reason) return el('span', '—', 'muted');
  return reason.startsWith('limit until') ? 'Usage limit, ' + reason : WAIT_LABELS[reason] || reason;
}

function cueCell(row) {
  const cell = el('span');
  cell.append(el('span', row.title || '(no prompt)'));
  const why = [row.created_by ? 'by ' + row.created_by : '', row.reason ? 'why: ' + row.reason : '', row.source_ref ? 'source: ' + row.source_ref : '']
    .filter(Boolean).join(' · ');
  if (why) cell.append(el('small', why, 'muted block'));
  return cell;
}

function cuesPanel(base, params, data) {
  const box = el('div');
  if (base === '#/cues') box.append(countLinks('Kind', base, params, 'group', data.counts.group, GROUP_LABELS));
  box.append(
    countLinks('Created by', base, params, 'by', data.counts.by, BY_LABELS),
    countLinks('Trust', base, params, 'trust', data.counts.trust, TRUST_LABELS),
  );
  if (!data.items.length) {
    box.append(empty('No cues here. A cue appears when a person runs run_cli.py cue add, an agent cues itself, or a command is declared in commands.json.'));
    return box;
  }
  box.append(table('Cues', [
    { label: 'Cue', cell: (row) => '#' + row.id },
    { label: 'What and why', className: 'wide', cell: cueCell },
    { label: 'Kind', cell: (row) => GROUP_LABELS[row.group] || row.group },
    { label: 'Schedule', cell: schedule },
    { label: 'Next', cell: (row) => (row.enabled ? when(row.next_fire_at) : badge('Disabled', 'muted')) },
    { label: 'Trust', cell: (row) => badge(TRUST_LABELS[row.trust] || row.trust, row.trust === 'internal' ? '' : 'warn') },
    { label: 'Chain depth', className: 'num', cell: (row) => row.depth },
    { label: 'Last run', cell: (row) => (row.last_run
      ? link('#/cues/runs?cue=' + row.id, RUN_LABELS[row.last_run.status] || row.last_run.status)
      : el('span', 'never ran', 'muted')) },
    { label: 'Actions', cell: (row) => (row.group === 'upkeep' || row.group === 'command'
      ? el('span', '—', 'muted')
      : actionButton('Cancel', () => postJSON('/api/actions/cancel', { cue_id: row.id }), {
        needsWrites: true, confirm: 'Cancel cue #' + row.id + ' and stop its queued and running work?', done: () => page.reload(),
      })) },
  ], data.items));
  return box;
}

function queuePanel(params, data) {
  const box = el('div');
  box.append(
    countLinks('Show', '#/cues/queue', params, 'stage', data.counts.stage, STAGE_LABELS),
    countLinks('State', '#/cues/queue', params, 'state', data.counts.state, QUEUE_LABELS),
  );
  if (!data.items.length) {
    box.append(empty('The queue is empty. A cue adds an item here when its time comes; the dispatcher starts it once every condition is met.'));
    return box;
  }
  box.append(table('Queue', [
    { label: 'Item', cell: (row) => '#' + row.id },
    { label: 'Cue', cell: (row) => (row.cue_id ? link(hashFor('#/cues/runs', { cue: row.cue_id }), '#' + row.cue_id) : '—') },
    { label: 'State', cell: (row) => badge(QUEUE_LABELS[row.state] || row.state, row.state === 'failed' ? 'warn' : '') },
    { label: 'Why it waits', className: 'wide', cell: (row) => waitReason(row.wait_reason) },
    { label: 'Due', cell: (row) => when(row.not_before || row.fire_at) },
    { label: 'Depends on', cell: (row) => (row.depends_on.length ? row.depends_on.map((id) => '#' + id).join(', ') : '—') },
    { label: 'Attempts', className: 'num', cell: (row) => row.attempts + ' of ' + row.max_attempts },
    { label: 'Folder', cell: (row) => el('code', row.target || '—') },
    { label: 'Actions', cell: (row) => (['waiting', 'ready', 'running'].includes(row.state)
      ? actionButton('Cancel', () => postJSON('/api/actions/cancel', { item_id: row.id }), {
        needsWrites: true, confirm: 'Cancel queue item #' + row.id + '?', done: () => page.reload(),
      })
      : el('span', '—', 'muted')) },
  ], data.items));
  return box;
}

function runsPanel(params, data) {
  const box = el('div');
  if (data.cue) box.append(el('p', 'Runs of cue #' + data.cue + '. ', 'summary'), link('#/cues/runs', 'Show all runs'));
  box.append(
    countLinks('Result', '#/cues/runs', params, 'status', data.counts.status, RUN_LABELS),
    countLinks('Proof', '#/cues/runs', params, 'proof', data.counts.proof, PROOF_LABELS),
  );
  if (!data.items.length) {
    box.append(empty('No runs yet. A run is recorded each time the dispatcher starts a queued item.'));
    return box;
  }
  box.append(table('Runs', [
    { label: 'Run', cell: (row) => '#' + row.id },
    { label: 'Cue', cell: (row) => (row.cue_id ? '#' + row.cue_id : '—') },
    { label: 'Result', cell: (row) => badge(RUN_LABELS[row.status] || row.status, ['ok', 'running'].includes(row.status) ? 'ok' : 'warn') },
    { label: 'Proof', cell: (row) => {
      const cell = el('span', PROOF_LABELS[row.proof || 'n/a'] || row.proof);
      if (row.proof_errors) cell.append(el('small', row.proof_errors, 'muted block'));
      return cell;
    } },
    { label: 'Started', cell: (row) => when(row.started_at) },
    { label: 'Took', className: 'num', cell: (row) => (row.duration_ms === null ? '—' : Math.round(row.duration_ms / 1000).toLocaleString() + ' s') },
    { label: 'Cost', className: 'num', cell: (row) => (row.cost_usd === null ? '—' : '$' + row.cost_usd.toFixed(2)) },
    { label: 'Output (end)', className: 'wide', cell: (row) => {
      if (!row.output_tail) return el('span', 'none', 'muted');
      const details = el('details');
      details.append(el('summary', row.output_tail.split('\n').pop().slice(0, 120) || 'show'), el('pre', row.output_tail, 'tail'));
      return details;
    } },
  ], data.items));
  return box;
}

function remindersPanel(params, data) {
  const box = el('div');
  box.append(countLinks('Show', '#/cues/reminders', params, 'due', data.counts.due, DUE_LABELS));
  if (!data.items.length) {
    box.append(empty('No open reminders. A reminder is a todo stored with a due time (brain_remember kind=todo due=…).'));
    return box;
  }
  box.append(table('Reminders', [
    { label: 'Note', cell: (row) => link('#/brain/note/' + row.id, 'todo#' + row.id, 'ref') },
    { label: 'Reminder', className: 'wide', cell: (row) => row.title },
    { label: 'Due', cell: (row) => when(row.due_at) },
    { label: 'State', cell: (row) => badge(DUE_LABELS[row.due], row.due === 'due' ? 'warn' : '') },
    { label: 'Notified', cell: (row) => (row.notified_at ? when(row.notified_at) : el('span', 'not yet', 'muted')) },
  ], data.items, (row) => '#/brain/note/' + row.id));
  return box;
}

const page = listPage({
  name: 'cues',
  title: 'Cues',
  loading: 'Loading cues…',
  tabs: [
    ['upcoming', 'Upcoming', '#/cues'],
    ['queue', 'Queue', '#/cues/queue'],
    ['runs', 'Runs', '#/cues/runs'],
    ['recurring', 'Recurring', '#/cues/recurring'],
    ['reminders', 'Reminders', '#/cues/reminders'],
    ['upkeep', 'Upkeep', '#/cues/upkeep'],
  ],
  view(target) {
    const sub = target.parts[0] || 'upcoming';
    if (sub === 'queue') {
      const params = pick(target.params, ['stage', 'state']);
      return { tab: 'queue', url: hashFor('/api/queue', params), render: (data) => queuePanel(params, data) };
    }
    if (sub === 'runs') {
      const params = pick(target.params, ['status', 'proof', 'cue']);
      return { tab: 'runs', url: hashFor('/api/runs', params), render: (data) => runsPanel(params, data) };
    }
    if (sub === 'reminders') {
      const params = pick(target.params, ['due']);
      return { tab: 'reminders', url: hashFor('/api/reminders', params), render: (data) => remindersPanel(params, data) };
    }
    if (sub === 'recurring' || sub === 'upkeep') {
      const params = { ...pick(target.params, ['by', 'trust']), group: sub };
      return { tab: sub, url: hashFor('/api/cues', params), render: (data) => cuesPanel('#/cues/' + sub, params, data) };
    }
    const params = pick(target.params, ['group', 'by', 'trust']);
    return { tab: 'upcoming', url: hashFor('/api/cues', params), render: (data) => cuesPanel('#/cues', params, data) };
  },
});

export const { show, refresh } = page;
