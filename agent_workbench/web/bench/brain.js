import { el, link, when, getJSON, count, empty, table, tabs, hashFor } from './ui.js';

const NOTE_FILTERS = ['q', 'kind', 'project', 'tag', 'status', 'recalled', 'sort', 'cursor'];
const STATUS_LABELS = { open: 'Open', resolved: 'Resolved (done)', superseded: 'Superseded (replaced)', all: 'All statuses' };
const RECALLED_LABELS = { yes: 'Recalled at least once', no: 'Never recalled' };
const RULE_STATUS_LABELS = { active: 'Active', retired: 'Retired', all: 'All statuses' };
const TOP_RECALLED = 20;

let view = null;
let notesHash = '#/brain';

function noteRef(item) {
  return link('#/brain/note/' + item.id, item.kind + '#' + item.id, 'ref');
}

function pick(params, names) {
  return Object.fromEntries(names.filter((name) => params.has(name)).map((name) => [name, params.get(name)]));
}

// A <select> whose options carry their counts; picking one rewrites the route.
function facet(label, name, counts, chosen, labels, anyText) {
  const wrap = el('label', label + ' ');
  const select = el('select');
  if (anyText) {
    const any = el('option', anyText);
    any.value = '';
    select.append(any);
  }
  for (const [key, n] of Object.entries(counts || {})) {
    const text = (labels && labels[key]) || key || 'No project';
    const option = el('option', n === undefined ? text : text + ' (' + n.toLocaleString() + ')');
    option.value = '=' + key;
    select.append(option);
  }
  // Keep a chosen value visible even when the other filters leave it no rows.
  if (chosen !== null && ![...select.options].some((option) => option.value === '=' + chosen)) {
    const option = el('option', ((labels && labels[chosen]) || chosen || 'No project') + ' (0)');
    option.value = '=' + chosen;
    select.append(option);
  }
  select.value = chosen === null ? '' : '=' + chosen;
  select.dataset.name = name;
  wrap.append(select);
  return wrap;
}

function onFacetChange(base, params, form) {
  form.addEventListener('change', (event) => {
    const select = event.target.closest('select');
    if (!select) return;
    const next = { ...params };
    delete next.cursor;
    if (select.value) next[select.dataset.name] = select.value.slice(1);
    else delete next[select.dataset.name];
    location.hash = hashFor(base, next);
  });
}

function notesPanel(data, params) {
  const panel = el('div');
  const form = el('form', undefined, 'filters-row');
  form.setAttribute('role', 'search');
  const label = el('label', 'Search notes', 'visually-hidden');
  label.htmlFor = 'b-q';
  const box = el('input');
  box.type = 'search';
  box.id = 'b-q';
  box.placeholder = 'Search notes (press /)';
  box.value = params.q || '';
  box.autocomplete = 'off';
  const go = el('button', 'Search');
  go.type = 'submit';
  form.append(label, box, go);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const next = { ...params, q: box.value.trim() || undefined };
    delete next.cursor;
    delete next.sort;
    location.hash = hashFor('#/brain', next);
  });
  panel.append(form);
  if (data.available === false) {
    panel.append(empty('Nothing to search yet: ' + data.reason + '.'));
    return panel;
  }
  const filters = el('form', undefined, 'filters-row');
  filters.setAttribute('aria-label', 'Filters');
  filters.append(
    facet('Kind', 'kind', data.counts.kind, params.kind ?? null, null, 'Any kind'),
    facet('Project', 'project', data.counts.project, params.project ?? null, null, 'Any project'),
    facet('Tag', 'tag', data.counts.tag, params.tag ?? null, null, 'Any tag'),
    facet('Status', 'status', { ...data.counts.status, all: undefined }, params.status || 'open', STATUS_LABELS),
    facet('Recall', 'recalled', data.counts.recalled, params.recalled ?? null, RECALLED_LABELS, 'Any'),
  );
  onFacetChange('#/brain', params, filters);
  panel.append(filters);

  const filtered = Object.keys(params).some((name) => name !== 'cursor' && name !== 'sort');
  const summary = el('p', count(data.total, 'note') + (params.q ? ' match' + (data.total === 1 ? 'es' : '') + ' this search' : ''), 'summary');
  if (filtered) summary.append(' ', link('#/brain', 'Clear search and filters'));
  panel.append(summary);
  if (!data.items.length) {
    panel.append(filtered
      ? empty('No notes match. Try fewer filters, or set Status to All: resolved and superseded notes are hidden by default.')
      : empty('This brain has no open notes. Notes appear when an agent stores one with brain_remember.'));
    return panel;
  }
  panel.append(table('Notes', [
    { label: 'Note', cell: noteRef },
    { label: 'Kind', cell: (row) => row.kind },
    { label: 'Project', cell: (row) => row.project || '—' },
    { label: 'First line', className: 'wide', cell: (row) => firstLine(row) },
    { label: 'Stored', cell: (row) => when(row.created_at) },
    { label: 'Recalled', className: 'num', cell: (row) => count(row.recall_count, 'time') },
  ], data.items, (row) => '#/brain/note/' + row.id));
  panel.append(pager('#/brain', params, data));
  return panel;
}

