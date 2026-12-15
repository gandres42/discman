// Minimal Electron shell for Eel: `electron . <url>` passes the start URL as the last arg.
const { app, BrowserWindow, dialog, ipcMain, Menu } = require('electron');
const path = require('path');

const url = process.argv[process.argv.length - 1];

// chromium net error code, and how long to keep retrying the initial page load
const ERR_CONNECTION_REFUSED = -102;
const LOAD_RETRY_MS = 250;
const MAX_LOAD_RETRIES = 40;

function createWindow() {
  const win = new BrowserWindow({
    width: 700,
    height: 500,
    webPreferences: {
      preload: path.join(__dirname, 'electron_preload.js'),
    },
  });
  // eel launches electron before its server is listening, so retry until it answers
  let retries = 0;
  win.webContents.on('did-fail-load', (event, errorCode, errorDescription, validatedURL, isMainFrame) => {
    if (isMainFrame && errorCode === ERR_CONNECTION_REFUSED && retries++ < MAX_LOAD_RETRIES) {
      setTimeout(() => win.loadURL(url), LOAD_RETRY_MS);
    }
  });
  win.loadURL(url);
}

// native folder picker, returns the chosen path or null if cancelled
ipcMain.handle('select-folder', async (event) => {
  const win = BrowserWindow.fromWebContents(event.sender);
  const result = await dialog.showOpenDialog(win, {
    properties: ['openDirectory', 'createDirectory'],
  });
  return result.canceled ? null : result.filePaths[0];
});

// remove the default file/edit/view menu bar
Menu.setApplicationMenu(null);

app.whenReady().then(createWindow);
