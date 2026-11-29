'use strict';
// Behavioural regression tests for Release Control version and action state.
// Run via tests/unit/test_deploy_control_js.py or directly with node on this file.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SCRIPT_PATH = path.resolve(
  __dirname, '..', '..', 'src', 'stingray', 'api', 'static', 'js', 'deploy.js',
);
const GH_LATEST = 'https://api.github.com/repos/pain459/project_stingray/releases/latest';

function response(status, body) {
  return {
    status: status,
    ok: status >= 200 && status < 300,
    json: async function () { return body; },
  };
}

function element() {
  return {
    textContent: '',
    hidden: false,
    disabled: false,
    listeners: {},
    addEventListener: function (type, fn) { this.listeners[type] = fn; },
  };
}

function harness(options) {
  const opts = options || {};
  const elements = {};
  ['deployStatus', 'deployRunning', 'deployCheck', 'deployLatest', 'deployForce', 'deployUpdate']
    .forEach(function (id) { elements[id] = element(); });

  const env = {
    statusQueue: (opts.statusResponses || []).slice(),
    githubQueue: (opts.githubResponses || []).slice(),
    postQueue: (opts.postResponses || []).slice(),
    calls: [],
    tick: null,
  };
  let subscriber = null;

  const fetchImpl = async function (url, init) {
    env.calls.push({ url: url, options: init });
    if (url === GH_LATEST) {
      const next = env.githubQueue.shift();
      return next || response(200, { tag_name: 'v0.2.18', published_at: '2026-11-29T00:00:00Z' });
    }
    if (url === '/api/deploy/status') {
      const next = env.statusQueue.shift();
      return next || response(200, { configured: true, state: 'idle' });
    }
    const next = env.postQueue.shift();
    return next || response(202, { action: 'poll' });
  };

  const sandbox = {
    Date: Date,
    console: console,
    fetch: fetchImpl,
    setInterval: function (fn) { env.tick = fn; return 1; },
    clearInterval: function () { env.tick = null; },
    document: {
      readyState: 'complete',
      getElementById: function (id) { return elements[id] || null; },
      addEventListener: function () {},
    },
    window: {
      DP: {
        state: { latest: opts.snapshot || null },
        subscribe: function (fn) { subscriber = fn; },
      },
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(SCRIPT_PATH, 'utf8'), sandbox, { filename: SCRIPT_PATH });

  return {
    elements: elements,
    env: env,
    flush: async function () {
      for (let i = 0; i < 24; i += 1) await Promise.resolve();
    },
    click: function (id) {
      const fn = elements[id].listeners.click;
      assert.ok(fn, 'missing click handler for ' + id);
      fn();
    },
    publish: function (snapshot) {
      assert.ok(subscriber, 'missing DP subscriber');
      subscriber({ latest: snapshot });
    },
  };
}

async function staleWebDeployShowsFreshRunningVersionAndHidesActions() {
  const ui = harness({
    statusResponses: [response(200, {
      configured: true,
      state: 'success',
      version: '0.2.16',
      running_version: '0.2.18',
      finished_at: '2026-11-28T09:24:22+05:30',
    })],
    githubResponses: [response(200, {
      tag_name: 'v0.2.18',
      published_at: '2026-11-29T00:00:00Z',
    })],
  });
  await ui.flush();

  assert.equal(ui.elements.deployRunning.textContent, 'Running version: v0.2.18');
  assert.match(ui.elements.deployStatus.textContent, /^Last web deploy: success v0.2.16/);
  assert.match(ui.elements.deployUpdate.textContent, /Latest on GitHub: v0.2.18/);
  assert.match(ui.elements.deployUpdate.textContent, /already running/);
  assert.equal(ui.elements.deployLatest.hidden, true);
  assert.equal(ui.elements.deployForce.hidden, true);
  assert.equal(ui.elements.deployCheck.hidden, false);
}

async function newerReleaseKeepsDeployActions() {
  const ui = harness({
    statusResponses: [response(200, { configured: true, state: 'idle', running_version: '0.2.18' })],
    githubResponses: [response(200, { tag_name: 'v0.2.19', published_at: '2026-11-29T12:00:00Z' })],
  });
  await ui.flush();

  assert.equal(ui.elements.deployRunning.textContent, 'Running version: v0.2.18');
  assert.match(ui.elements.deployUpdate.textContent, /Latest on GitHub: v0.2.19/);
  assert.doesNotMatch(ui.elements.deployUpdate.textContent, /already running/);
  assert.equal(ui.elements.deployLatest.hidden, false);
  assert.equal(ui.elements.deployForce.hidden, false);
}

async function snapshotSystemVersionIsUsedWhenStatusPayloadIsOld() {
  const ui = harness({
    snapshot: {
      system: { version: '0.2.18' },
      deploy: { configured: true, state: 'success', version: '0.2.16', finished_at: '2026-11-28T09:24:22+05:30' },
    },
    githubResponses: [response(200, { tag_name: 'v0.2.18' })],
  });
  await ui.flush();

  assert.equal(ui.elements.deployRunning.textContent, 'Running version: v0.2.18');
  assert.equal(ui.elements.deployLatest.hidden, true);
  assert.equal(ui.env.calls.filter(function (call) { return call.url === '/api/deploy/status'; }).length, 0);
}

async function successfulDeployRefreshesLatestAndHidesActions() {
  const ui = harness({
    statusResponses: [
      response(200, { configured: true, state: 'idle', running_version: '0.2.18' }),
      response(200, {
        configured: true,
        state: 'success',
        action: 'poll',
        version: '0.2.19',
        running_version: '0.2.19',
        message: 'Deployment completed',
        started_epoch: Math.floor(Date.now() / 1000),
        finished_at: new Date().toISOString(),
      }),
    ],
    githubResponses: [
      response(200, { tag_name: 'v0.2.19', published_at: '2026-11-29T12:00:00Z' }),
      response(200, { tag_name: 'v0.2.19', published_at: '2026-11-29T12:00:00Z' }),
    ],
    postQueue: [response(202, { action: 'poll' })],
  });
  await ui.flush();
  assert.equal(ui.elements.deployLatest.hidden, false);

  ui.click('deployLatest');
  await ui.flush();
  assert.ok(ui.env.tick, 'poll timer must be armed after a 202');
  ui.env.tick();
  await ui.flush();

  assert.equal(ui.elements.deployRunning.textContent, 'Running version: v0.2.19');
  assert.match(ui.elements.deployStatus.textContent, /^Deployed 0.2.19/);
  assert.equal(ui.elements.deployLatest.hidden, true);
  assert.equal(ui.elements.deployForce.hidden, true);
  assert.equal(ui.env.tick, null);
}

async function githubFailureKeepsDeployActions() {
  const ui = harness({
    statusResponses: [response(200, { configured: true, state: 'idle', running_version: '0.2.18' })],
    githubResponses: [response(500, {})],
  });
  await ui.flush();

  assert.equal(ui.elements.deployRunning.textContent, 'Running version: v0.2.18');
  assert.match(ui.elements.deployUpdate.textContent, /Update check unavailable/);
  assert.doesNotMatch(ui.elements.deployUpdate.textContent, /already running/);
  assert.equal(ui.elements.deployLatest.hidden, false);
  assert.equal(ui.elements.deployForce.hidden, false);
}

(async function main() {
  await staleWebDeployShowsFreshRunningVersionAndHidesActions();
  await newerReleaseKeepsDeployActions();
  await snapshotSystemVersionIsUsedWhenStatusPayloadIsOld();
  await successfulDeployRefreshesLatestAndHidesActions();
  await githubFailureKeepsDeployActions();
  console.log('deploy.js release-control regression tests passed');
})().catch(function (err) {
  console.error(err);
  process.exitCode = 1;
});
