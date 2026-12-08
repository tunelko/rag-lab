import test from 'node:test';
import assert from 'node:assert/strict';

// A minimal DOM: only what the chat touches. An unsupported selector fails loudly instead of matching nothing.
class FakeElement extends EventTarget {
  #text = '';
  #classes = new Set();
  constructor(tag = 'div') {
    super();
    this.tagName = tag.toUpperCase();
    this.children = []; this.parentElement = null; this.dataset = {}; this.style = {}; this.attributes = {};
    this.value = ''; this.hidden = false; this.disabled = false;
    this.scrollTop = 0; this.scrollHeight = 0; this.clientHeight = 0;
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
  get selectedOptions() { return this.children.filter(child => child.tagName === 'OPTION' && child.value === this.value); }
  append(...nodes) {
    for (const item of nodes) {
      const child = typeof item === 'string' ? {textContent: item} : item;
      if (child instanceof FakeElement) child.parentElement = this;
      this.children.push(child);
    }
  }
  replaceChildren(...nodes) { this.children = []; this.#text = ''; this.append(...nodes); }
  remove() { if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(child => child !== this); this.parentElement = null; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  matches(selector) {
    const parts = /^([a-z][a-z0-9]*)?(?:\.([\w-]+))?$/i.exec(selector);
    if (!parts) throw new Error(`Selector not supported by the test DOM: ${selector}`);
    return (!parts[1] || this.tagName === parts[1].toUpperCase()) && (!parts[2] || this.#classes.has(parts[2]));
  }
  querySelectorAll(selector) {
    const found = [];
    const visit = element => { for (const child of element.children) if (child instanceof FakeElement) { if (child.matches(selector)) found.push(child); visit(child); } };
    visit(this); return found;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  focus() {}
  scrollIntoView() {}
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

// Lets every promise that is already resolvable run; timers only move with context.mock.timers.tick().
const settle = () => new Promise(resolve => setImmediate(resolve));
// Longer than the pause between two requests for the job of an answer.
const WAIT = 5000;

async function setup(context) {
  const document = fakeDocument(), storage = new Map(), window = new EventTarget();
  const sessionStorage = {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: key => storage.delete(key)};
  stubGlobals(context, {document, window, sessionStorage});
  fakeTimers(context);
  const $ = id => document.getElementById(id);
  $('ask-button').append(document.createElement('span'));
  $('toast').append(document.createElement('span'), document.createElement('button'));
  const {Chat} = await import('../../web/chat.js');
  // «How it was answered» clones the pipeline drawing of index.html; what it shows is covered by chat-journey.test.mjs.
  context.mock.method(Chat.prototype, 'howPanel', () => {});
  return {
    Chat, $, document, window, storage, sessionStorage,
    persist: turns => Chat.prototype.save.call({turns}),
    saved: () => JSON.parse([...storage.values()][0]),
    toastText: () => $('toast').hidden === false ? $('toast').querySelector('span').textContent : null,
    scope(value, label) { const option = document.createElement('option'); option.value = value; option.textContent = label; $('chat-scope').append(option); $('chat-scope').value = value; return option; },
  };
}

// Replies are a value, a function, or a list consumed one request at a time (the last one repeats).
function fakeApi(routes) {
  const calls = [];
  const api = async (path, options = {}) => {
    const key = `${options.method || 'GET'} ${path}`; calls.push({key, options});
    if (!(key in routes)) throw new Error(`Unexpected request: ${key}`);
    const route = routes[key], reply = Array.isArray(route) ? (route.length > 1 ? route.shift() : route[0]) : route;
    return typeof reply === 'function' ? reply() : reply;
  };
  return Object.assign(api, {calls, keys: () => calls.map(call => call.key), count: key => calls.filter(call => call.key === key).length});
}
const fails = message => () => { throw new Error(message); };
const turn = (number, topic, extra = {}) => ({id: `t${number}`, question: `Question ${number}`, answer: `Answer ${number}`, status: 'done', topic_id: topic, sources: [], metrics: {}, ...extra});
const source = {citation: 1, file: 'law.md', text: 'Article one.', cosine_distance: 0.2};
const body = call => JSON.parse(call.options.body);

test('a question is sent after the settings are saved, with its scope, language, images and the recent history of that scope', async (context) => {
  const {Chat, $, persist, saved, scope} = await setup(context);
  persist([turn(1, 'law'), turn(2, 'law'), turn(3, 'tax'), turn(4, 'law', {status: 'error', answer: ''}), turn(5, 'law', {status: 'cancelled'}),
    turn(6, 'law', {question: 'q'.repeat(3500), answer: 'a'.repeat(3500)}), turn(7, 'law')]);
  scope('law', 'Law · 1.234');
  const api = fakeApi({'POST /api/query': {job_id: 'job-1'},
    'GET /api/jobs/job-1': {id: 'job-1', status: 'done', answer: 'Because [1].', sources: [source], metrics: {}, model: 'gemma', elapsed_seconds: 1.5}});
  const chat = new Chat(api, () => {}, async () => { api.calls.push({key: 'settings saved'}); });
  $('question').value = '  What changed?  ';
  chat.attachments = [{name: 'chart.png', data: 'data:image/png;base64,AAAA'}];

  await chat.send();

  assert.deepEqual(api.keys(), ['settings saved', 'POST /api/query', 'GET /api/jobs/job-1']);
  const request = api.calls[1];
  assert.deepEqual(request.options.headers, {'Content-Type': 'application/json'});
  // k and search_only are not sent: the server applies the saved settings to a request that omits them.
  assert.deepEqual(body(request), {
    question: 'What changed?', topic_id: 'law', language: 'es', images: ['data:image/png;base64,AAAA'],
    history: [
      {role: 'user', content: 'Question 2'}, {role: 'assistant', content: 'Answer 2'},
      {role: 'user', content: 'q'.repeat(3000)}, {role: 'assistant', content: 'a'.repeat(3000)},
      {role: 'user', content: 'Question 7'}, {role: 'assistant', content: 'Answer 7'}]});
  assert.equal($('question').value, '');
  assert.deepEqual(chat.attachments, []);
  const stored = saved().at(-1);
  assert.deepEqual(
    {question: stored.question, topic_id: stored.topic_id, scope_label: stored.scope_label, attachment_names: stored.attachment_names, job_id: stored.job_id, status: stored.status, answer: stored.answer},
    {question: 'What changed?', topic_id: 'law', scope_label: 'Law', attachment_names: ['chart.png'], job_id: 'job-1', status: 'done', answer: 'Because [1].'});
});

test('a question about the whole library sends no topic and only the history asked without one', async (context) => {
  const {Chat, $, persist} = await setup(context);
  persist([turn(1, null), turn(2, 'law'), turn(3, '')]);
  const api = fakeApi({'POST /api/query': {job_id: 'job-1'}, 'GET /api/jobs/job-1': {id: 'job-1', status: 'done', answer: 'Three.'}});
  const chat = new Chat(api, () => {});
  $('question').value = 'How many documents?';

  await chat.send();

  assert.deepEqual(body(api.calls[0]), {question: 'How many documents?', topic_id: null, language: 'es', images: [],
    history: [{role: 'user', content: 'Question 1'}, {role: 'assistant', content: 'Answer 1'}, {role: 'user', content: 'Question 3'}, {role: 'assistant', content: 'Answer 3'}]});
});

test('regenerating an answer reuses its turn and its own scope, sends only what came before it and keeps the draft', async (context) => {
  const {Chat, $, persist, toastText, scope} = await setup(context);
  persist([turn(1, 'law'), turn(2, 'law'), turn(3, 'law'), turn(4, 'law', {attachment_names: ['scan.png']})]);
  const api = fakeApi({'POST /api/query': {job_id: 'job-9'}, 'GET /api/jobs/job-9': {id: 'job-9', status: 'done', answer: 'New answer 2'}});
  const chat = new Chat(api, () => {});
  $('question').value = 'a draft in progress';
  // The source selected now is not the one the question was asked in.
  scope('tax', 'Tax');

  await chat.send('Question 2', 't2');

  assert.deepEqual(body(api.calls[0]), {question: 'Question 2', topic_id: 'law', language: 'es', images: [],
    history: [{role: 'user', content: 'Question 1'}, {role: 'assistant', content: 'Answer 1'}]});
  assert.deepEqual(chat.turns.map(item => [item.id, item.answer]), [['t1', 'Answer 1'], ['t2', 'New answer 2'], ['t3', 'Answer 3'], ['t4', 'Answer 4']]);
  assert.equal($('question').value, 'a draft in progress');

  // The images of a question are not kept across a reload: without them the answer would silently change.
  await chat.send('Question 4', 't4');
  assert.equal(api.count('POST /api/query'), 1);
  assert.equal(chat.turns[3].answer, 'Answer 4');
  assert.notEqual(toastText(), null);
});

test('a question is not sent when the settings cannot be saved, its source no longer exists or another one is being submitted', async (context) => {
  const {Chat, $, scope, toastText} = await setup(context);
  const api = fakeApi({'POST /api/query': {job_id: 'job-1'}, 'GET /api/jobs/job-1': {id: 'job-1', status: 'done', answer: 'Yes.'}});
  $('question').value = 'Is it valid?';

  const unsaved = new Chat(api, () => {}, fails('k must be between 1 and 12'));
  await unsaved.send();
  assert.deepEqual([api.calls.length, unsaved.turns.length, unsaved.submitting], [0, 0, false]);
  assert.equal(toastText(), 'k must be between 1 and 12');
  assert.equal($('question').value, 'Is it valid?');

  let release;
  const slow = new Chat(api, () => {}, () => new Promise(resolve => { release = resolve; }));
  const first = slow.send();
  await slow.send();
  release();
  await first;
  assert.equal(api.count('POST /api/query'), 1);
  assert.equal(slow.turns.length, 1);

  scope('removed', 'Removed topic').disabled = true;
  $('question').value = 'And now?';
  const orphan = new Chat(api, () => {});
  await orphan.send();
  assert.equal(api.count('POST /api/query'), 1);
  assert.equal(orphan.turns.length, 1);
});

test('the answer is polled, one request per wait, until the job ends; then it is stored and announced once', async (context) => {
  const {Chat, $, window, saved} = await setup(context);
  const final = {id: 'job-1', status: 'done', phase: null, answer: 'Partial and complete [1].', sources: [source], metrics: {generation_tok_s: 12}, model: 'gemma', elapsed_seconds: 2.4};
  const api = fakeApi({'POST /api/query': {job_id: 'job-1'}, 'GET /api/jobs/job-1': [
    {id: 'job-1', status: 'queued'}, {id: 'job-1', status: 'running', sources: [source]}, {id: 'job-1', status: 'running', answer: 'Partial', sources: [source]}, final]});
  const changed = context.mock.fn(), seen = [];
  window.addEventListener('rag:job', event => seen.push(event.detail.status));
  const chat = new Chat(api, changed);
  $('question').value = 'Why?';

  const sending = chat.send();
  await settle();
  assert.equal(api.count('GET /api/jobs/job-1'), 1);
  assert.equal(chat.active, 'job-1');
  assert.deepEqual([$('ask-button').classList.contains('send--stop'), $('new-chat').disabled], [true, true]);

  // Between two requests the chat waits on a timer instead of asking again at once.
  await settle();
  assert.equal(api.count('GET /api/jobs/job-1'), 1);
  context.mock.timers.tick(WAIT); await settle();
  assert.equal(api.count('GET /api/jobs/job-1'), 2);
  context.mock.timers.tick(WAIT); await settle();
  const view = chat.elements.get(chat.turns[0].id);
  assert.equal(view.answer.textContent, 'Partial');
  assert.equal(changed.mock.callCount(), 0);
  context.mock.timers.tick(WAIT); await settle();
  await sending;

  context.mock.timers.tick(WAIT); await settle();
  assert.equal(api.count('GET /api/jobs/job-1'), 4);
  assert.deepEqual(seen, ['queued', 'running', 'running', 'done']);
  assert.equal(changed.mock.callCount(), 1);
  const [stored] = saved();
  assert.deepEqual(
    {status: stored.status, answer: stored.answer, sources: stored.sources, metrics: stored.metrics, model: stored.model, elapsed_seconds: stored.elapsed_seconds, job_id: stored.job_id},
    {status: 'done', answer: final.answer, sources: [source], metrics: final.metrics, model: 'gemma', elapsed_seconds: 2.4, job_id: 'job-1'});
  assert.equal(view.answer.textContent, final.answer);
  assert.deepEqual([chat.active, $('ask-button').classList.contains('send--stop'), $('new-chat').disabled, view.copy.hidden, view.sourcesFold.hidden], [null, false, false, false, false]);
});

test('a failed job keeps its error_info and shows the reason the server gave', async (context) => {
  const {Chat, $, saved} = await setup(context);
  const info = {code: 'OLLAMA_UNAVAILABLE', message: 'Ollama no responde.', detail: 'connection refused'};
  const api = fakeApi({'POST /api/query': [{job_id: 'job-1'}, {job_id: 'job-2'}],
    'GET /api/jobs/job-1': {id: 'job-1', status: 'error', answer: '', sources: [], error_info: info},
    'GET /api/jobs/job-2': {id: 'job-2', status: 'error', error: 'boom'}});
  const changed = context.mock.fn(), chat = new Chat(api, changed);

  $('question').value = 'First?';
  await chat.send();
  const view = chat.elements.get(chat.turns[0].id);
  assert.deepEqual([saved()[0].status, saved()[0].error_info], ['error', info]);
  assert.equal(view.state.textContent, 'Ollama no responde.');
  assert.deepEqual([view.state.hidden, view.state.classList.contains('a__state--error'), view.retry.hidden, view.copy.hidden], [false, true, false, true]);
  assert.equal(changed.mock.callCount(), 1);

  // Without details the answer still ends as failed, with a generic reason.
  $('question').value = 'Second?';
  await chat.send();
  const plain = chat.elements.get(chat.turns[1].id);
  assert.equal(chat.turns[1].status, 'error');
  assert.deepEqual([plain.state.hidden, plain.state.classList.contains('a__state--error')], [false, true]);
  assert.notEqual(plain.state.textContent, '');
});

test('a request the server refuses, or a lost connection while waiting, ends the turn as failed and frees the composer', async (context) => {
  const {Chat, $, saved} = await setup(context);
  const api = fakeApi({'POST /api/query': [fails('Servidor ocupado'), {job_id: 'job-2'}],
    'GET /api/jobs/job-2': [{id: 'job-2', status: 'running', answer: 'Half'}, fails('Failed to fetch')]});
  const chat = new Chat(api, () => {});

  $('question').value = 'Refused?';
  await chat.send();
  assert.deepEqual([saved()[0].status, saved()[0].error_info, saved()[0].job_id], ['error', {message: 'Servidor ocupado'}, null]);
  assert.equal(chat.elements.get(chat.turns[0].id).state.textContent, 'Servidor ocupado');
  // The question stays in the box to be sent again.
  assert.equal($('question').value, 'Refused?');
  assert.deepEqual([chat.submitting, chat.active, $('ask-button').classList.contains('send--stop')], [false, null, false]);

  $('question').value = 'Dropped?';
  const sending = chat.send();
  await settle();
  context.mock.timers.tick(WAIT);
  await sending;
  assert.deepEqual([saved()[1].status, saved()[1].error_info, saved()[1].job_id], ['error', {message: 'Failed to fetch'}, 'job-2']);
  assert.deepEqual([chat.submitting, chat.active, $('new-chat').disabled], [false, null, false]);
});

test('Stop cancels the running job on the server and waits for it to confirm', async (context) => {
  const {Chat, $, saved} = await setup(context);
  const api = fakeApi({'POST /api/query': {job_id: 'job-1'}, 'DELETE /api/jobs/job-1': {id: 'job-1', cancel_requested: true},
    'GET /api/jobs/job-1': [{id: 'job-1', status: 'running', answer: 'Half an'}, {id: 'job-1', status: 'cancelled', answer: 'Half an'}]});
  const chat = new Chat(api, () => {});
  $('question').value = 'A long one?';

  const sending = chat.send();
  await settle();
  await chat.send();

  assert.deepEqual(api.keys(), ['POST /api/query', 'GET /api/jobs/job-1', 'DELETE /api/jobs/job-1']);
  assert.deepEqual([chat.stopping, $('ask-button').disabled, chat.turns.length], [true, true, 1]);

  context.mock.timers.tick(WAIT);
  await sending;
  const view = chat.elements.get(chat.turns[0].id);
  assert.deepEqual([saved()[0].status, saved()[0].answer], ['cancelled', 'Half an']);
  assert.equal(view.state.classList.contains('a__state--stopped'), true);
  assert.deepEqual([chat.stopping, chat.active], [false, null]);
});

test('a Stop the server refuses is said and leaves the answer running', async (context) => {
  const {Chat, $, toastText} = await setup(context);
  const api = fakeApi({'POST /api/query': {job_id: 'job-1'}, 'DELETE /api/jobs/job-1': fails('No se pudo cancelar'),
    'GET /api/jobs/job-1': [{id: 'job-1', status: 'running', answer: 'Half'}, {id: 'job-1', status: 'done', answer: 'Whole'}]});
  const chat = new Chat(api, () => {});
  $('question').value = 'A long one?';

  const sending = chat.send();
  await settle();
  await chat.send();
  assert.equal(toastText(), 'No se pudo cancelar');
  assert.deepEqual([chat.stopping, chat.active, $('ask-button').disabled], [false, 'job-1', false]);

  context.mock.timers.tick(WAIT);
  await sending;
  assert.deepEqual([chat.turns[0].status, chat.turns[0].answer], ['done', 'Whole']);
});

test('after a reload only this tab\'s unfinished questions are resumed, including answers that ended meanwhile', async (context) => {
  const {Chat, persist, saved} = await setup(context);
  persist([turn(1, 'law'),
    turn(2, 'law', {status: 'running', answer: 'Half', job_id: 'job-listed', scope_label: 'Law'}),
    turn(3, 'law', {status: 'queued', answer: '', job_id: null}),
    turn(4, null, {status: 'running', answer: '', job_id: 'job-ended'})]);
  const api = fakeApi({
    'GET /api/jobs/job-listed': {id: 'job-listed', status: 'done', answer: 'Whole answer'},
    'GET /api/jobs/job-ended': {id: 'job-ended', status: 'done', answer: 'Finished while away'}});
  const changed = context.mock.fn(), chat = new Chat(api, changed);

  await chat.restore([
    {id: 'job-other-tab', kind: 'query', status: 'running', topic_id: 'tax'},
    {id: 'job-listed', kind: 'query', status: 'running', topic_id: 'tax', scope_label: 'Tax'}]);

  assert.deepEqual(api.keys(), ['GET /api/jobs/job-listed', 'GET /api/jobs/job-ended']);
  const stored = saved();
  assert.deepEqual(stored.map(item => [item.id, item.status, item.answer]),
    [['t1', 'done', 'Answer 1'], ['t2', 'done', 'Whole answer'], ['t3', 'error', ''], ['t4', 'done', 'Finished while away']]);
  // The scope the server answered in wins over the one remembered by the tab.
  assert.deepEqual([stored[1].topic_id, stored[1].scope_label], ['tax', 'Tax']);
  // A question whose request was never acknowledged cannot be resumed: it says so instead of waiting for ever.
  assert.equal(typeof stored[2].error_info.message, 'string');
  assert.equal(chat.elements.get('t3').state.hidden, false);
  assert.equal(changed.mock.callCount(), 2);
  assert.equal(chat.active, null);
});

test('the conversation keeps its last 30 turns, survives a corrupt or full store and New chat clears it', async (context) => {
  const {Chat, $, storage, sessionStorage, persist, saved, toastText} = await setup(context);
  const api = fakeApi({});
  persist(Array.from({length: 35}, (_, index) => turn(index + 1, null)));

  const chat = new Chat(api, () => {});
  assert.deepEqual([chat.turns.length, chat.turns[0].id, chat.turns.at(-1).id], [30, 't6', 't35']);
  assert.equal(saved().length, 30);

  // New chat does nothing while an answer is being written.
  chat.active = 'job-1';
  $('new-chat').click();
  assert.equal(chat.turns.length, 30);
  chat.active = null;
  $('new-chat').click();
  assert.deepEqual([chat.turns, saved()], [[], []]);

  for (const key of storage.keys()) storage.set(key, '[{"id":');
  const recovered = new Chat(api, () => {});
  assert.deepEqual(recovered.turns, []);
  assert.equal(storage.size, 0);

  sessionStorage.setItem = () => { throw new Error('QuotaExceededError'); };
  recovered.turns = [turn(1, null)];
  recovered.save();
  assert.notEqual(toastText(), null);
});

test('the composer writes top-k through the shared settings and follows them back', async (context) => {
  const {Chat, $} = await setup(context);
  const patched = context.mock.fn(), chat = new Chat(fakeApi({}), () => {}, async () => {}, patched);

  $('chat-top-k').value = '8';
  $('chat-top-k').dispatchEvent(new Event('change'));
  assert.deepEqual(patched.mock.calls.map(call => call.arguments), [[{k: 8}]]);

  chat.setSettings({k: 3});
  assert.equal($('chat-top-k').value, '3');
});

test('up to four PNG, JPEG or WebP images under 3 MB are attached to a question', async (context) => {
  const {Chat, $, toastText} = await setup(context);
  stubGlobals(context, {FileReader: class { readAsDataURL(file) { this.result = `data:${file.type};base64,${file.name}`; this.onload(); } }});
  const chat = new Chat(fakeApi({}), () => {}), megabyte = 1024 ** 2;
  const image = (name, type = 'image/png', size = 1000) => ({name, type, size});

  await chat.addImages([image('a.png'), image('doc.pdf', 'application/pdf'), image('huge.png', 'image/png', 3 * megabyte + 1), image('limit.webp', 'image/webp', 3 * megabyte), image('b.jpg', 'image/jpeg')]);
  assert.deepEqual(chat.attachments.map(item => item.name), ['a.png', 'limit.webp', 'b.jpg']);
  assert.equal(chat.attachments[0].data, 'data:image/png;base64,a.png');
  assert.notEqual(toastText(), null);

  $('toast').hidden = true;
  await chat.addImages([image('c.png'), image('d.png'), image('e.png')]);
  assert.deepEqual(chat.attachments.map(item => item.name), ['a.png', 'limit.webp', 'b.jpg', 'c.png']);
  assert.notEqual(toastText(), null);
  assert.equal($('query-attachments').children.length, 4);
});
