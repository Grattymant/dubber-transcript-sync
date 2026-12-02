"""DubberTranscriptSync.exe entry point.

    DubberTranscriptSync.exe                 setup window (install or change settings)
    DubberTranscriptSync.exe run             sync + rebuild report page (the scheduled task)
    DubberTranscriptSync.exe repair --date 2026-09-09
    DubberTranscriptSync.exe repair --from 2026-07-01 --to 2026-07-31
    DubberTranscriptSync.exe dashboard       rebuild the report page only
    DubberTranscriptSync.exe test            check the saved credentials against Dubber
    DubberTranscriptSync.exe status          settings (no secrets), task state, recent log
    DubberTranscriptSync.exe install --answers answers.json [--start-now]   silent install
    DubberTranscriptSync.exe uninstall [--yes]

Everything except `run` and `--version` needs an administrator command prompt,
because the settings file is readable only by Administrators and SYSTEM.
"""

import argparse
import json
import os
import sys
import traceback
from datetime import date, datetime
from pathlib import Path

from . import __version__, APP_NAME, config

LOG_NAME = "sync_log.txt"
LOG_ROTATE_BYTES = 5_000_000


class Tee:
    def __init__(self, *streams):
        self.streams = [s for s in streams if s is not None]

    def write(self, data):
        for s in self.streams:
            try:
                s.write(data)
                s.flush()
            except Exception:
                pass

    def flush(self):
        for s in self.streams:
            try:
                s.flush()
            except Exception:
                pass


