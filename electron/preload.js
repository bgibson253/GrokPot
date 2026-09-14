'use strict'

const { contextBridge, ipcRenderer } = require('electron')

// The UI talks to the backend over HTTP/WS; the bridge exposes host facts and
// one action: open a URL in the system browser.
contextBridge.exposeInMainWorld('agentdesk', {
  isElectron: true,
  nativeSpeech: process.platform === 'darwin' ? {
    engine: 'whisper',
    streaming: true,
    start: (id, lang, continuous) => ipcRenderer.invoke('agentdesk:speech-start', id, lang, continuous),
    stop: (id, abort) => ipcRenderer.invoke('agentdesk:speech-stop', id, abort),
    subscribe: callback => {
      const listener = (_event, data) => callback(data)
      ipcRenderer.on('agentdesk:speech-event', listener)
      return () => ipcRenderer.removeListener('agentdesk:speech-event', listener)
    },
  } : null,
  nativeVoice: process.platform === 'darwin' ? {
    speak: text => ipcRenderer.invoke('agentdesk:voice-speak', text),
    stop: () => ipcRenderer.invoke('agentdesk:voice-stop'),
  } : null,
  // Webcam pre-check for the Concierge camera button (macOS TCC); the renderer still
  // opens the device itself through getUserMedia.
  nativeCamera: process.platform === 'darwin' ? {
    access: () => ipcRenderer.invoke('agentdesk:camera-access'),
    openSettings: () => ipcRenderer.invoke('agentdesk:camera-settings'),
  } : null,
  openExternal: (url) => ipcRenderer.invoke('agentdesk:open-external', String(url)),
  platform: process.platform,
  backendPort: Number(process.env.AGENTDESK_PORT || 8765),
  versions: {
    electron: process.versions.electron,
    chrome: process.versions.chrome,
    node: process.versions.node,
  },
})
