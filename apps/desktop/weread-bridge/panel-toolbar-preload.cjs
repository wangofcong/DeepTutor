// Preload for the embedded reader's toolbar. Same trusted local page as the
// standalone bridge toolbar, wired to the panel's IPC channel plus a close
// control that hides the panel without closing any window.

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('wereadBridge', {
  init: () => ipcRenderer.invoke('weread-panel:init'),
  status: () => ipcRenderer.invoke('weread-panel:status'),
  back: () => ipcRenderer.invoke('weread-panel:back'),
  forward: () => ipcRenderer.invoke('weread-panel:forward'),
  refresh: () => ipcRenderer.invoke('weread-panel:refresh'),
  home: () => ipcRenderer.invoke('weread-panel:home'),
  send: () => ipcRenderer.invoke('weread-panel:send'),
  readClipboard: () => ipcRenderer.invoke('weread-panel:read-clipboard'),
  logout: () => ipcRenderer.invoke('weread-panel:logout'),
  openExternal: url => ipcRenderer.invoke('weread-panel:open-external', url),
  toggleFullscreen: () => ipcRenderer.invoke('weread-panel:toggle-fullscreen'),
  close: () => ipcRenderer.invoke('weread-panel:close'),
  onState: callback => {
    ipcRenderer.removeAllListeners('weread-panel:state');
    ipcRenderer.on('weread-panel:state', (_event, state) => callback(state));
  },
});
