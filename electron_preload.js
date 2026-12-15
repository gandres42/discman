// exposes native electron features to the page as window.autorip
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('autorip', {
  selectFolder: () => ipcRenderer.invoke('select-folder'),
  openSettings: () => ipcRenderer.invoke('open-settings'),
});
