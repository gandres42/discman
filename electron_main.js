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
    height: 600,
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

// settings dialog, a single modal window over the window that opened it
let settingsWin = null;
ipcMain.handle('open-settings', (event) => {
  if (settingsWin) {
    settingsWin.focus();
    return;
  }
  const parent = BrowserWindow.fromWebContents(event.sender);
  settingsWin = new BrowserWindow({
    parent,
    modal: true,
    width: 460,
    height: 172,
    useContentSize: true,
    resizable: false,
    minimizable: false,
    maximizable: false,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'electron_preload.js'),
    },
  });
  // show on first paint, or once loaded if ready-to-show never fires (linux)
  const showSettings = () => {
    if (settingsWin && !settingsWin.isVisible()) settingsWin.show();
  };
  settingsWin.once('ready-to-show', showSettings);
  settingsWin.webContents.once('did-finish-load', showSettings);
  settingsWin.on('closed', () => { settingsWin = null; });
  // served by the same eel server as the page that opened it
  settingsWin.loadURL(new URL('settings.html', event.sender.getURL()).href);
});

// remove the default file/edit/view menu bar
Menu.setApplicationMenu(null);

app.whenReady().then(createWindow);
