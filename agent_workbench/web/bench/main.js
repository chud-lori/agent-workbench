import { el, link, clockTime } from './ui.js';
import * as brain from './brain.js';
import * as health from './health.js';
import * as graph from './graph.js';
import * as overview from './overview.js';
import * as cues from './cues.js';
import * as crew from './crew.js';
import * as asks from './asks.js';
import * as watches from './watches.js';

const POLL_MS = 30000;
const TICK_MS = 5000;
const AGE_TICK_MS = 5000;
const CHORD_MS = 1500;
const THEMES = ['system', 'light', 'dark'];

const PAGES = {
  overview: { label: 'Overview', key: 'o', section: 'page-overview', page: overview },
  cues: { label: 'Cues', key: 'c', section: 'page-cues', page: cues },
  crew: { label: 'Crew', key: 'r', section: 'page-crew', page: crew },
  asks: { label: 'Asks', key: 'a', section: 'page-asks', page: asks },
  watches: { label: 'Watches', key: 'w', section: 'page-watches', page: watches },
  brain: { label: 'Brain', key: 'b', section: 'page-brain', page: brain },
  health: { label: 'Brain health', key: 'h', section: 'page-health', page: health },
  graph: { label: 'Graph', key: 'g', section: 'page-graph', page: graph },
};
const BY_KEY = Object.fromEntries(Object.entries(PAGES).map(([name, page]) => [page.key, name]));

// The "updated HH:MM (N s ago)" line: amber, and saying why in words, when stale or failing.
const status = {
  lastOk: null,
  staleAfter: 90,
  error: null,
  live: false,
  ok(staleAfter) {
    this.lastOk = Date.now();
    this.staleAfter = staleAfter || this.staleAfter;
    this.error = null;
    this.live = true;
    this.paint();
  },
  fail(error) {
    this.error = error;
    this.live = true;
    this.paint();
  },
  paint() {
    const line = document.getElementById('b-updated');
    const text = document.getElementById('b-updated-text');
    const age = document.getElementById('b-updated-age');
    const seconds = this.lastOk === null ? null : Math.round((Date.now() - this.lastOk) / 1000);
    const stale = this.error !== null || seconds === null || seconds > this.staleAfter;
    line.classList.toggle('stale', stale);
    if (this.error) {
      text.textContent = 'Not updating: ' + this.error.message + '.' + (this.lastOk ? ' Last good update ' + clockTime(this.lastOk) : '');
    } else if (seconds === null) {
      text.textContent = 'Loading…';
    } else {
      text.textContent = (stale ? 'Stale: updated ' : 'Updated ') + clockTime(this.lastOk);
    }
    age.textContent = seconds === null ? '' : '(' + seconds.toLocaleString() + ' s ago)';
  },
};

let current = null;

function route() {
  const hash = location.hash.replace(/^#\/?/, '');
  const [path, query] = hash.split('?');
  const parts = path.split('/').filter(Boolean);
  const name = PAGES[parts[0]] ? parts[0] : 'overview';
  return { name, parts: parts.slice(1), params: new URLSearchParams(query || '') };
}

function navigate() {
  const target = route();
  const entry = PAGES[target.name];
  if (current && current.name !== target.name && current.entry.page.hide) current.entry.page.hide();
  for (const section of document.querySelectorAll('.page')) section.hidden = section.id !== entry.section;
  for (const anchor of document.querySelectorAll('#b-nav a')) {
    if (anchor.dataset.page === target.name) anchor.setAttribute('aria-current', 'page');
    else anchor.removeAttribute('aria-current');
  }
  document.title = entry.label + ' · Bench';
  current = { name: target.name, entry };
  status.lastOk = null;
  status.error = null;
  polledAt = Date.now();
  entry.page.show(document.getElementById(entry.section), target, status);
}

let polledAt = 0;

// Overview polls every 15 s, other pages every 30 s, and nothing polls while the tab is hidden.
function poll(force) {
  if (document.hidden || !current || !current.entry.page.refresh) return;
  if (force !== true && Date.now() - polledAt < (current.entry.page.pollMs || POLL_MS) - TICK_MS / 2) return;
  polledAt = Date.now();
  current.entry.page.refresh(status);
}

async function stopAll(button) {
  if (!window.confirm('Stop all self-started work? Every cue pauses and running self-started work is stopped. Resuming needs a bench started with --allow-writes, or run_cli.py cue resume.')) return;
  button.disabled = true;
  try {
    const data = await overview.stopAll();
    const stopped = data.result.killed.length;
    window.alert('Stopped. ' + stopped + ' running item(s) were ended.' + (data.warning ? ' Warning: ' + data.warning + '.' : ''));
  } catch (error) {
    window.alert('The stop was refused: ' + error.message + '. From a shell, run_cli.py cue pause --hard does the same.');
  } finally {
    button.disabled = false;
  }
}

function applyTheme(theme) {
  if (theme === 'system') delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = theme;
  document.getElementById('b-theme').textContent = 'Theme: ' + theme;
  if (window.BrainGraph) window.BrainGraph.recolour();
}

function rows() {
  const section = document.getElementById(current.entry.section);
  return [...section.querySelectorAll('tr[data-href]')];
}

let chordAt = 0;

function onKey(event) {
  if (event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.target.closest('input, select, textarea, [contenteditable]')) {
    if (event.key === 'Escape') event.target.blur();
    return;
  }
  if (Date.now() - chordAt < CHORD_MS) {
    chordAt = 0;
    if (BY_KEY[event.key]) {
      event.preventDefault();
      location.hash = '#/' + BY_KEY[event.key];
    }
    return;
  }
  if (event.key === 'g') {
    chordAt = Date.now();
    return;
  }
  if (event.key === '/') {
    const box = document.getElementById(current.entry.section).querySelector('input[type="search"]');
    if (box) {
      event.preventDefault();
      box.focus();
    }
    return;
  }
  if (event.key === 'j' || event.key === 'k') {
    const list = rows();
    if (!list.length) return;
    const at = list.indexOf(document.activeElement);
    const next = event.key === 'j' ? Math.min(at + 1, list.length - 1) : Math.max(at - 1, 0);
    list[next].focus();
    event.preventDefault();
    return;
  }
  if (event.key === 'Enter' && document.activeElement && document.activeElement.dataset.href) {
    location.hash = document.activeElement.dataset.href;
    return;
  }
  if (current.entry.page.key) current.entry.page.key(event);
}

function start() {
  const nav = document.getElementById('b-nav');
  for (const [name, page] of Object.entries(PAGES)) {
    const item = el('li');
    const anchor = link('#/' + name, page.label);
    anchor.dataset.page = name;
    anchor.title = 'Keys: g then ' + page.key;
    item.append(anchor);
    nav.append(item);
  }
  let theme = localStorage.getItem('bench-theme') || 'system';
  applyTheme(theme);
  document.getElementById('b-theme').addEventListener('click', () => {
    theme = THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
    localStorage.setItem('bench-theme', theme);
    applyTheme(theme);
  });
  window.addEventListener('hashchange', navigate);
  document.addEventListener('keydown', onKey);
  document.addEventListener('visibilitychange', () => poll(true));
  setInterval(poll, TICK_MS);
  const stop = document.getElementById('b-stop');
  stop.addEventListener('click', () => stopAll(stop));
  setInterval(() => status.live && status.paint(), AGE_TICK_MS);
  navigate();
}

start();
