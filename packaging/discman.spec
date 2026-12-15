# pyinstaller spec for the portable windows build, run it with `pixi run build`
# output: dist/DiscMan/ (DiscMan.exe + _internal/) and dist/DiscMan-<version>-win64.zip
import os
import shutil
import tomllib
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).parent
NAME = 'DiscMan'
VERSION = tomllib.loads((ROOT / 'pixi.toml').read_text(encoding='utf-8'))['workspace']['version']
# folder next to the exe holding everything else, sys._MEIPASS at runtime
CONTENTS_DIR = '_internal'

# electron runtime from the pixi env, conda-forge installs it under Library/lib/electron on windows
ELECTRON_DIR = Path(os.environ['CONDA_PREFIX']) / 'Library' / 'lib' / 'electron'
# chromium falls back to en-US for any other ui language, so the other ~50MB of locales can go
KEEP_LOCALES = {'en-US.pak'}

a = Analysis(
    [str(ROOT / 'main.py')],
    pathex=[str(ROOT)],
    datas=[
        (str(ROOT / 'web'), 'web'),
        (str(ROOT / 'presets'), 'presets'),
        # electron shell, launched as 'electron . <url>' from the contents dir
        (str(ROOT / 'package.json'), '.'),
        (str(ROOT / 'electron_main.js'), '.'),
        (str(ROOT / 'electron_preload.js'), '.'),
        # eel.js, which eel serves to the pages
        *collect_data_files('eel'),
    ],
    # eel imports its websocket plugin in a way pyinstaller can't follow
    hiddenimports=['bottle_websocket'],
    # pulled in by dependencies but never used
    excludes=['tkinter', '_testcapi', '_testinternalcapi', '_testlimitedcapi'],
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    exclude_binaries=True,
    name=NAME,
    console=False,
    upx=False,
    contents_directory=CONTENTS_DIR,
)

COLLECT(exe, a.binaries, a.datas, name=NAME, upx=False)

# region: post build ----------------------------------------------------------

dist_dir = Path(DISTPATH) / NAME


def skip_locales(folder: str, names: list[str]) -> list[str]:
    return [n for n in names if Path(folder).name == 'locales' and n not in KEEP_LOCALES]


# copied after COLLECT so pyinstaller doesn't scan the ~250MB electron binaries for dependencies
# plain copy, not copy2: conda files are stamped 1970 and zip can't store dates before 1980
shutil.copytree(ELECTRON_DIR, dist_dir / CONTENTS_DIR / 'electron', ignore=skip_locales, copy_function=shutil.copy)

# zip the folder for distribution: unzip anywhere and run DiscMan.exe
shutil.make_archive(str(Path(DISTPATH) / f'{NAME}-{VERSION}-win64'), 'zip', DISTPATH, NAME)

# endregion: post build -------------------------------------------------------
