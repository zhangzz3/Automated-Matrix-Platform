const { app, dialog } = require('electron');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const https = require('https');
const { spawn } = require('child_process');
const log = require('electron-log');

const UPDATE_INSTALLER_URL = 'https://hglmprod.oss-cn-beijing.aliyuncs.com/ai_app/%E6%95%B0%E6%99%BA%E8%87%AA%E5%8A%A8%E5%8C%96%E5%B9%B3%E5%8F%B0-1.1.0-setup%282%29.exe';
const UPDATE_MANIFEST_URL = 'https://hglmprod.oss-cn-beijing.aliyuncs.com/ai_app/latest.yml';
const UPDATE_HOST = 'hglmprod.oss-cn-beijing.aliyuncs.com';
const UPDATE_API_BASE_URL = (process.env.SYNAPSE_UPDATE_API_BASE_URL || 'https://erp.zzhglm.cn/prod-api').replace(/\/+$/, '');
const UPDATE_API_URL = `${UPDATE_API_BASE_URL}/softwareVersion/clientCheck`;
const UPDATE_API_HOST = new URL(UPDATE_API_BASE_URL).hostname;
const UPDATE_API_ACCESS_TOKEN = process.env.SYNAPSE_UPDATE_ACCESS_TOKEN || '';
const UPDATE_API_SA_TOKEN = process.env.SYNAPSE_UPDATE_SA_TOKEN || '';
const UPDATE_PLATFORM_TYPE = 0;
const UPDATE_PLATFORM = process.platform === 'darwin' ? 0 : 1;
const UPDATE_ALLOWED_HOSTS = new Set([UPDATE_HOST, UPDATE_API_HOST]);

function compareVersions(left, right) {
  const parse = (value) => String(value || '').replace(/^v/i, '').split('-')[0].split('.').map((part) => {
    const number = Number.parseInt(part, 10);
    return Number.isFinite(number) ? number : 0;
  });
  const a = parse(left);
  const b = parse(right);
  for (let index = 0; index < 3; index += 1) {
    if ((a[index] || 0) !== (b[index] || 0)) return (a[index] || 0) > (b[index] || 0) ? 1 : -1;
  }
  return 0;
}

function parseHeaderNumber(headers, name) {
  const value = Number.parseInt(String(headers?.[name] || ''), 10);
  return Number.isFinite(value) && value >= 0 ? value : null;
}

function parseDownloadSize(headers) {
  const contentRange = normalizeHeaderValue(headers?.['content-range']);
  const totalSize = Number.parseInt(contentRange.match(/\/(\d+)$/)?.[1] || '', 10);
  if (Number.isFinite(totalSize) && totalSize > 0) return totalSize;
  return parseHeaderNumber(headers, 'content-length');
}

function normalizeHeaderValue(value) {
  if (Array.isArray(value)) return String(value[0] || '').trim();
  return String(value || '').trim();
}

function normalizeYamlScalar(value) {
  const text = String(value || '').trim();
  if (text.length >= 2 && ((text.startsWith('"') && text.endsWith('"')) || (text.startsWith("'") && text.endsWith("'")))) {
    return text.slice(1, -1);
  }
  return text;
}

function extractVersionFromUrl(url) {
  const decoded = decodeURIComponent(String(url || ''));
  const match = decoded.match(/-(\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?)\-setup/i);
  return match ? match[1] : null;
}

