# platform specific lookups for the optical drive and external tools
import ctypes
import importlib
import os
import re
import shutil
import string
import subprocess
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == 'win32'
# running from a pyinstaller build rather than from source
IS_FROZEN = getattr(sys, 'frozen', False)

# windows constants
DRIVE_CDROM = 5
SEM_FAILCRITICALERRORS = 0x0001
SEM_NOOPENFILEERRORBOX = 0x8000


def _program_files() -> list[Path]:
    # program files dirs, 64 bit first
    dirs = [os.environ.get('ProgramFiles'), os.environ.get('ProgramFiles(x86)'), os.environ.get('ProgramW6432')]
    return list(dict.fromkeys(Path(d) for d in dirs if d))


def _first_existing(names: list[str], paths: list[Path]) -> str | None:
    # first executable found on PATH by name, then at a known install path
    for name in names:
        if found := shutil.which(name): return found
    for path in paths:
        if path.is_file(): return str(path)
    return None


# region: config --------------------------------------------------------------

APP_NAME = 'discman'


def config_dir() -> Path:
    # per user config dir: %APPDATA%\discman on windows, $XDG_CONFIG_HOME/discman elsewhere
    if IS_WINDOWS and (appdata := os.environ.get('APPDATA')): return Path(appdata) / APP_NAME
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / APP_NAME

# endregion: config -----------------------------------------------------------


# region: frozen build --------------------------------------------------------

def app_dir() -> Path:
    # folder holding web/, presets/ and the electron shell: the build's bundle dir, or the source dir
    if IS_FROZEN: return Path(sys._MEIPASS)  # pyrefly: ignore[missing-attribute]
    return Path(__file__).resolve().parent


def redirect_output_to_log():
    # a windowed build has no console, so send stdout and stderr to a log file instead
    if sys.stdout is not None and sys.stderr is not None: return
    log_path = config_dir() / 'discman.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, 'w', encoding='utf-8', buffering=1)  # line buffered, kept open for the app's life
    sys.stdout = sys.stderr = log


def hide_child_consoles():
    # without a console of our own, every console child (makemkvcon, HandBrakeCLI) opens a new window
    if not (IS_WINDOWS and IS_FROZEN): return
    original_init = subprocess.Popen.__init__

    def init(self, *args, creationflags: int = 0, **kwargs):
        original_init(self, *args, creationflags=creationflags | subprocess.CREATE_NO_WINDOW, **kwargs)

    subprocess.Popen.__init__ = init

# endregion: frozen build -----------------------------------------------------


# region: filenames -----------------------------------------------------------

# names windows reserves for devices, invalid as file or folder names
RESERVED_NAMES = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}


def safe_folder_name(name: str) -> str | None:
    # make a disc name usable as a folder name on any platform, None if nothing usable is left
    name = name.replace(':', ' -')  # 'Movie: Subtitle' -> 'Movie - Subtitle'
    name = re.sub(r'\s+', ' ', name)
    name = re.sub(r'[<>"/\\|?*\x00-\x1f]', '_', name).strip().rstrip('. ')
    if not name: return None

    # windows reserves device names even with an extension, so mark the part before the first dot
    stem, dot, rest = name.partition('.')
    if stem.upper() in RESERVED_NAMES: name = f'{stem}_{dot}{rest}'
    return name

# endregion: filenames --------------------------------------------------------


# region: optical drive -------------------------------------------------------

def default_device() -> str:
    # DISCMAN_DEVICE overrides the drive, otherwise use the platform default
    if device := os.environ.get('DISCMAN_DEVICE'): return device
    if not IS_WINDOWS: return '/dev/sr0'

    # first optical drive letter, e.g. 'E:'
    kernel32 = ctypes.windll.kernel32
    for letter in string.ascii_uppercase:
        if kernel32.GetDriveTypeW(f'{letter}:\\') == DRIVE_CDROM: return f'{letter}:'
    raise RuntimeError('no optical drive found, set DISCMAN_DEVICE to the drive letter (e.g. E:)')


def disc_present(device: str) -> bool:
    return _disc_present_windows(device) if IS_WINDOWS else _disc_present_posix(device)


def _disc_present_posix(device: str) -> bool:
    # try reading the first sector of the disc
    try:
        fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        return len(os.read(fd, 2048)) > 0
    except OSError:
        return False
    finally:
        os.close(fd)


