const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const {RemoteBrowserController, BrowserSettingsController, parseCDPAddress, MAX_QUEUE} =
  require('../../src/swarm/static/remote-browser.js');
const tick = () => new Promise(resolve => setImmediate(resolve));
const wait = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
const A = '11111111-1111-4111-8111-111111111111';
const B = '22222222-2222-4222-8222-222222222222';
const C = '33333333-3333-4333-8333-333333333333';

class Element {
  constructor() {
    this.value = ''; this.textContent = ''; this.disabled = false; this.hidden = false;
    this.checked = false; this.events = new Map(); this.children = []; this.attributes = new Map();
    this.classList = {toggle() {}}; this.dataset = {}; this.clientWidth = 0; this.clientHeight = 0;
    this.parentElement = null;
  }
  addEventListener(name, callback) { this.events.set(name, callback); }
  dispatch(name, event = {}) { return this.events.get(name)?.({preventDefault() {}, stopPropagation() {}, ...event, target: this, currentTarget: this}); }
  appendChild(node) { this.children.push(node); this.firstChild = this.children[0]; }
  removeChild(node) { this.children.splice(this.children.indexOf(node), 1); this.firstChild = this.children[0]; }
  replaceChildren(...nodes) { this.children = nodes; this.firstChild = nodes[0]; }
  setAttribute(name, value) { this.attributes.set(name, value); }
  removeAttribute(name) { this.attributes.delete(name); if (name === 'src') this.src = ''; }
  getBoundingClientRect() { return {left: 10, top: 20, width: 200, height: 100}; }
  setPointerCapture() {} releasePointerCapture() {} focus() { this.focused = true; }
}

const VIEW_IDS = ['panel', 'owner', 'status', 'connect', 'instance-select', 'refresh-tabs', 'back', 'forward',
  'reload', 'copy', 'paste', 'url', 'new', 'interval', 'pause', 'fit', 'tabs', 'screen', 'placeholder'];
const SETTINGS_IDS = ['settings-owner', 'settings-status', 'headless', 'executable-select', 'executable-manual',
  'executable-custom', 'discovery-status', 'instance-name', 'management-list', 'settings-launch',
  'existing-name', 'existing-port', 'existing-add', 'management-refresh'];
function nodes() {
  const result = Object.fromEntries([...VIEW_IDS, ...SETTINGS_IDS].map(id => [`#browser-${id}`, new Element()]));
  const doc = {createElement: () => { const node = new Element(); node.ownerDocument = doc; return node; }};
  Object.values(result).forEach(node => { node.ownerDocument = doc; });
  return result;
}
function managed(id = A, name = 'Main', extra = {}) {
  return {id, name, kind: 'managed', port: null, running: true, can_stop: true,
    state: 'running', executable: '/opt/edge', headless: true, ...extra};
}
function external(id = B, name = 'Existing', extra = {}) {
  return {id, name, kind: 'external', port: 9222, running: true, can_stop: false,
    state: 'running', executable: null, headless: true, ...extra};
}
function registry(revision = 3, browsers = [managed(), external()]) { return {revision, browsers}; }

function viewerFixture(options = {}) {
  const elements = nodes(), calls = [], toasts = [], viewport = new Element();
  viewport.clientWidth = options.viewport?.width || 0; viewport.clientHeight = options.viewport?.height || 0;
  elements['#browser-screen'].parentElement = viewport;
  let source = options.source || 'local', generation = 1, list = options.registry || registry();
  let tabs = [{id: 'page-a', title: '<b>plain</b>', url: 'https://a.test/'}];
  const request = async (url, method = 'GET', body, binary = false) => {
    calls.push([url, method, body, binary]);
    if (options.request) return options.request(url, method, body, binary);
    if (/\/instances$/.test(url)) return structuredClone(list);
    if (/\/tabs$/.test(url)) return {tabs, selected: tabs[0]?.id || null};
    if (/\/screenshot\?/.test(url)) return new Blob(['png'], {type: 'image/png'});
    return {ok: true};
  };
  const controller = new RemoteBrowserController({query: selector => elements[selector] || null, request,
    currentSwarm: () => source, currentGeneration: () => generation,
    ownerName: value => value === 'local' ? 'Local' : `Peer ${value}`, toast: (...args) => toasts.push(args),
    resizeObserverFactory: options.resizeObserverFactory});
  return {controller, elements, viewport, calls, toasts, setRegistry(value) { list = value; }, switchSource(value) {
    source = value; generation += 1; controller.setContext();
  }};
}

async function activateAndConnect(t) {
  assert.equal(await t.controller.activate(), true);
  assert.equal(t.controller.connected, false);
  assert.equal(await t.controller.connect(), true);
}

test('activation lists multiple instances, restores a selection, and never auto-connects', async () => {
  const t = viewerFixture();
  assert.equal(await t.controller.activate(), true);
  assert.deepEqual(t.calls.map(call => call.slice(0, 2)), [['/api/browser/instances', 'GET']]);
  assert.equal(t.controller.browserId, A);
  assert.equal(t.controller.connected, false);
  assert.equal(t.elements['#browser-connect'].textContent, 'Connect');
  assert.deepEqual(t.elements['#browser-instance-select'].children.map(node => node.value), [A, B]);
  assert.match(t.elements['#browser-instance-select'].children[1].textContent, /external 127\.0\.0\.1:9222/);
  assert.equal(t.calls.some(call => call[0].endsWith('/tabs')), false);
  t.controller.deactivate();
});

