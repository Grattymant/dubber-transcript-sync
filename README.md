# Dubber Transcript Sync

Pulls call transcripts from a customer's Dubber account into a local folder every
day, and builds an offline report page (`call_dashboard.html`) with call volumes,
a tag report, staff activity, transcript search and CSV exports.

Built by XRX Business Centre.

## Download

Latest build: **[DubberTranscriptSync.exe](../../releases/latest/download/DubberTranscriptSync.exe)**
([all releases](../../releases)). Every push to `main` builds, tests and
publishes a new release automatically.

## Install on a customer PC

1. Copy `DubberTranscriptSync.exe` to the PC (an always-on server or PC).
2. Double-click it and accept the administrator prompt.
3. Enter the five Dubber values and click **Test connection**:
   - **API key / API secret**: from <https://developer.dubber.net/member/register>, under My API Keys.
   - **Auth ID / Auth Token**: from the Dubber admin portal <https://au.dubber.net/accounts/>, My Account → API tab.
   - **Account ID**: from the customer's Dubber admin.
4. Choose the data folder and daily run time, then click **Install**.

Setup copies the program to `C:\Program Files\DubberTranscriptSync`, saves the
settings encrypted in `C:\ProgramData\DubberTranscriptSync`, creates the data
folder, and creates a daily scheduled task that runs as SYSTEM. It appears in
Programs & Features, where **Uninstall** removes it (transcripts are kept).

Run the exe again at any time to change settings.

### Silent install (RMM / scripted)

```
DubberTranscriptSync.exe install --answers answers.json --start-now
```

`answers.json` holds `account_id`, `mashery_id`, `mashery_secret`, `auth_id`,
`auth_token`, and optionally `region`, `data_dir`, `run_time`, `backfill_days`
(first-run history, default 90), `restrict_data`, `viewers`. Delete the file afterwards: it holds the credentials in plain text.

## Commands

From an administrator Command Prompt, using `C:\Program Files\DubberTranscriptSync\DubberTranscriptSync.exe`:

| Command | What it does |
|---|---|
| *(no arguments)* | setup window |
| `status` | settings (no secrets), scheduled task state, last log lines |
| `test` | checks the saved credentials against Dubber |
| `run` | sync now and rebuild the report page (what the scheduled task runs) |
| `repair --date 2026-09-09` / `--from … --to …` | fetch transcripts missing for a day or range |
| `dashboard` | rebuild the report page only |
| `uninstall` | remove task, settings and program; keeps the data folder |

## Tray icon

With the tray option on (the default), every user who signs in to the PC gets
a tray icon: **Open report** (double-click), **Sync now**, last and next sync
time, a notification when a sync finishes, **Settings…** (asks for admin rights)
and **Open data folder**. Setup grants signed-in users permission to start the
sync task (not to change it); the tray never sees the credentials. Opening the
report still needs read access to the data folder (see the viewers setting).
There's also a Start menu shortcut, "Dubber Transcript Sync", to start the tray.

## Data folder

| Item | Purpose |
|---|---|
| `transcripts\YYYY\MM\<id>.json` | one file per call |
| `call_dashboard.html` | the report page, rebuilt after every run |
| `sync_log.txt` | run log |
| `sync_state.json` | sync progress (don't delete casually) |
| `tag_rules.json` | optional tag rules for the report page; start from `tag_rules_example.json` |

By default only SYSTEM and Administrators can open the data folder, because
transcripts can contain sensitive details. Add viewers in the setup window.

## Releases and auto-update

Every push to `main` builds and tests the exe, signs it, and publishes a
release. Installed copies check this repository's latest release after each
nightly run and install a newer one only if its signature matches the public
key built into the program (`src/dubbersync/updater.py`). Turn it off per PC
in the setup window; `update --check` / `update` do it by hand.

The build signs with the `UPDATE_SIGNING_KEY` repository secret (an Ed25519
private key in PEM form). Without it, builds still run their tests but no
release is published. Keep a copy of the key somewhere safe: if it's lost, a
new key pair means every PC needs one manual reinstall to trust the new key.

## Security notes

- Auto-update runs whatever this repository releases as SYSTEM on every client
  PC, so protect the GitHub account with two-factor sign-in. The signature check
  stops a release file uploaded outside the build from being installed.

- Credentials are encrypted with Windows DPAPI (machine scope) and the settings
  folder is limited to SYSTEM and Administrators. A local administrator can still
  recover them; that is the limit for any unattended scheduled task.
- The exe is not code-signed, so Windows SmartScreen shows an "unknown publisher"
  warning and some antivirus products may flag it. Signing is a planned addition.

## Development

```
pip install -r requirements.txt
cd src
python -m dubbersync.selftest
python -m dubbersync.cli --help
```

Code: `src/dubbersync/` (`sync.py` sync engine, `dashboard.py` report page,
`repair.py` gap recovery, `config.py` encrypted settings, `winsetup.py`
install/task/uninstall, `gui.py` setup window, `cli.py` entry point).
Build: `.github/workflows/build.yml` (PyInstaller on GitHub's Windows runners,
with install / scheduled-run / uninstall tests).
