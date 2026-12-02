"""Self-update from this project's GitHub releases.

After each nightly run (and from `update` or the setup window), the installed
program asks GitHub for the latest release. If it is newer, it downloads the
exe and its signature, checks the signature against the public key below, and
swaps the new exe in. A running exe can be renamed but not overwritten on
Windows, so the current one is renamed to .old (deleted on the next run) and
the new one takes its place; the next run uses it.

Only files signed with the matching private key are accepted. That key is
held as the UPDATE_SIGNING_KEY secret in the GitHub repository and used only
by the build; a release file uploaded any other way is refused.
"""

import base64
import os
import re
import sys
from pathlib import Path

import requests

from . import EXE_NAME, __version__

REPO = "Grattymant/dubber-transcript-sync"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
# Ed25519 public key (raw, base64). Rotating it means one manual reinstall per PC.
PUBLIC_KEYS = ["lUoYc9QCq6NaccXHB+R3t1pDFP/dTPv5LC+WFmmorr4="]
SIG_NAME = EXE_NAME + ".sig"
MIN_EXE_BYTES = 2_000_000


def parse_version(v):
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def verify(data: bytes, sig_b64: str, keys=None) -> bool:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.exceptions import InvalidSignature
    try:
        sig = base64.b64decode(sig_b64.strip(), validate=True)
    except Exception:
        return False
    for k in keys or PUBLIC_KEYS:
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(k)).verify(sig, data)
            return True
        except InvalidSignature:
            continue
    return False


def _get(url, **kw):
    headers = {"User-Agent": f"DubberTranscriptSync/{__version__}",
               "Accept": kw.pop("accept", "application/vnd.github+json")}
    r = requests.get(url, headers=headers, timeout=kw.pop("timeout", 30), **kw)
    r.raise_for_status()
    return r


def check():
    """Returns dict(current, latest, newer, exe_url, sig_url, notes) or raises."""
    rel = _get(LATEST_URL).json()
    latest = rel.get("tag_name", "")
    assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
    cur, new = parse_version(__version__), parse_version(latest)
    return {
        "current": __version__, "latest": latest.lstrip("v"),
        "newer": bool(cur and new and new > cur),
        "exe_url": assets.get(EXE_NAME), "sig_url": assets.get(SIG_NAME),
        "published": rel.get("published_at", ""),
    }


def cleanup_old(target: Path):
    old = target.with_name(target.name + ".old")
    try:
        old.unlink(missing_ok=True)
    except OSError:
        pass   # still in use; next run


def apply(info, target: Path, log=print):
    """Download, verify and install the release described by `info` over
    `target`. Returns True if installed."""
    if not info.get("exe_url") or not info.get("sig_url"):
        log(f"Update {info.get('latest')}: release has no signed exe — skipped.")
        return False
    data = _get(info["exe_url"], accept="application/octet-stream", timeout=300).content
    sig = _get(info["sig_url"], accept="application/octet-stream").text
    if len(data) < MIN_EXE_BYTES or not verify(data, sig):
        log(f"WARNING: update {info['latest']} failed its signature check — NOT installed.")
        return False
    dl = target.with_name(target.name + ".download")
    old = target.with_name(target.name + ".old")
    dl.write_bytes(data)
    cleanup_old(target)
    if target.exists():
        os.replace(target, old)
    try:
        os.replace(dl, target)
    except Exception:
        if old.exists() and not target.exists():
            os.replace(old, target)
        raise
    log(f"Updated {info['current']} -> {info['latest']}. The new version runs from next time.")
    return True


def auto_update(settings, log=print):
    """Called at the end of a scheduled run. Never raises."""
    try:
        if not getattr(settings, "auto_update", True):
            return
        if not getattr(sys, "frozen", False):
            return
        from .winsetup import installed_exe
        target = installed_exe()
        if Path(sys.executable).resolve() != target.resolve():
            return
        cleanup_old(target)
        info = check()
        if info["newer"]:
            log(f"Update available: {info['current']} -> {info['latest']}")
            apply(info, target, log)
    except Exception as e:
        log(f"Update check failed (will retry next run): {e}")
