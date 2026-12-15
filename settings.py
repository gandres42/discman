# persistent user settings, stored as json in the user's config dir
import json
import os
import tempfile
import traceback
from pathlib import Path
from threading import Lock

import platform_support

# every setting and its default, saved values of other types are ignored
DEFAULTS: dict[str, str] = {
    'default_output_dir': '',  # root folder new rips are saved under
    'temp_dir': '',  # folder for raw files while ripping
}


class Settings:
    def __init__(self, path: Path):
        self.path = path
        self.lock = Lock()
        self.values = self.__load()

    def __load(self) -> dict[str, str]:
        # defaults overlaid with any valid saved values
        values = dict(DEFAULTS)
        try:
            with open(self.path, encoding='utf-8') as f: saved = json.load(f)
        except FileNotFoundError:
            return values
        except (OSError, ValueError):
            traceback.print_exc()
            return values
        if isinstance(saved, dict):
            values.update({k: v for k, v in saved.items() if k in DEFAULTS and isinstance(v, type(DEFAULTS[k]))})
        return values

    def __write(self, values: dict[str, str]):
        # write to a temp file then swap it in, so a crash never leaves a half written file
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f: json.dump(values, f, indent=4)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self) -> dict[str, str]:
        with self.lock:
            return dict(self.values)

    def update(self, changes: dict) -> dict[str, str]:
        # validate and save changed settings, returns the full saved settings
        if not isinstance(changes, dict): raise TypeError('settings must be an object')
        for k, v in changes.items():
            if k not in DEFAULTS: raise KeyError(f'unknown setting {k!r}')
            if not isinstance(v, type(DEFAULTS[k])): raise TypeError(f'setting {k!r} must be {type(DEFAULTS[k]).__name__}')
        with self.lock:
            values = {**self.values, **{k: v.strip() if isinstance(v, str) else v for k, v in changes.items()}}
            self.__write(values)
            self.values = values
            return dict(values)


def default_path() -> Path:
    return platform_support.config_dir() / 'settings.json'