function firstLine(row) {
  const box = el('div');
  box.append(el('span', row.title));
  if (row.status !== 'open') box.append(' ', el('span', '(' + row.status + ')', 'muted'));
  if (row.snippet) {
    const snippet = el('p', undefined, 'snippet');
    for (const [text, hit] of row.snippet) snippet.append(hit ? el('mark', text) : text);
    box.append(snippet);
  }
  return box;
}

function pager(base, params, data) {
  const offset = Number(params.cursor || 0);
  const nav = el('nav', undefined, 'pager');
  nav.setAttribute('aria-label', 'Pages of results');
  nav.append(el('span', 'Showing ' + (offset + 1).toLocaleString() + '–' + (offset + data.items.length).toLocaleString() + ' of ' + data.total.toLocaleString()));
  if (offset > 0) {
    const previous = Math.max(0, offset - 50);
    nav.append(' ', link(hashFor(base, { ...params, cursor: previous ? String(previous) : undefined }), 'Previous page'));
  }
  if (data.next_cursor) nav.append(' ', link(hashFor(base, { ...params, cursor: data.next_cursor }), 'Next page'));
  return nav;
}

function noteList(title, items, emptyText) {
  const box = el('section', undefined, 'links');
  box.append(el('h3', title + ' (' + items.length + ')'));
  if (!items.length) {
    box.append(empty(emptyText));
    return box;
  }
  const list = el('ul');
  for (const item of items) {
    const row = el('li');
    row.append(noteRef(item), ' ', el('span', item.title));
    if (item.status && item.status !== 'open') row.append(' ', el('span', '(' + item.status + ')', 'muted'));
    list.append(row);
  }
  box.append(list);
  return box;
}

function notePanel(note) {
  const panel = el('article', undefined, 'note-view');
  const back = link(notesHash, 'Back to notes');
  back.className = 'back';
  const heading = el('h2');
  heading.append(el('span', note.kind + '#' + note.id, 'ref'), ' ', el('span', note.title));
  heading.tabIndex = -1;
  const meta = el('dl', undefined, 'meta');
  const status = note.status === 'superseded'
    ? 'Superseded by #' + note.superseded_by
    : note.status === 'resolved' ? 'Resolved' : 'Open';
  const rows = [
    ['Kind', note.kind],
    ['Project', note.project || 'none'],
    ['Tags', note.tags.join(' ') || 'none'],
    ['Stored', when(note.created_at)],
    ['Status', status],
    ['Recalled', note.recall_count ? count(note.recall_count, 'time') : 'never'],
    ['Last recalled', when(note.last_recalled_at)],
  ];
  if (note.resolved_at) rows.splice(5, 0, ['Resolved', when(note.resolved_at)]);
  for (const [term, value] of rows) meta.append(el('dt', term), (() => {
    const dd = el('dd');
    dd.append(value instanceof Node ? value : String(value));
    return dd;
  })());
  const actions = el('p', undefined, 'actions');
  actions.append(link('#/graph?focus=' + note.id + '&hops=2', 'Show in graph'));
  const body = el('pre', note.content, 'note-text');
  panel.append(back, heading, meta, actions, body,
    noteList('Cites', note.cites, 'This note cites no other note.'),
    noteList('Cited by', note.cited_by, 'No note cites this one.'));
  if (note.replaces.length || note.replaced_by.length) {
    panel.append(
      noteList('Replaces (older versions)', note.replaces, 'None.'),
      noteList('Replaced by (newer versions)', note.replaced_by, 'Nothing has replaced this note.'),
    );
  }
  if (note.missing_refs.length) {
    panel.append(el('p', 'Cites notes that do not exist: ' + note.missing_refs.map((id) => '#' + id).join(', ') + '.', 'muted'));
  }
  return panel;
}

function rulesPanel(data, params) {
  const panel = el('div');
  if (data.available === false) {
    panel.append(empty('No rules to show: ' + data.reason + '.'));
    return panel;
  }
  const filters = el('form', undefined, 'filters-row');
  filters.setAttribute('aria-label', 'Filters');
  filters.append(
    facet('Status', 'status', { ...data.counts.status, all: undefined }, params.status || 'active', RULE_STATUS_LABELS),
    facet('Scope', 'scope', data.counts.scope, params.scope ?? null, null, 'Any scope'),
  );
  onFacetChange('#/brain/rules', params, filters);
  panel.append(filters, el('p', count(data.total, 'rule') + '. Shown counts how often a rule was put in front of an agent; corrected, how often you still had to correct the result.', 'summary'));
  if (!data.items.length) {
    panel.append(empty('No rules match these filters.', link('#/brain/rules', 'Show active rules')));
    return panel;
  }
  panel.append(table('Rules', [
    { label: 'Rule', cell: (row) => el('span', 'rule#' + row.id, 'ref') },
    { label: 'Statement', className: 'wide', cell: (row) => row.statement },
    { label: 'Scope', cell: (row) => row.scope.join(' ') },
    { label: 'Shown', className: 'num', cell: (row) => count(row.surfaced_count, 'time') },
    { label: 'Corrected', className: 'num', cell: (row) => count(row.corrected_count, 'time') },
    { label: 'Last corrected', cell: (row) => when(row.last_corrected_at) },
    { label: 'Status', cell: (row) => RULE_STATUS_LABELS[row.status] },
  ], data.items));
  return panel;
}

