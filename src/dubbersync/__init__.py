"""Dubber Transcript Sync — pulls Dubber call transcripts to a local folder,
keeps them up to date daily, and builds an offline report page."""

__version__ = "1.0.0"
APP_NAME = "Dubber Transcript Sync"
TASK_NAME = "Dubber Transcript Sync"
EXE_NAME = "DubberTranscriptSync.exe"
TRAY_EXE = "DubberTray.exe"


def independent_child_env(env=None):
    """Environment for starting one of our own exes as a separate program.
    A one-file build that starts its own exe otherwise looks like its own
    child to the new copy, which then reuses (and loses) the old copy's
    unpacked files."""
    import os
    env = dict(os.environ if env is None else env)
    for k in list(env):
        if k.startswith(("_PYI", "_MEIPASS")):
            del env[k]
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env