def open_log(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    p = data_dir / LOG_NAME
    if p.exists() and p.stat().st_size > LOG_ROTATE_BYTES:
        old = p.with_suffix(".1.txt")
        old.unlink(missing_ok=True)
        p.rename(old)
    f = open(p, "a", encoding="utf-8")
    sys.stdout = Tee(sys.__stdout__, f)
    sys.stderr = Tee(sys.__stderr__, f)
    return f


def stamp(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}")


def load_settings(require=True):
    try:
        s = config.load()
    except Exception as e:
        if not config.config_path().exists():
            raise
        sys.exit(f"Can't read {config.config_path()} ({e}). Run this from an administrator "
                 f"command prompt, or as the scheduled task.")
    if require and s.missing():
        sys.exit("Not set up yet: missing " + ", ".join(s.missing())
                 + ". Run DubberTranscriptSync.exe with no arguments to set it up.")
    return s


def configure_modules(s):
    from . import sync, dashboard
    sync.configure(s.data_dir, s.account_id, s.region)
    try:
        sync.BACKFILL_CUTOFF_DAYS = max(1, int(s.backfill_days))
    except (TypeError, ValueError):
        pass
    dashboard.configure(s.data_dir)


def cmd_run(args):
    s = load_settings()
    f = open_log(Path(s.data_dir))
    try:
        stamp(f"{APP_NAME} {__version__} starting (settings from {s.source})")
        _refresh_programs_entry()
        _refresh_tray(s)
        configure_modules(s)
        from . import sync, dashboard
        rc = 0
        try:
            sync.sync(s.mashery_id, s.mashery_secret, s.auth_id, s.auth_token)
        except Exception as e:
            traceback.print_exc()
            stamp(f"ERROR: sync failed: {e}")
            rc = 1
        try:
            dashboard.build()
        except Exception as e:
            stamp(f"WARNING: report page not refreshed: {e}")
        from .updater import auto_update
        auto_update(s, stamp)
        return rc
    finally:
        sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
        f.close()


def _refresh_programs_entry():
    """After a self-update, keep the version in Programs & Features current."""
    try:
        from . import winsetup
        exe = Path(sys.executable)
        if getattr(sys, "frozen", False) and exe.resolve() == winsetup.installed_exe().resolve():
            winsetup.register_uninstall_entry(exe)
    except Exception:
        pass


def _refresh_tray(s):
    """Keep the tray program current after a self-update, and finish tray setup
    on PCs that were installed before the tray existed."""
    try:
        from . import winsetup
        exe = Path(sys.executable)
        if getattr(sys, "frozen", False) and exe.resolve() == winsetup.installed_exe().resolve():
            winsetup.cleanup_old_files()
            changed = winsetup.ensure_tray_current(stamp)
            if getattr(s, "tray", True) and (changed or not winsetup.tray_autostart_set()):
                winsetup.allow_users_to_start_task()
                winsetup.set_tray(True, Path(s.data_dir))
                stamp("Tray icon set up for signed-in users (shows from their next sign-in)")
    except Exception as e:
        stamp(f"WARNING: tray program not refreshed: {e}")


def cmd_update(args):
    from . import updater, winsetup
    try:
        info = updater.check()
    except Exception as e:
        print(f"Couldn't check GitHub for updates: {e}")
        return 2
    print(f"Installed: {info['current']}   Latest release: {info['latest']}")
    if not info["newer"]:
        print("Up to date.")
        return 0
    if args.check:
        print("An update is available. Run `update` (without --check) to install it.")
        return 0
    target = winsetup.installed_exe()
    if not target.exists():
        print(f"Not installed at {target}; download the new exe and run it instead.")
        return 1
    return 0 if updater.apply(info, target) else 1


def cmd_repair(args):
    from .repair import repair
    if args.date and (args.date_from or args.date_to):
        sys.exit("Use either --date or --from/--to.")
    if args.date_from:
        first = date.fromisoformat(args.date_from)
        last = date.fromisoformat(args.date_to) if args.date_to else first
    elif args.date_to:
        sys.exit("--to needs --from.")
    else:
        first = last = date.fromisoformat(args.date) if args.date else date.today()
    if first > last:
        first, last = last, first
    s = load_settings()
    configure_modules(s)
    repair(s, first, last, args.max_calls)
    return 0


def cmd_dashboard(args):
    s = load_settings(require=False)
    configure_modules(s)
    from . import dashboard
    dashboard.build()
    return 0


def cmd_test(args):
    from .winsetup import test_connection
    ok, msg = test_connection(load_settings())
    print(msg)
    return 0 if ok else 1


def cmd_status(args):
    from .winsetup import task_status
    s = load_settings(require=False)
    print(f"{APP_NAME} {__version__}")
    print(f"Settings:     {s.source} ({config.config_path()})")
    print(f"Account ID:   {s.account_id or '-'}  region {s.region}")
    print(f"Credentials:  {'all set' if not s.missing() else 'missing ' + ', '.join(s.missing())}")
    print(f"Data folder:  {s.data_dir}")
    print(f"Daily run:    {s.run_time}")
    print("Scheduled task:\n  " + task_status().replace("\n", "\n  "))
    log = Path(s.data_dir) / LOG_NAME
    if log.exists():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        print("Recent log:\n  " + "\n  ".join(lines[-8:]))
    return 0


def cmd_install(args):
    from . import winsetup
    data = json.loads(Path(args.answers).read_text(encoding="utf-8"))
    s = config.Settings(source="answers")
    for k, v in data.items():
        if hasattr(s, k) and k != "source":
            setattr(s, k, v)
    if not args.skip_test:
        ok, msg = winsetup.test_connection(s)
        print(msg)
        if not ok:
            return 1
    winsetup.install(s, copy_exe=not args.no_copy, start_now=args.start_now)
    return 0


def cmd_uninstall(args):
    from . import winsetup
    if not args.yes:
        if getattr(sys, "frozen", False) and args.gui_confirm:
            from .gui import confirm_uninstall
            confirm_uninstall()   # uninstalls itself when confirmed
            return 0
        else:
            ans = input(f"Remove {APP_NAME} (task, settings and program; transcripts are kept)? [y/N] ")
            if ans.strip().lower() not in ("y", "yes"):
                return 0
    winsetup.uninstall()
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="DubberTranscriptSync", description=APP_NAME)
    p.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("run", help="sync and rebuild the report page (used by the scheduled task)")
    r = sub.add_parser("repair", help="fetch transcripts missing for a day or range")
    r.add_argument("--date")
    r.add_argument("--from", dest="date_from")
    r.add_argument("--to", dest="date_to")
    r.add_argument("--max-calls", type=int, default=3000)
    sub.add_parser("dashboard", help="rebuild the report page")
    sub.add_parser("test", help="check the saved credentials")
    sub.add_parser("status", help="show settings, task state and recent log")
    i = sub.add_parser("install", help="silent install from an answers file")
    i.add_argument("--answers", required=True)
    i.add_argument("--start-now", action="store_true")
    i.add_argument("--skip-test", action="store_true")
    i.add_argument("--no-copy", action="store_true")
    u = sub.add_parser("uninstall", help="remove task, settings and program (keeps transcripts)")
    u.add_argument("--yes", action="store_true")
    u.add_argument("--gui-confirm", action="store_true", help=argparse.SUPPRESS)
    up = sub.add_parser("update", help="check GitHub for a newer version and install it")
    up.add_argument("--check", action="store_true", help="only report whether an update exists")
    sub.add_parser("setup", help="open the setup window")
    sub.add_parser("selftest", help=argparse.SUPPRESS)
    sub.add_parser("guismoke", help=argparse.SUPPRESS)
    sub.add_parser("wait", help=argparse.SUPPRESS)
    return p


