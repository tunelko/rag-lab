import test from 'node:test';
import assert from 'node:assert/strict';

// A minimal DOM: only what the upload queue touches. An unsupported selector fails loudly instead of matching nothing.
class FakeElement extends EventTarget {
  #text = '';
  #classes = new Set();
  constructor(tag = 'div') {
    super();
    this.tagName = tag.toUpperCase();
    this.children = []; this.parentElement = null; this.dataset = {}; this.style = {}; this.attributes = {};
    this.value = ''; this.hidden = false; this.disabled = false;
    const classes = this.#classes;
    this.classList = {
      add: (...names) => names.forEach(name => classes.add(name)),
      remove: (...names) => names.forEach(name => classes.delete(name)),
      contains: name => classes.has(name),
      toggle: (name, force = !classes.has(name)) => { if (force) classes.add(name); else classes.delete(name); return force; },
    };
  }
  get className() { return [...this.#classes].join(' '); }
  set className(value) { this.#classes.clear(); for (const name of String(value).split(/\s+/).filter(Boolean)) this.#classes.add(name); }
  get textContent() { return this.#text + this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this.children = []; this.#text = String(value); }
  append(...nodes) {
    for (const item of nodes) {
      const child = typeof item === 'string' ? {textContent: item} : item;
      if (child instanceof FakeElement) child.parentElement = this;
      this.children.push(child);
    }
  }
  replaceChildren(...nodes) { this.children = []; this.#text = ''; this.append(...nodes); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  matches(selector) {
    const parts = /^([a-z][a-z0-9]*)?(?:\.([\w-]+))?(?:\[([\w-]+)(?:=([\w-]+))?\])?$/i.exec(selector);
    if (!parts) throw new Error(`Selector not supported by the test DOM: ${selector}`);
    const [, tag, name, attribute, expected] = parts;
    if (tag && this.tagName !== tag.toUpperCase()) return false;
    if (name && !this.#classes.has(name)) return false;
    if (!attribute) return true;
    const actual = attribute.startsWith('data-') ? this.dataset[attribute.slice(5).replace(/-(\w)/g, (_, letter) => letter.toUpperCase())] : this.attributes[attribute];
    return actual !== undefined && (expected === undefined || String(actual) === expected);
  }
  querySelectorAll(selector) {
    const found = [];
    const visit = element => { for (const child of element.children) if (child instanceof FakeElement) { if (child.matches(selector)) found.push(child); visit(child); } };
    visit(this); return found;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  focus() {}
  click() { this.dispatchEvent(new Event('click')); }
}

function fakeDocument() {
  const byId = new Map();
  return {
    activeElement: null, body: new FakeElement('body'),
    getElementById(id) { if (!byId.has(id)) byId.set(id, new FakeElement()); return byId.get(id); },
    createElement: tag => new FakeElement(tag),
    createElementNS: (namespace, tag) => Object.assign(new FakeElement(tag), {namespaceURI: namespace}),
    createTextNode: text => ({textContent: String(text)}),
    querySelector: () => null, querySelectorAll: () => [],
  };
}

function stubGlobals(context, values) {
  const previous = Object.keys(values).map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]);
  context.after(() => {
    for (const [name, descriptor] of previous) { if (descriptor) Object.defineProperty(globalThis, name, descriptor); else delete globalThis[name]; }
  });
  for (const [name, value] of Object.entries(values)) Object.defineProperty(globalThis, name, {value, configurable: true, writable: true});
}

function fakeTimers(context) {
  context.mock.timers.enable({apis: ['setTimeout']});
  // ui.js keeps its toast timer in module state. A handle left over from an earlier test would make the next
  // test's clearTimeout() drop an unrelated timer, so every handle is cleared before the mock is reset.
  const schedule = globalThis.setTimeout, handles = [];
  globalThis.setTimeout = (...args) => { const handle = schedule(...args); handles.push(handle); return handle; };
  context.after(() => handles.forEach(handle => clearTimeout(handle)));
}

const settle = () => new Promise(resolve => setImmediate(resolve));

async function setup(context) {
  const document = fakeDocument(), storage = new Map(), requests = [], window = new EventTarget();
  class Xhr {
    upload = {}; headers = {};
    constructor() { requests.push(this); }
    open(method, url) { this.method = method; this.url = url; }
    setRequestHeader(name, value) { this.headers[name] = value; }
    send(body) { this.body = body; }
    abort() { this.onabort(); }
    respond(status, body) { this.status = status; this.responseText = typeof body === 'string' ? body : JSON.stringify(body); this.onload(); }
  }
  stubGlobals(context, {
    document, window, XMLHttpRequest: Xhr, requestAnimationFrame: () => 1,
    sessionStorage: {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: key => storage.delete(key)},
  });
  fakeTimers(context);
  const $ = id => document.getElementById(id);
  $('upload-button').append(document.createElement('span'));
  $('toast').append(document.createElement('span'), document.createElement('button'));
  $('file-input').accept = '.pdf,.txt,.md';
  $('auto-index').checked = true;
  const {UploadQueue} = await import('../../web/queue.js');
  // The queue's state as its constructor leaves it, without the DOM wiring; emit() would only redraw.
  const makeQueue = (fields = {}) => Object.assign(Object.create(UploadQueue.prototype), {
    entries: [], documents: [], running: false, paused: false, uploads: 0, maxTotal: 0, samples: [], batch: null, pollTimer: null,
    ignored: new Set(), notified: new Set(), cancelledBatches: new Set(),
    emitted: 0, emit() { this.emitted++; }, completed() {}, token: () => 'token',
  }, fields);
  const saved = () => JSON.parse([...storage.values()][0]);
  return {UploadQueue, makeQueue, $, storage, saved, requests, window};
}

function fakeApi(routes) {
  const calls = [];
  const api = async (path, options = {}) => {
    const key = `${options.method || 'GET'} ${path}`; calls.push(key);
    if (!(key in routes)) throw new Error(`Unexpected request: ${key}`);
    return typeof routes[key] === 'function' ? routes[key]() : routes[key];
  };
  return Object.assign(api, {calls});
}
const notFound = () => { throw Object.assign(new Error('Not found'), {status: 404}); };
const states = queue => queue.entries.map(entry => [entry.name, entry.state]);

test('a library document with the same name and size is not proof of a finished upload', async (context) => {
  const {makeQueue} = await setup(context);
  const completed = context.mock.fn();
  const entry = {uid: 'u1', name: 'report.pdf', size: 2048, state: 'interrupted', error: {code: 'NETWORK', retryable: true}};
  const queue = makeQueue({entries: [entry], batch: {id: 'b1', ids: ['u1'], finished: false}, completed});

  queue.setDocuments([{name: 'report.pdf', bytes: 2048, document_id: 'doc-1', indexed: true, status: 'indexed', chunks: 9}]);

  assert.equal(entry.state, 'interrupted');
  assert.equal(entry.documentId, undefined);
  assert.equal(queue.batch.finished, false);
  assert.equal(completed.mock.callCount(), 0);
});

test('an upload that lost its connection recovers only once its own server document is indexed', async (context) => {
  const {makeQueue} = await setup(context);
  const entry = {uid: 'u1', name: 'report.pdf', size: 2048, state: 'error', error: {code: 'NETWORK', retryable: true},
    serverName: 'report.pdf', upload: 100, process: 35, cancelRequested: true};
  const queue = makeQueue({entries: [entry]});

  queue.setDocuments([{name: 'report.pdf', document_id: 'doc-1', indexed: false, status: 'processing'}]);
  assert.equal(entry.state, 'error');
  assert.equal(entry.documentId, 'doc-1');

  // Once the identifier is known it wins over the name, and a document still being processed is not finished.
  queue.setDocuments([{name: 'renamed.pdf', document_id: 'doc-1', indexed: true, status: 'processing'}, {name: 'report.pdf', document_id: 'doc-2', indexed: true, status: 'indexed'}]);
  assert.equal(entry.state, 'error');
  assert.equal(entry.serverName, 'renamed.pdf');

  queue.setDocuments([{name: 'renamed.pdf', document_id: 'doc-1', indexed: true, status: 'indexed', chunks: 7}]);
  assert.deepEqual(
    {state: entry.state, upload: entry.upload, process: entry.process, chunks: entry.chunks, error: entry.error, cancelRequested: entry.cancelRequested, cancellable: entry.cancellable, recovered: entry.recovered},
    {state: 'indexed', upload: 100, process: 100, chunks: 7, error: null, cancelRequested: false, cancellable: false, recovered: true});
});

test('a real failure and a job that is still running are never rewritten as indexed', async (context) => {
  const {makeQueue} = await setup(context);
  const failed = {uid: 'u1', name: 'scan.pdf', state: 'error', error: {code: 'NO_TEXT', retryable: true}, serverName: 'scan.pdf'};
  const live = {uid: 'u2', name: 'live.pdf', state: 'indexing', jobId: 'j2', serverName: 'live.pdf', process: 60};
  const orphan = {uid: 'u3', name: 'lost.pdf', state: 'uploaded', serverName: 'lost.pdf'};
  const queue = makeQueue({entries: [failed, live, orphan]});

  queue.setDocuments(['scan.pdf', 'live.pdf', 'lost.pdf'].map(name => ({name, document_id: 'doc-' + name, indexed: true, status: 'indexed', chunks: 3})));

  assert.deepEqual(states(queue), [['scan.pdf', 'error'], ['live.pdf', 'indexing'], ['lost.pdf', 'indexed']]);
  assert.equal(failed.error.code, 'NO_TEXT');
  assert.equal(live.process, 60);
});

test('recovering the last pending entry finishes the batch and reports it once', async (context) => {
  const {makeQueue} = await setup(context);
  const completed = context.mock.fn();
  const documents = [{name: 'b.pdf', document_id: 'doc-b', indexed: true, status: 'indexed', chunks: 3}];
  const entries = () => [
    {uid: 'a', name: 'a.pdf', state: 'indexed', chunks: 5, batchId: 'b1'},
    {uid: 'b', name: 'b.pdf', state: 'interrupted', error: {code: 'NETWORK', retryable: true}, serverName: 'b.pdf', batchId: 'b1'}];

  const running = makeQueue({entries: entries(), running: true, batch: {id: 'b1', ids: ['a', 'b'], started: Date.now(), finished: false}, completed});
  running.setDocuments(documents);
  running.setDocuments(documents);
  assert.equal(completed.mock.callCount(), 1);
  const [result] = completed.mock.calls[0].arguments;
  assert.deepEqual(result.successes.map(item => [item.name, item.chunks, Boolean(item.recovered)]), [['a.pdf', 5, false], ['b.pdf', 3, true]]);
  assert.deepEqual(result.failures, []);
  assert.equal(running.running, false);
  assert.equal(running.batch.finished, true);

  // After a reload nothing is running any more, but the batch was never closed.
  const reloaded = makeQueue({entries: entries(), batch: {id: 'b1', ids: ['a', 'b'], started: Date.now(), finished: false}, completed});
  reloaded.setDocuments(documents);
  assert.equal(completed.mock.callCount(), 2);
  assert.equal(reloaded.batch.finished, true);
});

test('a polled job moves the entry through upload, chunking, index writing and done', async (context) => {
  const {makeQueue, $} = await setup(context);
  const queue = makeQueue(), entry = {uid: 'u1', name: 'report.pdf', state: 'uploaded', upload: 80, process: 10, serverName: 'inbox/report.pdf'};
  const apply = job => { queue.applyJob(entry, {id: 'j1', ...job}); return entry; };

  assert.deepEqual([apply({status: 'queued', progress: 0, cancellable: true}).state, entry.jobId, entry.process], ['uploaded', 'j1', 0]);

  apply({status: 'running', stage: 'chunking', progress: 30, stage_progress: 60, cancellable: true, cancel_requested: true});
  assert.deepEqual([entry.state, entry.pipelineStage, entry.process, entry.stageProgress, entry.cancelRequested], ['fragmenting', 'chunking', 30, 60, true]);

  // A snapshot without a percentage keeps the last known one instead of jumping back to zero.
  assert.deepEqual([apply({status: 'running', stage: 'reading'}).state, entry.process, entry.stageProgress], ['fragmenting', 30, 0]);

  apply({status: 'running', stage: 'indexing', progress: 80, cancellable: false});
  assert.deepEqual([entry.state, entry.process, entry.cancellable], ['indexing', 80, false]);

  apply({status: 'done', stage: 'done', progress: 100, chunks: 111, cancel_requested: true,
    documents: [{name: 'other.pdf', chunks: 99}, {name: 'report.pdf', chunks: 12, skipped: true}]});
  assert.deepEqual(
    {state: entry.state, upload: entry.upload, process: entry.process, chunks: entry.chunks, skipped: entry.skipped, cancelRequested: entry.cancelRequested, error: entry.error},
    {state: 'indexed', upload: 100, process: 100, chunks: 12, skipped: true, cancelRequested: false, error: null});

  // The result is announced when it happens, not again on every later poll.
  const region = $('queue-announcements');
  context.mock.timers.tick(1000);
  assert.notEqual(region.textContent, '');
  region.textContent = '';
  apply({status: 'done', stage: 'done', progress: 100, chunks: 111, documents: [{name: 'report.pdf', chunks: 12, skipped: true}]});
  context.mock.timers.tick(1000);
  assert.equal(region.textContent, '');
});

test('a failed or cancelled job carries its reason into the entry', async (context) => {
  const {makeQueue} = await setup(context);
  const queue = makeQueue();
  const apply = job => { const entry = {uid: 'u1', name: 'scan.pdf', state: 'fragmenting', upload: 100, process: 40}; queue.applyJob(entry, {id: 'j1', document_name: 'scan.pdf', ...job}); return entry; };

  const noText = apply({status: 'error', error: 'No se ha podido extraer texto.', error_info: {code: 'NO_TEXT', message: 'Parece un PDF escaneado.', detail: 'Sin OCR'}});
  assert.equal(noText.state, 'error');
  assert.deepEqual([noText.error.code, noText.error.message, noText.error.detail, noText.error.retryable], ['NO_TEXT', 'Parece un PDF escaneado.', 'Sin OCR', true]);
  assert.equal(noText.serverName, 'scan.pdf');

  const tooLarge = apply({status: 'error', error_info: {code: 'FILE_TOO_LARGE', message: 'Supera el límite.'}});
  assert.equal(tooLarge.error.retryable, false);

  const plain = apply({status: 'error', error: 'boom'});
  assert.deepEqual([plain.error.code, plain.error.message], ['UNEXPECTED', 'boom']);

  const cancelled = apply({status: 'cancelled', cancel_requested: true});
  assert.deepEqual([cancelled.state, cancelled.cancelRequested], ['cancelled', false]);

  // A finished job that does not list this file falls back to the job's own count.
  const done = apply({status: 'done', chunks: 8, documents: [{name: 'another.pdf', chunks: 99, skipped: true}], recovered: true});
  assert.deepEqual([done.state, done.chunks, done.skipped, done.recovered], ['indexed', 8, false, true]);
});

test('overall progress gives 40 % to the upload and 60 % to processing', async (context) => {
  const {makeQueue} = await setup(context);
  const value = entry => makeQueue().value(entry);

  assert.equal(value({state: 'queued'}), 0);
  assert.equal(value({state: 'uploading', upload: 50}), 20);
  assert.equal(value({state: 'uploaded', upload: 100, process: 0}), 40);
  assert.equal(value({state: 'fragmenting', upload: 100, process: 50}), 70);
  assert.equal(value({state: 'indexing', upload: 100, process: 100}), 100);
  assert.equal(value({state: 'indexed', process: 0}), 100);
  assert.equal(value({state: 'unindexed', process: 0}), 100);
  // A failure keeps what was uploaded and never counts as processed.
  assert.equal(value({state: 'error', upload: 100, process: 90}), 40);
});

test('the batch result counts the current batch only: successes, failures, and nothing for cancelled files', async (context) => {
  const {makeQueue} = await setup(context);
  const retry = context.mock.fn();
  const queue = makeQueue({retry, batch: {id: 'b1', ids: ['a', 'b', 'c', 'd', 'e'], started: Date.now(), finished: true}, entries: [
    {uid: 'o', name: 'old.pdf', state: 'indexed', chunks: 50, batchId: 'b0'},
    {uid: 'a', name: 'a.pdf', state: 'indexed', chunks: 5, skipped: true, batchId: 'b1'},
    {uid: 'b', name: 'b.txt', state: 'unindexed', batchId: 'b1'},
    {uid: 'c', name: 'c.pdf', state: 'error', error: {code: 'OLLAMA_UNAVAILABLE', retryable: true}, batchId: 'b1'},
    {uid: 'd', name: 'd.exe', state: 'rejected', error: {code: 'UNSUPPORTED_TYPE', retryable: false}, batchId: 'b1'},
    {uid: 'e', name: 'e.pdf', state: 'cancelled', batchId: 'b1'}]});

  const result = queue.result();
  assert.deepEqual(result.successes.map(item => [item.name, item.chunks, Boolean(item.skipped)]), [['a.pdf', 5, true], ['b.txt', 0, false]]);
  assert.deepEqual(result.failures.map(item => [item.name, item.error.code]), [['c.pdf', 'OLLAMA_UNAVAILABLE'], ['d.exe', 'UNSUPPORTED_TYPE']]);
  assert.equal(result.unindexed, true);

  result.retryAll();
  assert.deepEqual(retry.mock.calls.map(call => call.arguments[0].name), ['c.pdf']);

  // Files added after the batch ended are the next batch: the summary turns to them until it starts.
  queue.entries.push({uid: 'f', name: 'f.pdf', state: 'queued'});
  assert.deepEqual(queue.currentEntries().map(entry => entry.name), ['f.pdf']);
  queue.running = true;
  assert.deepEqual(queue.currentEntries().map(entry => entry.name), ['a.pdf', 'b.txt', 'c.pdf', 'd.exe', 'e.pdf']);
});

test('a batch is reported once, when its last file ends; a fully cancelled batch is not reported as a result', async (context) => {
  const {makeQueue, $} = await setup(context);
  const completed = context.mock.fn();
  const pending = {uid: 'b', name: 'b.pdf', state: 'indexing', jobId: 'j2', batchId: 'b1'};
  const queue = makeQueue({completed, running: true, batch: {id: 'b1', ids: ['a', 'b'], started: Date.now(), finished: false},
    entries: [{uid: 'a', name: 'a.pdf', state: 'indexed', chunks: 2, batchId: 'b1'}, pending]});

  queue.finishCheck();
  assert.equal(completed.mock.callCount(), 0);
  assert.equal(queue.running, true);

  pending.state = 'error'; pending.error = {code: 'NO_TEXT', retryable: true};
  queue.finishCheck();
  assert.equal(completed.mock.callCount(), 1);
  assert.deepEqual([queue.running, queue.batch.finished], [false, true]);
  assert.deepEqual(completed.mock.calls[0].arguments[0].failures.map(item => item.name), ['b.pdf']);

  // A retry inside the same batch ends again without a second result window.
  queue.running = true;
  queue.finishCheck();
  assert.equal(completed.mock.callCount(), 1);

  const cancelled = makeQueue({completed, running: true, batch: {id: 'b2', ids: ['x'], started: Date.now(), finished: false},
    entries: [{uid: 'x', name: 'x.pdf', state: 'cancelled', batchId: 'b2'}]});
  cancelled.finishCheck();
  assert.equal(completed.mock.callCount(), 1);
  assert.equal(cancelled.running, false);
  assert.equal($('toast').hidden, false);
});

test('the saved queue never contains the file, the request or the speed samples', async (context) => {
  const {makeQueue, saved} = await setup(context);
  const file = new File(['content'], 'report.pdf');
  const entry = {uid: 'u1', name: 'report.pdf', size: 7, state: 'uploading', upload: 40, batchId: 'b1', file, xhr: {abort() {}}, samples: [{time: 1, bytes: 2}]};
  const queue = makeQueue({entries: [entry], batch: {id: 'b1', ids: ['u1'], started: 5, finished: false}, maxTotal: 16,
    ignored: new Set(['j-removed']), notified: new Set(['b0']), cancelledBatches: new Set(['b-cancelled'])});

  queue.save();

  assert.deepEqual(saved(), {
    entries: [{uid: 'u1', name: 'report.pdf', size: 7, state: 'uploading', upload: 40, batchId: 'b1'}],
    ignored: ['j-removed'], notified: ['b0'], cancelledBatches: ['b-cancelled'],
    batch: {id: 'b1', ids: ['u1'], started: 5, finished: false}, maxTotal: 16});
  assert.equal(entry.file, file);
});

test('after a reload, uploads that never reached the server are interrupted and job-backed work resumes', async (context) => {
  const {UploadQueue, makeQueue, $} = await setup(context);
  makeQueue({maxTotal: 33, ignored: new Set(['j-removed']), cancelledBatches: new Set(['b0']),
    batch: {id: 'b1', ids: ['u1', 'u2', 'u3'], started: 5, finished: false}, entries: [
      {uid: 'u1', name: 'lost.pdf', size: 10, state: 'uploading', upload: 40, batchId: 'b1'},
      {uid: 'u2', name: 'waiting.pdf', size: 10, state: 'queued', upload: 0, batchId: 'b1'},
      {uid: 'u3', name: 'live.pdf', size: 10, state: 'fragmenting', upload: 100, process: 20, jobId: 'j3', serverName: 'live.pdf', batchId: 'b1'}]}).save();
  const api = fakeApi({'GET /api/jobs?active=1': {recent: [], jobs: [
    {id: 'j3', kind: 'index', status: 'running', stage: 'indexing', progress: 70, document_name: 'live.pdf', batch_id: 'b1'}]}});

  const queue = new UploadQueue({api, token: () => 'token', completed() {}, changed() {}});

  assert.deepEqual(states(queue), [['lost.pdf', 'interrupted'], ['waiting.pdf', 'interrupted'], ['live.pdf', 'fragmenting']]);
  assert.deepEqual([queue.entries[0].error.code, queue.entries[0].error.retryable], ['NETWORK', true]);
  assert.equal(queue.running, true);
  assert.deepEqual([[...queue.ignored], [...queue.cancelledBatches]], [['j-removed'], ['b0']]);
  // Each row offers what its state allows: add the lost files again, or cancel the one still being processed.
  const rows = $('upload-queue').children;
  assert.deepEqual(rows.map(row => row.dataset.state), ['interrupted', 'interrupted', 'fragmenting']);
  assert.deepEqual(rows.map(row => row.querySelectorAll('[data-queue-action]').map(control => control.dataset.queueAction.split(':')[1])),
    [['retry', 'remove'], ['retry', 'remove'], ['cancel']]);

  await settle();
  assert.deepEqual([queue.entries[2].state, queue.entries[2].process], ['indexing', 70]);
});

test('a reloaded queue with nothing left on the server is not running, and a corrupt one is discarded', async (context) => {
  const {UploadQueue, makeQueue, storage, saved} = await setup(context);
  const api = fakeApi({'GET /api/jobs?active=1': {jobs: [], recent: []}});
  const boot = () => new UploadQueue({api, token: () => 'token', completed() {}, changed() {}});
  makeQueue({batch: {id: 'b1', ids: ['u1'], started: 5, finished: false},
    entries: [{uid: 'u1', name: 'lost.pdf', size: 10, state: 'queued', batchId: 'b1'}]}).save();

  const interrupted = boot();
  assert.deepEqual(states(interrupted), [['lost.pdf', 'interrupted']]);
  assert.equal(interrupted.running, false);
  await settle();

  for (const key of storage.keys()) storage.set(key, '{"entries":[{');
  const fresh = boot();
  assert.deepEqual(fresh.entries, []);
  await settle();
  assert.deepEqual(saved().entries, []);
});

test('unsupported and oversized files are rejected without blocking the valid ones', async (context) => {
  const {makeQueue, $, requests} = await setup(context);
  const queue = makeQueue(), megabyte = 1024 * 1024;
  $('upload-topic').value = 'law';

  queue.add([{name: 'Report.PDF', size: 1024}, {name: 'limit.pdf', size: 20 * megabyte}, {name: 'huge.pdf', size: 20 * megabyte + 1},
    {name: 'setup.exe', size: 10}, {name: 'README', size: 10}]);

  assert.deepEqual(states(queue), [['Report.PDF', 'queued'], ['limit.pdf', 'queued'], ['huge.pdf', 'rejected'], ['setup.exe', 'rejected'], ['README', 'rejected']]);
  assert.deepEqual(queue.entries.slice(2).map(entry => [entry.error.code, entry.error.retryable]), [['FILE_TOO_LARGE', false], ['UNSUPPORTED_TYPE', false], ['UNSUPPORTED_TYPE', false]]);
  assert.deepEqual([queue.entries[0].autoIndex, queue.entries[0].topicId, queue.entries[0].batchId], [true, 'law', null]);
  assert.equal($('drop-zone').classList.contains('rejected'), false);

  // A drop with nothing usable marks the drop zone for a moment.
  queue.add([{name: 'photo.heic', size: 10}]);
  assert.equal($('drop-zone').classList.contains('rejected'), true);
  context.mock.timers.tick(10000);
  assert.equal($('drop-zone').classList.contains('rejected'), false);

  // One selection adds at most twenty files.
  const many = makeQueue();
  $('upload-topic').value = '';
  many.add(Array.from({length: 23}, (_, index) => ({name: `file-${index}.txt`, size: 10})));
  assert.equal(many.entries.length, 20);
  assert.equal(many.entries[0].topicId, null);

  // Files added while a batch runs join it and start uploading.
  const running = makeQueue({running: true, batch: {id: 'b1', ids: [], started: Date.now(), finished: false}});
  running.add([new File(['late'], 'late.txt')]);
  assert.deepEqual([running.entries[0].batchId, running.entries[0].state], ['b1', 'uploading']);
  assert.deepEqual(running.batch.ids, [running.entries[0].uid]);
  assert.equal(requests.length, 1);
});

test('at most two files upload at once; the next starts when one settles and a pause holds the rest', async (context) => {
  const {makeQueue, requests} = await setup(context);
  const queue = makeQueue({entries: ['a', 'b', 'c', 'd'].map(name => ({uid: name, name: `${name}.txt`, size: 10, file: new File(['x'], `${name}.txt`), state: 'queued', upload: 0}))});

  queue.start();
  assert.deepEqual(queue.entries.map(entry => entry.state), ['uploading', 'uploading', 'queued', 'queued']);
  assert.ok(queue.entries.every(entry => entry.batchId === queue.batch.id));
  assert.equal(requests[0].body.get('batch_id'), queue.batch.id);
  assert.equal(requests[0].body.get('auto_index'), 'true');

  requests[0].respond(200, {saved: ['a.txt'], document_id: 'doc-a', job_id: 'j-a'});
  assert.deepEqual(queue.entries.map(entry => entry.state), ['uploaded', 'uploading', 'uploading', 'queued']);

  queue.paused = true;
  requests[1].respond(200, {saved: ['b.txt'], document_id: 'doc-b', job_id: 'j-b'});
  assert.equal(requests.length, 3);
  assert.equal(queue.entries[3].state, 'queued');

  // The upload button resumes a paused batch instead of starting another one.
  const batch = queue.batch;
  queue.start();
  assert.equal(queue.batch, batch);
  assert.equal(requests.length, 4);
});

test('an upload settles once and the server reply decides the state of the entry', async (context) => {
  const {makeQueue, requests} = await setup(context);
  const queue = makeQueue();
  const upload = name => {
    const entry = {uid: name, name, size: 10, file: new File(['x'], name), state: 'queued', upload: 0, batchId: 'b1', autoIndex: true};
    queue.entries.push(entry); queue.upload(entry);
    return [entry, requests.at(-1)];
  };

  const [queued, first] = upload('report.pdf');
  first.respond(200, {saved: ['inbox/report.pdf'], document_id: 'doc-1', job_id: 'j1'});
  assert.deepEqual([queued.state, queued.serverName, queued.documentId, queued.jobId, queued.upload, queued.process], ['uploaded', 'inbox/report.pdf', 'doc-1', 'j1', 100, 0]);

  const [stored, second] = upload('notes.txt');
  second.respond(200, {saved: ['notes.txt'], document_id: 'doc-2'});
  assert.deepEqual([stored.state, stored.process], ['unindexed', 100]);

  const [large, third] = upload('big.pdf');
  third.respond(413, {detail: 'Límite: 20 MB por documento.', error_info: {code: 'FILE_TOO_LARGE', message: 'Supera el límite de 20 MB por archivo.', detail: 'big.pdf'}});
  assert.deepEqual([large.state, large.error.code, large.error.message, large.error.retryable], ['error', 'FILE_TOO_LARGE', 'Supera el límite de 20 MB por archivo.', false]);

  const [refused, fourth] = upload('odd.pdf');
  fourth.respond(422, {detail: 'Formato no compatible.'});
  assert.deepEqual([refused.state, refused.error.message], ['error', 'Formato no compatible.']);

  // A proxy page instead of JSON is a lost connection, which can be retried.
  const [proxied, fifth] = upload('proxied.pdf');
  fifth.respond(502, '<html>Bad gateway</html>');
  assert.deepEqual([proxied.state, proxied.error.code, proxied.error.retryable], ['error', 'NETWORK', true]);

  // A reply that arrives after the connection error neither revives the entry nor frees a second slot.
  const [dropped, sixth] = upload('dropped.pdf');
  sixth.onerror();
  sixth.respond(200, {saved: ['dropped.pdf'], document_id: 'doc-6', job_id: 'j6'});
  assert.deepEqual([dropped.state, dropped.error.code, dropped.jobId], ['error', 'NETWORK', undefined]);
  assert.equal(queue.uploads, 0);
});

test('a job that vanished after a server restart is recovered from the library or left to retry', async (context) => {
  const {makeQueue} = await setup(context);
  const completed = context.mock.fn();
  const api = fakeApi({
    'GET /api/jobs?active=1': {jobs: [], recent: []}, 'GET /api/jobs/j1': notFound, 'GET /api/jobs/j2': notFound,
    'GET /api/status': {documents: [{name: 'a.pdf', document_id: 'doc-a', indexed: true, status: 'indexed', chunks: 4}, {name: 'b.pdf', document_id: 'doc-b', indexed: false}]}});
  const queue = makeQueue({api, completed, running: true, batch: {id: 'b1', ids: ['u1', 'u2'], started: Date.now(), finished: false}, entries: [
    {uid: 'u1', name: 'a.pdf', state: 'indexing', jobId: 'j1', serverName: 'a.pdf', batchId: 'b1', cancelRequested: true},
    {uid: 'u2', name: 'b.pdf', state: 'fragmenting', jobId: 'j2', serverName: 'b.pdf', batchId: 'b1', cancelRequested: true}]});

  await queue.poll();

  const [found, missing] = queue.entries;
  assert.deepEqual([found.state, found.chunks, found.recovered, found.jobId, found.error], ['indexed', 4, true, null, null]);
  assert.deepEqual([missing.state, missing.error.code, missing.error.retryable, missing.jobId, missing.cancelRequested, missing.documentId], ['interrupted', 'NETWORK', true, null, false, 'doc-b']);
  assert.equal(completed.mock.callCount(), 1);
  assert.deepEqual(completed.mock.calls[0].arguments[0].failures.map(item => item.name), ['b.pdf']);
  // Nothing is left to watch.
  assert.equal(queue.pollTimer, null);
});

test('polling adopts indexing started elsewhere, skips removed files and keeps cancelling a cancelled batch', async (context) => {
  const {makeQueue} = await setup(context);
  const api = fakeApi({
    'GET /api/jobs?active=1': {
      jobs: [
        {id: 'j-new', kind: 'index', status: 'running', stage: 'chunking', progress: 25, document_name: 'new.pdf', bytes: 500, batch_id: 'b-x', created_at: '2026-01-01T00:00:00Z'},
        {id: 'j-removed', kind: 'index', status: 'running', stage: 'chunking', document_name: 'removed.pdf'},
        {id: 'j-cancelled', kind: 'index', status: 'running', stage: 'chunking', document_name: 'cancelled.pdf', batch_id: 'b-cancelled'},
        {id: 'j-writing', kind: 'index', status: 'running', stage: 'indexing', document_name: 'writing.pdf', batch_id: 'b-cancelled'},
        {id: 'j-library', kind: 'index', status: 'running', stage: 'chunking'},
        {id: 'j-question', kind: 'query', status: 'running'}],
      recent: [{id: 'j-finished', kind: 'index', status: 'done', document_name: 'finished.pdf'}]},
    'DELETE /api/jobs/j-cancelled': {id: 'j-cancelled', kind: 'index', status: 'running', stage: 'chunking', document_name: 'cancelled.pdf', batch_id: 'b-cancelled', cancel_requested: true}});
  const queue = makeQueue({api, ignored: new Set(['j-removed']), cancelledBatches: new Set(['b-cancelled'])});

  await queue.poll();

  assert.deepEqual(queue.entries.map(entry => [entry.name, entry.state, entry.process, entry.jobId, entry.batchId, entry.size]), [['new.pdf', 'fragmenting', 25, 'j-new', 'b-x', 500]]);
  assert.equal(queue.running, true);
  assert.deepEqual([queue.batch.id, queue.batch.ids], ['b-x', [queue.entries[0].uid]]);
  // Only the job that can still be stopped is cancelled: the index write in progress is left to finish.
  assert.deepEqual(api.calls.filter(call => call.startsWith('DELETE')), ['DELETE /api/jobs/j-cancelled']);
  assert.notEqual(queue.pollTimer, null);
});

test('cancelling stops a file where it is: locally, by aborting the upload, or through its job', async (context) => {
  const {makeQueue, requests, $} = await setup(context);
  const api = fakeApi({'DELETE /api/jobs/j1': {id: 'j1', status: 'running', stage: 'chunking', progress: 30, cancellable: true, cancel_requested: true},
    'DELETE /api/jobs/j3': () => { throw new Error('No se pudo cancelar'); }});
  const queue = makeQueue({api});

  const waiting = {uid: 'w', name: 'waiting.txt', state: 'queued'};
  await queue.cancel(waiting);
  assert.equal(waiting.state, 'cancelled');

  const sending = {uid: 's', name: 'sending.txt', size: 10, file: new File(['x'], 'sending.txt'), state: 'queued', batchId: 'b1', autoIndex: true};
  queue.upload(sending);
  await queue.cancel(sending);
  assert.deepEqual([sending.state, sending.xhr, queue.uploads, requests.length], ['cancelled', null, 0, 1]);

  const processing = {uid: 'p', name: 'processing.pdf', state: 'fragmenting', jobId: 'j1', cancellable: true};
  await queue.cancel(processing);
  assert.deepEqual([processing.state, processing.cancelRequested], ['fragmenting', true]);

  const writing = {uid: 'x', name: 'writing.pdf', state: 'indexing', jobId: 'j2', cancellable: false};
  await queue.cancel(writing);
  assert.equal(writing.cancelRequested, undefined);

  // A refused cancellation is said, and the file does not stay marked as being cancelled.
  const refused = {uid: 'r', name: 'refused.pdf', state: 'fragmenting', jobId: 'j3', cancellable: true};
  await queue.cancel(refused);
  assert.equal(refused.cancelRequested, false);
  assert.equal($('toast').querySelector('span').textContent, 'No se pudo cancelar');
  assert.deepEqual(api.calls, ['DELETE /api/jobs/j1', 'DELETE /api/jobs/j3']);
});
