// Executes the inline script of a rendered ReClip index page inside a minimal
// DOM stub and drives one card from fetch to a completed download. It verifies
// the server-only-download contract behaviourally, not just textually:
//
//   - a browser download (an <a download> click) happens on completion only
//     when the server rendered AUTO_BROWSER_DOWNLOAD = true;
//   - rendering the history (page load, refresh) never triggers one;
//   - the manual Save button always triggers exactly one.
//
// Usage: node browser_download_harness.mjs <rendered.html> <expectedAutoClicks 0|1>
// Exit code 0 means the page behaved as expected.

import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const [htmlPath, expectedAutoRaw] = process.argv.slice(2);
const expectedAuto = Number(expectedAutoRaw);
const html = readFileSync(htmlPath, 'utf8');
const scriptMatch = html.match(/<script>([\s\S]*?)<\/script>/);
if (!scriptMatch) {
  console.error('FAIL: no inline <script> found in the rendered page');
  process.exit(2);
}

const anchorClicks = [];
const intervals = new Map();
let nextInterval = 1;

function makeElement(tag) {
  const el = {
    tagName: String(tag).toUpperCase(),
    children: [],
    style: {},
    dataset: {},
    classList: { add() {}, remove() {}, contains() { return false; } },
    innerHTML: '',
    textContent: '',
    id: '',
    hidden: false,
    disabled: false,
    value: '',
    href: '',
    download: '',
    setAttribute() {},
    getAttribute() { return null; },
    removeAttribute() {},
    appendChild(child) { el.children.push(child); return child; },
    addEventListener() {},
    remove() {},
    querySelector() { return makeElement('div'); },
    querySelectorAll() { return []; },
    click() {
      if (tag === 'a') anchorClicks.push({ href: el.href, download: el.download });
    },
    focus() {},
  };
  return el;
}

const byId = new Map();
const documentStub = {
  getElementById(id) {
    if (!byId.has(id)) {
      const el = makeElement('div');
      el.id = id;
      byId.set(id, el);
    }
    return byId.get(id);
  },
  createElement: (tag) => makeElement(tag),
  querySelectorAll: () => [],
  documentElement: makeElement('html'),
  addEventListener() {},
};

const JOB_ID = 'a'.repeat(32);
const responses = {
  'POST /api/info': {
    title: 'Fake Video', thumbnail: '', duration: 12, uploader: 'U',
    formats: [{ id: '18', label: '360p', height: 360 }], audio_formats: [],
  },
  'POST /api/download': { job_id: JOB_ID, state: 'preparing', status: 'downloading' },
  [`GET /api/status/${JOB_ID}`]: {
    state: 'completed', status: 'done', filename: 'Fake Video.mp4',
    progress: null, can_resume: false, error: null,
  },
  'GET /api/history': { jobs: [] },
};

async function fetchStub(url, options) {
  const key = `${(options && options.method) || 'GET'} ${url}`;
  const payload = responses[key];
  if (!payload) throw new Error(`unexpected fetch ${key}`);
  return { ok: true, status: 200, json: async () => payload };
}

const sandbox = {
  document: documentStub,
  fetch: fetchStub,
  localStorage: { getItem: () => null, setItem() {} },
  window: { matchMedia: () => ({ matches: false }) },
  URL,
  setInterval: (fn) => { const id = nextInterval++; intervals.set(id, fn); return id; },
  clearInterval: (id) => { intervals.delete(id); },
  setTimeout,
  clearTimeout,
  console,
  __harness: {
    clicks: anchorClicks,
    intervals,
    tick: () => new Promise((resolve) => setTimeout(resolve, 25)),
  },
};
vm.createContext(sandbox);

// Driver appended to the page script so it shares the script's scope: fetch a
// URL, start its download, fire the status poller once (job completes), then
// reload the history and press Save manually.
const driver = `
globalThis.__run = (async () => {
  const H = globalThis.__harness;
  document.getElementById('urls').value = 'https://example.com/v';
  await go();
  dlCard(0);
  await H.tick();
  const poller = [...H.intervals.values()][0];
  if (!poller) throw new Error('no status poller was registered');
  await poller();
  await H.tick();
  const afterPoll = H.clicks.length;
  await loadHistory();
  await H.tick();
  const afterHistory = H.clicks.length;
  saveCard(0);
  const afterManual = H.clicks.length;
  return { afterPoll, afterHistory, afterManual, clicks: H.clicks.slice() };
})();
`;

vm.runInContext(scriptMatch[1] + '\n' + driver, sandbox, { filename: 'index-inline.js' });

const result = await sandbox.__run;
const fail = (msg) => { console.error('FAIL: ' + msg); process.exit(1); };

if (result.afterPoll !== expectedAuto) {
  fail(`browser downloads after completion: expected ${expectedAuto}, got ${result.afterPoll}`);
}
if (result.afterHistory !== result.afterPoll) {
  fail('history rendering triggered a browser download');
}
if (result.afterManual !== result.afterPoll + 1) {
  fail(`manual Save button: expected ${result.afterPoll + 1} total clicks, got ${result.afterManual}`);
}
if (expectedAuto === 1) {
  const click = result.clicks[0];
  if (!click || click.href !== '/api/file/' + JOB_ID || !click.download) {
    fail('auto-download click has the wrong target: ' + JSON.stringify(click));
  }
}
console.log('OK ' + JSON.stringify(result));
