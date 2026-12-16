// Narrow bridge from the main DeepTutor web content to the embedded WeRead
// reader panel. This is the only preload the main content view receives, and
// it exposes no filesystem, process, shell or arbitrary IPC surface — just the
// panel's open/close/bounds/fullscreen calls and its quoted-selection events.
// All validation and the weread.qq.com whitelist live in the main process.

const { contextBridge, ipcRenderer } = require('electron');

let stateListener = null;
let commandListener = null;
let quotedListener = null;

ipcRenderer.on('desktop-weread:state', (_event, state) => {
  if (!stateListener) return;
  try {
    stateListener(state);
  } catch {
    // A renderer callback error must never break the bridge.
  }
});

ipcRenderer.on('desktop-weread:command', (_event, command) => {
  if (!commandListener) return;
  try {
    commandListener(command);
  } catch {
    // A renderer callback error must never break the bridge.
  }
});

ipcRenderer.on('desktop-weread:quoted', (_event, payload) => {
  if (!quotedListener) return;
  try {
    quotedListener(payload);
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
  setFullscreen: active =>
    ipcRenderer.invoke('desktop-weread:set-fullscreen', active === true),
  onState: callback => {
    stateListener = typeof callback === 'function' ? callback : null;
  },
  offState: () => {
    stateListener = null;
  },
  onCommand: callback => {
    commandListener = typeof callback === 'function' ? callback : null;
  },
  offCommand: () => {
    commandListener = null;
  },
  onQuoted: callback => {
    quotedListener = typeof callback === 'function' ? callback : null;
  },
  offQuoted: () => {
    quotedListener = null;
  },
});
