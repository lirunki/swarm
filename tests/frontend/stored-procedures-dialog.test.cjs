const test = require('node:test');
const assert = require('node:assert/strict');

class Element {
  constructor() {
    this.textContent = ''; this.disabled = false; this.checked = false; this.hidden = false;
    this.open = false; this.value = ''; this.events = new Map(); this.children = [];
  }
  addEventListener(name, callback) { this.events.set(name, callback); }
  querySelector() { return this.error || (this.error = new Element()); }
  replaceChildren(...children) { this.children = children; this.textContent = ''; }
  append(child) { this.children.push(child); }
}

function fixture({local = true} = {}) {
  const ids = ['stored-procedures-dialog', 'stored-procedure-dialog', 'stored-procedures-search',
    'stored-procedures-list', 'stored-procedures-button', 'stored-procedure-title',
    'stored-procedure-summary', 'stored-procedure-doc', 'stored-procedure-source',
    'stored-procedures-serving', 'stored-procedures-remote-enabled',
    'stored-procedures-serving-status'];
  const nodes = Object.fromEntries(ids.map(id => [id, new Element()]));
  const calls = [];
  const api = async (path, method, body) => {
    calls.push({path, method, body});
    if (path === '/api/stored-procedures/remote-serving') {
      return {enabled: method === 'POST' ? body.enabled : false, relay_connected: false, error: null};
    }
    if (path.startsWith('/api/stored-procedures?')) return {procedures: []};
    throw new Error(`unexpected ${path}`);
  };
  const oldDocument = global.document;
  global.document = {
    getElementById: id => nodes[id],
    createElement: () => new Element(),
  };
  delete require.cache[require.resolve('../../src/swarm/static/stored-procedures.js')];
  require('../../src/swarm/static/stored-procedures.js');
  const controller = new global.SwarmStoredProcedures({
    api, context: () => 1, isLocal: () => local,
    showDialog: selector => { nodes[selector.slice(1)].open = true; },
  });
  return {controller, nodes, calls, restore: () => {
    delete global.SwarmStoredProcedures; global.document = oldDocument;
  }};
}

const tick = () => new Promise(resolve => setImmediate(resolve));

test('local stored procedures dialog loads and changes remote serving', async () => {
  const t = fixture();
  try {
    t.nodes['stored-procedures-button'].events.get('click')(); await tick();
    assert.equal(t.nodes['stored-procedures-serving'].hidden, false);
    assert.equal(t.nodes['stored-procedures-remote-enabled'].checked, false);
    assert.equal(t.nodes['stored-procedures-serving-status'].textContent, 'Remote procedure execution is disabled.');
    t.nodes['stored-procedures-remote-enabled'].checked = true;
    await t.nodes['stored-procedures-remote-enabled'].events.get('change')(); await tick();
    assert.deepEqual(t.calls.find(call => call.method === 'POST'), {
      path: '/api/stored-procedures/remote-serving', method: 'POST', body: {enabled: true},
    });
    assert.match(t.nodes['stored-procedures-serving-status'].textContent, /enabled/);
  } finally { t.restore(); }
});

test('remote selected Swarm hides the local serving policy control', async () => {
  const t = fixture({local: false});
  try {
    t.nodes['stored-procedures-button'].events.get('click')(); await tick();
    assert.equal(t.nodes['stored-procedures-serving'].hidden, true);
    assert.equal(t.calls.filter(call => call.path === '/api/stored-procedures/remote-serving').length, 0);
  } finally { t.restore(); }
});
