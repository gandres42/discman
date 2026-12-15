import asyncio
import json
import os
import shutil
import tempfile
import time
import traceback
from enum import Enum
from pathlib import Path
from threading import Thread, Lock, Event
from typing import NamedTuple

import eel
from handbrake import HandBrake
from handbrake.canceller import Canceller
from makemkv import MakeMKV, MakeMKVError

import platform_support
from activation import ActivationError, MakeMKVActivation
from settings import Settings, default_path as default_settings_path

# disc states
class DiscState(Enum):
    NO_DISC = 0
    SCANNING_DISC = 1
    DISC_READY = 2
    INVALID_DISC = 3
    CHECKING_DISC = 4
    CHECKING_ACTIVATION = 5
    ACTIVATING = 6
    ACTIVATION_FAILED = 7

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
    # seconds between disc and queue checks while waiting
    POLL_INTERVAL = 0.5
    # seconds before retrying a failed activation
    ACTIVATION_RETRY_INTERVAL = 30.0
    # seconds the activating status stays up, saving the key alone is too quick to see
    ACTIVATING_MIN_DISPLAY = 1.0
    # preset picked by default for each makemkv disc type
    DISC_TYPE_PRESETS = {'BD': 'BluRay', 'DVD': 'DVD'}

    def __init__(self, device: str, settings: Settings, preset_dir: str):
        self.settings = settings
        self.device = device
        self.makemkv = MakeMKV(device, progress_handler=self.__progress_update) # pyrefly: ignore[bad-argument-type]
        self.handbrake = HandBrake(platform_support.find_handbrakecli())

        # presets
        self.preset_dir = preset_dir

        # inserted disc state
        self.disc_state = DiscState.CHECKING_ACTIVATION
        self.disc_titles = None
        self.disc_name: str | None = None
        self.disc_type: str | None = None  # makemkv disc type, 'DVD' or 'BD'

        # current step progress
        self.job_state_description: str = 'idle'
        self.job_state_percent: float = 0.0

        # job queue and batch progress, guarded by job_lock
        self.job_lock = Lock()
        self.job_queue: list[RipTitle] = []
        self.jobs_total = 0
        self.jobs_done = 0
        self.jobs_failed = 0
        self.job_active = False
        self.job_step = 0  # 0 = ripping, 1 = compressing
        self.current_job: RipTitle | None = None

        # temp dirs currently in use
        self.temp_dirs: set[str] = set()

        # shutdown and cancel signals, and canceller for the running handbrake job
        self.stop_event = Event()
        self.cancel_event = Event()
        self.hb_cancel: Canceller | None = None

        # time of the last disc eject check during a running job
        self.last_eject_check = 0.0

        # makemkv activation, and the beta key waiting to be installed
        self.activation = MakeMKVActivation()
        self.pending_key: str | None = None

        # disc management thread
        self.manager_thread = Thread(target=self.__manager_loop, daemon=True)
        self.manager_thread.start()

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
        self.disc_state = DiscState.NO_DISC
        self.disc_titles = None
        self.disc_name = None
        self.disc_type = None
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
            self.job_step = 0
            self.current_job = None
            self.cancel_event.clear()

    def __raw_file_ws(self) -> str:
        # temp dir from settings, read per job so changes apply to the next rip
        # unset uses the system temp dir: $TMPDIR, $TEMP or $TMP if set, else ~\AppData\Local\Temp on windows or /tmp on linux
        return self.settings.get()['temp_dir'] or tempfile.gettempdir()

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

    def __rip_title(self, title_id: int, preset_path: str, output_path: str):
        # load preset name
        with open(preset_path, encoding='utf-8') as f: preset_name = json.load(f)['PresetList'][0]['PresetName']

        # create output dir and unique temp dir for raw file
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        raw_file_ws = self.__raw_file_ws()
        Path(raw_file_ws).mkdir(parents=True, exist_ok=True)
        raw_dir = tempfile.mkdtemp(prefix=f'{platform_support.APP_NAME}-', dir=raw_file_ws)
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
                    title=1,
                    opts={'preset_files': [preset_path], 'preset': preset_name},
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

    def __disc_present_check(self) -> bool:
        return platform_support.disc_present(self.device)

    def __title_scan(self) -> bool:
        # clear old titles and scan disc contents
        self.disc_titles = None
        self.disc_name = None
        self.disc_type = None
        self.__progress_update('Disc found, reading titles...', 0, 1)
        try:
            disc_info = self.makemkv.info()

            # save title info if disc is valid
            print(disc_info)
            if disc_info.get('disc', {}).get('type') not in ('DVD', 'BD') or not disc_info['titles']: return False
            self.disc_titles = [{
                'id': i,
                'file_output': title['file_output'],
                'size_human': title['size_human'],
                'length': title.get('length', ''),
            } for i, title in enumerate(disc_info['titles'])]

            # disc title if the disc has one, otherwise its volume label
            disc = disc_info['disc']
            self.disc_name = disc.get('name') or disc.get('volume_name') or None
            self.disc_type = disc['type']
            return True
        except MakeMKVError:
            return False
        except Exception:
            # malformed scan output
            traceback.print_exc()
            return False

    # endregion: blocking disc management functions ---------------------------

    # region: manager thread --------------------------------------------------

    def __manager_loop(self):
        prev_msg = ''
        while not self.stop_event.is_set():
            # print state changes
            msg = f'{self.disc_state} | {self.job_state_description} - {self.job_state_percent:.2f}'
            if msg != prev_msg:
                print(msg)
                prev_msg = msg

            try:
                match self.disc_state:
                    case DiscState.CHECKING_ACTIVATION:
                        # make sure makemkv has a valid key before anything runs it
                        try:
                            self.pending_key = self.activation.key_to_install()
                            self.disc_state = DiscState.ACTIVATING if self.pending_key else DiscState.CHECKING_DISC
                        except ActivationError:
                            traceback.print_exc()
                            self.disc_state = DiscState.ACTIVATION_FAILED
                    case DiscState.ACTIVATING:
                        # install the current beta key
                        try:
                            assert self.pending_key is not None
                            self.activation.activate(self.pending_key)
                            self.pending_key = None
                            self.stop_event.wait(self.ACTIVATING_MIN_DISPLAY)
                            self.disc_state = DiscState.CHECKING_DISC
                        except ActivationError:
                            traceback.print_exc()
                            self.disc_state = DiscState.ACTIVATION_FAILED
                    case DiscState.ACTIVATION_FAILED:
                        # wait, then check again
                        self.stop_event.wait(self.ACTIVATION_RETRY_INTERVAL)
                        self.disc_state = DiscState.CHECKING_ACTIVATION
                    case DiscState.CHECKING_DISC:
                        # initial check for whether a disc is present
                        self.disc_state = DiscState.SCANNING_DISC if self.__disc_present_check() else DiscState.NO_DISC
                    case DiscState.NO_DISC:
                        # check if any disc present
                        if self.__disc_present_check(): self.disc_state = DiscState.SCANNING_DISC
                        else: self.stop_event.wait(self.POLL_INTERVAL)
                    case DiscState.SCANNING_DISC:
                        # scan disc titles
                        if self.__title_scan():
                            self.disc_state = DiscState.DISC_READY
                        else:
                            # disc ejected mid-scan, or disc invalid
                            self.disc_state = DiscState.INVALID_DISC if self.__disc_present_check() else DiscState.NO_DISC
                    case DiscState.DISC_READY:
                        # cancel everything if the disc was ejected
                        if self.__handle_eject(): continue

                        # process job queue
                        job = self.__next_job()
                        if job is None:
                            # wait before checking the queue and disc again
                            self.__progress_update('awaiting job', 0, 100)
                            self.stop_event.wait(self.POLL_INTERVAL)
                            continue
                        failed = False
                        try:
                            self.__rip_title(job.title_id, job.preset_path, job.output_path)
                        except (Exception, asyncio.CancelledError):
                            # report failures unless cancelled or shutting down
                            if self.stop_event.is_set(): break
                            if not self.cancel_event.is_set():
                                traceback.print_exc()
                                failed = True
                        self.__finish_job(failed)
                    case DiscState.INVALID_DISC:
                        # wait for disc eject
                        if not self.__disc_present_check(): self.disc_state = DiscState.NO_DISC
                        else: self.stop_event.wait(self.POLL_INTERVAL)
            except Exception:
                # report unexpected errors and retry
                traceback.print_exc()
                self.stop_event.wait(self.POLL_INTERVAL)

    # endregion: manager thread -----------------------------------------------

    # region: non-blocking api access -----------------------------------------

    def get_presets(self) -> list[str]:
        preset_dir = Path(self.preset_dir)
        if not preset_dir.is_dir():
            return []
        return sorted(p.stem for p in preset_dir.glob('*.json'))

    def get_default_preset(self) -> int | None:
        # id of the preset matching the disc type, None if there's no disc or no matching preset
        wanted = self.DISC_TYPE_PRESETS.get(self.disc_type or '')
        if wanted is None: return None
        names = [name.lower() for name in self.get_presets()]
        return names.index(wanted.lower()) if wanted.lower() in names else None

    def get_job_state(self) -> dict:
        # job description and progress as a fraction from 0 to 1
        return {
            'description': self.job_state_description,
            'percent': self.job_state_percent,
        }

    def get_disc_state(self):
        return self.disc_state

    def get_disc_titles(self):
        return self.disc_titles

    def get_disc_folder(self) -> str | None:
        # disc name made safe to use as an output folder name
        return platform_support.safe_folder_name(self.disc_name) if self.disc_name else None

    def get_default_output_dir(self) -> str | None:
        # folder named after the disc in the default output folder, None if no default is set
        root = self.settings.get()['default_output_dir']
        if not root: return None
        folder = self.get_disc_folder()
        return str(Path(root) / folder if folder else Path(root))

    def enqueue_title_rip(self, title_id: int, preset_id: int, output_dir: str, filename: str):
        # join here so the output path uses this os's separators
        if filename in ('', '.', '..') or Path(filename).name != filename:
            raise ValueError(f'invalid output filename {filename!r}')
        output_path = str(Path(output_dir) / filename)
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
            return {
                'total': self.jobs_total,
                'done': self.jobs_done,
                'failed': self.jobs_failed,
                'active': self.job_active,
                'step': self.job_step,
                'current': Path(self.current_job.output_path).name if self.current_job else None,
                'overall': self.jobs_done / self.jobs_total if self.jobs_total else 0.0,
            }

    def cancel_jobs(self):
        # drop queued jobs and abort the running one, returns immediately
        with self.job_lock:
            self.job_queue.clear()
            if not self.job_active: return
            self.cancel_event.set()
        self.__kill_running_processes()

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

