"""Install, reconfigure and uninstall on Windows: folders, permissions,
encrypted settings, the scheduled task and the Programs & Features entry.
Used by both the setup window and the silent `install` command."""

import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

import requests

from . import APP_NAME, EXE_NAME, TASK_NAME, TRAY_EXE, __version__, config

SID_SYSTEM = "*S-1-5-18"
SID_ADMINS = "*S-1-5-32-544"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\DubberTranscriptSync"
APP_KEY = r"Software\DubberTranscriptSync"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "DubberTranscriptSync"
CREATE_NO_WINDOW = 0x08000000


def is_windows():
    return os.name == "nt"


def is_admin():
    if not is_windows():
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    import ctypes
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_elevated(args):
    """Start this program again with a UAC prompt. Returns True if launched."""
    import ctypes
    exe = sys.executable
    params = subprocess.list2cmdline(args if getattr(sys, "frozen", False) else [sys.argv[0]] + args)
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    return rc > 32


def install_dir():
    base = os.environ.get("ProgramFiles") or r"C:\Program Files"
    return Path(base) / "DubberTranscriptSync"


def installed_exe():
    return install_dir() / EXE_NAME


def resource(name):
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent.parent / "packaging"))
    p = base / name
    return p if p.exists() else Path(__file__).resolve().parent.parent.parent / "packaging" / name


def _run(cmd, check=True):
    kw = {"capture_output": True, "text": True}
    if is_windows():
        kw["creationflags"] = CREATE_NO_WINDOW
    r = subprocess.run(cmd, **kw)
    if check and r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed ({r.returncode}): {(r.stderr or r.stdout).strip()}")
    return r


# --- connection test -------------------------------------------------------
def test_connection(s):
    """Returns (ok, message). Checks the token exchange, then that the account
    ID is reachable with those credentials."""
    missing = s.missing()
    if missing:
        return False, "Fill in: " + ", ".join(m.replace("_", " ") for m in missing)
    base = f"https://api.dubber.net/{s.region or 'au'}/v1"
    try:
        r = requests.post(f"{base}/token", data={
            "client_id": s.mashery_id, "client_secret": s.mashery_secret,
            "username": s.auth_id, "password": s.auth_token, "grant_type": "password"},
            timeout=30)
    except requests.RequestException as e:
        return False, f"Couldn't reach api.dubber.net ({e.__class__.__name__}). Check the internet connection and firewall."
    if r.status_code != 200:
        hint = ("Check the API key and secret (developer.dubber.net)"
                if r.status_code in (401, 403) and "client" in r.text.lower()
                else "Check the API key/secret and the Auth ID/Auth Token")
        return False, f"Dubber rejected the credentials (HTTP {r.status_code}). {hint}."
    try:
        token = r.json()["access_token"]
    except Exception:
        return False, "Dubber's token response wasn't understood."
    try:
        r2 = requests.get(f"{base}/accounts/{s.account_id}/recordings",
                          headers={"Authorization": f"Bearer {token}"},
                          params={"count": 1}, timeout=30)
    except requests.RequestException as e:
        return False, f"Signed in, but the recordings check failed ({e.__class__.__name__})."
    if r2.status_code == 404:
        return False, f"Signed in, but account ID '{s.account_id}' wasn't found."
    if r2.status_code in (401, 403):
        return False, (f"Signed in, but these credentials can't read recordings for "
                       f"'{s.account_id}' (HTTP {r2.status_code}). Check Premium API access.")
    if r2.status_code != 200:
        return False, f"Signed in, but the recordings check returned HTTP {r2.status_code}."
    recs = r2.json().get("recordings", [])
    newest = recs[0].get("start_time") if recs else None
    return True, "Connected." + (f" Newest recording: {newest}." if newest else " No recordings yet.")


# --- permissions -------------------------------------------------------------
def lock_down(path: Path, viewers=""):
    """SYSTEM and Administrators get full control, named viewers get read;
    everyone else loses access. Inheritance from the parent is removed."""
    if not is_windows():
        return
    # 1. The folder itself: explicit, inheritable permissions only.
    cmd = ["icacls", str(path), "/inheritance:r",
           "/grant:r", f"{SID_SYSTEM}:(OI)(CI)F",
           "/grant:r", f"{SID_ADMINS}:(OI)(CI)F"]
    for v in [x.strip() for x in viewers.split(",") if x.strip()]:
        cmd += ["/grant:r", f"{v}:(OI)(CI)RX"]
    _run(cmd)
    # 2. Anything already inside: drop its own permissions and inherit the
    #    folder's. (Applying step 1 recursively would strip files bare.)
    if any(path.iterdir()):
        _run(["icacls", str(path / "*"), "/reset", "/T", "/C", "/Q"])


