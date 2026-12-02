"""
Dubber API -> transcript sync script

Design decisions baked into this version:
- Account-wide (no dub_point/team filter) — pulls recordings for the whole account
- Cursor pagination via before_id, per documented API behaviour (max 100/page)
- No server-side date filter exists on this endpoint — filtering is done client-side
  against a watermark (last_processed_id) and, on first run only, an optional
  backfill cutoff date
- Rate limiting: hard-enforced 2 calls/sec ceiling via a single choke point
  (rate_limited_get), applied to every API call regardless of type
- Daily call budget: 4800 (headroom under the real 5000/day cap)
- Idempotency: processed_ids tracked in local state, capped to a rolling window
  so the state file doesn't grow unbounded over time
- Credentials are read from environment variables — never hardcode them here,
  and never paste real key/secret/auth values into any chat, doc, or commit.

UNCONFIRMED / verify before first production run:
- That recordings are returned newest-first account-wide when no dub_point/team
  filter is applied (confirmed true when filtered by dub_point; not yet confirmed
  unfiltered — do a quick two-page manual check on start_time ordering first)

FIXED (6 Nov 2026):
- The watermark (last_processed_id / last_processed_time) now only advances
  when a run gets through ALL new recordings. Previously it was set to the
  newest recording at the start of processing, and listing stopped at the
  first already-seen ID, so a run cut short by the call budget or an error
  permanently lost every older recording it hadn't reached (this happened on
  13 Oct 2026: most of 9 Sep was never synced).
- Already-seen recordings (processed, pending, or already on disk) are now
  skipped rather than treated as the stopping point.
- An HTTP 403 on one recording's /ai endpoint is treated like a 404 (queued,
  retried, eventually given up on) instead of aborting the whole run. Several
  403s in a row still abort, since that points to a credentials/permission
  problem rather than one restricted recording.
- A queued recording whose transcript later becomes available is now written
  correctly. Previously this crashed every run with KeyError: 'id'.
- The final "Done." line reports written / queued counts and whether the run
  was complete, instead of the number of recordings listed.

CONFIRMED (5 Aug 2026): the /ai endpoint 404s for a recording whose AI/Insights
pass hasn't finished yet — this is a normal, common race condition (recordings
synced within minutes of the call ending), not an edge case. A recording is not
missing a transcript, it's just not ready yet. See PENDING_RETRY_* below for how
this is now handled — a 404 no longer permanently blacklists a recording.
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

# --- Configuration ---
REGION = "au"
ACCOUNT_ID = os.environ.get("DUBBER_ACCOUNT_ID", "")  # was hardcoded "15319" — inferred from a
                                               # sample response, never confirmed as correct.
                                               # Set explicitly via env var so it's never
                                               # silently wrong again.
# Resolved relative to this script's own location, not the process's working
# directory. Task Scheduler launches processes with a working directory of
# C:\Windows\System32 by default — with plain relative paths, a scheduled run
# would create a fresh empty sync_state.json there, "forget" everything already
# synced, and re-download the full backfill (burning the daily call budget and
# duplicating output outside this folder).
SCRIPT_DIR = Path(__file__).resolve().parent
STATE_FILE = SCRIPT_DIR / "sync_state.json"
OUTPUT_DIR = SCRIPT_DIR / "transcripts"


def configure(data_dir, account_id, region="au"):
    """Point the sync at an installed data folder and account. Called by the
    command-line entry point before sync(); the module defaults above keep the
    original stand-alone behaviour (paths next to this file, env vars)."""
    global STATE_FILE, OUTPUT_DIR, ACCOUNT_ID, REGION
    data_dir = Path(data_dir)
    STATE_FILE = data_dir / "sync_state.json"
    OUTPUT_DIR = data_dir / "transcripts"
    ACCOUNT_ID = account_id
    REGION = region or "au"

DAILY_CALL_BUDGET = 4800     # headroom under the real 5000/day cap
MIN_INTERVAL = 0.55          # seconds between calls; keeps us under 2/sec with margin
PAGE_COUNT = 100             # max page size per Dubber docs
PROCESSED_ID_WINDOW = 5000   # rolling cap on stored processed IDs

# How far back to backfill on the very first run (no prior state).
# Set to None to backfill the entire account history (not recommended
# without first confirming call-volume and Copilot ingestion needs).
BACKFILL_CUTOFF_DAYS = 90

# A recording whose transcript 404s (AI/Insights pass not finished yet) is
# retried on subsequent runs rather than being permanently skipped. It's only
# given up on — and then permanently marked processed, with a log warning —
# once *either* threshold below is hit. Most legitimate cases resolve within
# a run or two; these bounds exist to stop genuinely transcript-less recordings
# (e.g. non-AI-enabled dub_points) from being retried forever.
PENDING_RETRY_MAX_ATTEMPTS = 5
PENDING_RETRY_MAX_AGE_DAYS = 7

# Stopping point for listing on normal runs: recordings older than the last
# complete run's newest call, minus this margin. The margin re-lists a few
# hours of already-synced calls each run (cheap — they're skipped) so a
# recording that shows up in Dubber late is still picked up.
WATERMARK_TIME_MARGIN = timedelta(hours=6)

# One recording returning 403 is treated as "not available" for that call.
# This many 403s in a row aborts the run instead — that pattern means the
# credentials or API access are the problem, not individual recordings.
CONSECUTIVE_403_ABORT = 5


# --- Logging ---
def log(msg):
    """Timestamped stdout write. sync_log.txt has no way to tell runs apart
    without this — every print() in the script goes through here instead."""
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}")


# --- Rate limiting ---
_last_call_time = [0.0]


def rate_limited_get(url, headers, params=None, max_retries=3):
    """Single choke point for every API call — enforces the 2/sec ceiling
    regardless of which function is calling it or how the loop is structured.
    Retries transient connection errors (resets, timeouts) with backoff —
    these are network/server blips, not auth or config problems, and are
    common enough on long-running sync jobs to be worth absorbing here."""
    for attempt in range(max_retries):
        elapsed = time.monotonic() - _last_call_time[0]
        if elapsed < MIN_INTERVAL:
            time.sleep(MIN_INTERVAL - elapsed)
        try:
            r = requests.get(url, headers=headers, params=params, timeout=30)
            _last_call_time[0] = time.monotonic()
            return r
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            _last_call_time[0] = time.monotonic()
            if attempt == max_retries - 1:
                raise
            backoff = 2 ** attempt  # 1s, 2s, 4s
            log(f"Connection error ({e.__class__.__name__}), retrying in {backoff}s "
                f"(attempt {attempt + 1}/{max_retries})...")
            time.sleep(backoff)


# --- State ---
def load_state():
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text())
        state.setdefault("pending", {})  # id -> {rec, first_seen, attempts}; added 5 Aug 2026
        return state
    return {"last_processed_id": None, "last_processed_time": None,
            "processed_ids": [], "pending": {}}


def ids_on_disk(output_dir):
    """Recording IDs that already have a transcript file under
    transcripts\\YYYY\\MM\\. Used alongside processed_ids (which is capped
    at PROCESSED_ID_WINDOW) so a long catch-up never re-downloads a call that
    is already saved."""
    return {p.stem for p in Path(output_dir).glob("[12][0-9][0-9][0-9]/[01][0-9]/*.json")}


def save_state(state):
    state["processed_ids"] = state["processed_ids"][-PROCESSED_ID_WINDOW:]
    STATE_FILE.write_text(json.dumps(state))


# --- Auth ---
def get_token(mashery_id, mashery_secret, auth_id, auth_token):
    r = requests.post(
        f"https://api.dubber.net/{REGION}/v1/token",
        data={
            "client_id": mashery_id,
            "client_secret": mashery_secret,
            "username": auth_id,
            "password": auth_token,
            "grant_type": "password",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


# --- Recording listing (cursor pagination, client-side date/watermark filtering) ---
def list_new_recordings(token, state, seen_ids, calls_used, backfill_cutoff=None):
    """Walks the account newest-first down to the stopping point and returns
    every recording not already seen.

    Stopping point, in order of preference:
      - last_processed_time minus WATERMARK_TIME_MARGIN (normal runs)
      - last_processed_id (state files written before 6 Nov 2026)
      - backfill_cutoff (first run only)

    seen_ids (processed + pending + on disk) are skipped, never treated as the
    stopping point — that was the cause of the 13 Oct 2026 data loss.

    Returns (recordings, complete, top_rec):
      complete -- False if the call budget ran out before the stopping point
                  was reached; the caller must then NOT advance the watermark.
      top_rec  -- the newest recording on the account right now (the next
                  watermark, once the run finishes).
    """
    headers = {"Authorization": f"Bearer {token}"}
    watermark_id = state.get("last_processed_id")
    stop_time = None
    if state.get("last_processed_time"):
        stop_time = datetime.fromisoformat(state["last_processed_time"]) - WATERMARK_TIME_MARGIN

    new_recordings = []
    top_rec = None
    before_id = None

    while True:
        if calls_used[0] >= DAILY_CALL_BUDGET:
            log(f"Hit call budget mid-listing ({calls_used[0]} calls). Watermark will not move; "
                f"the next run continues from here.")
            return new_recordings, False, top_rec

        params = {"count": PAGE_COUNT}
        if before_id:
            params["before_id"] = before_id

        r = rate_limited_get(
            f"https://api.dubber.net/{REGION}/v1/accounts/{ACCOUNT_ID}/recordings",
            headers, params,
        )
        calls_used[0] += 1
        r.raise_for_status()
        page = r.json().get("recordings", [])

        if not page:
            return new_recordings, True, top_rec
        if top_rec is None:
            top_rec = page[0]

        for rec in page:
            rec_time = parsedate_to_datetime(rec["start_time"])
            if stop_time is not None:
                if rec_time < stop_time:
                    return new_recordings, True, top_rec
            elif watermark_id and rec["id"] == watermark_id:
                return new_recordings, True, top_rec
            if backfill_cutoff and rec_time < backfill_cutoff:
                return new_recordings, True, top_rec
            if rec["id"] in seen_ids:
                continue
            new_recordings.append(rec)

        if len(page) < PAGE_COUNT:
            return new_recordings, True, top_rec
        before_id = page[-1]["id"]


# --- Transcript retrieval ---
_consecutive_403 = [0]


def get_transcript(token, recording_id, calls_used):
    headers = {"Authorization": f"Bearer {token}"}
    r = rate_limited_get(
        f"https://api.dubber.net/{REGION}/v1/accounts/{ACCOUNT_ID}/recordings/{recording_id}/ai",
        headers,
    )
    calls_used[0] += 1
    if r.status_code == 404:
        _consecutive_403[0] = 0
        return None  # no transcript/AI data available for this recording *yet* —
                      # see PENDING_RETRY_* — this is routinely a timing issue,
                      # not proof the transcript will never exist
    if r.status_code == 403:
        # Seen 14 Oct 2026 on a single recording; it used to abort the whole
        # run. Treated as unavailable for this recording only, unless it keeps
        # happening (see CONSECUTIVE_403_ABORT).
        _consecutive_403[0] += 1
        if _consecutive_403[0] >= CONSECUTIVE_403_ABORT:
            raise RuntimeError(
                f"{_consecutive_403[0]} HTTP 403 responses in a row from the /ai endpoint — "
                f"check the DUBBER_* credentials and that Premium API access is still active.")
        log(f"HTTP 403 for recording {recording_id} — treated as unavailable for now.")
        return None
    r.raise_for_status()
    _consecutive_403[0] = 0
    return r.json()


def write_transcript_file(output_dir, rec, transcript):
    """Shared by the main new-recording loop and the pending-retry pass so the
    on-disk format can't drift between the two paths."""
    text = "\n".join(s["content"] for s in transcript.get("sentences", []))

    # Archive layout: year/month/ subfolders, keyed off the call's own
    # start_time (not wall-clock time of the sync run) so a backfill run
    # files old calls under their original period, not today's.
    rec_time = parsedate_to_datetime(rec["start_time"])
    call_dir = Path(output_dir) / f"{rec_time.year:04d}" / f"{rec_time.month:02d}"
    call_dir.mkdir(parents=True, exist_ok=True)

    out_file = call_dir / f"{rec['id']}.json"
    out_file.write_text(json.dumps({
        "id": rec["id"],
        "start_time": rec.get("start_time"),
        "duration": rec.get("duration"),
        "to": rec.get("to"),
        "from": rec.get("from"),
        "dub_point_id": rec.get("dub_point_id"),
        "call_type": rec.get("call_type"),
        "channel": rec.get("channel"),
        "from_label": rec.get("from_label"),
        "to_label": rec.get("to_label"),
        "transcript_text": text,
        "document_sentiment": transcript.get("document_sentiment"),
    }, indent=2))