test('connect revalidates ownership/running and uses instance-scoped viewer HTTP', async () => {
  const t = viewerFixture({source: 'peer/a'}); await activateAndConnect(t);
  assert.deepEqual(t.calls.slice(0, 5).map(call => [call[0], call[1], call[3]]), [
    ['/api/federation/peer%2Fa/proxy/api/browser/instances', 'GET', false],
    ['/api/federation/peer%2Fa/proxy/api/browser/instances', 'GET', false],
    [`/api/federation/peer%2Fa/proxy/api/browser/instances/${A}/tabs`, 'GET', false],
    [`/api/federation/peer%2Fa/proxy/api/browser/instances/${A}/select`, 'POST', false],
    [`/api/federation/peer%2Fa/proxy/api/browser/instances/${A}/screenshot?target_id=page-a`, 'GET', true],
  ]);
  assert.equal(t.elements['#browser-tabs'].children[0].children[0].textContent, '<b>plain</b>');
  assert.equal(t.elements['#browser-tabs'].children[0].children.length, 2, 'page title stays text');
  assert.equal(t.elements['#browser-connect'].textContent, 'Disconnect');
  t.controller.deactivate();
});

test('selector change disconnects before changing ID and never auto-connects', async () => {
  const t = viewerFixture(); await activateAndConnect(t);
  assert.notEqual(t.controller.timer, null); t.calls.length = 0;
  t.elements['#browser-instance-select'].value = B;
  t.elements['#browser-instance-select'].dispatch('change');
  assert.equal(t.controller.browserId, B); assert.equal(t.controller.connected, false);
  assert.equal(t.controller.timer, null); assert.equal(t.controller.tabs.length, 0);
  assert.equal(t.elements['#browser-screen'].src || '', '');
  assert.equal(t.calls.length, 0, 'changing instances performs no implicit connect');
  t.controller.deactivate();
});

test('registry removal disconnects old instance before selecting a running replacement', async () => {
  const t = viewerFixture(); await activateAndConnect(t); t.calls.length = 0;
  t.setRegistry(registry(4, [external()]));
  assert.equal(t.controller.updateInstances(registry(4, [external()])), true);
  assert.equal(t.controller.browserId, B); assert.equal(t.controller.connected, false);
  assert.equal(t.controller.tabs.length, 0); assert.equal(t.controller.queue.length, 0);
  assert.equal(t.controller.displayed, null); assert.equal(t.elements['#browser-screen'].src || '', '');
  t.elements['#browser-screen'].dispatch('pointerdown', {button: 0, pointerId: 7, clientX: 20, clientY: 30});
  t.elements['#browser-screen'].dispatch('pointerup', {button: 0, pointerId: 7, clientX: 20, clientY: 30});
  await tick();
  assert.equal(t.calls.some(call => call[0].includes(`/instances/${A}/click`)), false);
  assert.equal(t.calls.length, 0, 'registry retarget performs no implicit connect or old-instance click');
  assert.equal(await t.controller.connect(), true);
  assert.equal(t.controller.browserId, B); assert.equal(t.controller.connected, true);
  assert.equal(t.calls.some(call => call[0].includes(`/instances/${B}/tabs`)), true);
  t.controller.deactivate();
});

test('stopped or identity-changed selected instance disconnects without changing its ID', async () => {
  const t = viewerFixture(); await activateAndConnect(t);
  t.controller.updateInstances(registry(4, [managed(A, 'Main', {running: false, can_stop: false, state: 'stopped'}), external()]));
  assert.equal(t.controller.browserId, A); assert.equal(t.controller.connected, false);
  t.setRegistry(registry(5)); assert.equal(await t.controller.connect(), true);
  t.controller.updateInstances(registry(6, [external(A, 'Reused'), external()]));
  assert.equal(t.controller.browserId, A); assert.equal(t.controller.connected, false);
  t.controller.deactivate();
});

test('changed host on the selected ID disconnects without retargeting', async () => {
  const first = external(B, 'Remote', {host: '10.0.0.8'});
  const t = viewerFixture({registry: registry(3, [first])}); await activateAndConnect(t); t.calls.length = 0;
  assert.equal(t.controller.updateInstances(registry(4, [external(B, 'Remote', {host: '10.0.0.9'})])), true);
  assert.equal(t.controller.browserId, B); assert.equal(t.controller.connected, false);
  assert.equal(t.controller.tabs.length, 0); assert.equal(t.controller.displayed, null);
  assert.equal(t.calls.length, 0, 'host identity changes never connect or retarget implicitly');
  assert.match(t.elements['#browser-instance-select'].children[0].textContent, /10\.0\.0\.9:9222/);
  t.controller.deactivate();
});

test('lower-revision viewer refresh cannot overwrite a newer registry projection', async () => {
  let release; const pending = new Promise(resolve => { release = resolve; });
  const t = viewerFixture({request: url => url.endsWith('/instances') ? pending : {ok: true}});
  const loading = t.controller.activate(); await tick();
  t.controller.updateInstances(registry(9, [external()]));
  release(registry(3)); await loading;
  assert.equal(t.controller.registry.revision, 9); assert.equal(t.controller.browserId, B);
  t.controller.deactivate();
});

