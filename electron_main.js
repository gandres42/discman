// Minimal Electron shell for Eel: `electron . <url>` passes the start URL as the last arg.
const { app, BrowserWindow, dialog, ipcMain, Menu } = require('electron');
const path = require('path');

const url = process.argv[process.argv.length - 1];

function createWindow() {
  const win = new BrowserWindow({
    width: 1000,
    height: 700,
    webPreferences: {
      contextIsolation: true,
      preload: path.join(__dirname, 'electron_preload.js'),
    },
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
app.on('window-all-closed', () => app.quit());
