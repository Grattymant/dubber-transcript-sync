"""Settings and credential storage.

Settings live in %ProgramData%\\DubberTranscriptSync\\config.json. The four
secret values are encrypted with Windows DPAPI in machine scope, so the file is
useless if copied to another PC, and the folder's permissions are limited to
SYSTEM and Administrators. Anyone who is an administrator on the PC can still
recover them: that is the limit of any credential a scheduled task can use
unattended.

When no config file exists (a developer run, or an older manual install), the
DUBBER_* environment variables are used instead.
"""

import base64
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

SECRET_KEYS = ("mashery_id", "mashery_secret", "auth_id", "auth_token")
ENV_NAMES = {
    "account_id": "DUBBER_ACCOUNT_ID",
    "mashery_id": "DUBBER_MASHERY_ID",
    "mashery_secret": "DUBBER_MASHERY_SECRET",
    "auth_id": "DUBBER_AUTH_ID",
    "auth_token": "DUBBER_AUTH_TOKEN",
}
DEFAULT_DATA_DIR = r"C:\DubberTranscriptSync"
DEFAULT_RUN_TIME = "19:00"


def program_data_dir():
    override = os.environ.get("DUBBERSYNC_CONFIG_DIR")  # tests only
    if override:
        return Path(override)
    base = os.environ.get("ProgramData") or r"C:\ProgramData"
    return Path(base) / "DubberTranscriptSync"


def config_path():
    return program_data_dir() / "config.json"


@dataclass
class Settings:
    account_id: str = ""
    mashery_id: str = ""
    mashery_secret: str = ""
    auth_id: str = ""
    auth_token: str = ""
    region: str = "au"
    data_dir: str = DEFAULT_DATA_DIR
    run_time: str = DEFAULT_RUN_TIME
    backfill_days: int = 90
    auto_update: bool = True
    tray: bool = True
    restrict_data: bool = True
    viewers: str = ""
    source: str = field(default="none", compare=False)

    def missing(self):
        return [k for k in ("account_id",) + SECRET_KEYS if not getattr(self, k)]


# --- DPAPI (Windows) -------------------------------------------------------
CRYPTPROTECT_UI_FORBIDDEN = 0x1
CRYPTPROTECT_LOCAL_MACHINE = 0x4
_ENTROPY = b"DubberTranscriptSync/v1"


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(b):
        buf = ctypes.create_string_buffer(b, len(b))
        return BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    src, _k1 = blob(data)
    ent, _k2 = blob(_ENTROPY)
    out = BLOB()
    flags = CRYPTPROTECT_UI_FORBIDDEN | (CRYPTPROTECT_LOCAL_MACHINE if protect else 0)
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, flags, ctypes.byref(out))
    if not ok:
        raise OSError(f"DPAPI {'encrypt' if protect else 'decrypt'} failed "
                      f"(Windows error {ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def protect(text: str) -> str:
    return base64.b64encode(_dpapi(text.encode("utf-8"), True)).decode("ascii")


def unprotect(token: str) -> str:
    return _dpapi(base64.b64decode(token), False).decode("utf-8")


# --- load / save -----------------------------------------------------------
def load() -> Settings:
    p = config_path()
    if p.exists():
        raw = json.loads(p.read_text(encoding="utf-8"))
        s = Settings(source="config")
        for k, v in raw.items():
            if k == "secrets":
                continue
            if hasattr(s, k) and k != "source":
                setattr(s, k, v)
        for k, v in (raw.get("secrets") or {}).items():
            if k in SECRET_KEYS and v:
                setattr(s, k, unprotect(v))
        return s
    s = Settings(source="environment")
    for k, env in ENV_NAMES.items():
        setattr(s, k, os.environ.get(env, ""))
    s.region = os.environ.get("DUBBER_REGION", "au")
    s.data_dir = os.environ.get("DUBBERSYNC_DATA_DIR") or str(
        Path(sys.executable).parent if getattr(sys, "frozen", False) else Path.cwd())
    if not any(getattr(s, k) for k in ENV_NAMES):
        s.source = "none"
    return s


def save(s: Settings):
    d = program_data_dir()
    d.mkdir(parents=True, exist_ok=True)
    data = {k: v for k, v in asdict(s).items() if k not in SECRET_KEYS and k != "source"}
    data["secrets"] = {k: protect(getattr(s, k)) for k in SECRET_KEYS}
    tmp = config_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, config_path())


def delete():
    p = config_path()
    if p.exists():
        p.unlink()
    try:
        program_data_dir().rmdir()
    except OSError:
        pass