test('deactivate disconnects but keeps selection; reactivation still does not connect', async () => {
  const t = viewerFixture(); await activateAndConnect(t); const id = t.controller.browserId;
  t.controller.deactivate(); assert.equal(t.controller.connected, false); assert.equal(t.controller.browserId, id);
  t.calls.length = 0; await t.controller.activate();
  assert.equal(t.controller.browserId, id); assert.equal(t.controller.connected, false);
  assert.deepEqual(t.calls.map(call => call[0]), ['/api/browser/instances']);
  t.controller.deactivate();
});

test('owner switch clears viewer state and late old-owner list cannot paint', async () => {
  let release; const pending = new Promise(resolve => { release = resolve; });
  const t = viewerFixture({source: 'peer/a', request: url => url.includes('peer%2Fa') ? pending : registry(8, [external()])});
  const loading = t.controller.activate(); await tick(); t.switchSource('peer/b');
  release(registry()); await loading;
  assert.equal(t.controller.source, 'peer/b'); assert.equal(t.controller.registry, null);
  assert.equal(t.controller.browserId, null); assert.equal(t.controller.connected, false);
  assert.equal(t.elements['#browser-instance-select'].children.length, 0);
  t.controller.deactivate();
});

test('queued input is bound to owner, instance, lifecycle, and page target', async () => {
  let release; const blocked = new Promise(resolve => { release = resolve; });
  const t = viewerFixture({request: async (url) => {
    if (url.endsWith('/instances')) return registry();
    if (url.endsWith('/tabs')) return {tabs: [{id: 'page-a', title: 'A', url: 'https://a'}], selected: 'page-a'};
    if (url.includes('/screenshot?')) return new Blob(['png'], {type: 'image/png'});
    if (url.endsWith('/text')) return blocked;
    return {ok: true};
  }});
  await activateAndConnect(t); t.calls.length = 0;
  const send = t.controller.sendText('page-a', 'x'.repeat(4096)); await tick();
  t.elements['#browser-instance-select'].value = B; t.elements['#browser-instance-select'].dispatch('change');
  release({ok: true}); assert.equal(await send, false); await tick();
  const textCalls = t.calls.filter(call => call[0].endsWith('/text'));
  assert.equal(textCalls.length, 1, 'second chunk is dropped');
  assert.match(textCalls[0][0], new RegExp(`/instances/${A}/text$`));
  assert.equal(t.calls.some(call => call[0].includes(`/instances/${B}/text`)), false);
  t.controller.deactivate();
});

test('refresh means registry while disconnected and tabs while connected', async () => {
  const t = viewerFixture(); await t.controller.activate(); t.calls.length = 0;
  await t.controller.refreshConnection(); assert.deepEqual(t.calls.map(call => call[0]), ['/api/browser/instances']);
  await t.controller.connect(); t.calls.length = 0; await t.controller.refreshConnection();
  assert.equal(t.calls[0][0], `/api/browser/instances/${A}/tabs`);
  t.controller.deactivate();
});

test('first selection fits the padded rendering space before its first screenshot', async () => {
  const previous = globalThis.getComputedStyle;
  globalThis.getComputedStyle = () => ({paddingLeft: '11px', paddingRight: '13px', paddingTop: '17px', paddingBottom: '19px'});
  try {
    const t = viewerFixture({viewport: {width: 1024, height: 736}}); await activateAndConnect(t);
    assert.deepEqual(t.calls.slice(2).map(call => [call[0], call[1], call[2], call[3]]), [
      [`/api/browser/instances/${A}/tabs`, 'GET', undefined, false],
      [`/api/browser/instances/${A}/select`, 'POST', {target_id: 'page-a'}, false],
      [`/api/browser/instances/${A}/resize`, 'POST', {target_id: 'page-a', width: 1000, height: 700}, false],
      [`/api/browser/instances/${A}/screenshot?target_id=page-a`, 'GET', undefined, true],
    ]);
    assert.deepEqual(t.controller.measureAvailable(), {width: 1000, height: 700});
    t.controller.deactivate();
  } finally { globalThis.getComputedStyle = previous; }
});

test('fit clamps dimensions, rejects unavailable sizes, and the optional button uses the same queue', async () => {
  const t = viewerFixture({viewport: {width: 100, height: 100}}); await activateAndConnect(t);
  let resize = t.calls.find(call => call[0].endsWith('/resize'));
  assert.deepEqual(resize[2], {target_id: 'page-a', width: 320, height: 240});

  t.viewport.clientWidth = 9000; t.viewport.clientHeight = 9000;
  assert.equal(await t.controller.fitToViewport(true), true);
  resize = t.calls.filter(call => call[0].endsWith('/resize')).at(-1);
  assert.deepEqual(resize[2], {target_id: 'page-a', width: 3840, height: 2160});

  t.viewport.clientWidth = Number.NaN; t.viewport.clientHeight = 600;
  const before = t.calls.length;
  assert.equal(await t.controller.fitToViewport(true), false); assert.equal(t.calls.length, before);
  t.viewport.clientWidth = 800; t.viewport.clientHeight = 600;
  t.elements['#browser-fit'].dispatch('click'); await tick(); await tick();
  resize = t.calls.filter(call => call[0].endsWith('/resize')).at(-1);
  assert.deepEqual(resize[2], {target_id: 'page-a', width: 800, height: 600});
  t.controller.deactivate();
});