# --- scheduled task ----------------------------------------------------------
def task_xml(exe: Path, data_dir: Path, run_time: str) -> str:
    hh, mm = (int(x) for x in run_time.split(":"))
    start = f"{date.today().isoformat()}T{hh:02d}:{mm:02d}:00"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>{escape(APP_NAME)}</Author>
    <Description>Daily Dubber transcript sync and report page rebuild. Installed by {escape(APP_NAME)} {__version__}.</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-18</UserId>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT6H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(exe))}</Command>
      <Arguments>run</Arguments>
      <WorkingDirectory>{escape(str(data_dir))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def register_task(exe: Path, data_dir: Path, run_time: str):
    xml_path = config.program_data_dir() / "task.xml"
    xml_path.write_text(task_xml(exe, data_dir, run_time), encoding="utf-16")
    try:
        _run(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml_path), "/F"])
    finally:
        xml_path.unlink(missing_ok=True)


def task_status():
    if not is_windows():
        return "not Windows"
    r = _run(["schtasks", "/Query", "/TN", TASK_NAME, "/V", "/FO", "LIST"], check=False)
    if r.returncode != 0:
        return "not installed"
    keep = ("Status:", "Next Run Time:", "Last Run Time:", "Last Result:", "Task To Run:")
    return "\n".join(l.strip() for l in r.stdout.splitlines() if l.strip().startswith(keep))


# --- Programs & Features entry ------------------------------------------------
def register_uninstall_entry(exe: Path):
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, UNINSTALL_KEY, 0,
                            winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY) as k:
        for name, val in [("DisplayName", APP_NAME), ("DisplayVersion", __version__),
                          ("Publisher", "XRX Business Centre"),
                          ("InstallLocation", str(exe.parent)),
                          ("DisplayIcon", str(exe)),
                          ("UninstallString", f'"{exe}" uninstall'),
                          ("ModifyPath", f'"{exe}"')]:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, val)
        winreg.SetValueEx(k, "NoRepair", 0, winreg.REG_DWORD, 1)


def remove_uninstall_entry():
    import winreg
    try:
        winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, UNINSTALL_KEY, winreg.KEY_WOW64_64KEY, 0)
    except FileNotFoundError:
        pass


# --- files that may be in use -------------------------------------------------
def replace_file(src: Path, target: Path):
    """Put src at target even if target is running: Windows lets a running exe
    be renamed, so the old one moves to .old (cleaned up later)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    new = target.with_name(target.name + ".new")
    shutil.copy2(src, new)
    if target.exists():
        old = target.with_name(target.name + ".old")
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass
        if old.exists():
            old = target.with_name(f"{target.name}.{os.getpid()}.old")
        os.replace(target, old)
    os.replace(new, target)


def same_file(a: Path, b: Path):
    try:
        return a.stat().st_size == b.stat().st_size and a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def cleanup_old_files():
    for p in install_dir().glob("*.old"):
        try:
            p.unlink()
        except OSError:
            pass


def tray_exe():
    return install_dir() / TRAY_EXE


def ensure_tray_current(log=print):
    """After a self-update the bundled tray may be newer than the installed one.
    Running trays notice the file change and restart on the new version."""
    src = resource(TRAY_EXE)
    if not src.exists() or not installed_exe().exists():
        return False
    if tray_exe().exists() and same_file(src, tray_exe()):
        return False
    if tray_exe().exists() and not _tray_restart_safe():
        # Trays from 1.0.7 and earlier restart themselves in a way that crashes
        # the new copy. Close them instead; they come back at next sign-in.
        stop_tray_processes()
        log("Closed running tray icons from an older version; they reappear at next sign-in")
    replace_file(src, tray_exe())
    _mark_tray_restart_safe()
    log(f"Updated {TRAY_EXE}")
    return True


def _tray_restart_safe():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, APP_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            return winreg.QueryValueEx(k, "TrayRestartSafe")[0] == 1
    except OSError:
        return False


def _mark_tray_restart_safe():
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, APP_KEY, 0,
                            winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY) as k:
        winreg.SetValueEx(k, "TrayRestartSafe", 0, winreg.REG_DWORD, 1)


def _powershell(script, check=True):
    return _run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-Command", script], check=check)


def allow_users_to_start_task():
    """Let signed-in users start (and read the status of) the sync task, so the
    tray's Sync now works without admin rights. They can't change or delete it."""
    _powershell(
        "$s=New-Object -ComObject Schedule.Service;$s.Connect();"
        f"$t=$s.GetFolder('\\').GetTask('{TASK_NAME}');"
        "$sd=$t.GetSecurityDescriptor(4);"
        "if($sd -notmatch ';;;AU\\)'){$t.SetSecurityDescriptor($sd+'(A;;GRGX;;;AU)',0)}")


def start_menu_shortcut():
    base = os.environ.get("ProgramData") or r"C:\ProgramData"
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{APP_NAME}.lnk"


def set_tray(enabled: bool, data_dir: Path):
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, APP_KEY, 0,
                            winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY) as k:
        winreg.SetValueEx(k, "DataDir", 0, winreg.REG_SZ, str(data_dir))
        winreg.SetValueEx(k, "Version", 0, winreg.REG_SZ, __version__)
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, RUN_KEY, 0,
                            winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY) as k:
        if enabled:
            winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, f'"{tray_exe()}"')
        else:
            try:
                winreg.DeleteValue(k, RUN_VALUE)
            except FileNotFoundError:
                pass
    lnk = start_menu_shortcut()
    if enabled:
        ps_lnk = str(lnk).replace("'", "''")
        ps_exe = str(tray_exe()).replace("'", "''")
        _powershell(f"$w=New-Object -ComObject WScript.Shell;$l=$w.CreateShortcut('{ps_lnk}');"
                    f"$l.TargetPath='{ps_exe}';$l.Description='Sync now and open the call report';$l.Save()")
    else:
        lnk.unlink(missing_ok=True)
        stop_tray_processes()


def tray_autostart_set():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RUN_KEY, 0,
                            winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            winreg.QueryValueEx(k, RUN_VALUE)
            return True
    except OSError:
        return False


def stop_tray_processes():
    _powershell(f"Get-CimInstance Win32_Process -Filter \"Name='{TRAY_EXE}'\" | "
                "Invoke-CimMethod -MethodName Terminate | Out-Null", check=False)


def start_tray_for_current_user():
    """Start the tray in the signed-in user's normal (not elevated) session."""
    if tray_exe().exists():
        subprocess.Popen(["explorer.exe", str(tray_exe())], creationflags=CREATE_NO_WINDOW)