function parseSimpleLatestYml(text, sourceUrl) {
  const source = String(text || '');
  const version = normalizeYamlScalar(source.match(/^version:\s*([^\r\n#]+)/mi)?.[1]);
  const releaseDate = normalizeYamlScalar(source.match(/^releaseDate:\s*([^\r\n#]+)/mi)?.[1]);
  const fileUrl = normalizeYamlScalar(source.match(/^\s*-?\s*url:\s*([^\r\n#]+)/mi)?.[1]);
  const sha512 = normalizeYamlScalar(source.match(/^\s*sha512:\s*([^\r\n#]+)/mi)?.[1]);
  const sizeMatch = source.match(/^\s*size:\s*(\d+)/mi);
  const size = sizeMatch ? Number.parseInt(sizeMatch[1], 10) : null;
  if (!version || !fileUrl) return null;

  const resolvedUrl = new URL(fileUrl, sourceUrl).toString();
  return {
    source: 'latest.yml',
    version,
    releaseDate,
    url: resolvedUrl,
    size: Number.isFinite(size) ? size : null,
    sha512: sha512 || null
  };
}

function normalizeUpdateSize(value) {
  const size = Number(value);
  return Number.isFinite(size) && size > 0 ? size : null;
}

function parseClientVersionResponse(payload) {
  if (!payload || payload.ok !== true || Number(payload.code) !== 0 || !payload.data) {
    throw new Error(payload?.msg || '版本校验接口返回异常');
  }

  const data = payload.data;
  const action = String(data.action || '').trim().toLowerCase();
  if (!['upgrade', 'none', 'unavailable'].includes(action)) {
    throw new Error(`版本校验接口返回未知 action：${action || '空'}`);
  }

  if (action !== 'upgrade') {
    return {
      source: 'version-api',
      action,
      version: data.versionNo || null,
      url: null,
      size: normalizeUpdateSize(data.updateFileSize),
      updateInfo: data.updateInfo || null,
      forceUpdate: Number(data.forceUpdate) === 1,
      fingerprint: [action, data.versionNo || '', data.updateInfo || ''].join('|')
    };
  }

  if (!data.versionNo || !data.updateUrl) {
    throw new Error('版本校验接口缺少目标版本或下载地址');
  }

  const updateUrl = new URL(String(data.updateUrl));
  if (updateUrl.protocol !== 'https:' || !UPDATE_ALLOWED_HOSTS.has(updateUrl.hostname)) {
    throw new Error('版本校验接口返回了不受信任的下载地址');
  }

  return {
    source: 'version-api',
    action,
    version: String(data.versionNo),
    url: updateUrl.toString(),
    size: normalizeUpdateSize(data.updateFileSize),
    updateInfo: data.updateInfo || null,
    forceUpdate: Number(data.forceUpdate) === 1,
    sha512: null,
    contentMd5: null,
    fingerprint: [action, data.versionNo, updateUrl.toString(), data.updateFileSize || ''].join('|')
  };
}

class AppUpdater {
  constructor({ getWindows, stopApplication, resumeApplication } = {}) {
    this.getWindows = typeof getWindows === 'function' ? getWindows : () => [];
    this.stopApplication = typeof stopApplication === 'function' ? stopApplication : async () => {};
    this.resumeApplication = typeof resumeApplication === 'function' ? resumeApplication : async () => {};
    this.checkPromise = null;
    this.downloadPromise = null;
    this.announcedFingerprint = null;
    this.status = {
      state: 'idle',
      currentVersion: app.getVersion(),
      updateInfo: null,
      progress: null,
      error: null,
      checkedAt: null
    };
    this.userDataDir = app.getPath('userData');
    this.statePath = path.join(this.userDataDir, 'update-state.json');
    this.downloadDir = path.join(app.getPath('temp'), '数智自动化平台-updater');
  }

  isSupported() {
    return app.isPackaged && process.platform === 'win32';
  }

  getStatus() {
    return {
      ...this.status,
      sourceUrl: UPDATE_INSTALLER_URL,
      manifestUrl: UPDATE_MANIFEST_URL,
      versionApiUrl: UPDATE_API_URL,
      supported: this.isSupported()
    };
  }

  setStatus(patch) {
    this.status = { ...this.status, ...patch };
    this.broadcast();
  }

  broadcast() {
    for (const window of this.getWindows()) {
      if (window && !window.isDestroyed() && window.webContents) {
        window.webContents.send('updater:status', this.getStatus());
      }
    }
  }

  loadState() {
    try {
      const value = JSON.parse(fs.readFileSync(this.statePath, 'utf8'));
      return value && typeof value === 'object' ? value : {};
    } catch (_) {
      return {};
    }
  }

  saveState(patch) {
    try {
      fs.mkdirSync(this.userDataDir, { recursive: true });
      const nextState = { ...this.loadState(), ...patch };
      fs.writeFileSync(this.statePath, JSON.stringify(nextState, null, 2), 'utf8');
    } catch (error) {
      log.warn('[Updater] Failed to persist update state:', error);
    }
  }

  request(url, options = {}, redirects = 0) {
    return new Promise((resolve, reject) => {
      if (redirects > 5) {
        reject(new Error('更新服务器重定向次数过多'));
        return;
      }

      let target;
      try {
        target = new URL(url);
      } catch (_) {
        reject(new Error('更新地址无效'));
        return;
      }
      if (target.protocol !== 'https:' || !UPDATE_ALLOWED_HOSTS.has(target.hostname)) {
        reject(new Error('更新地址不在受信任的 HTTPS 更新域名内'));
        return;
      }

      const request = https.request(target, {
        method: options.method || 'GET',
        headers: {
          'User-Agent': `ShuzhiAutomation/${app.getVersion()}`,
          ...(options.headers || {})
        },
        timeout: options.timeoutMs || 15000
      }, (response) => {
        const location = response.headers.location;
        if ([301, 302, 303, 307, 308].includes(response.statusCode) && location) {
          response.resume();
          const nextTarget = new URL(location, target);
          const nextOptions = { ...options, headers: { ...(options.headers || {}) } };
          if (nextTarget.hostname !== target.hostname) {
            delete nextOptions.headers.Authorization;
            delete nextOptions.headers['x-access-token'];
            delete nextOptions.headers['sa-token'];
          }
          resolve(this.request(nextTarget.toString(), nextOptions, redirects + 1));
          return;
        }
        resolve({ response, url: target.toString() });
      });

      request.on('timeout', () => request.destroy(new Error('连接更新服务器超时')));
      request.on('error', reject);
      if (options.body) request.write(options.body);
      request.end();
    });
  }

  async requestText(url, options = {}) {
    const { response } = await this.request(url, { method: 'GET', timeoutMs: 10000, ...options });
    const chunks = [];
    let total = 0;
    for await (const chunk of response) {
      total += chunk.length;
      if (total > 1024 * 1024) {
        response.destroy();
        throw new Error('更新元数据文件超过 1 MB，已拒绝处理');
      }
      chunks.push(chunk);
    }
    return { statusCode: response.statusCode, headers: response.headers, text: Buffer.concat(chunks).toString('utf8') };
  }

  async requestHead(url) {
    const { response } = await this.request(url, { method: 'HEAD', timeoutMs: 10000 });
    response.resume();
    return { statusCode: response.statusCode, headers: response.headers };
  }

  async requestDownloadMetadata(url) {
    const { response } = await this.request(url, {
      method: 'GET',
      headers: { Range: 'bytes=0-0' },
      timeoutMs: 10000
    });
    response.resume();
    return { statusCode: response.statusCode, headers: response.headers };
  }

  async checkVersionApi() {
    const url = new URL(UPDATE_API_URL);
    url.searchParams.set('platType', String(UPDATE_PLATFORM_TYPE));
    url.searchParams.set('platform', String(UPDATE_PLATFORM));
    url.searchParams.set('versionNo', app.getVersion());
    const headers = { Accept: 'application/json' };
    if (UPDATE_API_ACCESS_TOKEN) {
      headers['x-access-token'] = UPDATE_API_ACCESS_TOKEN;
      headers.Authorization = `Bearer ${UPDATE_API_ACCESS_TOKEN}`;
    }
    if (UPDATE_API_SA_TOKEN) headers['sa-token'] = UPDATE_API_SA_TOKEN;
    const result = await this.requestText(url.toString(), { headers });
    if (result.statusCode < 200 || result.statusCode >= 300) {
      throw new Error(`版本校验接口返回 HTTP ${result.statusCode}`);
    }
    let payload;
    try {
      payload = JSON.parse(result.text);
    } catch (_) {
      throw new Error('版本校验接口返回的不是有效 JSON');
    }
    return parseClientVersionResponse(payload);
  }

  buildDirectInfo(head) {
    const headers = head.headers || {};
    const size = parseDownloadSize(headers);
    const etag = normalizeHeaderValue(headers.etag);
    const lastModified = normalizeHeaderValue(headers['last-modified']);
    const contentMd5 = normalizeHeaderValue(headers['content-md5']);
    const version = extractVersionFromUrl(UPDATE_INSTALLER_URL) || app.getVersion();
    const fingerprint = [version, size || '', etag, lastModified, contentMd5].join('|');
    return {
      source: 'direct-url',
      version,
      url: UPDATE_INSTALLER_URL,
      size,
      etag,
      lastModified,
      contentMd5,
      fingerprint,
      releaseDate: lastModified || null,
      sha512: null
    };
  }

  async discoverRemoteUpdate() {
    try {
      const versionApiInfo = await this.checkVersionApi();
      return versionApiInfo;
    } catch (error) {
      log.warn('[Updater] Version API unavailable, falling back to OSS metadata:', error.message);
    }

    let manifest = null;
    try {
      manifest = await this.requestText(UPDATE_MANIFEST_URL);
    } catch (error) {
      log.info('[Updater] latest.yml unavailable, using direct installer metadata:', error.message);
    }

    if (manifest && manifest.statusCode >= 200 && manifest.statusCode < 300) {
      const parsed = parseSimpleLatestYml(manifest.text, UPDATE_MANIFEST_URL);
      if (!parsed) {
        throw new Error('latest.yml 格式无效，已拒绝使用不完整的更新元数据');
      }
      const parsedUrl = new URL(parsed.url);
      if (parsedUrl.protocol !== 'https:' || parsedUrl.hostname !== UPDATE_HOST) {
        throw new Error('latest.yml 中的安装包地址不是受信任的 HTTPS OSS 地址');
      }
      if (!parsed.sha512 || !parsed.size) {
        throw new Error('latest.yml 缺少 SHA-512 或文件大小，已拒绝下载');
      }
      parsed.fingerprint = [parsed.version, parsed.size, parsed.sha512, parsed.url].join('|');
      return parsed;
    }

    const head = await this.requestDownloadMetadata(UPDATE_INSTALLER_URL);
    if (head.statusCode < 200 || head.statusCode >= 300) {
      throw new Error(`更新服务器返回 HTTP ${head.statusCode}`);
    }
      return this.buildDirectInfo(head);
  }

  shouldOffer(info) {
    const versionComparison = compareVersions(info.version, app.getVersion());
    if (versionComparison > 0) return true;
    if (versionComparison < 0) return false;
    // 正式更新必须递增版本号。直链同版本包无法证明它来自哪个已安装构建，拒绝自动覆盖。
    if (versionComparison === 0 && info.source === 'direct-url') {
      log.warn(`[Updater] Ignoring same-version direct installer: ${info.version}`);
      this.saveState({ lastCheckedAt: new Date().toISOString(), lastSeenFingerprint: info.fingerprint, lastSeenVersion: info.version });
    }
    return false;
  }

  async check({ manual = false } = {}) {
    if (!this.isSupported()) {
      const reason = app.isPackaged ? 'unsupported_platform' : 'development_mode';
      this.setStatus({ state: 'unsupported', error: null, checkedAt: new Date().toISOString() });
      return { success: false, skipped: true, reason, status: this.getStatus() };
    }
    if (this.checkPromise) return this.checkPromise;

    this.checkPromise = (async () => {
      this.setStatus({ state: 'checking', error: null, checkedAt: new Date().toISOString() });
      try {
        const info = await this.discoverRemoteUpdate();
        const apiNoUpdate = info.source === 'version-api' && ['none', 'unavailable'].includes(info.action);
        const available = this.shouldOffer(info);
        this.setStatus({
          state: available ? 'available' : (apiNoUpdate && info.action === 'unavailable' ? 'unavailable' : 'up-to-date'),
          updateInfo: info,
          error: null,
          checkedAt: new Date().toISOString()
        });
        this.saveState({ lastCheckedAt: new Date().toISOString(), lastSeenFingerprint: info.fingerprint, lastSeenVersion: info.version });
        if (available && (!manual || info.forceUpdate)) {
          const state = this.loadState();
          if (state.lastPromptedFingerprint !== info.fingerprint) {
            await this.announceAvailable();
            this.saveState({ lastPromptedFingerprint: info.fingerprint });
          }
        }
        return { success: true, available, status: this.getStatus() };
      } catch (error) {
        const message = this.formatError(error);
        log.error('[Updater] Check failed:', error);
        this.setStatus({ state: 'error', error: message, checkedAt: new Date().toISOString() });
        return { success: false, error: message, status: this.getStatus() };
      } finally {
        this.checkPromise = null;
      }
    })();
    return this.checkPromise;
  }

  formatError(error) {
    const message = String(error?.message || error || '').trim();
    if (/404|latest\.yml/i.test(message)) return '更新元数据暂未发布，已尝试使用安装包直链检测。';
    if (/timeout|超时|ENOTFOUND|ECONN|网络/i.test(message)) return '无法连接更新服务器，请检查网络后重试。';
    return message || '更新失败';
  }

  async announceAvailable() {
    if (this.announcedFingerprint === this.status.updateInfo?.fingerprint) return;
    this.announcedFingerprint = this.status.updateInfo?.fingerprint || null;
    const info = this.status.updateInfo || {};
    const detail = [
      `当前版本：${app.getVersion()}`,
      `远程版本：${info.version || '未知'}`,
      info.size ? `安装包大小：${(info.size / 1024 / 1024).toFixed(1)} MB` : '',
      info.updateInfo ? `更新内容：\n${info.updateInfo}` : '',
      info.forceUpdate ? '这是强制更新，请完成更新后继续使用。' : '',
      '升级只覆盖程序文件，不删除账号、Cookie、浏览器配置、代理绑定和任务数据。'
    ].filter(Boolean).join('\n');
    const result = await dialog.showMessageBox(this.getDialogParent(), {
      type: 'info',
      title: '发现新版本',
      message: `发现数智自动化平台 ${info.version || '新版本'}`,
      detail,
      buttons: info.forceUpdate ? ['立即下载'] : ['稍后处理', '立即下载'],
      defaultId: info.forceUpdate ? 0 : 1,
      cancelId: info.forceUpdate ? undefined : 0,
      noLink: true
    });
    if (result.response === (info.forceUpdate ? 0 : 1)) {
      await this.download();
    }
  }

  async announceDownloaded() {
    const result = await dialog.showMessageBox(this.getDialogParent(), {
      type: 'info',
      title: '更新包已下载',
      message: '更新包已完成校验，可以安装。',
      detail: '安装时会关闭当前系统和正在运行的本地服务，请先确认没有正在执行的养号、发布或回收任务。',
      buttons: ['稍后安装', '立即安装'],
      defaultId: 1,
      cancelId: 0,
      noLink: true
    });
    if (result.response === 1) await this.install();
  }

  getDialogParent() {
    return this.getWindows().find((window) => window && !window.isDestroyed()) || undefined;
  }

  async download() {
    if (!this.isSupported()) return { success: false, error: '当前运行环境不支持自动更新', status: this.getStatus() };
    if (!this.status.updateInfo || this.status.state !== 'available') {
      return { success: false, error: '请先检查更新并确认有可用版本', status: this.getStatus() };
    }
    if (this.downloadPromise) return this.downloadPromise;

    this.downloadPromise = (async () => {
      const info = this.status.updateInfo;
      let partialPath = null;
      try {
        await this.prepareDownloadInfo(info);
        const remoteName = decodeURIComponent(path.basename(new URL(info.url).pathname) || 'update.exe');
        const fileName = remoteName.replace(/[<>:"/\\|?*]/g, '_');
        const finalPath = path.join(this.downloadDir, fileName);
        partialPath = `${finalPath}.part`;
        fs.mkdirSync(this.downloadDir, { recursive: true });
        this.setStatus({ state: 'downloading', progress: { percent: 0, transferred: 0, total: info.size || 0 }, error: null });
        await this.downloadFile(info.url, partialPath, info.size);
        await this.verifyDownloadedFile(partialPath, info);
        if (fs.existsSync(finalPath)) fs.unlinkSync(finalPath);
        fs.renameSync(partialPath, finalPath);
        this.setStatus({ state: 'downloaded', progress: { percent: 100, transferred: info.size || 0, total: info.size || 0 }, downloadedPath: finalPath, error: null });
        await this.announceDownloaded();
        return { success: true, status: this.getStatus() };
      } catch (error) {
        try { if (fs.existsSync(partialPath)) fs.unlinkSync(partialPath); } catch (_) {}
        const message = this.formatError(error);
        log.error('[Updater] Download or verification failed:', error);
        this.setStatus({ state: 'error', error: message });
        return { success: false, error: message, status: this.getStatus() };
      } finally {
        this.downloadPromise = null;
      }
    })();
    return this.downloadPromise;
  }

  async prepareDownloadInfo(info) {
    if (!info?.url) throw new Error('更新包下载地址为空');
    const head = await this.requestDownloadMetadata(info.url);
    if (head.statusCode < 200 || head.statusCode >= 300) {
      throw new Error(`更新包地址返回 HTTP ${head.statusCode}`);
    }
    const headers = head.headers || {};
    const headerSize = parseDownloadSize(headers);
    if (!info.size && headerSize) info.size = headerSize;
    if (info.size && headerSize && info.size !== headerSize) {
      throw new Error(`更新包大小与接口返回不一致：接口 ${info.size}，服务器 ${headerSize}`);
    }
    if (!info.contentMd5) {
      info.contentMd5 = normalizeHeaderValue(headers['content-md5']) || null;
    }
    if (!info.contentMd5) {
      const etag = normalizeHeaderValue(headers.etag).replace(/^"|"$/g, '');
      if (/^[a-f0-9]{32}$/i.test(etag)) info.contentMd5 = etag;
    }
    this.status.updateInfo = info;
    return info;
  }

  downloadFile(url, destination, expectedSize) {
    return new Promise((resolve, reject) => {
      let existingSize = fs.existsSync(destination) ? fs.statSync(destination).size : 0;
      if (expectedSize && existingSize >= expectedSize) {
        fs.unlinkSync(destination);
        existingSize = 0;
      }
      const headers = existingSize > 0 ? { Range: `bytes=${existingSize}-` } : {};
      this.request(url, { method: 'GET', headers, timeoutMs: 30000 }).then(({ response }) => {
        if (response.statusCode < 200 || response.statusCode >= 300) {
          response.resume();
          reject(new Error(`更新服务器返回 HTTP ${response.statusCode}`));
          return;
        }
        const append = existingSize > 0 && response.statusCode === 206;
        const start = append ? existingSize : 0;
        const stream = fs.createWriteStream(destination, { flags: append ? 'a' : 'w' });
        let transferred = start;
        response.on('data', (chunk) => {
          transferred += chunk.length;
          const total = expectedSize || parseHeaderNumber(response.headers, 'content-length') || 0;
          const percent = total > 0 ? Math.min(99.9, (transferred / total) * 100) : 0;
          this.setStatus({ state: 'downloading', progress: { percent, transferred, total } });
        });
        response.on('error', (error) => { stream.destroy(); reject(error); });
        stream.on('error', reject);
        stream.on('finish', resolve);
        response.pipe(stream);
      }).catch(reject);
    });
  }

  async verifyDownloadedFile(filePath, info) {
    const stat = fs.statSync(filePath);
    if (info.size && stat.size !== info.size) {
      throw new Error(`更新包大小校验失败：期望 ${info.size}，实际 ${stat.size}`);
    }

    const hashes = await new Promise((resolve, reject) => {
      const md5 = crypto.createHash('md5');
      const sha512 = crypto.createHash('sha512');
      const stream = fs.createReadStream(filePath);
      stream.on('data', (chunk) => { md5.update(chunk); sha512.update(chunk); });
      stream.on('error', reject);
      stream.on('end', () => resolve({ md5: md5.digest(), sha512: sha512.digest() }));
    });

    if (info.sha512) {
      const expected = String(info.sha512).trim();
      const actualBase64 = hashes.sha512.toString('base64');
      const actualHex = hashes.sha512.toString('hex');
      if (expected !== actualBase64 && expected.toLowerCase() !== actualHex.toLowerCase()) {
        throw new Error('更新包 SHA-512 校验失败');
      }
    } else if (info.contentMd5) {
      const expected = String(info.contentMd5).trim();
      const actualBase64 = hashes.md5.toString('base64');
      const actualHex = hashes.md5.toString('hex');
      if (expected !== actualBase64 && expected.toLowerCase() !== actualHex.toLowerCase()) {
        throw new Error('更新包 MD5 校验失败');
      }
    } else {
      log.warn('[Updater] Update package has no digest; accepting trusted HTTPS package after size validation');
    }
  }

  async install() {
    const installerPath = this.status.downloadedPath;
    if (this.status.state !== 'downloaded' || !installerPath || !fs.existsSync(installerPath)) {
      return { success: false, error: '更新包尚未下载完成或文件不存在', status: this.getStatus() };
    }

    this.setStatus({ state: 'installing', error: null });
    try {
      await this.stopApplication();
      const child = spawn(installerPath, [], { detached: true, stdio: 'ignore', windowsHide: false });
      await new Promise((resolve, reject) => {
        child.once('spawn', resolve);
        child.once('error', reject);
      });
      child.unref();
      log.info('[Updater] Verified installer started:', installerPath);
      app.exit(0);
      return { success: true, status: this.getStatus() };
    } catch (error) {
      const message = this.formatError(error);
      try {
        await this.resumeApplication();
      } catch (resumeError) {
        log.error('[Updater] Failed to restore application after installer launch failure:', resumeError);
      }
      this.setStatus({ state: 'downloaded', error: message });
      log.error('[Updater] Failed to start installer:', error);
      return { success: false, error: message, status: this.getStatus() };
    }
  }
}

module.exports = {
  AppUpdater,
  UPDATE_INSTALLER_URL,
  UPDATE_MANIFEST_URL,
  UPDATE_API_URL,
  compareVersions,
  extractVersionFromUrl,
  parseSimpleLatestYml,
  parseClientVersionResponse
};
