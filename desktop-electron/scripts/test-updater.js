const assert = require('assert');
const {
  AppUpdater,
  UPDATE_INSTALLER_URL,
  UPDATE_API_URL,
  compareVersions,
  extractVersionFromUrl,
  parseSimpleLatestYml,
  parseClientVersionResponse
} = require('../src/main/updater');

assert.strictEqual(compareVersions('1.1.1', '1.1.0'), 1);
assert.strictEqual(compareVersions('1.1.0', '1.1.0'), 0);
assert.strictEqual(compareVersions('1.0.9', '1.1.0'), -1);
assert.strictEqual(extractVersionFromUrl(UPDATE_INSTALLER_URL), '1.1.0');
assert.match(UPDATE_API_URL, /softwareVersion\/clientCheck$/);

const manifest = parseSimpleLatestYml(`
version: 1.1.1
files:
  - url: "数智自动化平台-1.1.1-setup.exe"
    sha512: ZHVtbXk=
    size: 12345
releaseDate: '2026-09-03T08:00:00.000Z'
`, 'https://hglmprod.oss-cn-beijing.aliyuncs.com/ai_app/latest.yml');

assert.deepStrictEqual(manifest, {
  source: 'latest.yml',
  version: '1.1.1',
  releaseDate: '2026-09-03T08:00:00.000Z',
  url: 'https://hglmprod.oss-cn-beijing.aliyuncs.com/ai_app/%E6%95%B0%E6%99%BA%E8%87%AA%E5%8A%A8%E5%8C%96%E5%B9%B3%E5%8F%B0-1.1.1-setup.exe',
  size: 12345,
  sha512: 'ZHVtbXk='
});

assert.deepStrictEqual(parseClientVersionResponse({
  code: 0,
  ok: true,
  data: {
    action: 'upgrade',
    versionNo: '1.2.0',
    updateUrl: 'https://hglmprod.oss-cn-beijing.aliyuncs.com/ai_app/update.exe',
    updateFileSize: 12345,
    updateInfo: '修复更新流程',
    forceUpdate: 1
  }
}), {
  source: 'version-api',
  action: 'upgrade',
  version: '1.2.0',
  url: 'https://hglmprod.oss-cn-beijing.aliyuncs.com/ai_app/update.exe',
  size: 12345,
  updateInfo: '修复更新流程',
  forceUpdate: true,
  sha512: null,
  contentMd5: null,
  fingerprint: 'upgrade|1.2.0|https://hglmprod.oss-cn-beijing.aliyuncs.com/ai_app/update.exe|12345'
});

assert.strictEqual(parseClientVersionResponse({
  code: 0,
  ok: true,
  data: { action: 'none', versionNo: null, updateUrl: null }
}).action, 'none');

async function testRangedGetMetadata() {
  const updater = Object.create(AppUpdater.prototype);
  const calls = [];
  updater.request = async (url, options) => {
    calls.push([options.method, url, options.headers]);
    return {
      response: {
        statusCode: 206,
        headers: { 'content-range': 'bytes 0-0/10', 'content-length': '1' },
        resume() {}
      }
    };
  };

  const metadata = await updater.requestDownloadMetadata('https://hglmprod.oss-cn-beijing.aliyuncs.com/update.exe');
  assert.strictEqual(metadata.statusCode, 206);
  assert.deepStrictEqual(calls, [
    ['GET', 'https://hglmprod.oss-cn-beijing.aliyuncs.com/update.exe', { Range: 'bytes=0-0' }]
  ]);
}

async function testVersionApiCredentials() {
  const modulePath = require.resolve('../src/main/updater');
  const electronModule = require.cache[require.resolve('electron')];
  const previousElectronExports = electronModule.exports;
  const previous = {
    access: process.env.SYNAPSE_UPDATE_ACCESS_TOKEN,
    sa: process.env.SYNAPSE_UPDATE_SA_TOKEN
  };
  try {
    electronModule.exports = { app: { getVersion: () => '1.2.1' } };
    for (const configured of [false, true]) {
      if (configured) {
        process.env.SYNAPSE_UPDATE_ACCESS_TOKEN = 'test-access-token';
        process.env.SYNAPSE_UPDATE_SA_TOKEN = 'test-sa-token';
      } else {
        delete process.env.SYNAPSE_UPDATE_ACCESS_TOKEN;
        delete process.env.SYNAPSE_UPDATE_SA_TOKEN;
      }
      delete require.cache[modulePath];
      const { AppUpdater: TestUpdater } = require(modulePath);
      const updater = Object.create(TestUpdater.prototype);
      let headers;
      updater.requestText = async (_, options) => {
        headers = options.headers;
        return {
          statusCode: 200,
          text: JSON.stringify({ code: 0, ok: true, data: { action: 'none' } })
        };
      };
      await updater.checkVersionApi();
      assert.deepStrictEqual(headers, configured ? {
        Accept: 'application/json',
        'x-access-token': 'test-access-token',
        Authorization: 'Bearer test-access-token',
        'sa-token': 'test-sa-token'
      } : { Accept: 'application/json' });
    }
  } finally {
    electronModule.exports = previousElectronExports;
    for (const [key, value] of [
      ['SYNAPSE_UPDATE_ACCESS_TOKEN', previous.access],
      ['SYNAPSE_UPDATE_SA_TOKEN', previous.sa]
    ]) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    delete require.cache[modulePath];
  }
}

Promise.all([testRangedGetMetadata(), testVersionApiCredentials()]).then(() => {
  console.log('updater logic tests passed');
}).catch((error) => {
  console.error(error);
  process.exit(1);
});
