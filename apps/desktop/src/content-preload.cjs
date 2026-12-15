// Narrow bridge from the main DeepTutor web content to the embedded WeRead
// reader panel. This is the only preload the main content view receives, and
// it exposes no filesystem, process, shell or arbitrary IPC surface — just the
// panel's open/close/bounds calls. All validation and the weread.qq.com
// whitelist live in the main process.

const { contextBridge, ipcRenderer } = require('electron');

let stateListener = null;

ipcRenderer.on('desktop-weread:state', (_event, state) => {
  if (!stateListener) return;
  try {
    stateListener(state);
  } catch {
    // A renderer callback error must never break the bridge.
  }
});

contextBridge.exposeInMainWorld('desktopWeread', {
  available: true,
  open: options => ipcRenderer.invoke('desktop-weread:open', options),
  setBounds: bounds => ipcRenderer.send('desktop-weread:set-bounds', bounds),
  close: () => ipcRenderer.invoke('desktop-weread:close'),
  status: () => ipcRenderer.invoke('desktop-weread:status'),
  onState: callback => {
    stateListener = typeof callback === 'function' ? callback : null;
  },
  offState: () => {
    stateListener = null;
  },
});
