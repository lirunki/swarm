const test = require('node:test');
const assert = require('node:assert/strict');
const Module = require('node:module');
const path = require('node:path');

const extensionPath = path.resolve(__dirname, '../../src/swarm/extensions/observational-memory-squares.js');

function load(publish = () => false) {
  const source = require('node:fs').readFileSync(extensionPath, 'utf8');
  const loaded = new Module(extensionPath);
  loaded.filename = extensionPath;
  loaded.paths = Module._nodeModulePaths(path.dirname(extensionPath));
  loaded.require = name => name === './passive-square-bus.js' ? {publishPassiveSquare: publish} : require(name);
  loaded._compile(source, extensionPath);
  return loaded.exports;
}

test('observational-memory info notifications become passive transcript entries', () => {
  const extension = load();
  const handlers = new Map(), entries = [], notifications = [];
  const pi = {
    on(name, handler) { handlers.set(name, handler); },
    appendEntry(customType, data) { entries.push({customType, data}); },
  };
  extension(pi);
  const ctx = {ui: {notify(message, type) { notifications.push([message, type]); }}};
  handlers.get('session_start')({}, ctx);

  ctx.ui.notify('Observational memory: observer running on ~12,000-token chunk', 'info');
  assert.deepEqual(entries, [{
    customType: 'swarm.observational-memory.notification',
    data: {text: 'Observational memory: observer running on ~12,000-token chunk'},
  }]);
  assert.deepEqual(notifications, []);

  ctx.ui.notify('Observational memory: observer failed', 'warning');
  ctx.ui.notify('Ordinary status', 'info');
  assert.deepEqual(notifications, [
    ['Observational memory: observer failed', 'warning'],
    ['Ordinary status', 'info'],
  ]);
});

test('re-wraps a replaced UI notification surface on later lifecycle events', () => {
  const published = [];
  const extension = load(message => { published.push(message); return true; });
  const handlers = new Map(), entries = [], notifications = [];
  const pi = {
    on(name, handler) { handlers.set(name, handler); },
    appendEntry(customType, data) { entries.push({customType, data}); },
  };
  extension(pi);
  const ctx = {ui: {notify(message, type) { notifications.push([message, type]); }}};
  handlers.get('session_start')({}, ctx);

  ctx.ui.notify = function replacement(message, type) { notifications.push([message, type]); };
  handlers.get('tool_execution_start')({}, ctx);
  ctx.ui.notify('Observational memory: 5 observations recorded', 'info');

  assert.deepEqual(published, [{
    label: '5 observations recorded',
    text: 'Observational memory: 5 observations recorded',
  }]);
  assert.deepEqual(entries, []);
  assert.deepEqual(notifications, []);
});

test('observational-memory info joins an active compact strip instead of appending a row', () => {
  const published = [];
  const extension = load(message => { published.push(message); return true; });
  const handlers = new Map(), entries = [], notifications = [];
  const pi = {
    on(name, handler) { handlers.set(name, handler); },
    appendEntry(customType, data) { entries.push({customType, data}); },
  };
  extension(pi);
  const ctx = {ui: {notify(message, type) { notifications.push([message, type]); }}};
  handlers.get('session_start')({}, ctx);

  ctx.ui.notify('Observational memory: observer running on chunk', 'info');
  assert.deepEqual(published, [{
    label: 'observer running on chunk',
    text: 'Observational memory: observer running on chunk',
  }]);
  assert.deepEqual(entries, []);
  assert.deepEqual(notifications, []);
});
