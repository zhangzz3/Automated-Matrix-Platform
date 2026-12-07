const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../..');
const source = fs.readFileSync(path.join(root, 'desktop-electron/src/main/index.js'), 'utf8');
const methodNames = [
  'getConfiguredBackendPort', 'resolveBackendPort', 'normalizeBackendUrl',
  'getBackendBaseUrl', 'getBackendPort', 'getBackendApiBaseUrl',
  'getConfiguredPlaywrightWorkerPort', 'getPlaywrightWorkerPort',
  'syncManagedServicePortsFromStatus', 'getSupervisorStatus', 'resolveManagedPort',
  'prepareManagedServicePorts', 'waitForSupervisorServices', 'refreshFrontendBackendUrl', 'restartExternalBackend',
  'scheduleAppRestart',
];
const methods = methodNames.map(name => {
  const match = new RegExp(`^  (?:async )?${name}\\(`, 'm').exec(source);
  assert(match, `missing ${name}`);
  const tail = source.slice(match.index + match[0].length);
  const next = /\n  (?:async )?[A-Za-z_$][\w$]*\(/.exec(tail);
  assert(next, `missing boundary for ${name}`);
  return source.slice(match.index, match.index + match[0].length + next.index);
});
const env = {};
let restartSpawn;
const context = {
  process: { env, platform: 'test', execPath: 'electron' }, URL, setTimeout, clearTimeout, path,
  log: { info() {}, warn() {} },
  app: { getAppPath: () => root },
  spawn: (command, args, options) => {
    restartSpawn = { command, args, options, unrefed: false };
    return { unref: () => { restartSpawn.unrefed = true; } };
  },
};
vm.createContext(context);
vm.runInContext(`class DesktopProbe {\n${methods.join('\n')}\n}\nglobalThis.Probe = DesktopProbe`, context);

async function main() {
  const restartProbe = new context.Probe();
  restartProbe.isDev = true;
  restartProbe.runtimeSettings = { browserHeadless: true, automationRuntime: 'patchright' };
  restartProbe.applyPlatformBrowserPreferenceEnv = () => {};
  for (const mode of [
    {},
    { SYNAPSE_START_SERVICES: '1', SYNAPSE_START_FRONTEND: '1' },
    { SYNAPSE_USE_EXTERNAL_STACK: '1', SYNAPSE_START_SERVICES: '0', SYNAPSE_START_FRONTEND: '0' },
  ]) {
    Object.assign(env, mode);
    restartProbe.scheduleAppRestart();
    assert.equal(restartSpawn.command, 'electron');
    assert.equal(restartSpawn.unrefed, true);
    for (const key of ['SYNAPSE_USE_EXTERNAL_STACK', 'SYNAPSE_START_SERVICES', 'SYNAPSE_START_FRONTEND']) {
      assert.equal(restartSpawn.options.env[key], mode[key], `restart must preserve ${key}`);
      delete env[key];
    }
  }

  const probe = new context.Probe();
  Object.assign(env, { SYN_BACKEND_PORT: '7000', SYN_BACKEND_URL: 'http://127.0.0.1:7000' });
  probe.backendPort = 7000;
  probe.playwrightWorkerPort = 7001;
  probe.syncManagedServicePortsFromStatus({ data: { backend: { port: 7003 } } });
  assert.equal(probe.backendPort, 7003);
  assert.equal(env.SYN_BACKEND_PORT, '7003');
  assert.equal(env.SYN_BACKEND_URL, 'http://127.0.0.1:7003');
  assert.equal(probe.normalizeBackendUrl('http://localhost:7000'), 'http://127.0.0.1:7003');
  assert.equal(probe.normalizeBackendUrl('https://example.invalid:8000'), 'https://example.invalid:8000');
  probe.syncManagedServicePortsFromStatus({ data: { backend: { port: 7002 } } });
  assert.equal(probe.backendPort, 7003);
  probe.syncManagedServicePortsFromStatus({ data: { backend: { port: 99999 } } });
  assert.equal(probe.backendPort, 7003);
  const statusProbe = new context.Probe();
  statusProbe.backendPort = 7000;
  statusProbe.requestSupervisor = async () => ({ data: { backend: { port: 7003, running: true } } });
  let refreshed = false;
  statusProbe.refreshFrontendBackendUrl = async () => { refreshed = true; };
  await statusProbe.getSupervisorStatus();
  assert.equal(statusProbe.backendPort, 7003);
  assert.equal(refreshed, true);

  env.SYN_BACKEND_PORT = '7000';
  probe.isPortInUse = async () => false;
  probe.canBindPort = async port => port >= 7002;
  probe.isSynapseBackendOnPort = async () => false;
  probe.isPlaywrightWorkerOnPort = async () => false;
  await probe.prepareManagedServicePorts();
  assert.equal(probe.backendPort, 7003);
  assert.notEqual(probe.playwrightWorkerPort, 7002);
  assert.notEqual(probe.playwrightWorkerPort, probe.backendPort);

  probe.requestSupervisor = async () => ({ data: { restart_in_progress: false } });
  probe.getSupervisorStatus = async () => ({ data: { backend: { running: true }, worker: { running: true } } });
  probe.isSynapseBackendOnPort = async () => false;
  probe.isPlaywrightWorkerOnPort = async () => true;
  await assert.rejects(probe.waitForSupervisorServices(10, 0), /Timed out/);
  probe.isSynapseBackendOnPort = async () => true;
  assert.equal(await probe.waitForSupervisorServices(100, 0), true);

  const backendProbe = new context.Probe();
  backendProbe.backendPort = 7000;
  backendProbe.getBackendPort = () => 7000;
  backendProbe.buildServiceEnv = () => ({});
  backendProbe.isPortInUse = async () => true;
  backendProbe.isSynapseBackendOnPort = async () => true;
  backendProbe.listListeningPidsByPort = () => [];
  backendProbe.startBackend = () => assert.fail('must not start over an unidentified port owner');
  await assert.rejects(backendProbe.restartExternalBackend(), /无法识别端口/);

  backendProbe.listListeningPidsByPort = () => [42];
  backendProbe.getProcessDetails = () => ({ commandLine: 'python -m uvicorn fastapi_app.main:app' });
  backendProbe.terminateProcessByPid = () => false;
  await assert.rejects(backendProbe.restartExternalBackend(), /无法停止端口/);

  let oldBackendListening = true;
  let newBackendStarted = false;
  backendProbe.isPortInUse = async () => oldBackendListening;
  backendProbe.isSynapseBackendOnPort = async () => oldBackendListening || newBackendStarted;
  backendProbe.terminateProcessByPid = pid => {
    assert.equal(pid, 42);
    oldBackendListening = false;
    return true;
  };
  backendProbe.startBackend = () => {
    assert.equal(oldBackendListening, false);
    newBackendStarted = true;
    return { exitCode: null, signalCode: null, on() {} };
  };
  await backendProbe.restartExternalBackend();
  assert.equal(newBackendStarted, true);

  backendProbe.startBackend = () => ({ exitCode: 1, signalCode: null, on() {} });
  await assert.rejects(backendProbe.restartExternalBackend(), /新后端进程已退出/);

  let starts = 0;
  let kills = 0;
  const previous = { exitCode: null, signalCode: null, kill() { kills += 1; this.exitCode = 0; } };
  probe.frontendProcess = previous;
  probe.frontendBackendUrl = 'http://127.0.0.1:7000';
  probe.startFrontend = async () => {
    starts += 1;
    probe.frontendProcess = {};
    probe.frontendBackendUrl = probe.getBackendBaseUrl();
  };
  await Promise.all([probe.refreshFrontendBackendUrl(), probe.refreshFrontendBackendUrl()]);
  assert.equal(kills, 1);
  assert.equal(starts, 1);
  await probe.refreshFrontendBackendUrl();
  assert.equal(starts, 1);

  const ts = require(path.join(root, 'syn_frontend_react/node_modules/typescript'));
  function loadTs(relative, bindings) {
    const compiled = ts.transpileModule(fs.readFileSync(path.join(root, relative), 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
      reportDiagnostics: true,
    });
    assert.equal((compiled.diagnostics || []).filter(d => d.category === ts.DiagnosticCategory.Error).length, 0);
    const sandbox = { exports: {}, ...bindings };
    vm.createContext(sandbox);
    vm.runInContext(compiled.outputText, sandbox);
    return sandbox.exports;
  }
  const lib = loadTs('syn_frontend_react/src/lib/env.ts', {
    process: { env: { SYN_BACKEND_URL: 'http://127.0.0.1:7003', NEXT_PUBLIC_BACKEND_URL: 'http://127.0.0.1:7000' } },
    URL,
  });
  assert.equal(lib.backendBaseUrl, 'http://127.0.0.1:7003');
  let upstream = new Response('data: ready\n\n', { headers: { 'content-type': 'text/event-stream' } });
  let last;
  const routes = loadTs('syn_frontend_react/src/app/api/v1/[...path]/route.ts', {
    URL, Headers, Response,
    require: name => { assert.equal(name, '@/lib/env'); return lib; },
    fetch: async (target, options) => { last = { target: String(target), options }; return upstream; },
  });
  const response = await routes.GET(new Request('http://127.0.0.1:3000/api/v1/verification/otp-events?x=1'));
  assert.equal(last.target, 'http://127.0.0.1:7003/api/v1/verification/otp-events?x=1');
  assert.equal(response.headers.get('content-type'), 'text/event-stream');
  assert.equal(await response.text(), 'data: ready\n\n');
  upstream = new Response('{"success":true}');
  const posted = await routes.POST(new Request('http://127.0.0.1:3000/api/v1/auth/login', { method: 'POST', body: 'payload' }));
  assert.equal(posted.status, 200);
  assert.equal(last.options.duplex, 'half');
  assert.equal(await new Response(last.options.body).text(), 'payload');
  upstream = new Response('{"success":true}');
  const configured = await routes.PUT(new Request('http://127.0.0.1:3000/api/v1/account-warmup/queue-config', {
    method: 'PUT', body: '{"max_concurrency":3}', headers: { 'content-type': 'application/json' },
  }));
  assert.equal(configured.status, 200);
  assert.equal(last.target, 'http://127.0.0.1:7003/api/v1/account-warmup/queue-config');
  assert.equal(last.options.method, 'PUT');
  assert.equal(await new Response(last.options.body).text(), '{"max_concurrency":3}');
  console.log('PASS: runtime URL sync, reserved ports, real readiness, frontend refresh, runtime proxy and SSE/body streaming');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
