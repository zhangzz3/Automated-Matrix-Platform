const { contextBridge, ipcRenderer } = require('electron');

const invoke = (channel, ...args) => ipcRenderer.invoke(channel, ...args);

const isMissingRestartAllHandler = (error) =>
  String(error?.message || error || '').includes("No handler registered for 'system:restart-all'");

const restartAllWithFallback = async () => {
  try {
    return await invoke('system:restart-all');
  } catch (error) {
    if (!isMissingRestartAllHandler(error)) {
      throw error;
    }
    return invoke('supervisor:restart-all');
  }
};

contextBridge.exposeInMainWorld('electronAPI', {
  dmNative: {
    open: (key, accountId, area, reopen) => invoke('dm-native:open', key, accountId, area, reopen),
    setBounds: (key, area) => ipcRenderer.send('dm-native:bounds', key, area),
    close: (key) => ipcRenderer.send('dm-native:close', key),
    closeAll: () => ipcRenderer.send('dm-native:close-all'),
    onFailed: (callback) => {
      if (typeof callback !== 'function') return () => {};
      const listener = (_event, payload) => callback(payload);
      ipcRenderer.on('dm-native:failed', listener);
      return () => ipcRenderer.removeListener('dm-native:failed', listener);
    }
  },
  playwright: {
    getBrowserPath: () => invoke('playwright:getBrowserPath')
  },
  browser: {
    createVisual: (url, options) => invoke('browser:createVisual', url, options),
    closeVisual: (windowId) => invoke('browser:closeVisual', windowId),
    openCreatorTab: (payload) => ipcRenderer.sendToHost('OPEN_CREATOR_TAB', payload)
  },
  session: {
    setCookies: (partition, cookies) => invoke('session:setCookies', partition, cookies)
  },
  app: {
    getInfo: () => invoke('app:getInfo')
  },
  auth: {
    notifyState: (authenticated) => ipcRenderer.sendToHost('AUTH_STATE_CHANGED', {
      authenticated: authenticated === true
    })
  },
  shell: {
    openSettings: () => ipcRenderer.sendToHost('OPEN_SETTINGS_PANEL'),
    setTheme: (theme) => ipcRenderer.sendToHost('SHELL_THEME_CHANGED', { theme })
  },
  settings: {
    get: () => invoke('settings:get'),
    update: (settings) => invoke('settings:update', settings)
  },
  browserRuntime: {
    getStatus: () => invoke('browserRuntime:getStatus'),
    install: (target) => invoke('browserRuntime:install', target),
    uninstall: (target) => invoke('browserRuntime:uninstall', target)
  },
  system: {
    restartFrontend: () => invoke('system:restart-frontend'),
    restartBackend: () => invoke('system:restart-backend'),
    restartAll: () => restartAllWithFallback(),
    restartApp: () => invoke('system:restart-app'),
    stopAll: () => invoke('system:stop-all'),
    quitApp: () => invoke('system:quit-app'),
    getStatus: () => invoke('system:get-status'),
    clearVideoData: (options) => invoke('system:clear-video-data', options)
  },
  supervisor: {
    getStatus: () => invoke('supervisor:get-status'),
    startAll: () => invoke('supervisor:start-all'),
    stopAll: () => invoke('supervisor:stop-all'),
    restartAll: () => invoke('supervisor:restart-all'),
    launchMainApp: () => invoke('supervisor:launch-main-app')
  }
});