def retry_pending(token, state, calls_used, output_dir):
    """Re-attempts transcript fetches for recordings that 404'd on a previous
    run. Runs before new-recording discovery so a backlog of pending items
    doesn't get pushed out indefinitely by fresh work every day."""
    if not state["pending"]:
        return

    now = datetime.now(timezone.utc)
    for rec_id in list(state["pending"].keys()):
        if calls_used[0] >= DAILY_CALL_BUDGET:
            log("Call budget reached before finishing pending retries — remaining items carry over to next run.")
            break

        info = state["pending"][rec_id]
        transcript = get_transcript(token, rec_id, calls_used)

        if transcript is not None:
            # The queued entry doesn't store the ID itself (it's the dict key).
            # Before 6 Nov 2026 this passed info["rec"] straight through and
            # crashed with KeyError: 'id' the first time a queued transcript
            # became available, and again on every run after that.
            write_transcript_file(output_dir, {"id": rec_id, **info["rec"]}, transcript)
            state["processed_ids"].append(rec_id)
            del state["pending"][rec_id]
            log(f"Transcript now available for previously-pending recording {rec_id} "
                f"(call at {info['rec'].get('start_time')}) — written.")
        else:
            info["attempts"] += 1
            first_seen = datetime.fromisoformat(info["first_seen"])
            age_days = (now - first_seen).total_seconds() / 86400
            if info["attempts"] >= PENDING_RETRY_MAX_ATTEMPTS or age_days >= PENDING_RETRY_MAX_AGE_DAYS:
                log(f"WARNING: giving up on recording {rec_id} (call at {info['rec'].get('start_time')}, "
                    f"{info['rec'].get('from')} -> {info['rec'].get('to')}) after {info['attempts']} attempts "
                    f"over {age_days:.1f} day(s) — transcript never became available. Marked permanently "
                    f"skipped; if this call matters, check it manually in the Dubber portal.")
                state["processed_ids"].append(rec_id)
                del state["pending"][rec_id]

        save_state(state)  # incremental, same reasoning as the main loop