# windowed builds have no console: log to a file and keep child processes from opening consoles
platform_support.redirect_output_to_log()
platform_support.hide_child_consoles()

# eel launches electron as 'electron . <url>', so the working dir must be the folder holding package.json
os.chdir(platform_support.app_dir())

# persistent user settings
user_settings = Settings(default_settings_path())

platform_support.register_makemkvcon()
jack = DiscMan(platform_support.default_device(), user_settings, str(platform_support.app_dir() / 'presets'))

# expose disc manager api
eel.expose(jack.get_job_state)
eel.expose(jack.get_disc_titles)
eel.expose(jack.get_default_output_dir)
eel.expose(jack.get_presets)
eel.expose(jack.get_default_preset)
eel.expose(jack.enqueue_title_rip)
eel.expose(jack.get_queue_state)
eel.expose(jack.cancel_jobs)

# user settings api
@eel.expose
def get_settings() -> dict:
    return user_settings.get()

@eel.expose
def save_settings(changes: dict) -> dict:
    return user_settings.update(changes)

# disc state as its name string
@eel.expose
def get_disc_state():
    return jack.get_disc_state().name

# endregion: eel functions ----------------------------------------------------

# eel raises SystemExit when the window closes
exit_code = 0
try:
    eel.init('web')
    if electron := platform_support.find_electron(): eel.browsers.set_path('electron', electron)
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