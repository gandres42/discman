import asyncio
import json
import os
import shutil
import tempfile
import time
import traceback
from pathlib import Path
from handbrake import HandBrake
from handbrake.canceller import Canceller
from makemkv import MakeMKV, MakeMKVError
from enum import Enum
from typing import NamedTuple
from threading import Thread, Lock, Event
import eel

# disc states
class DiscState(Enum):
    NO_DISC = 0
    SCANNING_DISC = 1
    DISC_READY = 2
    INVALID_DISC = 3
    CHECKING_DISC = 4

# rip title job
class RipTitle(NamedTuple):
    title_id: int
    preset_path: str
    output_path: str

# raised when the running job is cancelled or the app is shutting down
class JobCancelled(Exception):
    pass

class DiscMan:
    # seconds between disc eject checks while a job runs
    EJECT_CHECK_INTERVAL = 1.0

    def __init__(self, device: str, raw_file_ws: str, preset_dir: str):
        self.raw_file_ws = raw_file_ws
        self.device = device
        self.makemkv = MakeMKV(device, progress_handler=self.__progress_update) # pyrefly: ignore[bad-argument-type]
        self.handbrake = HandBrake()

        # presets
        self.preset_dir = preset_dir

        # inserted disc state
        self.disc_state = DiscState.CHECKING_DISC
        self.disc_state_lock = Lock()
        self.disc_titles = None

        # job state
        self.job_queue = []
        self.job_state_description: str = 'idle'
        self.job_state_percent: float = 0.0

        # batch progress, guarded by job_lock
        self.job_lock = Lock()
        self.jobs_total = 0
        self.jobs_done = 0
        self.jobs_failed = 0
        self.job_active = False
        self.job_step = 0  # 0 = ripping, 1 = compressing
        self.current_job: RipTitle | None = None

        # temp dirs currently in use
        self.temp_dirs: set[str] = set()

        # debug msgs
        self.prev_msg = ""

        # shutdown and cancel signals, and canceller for the running handbrake job
        self.stop_event = Event()
        self.cancel_event = Event()
        self.hb_cancel: Canceller | None = None

        # time of the last disc eject check during a running job
        self.last_eject_check = 0.0

        # disc management thread
        self.manager_thread = Thread(target=self.__manager_loop, daemon=True)
        self.manager_thread.start()
        
    def __del__(self):
        self.__cleanup_temp_dirs()

    # region: helpers ---------------------------------------------------------

    def __cleanup_temp_dirs(self):
        # delete any temp dirs left over
        for d in list(self.temp_dirs):
            # retry while child processes release files
            for _ in range(10):
                shutil.rmtree(d, ignore_errors=True)
                if not os.path.exists(d): break
                time.sleep(0.2)
            self.temp_dirs.discard(d)

    def __check_cancelled(self):
        # abort the running job if cancelled or shutting down
        if self.stop_event.is_set() or self.cancel_event.is_set():
            raise JobCancelled()

    def __kill_running_processes(self):
        # kill running makemkv and handbrake processes
        self.makemkv.kill()
        if self.hb_cancel is not None: self.hb_cancel.cancel()

    def __start_step(self, step: int):
        # move the running job to its next step
        self.job_step = step
        self.__progress_update('starting', 0, 1)

    def __handle_eject(self) -> bool:
        # cancel all jobs and reset disc state if the disc was removed
        if self.__disc_present_check(): return False
        self.cancel_jobs()
        with self.disc_state_lock:
            self.disc_state = DiscState.NO_DISC
            self.disc_titles = None
        return True

    def __next_job(self) -> RipTitle | None:
        # pop the next queued job and mark it active
        with self.job_lock:
            if not self.job_queue: return None
            self.current_job = self.job_queue.pop(0)
            self.job_active = True
            self.job_step = 0
            return self.current_job

    def __finish_job(self, failed: bool):
        # mark the active job finished and clear any cancel request
        with self.job_lock:
            self.jobs_done += 1
            if failed: self.jobs_failed += 1
            self.job_active = False
            self.current_job = None
            self.cancel_event.clear()

    def __get_preset_path(self, preset_id: int) -> str:
        # look up preset path by its index in the sorted preset list
        names = self.get_presets()
        if not 0 <= preset_id < len(names):
            raise IndexError(f'preset id {preset_id} out of range (0-{len(names) - 1})')
        return str(Path(self.preset_dir) / f'{names[preset_id]}.json')

    # endregion: helpers ------------------------------------------------------

    # region: blocking disc management functions ------------------------------

    def __progress_update(self, task_description: str, progress: float, total: float):
        self.job_state_description = task_description
        self.job_state_percent = progress/total if total else 0.0

        # check for disc eject at most once per interval while a job runs
        now = time.monotonic()
        if self.job_active and not self.cancel_event.is_set() and now - self.last_eject_check >= self.EJECT_CHECK_INTERVAL:
            self.last_eject_check = now
            self.__handle_eject()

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
            self.__start_step(0)
            self.__check_cancelled()
            self.makemkv.mkv(title_id, raw_dir)
            self.__check_cancelled()
            raw_files = list(Path(raw_dir).glob('*.mkv'))
            if len(raw_files) != 1:
                raise RuntimeError(f'expected 1 ripped file in {raw_dir}, found {len(raw_files)}')

            # convert title, cancellable through hb_cancel
            self.__start_step(1)
            self.hb_cancel = Canceller()
            self.__check_cancelled()
            try:
                asyncio.run(self.handbrake.convert_title_async(
                    raw_files[0],
                    output,
                    1,
                    opts={
                        'preset_files': [preset_path],
                        'preset': preset['PresetName'],
                    },
                    progress_handler=lambda p: self.__progress_update(p.task_description, p.percent, 100),
                    cancel=self.hb_cancel,
                ))
            except BaseException:
                # remove partially written output
                output.unlink(missing_ok=True)
                raise
        finally:
            self.hb_cancel = None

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
                        'size_human': title['size_human'],
                        'length': title.get('length', ''),
                    })
                self.disc_titles = titles
                return True
            else:
                self.disc_titles = None
                return False
        except MakeMKVError:
            self.disc_titles = None
            return False

    # endregion: blocking disc management functions ---------------------------

    # region: manager thread --------------------------------------------------

    def __manager_loop(self):
        while not self.stop_event.is_set():
            job = self.get_job_state()
            new_msg = f'{self.get_disc_state()} | {job["description"]} - {job["percent"]:.2f}'
            if self.prev_msg != new_msg:
                print(new_msg)
                self.prev_msg = new_msg

            match self.disc_state:
                case DiscState.CHECKING_DISC:
                    # initial check for whether a disc is present
                    present = self.__disc_present_check()
                    with self.disc_state_lock:
                        self.disc_state = DiscState.SCANNING_DISC if present else DiscState.NO_DISC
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
                        # disc ejected mid-scan, or disc invalid
                        present = self.__disc_present_check()
                        with self.disc_state_lock:
                            self.disc_state = DiscState.INVALID_DISC if present else DiscState.NO_DISC
                case DiscState.DISC_READY:
                    # cancel everything if the disc was ejected
                    if self.__handle_eject(): continue

                    # process job queue
                    job = self.__next_job()
                    if job is None:
                        # wait before checking the queue and disc again
                        self.__progress_update("awaiting job", 0, 100)
                        time.sleep(0.5)
                        continue
                    failed = False
                    try:
                        self.__rip_title(job.title_id, job.preset_path, job.output_path)
                    except (Exception, asyncio.CancelledError):
                        # killed processes raise errors when cancelled or shutting down
                        if self.stop_event.is_set(): break
                        if not self.cancel_event.is_set():
                            traceback.print_exc()
                            failed = True
                    self.__finish_job(failed)
                case DiscState.INVALID_DISC:
                    # wait for disc eject
                    if not self.__disc_present_check():
                        with self.disc_state_lock: self.disc_state = DiscState.NO_DISC

    # endregion: manager thread -----------------------------------------------

    # region: non-blocking api access -----------------------------------------

    def get_presets(self) -> list[str]:
        preset_dir = Path(self.preset_dir)
        if not preset_dir.is_dir():
            return []
        return sorted(p.stem for p in preset_dir.glob('*.json'))

    def get_job_state(self) -> dict:
        # job description and progress as a fraction from 0 to 1
        return {
            'description': self.job_state_description,
            'percent': self.job_state_percent,
        }

    def get_disc_state(self):
        return self.disc_state

    def enqueue_title_rip(self, title_id: int, preset_id: int, output_path: str):
        job = RipTitle(title_id, self.__get_preset_path(preset_id), output_path)
        with self.job_lock:
            # start a new batch if nothing is queued or running
            if not self.job_queue and not self.job_active:
                self.jobs_total = self.jobs_done = self.jobs_failed = 0
            self.jobs_total += 1
            self.job_queue.append(job)

    def get_queue_state(self) -> dict:
        # batch progress, overall is the fraction of queued jobs finished
        with self.job_lock:
            total, done, failed = self.jobs_total, self.jobs_done, self.jobs_failed
            active, step = self.job_active, self.job_step
            current = Path(self.current_job.output_path).name if self.current_job else None
        overall = done / total if total else 0.0
        return {
            'total': total,
            'done': done,
            'failed': failed,
            'active': active,
            'step': step,
            'current': current,
            'overall': min(overall, 1.0),
        }

    def cancel_jobs(self):
        # drop queued jobs and abort the running one, returns immediately
        with self.job_lock:
            self.job_queue.clear()
            if not self.job_active: return
            self.cancel_event.set()
        self.__kill_running_processes()

    def get_disc_titles(self):
        return self.disc_titles

    def shutdown(self, timeout: float = 5.0):
        # stop manager thread and drop queued jobs
        self.stop_event.set()
        self.job_queue.clear()

        self.__kill_running_processes()
        self.manager_thread.join(timeout)

        # kill makemkv again in case one started while stopping
        self.makemkv.kill()
        self.__cleanup_temp_dirs()

    # endregion: non-blocking api access --------------------------------------

# region: eel functions -------------------------------------------------------

jack = DiscMan('/dev/sr0', './video/raw', './presets')

@eel.expose
def get_disc_state():
    global jack
    return jack.get_disc_state().name

@eel.expose
def get_job_state():
    global jack
    return jack.get_job_state()

@eel.expose
def get_disc_titles():
    global jack
    return jack.get_disc_titles()

@eel.expose
def get_presets():
    global jack
    return jack.get_presets()

@eel.expose
def enqueue_title_rip(title_id: int, preset_id: int, output_path: str):
    global jack
    return jack.enqueue_title_rip(title_id, preset_id, output_path)

@eel.expose
def get_queue_state():
    global jack
    return jack.get_queue_state()

@eel.expose
def cancel_jobs():
    global jack
    return jack.cancel_jobs()

# endregion: eel functions ----------------------------------------------------

# eel raises SystemExit when the window closes
exit_code = 0
try:
    eel.init('web')
    eel.start('index.html', mode='electron')
except KeyboardInterrupt:
    exit_code = 130
except SystemExit:
    pass
except Exception:
    traceback.print_exc()
    exit_code = 1

# stop background work before exiting
jack.shutdown()
os._exit(exit_code)