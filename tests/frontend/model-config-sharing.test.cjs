const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {ModelConfigSharingController, endpoint, LOCAL} = require('../../src/swarm/static/model-config-sharing.js');

class Element {
  constructor(tag = 'div') { this.tagName = tag.toUpperCase(); this.value = ''; this.textContent = ''; this.checked = false; this.disabled = false; this.open = false; this.events = new Map(); this.children = []; this.options = []; }
  addEventListener(name, callback) { this.events.set(name, callback); }
  append(...children) { this.children.push(...children); if (this.tagName === 'SELECT') { this.options.push(...children); if (!this.value && children.length) this.value = children[0].value; } }
  replaceChildren(...children) { this.children = [...children]; this.options = this.tagName === 'SELECT' ? [...children] : []; this.textContent = ''; if (this.tagName === 'SELECT') this.value = children[0]?.value || ''; }
  querySelectorAll(selector) { return selector === 'input[type=checkbox]:checked' ? this.children.flatMap(child => child.children || []).filter(child => child.tagName === 'INPUT' && child.checked) : []; }
}
function fixture() {
  const ids = ['settings-dialog','model-config-sharing-section','model-config-publish-enabled','model-config-publish-save','model-config-source','model-config-providers','model-config-include-settings','model-config-import-mode','model-config-import','model-config-sharing-status','model-config-sharing-error'];
  const nodes = Object.fromEntries(ids.map(id => [`#${id}`, new Element(id.includes('source') || id.includes('mode') ? 'select' : id.includes('enabled') || id.includes('settings') ? 'input' : 'div')]));
  nodes['#settings-dialog'].open = true; nodes['#model-config-sharing-section'].open = true; nodes['#model-config-import-mode'].value = 'merge';
  const calls = [], confirms = [], toasts = [];
  const api = async (url, method, body) => {
    calls.push({url, method, body});
    if (url.endsWith('/export')) return {version:1,providers:body.providers,settings:{},models:{alpha:{}},auth:{alpha:{type:'api_key',key:'SECRET'}}};
    if (url.endsWith('/import')) return {imported_providers: body.package.providers, mode: body.mode, settings_imported:false};
    if (url.endsWith('/publish')) return {enabled:body.enabled,providers:[],has_settings:false};
    if (url.includes('/remote-a/')) return {enabled:true,has_settings:true,providers:[{name:'alpha',has_models:true,has_auth:true,is_default:true,model_count:1}]};
    return {enabled:false,providers:[],has_settings:false};
  };
  const originalDocument = global.document;
  global.document = {createElement: tag => new Element(tag)};
  const controller = new ModelConfigSharingController({query: selector => nodes[selector], api,
    currentSwarm: () => 'local', currentGeneration: () => 1,
    sources: () => [{id:'local',name:'Local Swarm'},{id:'remote-a',name:'Remote A'}],
    ownerName: id => id === 'local' ? 'Local Swarm' : 'Remote A',
    confirm: message => { confirms.push(message); return true; }, toast: message => toasts.push(message)});
  return {controller,nodes,calls,confirms,toasts,restore:()=>{global.document=originalDocument;}};
}

test('endpoint targets local or an exact federated backend', () => {
  assert.equal(endpoint(LOCAL), '/api/model-config-sharing');
  assert.equal(endpoint('local'), '/api/federation/local/proxy/api/model-config-sharing');
  assert.equal(endpoint('node/a'), '/api/federation/node%2Fa/proxy/api/model-config-sharing');
});

test('loads redacted providers and imports only checked providers with explicit confirmation', async () => {
  const t = fixture();
  try {
    await t.controller.open();
    assert.equal(t.nodes['#model-config-source'].value, 'remote-a');
    assert.equal(t.nodes['#model-config-providers'].children.length, 1);
    const checkbox = t.nodes['#model-config-providers'].children[0].children[0];
    assert.equal(checkbox.value, 'alpha'); assert.equal(checkbox.checked, true);
    await t.controller.importSelected();
    const exported = t.calls.find(call => call.url.endsWith('/export'));
    const imported = t.calls.find(call => call.url.endsWith('/import'));
    assert.deepEqual(exported.body.providers, ['alpha']);
    assert.equal(imported.body.package.auth.alpha.key, 'SECRET');
    assert.equal(t.confirms.length, 1); assert.match(t.confirms[0], /stored credentials/);
    assert.match(t.toasts[0], /Imported 1/);
  } finally { t.restore(); }
});

test('publication requires a separate warning and uses the selected backend endpoint', async () => {
  const t = fixture();
  try {
    await t.controller.open();
    t.nodes['#model-config-publish-enabled'].checked = true;
    await t.controller.publish();
    const call = t.calls.find(value => value.url.endsWith('/publish'));
    assert.deepEqual(call.body, {enabled:true});
    assert.match(t.confirms[0], /API keys and OAuth credentials/);
  } finally { t.restore(); }
});

test('assets and settings markup are wired before app startup', () => {
  const html = fs.readFileSync(path.join(__dirname, '../../src/swarm/static/index.html'), 'utf8');
  const app = fs.readFileSync(path.join(__dirname, '../../src/swarm/static/app.js'), 'utf8');
  assert.ok(html.indexOf('/static/model-config-sharing.js') < html.indexOf('/static/app.js'));
  assert.match(html, /id="model-config-sharing-section"/);
  assert.match(html, /copies API keys and OAuth credentials/);
  assert.match(app, /new SwarmModelConfigSharing\.ModelConfigSharingController/);
});