def remove_app_keys():
    import winreg
    for hive_key, value in ((RUN_KEY, RUN_VALUE), (APP_KEY, None)):
        try:
            if value:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, hive_key, 0,
                                    winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY) as k:
                    winreg.DeleteValue(k, value)
            else:
                winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, hive_key, winreg.KEY_WOW64_64KEY, 0)
        except FileNotFoundError:
            pass


# --- install / uninstall ------------------------------------------------------
def install(s, *, copy_exe=True, start_now=False, start_tray=False, log=print):
    """Apply settings. Safe to run again to change settings."""
    if not is_windows():
        raise RuntimeError("Install only runs on Windows.")
    hh, mm = s.run_time.split(":")
    if not (0 <= int(hh) < 24 and 0 <= int(mm) < 60):
        raise ValueError("Daily run time must be HH:MM, 24-hour.")

    data_dir = Path(s.data_dir)
    log(f"Creating data folder {data_dir}")
    (data_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    example = resource("tag_rules_example.json")
    if example.exists() and not (data_dir / "tag_rules_example.json").exists():
        shutil.copy(example, data_dir / "tag_rules_example.json")
    if s.restrict_data:
        log("Restricting data folder to SYSTEM, Administrators"
            + (f" and {s.viewers}" if s.viewers.strip() else ""))
        lock_down(data_dir, s.viewers)

    log("Saving encrypted settings")
    config.save(s)
    lock_down(config.program_data_dir())

    exe = Path(sys.executable)
    if copy_exe and getattr(sys, "frozen", False):
        target = installed_exe()
        if exe.resolve() != target.resolve():
            log(f"Copying program to {target}")
            replace_file(exe, target)
        exe = target
        if resource(TRAY_EXE).exists():
            ensure_tray_current(log)
        cleanup_old_files()

    log(f"Creating scheduled task '{TASK_NAME}' (daily at {s.run_time}, runs as SYSTEM)")
    register_task(exe, data_dir, s.run_time)
    if getattr(sys, "frozen", False):
        register_uninstall_entry(exe)
    allow_users_to_start_task()
    have_tray = tray_exe().exists()
    log(("Tray icon on for signed-in users" if s.tray and have_tray else "Tray icon off"))
    set_tray(bool(s.tray and have_tray), data_dir)
    if start_tray and s.tray and have_tray:
        start_tray_for_current_user()

    if start_now:
        log("Starting the first sync in the background")
        _run(["schtasks", "/Run", "/TN", TASK_NAME])
    log("Done.")
    return exe


def uninstall(log=print):
    """Removes the task, settings, program and Programs & Features entry.
    The data folder (transcripts, report page, log) is left in place."""
    data_dir = None
    try:
        data_dir = config.load().data_dir
    except Exception:
        pass
    if is_windows():
        log(f"Removing scheduled task '{TASK_NAME}'")
        _run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], check=False)
        log("Removing tray icon and shortcuts")
        stop_tray_processes()
        remove_app_keys()
        start_menu_shortcut().unlink(missing_ok=True)
    log("Removing encrypted settings")
    config.delete()
    if is_windows():
        remove_uninstall_entry()
        target = installed_exe()
        if target.exists():
            log(f"Removing {target.parent}")
            if Path(sys.executable).resolve() == target.resolve():
                # A running program can't delete itself: hand it to cmd.
                subprocess.Popen(
                    f'cmd /c ping 127.0.0.1 -n 4 > nul & rmdir /s /q "{target.parent}"',
                    creationflags=CREATE_NO_WINDOW | 0x00000008)  # DETACHED_PROCESS
            else:
                shutil.rmtree(target.parent, ignore_errors=True)
    log("Done." + (f" Transcripts and the report page were kept in {data_dir}." if data_dir else ""))
    return data_dir