def _disc_present_windows(device: str) -> bool:
    # a drive only reports volume info once a readable disc is mounted
    kernel32 = ctypes.windll.kernel32
    root = device.rstrip('\\/') + '\\'

    # suppress the 'insert a disc' error dialog while checking an empty drive
    old_mode = ctypes.c_uint()
    kernel32.SetThreadErrorMode(SEM_FAILCRITICALERRORS | SEM_NOOPENFILEERRORBOX, ctypes.byref(old_mode))
    try:
        return bool(kernel32.GetVolumeInformationW(root, None, 0, None, None, None, None, 0))
    finally:
        kernel32.SetThreadErrorMode(old_mode.value, None)

# endregion: optical drive ----------------------------------------------------


# region: makemkv registration -----------------------------------------------

# where makemkv stores its registration key: the registry on windows, a settings file elsewhere
MAKEMKV_REG_KEY = r'Software\MakeMKV'
MAKEMKV_SETTINGS_FILE = Path.home() / '.MakeMKV' / 'settings.conf'
MAKEMKV_KEY_NAME = 'app_Key'
_settings_key_line = re.compile(rf'^[ \t]*{MAKEMKV_KEY_NAME}[ \t]*=[ \t]*"([^"]*)"[ \t]*$', re.MULTILINE)


def read_makemkv_key() -> str | None:
    # registration key makemkv is using, None if none is stored
    if IS_WINDOWS:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, MAKEMKV_REG_KEY) as reg:
                value, _ = winreg.QueryValueEx(reg, MAKEMKV_KEY_NAME)
        except OSError:
            return None
        return (value.strip() or None) if isinstance(value, str) else None

    try:
        text = MAKEMKV_SETTINGS_FILE.read_text(encoding='utf-8')
    except OSError:
        return None
    match = _settings_key_line.search(text)
    return (match.group(1).strip() or None) if match else None


def write_makemkv_key(key: str):
    # store a registration key where makemkv reads it, keeping its other settings
    if IS_WINDOWS:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, MAKEMKV_REG_KEY) as reg:
            winreg.SetValueEx(reg, MAKEMKV_KEY_NAME, 0, winreg.REG_SZ, key)
        return

    # settings.conf holds one 'name = "value"' per line, replace the key line or add one
    try:
        text = MAKEMKV_SETTINGS_FILE.read_text(encoding='utf-8')
    except FileNotFoundError:
        text = ''
    line = f'{MAKEMKV_KEY_NAME} = "{key}"'
    if _settings_key_line.search(text):
        text = _settings_key_line.sub(lambda _: line, text, count=1)
    else:
        if text and not text.endswith('\n'): text += '\n'
        text += line + '\n'

    # write to a temp file then swap it in, so a crash never leaves a half written file
    MAKEMKV_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = MAKEMKV_SETTINGS_FILE.with_name(MAKEMKV_SETTINGS_FILE.name + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, MAKEMKV_SETTINGS_FILE)

# endregion: makemkv registration --------------------------------------------


# region: external tools ------------------------------------------------------

def register_makemkvcon():
    # the makemkv package only looks for makemkvcon.exe, but windows installs ship makemkvcon64.exe
    if not IS_WINDOWS: return
    found = _first_existing(
        ['makemkvcon64', 'makemkvcon'],
        [d / 'MakeMKV' / exe for d in _program_files() for exe in ('makemkvcon64.exe', 'makemkvcon.exe')],
    )
    if found is None: return
    binaries = importlib.import_module('makemkv.makemkv').MAKEMKVCON_BINARIES
    if found not in binaries: binaries.insert(0, found)


def find_handbrakecli() -> str | None:
    # HandBrakeCLI path, or None to let pyhandbrake search HANDBRAKECLI and PATH
    if not IS_WINDOWS or os.environ.get('HANDBRAKECLI'): return None
    return _first_existing(
        ['HandBrakeCLI'],
        [d / sub / 'HandBrakeCLI.exe' for d in _program_files() for sub in ('HandBrakeCLI', 'HandBrake')],
    )


def find_electron() -> str | None:
    # electron executable, or None to let eel search for it
    if IS_FROZEN and (bundled := app_dir() / 'electron' / ('electron.exe' if IS_WINDOWS else 'electron')).is_file():
        return str(bundled)
    if not IS_WINDOWS: return None
    launcher = shutil.which('electron')
    if launcher is None: return None
    launcher_path = Path(launcher)
    if launcher_path.suffix.lower() == '.exe': return launcher

    # eel can't launch the electron.bat/.cmd wrapper, resolve the real exe behind it
    bin_dir = launcher_path.parent
    for exe in (
        bin_dir.parent / 'lib' / 'electron' / 'electron.exe',  # conda-forge (pixi)
        bin_dir / 'node_modules' / 'electron' / 'dist' / 'electron.exe',  # npm
    ):
        if exe.is_file(): return str(exe)
    return None

# endregion: external tools ---------------------------------------------------
