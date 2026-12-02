"""Tray icon for signed-in users: Sync now, Open report, last/next sync, and a
notification when a sync finishes.

Runs as DubberTray.exe (a windowless build) in each user's session, started at
sign-in when setup's tray option is on. It never touches credentials: "Sync now"
starts the SYSTEM scheduled task (setup grants users permission to start it),
and status comes from Task Scheduler. "Open report" needs read access to the
data folder, like opening the file any other way.
"""

import csv
import io
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from . import APP_NAME, TASK_NAME, independent_child_env

POLL_IDLE = int(os.environ.get("DUBBERSYNC_TRAY_POLL", "60"))
POLL_RUNNING = min(5, POLL_IDLE)
CREATE_NO_WINDOW = 0x08000000
REG_KEY = r"Software\DubberTranscriptSync"


# --- data from Task Scheduler and the registry --------------------------------
def task_info():
    """Returns dict(status, last_run, last_result, next_run) or None if the task
    can't be read. Uses CSV column positions, which don't change with the
    Windows display language (the headings do)."""
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "CSV", "/V", "/NH"],
                           capture_output=True, text=True, creationflags=CREATE_NO_WINDOW, timeout=20)
    except Exception:
        return None
    if r.returncode != 0 or not r.stdout.strip():
        return None
    row = next(csv.reader(io.StringIO(r.stdout.strip().splitlines()[0])))
    # HostName, TaskName, Next Run Time, Status, Logon Mode, Last Run Time, Last Result, ...
    if len(row) < 7:
        return None
    try:
        result = int(row[6])
    except ValueError:
        result = None
    return {"next_run": row[2], "status": row[3], "last_run": row[5], "last_result": result}


def is_running(info):
    # 267009 = SCHED_S_TASK_RUNNING, reported in Last Result while a run is in progress.
    return bool(info) and (info["last_result"] == 267009 or info["status"].lower().startswith("run"))


def describe(info):
    if not info:
        return "Sync task not found"
    if is_running(info):
        return "Syncing now…"
    last = info["last_run"]
    if not last or last.startswith("11/30/1999") or last.lower().startswith("n/a"):
        return "Not synced yet"
    res = info["last_result"]
    return f"Last sync {last}" + ("" if res == 0 else f" (failed, code {res})")


def data_dir():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            return Path(winreg.QueryValueEx(k, "DataDir")[0])
    except OSError:
        return None


def main_exe():
    return Path(sys.executable).with_name("DubberTranscriptSync.exe")


# --- icon image ---------------------------------------------------------------
def make_image(size=64, busy=False):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 64
    d.rounded_rectangle((2 * s, 2 * s, 62 * s, 62 * s), radius=14 * s,
                        fill=(214, 120, 30, 255) if busy else (42, 120, 214, 255))
    bars = [14, 26, 40, 22, 34, 18]
    w = 5 * s
    gap = (52 * s - len(bars) * w) / (len(bars) - 1)
    for i, h in enumerate(bars):
        x = 6 * s + i * (w + gap)
        h *= s
        d.rounded_rectangle((x, 32 * s - h / 2, x + w, 32 * s + h / 2), radius=w / 2, fill="white")
    return img


# --- single instance ----------------------------------------------------------
_mutex = None


def already_running(wait_seconds=15):
    """True if another tray is running in this session. Waits a little first,
    because after an update the old tray starts the new one and then exits."""
    global _mutex
    import ctypes
    k32 = ctypes.windll.kernel32
    deadline = time.time() + wait_seconds
    while True:
        h = k32.CreateMutexW(None, False, "Local\\DubberTranscriptSyncTray")
        if k32.GetLastError() != 183:   # ERROR_ALREADY_EXISTS
            _mutex = h
            return False
        k32.CloseHandle(h)
        if time.time() >= deadline:
            return True
        time.sleep(0.5)


