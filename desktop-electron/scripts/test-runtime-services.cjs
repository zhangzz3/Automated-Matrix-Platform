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
  'prepareManagedServicePorts', 'waitForSupervisorServices', 'refreshFrontendBackendUrl',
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
const context = {
  process: { env, platform: 'test' }, URL, setTimeout, clearTimeout,
  log: { info() {}, warn() {} },
};
vm.createContext(context);
vm.runInContext(`class DesktopProbe {\n${methods.join('\n')}\n}\nglobalThis.Probe = DesktopProbe`, context);

async function main() {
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
