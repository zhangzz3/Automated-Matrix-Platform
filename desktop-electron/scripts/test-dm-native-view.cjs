const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { after, test } = require('node:test');
const { mkdtempSync, rmSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const { DmNativeView, proxyForAccount, cookieForDouyin, viewBounds } = require('../src/main/dm-native-view');

const account = 'fixture-account';
const accountB = 'fixture-account-b';
const accountC = 'fixture-account-c';
const frontend = 'http://127.0.0.1:3000';
const ownerUrl = frontend + '/dm';
const cookie = { domain: '.douyin.com', name: 'fixture', value: 'placeholder', path: '/', secure: true };
const tempProfiles = [];
after(() => {
  for (const profile of tempProfiles) rmSync(profile, { recursive: true, force: true });
});

function fixture() {
  const shellContents = {};
  const homeSession = {};
  const calls = [];
  const views = [];
  const owner = Object.assign(new EventEmitter(), {
    hostWebContents: shellContents,
    session: homeSession,
    zoomFactor: 1.25,
    getURL: () => ownerUrl,
    isDestroyed: () => false,
  });
  const event = { sender: owner, senderFrame: { parent: null, url: ownerUrl } };
  const shellEvent = { sender: shellContents, senderFrame: { parent: null } };
  class FakeView {
    constructor({ webPreferences }) {
      this.session = webPreferences.session;
      this.webContents = Object.assign(new EventEmitter(), {
        loadURL: async (url) => { calls.push('load'); this.url = url; },
        getURL: () => this.url,
        setWindowOpenHandler: (handler) => { this.popup = handler; },
        isDestroyed: () => this.closed,
        close: () => { this.closed = true; },
      });
      views.push(this);
    }
    setVisible(visible) { this.visible = visible; }
    setBounds(bounds) { this.bounds = bounds; }
  }
  const window = {
    webContents: shellContents,
    contentView: { addChildView: () => calls.push('attach'), removeChildView: () => calls.push('detach') },
    isVisible: () => true,
    isDestroyed: () => false,
    getContentSize: () => [1200, 800],
  };
  const guestSessions = new Map();
  const makeGuestSession = () => ({
    storagePath: tempProfiles[tempProfiles.push(mkdtempSync(join(tmpdir(), 'synapse-dm-unit-'))) - 1],
    setPermissionRequestHandler() {},
    setPermissionCheckHandler() {},
    async setProxy() { calls.push('proxy'); },
    async closeAllConnections() {},
    async clearStorageData() { calls.push('clear'); },
    cookies: { async set() { calls.push('cookie'); }, async flushStore() {} },
  });
  const view = new DmNativeView({
    window, frontendUrl: () => frontend, backendUrl: () => 'http://127.0.0.1:7003',
    session: { fromPartition(name) {
      if (name === 'persist:main') return homeSession;
      assert.match(name, /^persist:dm-native-[a-f0-9]{64}$/);
      if (!guestSessions.has(name)) guestSessions.set(name, makeGuestSession());
      return guestSessions.get(name);
    } },
    WebContentsView: FakeView,
    fetch: async (url) => ({ ok: true, json: async () => url.pathname.includes('ip-pool')
      ? { result: { success: true, items: [] } }
      : { success: true, data: { account_id: decodeURIComponent(url.pathname.split('/')[4]), platform: 'douyin', storage_state: { cookies: [cookie] } } } }),
  });
  return { view, event, shellEvent, calls, views };
}

const key = 'bf263a60-18c6-4e69-922f-a3183f72dc2e';
const area = { x: 220, y: 140, width: 700, height: 500 };
const host = { x: 44, y: 65, width: 1156, height: 735 };

test('keeps credentials on platform domains and refuses proxy downgrades', () => {
  assert.equal(cookieForDouyin({ ...cookie, domain: '.douyin.com.invalid' }), null);
  assert.equal(cookieForDouyin({ ...cookie, expires: 1 }), null);
  assert.equal(cookieForDouyin({ ...cookie, domain: 'www.douyin.com' }).domain, undefined);
  assert.deepEqual(proxyForAccount([], account), { mode: 'direct' });
  const binding = { bound_account_ids: [account], protocol: 'https', status: 'available', ip: '2001:db8::1', port: 4000, has_auth: false };
  assert.equal(proxyForAccount([binding], account).proxyRules, 'https://[2001:db8::1]:4000');
  for (const invalid of [{ ...binding, has_auth: true }, { ...binding, status: 'failed' }, { ...binding, protocol: 'vmess' }]) {
    assert.throws(() => proxyForAccount([invalid], account), /未切换为本机直连/);
  }
});

test('clamps the native surface to the visible home view', () => {
  assert.deepEqual(viewBounds(area, host, 1.25, [1200, 800]), { x: 319, y: 240, width: 875, height: 560 });
  assert.equal(viewBounds({ ...area, x: 1500 }, host, 1, [1200, 800]), null);
});

test('only a trusted /dm guest can open; settings and navigation hide or close it', async () => {
  const { view, event, shellEvent, calls, views } = fixture();
  const wrong = { ...event, senderFrame: { parent: null, url: frontend + '/account' } };
  assert.equal((await view.open(wrong, key, account, area)).success, false);
  assert.deepEqual(calls, []);
  view.shellBounds(shellEvent, host);
  assert.deepEqual(await view.open(event, key, account, area), { success: true });
  assert.deepEqual(calls, ['proxy', 'cookie', 'attach', 'load']);
  assert.equal(views[0].visible, true);
  assert.equal(views[0].popup().action, 'deny');
  let blocked = false;
  views[0].webContents.emit('will-navigate', { url: 'http://127.0.0.1:7003', preventDefault: () => { blocked = true; } });
  assert.equal(blocked, true);
  view.shellBounds(shellEvent, null);
  assert.equal(views[0].visible, false);
  view.shellBounds(shellEvent, host);
  assert.equal(views[0].visible, true);
  event.sender.emit('did-start-navigation', { isMainFrame: true, isSameDocument: true, url: frontend + '/account' });
  assert.equal(views[0].closed, true);
  assert.equal(event.sender.listenerCount('did-start-navigation'), 0);
});

test('a stale open and stale close cannot replace or dismiss the next selection', async () => {
  const { view, event, shellEvent, views } = fixture();
  view.shellBounds(shellEvent, host);
  const pending = view.open(event, key, account, area);
  const nextKey = '2a28a217-d4eb-4ccb-a0aa-f336121670a5';
  const next = view.open(event, nextKey, account, area);
  assert.deepEqual(await pending, { cancelled: true });
  assert.deepEqual(await next, { success: true });
  view.close(event, key);
  assert.equal(views.length, 1);
  assert.equal(views[0].closed, undefined);
  view.close(event, nextKey);
  assert.equal(views[0].visible, false);
  assert.equal(views[0].closed, undefined);
  view.closeAll(event);
  assert.equal(views[0].closed, true);
});

test('switches between two isolated pages without reload; explicit reopen replaces only the selected page', async () => {
  const { view, event, shellEvent, calls, views } = fixture();
  const keyB = '2a28a217-d4eb-4ccb-a0aa-f336121670a5';
  const keyA2 = '3a28a217-d4eb-4ccb-a0aa-f336121670a5';
  view.shellBounds(shellEvent, host);
  assert.equal((await view.open(event, key, account, area)).success, true);
  view.close(event, key);
  assert.equal((await view.open(event, keyB, accountB, area)).success, true);
  assert.notEqual(views[0].session, views[1].session);
  assert.equal(views[0].visible, false);
  assert.equal(views[1].visible, true);
  view.close(event, keyB);
  assert.equal((await view.open(event, keyA2, account, area)).success, true);
  assert.equal(views.length, 2);
  assert.equal(views[0].visible, true);
  assert.equal(views[1].visible, false);
  assert.equal(calls.filter((call) => call === 'load').length, 2);
  assert.equal((await view.open(event, key, account, area, true)).success, true);
  assert.equal(views[0].closed, true);
  assert.equal(views[1].closed, undefined);
  assert.equal(views[2].visible, true);
  assert.equal(views[2].session, views[0].session);
  assert.equal(calls.filter((call) => call === 'cookie').length, 2);
  assert.ok(!calls.includes('clear'));
  view.closeAll(event);
  assert.ok(views.every((entry) => entry.closed));
});

test('evicts the least recently shown page and recreates a crashed hidden page on demand', async () => {
  const { view, event, shellEvent, views } = fixture();
  view.shellBounds(shellEvent, host);
  await view.open(event, key, account, area);
  await view.open(event, key, accountB, area);
  await view.open(event, key, account, area);
  await view.open(event, key, accountC, area);
  assert.equal(views[1].closed, true);
  assert.equal(views[0].closed, undefined);
  views[0].webContents.emit('render-process-gone');
  assert.equal(views[0].closed, true);
  assert.equal(views[2].visible, true);
  assert.equal((await view.open(event, key, account, area)).success, true);
  assert.equal(views.length, 4);
  assert.equal(views[3].visible, true);
  event.sender.emit('did-navigate-in-page', {}, frontend + '/account', true);
  assert.ok(views.every((entry) => entry.closed));
});