function recallPanel(data) {
  const panel = el('div');
  if (data.available === false) {
    panel.append(empty('No recall stats yet: ' + data.reason + '.'));
    return panel;
  }
  const recalled = data.counts.recalled.yes || 0;
  const never = data.counts.recalled.no || 0;
  const summary = el('p', undefined, 'summary');
  summary.append(
    link('#/brain?status=all&recalled=yes&sort=recalled', count(recalled, 'note')),
    ' of ' + (recalled + never).toLocaleString() + ' have been recalled at least once; ',
    link('#/brain?status=all&recalled=no', count(never, 'note')),
    ' never have. A recall is a hit returned by brain_recall, a thread digest or the prompt hook.',
  );
  panel.append(summary, el('h3', 'Most recalled'));
  if (!data.items.length) {
    panel.append(empty('No note has been recalled yet. Counts start when an agent runs brain_recall.'));
    return panel;
  }
  panel.append(table('Most recalled notes', [
    { label: 'Note', cell: noteRef },
    { label: 'First line', className: 'wide', cell: (row) => row.title },
    { label: 'Recalled', className: 'num', cell: (row) => count(row.recall_count, 'time') },
    { label: 'Last recalled', cell: (row) => when(row.last_recalled_at) },
  ], data.items, (row) => '#/brain/note/' + row.id));
  return panel;
}

function viewFor(target) {
  const [sub, id] = target.parts;
  if (sub === 'note' && /^\d+$/.test(id || '')) {
    return { tab: 'notes', url: '/api/notes/' + id, render: (data) => notePanel(data), missing: '#' + id };
  }
  if (sub === 'rules') {
    const params = pick(target.params, ['status', 'scope']);
    return { tab: 'rules', url: hashFor('/api/rules', params), render: (data) => rulesPanel(data, params) };
  }
  if (sub === 'recall') {
    const url = '/api/notes?status=all&recalled=yes&sort=recalled&limit=' + TOP_RECALLED;
    return { tab: 'recall', url, render: recallPanel };
  }
  const params = pick(target.params, NOTE_FILTERS);
  notesHash = hashFor('#/brain', params);
  return { tab: 'notes', url: hashFor('/api/notes', params), render: (data) => notesPanel(data, params) };
}

function paint(section, data, error, quiet) {
  const hadTabFocus = document.activeElement && document.activeElement.getAttribute('role') === 'tab';
  const heading = el('h1', 'Brain');
  heading.id = 'b-brain-title';
  const [list, panel] = tabs('Brain views', [
    ['notes', 'Notes', notesHash],
    ['rules', 'Rules', '#/brain/rules'],
    ['recall', 'Recall stats', '#/brain/recall'],
  ], view.tab);
  if (error) {
    panel.append(view.missing && /not found/.test(error.message)
      ? empty('There is no note ' + view.missing + '. It may have been deleted with brain_forget.', link(notesHash, 'Back to notes'))
      : empty('Could not load this view: ' + error.message + '. It will retry on the next update.'));
  } else {
    panel.append(view.render(data));
  }
  section.replaceChildren(heading, list, panel);
  if (hadTabFocus) list.querySelector('[aria-selected="true"]').focus();
  const title = section.querySelector('.note-view h2');
  if (title && !quiet) title.focus();
}

async function load(section, status, quiet) {
  const mine = view;
  try {
    const { data, changed } = await getJSON(view.url);
    if (mine !== view) return;
    status.ok(data.stale_after_s);
    // A poll never rebuilds the page under someone typing in it.
    const typing = quiet && section.contains(document.activeElement) && document.activeElement.matches('input, select');
    if ((changed || !quiet) && !typing) paint(section, data, null, quiet);
  } catch (error) {
    if (mine !== view) return;
    // A note that does not exist is an answer, not a failing server.
    if (view.missing && /not found/.test(error.message)) status.ok();
    else status.fail(error);
    if (!quiet) paint(section, null, error);
  }
}

export function show(section, target, status) {
  view = viewFor(target);
  view.section = section;
  section.replaceChildren(el('p', 'Loading the brain…', 'empty'));
  load(section, status, false);
}

export function refresh(status) {
  if (view) load(view.section, status, true);
}

export function key(event) {
  if (event.key === 'Escape' && location.hash.startsWith('#/brain/note/')) location.hash = notesHash;
}
