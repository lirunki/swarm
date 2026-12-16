const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');
const { promisify } = require('node:util');

const source = fs.readFileSync(path.join(__dirname, '../../src/swarm/extensions/stored-procedures.js'), 'utf8');
const Type = new Proxy({}, { get: (_target, key) => (...args) => ({ key, args }) });

function load(execFile, env = { SWARM_PYTHON: '/venv/python' }) {
  const module = { exports: {} };
  const context = vm.createContext({ process: { env, cwd: () => '/repo' }, require(name) {
    if (name === 'typebox') return { Type };
    if (name === 'node:child_process') return { execFile };
    return require(name);
  }, module, exports: module.exports });
  vm.runInContext(`(function(require,module,exports){${source}\n})(require,module,exports)`, context);
  let tool;
  module.exports({ registerTool(value) { tool = value; } });
  return tool;
}

test('swarm_procedure lists and runs transferred definitions through CLI', async () => {
  const calls = [];
  const execFile = () => {};
  execFile[promisify.custom] = async (file, args, options) => {
    calls.push({file, args: Array.from(args), options});
    return { stdout: '{"ok":true}\n', stderr: '' };
  };
  const tool = load(execFile);
  assert.equal(tool.name, 'swarm_procedure');
  let result = await tool.execute('one', { action: 'list', backend: 'peer/a', query: 'csv' });
  assert.match(result.content[0].text, /ok/);
  assert.deepEqual(calls[0].args, ['-m','swarm','procedure','list','--backend','peer/a','--query','csv']);
  await tool.execute('two', {
    action: 'run', script: 'inventory.py', backend: 'local', source_backend: 'peer/a',
    mode: 'transfer', timeout_seconds: 45,
    arguments: ['--output', '/tmp/file with spaces', '--hostname', 'microsoft.ghe.com', '--verify-repo', 'bic/lobster'],
  });
  assert.deepEqual(calls[1].args, [
    '-m','swarm','procedure','run','inventory.py','--backend','local','--source-backend','peer/a',
    '--mode','transfer','--timeout','45','--argument=--output','--argument=/tmp/file with spaces',
    '--argument=--hostname','--argument=microsoft.ghe.com','--argument=--verify-repo','--argument=bic/lobster',
  ]);
});
