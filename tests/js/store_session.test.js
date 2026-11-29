'use strict';
// Behavioural regression tests for the dashboard session gate.
// Run via tests/unit/test_store_session_js.py or directly with `node <file>`.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STORE_PATH = path.resolve(
  __dirname, '..', '..', 'src', 'stingray', 'api', 'static', 'js', 'store.js',
);

function response(status, body, headers) {
  const lowerHeaders = {};
  Object.keys(headers || {}).forEach(function (key) {
    lowerHeaders[key.toLowerCase()] = headers[key];
  });
  return {
    status: status,
    ok: status >= 200 && status < 300,
    headers: { get: function (name) { return lowerHeaders[String(name).toLowerCase()] || null; } },
    json: async function () { return body; },
  };
}

function harness(options) {
  const opts = options || {};
  const env = {
    now: Date.UTC(2026, 10, 29, 12, 0, 0),
    calls: { session: [], datapoints: [] },
    notice: { text: '', hidden: true },
    tick: null,
  };
  const sessionQueue = (opts.sessionResponses || []).slice();
  const datapointsQueue = (opts.datapointsResponses || []).slice();
  const noticeEl = {
    get textContent() { return env.notice.text; },
    set textContent(value) { env.notice.text = value; },
    hidden: true,
  };

  const fetchImpl = async function (url, init) {
    if (url === '/api/session') {
      const payload = JSON.parse(String((init && init.body) || '{}'));
      env.calls.session.push({ body: payload, options: init });
      const next = sessionQueue.shift();
      if (next && next.error) throw next.error;
      return next && next.response ? next.response : response(409, { error: 'session_busy' });
    }
    env.calls.datapoints.push({ url: url, options: init });
    const next = datapointsQueue.shift();
    return next || response(200, { revision: 1, datapoints: [] }, { ETag: '"v1"' });
  };

  const FakeDate = class extends Date {
    static now() { return env.now; }
  };
  const sandbox = {
    Date: FakeDate,
    fetch: fetchImpl,
    setInterval: function (fn) { env.tick = fn; return 1; },
    console: console,
    document: {
      hidden: false,
      getElementById: function (id) { return id === 'sessionNotice' ? noticeEl : null; },
      addEventListener: function () {},
    },
    window: {
      crypto: { randomUUID: function () { return 'client-1'; } },
      localStorage: { getItem: function () { return null; }, setItem: function () {} },
      addEventListener: function () {},
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(STORE_PATH, 'utf8'), sandbox, { filename: STORE_PATH });
  sandbox.window.DP.start();
  return {
    env: env,
    DP: sandbox.window.DP,
    flush: async function () {
      for (let i = 0; i < 16; i += 1) await Promise.resolve();
    },
  };
}

async function historyWaitsForBusySession() {
  const harnessState = harness({
    sessionResponses: [
      { response: response(409, { error: 'session_busy', retry_after_seconds: 30 }) },
      { response: response(200, { token: 'tok-1', expires_in_seconds: 900 }) },
    ],
    datapointsResponses: [response(200, { samples: [[1, 2]], next_cursor: 1 })],
  });

  // The page loads history before acquire resolves; no tokenless request may escape.
  const pending = harnessState.DP.history('pm2_5_ug_m3', 1);
  assert.equal(harnessState.env.calls.datapoints.length, 0);
  await harnessState.flush();
  assert.equal(harnessState.DP.state.sessionState, 'busy');
  assert.match(harnessState.env.notice.text, /Another browser is viewing the dashboard/);
  assert.equal(harnessState.env.calls.datapoints.length, 0);

  // A busy session retries from tick(), then releases the queued history call.
  harnessState.env.now += 30000;
  harnessState.env.tick();
  await harnessState.flush();
  const entry = await pending;
  assert.equal(harnessState.DP.state.sessionState, 'active');
  assert.equal(harnessState.env.notice.text, '');
  const historyCall = harnessState.env.calls.datapoints.find(function (call) {
    return call.url.indexOf('mode=history') !== -1;
  });
  assert.ok(historyCall, 'queued history must be issued after acquire');
  assert.equal(historyCall.options.headers['X-Stingray-Session'], 'tok-1');
  assert.equal(entry.samples.length, 1);
}

async function tokenlessLatest401DoesNotExpire() {
  const harnessState = harness({
    sessionResponses: [{ response: response(200, { session_disabled: true }) }],
    datapointsResponses: [response(401, { error: 'session_required' })],
  });
  await harnessState.flush();
  assert.equal(harnessState.DP.state.sessionState, 'open');
  await harnessState.DP.refresh();
  assert.equal(harnessState.DP.state.sessionState, 'open');
  assert.equal(harnessState.env.notice.text, '');
}

async function tokenlessHistory401DoesNotExpire() {
  const harnessState = harness({
    sessionResponses: [{ response: response(200, { session_disabled: true }) }],
    datapointsResponses: [response(401, { error: 'session_required' })],
  });
  await harnessState.flush();
  await assert.rejects(harnessState.DP.history('voc_index', 1), /Waiting for viewer session/);
  assert.equal(harnessState.DP.state.sessionState, 'open');
  assert.equal(harnessState.env.notice.text, '');
}

async function rejectedTokenExpires() {
  const harnessState = harness({
    sessionResponses: [{ response: response(200, { token: 'tok-2', expires_in_seconds: 900 }) }],
    datapointsResponses: [response(401, { error: 'session_expired' })],
  });
  await harnessState.flush();
  assert.equal(harnessState.DP.state.sessionState, 'active');
  await harnessState.DP.refresh();
  assert.equal(harnessState.DP.state.sessionState, 'expired');
  assert.match(harnessState.env.notice.text, /Session expired after 15 minutes/);
}

(async function main() {
  await historyWaitsForBusySession();
  await tokenlessLatest401DoesNotExpire();
  await tokenlessHistory401DoesNotExpire();
  await rejectedTokenExpires();
  console.log('store.js session regression tests passed');
})().catch(function (err) {
  console.error(err);
  process.exitCode = 1;
});
