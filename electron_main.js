// Minimal Electron shell for Eel: `electron . <url>` passes the start URL as the last arg.
const { app, BrowserWindow } = require('electron');

const url = process.argv[process.argv.length - 1];

function createWindow() {
  const win = new BrowserWindow({
    width: 1000,
    height: 700,
    webPreferences: { contextIsolation: true },
  });
  win.loadURL(url);
}

app.whenReady().then(createWindow);
app.on('window-all-closed', () => app.quit());
