const test = require('node:test');
const assert = require('node:assert/strict');

const extension = require('../../src/swarm/extensions/observational-memory-squares.js');

test('observational-memory info notifications become passive transcript entries', () => {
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