NEEDS_ADMIN = {"repair", "dashboard", "test", "status", "install", "uninstall", "setup", "update"}


def main(argv=None):
    from . import winsetup, independent_child_env
    os.environ.update(independent_child_env())   # children never share our unpacked files
    argv = list(sys.argv[1:] if argv is None else argv)
    frozen = getattr(sys, "frozen", False)

    # Double-click (no arguments): open the setup window, elevating first.
    if not argv:
        argv = ["setup"]
    # Programs & Features "Uninstall" passes just `uninstall`: confirm in a window.
    if frozen and argv == ["uninstall"] and _owns_console():
        argv = ["uninstall", "--gui-confirm"]

    args = build_parser().parse_args(argv)
    if args.cmd == "selftest":
        from .selftest import main as selftest
        return selftest()
    if args.cmd == "wait":   # build check: a running copy for the self-update swap test
        import time
        time.sleep(15)
        return 0
    if args.cmd == "guismoke":   # build check: the setup window opens and closes
        from .gui import Setup
        w = Setup()
        w.after(1500, w.destroy)
        w.mainloop()
        print("setup window OK")
        return 0

    if args.cmd in NEEDS_ADMIN and winsetup.is_windows() and not winsetup.is_admin():
        if args.cmd in ("setup", "uninstall") and frozen:
            winsetup.relaunch_elevated(argv)
            return 0
        sys.exit("This needs an administrator command prompt (right-click Command Prompt, "
                 "Run as administrator).")

    if args.cmd == "setup":
        if frozen and _owns_console():
            _hide_console()
        from .gui import run_setup
        return run_setup()

    handler = {"run": cmd_run, "repair": cmd_repair, "dashboard": cmd_dashboard,
               "test": cmd_test, "status": cmd_status, "install": cmd_install,
               "uninstall": cmd_uninstall, "update": cmd_update}[args.cmd]
    return handler(args)


def _owns_console():
    """True when this process has its own console window (double-clicked or
    started from Explorer), false when run from an existing Command Prompt."""
    if os.name != "nt":
        return False
    import ctypes
    procs = (ctypes.c_uint * 8)()
    n = ctypes.windll.kernel32.GetConsoleProcessList(procs, 8)
    # A one-file build runs as two processes (launcher + program) sharing the console.
    own = 2 if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS") else 1
    return n <= own


def _hide_console():
    import ctypes
    hwnd = ctypes.windll.kernel32.GetConsoleWindow()
    if hwnd:
        ctypes.windll.user32.ShowWindow(hwnd, 0)


if __name__ == "__main__":
    sys.exit(main())