test('ResizeObserver fitting is debounced, deduplicated, and captures only after resize', async () => {
  let changed, observed, disconnected = false;
  const t = viewerFixture({viewport: {width: 800, height: 600}, resizeObserverFactory: callback => {
    changed = callback; return {observe(node) { observed = node; }, disconnect() { disconnected = true; }};
  }});
  assert.equal(observed, t.viewport); await activateAndConnect(t); t.calls.length = 0;

  changed(); changed(); changed(); await wait(230); await tick();
  assert.equal(t.calls.length, 0, 'same rendering size does not create a scrollbar resize loop');

  t.viewport.clientWidth = 901; t.viewport.clientHeight = 701;
  changed(); changed(); await wait(230); await tick(); await tick();
  assert.deepEqual(t.calls.map(call => [call[0], call[1], call[2], call[3]]), [
    [`/api/browser/instances/${A}/resize`, 'POST', {target_id: 'page-a', width: 901, height: 701}, false],
    [`/api/browser/instances/${A}/screenshot?target_id=page-a`, 'GET', undefined, true],
  ]);
  t.controller.dispose(); assert.equal(disconnected, true);
});

test('queued fit rechecks owner and instance scope before resize dispatch', async () => {
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  const t = viewerFixture({viewport: {width: 800, height: 600}, request: async url => {
    if (url.endsWith('/instances')) return registry();
    if (url.endsWith('/tabs')) return {tabs: [{id: 'page-a', title: 'A', url: 'https://a'}], selected: 'page-a'};
    if (url.includes('/screenshot?')) return new Blob(['png'], {type: 'image/png'});
    if (url.endsWith('/text')) return blocked;
    return {ok: true};
  }});
  await activateAndConnect(t); t.calls.length = 0;
  const typing = t.controller.sendText('page-a', 'x'); await tick();
  t.viewport.clientWidth = 900;
  const fitting = t.controller.fitToViewport(true); await tick();
  t.switchSource('peer/b'); release({ok: true});
  assert.equal(await fitting, false); assert.equal(await typing, false); await tick();
  assert.equal(t.calls.some(call => call[0].endsWith('/resize')), false);
  t.controller.dispose();
});

test('automatic fit waits for pointer and queue stability and ignores disconnected or stale owners', async () => {
  let changed;
  const t = viewerFixture({viewport: {width: 800, height: 600}, resizeObserverFactory: callback => {
    changed = callback; return {observe() {}, disconnect() {}};
  }});
  await activateAndConnect(t); t.calls.length = 0;
  t.elements['#browser-screen'].dispatch('pointerdown', {button: 0, pointerId: 7, clientX: 20, clientY: 30});
  t.viewport.clientWidth = 900; changed(); await wait(230);
  assert.equal(t.calls.some(call => call[0].endsWith('/resize')), false, 'viewport does not move during a gesture');
  t.elements['#browser-screen'].dispatch('pointerup', {button: 0, pointerId: 7, clientX: 20, clientY: 30});
  await wait(230); await tick(); await tick();
  const actions = t.calls.filter(call => /\/(click|resize)$|\/screenshot\?/.test(call[0])).map(call => call[0]);
  assert.deepEqual(actions, [
    `/api/browser/instances/${A}/click`, `/api/browser/instances/${A}/screenshot?target_id=page-a`,
    `/api/browser/instances/${A}/resize`, `/api/browser/instances/${A}/screenshot?target_id=page-a`,
  ]);

  t.calls.length = 0; t.controller.disconnect(); changed(); await wait(230);
  assert.equal(t.calls.length, 0);
  await t.controller.connect(); t.calls.length = 0; t.switchSource('peer/b'); changed(); await wait(230);
  assert.equal(t.calls.length, 0, 'old-owner observer events cannot dispatch');
  t.controller.dispose();
});

function settingsFixture(options = {}) {
  const elements = nodes(), calls = [], changed = [], toasts = [];
  if (options.noManualExecutable) {
    delete elements['#browser-executable-manual']; delete elements['#browser-executable-custom'];
  }
  let source = options.source || 'local', generation = 1, list = options.registry || registry();
  const discovery = options.discovery || {browsers: [], unavailable: []};
  const request = async (url, method = 'GET', body) => {
    calls.push([url, method, body]);
    if (options.request) return options.request(url, method, body);
    if (url.endsWith('/discovery')) return discovery;
    if (method === 'GET') return structuredClone(list);
    list = {...list, revision: list.revision + 1};
    return {...structuredClone(list), operation: {browser_id: body.id || A}};
  };
  const controller = new BrowserSettingsController({query: selector => elements[selector] || null, request,
    currentSwarm: () => source, currentGeneration: () => generation,
    ownerName: value => value === 'local' ? 'Local' : `Peer ${value}`,
    confirm: options.confirm || (() => true), prompt: options.prompt || ((_message, value) => `${value} renamed`),
    toast: (...args) => toasts.push(args), onChanged: (...args) => changed.push(args)});
  return {controller, elements, calls, changed, toasts, setRegistry(value) { list = value; }, switchSource(value) {
    source = value; generation += 1; controller.setContext();
  }};
}

