// exposes native electron features to the page as window.discman
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('discman', {
  selectFolder: () => ipcRenderer.invoke('select-folder'),
  openSettings: () => ipcRenderer.invoke('open-settings'),
});
