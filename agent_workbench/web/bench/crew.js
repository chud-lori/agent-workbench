import { el, when, empty, table, badge, actionButton, postJSON, listPage, pick, countLinks, hashFor } from './ui.js';

const STATE_LABELS = {
  registered: 'Starting', working: 'Working', at_prompt: 'At a prompt (needs approval)', idle: 'Idle',
  limit: 'Usage limit reached', failed: 'Failed', stuck: 'Stuck at start', ended: 'Ended',
};
const STARTED_LABELS = { self: 'Started by the workbench', human: 'Started by a person' };
const RESTART_LABELS = { yes: 'Restart needed', no: 'Up to date' };
const DECISION_LABELS = { deny: 'Denied', ask: 'Asked a person', warn: 'Warned', log: 'Logged' };

function stateCell(row) {
  const cell = el('span');
  cell.append(badge(STATE_LABELS[row.state] || row.state, ['at_prompt', 'stuck', 'failed', 'limit'].includes(row.state) ? 'warn' : ''));
  if (row.state_detail) cell.append(el('small', row.state_detail, 'muted block'));
  if (row.state === 'limit' && row.limit_until) {
    const until = el('small', 'until ', 'muted block');
    until.append(when(row.limit_until));
    cell.append(until);
  }
  return cell;
}

function sessionCell(row) {
  const cell = el('span');
  cell.append(el('code', row.session_id.slice(0, 8)));
  cell.append(el('small', [row.repo, row.branch].filter(Boolean).join(' @ ') || 'no repo recorded', 'muted block'));
  return cell;
}

function memberActions(row) {
  if (!row.crew) return el('span', '—', 'muted');
  const box = el('span');
  box.append(
    actionButton('Pause', () => postJSON('/api/actions/pause', { member: row.session_id }), { needsWrites: true }),
    actionButton('Resume', () => postJSON('/api/actions/resume', { member: row.session_id, confirm: 'resume' }), {
      needsWrites: true, confirm: 'Resume crew member ' + row.session_id.slice(0, 8) + '?',
    }),
  );
  return box;
}

function sessionsPanel(params, data) {
  const box = el('div');
  box.append(
    countLinks('State', '#/crew', params, 'state', data.counts.state, STATE_LABELS),
    countLinks('Started', '#/crew', params, 'started', data.counts.started, STARTED_LABELS),
    countLinks('Hooks', '#/crew', params, 'restart', data.counts.restart, RESTART_LABELS),
  );
  if (!data.items.length) {
    box.append(empty('No live sessions. Sessions appear when the SessionStart hook runs; live states need setup.sh --crew.'));
    return box;
  }
  box.append(table('Sessions', [
    { label: 'Session', cell: sessionCell },
    { label: 'State', cell: stateCell },
    { label: 'Last activity', cell: (row) => when(row.last_pass_at || row.state_at) },
    { label: 'Model', cell: (row) => [row.model, row.effort].filter(Boolean).join(', ') || '—' },
    { label: 'Started by', cell: (row) => row.started_by || 'a person' },
    { label: 'Crew', cell: (row) => (row.crew ? row.crew + (row.role ? ' (' + row.role + ')' : '') : '—') },
    { label: 'Files claimed', className: 'wide', cell: (row) => (row.claims.length ? row.claims.join(', ') : el('span', 'none', 'muted')) },
    { label: 'Hooks', cell: (row) => badge(row.restart_needed ? 'Restart needed' : 'Up to date', row.restart_needed ? 'warn' : '') },
    { label: 'Actions', cell: memberActions },
  ], data.items));
  return box;
}

function guardPanel(params, data) {
  const box = el('div');
  const notes = [];
  if (data.telemetry_gaps) notes.push(data.telemetry_gaps.toLocaleString() + ' guard event(s) could not be recorded.');
  if (data.stale_sessions.length) notes.push(data.stale_sessions.length + ' session(s) run older guard settings and need a restart.');
  if (data.live_drift.length) notes.push(data.live_drift.length + ' session(s) ran two versions of the guard code.');
  if (data.unguarded.length) notes.push(data.unguarded.length + ' session(s) acted without registering at start (possibly unguarded).');
  box.append(el('p', notes.length ? notes.join(' ') : 'Guard telemetry is complete, and no session needs a restart.', 'summary'));
  box.append(countLinks('Fired as', '#/crew/guard', params, 'decision', data.counts.decision, DECISION_LABELS));
  if (!data.items.length) {
    box.append(empty('No guard rule fired in the last 7 days.'));
    return box;
  }
  const pair = (row, name) => (row[name + '_24h'] || 0).toLocaleString() + ' / ' + (row[name + '_7d'] || 0).toLocaleString();
  box.append(table('Guard rules', [
    { label: 'Rule', cell: (row) => {
      const cell = el('span');
      cell.append(el('code', row.rule));
      if (row.label) cell.append(el('small', row.label, 'muted block'));
      return cell;
    } },
    { label: 'Denied (24 h / 7 d)', className: 'num', cell: (row) => pair(row, 'deny') },
    { label: 'Asked (24 h / 7 d)', className: 'num', cell: (row) => pair(row, 'ask') },
    { label: 'Warned (24 h / 7 d)', className: 'num', cell: (row) => pair(row, 'warn') },
    { label: 'Logged (24 h / 7 d)', className: 'num', cell: (row) => pair(row, 'log') },
    { label: 'Last fired', cell: (row) => when(row.last_fired_at) },
  ], data.items));
  return box;
}

const page = listPage({
  name: 'crew',
  title: 'Crew',
  loading: 'Loading sessions…',
  tabs: [['sessions', 'Sessions', '#/crew'], ['guard', 'Guard', '#/crew/guard']],
  view(target) {
    if (target.parts[0] === 'guard') {
      const params = pick(target.params, ['decision']);
      return { tab: 'guard', url: hashFor('/api/guard', params), render: (data) => guardPanel(params, data) };
    }
    const params = pick(target.params, ['state', 'started', 'restart']);
    return { tab: 'sessions', url: hashFor('/api/crew', params), render: (data) => sessionsPanel(params, data) };
  },
});

export const { show, refresh } = page;