test('settings load registry then discovery and renders aliases/XSS as plain text', async () => {
  const lexical = '/snap/bin/chromium-link';
  const t = settingsFixture({source: 'peer/a', discovery: {browsers: [
    {name: '<img src=x onerror=alert(1)>', executable: lexical, supported: true},
  ], unavailable: [{name: 'Windows Edge', executable: 'C:\\Edge\\msedge.exe', reason: 'Use native Edge'}]}});
  await t.controller.load();
  assert.deepEqual(t.calls.map(call => call.slice(0, 2)), [
    ['/api/federation/peer%2Fa/proxy/api/browser/instances', 'GET'],
    ['/api/federation/peer%2Fa/proxy/api/browser/discovery', 'GET'],
  ]);
  const options = t.elements['#browser-executable-select'].children;
  assert.equal(options[1].value, lexical); assert.equal(options[1].textContent, `<img src=x onerror=alert(1)> — ${lexical}`);
  assert.equal(options[1].children.length, 0); assert.equal(options[2].disabled, true);
  const rows = t.elements['#browser-management-list'].children;
  assert.equal(rows.length, 2); assert.match(rows[1].children[0].textContent, /Existing — external port 127\.0\.0\.1:9222/);
});

test('WSL discovery sentinels remain selectable and post unchanged without custom path fields', async () => {
  const t = settingsFixture({discovery: {browsers: [
    {name: 'Windows Edge', executable: 'wsl:msedge', supported: true},
  ], unavailable: []}});
  await t.controller.load();
  const option = t.elements['#browser-executable-select'].children[1];
  assert.equal(option.value, 'wsl:msedge'); assert.match(option.textContent, /Windows Edge/);
  t.elements['#browser-executable-select'].value = 'wsl:msedge';
  t.elements['#browser-executable-select'].dispatch('change');
  assert.equal(t.elements['#browser-executable-manual'].value, 'wsl:msedge');
  assert.equal(t.elements['#browser-executable-custom'].hidden, true);
  t.elements['#browser-instance-name'].value = 'WSL Edge'; t.calls.length = 0;
  assert.equal(await t.controller.launch(), true);
  const launch = t.calls.find(call => call[0].endsWith('/launch'));
  assert.deepEqual({...launch[2], request_id: '<uuid>'}, {
    revision: 3, request_id: '<uuid>', name: 'WSL Edge', headless: true, executable: 'wsl:msedge',
  });

  const minimal = settingsFixture({noManualExecutable: true, discovery: {browsers: [
    {name: 'Windows Edge', executable: 'wsl:msedge', supported: true},
  ], unavailable: []}});
  await minimal.controller.load();
  minimal.elements['#browser-executable-select'].value = 'wsl:msedge';
  minimal.elements['#browser-executable-select'].dispatch('change');
  minimal.elements['#browser-instance-name'].value = 'Minimal WSL Edge'; minimal.calls.length = 0;
  assert.equal(await minimal.controller.launch(), true);
  assert.equal(minimal.calls.find(call => call[0].endsWith('/launch'))[2].executable, 'wsl:msedge');
});

test('CDP address parser preserves bare ports and canonicalizes explicit IP hosts', () => {
  assert.deepEqual(parseCDPAddress('9222'), {port: 9222});
  assert.deepEqual(parseCDPAddress('127.0.0.1:9333'), {port: 9333, host: '127.0.0.1'});
  assert.deepEqual(parseCDPAddress('localhost:9333'), {port: 9333, host: '127.0.0.1'});
  assert.deepEqual(parseCDPAddress('[2001:0db8:0:0::1]:9444'), {port: 9444, host: '2001:db8::1'});
  for (const value of ['http://127.0.0.1:9222', 'example.test:9222', 'user@127.0.0.1:9222',
    '127.0.0.1:9222/path', '127.0.0.1:9222?x', '127.0.0.1 :9222', '1.2.3.4:9.5',
    '0', '65536', '09222', '1.2.3.04:9222', '1.2.3.256:9222', '0.0.0.0:9222',
    '224.0.0.1:9222', '[::]:9222', '[ff02::1]:9222', '[fe80::1%25eth0]:9222'])
    assert.equal(parseCDPAddress(value), null, value);
});

test('registry projection brackets canonical IPv6 and rejects URL/XSS or noncanonical hosts', () => {
  const t = viewerFixture();
  assert.equal(t.controller.updateInstances(registry(3, [external(B, 'IPv6', {host: '2001:db8::1'})])), true);
  assert.match(t.elements['#browser-instance-select'].children[0].textContent, /external \[2001:db8::1\]:9222/);
  for (const host of ['https://10.0.0.8', '<img src=x onerror=alert(1)>', '010.0.0.8', 'localhost', '2001:0db8::1']) {
    assert.equal(t.controller.updateInstances(registry(4, [external(B, 'Unsafe', {host})])), false, host);
    assert.equal(t.controller.registry.revision, 3);
  }
  assert.equal(t.elements['#browser-instance-select'].children.some(node => node.textContent.includes('<img')), false);
  t.controller.deactivate();
});

