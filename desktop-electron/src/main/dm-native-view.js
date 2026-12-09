const { createHash } = require('node:crypto');
const { access, writeFile } = require('node:fs/promises');
const { isIP } = require('node:net');
const { join } = require('node:path');

const CHAT_URL = 'https://www.douyin.com/chat';
const MAX_RETAINED_VIEWS = 2;

async function hasCookieSeed(marker) {
  try {
    await access(marker);
    return true;
  } catch (error) {
    if (error.code === 'ENOENT') return false;
    throw error;
  }
}

function isDouyinUrl(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === 'https:' && !url.port && !url.username && !url.password
      && (url.hostname === 'douyin.com' || url.hostname.endsWith('.douyin.com'));
  } catch {
    return false;
  }
}

function isMessagesPage(raw, frontendUrl) {
  try {
    const url = new URL(raw);
    return url.origin === new URL(frontendUrl).origin && /^\/dm\/?$/.test(url.pathname);
  } catch {
    return false;
  }
}

function proxyForAccount(items, accountId) {
  if (!Array.isArray(items) || items.some((item) => !Array.isArray(item?.bound_account_ids))) {
    throw new Error('无法确认账号的网络绑定，未打开抖音。');
  }
  const matches = items.filter((item) => item.bound_account_ids.includes(accountId));
  if (matches.length > 1) throw new Error('该账号存在多个代理绑定，未打开抖音。');
  const [binding] = matches;
  if (!binding || binding.protocol === 'direct') return { mode: 'direct' };
  if (!['available', 'in_use'].includes(binding.status)) {
    throw new Error('账号绑定的代理不可用，未切换为本机直连。');
  }
  if (binding.has_auth !== false || !['http', 'https', 'socks5'].includes(binding.protocol)) {
    throw new Error('原生消息页暂不支持该代理类型。请使用旧版聚合，未切换为本机直连。');
  }
  const host = String(binding.ip || '');
  const port = Number(binding.port);
  const family = isIP(host);
  if ((!family && !/^[a-z\d](?:[a-z\d.-]*[a-z\d])?$/i.test(host))
    || !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error('账号代理地址无效，未切换为本机直连。');
  }
  return {
    mode: 'fixed_servers',
    proxyRules: `${binding.protocol}://${family === 6 ? `[${host}]` : host}:${port}`,
    proxyBypassRules: '<-loopback>',
  };
}

function cookieForDouyin(cookie) {
  if (!cookie || typeof cookie.domain !== 'string' || typeof cookie.name !== 'string'
    || !cookie.name || typeof cookie.value !== 'string') return null;
  const host = cookie.domain.replace(/^\./, '').toLowerCase();
  if (!/^[a-z\d.-]+$/.test(host) || !isDouyinUrl(`https://${host}/`)) return null;
  const path = typeof cookie.path === 'string' && cookie.path.startsWith('/') ? cookie.path : '/';
  const sameSite = new Map([['None', 'no_restriction'], ['Lax', 'lax'], ['Strict', 'strict']]).get(cookie.sameSite);
  if (cookie.expires > 0 && cookie.expires <= Date.now() / 1000) return null;
  return {
    url: `https://${host}/`,
    name: cookie.name,
    value: cookie.value,
    path,
    secure: Boolean(cookie.secure),
    httpOnly: Boolean(cookie.httpOnly),
    ...(cookie.domain.startsWith('.') && !cookie.name.startsWith('__Host-') ? { domain: cookie.domain } : {}),
    ...(Number.isFinite(cookie.expires) && cookie.expires > 0 ? { expirationDate: cookie.expires } : {}),
    ...(sameSite ? { sameSite } : {}),
  };
}

function rect(value) {
  const keys = ['x', 'y', 'width', 'height'];
  if (!value || !keys.every((key) => Number.isFinite(value[key]) && Math.abs(value[key]) < 100000)
    || value.width <= 0 || value.height <= 0) return null;
  return Object.fromEntries(keys.map((key) => [key, value[key]]));
}

function viewBounds(area, host, zoom, [windowWidth, windowHeight]) {
  if (!area || !host || !Number.isFinite(zoom) || zoom <= 0) return null;
  const x = Math.ceil(Math.max(0, host.x, host.x + area.x * zoom));
  const y = Math.ceil(Math.max(0, host.y, host.y + area.y * zoom));
  const right = Math.floor(Math.min(windowWidth, host.x + host.width, host.x + (area.x + area.width) * zoom));
  const bottom = Math.floor(Math.min(windowHeight, host.y + host.height, host.y + (area.y + area.height) * zoom));
  return right > x && bottom > y ? { x, y, width: right - x, height: bottom - y } : null;
}

