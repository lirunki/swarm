const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '../..');
const app = fs.readFileSync(path.join(root, 'src/swarm/static/app.js'), 'utf8');
const html = fs.readFileSync(path.join(root, 'src/swarm/static/index.html'), 'utf8');
const css = fs.readFileSync(path.join(root, 'src/swarm/static/app.css'), 'utf8');

function renderer() {
  const target = {
    hidden: true, textContent: '', className: '', title: '',
    removeAttribute(name) { if (name === 'title') this.title = ''; },
  };
  const context = vm.createContext({target});
  const start = app.indexOf('function renderBackgroundActivity(');
  const end = app.indexOf('\nfunction render()', start);
  vm.runInContext(`const $ = () => target;\n${app.slice(start, end)}`, context);
  return {target, render: activities => context.renderBackgroundActivity(activities, target)};
}

test('background activity sits directly above the footer as a single safe line', () => {
  assert.match(html, /id="background-activity"[^>]*><\/div>\s*<footer class="page-footer"/);
  assert.match(html, /id="background-activity"[^>]*role="status"[^>]*aria-live="polite"[^>]*hidden/);
  assert.match(css, /#background-activity\{[^}]*overflow:hidden[^}]*text-overflow:ellipsis[^}]*white-space:nowrap/);
});

test('newest background activity renders as text and exposes failure detail in its title', () => {
  const t = renderer();
  t.render([
    {message: 'Older activity', updated_at: '2026-01-01T00:00:00Z'},
    {message: '<b>Migration failed</b>', error: 'Destination unavailable', status: 'failed', updated_at: '2026-01-02T00:00:00Z'},
  ]);
  assert.equal(t.target.hidden, false);
  assert.equal(t.target.textContent, '<b>Migration failed</b>');
  assert.equal(t.target.className, 'background-activity failed');
  assert.equal(t.target.title, 'Destination unavailable');
});

test('activity renderer tolerates absent and partially shaped state', () => {
  const t = renderer();
  assert.doesNotThrow(() => t.render(null));
  assert.equal(t.target.hidden, true);
  t.render([{label: 'First'}, null, {activity: 'Newest'}]);
  assert.equal(t.target.textContent, 'Newest');
  assert.equal(t.target.className, 'background-activity');
  assert.equal(t.target.title, 'Newest');
});