test('launch and add snapshot strict fields and post through owner path', async () => {
  const t = settingsFixture({source: 'peer/a'}); await t.controller.load(); t.calls.length = 0;
  t.elements['#browser-instance-name'].value = ' New managed ';
  t.elements['#browser-headless'].checked = false;
  t.elements['#browser-executable-manual'].value = ' /opt/ms edge ';
  assert.equal(await t.controller.launch(), true);
  const launch = t.calls.find(call => call[0].endsWith('/launch'));
  assert.equal(t.calls[0][0], '/api/federation/peer%2Fa/proxy/api/browser/instances', 'fresh registry is read before mutation');
  assert.deepEqual(Object.keys(launch[2]).sort(), ['executable', 'headless', 'name', 'request_id', 'revision'].sort());
  assert.deepEqual({...launch[2], request_id: '<uuid>'}, {revision: 3, request_id: '<uuid>', name: 'New managed', headless: false, executable: '/opt/ms edge'});
  assert.match(launch[2].request_id, /^[0-9a-f-]{36}$/i);
  t.elements['#browser-existing-name'].value = ' DevTools ';
  t.elements['#browser-existing-port'].value = '9333'; t.calls.length = 0;
  assert.equal(await t.controller.addExisting(), true);
  const add = t.calls.find(call => call[0].endsWith('/add'));
  assert.deepEqual(Object.keys(add[2]).sort(), ['name', 'port', 'request_id', 'revision'].sort());
  assert.equal(add[2].name, 'DevTools'); assert.equal(add[2].port, 9333); assert.equal(add[2].revision, 4);
});

test('explicit IPv4 and IPv6 addresses post canonical host through the owner proxy', async () => {
  const t = settingsFixture({source: 'peer/a'}); await t.controller.load();
  t.elements['#browser-existing-name'].value = ' IPv4 owner '; t.elements['#browser-existing-port'].value = '10.0.0.8:9333';
  t.calls.length = 0; assert.equal(await t.controller.addExisting(), true);
  let add = t.calls.find(call => call[0].endsWith('/add'));
  assert.equal(add[0], '/api/federation/peer%2Fa/proxy/api/browser/instances/add');
  assert.deepEqual({...add[2], request_id: '<uuid>'}, {revision: 3, request_id: '<uuid>', name: 'IPv4 owner', port: 9333, host: '10.0.0.8'});

  t.elements['#browser-existing-name'].value = 'IPv6 owner'; t.elements['#browser-existing-port'].value = '[2001:0db8::1]:9444';
  t.calls.length = 0; assert.equal(await t.controller.addExisting(), true);
  add = t.calls.find(call => call[0].endsWith('/add'));
  assert.deepEqual({...add[2], request_id: '<uuid>'}, {revision: 4, request_id: '<uuid>', name: 'IPv6 owner', port: 9444, host: '2001:db8::1'});

  t.elements['#browser-existing-port'].value = '[::1]@evil.test:9222'; t.calls.length = 0;
  assert.equal(await t.controller.addExisting(), false); assert.equal(t.calls.length, 0);
  assert.match(t.elements['#browser-settings-status'].textContent, /port, IPv4:port, or \[IPv6\]:port/);
});

test('rows unify Remove for all lifecycle states, with managed-only Force remove and no Stop', async () => {
  for (const state of ['running', 'busy', 'pending', 'uncertain', 'stopped']) {
    const confirmations = [];
    const t = settingsFixture({registry: registry(3, [managed(A, 'Main', {state, running: state === 'running', can_stop: false}), external()]),
      confirm: message => { confirmations.push(message); return true; }});
    await t.controller.load(); t.calls.length = 0;
    const rows = t.elements['#browser-management-list'].children;
    assert.deepEqual(rows[0].children.slice(1).map(node => node.textContent), ['Rename', 'Remove', 'Force remove…']);
    assert.deepEqual(rows[1].children.slice(1).map(node => node.textContent), ['Rename', 'Remove']);
    assert.equal(rows[0].children[2].disabled, false, state);
    assert.equal(await t.controller.remove(A), true);
    let post = t.calls.find(call => call[1] === 'POST');
    assert.ok(post[0].endsWith('/remove'));
    assert.deepEqual(Object.keys(post[2]).sort(), ['id', 'request_id', 'revision'].sort()); assert.equal(post[2].id, A);
    assert.match(confirmations[0], /close the browser, then unregister/);
    t.calls.length = 0;
    assert.equal(await t.controller.remove(B), true);
    post = t.calls.find(call => call[1] === 'POST');
    assert.equal(post[2].id, B); assert.equal('force' in post[2], false);
    assert.match(confirmations[1], /only unregister.*will not be closed/);
  }
});

