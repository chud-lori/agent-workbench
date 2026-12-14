import { getJSON, hashFor } from './ui.js';

let ready = null;
let url = null;

function script(src) {
  return new Promise((resolve, reject) => {
    const tag = document.createElement('script');
    tag.src = src;
    tag.onload = resolve;
    tag.onerror = () => reject(new Error('could not load ' + src));
    document.head.append(tag);
  });
}

// The renderer and the graph page load on the first visit only, so other pages never pay for them.
function renderer() {
  ready = ready || script('/vendor/force-graph.min.js').then(() => script('/app.js'));
  return ready;
}

function message(text) {
  document.getElementById('summary').textContent = text;
  const box = document.getElementById('stage-message');
  box.textContent = text;
  box.hidden = false;
}

async function load(status, quiet) {
  const mine = url;
  try {
    const { data, changed } = await getJSON(url);
    if (mine !== url) return;
    status.ok(data.stale_after_s);
    if (data.available === false) message('Nothing to draw: ' + data.reason + '.');
    else if (changed || !quiet) window.BrainGraph.load(data);
  } catch (error) {
    if (mine !== url) return;
    status.fail(error);
    if (!quiet) message('Could not load the graph: ' + error.message + '.');
  }
}

export async function show(section, target, status) {
  const params = target.params;
  url = params.get('all') === '1'
    ? '/api/graph?all=1'
    : hashFor('/api/graph', { focus: params.get('focus'), hops: params.get('hops') });
  try {
    await renderer();
  } catch (error) {
    ready = null;
    status.fail(error);
    message('The graph renderer did not load (' + error.message + '). Reload the page to try again.');
    return;
  }
  window.BrainGraph.refocus = (next) => {
    location.hash = next ? '#/graph?focus=' + next.id + '&hops=' + next.hops : '#/graph?all=1';
  };
  window.BrainGraph.resume();
  load(status, false);
}

export function hide() {
  if (window.BrainGraph) window.BrainGraph.pause();
}

export function refresh(status) {
  if (url) load(status, true);
}