# --- One-off metadata fill for files saved before 3 Dec 2026 ---
METADATA_FIELDS = ("call_type", "channel", "from_label", "to_label")


def backfill_metadata(token, state, calls_used, output_dir):
    """Older transcript files lack Dubber's call_type (inbound/outbound) and
    channel (the recorded staff member). Walk the recordings list (100 per
    call) back to the oldest such file and add those fields. Resumes on the
    next run if the call budget runs out; marked done once complete."""
    if state.get("metadata_v2_done"):
        return
    missing, oldest = {}, None
    for p in Path(output_dir).glob("[12][0-9][0-9][0-9]/[01][0-9]/*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if "call_type" in d:
            continue
        missing[str(d.get("id"))] = p
        try:
            t = parsedate_to_datetime(d["start_time"])
            oldest = t if oldest is None or t < oldest else oldest
        except Exception:
            pass
    if not missing:
        state["metadata_v2_done"] = True
        save_state(state)
        return
    log(f"Adding call direction and staff to {len(missing)} earlier transcript file(s)...")
    headers = {"Authorization": f"Bearer {token}"}
    before_id, patched = state.get("metadata_v2_cursor"), 0   # resume where the last run stopped
    stop_at = oldest - timedelta(days=1) if oldest else None
    while True:
        if calls_used[0] >= DAILY_CALL_BUDGET:
            log(f"Call budget reached; {patched} file(s) updated so far — continuing next run.")
            save_state(state)
            return
        params = {"count": PAGE_COUNT}
        if before_id:
            params["before_id"] = before_id
        r = rate_limited_get(f"https://api.dubber.net/{REGION}/v1/accounts/{ACCOUNT_ID}/recordings",
                             headers, params)
        calls_used[0] += 1
        r.raise_for_status()
        page = r.json().get("recordings", [])
        for rec in page:
            p = missing.pop(str(rec.get("id")), None)
            if p is None:
                continue
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                for k in METADATA_FIELDS:
                    d[k] = rec.get(k)
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
                os.replace(tmp, p)
                patched += 1
            except Exception as e:
                log(f"  couldn't update {p.name}: {e}")
        if not page or len(page) < PAGE_COUNT or not missing:
            break
        if stop_at and parsedate_to_datetime(page[-1]["start_time"]) < stop_at:
            break
        before_id = page[-1]["id"]
        state["metadata_v2_cursor"] = before_id
    state.pop("metadata_v2_cursor", None)
    for p in list(missing.values()):   # not on the list any more (deleted in Dubber)
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            for k in METADATA_FIELDS:
                d.setdefault(k, None)
            p.write_text(json.dumps(d, indent=2), encoding="utf-8")
        except Exception:
            pass
    state["metadata_v2_done"] = True
    save_state(state)
    log(f"Call direction and staff added to {patched} earlier file(s).")


# --- Main sync ---
def sync(mashery_id, mashery_secret, auth_id, auth_token, output_dir=None):
    if output_dir is None:
        output_dir = OUTPUT_DIR
    state = load_state()
    token = get_token(mashery_id, mashery_secret, auth_id, auth_token)
    calls_used = [0]

    output_dir = Path(output_dir)
    output_dir.mkdir(exist_ok=True)

    # Clear the backlog of previously-404'd recordings before looking for new
    # ones — see retry_pending's docstring for why the order matters.
    retry_pending(token, state, calls_used, output_dir)

    is_first_run = state["last_processed_id"] is None
    cutoff = None
    if is_first_run and BACKFILL_CUTOFF_DAYS is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=BACKFILL_CUTOFF_DAYS)
        log(f"First run — backfilling to {cutoff.date()} ({BACKFILL_CUTOFF_DAYS} days).")

    seen_ids = (set(state["processed_ids"]) | set(state["pending"].keys())
                | ids_on_disk(output_dir))
    new_recordings, run_complete, top_rec = list_new_recordings(
        token, state, seen_ids, calls_used, cutoff
    )

    written = 0
    queued = 0

    try:
        for rec in new_recordings:
            if calls_used[0] >= DAILY_CALL_BUDGET:
                log(f"Call budget reached ({calls_used[0]}). Stopping — the next run picks up "
                    f"the {len(new_recordings) - written - queued} recording(s) not reached.")
                run_complete = False
                break

            transcript = get_transcript(token, rec["id"], calls_used)
            if transcript is None:
                # Not lost — queued for automatic retry on a later run (see
                # retry_pending). Only stored fields needed to write the file
                # later, not the whole raw API record.
                state["pending"][rec["id"]] = {
                    "rec": {
                        "start_time": rec.get("start_time"),
                        "duration": rec.get("duration"),
                        "to": rec.get("to"),
                        "from": rec.get("from"),
                        "dub_point_id": rec.get("dub_point_id"),
                        "call_type": rec.get("call_type"),
                        "channel": rec.get("channel"),
                        "from_label": rec.get("from_label"),
                        "to_label": rec.get("to_label"),
                    },
                    "first_seen": datetime.now(timezone.utc).isoformat(),
                    "attempts": 1,
                }
                queued += 1
                log(f"No transcript yet for recording {rec['id']} (call at {rec.get('start_time')}) "
                    f"— queued for retry.")
                save_state(state)
                continue

            write_transcript_file(output_dir, rec, transcript)
            state["processed_ids"].append(rec["id"])
            written += 1
            # Saved after every recording so finished work survives a crash.
            # The watermark is deliberately NOT touched here — see below.
            save_state(state)
    except Exception:
        save_state(state)
        log(f"Run interrupted after {calls_used[0]} calls ({written} written, {queued} queued). "
            f"Watermark not advanced — the next run picks up everything this one didn't reach.")
        raise

    # Only a run that got through every new recording moves the watermark.
    if run_complete and top_rec is not None:
        state["last_processed_id"] = top_rec["id"]
        state["last_processed_time"] = parsedate_to_datetime(top_rec["start_time"]).isoformat()
        save_state(state)
        status = "complete"
    else:
        status = "INCOMPLETE (watermark not advanced; next run continues)"

    try:
        backfill_metadata(token, state, calls_used, output_dir)
    except Exception as e:
        log(f"WARNING: couldn't add direction/staff to earlier files this run: {e}")

    log(f"Done. {calls_used[0]} calls used. {len(new_recordings)} new recording(s): "
        f"{written} written, {queued} queued for retry. Run {status}.")