test('force remove requires explicit confirmation, warns of loss, and only posts for managed entries', async () => {
  let accept = false; const confirmations = [];
  const t = settingsFixture({confirm: message => { confirmations.push(message); return accept; }});
  await t.controller.load(); t.calls.length = 0;
  assert.equal(await t.controller.remove(A, true), false); assert.equal(t.calls.length, 0);
  assert.match(confirmations[0], /Only the verified browser process/);
  assert.match(confirmations[0], /Unsaved work will be lost/);
  assert.match(confirmations[0], /profile is preserved/);
  accept = true;
  assert.equal(await t.controller.remove(B, true), false); assert.equal(t.calls.length, 0);
  assert.equal(confirmations.length, 1);
  assert.equal(await t.controller.remove(A, true), true);
  const post = t.calls.find(call => call[1] === 'POST');
  assert.ok(post[0].endsWith('/remove'));
  assert.deepEqual({...post[2], request_id: '<uuid>'}, {revision: 3, request_id: '<uuid>', id: A, force: true});
});

test('compatibility stop delegates to normal remove without a stop POST', async () => {
  const t = settingsFixture(); await t.controller.load(); t.calls.length = 0;
  assert.equal(await t.controller.stop(A), true);
  assert.equal(await t.controller.stop(B), true);
  const posts = t.calls.filter(call => call[1] === 'POST');
  assert.equal(posts.length, 2);
  assert.ok(posts.every(call => call[0].endsWith('/remove') && !('force' in call[2])));
});

test('remove revalidates captured identity and kind even at the same revision', async () => {
  for (const force of [false, true]) for (const browsers of [[], [external(A, 'Reused')]]) {
    let gets = 0;
    const t = settingsFixture({request: async (url, method) => {
      if (url.endsWith('/discovery')) return {browsers: [], unavailable: []};
      assert.notEqual(method, 'POST');
      return ++gets === 1 ? registry(3) : registry(3, browsers);
    }});
    await t.controller.load();
    assert.equal(await t.controller.remove(A, force), false);
    assert.match(t.controller.error, /state changed/);
  }
});

test('unknown remove outcome retains UUID and blocks all retries until refresh restores pending force action', async () => {
  let posts = 0, postedId;
  const t = settingsFixture({request: async (url, method, body) => {
    if (url.endsWith('/discovery')) return {browsers: [], unavailable: []};
    if (method === 'POST') { posts++; postedId = body.request_id; throw Error('transport lost'); }
    return registry(3, [managed(A, 'Main', {state: 'pending', running: false, can_stop: false})]);
  }});
  await t.controller.load();
  assert.equal(await t.controller.remove(A), false); assert.equal(posts, 1);
  assert.match(t.controller.error, new RegExp(postedId));
  assert.ok(t.elements['#browser-management-list'].children[0].children.slice(1).every(node => node.disabled));
  assert.equal(await t.controller.remove(A), false);
  assert.equal(await t.controller.remove(A, true), false); assert.equal(posts, 1);
  await t.controller.load(false);
  assert.equal(t.controller.uncertain, true);
  await t.controller.load(true);
  assert.equal(t.controller.uncertain, false);
  const buttons = t.elements['#browser-management-list'].children[0].children.slice(1);
  assert.equal(buttons.find(node => node.textContent === 'Remove').disabled, false);
  assert.equal(buttons.find(node => node.textContent === 'Force remove…').disabled, false);
  assert.equal(posts, 1, 'refresh never retries the POST');
});

test('revision conflict refreshes projection and requires operator review without POST', async () => {
  let gets = 0;
  const t = settingsFixture({request: async (url, method) => {
    if (url.endsWith('/discovery')) return {browsers: [], unavailable: []};
    if (method === 'POST') throw Error('must not post');
    gets += 1; return gets === 1 ? registry(3) : registry(4, [managed(A, 'Changed')]);
  }});
  await t.controller.load(); t.elements['#browser-instance-name'].value = 'new'; t.calls.length = 0;
  assert.equal(await t.controller.launch(), false);
  assert.equal(t.calls.filter(call => call[1] === 'POST').length, 0);
  assert.equal(t.controller.registry.revision, 4);
  assert.match(t.elements['#browser-settings-status'].textContent, /changed.*review/i);
});

test('lost lifecycle POST locks mutations with its UUID until a successful explicit refresh', async () => {
  let posts = 0;
  const t = settingsFixture({request: async (url, method) => {
    if (url.endsWith('/discovery')) return {browsers: [], unavailable: []};
    if (method === 'POST') { posts += 1; throw Error('transport lost'); }
    return registry(3);
  }});
  await t.controller.load(); t.elements['#browser-instance-name'].value = 'new';
  assert.equal(await t.controller.launch(), false); assert.equal(posts, 1); assert.equal(t.controller.uncertain, true);
  assert.match(t.elements['#browser-settings-status'].textContent, /Request ID [0-9a-f-]{36}/i);
  assert.equal(await t.controller.launch(), false); assert.equal(posts, 1, 'uncertain action is never retried');
  await t.controller.load(true); assert.equal(t.controller.uncertain, false);
});