class DmNativeView {
  constructor({ window, frontendUrl, backendUrl, session, WebContentsView, fetch = globalThis.fetch }) {
    Object.assign(this, { window, frontendUrl, backendUrl, session, WebContentsView, fetch });
    this.host = null;
    this.current = null;
    this.owner = null;
    this.retained = new Map();
    this.sessionPreparation = Promise.resolve();
  }

  isOwner(sender) {
    return !this.window.isDestroyed() && sender && !sender.isDestroyed()
      && sender.hostWebContents === this.window.webContents
      && sender.session === this.session.fromPartition('persist:main')
      && isMessagesPage(sender.getURL(), this.frontendUrl());
  }

  acceptPage(event) {
    return this.isOwner(event.sender) && event.senderFrame?.parent === null
      && isMessagesPage(event.senderFrame.url, this.frontendUrl());
  }

  shellBounds(event, value) {
    if (event.sender !== this.window.webContents || event.senderFrame?.parent !== null) return;
    this.host = rect(value);
    this.layout();
  }

  setBounds(event, key, value) {
    if (!this.acceptPage(event) || this.current?.key !== key || this.owner !== event.sender) return;
    this.current.area = rect(value);
    this.layout();
  }

  layout() {
    const view = this.current?.view;
    if (!view || this.window.isDestroyed()) return;
    const bounds = this.isOwner(this.owner) && this.host && this.window.isVisible()
      ? viewBounds(this.current.area, this.host, this.owner.zoomFactor, this.window.getContentSize())
      : null;
    if (bounds) view.setBounds(bounds);
    view.setVisible(Boolean(bounds));
  }

  close(event, key) {
    // Accept a matching owner even as its trusted page is unloading.
    if (this.owner === event.sender && event.senderFrame?.parent === null && this.current?.key === key) this.hideCurrent();
  }

  destroyView(entry) {
    const view = entry?.view;
    if (!view) return;
    entry.view = null;
    if (!this.window.isDestroyed()) this.window.contentView.removeChildView(view);
    const contents = view.webContents;
    if (contents && !contents.isDestroyed()) contents.close({ waitForBeforeUnload: false });
  }

  hideCurrent() {
    const current = this.current;
    if (!current) return;
    this.current = null;
    current.abort.abort();
    if (this.retained.get(current.accountId) === current) {
      if (!this.window.isDestroyed()) current.view.setVisible(false);
    } else {
      this.destroyView(current);
    }
  }

  dispose() {
    this.hideCurrent();
    this.unwatch?.();
    this.unwatch = undefined;
    this.owner = null;
    for (const entry of this.retained.values()) this.destroyView(entry);
    this.retained.clear();
  }

  closeAll(event) {
    if (this.acceptPage(event) && this.owner === event.sender) this.dispose();
  }

  watchOwner(owner) {
    this.owner = owner;
    const leave = () => { if (this.owner === owner) this.dispose(); };
    const onStart = (details) => {
      if (details.isMainFrame && (!details.isSameDocument || !isMessagesPage(details.url, this.frontendUrl()))) leave();
    };
    const onHistory = (_event, url, isMainFrame) => {
      if (isMainFrame && !isMessagesPage(url, this.frontendUrl())) leave();
    };
    owner.on('did-start-navigation', onStart);
    owner.on('did-navigate-in-page', onHistory);
    owner.once('destroyed', leave);
    owner.once('render-process-gone', leave);
    this.unwatch = () => {
      owner.off('did-start-navigation', onStart);
      owner.off('did-navigate-in-page', onHistory);
      owner.off('destroyed', leave);
      owner.off('render-process-gone', leave);
    };
  }

