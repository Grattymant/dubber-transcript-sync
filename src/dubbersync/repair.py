"""Gap recovery: compares what Dubber holds for a day or range of days with the
files on disk and fetches any transcript that's missing. Never touches
sync_state.json, so it's safe to run at any time."""

from datetime import date
from email.utils import parsedate_to_datetime

from . import sync as sync_mod

DEFAULT_MAX_CALLS = 3000


def repair(settings, first: date, last: date, max_calls=DEFAULT_MAX_CALLS):
    token = sync_mod.get_token(settings.mashery_id, settings.mashery_secret,
                               settings.auth_id, settings.auth_token)
    calls_used = [1]
    have = sync_mod.ids_on_disk(sync_mod.OUTPUT_DIR)
    span = f"{first}" if first == last else f"{first} to {last}"
    sync_mod.log(f"{len(have)} transcripts already on disk. Scanning {span} for gaps "
                 f"(cap {max_calls} calls)...")

    headers = {"Authorization": f"Bearer {token}"}
    before_id = None
    in_range = checked = recovered = still_missing = 0
    hit_cap = finished = False

    while not finished:
        if calls_used[0] >= max_calls:
            hit_cap = True
            break
        params = {"count": sync_mod.PAGE_COUNT}
        if before_id:
            params["before_id"] = before_id
        r = sync_mod.rate_limited_get(
            f"https://api.dubber.net/{sync_mod.REGION}/v1/accounts/{sync_mod.ACCOUNT_ID}/recordings",
            headers, params)
        calls_used[0] += 1
        r.raise_for_status()
        page = r.json().get("recordings", [])
        if not page:
            break
        for rec in page:
            day = parsedate_to_datetime(rec["start_time"]).date()
            if day < first:
                finished = True
                break
            if day > last:
                continue
            in_range += 1
            if rec["id"] in have:
                continue
            if calls_used[0] >= max_calls:
                hit_cap = finished = True
                break
            checked += 1
            transcript = sync_mod.get_transcript(token, rec["id"], calls_used)
            if transcript is None:
                still_missing += 1
                sync_mod.log(f"  still unavailable: {rec['id']} "
                             f"({rec.get('from')} -> {rec.get('to')}, {rec['start_time']})")
                continue
            sync_mod.write_transcript_file(sync_mod.OUTPUT_DIR, rec, transcript)
            have.add(rec["id"])
            recovered += 1
            sync_mod.log(f"  recovered: {rec['id']} "
                         f"({rec.get('from')} -> {rec.get('to')}, {rec['start_time']})")
        if len(page) < sync_mod.PAGE_COUNT:
            break
        before_id = page[-1]["id"]

    sync_mod.log(f"Done. {span}: {in_range} recording(s) in Dubber, {checked} had no local file; "
                 f"recovered {recovered}, still unavailable {still_missing}. "
                 f"{calls_used[0]} API calls used.")
    if hit_cap:
        sync_mod.log(f"Stopped at the {max_calls}-call cap before finishing. Run the same "
                     f"command again later to continue — recovered files are skipped.")
    return recovered
