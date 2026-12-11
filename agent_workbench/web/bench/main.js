import { el, link, clockTime } from './ui.js';
import * as brain from './brain.js';
import * as health from './health.js';
import * as graph from './graph.js';

const POLL_MS = 30000;
const AGE_TICK_MS = 5000;
const CHORD_MS = 1500;
const THEMES = ['system', 'light', 'dark'];

const overview = { show() { status.idle(); } };

function later(what) {
  return {
    show() {
      document.getElementById('b-later-title').textContent = PAGES[what].label;
      document.getElementById('b-later-text').textContent = PAGES[what].later;
      status.idle();
    },
  };
}

const PAGES = {
  overview: { label: 'Overview', key: 'o', section: 'page-overview', page: overview },
  brain: { label: 'Brain', key: 'b', section: 'page-brain', page: brain },
  health: { label: 'Brain health', key: 'h', section: 'page-health', page: health },
  graph: { label: 'Graph', key: 'g', section: 'page-graph', page: graph },
  cues: { label: 'Cues', key: 'c', later: 'Not built yet. Cues will show what agents scheduled for themselves, why, and what happened when each ran.' },
  crew: { label: 'Crew', key: 'r', later: 'Not built yet. Crew will show each agent session: working, waiting at a prompt, or idle, and what it holds.' },
  asks: { label: 'Asks', key: 'a', later: 'Not built yet. Asks will list questions agents put to you or to each other, and what happens if nobody answers.' },
  watches: { label: 'Watches', key: 'w', later: 'Not built yet. Watches will list the sources agents keep an eye on and what changed in them.' },
};
for (const name of Object.keys(PAGES)) {
  if (PAGES[name].later) Object.assign(PAGES[name], { section: 'page-later', page: later(name) });
}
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
  idle() {
    this.live = false;
    this.paint();
  },
  paint() {
    const line = document.getElementById('b-updated');
    const text = document.getElementById('b-updated-text');
    const age = document.getElementById('b-updated-age');
    if (!this.live) {
      line.classList.remove('stale');
      text.textContent = 'Nothing on this page updates yet';
      age.textContent = '';
      return;
    }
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
  entry.page.show(document.getElementById(entry.section), target, status);
}

function poll() {
  if (document.hidden || !current || !current.entry.page.refresh) return;
  current.entry.page.refresh(status);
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
    if (page.later) anchor.append(el('small', ' (not built yet)'));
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
  document.addEventListener('visibilitychange', poll);
  setInterval(poll, POLL_MS);
  setInterval(() => status.live && status.paint(), AGE_TICK_MS);
  navigate();
}

start();