  async open(event, key, accountId, area, reopen = false) {
    if (!this.acceptPage(event) || typeof key !== 'string' || !/^[a-f0-9-]{36}$/i.test(key)
      || typeof accountId !== 'string' || !accountId.trim() || accountId.length > 160) {
      return { success: false, error: '请从桌面端消息中心打开抖音。' };
    }
    const owner = event.sender;
    if (this.owner !== owner) {
      this.dispose();
      this.watchOwner(owner);
    } else {
      this.hideCurrent();
    }
    const cached = this.retained.get(accountId);
    if (cached) {
      this.retained.delete(accountId);
      const contents = cached.view?.webContents;
      if (reopen !== true && contents && !contents.isDestroyed() && isDouyinUrl(contents.getURL())) {
        Object.assign(cached, { key, area: rect(area) });
        this.retained.set(accountId, cached);
        this.current = cached;
        this.layout();
        return { success: true };
      }
      this.destroyView(cached);
    }
    if (this.retained.size >= MAX_RETAINED_VIEWS) {
      const oldest = this.retained.keys().next().value;
      const entry = this.retained.get(oldest);
      this.retained.delete(oldest);
      this.destroyView(entry);
    }
    const current = { key, accountId, abort: new AbortController(), area: rect(area), view: null };
    this.current = current;

    try {
      const base = new URL(this.backendUrl());
      if (base.protocol !== 'http:' || !['127.0.0.1', 'localhost'].includes(base.hostname)
        || base.username || base.password) throw new Error('原生消息页需要本机后端。');
      const signal = AbortSignal.any([current.abort.signal, AbortSignal.timeout(10000)]);
      const get = async (path) => {
        let response;
        try {
          response = await this.fetch(new URL(path, base), { redirect: 'error', signal });
        } catch {
          throw new Error('无法连接本机账号服务，请稍后重试。');
        }
        if (!response.ok) throw new Error('无法读取账号登录或网络配置，请检查账号后重试。');
        try {
          return await response.json();
        } catch {
          throw new Error('本机账号服务返回无效数据。');
        }
      };
      const [account, pool] = await Promise.all([
        get(`/api/v1/accounts/${encodeURIComponent(accountId)}/creator-center/data`),
        get('/api/v1/ip-pool/list'),
      ]);
      const data = account?.data;
      if (account?.success !== true || data?.platform !== 'douyin' || data.account_id !== accountId) {
        throw new Error('未找到对应的抖音账号。');
      }
      const proxy = proxyForAccount(pool?.result?.success === true ? pool.result.items : null, accountId);
      if (this.current !== current || !this.isOwner(owner)) return { cancelled: true };

      // Each account owns its browser state; only the first open imports saved cookies.
      const sess = this.session.fromPartition(`persist:dm-native-${createHash('sha256').update(accountId).digest('hex')}`, { cache: false });
      const prepare = this.sessionPreparation.then(async () => {
        if (this.current !== current) return { cancelled: true };
        try {
          sess.setPermissionRequestHandler((_contents, _permission, reply) => reply(false));
          sess.setPermissionCheckHandler(() => false);
          await sess.setProxy(proxy);
          await sess.closeAllConnections();
          const marker = join(sess.storagePath, 'synapse-initial-cookie-import');
          if (!(await hasCookieSeed(marker))) {
            const rawCookies = data.storage_state?.cookies;
            const cookies = Array.isArray(rawCookies) ? rawCookies.map(cookieForDouyin).filter(Boolean) : [];
            if (!cookies.length) throw new Error('未找到有效的抖音登录信息，请先前往账号管理登录。');
            for (const cookie of cookies) {
              if (this.current !== current) return { cancelled: true };
              await sess.cookies.set(cookie);
            }
            await sess.cookies.flushStore();
            await writeFile(marker, '', { flag: 'wx' });
          }
        } catch (error) {
          if (error?.message === '未找到有效的抖音登录信息，请先前往账号管理登录。') throw error;
          throw new Error('无法准备该账号的登录或网络配置，未打开抖音。');
        }
      });
      this.sessionPreparation = prepare.catch(() => {});
      await prepare;
      if (this.current !== current || !this.isOwner(owner)) return { cancelled: true };

      const view = new this.WebContentsView({
        webPreferences: { session: sess, sandbox: true, contextIsolation: true, nodeIntegration: false, webSecurity: true },
      });
      current.view = view;
      const contents = view.webContents;
      view.setVisible(false);
      this.window.contentView.addChildView(view);
      contents.setWindowOpenHandler(() => ({ action: 'deny' }));
      const restrictNavigation = (details) => {
        if (!isDouyinUrl(details.url)) details.preventDefault();
      };
      contents.on('will-navigate', restrictNavigation);
      contents.on('will-redirect', (details) => {
        if (details.isMainFrame) restrictNavigation(details);
      });
      contents.on('render-process-gone', () => {
        if (this.retained.get(accountId) === current) this.retained.delete(accountId);
        if (this.current !== current) {
          this.destroyView(current);
          return;
        }
        if (this.isOwner(owner)) owner.send('dm-native:failed', { key: current.key });
        this.hideCurrent();
      });
      let timer;
      try {
        await Promise.race([
          contents.loadURL(CHAT_URL),
          new Promise((_, reject) => { timer = setTimeout(reject, 25000); }),
        ]);
      } catch {
        throw new Error('抖音消息页加载失败，请检查账号网络后重试。');
      } finally {
        clearTimeout(timer);
      }
      if (this.current !== current) return { cancelled: true };
      if (!isDouyinUrl(contents.getURL())) throw new Error('抖音消息页未能打开。');
      this.retained.set(accountId, current);
      this.layout();
      return { success: true };
    } catch (error) {
      if (this.current !== current) return { cancelled: true };
      this.hideCurrent();
      const message = error?.message;
      return { success: false, error: typeof message === 'string' && /^[\u4e00-\u9fff]/.test(message)
        ? message : '无法打开抖音消息页。' };
    }
  }
}

module.exports = { DmNativeView, cookieForDouyin, proxyForAccount, isMessagesPage, viewBounds };