test('uncertain 409 preserves the posted request ID and blocks another POST until refresh', async () => {
  let posts = 0, postedId;
  const t = settingsFixture({request: async (url, method, body) => {
    if (url.endsWith('/discovery')) return {browsers: [], unavailable: []};
    if (method === 'POST') {
      posts += 1; postedId = body.request_id;
      throw Object.assign(Error(`Browser outcome uncertain. Request ID: ${body.request_id}`), {status: 409});
    }
    return registry(3);
  }});
  await t.controller.load(); t.elements['#browser-instance-name'].value = 'new';
  assert.equal(await t.controller.launch(), false); assert.equal(posts, 1); assert.equal(t.controller.uncertain, true);
  assert.match(postedId, /^[0-9a-f-]{36}$/i);
  assert.match(t.elements['#browser-settings-status'].textContent, new RegExp(postedId));
  assert.equal(await t.controller.launch(), false); assert.equal(posts, 1);
  await t.controller.load(true); assert.equal(t.controller.uncertain, false);
});

test('mutation acknowledgement accepts a valid projection advanced by an unrelated revision', async () => {
  const t = settingsFixture({request: async (url, method, body) => {
    if (url.endsWith('/discovery')) return {browsers: [], unavailable: []};
    if (method === 'GET') return registry(3);
    return {...registry(5, [managed(), external(), managed(C, 'New')]), operation: {browser_id: C}, request_id: body.request_id};
  }});
  await t.controller.load(); t.elements['#browser-instance-name'].value = 'New';
  assert.equal(await t.controller.launch(), true);
  assert.equal(t.controller.registry.revision, 5); assert.deepEqual(t.controller.operationIds, [C]);
  assert.equal(t.changed.length, 1);
});

test('slow lower-revision settings GET cannot overwrite a newer projection', async () => {
  let release, gets = 0;
  const pending = new Promise(resolve => { release = resolve; });
  const t = settingsFixture({request: async (url) => {
    if (url.endsWith('/discovery')) return {browsers: [], unavailable: []};
    gets += 1; return gets === 1 ? registry(3) : pending;
  }});
  await t.controller.load();
  const loading = t.controller.load(false); await tick();
  t.controller.setContext(registry(8, [external()]));
  release(registry(4, [managed(A, 'Stale')])); await loading;
  assert.equal(t.controller.registry.revision, 8);
  assert.deepEqual(t.controller.registry.browsers.map(item => item.id), [B]);
});

test('owner context change clears busy state and stale completion has no effect', async () => {
  let release; const pending = new Promise(resolve => { release = resolve; });
  let source = 'local';
  const t = settingsFixture({request: async (url, method, body) => {
    if (url.endsWith('/discovery')) return {browsers: [], unavailable: []};
    if (method === 'POST') return pending;
    return source === 'local' ? registry(1) : registry(9, [external()]);
  }});
  await t.controller.load(); t.elements['#browser-instance-name'].value = 'new';
  const saving = t.controller.launch(); await tick(); await tick(); assert.equal(t.controller.saving, true);
  source = 'peer/b'; t.switchSource('peer/b');
  assert.equal(t.controller.saving, false); assert.equal(t.controller.loading, false); assert.equal(t.controller.registry, null);
  release({...registry(2), operation: {browser_id: A}}); await saving;
  assert.equal(t.controller.source, 'peer/b'); assert.equal(t.controller.registry, null); assert.equal(t.changed.length, 0);
});

test('rename uses captured ID/name and list labels containing quotes stay text-only', async () => {
  const nasty = managed(A, `O'Reilly <script>alert(1)</script>`);
  const t = settingsFixture({registry: registry(3, [nasty]), prompt: () => `"safe" renamed`}); await t.controller.load();
  const label = t.elements['#browser-management-list'].children[0].children[0];
  assert.equal(label.textContent, `${nasty.name} — managed — running`); assert.equal(label.children.length, 0);
  t.calls.length = 0; assert.equal(await t.controller.rename(A), true);
  const post = t.calls.find(call => call[0].endsWith('/rename'));
  assert.equal(post[2].id, A); assert.equal(post[2].name, `"safe" renamed`);
});

test('source keeps EdgeMCP screenshot core and forbids old lifecycle/protocol controls', () => {
  const source = fs.readFileSync(path.join(__dirname, '../../src/swarm/static/remote-browser.js'), 'utf8');
  assert.match(source, /c09dc257886305539ea90bc454ceda63b9b150a6/);
  assert.match(source, /createObjectURL\?\.\(blob\)/);
  assert.doesNotMatch(source, /WebSocket|createSocket|frame_id|MAX_FRAME|stream extension/i);
  assert.doesNotMatch(source, /\.innerHTML\s*=|document\.write|<iframe|evaluate\s*\(/i);
  assert.doesNotMatch(source, /#browser-enabled|toggleLaunch|saveSettings/);
  assert.equal(MAX_QUEUE, 32);
});


test('confirmed pre-launch failure is not mislabeled uncertain just because it has a request ID', async () => {
  const t=settingsFixture({request:async(url,method,body)=>{
    if(url.endsWith('/discovery'))return {browsers:[],unavailable:[]};
    if(method==='POST')throw Object.assign(Error(`No available port. Request ID: ${body.request_id}`),{status:409,definite:true,uncertain:false});
    return registry(3);
  }});
  await t.controller.load();t.elements['#browser-instance-name'].value='new';
  assert.equal(await t.controller.launch(),false);
  assert.equal(t.controller.uncertain,false);
  assert.doesNotMatch(t.elements['#browser-settings-status'].textContent,/Outcome uncertain/);
});
