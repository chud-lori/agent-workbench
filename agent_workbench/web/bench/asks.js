import { el, when, ago, empty, table, badge, actionButton, postJSON, writesAllowed, listPage, pick, countLinks, hashFor } from './ui.js';

const TAB_LABELS = { on_you: 'On you', others: 'Others', unconfirmed: 'Unconfirmed', resolved: 'Resolved' };
const DEFAULT_LABELS = {
  skip: 'Do not run it', wait: 'Keep waiting', do_not_run: 'Do not run it', do_not_send: 'Do not send it', hold: 'Hold', proceed: 'Go ahead',
};

// The "If no answer by <time>: <default>" box, shown in full on every row.
function fallback(row) {
  const box = el('div', undefined, 'fallback');
  const head = el('strong', row.deadline_at ? 'If no answer by ' : 'If no answer: ');
  box.append(head);
  if (row.deadline_at) box.append(when(row.deadline_at), el('strong', ': '));
  box.append(DEFAULT_LABELS[row.default_action] || row.default_action || 'no default given');
  return box;
}

function questionCell(row) {
  const cell = el('div');
  cell.append(el('p', row.question || '(no question text)', 'question'));
  if (row.why_human) cell.append(el('small', 'Why a person must decide: ' + row.why_human, 'muted block'));
  if (row.context) cell.append(el('small', 'Context: ' + row.context, 'muted block'));
  cell.append(fallback(row));
  return cell;
}

function answerBox(row) {
  if (row.tab !== 'on_you' && row.tab !== 'unconfirmed') {
    const done = el('span', row.resolution || row.status || '—');
    if (row.answer) done.append(el('small', '"' + row.answer + '"', 'muted block'));
    return done;
  }
  const decide = (approve) => () => postJSON('/api/actions/answer', { id: row.id, store: row.store, approve });
  const options = { needsWrites: true, done: () => page.reload() };
  const box = el('div', undefined, 'answer');
  if (row.guard) {
    if (row.action_summary) box.append(el('small', 'Action: ' + row.action_summary, 'muted block'));
    box.append(
      actionButton('Approve', decide(true), { ...options, confirm: 'Approve this exact action once?' }),
      actionButton('Reject', decide(false), options),
    );
    return box;
  }
  const label = el('label', 'Your answer ');
  const input = el('textarea');
  input.rows = 2;
  input.disabled = !writesAllowed();
  label.append(input);
  box.append(label, actionButton('Send answer', () => postJSON('/api/actions/answer', { id: row.id, store: row.store, answer: input.value }), options));
  return box;
}

function render(params, data) {
  const box = el('div');
  if (data.note) box.append(el('p', 'Note: ' + data.note + '.', 'summary'));
  box.append(countLinks('Show', '#/asks', params, 'tab', data.counts.tab, TAB_LABELS));
  if (!data.items.length) {
    box.append(empty('No questions here. An agent files an ask when it needs a person to decide; in unattended runs, a guard denial becomes an ask.'));
    return box;
  }
  box.append(table('Asks', [
    { label: 'Ask', cell: (row) => (row.guard ? 'guard ask #' : 'ask #') + row.id },
    { label: 'Question, and what happens without an answer', className: 'wide', cell: questionCell },
    { label: 'Waiting', cell: (row) => (row.created_at ? ago(row.created_at).replace(/ ago$/, '') : '—') },
    { label: 'For', cell: (row) => (row.on_kind === 'member' ? 'Crew member ' + (row.on_whom || '') : 'You') },
    { label: 'Asked by', cell: (row) => row.asked_by || row.source || '—' },
    { label: 'Last reminded', cell: (row) => (row.last_reminded_at ? when(row.last_reminded_at) : el('span', 'not yet', 'muted')) },
    { label: 'State', cell: (row) => badge(TAB_LABELS[row.tab], row.tab === 'on_you' ? 'warn' : '') },
    { label: 'Answer', cell: answerBox },
  ], data.items));
  return box;
}

const page = listPage({
  name: 'asks',
  title: 'Asks',
  loading: 'Loading questions…',
  view(target) {
    const params = pick(target.params, ['tab']);
    return { tab: params.tab || 'on_you', url: hashFor('/api/asks', params), render: (data) => render(params, data) };
  },
});

export const { show, refresh } = page;
