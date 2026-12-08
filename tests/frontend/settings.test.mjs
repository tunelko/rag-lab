import test from 'node:test';
import assert from 'node:assert/strict';

// A minimal DOM: only what the settings view touches. An unsupported selector fails loudly instead of matching nothing.
class FakeElement extends EventTarget {
  #text = '';
  #classes = new Set();
  constructor(tag = 'div', properties = {}) {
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
    Object.assign(this, properties);
  }
  get className() { return [...this.#classes].join(' '); }
  set className(value) { this.#classes.clear(); for (const name of String(value).split(/\s+/).filter(Boolean)) this.#classes.add(name); }
  get textContent() { return this.#text + this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this.children = []; this.#text = String(value); }
  get selectedOptions() { return this.children.filter(child => child.tagName === 'OPTION' && child.value === this.value); }
  append(...nodes) { for (const child of nodes) { child.parentElement = this; this.children.push(child); } }
  replaceChildren(...nodes) { this.children = []; this.#text = ''; this.append(...nodes); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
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
    const visit = element => { for (const child of element.children) { if (child.matches(selector)) found.push(child); visit(child); } };
    visit(this); return found;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  closest(selector) { for (let element = this; element; element = element.parentElement) if (element.matches(selector)) return element; return null; }
  focus() {}
  click() { this.dispatchEvent(new Event('click')); }
  checkValidity() { return true; }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent(new Event('close')); }
}

// ui.js and notice.js take these elements when they are first imported, so every test sees the same ones.
const shared = new Map(['result-dialog', 'dialog-x', 'notice-dialog', 'notice-ok', 'notice-action'].map(id => [id, new FakeElement()]));

function fakeDocument() {
  const byId = new Map(shared);
  return {
    activeElement: null, body: new FakeElement('body'),
    add(id, tag, properties) { const element = new FakeElement(tag, properties); byId.set(id, element); return element; },
    getElementById(id) { if (!byId.has(id)) byId.set(id, new FakeElement()); return byId.get(id); },
    createElement: tag => new FakeElement(tag),
    createElementNS: (namespace, tag) => new FakeElement(tag, {namespaceURI: namespace}),
    querySelectorAll: () => [],
  };
}

function stubGlobals(context, values) {
  const previous = Object.keys(values).map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]);
  context.after(() => {
    for (const [name, descriptor] of previous) { if (descriptor) Object.defineProperty(globalThis, name, descriptor); else delete globalThis[name]; }
  });
  for (const [name, value] of Object.entries(values)) Object.defineProperty(globalThis, name, {value, configurable: true, writable: true});
}

// Lets every promise that is already resolvable run; timers only move with context.mock.timers.tick().
const settle = () => new Promise(resolve => setImmediate(resolve));

async function setup(context) {
  const document = fakeDocument();
  stubGlobals(context, {document, window: new EventTarget()});
  context.mock.timers.enable({apis: ['setTimeout']});
  shared.get('notice-dialog').open = false;
  const $ = id => document.getElementById(id);
  const inside = (className, ...elements) => { const box = document.createElement('div'); box.className = className; box.append(...elements); return box; };
  for (const id of ['response-provider', 'model', 'external-model', 'vision-model', 'index-vision-model']) inside('cfg-field', document.add(id, 'select', {type: 'select-one'}));
  for (const id of ['search-only', 'multimodal', 'graph-retrieval']) document.add(id, 'input', {type: 'checkbox', checked: false});
  const stepper = (id, limits, step) => {
    const less = document.createElement('button'), more = document.createElement('button');
    less.dataset.step = String(-step); more.dataset.step = String(step);
    $('settings-form').append(inside('cfg-stepper', less, document.add(id, 'input', {type: 'number', ...limits}), more));
    return {less, more};
  };
  const steppers = {images: stepper('max-images', {min: '1', max: '8'}, 1), visuals: stepper('max-visuals', {min: '0', max: '500'}, 10)};
  $('file-input').accept = '.pdf,.txt,.md';
  const {SettingsController} = await import('../../web/settings.js');
  return {
    SettingsController, $, steppers,
    change(id, value) { $(id).value = value; $(id).dispatchEvent(new Event('change')); },
    options: id => $(id).children.map(option => option.value),
    label: (id, value) => $(id).children.find(option => option.value === value).textContent,
    // The save indicator: an edit waiting to be confirmed, a confirmed one (it flashes), or a failure with its retry.
    indicator: () => ({pending: !$('settings-sync').hidden && !$('settings-save').classList.contains('is-error'),
      confirmed: $('settings-save').classList.contains('is-visible'), failed: $('settings-save').classList.contains('is-error'), retry: !$('retry-settings').hidden}),
  };
}

// Every request stays open until the test answers it.
function fakeApi() {
  const calls = [];
  const api = (path, options = {}) => new Promise((resolve, reject) => calls.push({path, method: options.method || 'GET', headers: options.headers, body: options.body && JSON.parse(options.body), resolve, reject}));
  return Object.assign(api, {calls, saves: () => calls.filter(call => call.path === '/api/settings'), to: path => calls.filter(call => call.path === path)});
}

const server = (settings = {}, extra = {}) => ({
  settings: {response_provider: 'ollama', response_mode: 'automatic', response_model: 'gemma3', external_model: '', external_vision_model: '',
    query_vision_model: '', vision_model: 'llava', max_images: 4, max_visuals_per_document: 120, search_only: false, multimodal: true,
    graph_retrieval: false, graph_hops: 1, k: 4, ...settings},
  models: [{name: 'gemma3', vision: false}, {name: 'llava', vision: true}, {name: 'qwen-vl', vision: true}, {name: 'mystery'}],
  providers: [{id: 'ollama', label: 'Ollama'}, {id: 'groq', label: 'Groq'}, {id: 'scaleway', label: 'Scaleway'}],
  credentials: {locked: false, configured: {groq: true, scaleway: true}, available: {groq: true, scaleway: true}},
  ...extra});
const idle = {pending: false, confirmed: false, failed: false, retry: false};
// Longer than the pause the controller waits after the last edit before saving.
const PAUSE = 1000;

test('edits made in a row are saved once, after a pause, with the whole settings object', async (context) => {
  const {SettingsController, indicator} = await setup(context);
  const api = fakeApi(), changed = context.mock.fn(), controller = new SettingsController(api, changed), loaded = server();

  // What the server sent is not written back.
  controller.set(loaded);
  context.mock.timers.tick(PAUSE);
  assert.equal(api.calls.length, 0);
  assert.deepEqual(indicator(), idle);
  assert.deepEqual(changed.mock.calls.map(call => call.arguments), [[loaded.settings, false]]);

  // Edits that follow each other closely are held back until the last one.
  controller.patch({k: 3});
  context.mock.timers.tick(100);
  controller.patch({k: 5});
  context.mock.timers.tick(100);
  controller.patch({k: 8});
  context.mock.timers.tick(100);
  assert.equal(api.calls.length, 0);
  assert.deepEqual(indicator(), {...idle, pending: true});
  context.mock.timers.tick(PAUSE);

  assert.equal(api.calls.length, 1);
  const [request] = api.calls;
  assert.deepEqual([request.method, request.path, request.headers], ['PUT', '/api/settings', {'Content-Type': 'application/json'}]);
  assert.deepEqual(request.body, {...loaded.settings, k: 8});

  // The server may normalise what it stores: its answer is what the application keeps.
  const stored = {...loaded.settings, k: 8, response_model: 'gemma3:latest'};
  request.resolve({settings: stored});
  await settle();
  assert.deepEqual(controller.value, stored);
  assert.deepEqual(changed.mock.calls.at(-1).arguments, [stored, true]);
  assert.deepEqual(indicator(), {...idle, confirmed: true});
  context.mock.timers.tick(PAUSE);
  assert.equal(api.calls.length, 1);
});

test('an edit made while a save is in flight goes in a second save, and the older answer does not overwrite it', async (context) => {
  const {SettingsController, indicator} = await setup(context);
  const api = fakeApi(), controller = new SettingsController(api, () => {}), loaded = server();
  controller.set(loaded);

  controller.patch({k: 3});
  context.mock.timers.tick(PAUSE);
  controller.patch({k: 9});
  context.mock.timers.tick(PAUSE);
  assert.equal(api.saves().length, 1);

  api.saves()[0].resolve({settings: {...loaded.settings, k: 3}});
  await settle();
  assert.equal(controller.value.k, 9);
  assert.deepEqual(indicator(), {...idle, pending: true});

  context.mock.timers.tick(0);
  assert.deepEqual(api.saves().map(call => call.body.k), [3, 9]);
  api.saves()[1].resolve({settings: {...loaded.settings, k: 9}});
  await settle();
  assert.equal(controller.value.k, 9);
  assert.deepEqual(indicator(), {...idle, confirmed: true});
  context.mock.timers.tick(PAUSE);
  assert.equal(api.saves().length, 2);
});

test('flush sends a waiting edit at once, waits for every save and answers with what was stored', async (context) => {
  const {SettingsController} = await setup(context);
  const api = fakeApi(), controller = new SettingsController(api, () => {}), loaded = server();
  controller.set(loaded);

  controller.patch({k: 2});
  const immediate = controller.flush();
  assert.equal(api.saves().length, 1);
  api.saves()[0].resolve({settings: {...loaded.settings, k: 2}});
  assert.deepEqual(await immediate, {...loaded.settings, k: 2});
  // The debounced save it replaced does not fire afterwards.
  context.mock.timers.tick(PAUSE);
  assert.equal(api.saves().length, 1);

  controller.patch({k: 5});
  context.mock.timers.tick(PAUSE);
  controller.patch({k: 7});
  let flushed = false;
  const waiting = controller.flush().then(value => { flushed = true; return value; });
  await settle();
  assert.deepEqual([api.saves().length, flushed], [2, false]);
  api.saves()[1].resolve({settings: {...loaded.settings, k: 5}});
  await settle();
  assert.deepEqual([api.saves().map(call => call.body.k), flushed], [[2, 5, 7], false]);
  api.saves()[2].resolve({settings: {...loaded.settings, k: 7}});
  assert.equal((await waiting).k, 7);
  context.mock.timers.tick(PAUSE);
  assert.equal(api.saves().length, 3);
});

test('a save the server rejects is shown as failed, never as saved, and is sent again only on request', async (context) => {
  const {SettingsController, $, indicator} = await setup(context);
  const api = fakeApi(), changed = context.mock.fn(), controller = new SettingsController(api, changed), loaded = server();
  const rejection = message => Object.assign(new Error(message), {status: 422});
  controller.set(loaded);

  controller.patch({k: 12});
  context.mock.timers.tick(PAUSE);
  api.saves()[0].reject(rejection('k debe estar entre 1 y 12'));
  await settle();

  assert.deepEqual(indicator(), {...idle, failed: true, retry: true});
  assert.equal($('settings-sync').textContent, 'k debe estar entre 1 y 12');
  // The failure is also said in a window that offers to try again.
  assert.deepEqual([shared.get('notice-dialog').open, $('notice-text').textContent, $('notice-action').hidden], [true, 'k debe estar entre 1 y 12', false]);
  assert.ok(changed.mock.calls.every(call => call.arguments[1] === false));
  context.mock.timers.tick(PAUSE);
  assert.equal(api.saves().length, 1);

  // Whoever needs the settings stored (a question, an indexing) is told that they are not.
  const second = rejection('sigue sin ser válido');
  const flushing = controller.flush();
  api.saves()[1].reject(second);
  await assert.rejects(flushing, second);
  assert.equal($('settings-sync').textContent, 'sigue sin ser válido');

  $('retry-settings').click();
  assert.deepEqual(api.saves().map(call => call.body.k), [12, 12, 12]);
  api.saves()[2].resolve({settings: {...loaded.settings, k: 12}});
  await settle();
  assert.deepEqual(indicator(), {...idle, confirmed: true});
  assert.equal($('settings-sync').hidden, true);
  assert.deepEqual(changed.mock.calls.at(-1).arguments, [{...loaded.settings, k: 12}, true]);
});

test('a typed number is brought into the accepted range and the stepper lands on round values', async (context) => {
  const {SettingsController, $, steppers, change} = await setup(context);
  const api = fakeApi(), controller = new SettingsController(api, () => {});
  controller.set(server({max_visuals_per_document: 487}));
  const press = (stepper, control) => controller.step(stepper, {target: control});
  const visuals = () => controller.value.max_visuals_per_document, box = $('max-visuals').parentElement;

  change('max-images', '99');
  assert.deepEqual([controller.value.max_images, String($('max-images').value)], [8, '8']);
  change('max-images', '2.6');
  assert.equal(controller.value.max_images, 3);
  // An emptied field goes back to the value in use.
  change('max-images', '');
  assert.equal(controller.value.max_images, 3);

  press(box, steppers.visuals.less);
  assert.equal(visuals(), 480);
  press(box, steppers.visuals.less);
  assert.equal(visuals(), 470);
  change('max-visuals', '487');
  press(box, steppers.visuals.more);
  assert.equal(visuals(), 490);
  change('max-visuals', '495');
  press(box, steppers.visuals.more);
  press(box, steppers.visuals.more);
  assert.equal(visuals(), 500);
  assert.deepEqual([steppers.visuals.more.disabled, steppers.visuals.less.disabled], [true, false]);

  // With multimodal processing off the visual limits cannot be changed.
  $('multimodal').checked = false;
  $('multimodal').dispatchEvent(new Event('change'));
  press(box, steppers.visuals.less);
  assert.deepEqual([visuals(), $('max-visuals').disabled, steppers.visuals.less.disabled], [500, true, true]);

  context.mock.timers.tick(PAUSE);
  assert.deepEqual(api.saves().map(call => [call.body.max_images, call.body.max_visuals_per_document, call.body.multimodal]), [[3, 500, false]]);
});

test('with Ollama the answer model lists every local model and the vision selectors only those that see images', async (context) => {
  const {SettingsController, $, change, options, label} = await setup(context);
  const api = fakeApi(), controller = new SettingsController(api, () => {});
  controller.set(server({response_model: 'removed-model'}));

  // A configured model that is no longer installed stays selected, marked, instead of silently becoming another one.
  assert.deepEqual(options('model'), ['removed-model', 'gemma3', 'llava', 'qwen-vl', 'mystery']);
  assert.equal($('model').value, 'removed-model');
  assert.notEqual(label('model', 'removed-model'), 'removed-model');
  // Each model says what it takes in; nothing is claimed about one whose capability is unknown.
  assert.equal(label('model', 'mystery'), 'mystery');
  assert.notEqual(label('model', 'gemma3').replace('gemma3', ''), label('model', 'llava').replace('llava', ''));
  assert.ok(label('model', 'gemma3').startsWith('gemma3 ') && label('model', 'llava').startsWith('llava '));

  assert.deepEqual([options('vision-model'), options('index-vision-model')], [['llava', 'qwen-vl'], ['llava', 'qwen-vl']]);
  assert.equal(label('vision-model', 'llava'), 'llava');
  // Until the chat has its own vision model it shows the one used for indexing.
  assert.deepEqual([$('vision-model').value, $('index-vision-model').value], ['llava', 'llava']);
  assert.deepEqual([$('model').closest('.cfg-field').hidden, $('external-model').closest('.cfg-field').hidden, $('credential-panel').hidden], [false, true, true]);

  change('vision-model', 'qwen-vl');
  assert.deepEqual([controller.value.query_vision_model, controller.value.vision_model, controller.value.external_vision_model], ['qwen-vl', 'llava', '']);
  assert.deepEqual([$('vision-model').value, $('index-vision-model').value], ['qwen-vl', 'llava']);
  assert.equal(api.calls.length, 0);
});

test('choosing a cloud provider loads its catalogue and its vision model is stored apart from the local one', async (context) => {
  const {SettingsController, $, change, options, label} = await setup(context);
  const api = fakeApi(), controller = new SettingsController(api, () => {});
  controller.set(server({external_model: 'left-over', external_vision_model: 'left-over-vision', query_vision_model: 'qwen-vl'}));

  change('response-provider', 'groq');
  // Models chosen for another provider do not carry over.
  assert.deepEqual([controller.value.response_provider, controller.value.external_model, controller.value.external_vision_model], ['groq', '', '']);
  assert.deepEqual([$('model').closest('.cfg-field').hidden, $('external-model').closest('.cfg-field').hidden, $('credential-panel').hidden], [true, false, false]);
  assert.deepEqual([$('external-model').disabled, $('external-model').getAttribute('aria-busy'), $('vision-model').disabled], [true, 'true', true]);

  api.to('/api/providers/groq/pricing')[0].resolve({supported: false});
  api.to('/api/providers/groq/models')[0].resolve({models: ['llama-3.3', 'llama-vision'], vision_models: ['llama-vision', 'not-offered'], image_limits: {'llama-vision': 5}});
  await settle();

  assert.deepEqual(options('external-model'), ['', 'llama-3.3', 'llama-vision']);
  // Only a model the catalogue offers can be chosen for images, and only confirmed vision is marked.
  assert.deepEqual(options('vision-model'), ['', 'llama-vision']);
  assert.equal(label('external-model', 'llama-3.3'), 'llama-3.3');
  assert.notEqual(label('external-model', 'llama-vision'), 'llama-vision');
  assert.deepEqual([$('external-model').disabled, $('external-model').getAttribute('aria-busy'), $('vision-model').disabled], [false, 'false', false]);

  change('external-model', 'llama-3.3');
  change('vision-model', 'llama-vision');
  context.mock.timers.tick(PAUSE);
  const saved = api.saves()[0].body;
  assert.deepEqual(
    {response_provider: saved.response_provider, external_model: saved.external_model, external_vision_model: saved.external_vision_model, query_vision_model: saved.query_vision_model, response_model: saved.response_model},
    {response_provider: 'groq', external_model: 'llama-3.3', external_vision_model: 'llama-vision', query_vision_model: 'qwen-vl', response_model: 'gemma3'});
});

test('a catalogue that answers after the provider changed is ignored, whether it arrives or fails', async (context) => {
  const {SettingsController, $, change, options} = await setup(context);
  const api = fakeApi(), controller = new SettingsController(api, () => {});
  controller.set(server({response_provider: 'groq'}));
  assert.equal(api.to('/api/providers/groq/models').length, 1);

  change('response-provider', 'scaleway');
  api.to('/api/providers/scaleway/models')[0].resolve({models: ['mistral-small'], vision_models: []});
  await settle();
  api.to('/api/providers/groq/models')[0].resolve({models: ['llama-3.3'], vision_models: ['llama-3.3']});
  api.to('/api/providers/groq/pricing')[0].reject(new Error('Groq no responde'));
  await settle();

  assert.deepEqual(options('external-model'), ['', 'mistral-small']);
  assert.deepEqual([$('external-model').disabled, $('external-model').getAttribute('aria-busy')], [false, 'false']);

  // The same when the stale request fails: the current provider shows no error for it.
  change('response-provider', 'groq');
  change('response-provider', 'scaleway');
  api.to('/api/providers/scaleway/models')[1].resolve({models: ['mistral-small'], vision_models: []});
  api.to('/api/providers/groq/models')[1].reject(new Error('Groq no responde'));
  await settle();
  assert.deepEqual(options('external-model'), ['', 'mistral-small']);
  assert.equal($('provider-models-state').classList.contains('error'), false);
  assert.equal(controller.value.response_provider, 'scaleway');
});

test('without a stored key no catalogue is requested; saving one sends it once and loads the models', async (context) => {
  const {SettingsController, $, options} = await setup(context);
  const api = fakeApi(), controller = new SettingsController(api, () => {});
  controller.set(server({response_provider: 'groq'}, {credentials: {locked: false, configured: {}, available: {}}}));

  assert.equal(api.calls.length, 0);
  assert.deepEqual([$('external-model').disabled, $('refresh-provider-models').disabled, $('delete-api-key').disabled], [true, true, true]);
  // Nothing typed, nothing sent.
  $('save-api-key').click();
  assert.equal(api.calls.length, 0);

  $('provider-api-key').value = 'gsk_wrong';
  $('save-api-key').click();
  assert.deepEqual(api.calls.map(call => [call.method, call.path, call.body]), [['PUT', '/api/credentials/groq', {api_key: 'gsk_wrong'}]]);
  api.calls[0].reject(new Error('Clave no válida'));
  await settle();
  // A refused key stays in the field and the reason is shown.
  assert.equal($('provider-api-key').value, 'gsk_wrong');
  assert.equal($('settings-sync').textContent, 'Clave no válida');
  assert.equal(api.calls.length, 1);

  $('provider-api-key').value = 'gsk_secret';
  $('save-api-key').click();
  assert.deepEqual(api.calls[1].body, {api_key: 'gsk_secret'});
  api.calls[1].resolve({credentials: {locked: false, configured: {groq: true}, available: {groq: true}}});
  await settle();
  assert.equal($('provider-api-key').value, '');
  assert.equal($('settings-sync').hidden, true);
  api.to('/api/providers/groq/pricing')[0].resolve({supported: false});
  api.to('/api/providers/groq/models')[0].resolve({models: ['llama-3.3'], vision_models: []});
  await settle();
  assert.deepEqual(options('external-model'), ['', 'llama-3.3']);
  assert.deepEqual([$('external-model').disabled, $('delete-api-key').disabled], [false, false]);
  // The key travels only in its own request, never with the settings.
  assert.equal(api.saves().length, 0);
  assert.ok(!JSON.stringify(controller.value).includes('gsk_secret'));
});
