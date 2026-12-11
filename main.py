import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from handbrake import HandBrake
from makemkv import MakeMKV, MakeMKVError
from enum import Enum
from typing import NamedTuple
from threading import Thread, Lock

# disc states
class DiscState(Enum):
    NO_DISC = 0
    SCANNING_DISC = 1
    DISC_READY = 2
    INVALID_DISC = 3

# rip title job
class RipTitle(NamedTuple):
    title_id: int
    preset_path: str
    output_path: str

class DiscMan:
    def __init__(self, device: str, raw_file_ws: str):
        self.raw_file_ws = raw_file_ws
        self.device = device
        self.makemkv = MakeMKV(device, progress_handler=self.__progress_update) # pyrefly: ignore[bad-argument-type]
        self.handbrake = HandBrake()

        # inserted disc state
        self.disc_state = DiscState.NO_DISC
        self.disc_state_lock = Lock()
        self.disc_titles = None

        # job state
        self.job_queue = []
        self.job_state_description: str = 'idle'
        self.job_state_percent: float = 0.0

        # temp dirs currently in use
        self.temp_dirs: set[str] = set()

        # disc management thread
        self.manager_thread = Thread(target=self.__manager_loop, daemon=True)
        self.manager_thread.start()

    def __del__(self):
        # delete any temp dirs left over
        for d in list(self.temp_dirs):
            # retry while child processes release files
            for _ in range(10):
                shutil.rmtree(d, ignore_errors=True)
                if not os.path.exists(d): break
                time.sleep(0.2)
            self.temp_dirs.discard(d)

    # region: disc management functions ---------------------------------------

    def __progress_update(self, task_description: str, progress: float, total: float):
        self.job_state_description = task_description
        self.job_state_percent = progress/total

    def __rip_title(self, title_id: int, preset_path: str, output_path: str) -> Path:
        # load preset
        with open(preset_path) as f: preset = json.load(f)['PresetList'][0]

        # create output dir if needed
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)

        # create temp workspace if needed
        ws = Path(self.raw_file_ws)
        ws.mkdir(parents=True, exist_ok=True)

        # create unique temp dir for raw file
        raw_dir = tempfile.mkdtemp(dir=ws)
        self.temp_dirs.add(raw_dir)
        try:
            # rip title
            self.makemkv.mkv(title_id, raw_dir)
            raw_files = list(Path(raw_dir).glob('*.mkv'))
            if len(raw_files) != 1:
                raise RuntimeError(f'expected 1 ripped file in {raw_dir}, found {len(raw_files)}')

            # convert title
            self.handbrake.convert_title(
                raw_files[0],
                output,
                1,
                opts={
                    'preset_files': [preset_path],
                    'preset': preset['PresetName'],
                },
                progress_handler=lambda p: self.__progress_update(p.task_description, p.percent, 100),
            )
        finally:
            # delete this job's temp dir
            shutil.rmtree(raw_dir, ignore_errors=True)
            self.temp_dirs.discard(raw_dir)

        return output

    def __disc_present_check(self):
        try:
            fd = os.open(self.device, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
        except OSError:
            return False
        try:
            return len(os.read(fd, 2048)) > 0
        except OSError:
            return False
        finally:
            os.close(fd)

    def __title_scan(self) -> bool:
        try:
            # scan disc contents
            disc_info = self.makemkv.info()

            # save title info if disc is valid
            if disc_info.get('disc', {}).get('type') in ('DVD', 'BD') and len(disc_info['titles']) > 0:
                titles = []
                for i, title in enumerate(disc_info['titles']):
                    titles.append({
                        'id': i,
                        'file_output': title['file_output'],
                        'size_human': title['size_human']
                    })
                self.disc_titles = titles
                return True
            else:
                self.disc_titles = None
                return False
        except MakeMKVError:
            self.disc_titles = None
            return False

    # endregion: disc management functions ------------------------------------

    # region: manager thread --------------------------------------------------

    def __manager_loop(self):
        while True:
            match self.disc_state:
                case DiscState.NO_DISC:
                    # check if any disc present
                    if self.__disc_present_check():
                        with self.disc_state_lock:
                            self.disc_state = DiscState.SCANNING_DISC
                case DiscState.SCANNING_DISC:
                    # scan disc titles
                    if self.__title_scan():
                        # save titles switch to processing queue
                        with self.disc_state_lock: self.disc_state = DiscState.DISC_READY
                    else:
                        # stop if disc invalid
                        with self.disc_state_lock: self.disc_state = DiscState.INVALID_DISC
                case DiscState.DISC_READY:
                    # process job queue
                    if len(self.job_queue) > 0:
                        job = self.job_queue.pop(0)
                        if isinstance(job, RipTitle):
                            self.__rip_title(job.title_id, job.preset_path, job.output_path)
                    else:
                        self.__progress_update("awaiting job", 0, 100)
                case DiscState.INVALID_DISC:
                    # wait for disc eject
                    if not self.__disc_present_check():
                        with self.disc_state_lock: self.disc_state = DiscState.SCANNING_DISC

    # endregion: manager thread -----------------------------------------------

    # region: api access ------------------------------------------------------

    def job_state(self):
        return f'{self.job_state_description} - {self.job_state_percent:.2f}'

    def enqueue_title_rip(self, title_id: int, preset_path: str, output_path: str):
        self.job_queue.append(RipTitle(title_id, preset_path, output_path))

    # endregion: api access ---------------------------------------------------

if __name__ == '__main__':
    jack = DiscMan('/dev/sr0', './video/raw')
    jack.enqueue_title_rip(1, './presets/my1080.json', './video/converted/title1.mkv')
    
    last_msg = ""
    try:
        while True:
            time.sleep(0.5)
            new_msg = jack.job_state()
            if new_msg != last_msg:
                print(new_msg)
                last_msg = new_msg
    except KeyboardInterrupt:
        jack.__del__()
        os._exit(130)