# --- the tray -----------------------------------------------------------------
class Tray:
    def __init__(self):
        import pystray
        self.pystray = pystray
        self.info = task_info()
        self.was_running = is_running(self.info)
        self.exe_mtime = self._mtime()
        self.stop = threading.Event()
        M = pystray.MenuItem
        self.icon = pystray.Icon(
            "DubberTranscriptSync", make_image(busy=self.was_running), self._tooltip(),
            menu=pystray.Menu(
                M("Open report", self.open_report, default=True),
                M(lambda _: "Syncing…" if is_running(self.info) else "Sync now", self.sync_now,
                  enabled=lambda _: self.info is not None and not is_running(self.info)),
                pystray.Menu.SEPARATOR,
                M(lambda _: describe(self.info), None, enabled=False),
                M(lambda _: f"Next sync {self.info['next_run']}" if self.info else "Next sync unknown",
                  None, enabled=False),
                pystray.Menu.SEPARATOR,
                M("Settings…", self.settings),
                M("Open data folder", self.open_folder),
                M("Exit", self.exit),
            ))

    def _mtime(self):
        try:
            return os.stat(sys.executable).st_mtime
        except OSError:
            return None

    def _tooltip(self):
        return f"{APP_NAME}\n{describe(self.info)}"[:127]

    def refresh(self):
        self.info = task_info()
        running = is_running(self.info)
        if self.was_running and not running and self.info:
            ok = self.info["last_result"] == 0
            self.notify("Sync finished. The report page is up to date." if ok else
                        f"Sync finished with an error (code {self.info['last_result']}). "
                        "Details are in sync_log.txt in the data folder.")
        if running != self.was_running:
            self.icon.icon = make_image(busy=running)
        self.was_running = running
        self.icon.title = self._tooltip()
        self.icon.update_menu()

    def poll(self):
        while not self.stop.wait(POLL_RUNNING if self.was_running else POLL_IDLE):
            if self._mtime() != self.exe_mtime:   # updated: restart on the new version
                time.sleep(3)
                try:
                    subprocess.Popen([sys.executable], close_fds=True)
                finally:
                    self.exit()
                return
            try:
                self.refresh()
            except Exception:
                pass

    def notify(self, msg):
        try:
            self.icon.notify(msg, APP_NAME)
        except Exception:
            pass

    # --- menu actions ---
    def sync_now(self, *_):
        r = subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME], capture_output=True, text=True,
                           creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            self.notify("Couldn't start a sync. Ask your IT support to allow it "
                        "(re-run setup to grant permission).")
            return
        self.notify("Sync started. You'll get a message when it's finished.")
        time.sleep(2)
        self.was_running = True
        self.refresh()

    def open_report(self, *_):
        d = data_dir()
        page = d / "call_dashboard.html" if d else None
        try:
            if not page or not page.exists():
                raise FileNotFoundError
            os.startfile(str(page))
        except PermissionError:
            self.notify("You don't have access to the call report. Ask your IT support to add you as a viewer.")
        except (FileNotFoundError, OSError):
            self.notify("The call report isn't available yet, or you don't have access to it.")

    def open_folder(self, *_):
        d = data_dir()
        try:
            os.startfile(str(d))
        except Exception:
            self.notify("You don't have access to the data folder.")

    def settings(self, *_):
        try:
            os.startfile(str(main_exe()))   # asks for administrator rights
        except Exception:
            self.notify("Settings need administrator rights.")

    def exit(self, *_):
        self.stop.set()
        self.icon.stop()

    def run(self):
        threading.Thread(target=self.poll, daemon=True).start()

        def ready(icon):
            icon.visible = True
            marker = os.environ.get("DUBBERSYNC_TRAY_READY_FILE")   # build test hook
            if marker:
                env = ",".join(sorted(k for k in os.environ if k.startswith(("_PYI", "_MEI", "PYINSTALLER"))))
                Path(marker).write_text(f"{os.getpid()} {datetime.now().isoformat()} MEI={getattr(sys, '_MEIPASS', '')} ENV={env}")
        self.icon.run(setup=ready)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--selftest" in argv or "--selftest-task" in argv:   # build checks; no icon shown
        make_image()
        t = Tray()
        if "--selftest-task" in argv and t.info is None:
            return 3          # the sync task can't be read by this user
        return 0
    if os.name != "nt":
        return 0
    # Everything this process starts (Settings, a restarted tray) is a separate program.
    if already_running():
        return 0
    Tray().run()
    return 0
