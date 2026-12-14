// Preload for the bridge toolbar — a trusted local page owned by the shell.
// Exposes the small capture/navigation API the toolbar needs. All network and
// clipboard access stays in the main process; the toolbar never talks to the
// weread.qq.com page or to the backend directly.

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('wereadBridge', {
  init: () => ipcRenderer.invoke('weread-bridge:init'),
  status: () => ipcRenderer.invoke('weread-bridge:status'),
  back: () => ipcRenderer.invoke('weread-bridge:back'),
  forward: () => ipcRenderer.invoke('weread-bridge:forward'),
  refresh: () => ipcRenderer.invoke('weread-bridge:refresh'),
  home: () => ipcRenderer.invoke('weread-bridge:home'),
  send: () => ipcRenderer.invoke('weread-bridge:send'),
  readClipboard: () => ipcRenderer.invoke('weread-bridge:read-clipboard'),
  logout: () => ipcRenderer.invoke('weread-bridge:logout'),
  openExternal: url => ipcRenderer.invoke('weread-bridge:open-external', url),
  onState: callback => {
    ipcRenderer.on('weread-bridge:state', (_event, state) => callback(state));
  },
});
