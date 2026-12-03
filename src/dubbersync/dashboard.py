"""
Builds call_dashboard.html — a self-contained, offline report page over the
transcript archive written by dubber_transcript_sync.py.

    python build_dashboard.py

It runs automatically at the end of every scheduled sync (the sync script calls
it if this file sits next to it), so the page is refreshed nightly. Open
call_dashboard.html in Edge or Chrome; nothing is uploaded anywhere, the data is
embedded in the file itself.

What it does
- Reads every transcripts\\YYYY\\MM\\<id>.json file.
- Works out call direction from the From/To fields (Dubber's JSON doesn't carry
  it): staff name -> number = Outbound, number -> staff = Inbound, staff ->
  staff = Internal, plus Meeting and Voicemail legs.
- Applies the tag rules in tag_rules.json (optional) to
  each transcript as an exact whole-phrase search, ignoring case, accents and
  punctuation — the same method as the October 2026 tag report.
- Writes the page atomically (temp file, then rename) so a page that is open in
  a browser during the nightly run is never half-written.

The page contains full transcript text, which can include sensitive details
read out on calls. Keep it in the same access-restricted folder as the
transcripts.
"""

import base64
import gzip
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
TRANSCRIPTS_DIR = SCRIPT_DIR / "transcripts"
OUTPUT_FILE = SCRIPT_DIR / "call_dashboard.html"
# Tag rules: tag_rules.json next to this script. The older file name is still
# read so existing installs keep working. No file = a page without tags.
RULES_CANDIDATES = [
    SCRIPT_DIR / "tag_rules.json",
    SCRIPT_DIR / "dubber_tag_rules_corrected.json",
    SCRIPT_DIR / "transcripts" / "DubberReportTool" / "dubber_tag_rules_corrected.json",
]

# Calls older than this many months keep their statistics and tags in the page
# but not their transcript text, so the file doesn't grow without limit
# (roughly 7 MB per month of calls at current volumes). None keeps everything.
TRANSCRIPT_MONTHS = 12



def configure(data_dir):
    """Build from, and write to, an installed data folder."""
    global TRANSCRIPTS_DIR, OUTPUT_FILE, RULES_CANDIDATES
    data_dir = Path(data_dir)
    TRANSCRIPTS_DIR = data_dir / "transcripts"
    OUTPUT_FILE = data_dir / "call_dashboard.html"
    RULES_CANDIDATES = [data_dir / "tag_rules.json",
                        data_dir / "dubber_tag_rules_corrected.json"]


DIRECTIONS = ["Inbound", "Outbound", "Internal", "Meeting", "Voicemail", "Other"]


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] dashboard: {msg}")


# --- Tag matching -----------------------------------------------------------
def norm(text):
    """Lower-case, strip accents, turn every run of punctuation/space into one
    space. Applied identically to transcripts and rule phrases, so "Cover-More"
    matches "cover more" and "V/Line" matches "v line"."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


class TagMatcher:
    """Whole-phrase matcher. Indexes every phrase by its first word, so each
    transcript is scanned once regardless of how many phrases the rules hold."""

    def __init__(self, rules):
        self.tags = list(rules)
        self.index = {}
        for tag_i, (tag, phrases) in enumerate(rules.items()):
            for phrase in phrases:
                toks = tuple(norm(phrase).split())
                if toks:
                    self.index.setdefault(toks[0], []).append((toks, tag_i, phrase))

    def match(self, text):
        toks = norm(text).split()
        found = {}
        for i, tok in enumerate(toks):
            cands = self.index.get(tok)
            if not cands:
                continue
            for ptoks, tag_i, phrase in cands:
                n = len(ptoks)
                if n == 1 or tuple(toks[i:i + n]) == ptoks:
                    found.setdefault(tag_i, set()).add(phrase)
        return found


def load_rules():
    """Returns (rules, file name, problem). A broken rules file never stops
    the report: its tags are left out and the problem is logged and shown."""
    from . import tagrules
    rf = tagrules.load(TRANSCRIPTS_DIR.parent)
    if not rf.path.exists():
        log("no tag_rules.json found — page will have no tags.")
        return {}, None, None
    if rf.error:
        log(f"WARNING: tag rules problem — {rf.error}")
    log(f"tag rules from {rf.path.name}: {len(rf.rules)} tags")
    return rf.rules, rf.path.name, rf.error


# --- Call direction ---------------------------------------------------------
def _is_external(party):
    p = (party or "").strip().lower()
    return p in ("", "anonymous") or bool(re.fullmatch(r"\+?\d+", p))


def _is_extension(party):
    p = (party or "").strip()
    return p.isdigit() and len(p) <= 6


def classify(frm, to, call_type=None, channel=None):
    """Returns (direction, staff member).

    Dubber's own call_type (inbound/outbound) and channel (the recorded staff
    member) are used when the transcript file has them (saved from 3 Dec 2026,
    and added to older files by the next sync). Otherwise direction is worked
    out from From/To: a staff name on one side and a phone number on the other.
    Staff-to-staff calls are Internal either way: names on both sides (Teams)
    or short extension numbers on both sides (desk phones)."""
    f, t = (frm or "").strip(), (to or "").strip()
    ch = (channel or "").strip()
    tl = t.lower()
    if tl == "meeting":
        return "Meeting", ch or f
    if "voicemail" in tl or "voicemail" in f.lower():
        return "Voicemail", ch or f
    f_ext, t_ext = _is_external(f), _is_external(t)
    if (not f_ext and not t_ext) or (_is_extension(f) and _is_extension(t)):
        return "Internal", ch or f
    ct = (call_type or "").strip().lower()
    if ct in ("inbound", "outbound"):
        return ct.capitalize(), ch or (t if ct == "inbound" else f)
    if not f_ext and t_ext:
        return "Outbound", ch or f
    if f_ext and not t_ext:
        return "Inbound", ch or t
    return "Other", ch


# --- Internal calls recorded twice ------------------------------------------
PAIR_WINDOW_SECONDS = 10


def mark_duplicate_legs(calls):
    """An internal call is recorded once for each staff member on it, with the
    same From/To on both recordings. Appends to each call the index of the
    recording it duplicates (-1 if it's the one counted), so totals count the
    conversation once while the Staff tab still credits everyone on it.

    Same From/To, both Internal, different staff, starting within 10 seconds
    and similar length (within 3 seconds or 10%)."""
    internal = DIRECTIONS.index("Internal")
    open_by_key = {}
    for i in sorted(range(len(calls)), key=lambda i: calls[i][1]):
        c = calls[i]
        c.append(-1)
        if c[3] != internal:
            continue
        key = (c[5].strip().lower(), c[6].strip().lower())
        clusters = open_by_key.setdefault(key, [])
        clusters[:] = [cl for cl in clusters if c[1] - cl[1] <= PAIR_WINDOW_SECONDS]
        for cl in clusters:
            if abs(c[2] - cl[2]) <= max(3, 0.1 * max(c[2], cl[2])) and c[4] not in cl[3]:
                c[-1] = cl[0]
                cl[3].add(c[4])
                break
        else:
            clusters.append([i, c[1], c[2], {c[4]}])
    return sum(1 for c in calls if c[-1] >= 0)


# --- Build ------------------------------------------------------------------
def collect(matcher):
    files = sorted(TRANSCRIPTS_DIR.glob("[12][0-9][0-9][0-9]/[01][0-9]/*.json"))
    log(f"reading {len(files)} transcript files")

    rows = []
    for path in files:
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            start = parsedate_to_datetime(d["start_time"])
        except Exception as e:  # one bad file must not stop the nightly build
            log(f"skipped {path.name}: {e}")
            continue
        # "Local epoch": the call's own wall-clock time stored as if it were UTC,
        # so the page shows the time the call happened without timezone maths.
        local = datetime(start.year, start.month, start.day, start.hour,
                         start.minute, start.second, tzinfo=timezone.utc)
        rows.append((int(local.timestamp()), d, path))
    rows.sort(key=lambda r: r[0], reverse=True)
    return rows


def build():
    t0 = time.time()
    rules, rules_file, rules_error = load_rules()
    matcher = TagMatcher(rules)
    rows = collect(matcher)

    newest = rows[0][0] if rows else 0
    text_cutoff = None
    if TRANSCRIPT_MONTHS is not None and rows:
        n = datetime.fromtimestamp(newest, timezone.utc)
        m = n.year * 12 + (n.month - 1) - TRANSCRIPT_MONTHS
        text_cutoff = int(datetime(m // 12, m % 12 + 1, 1, tzinfo=timezone.utc).timestamp())

    staff, staff_ix = [], {}
    terms, term_ix = [], {}
    calls, texts = [], []
    for lts, d, _ in rows:
        direction, member = classify(d.get("from"), d.get("to"), d.get("call_type"), d.get("channel"))
        if member and member not in staff_ix:
            staff_ix[member] = len(staff)
            staff.append(member)
        text = d.get("transcript_text") or ""
        found = matcher.match(text) if text else {}
        mask, matched = 0, []
        for tag_i, phrases in found.items():
            mask |= 1 << tag_i
            for p in sorted(phrases):
                key = (tag_i, p)
                if key not in term_ix:
                    term_ix[key] = len(terms)
                    terms.append([tag_i, p])
                matched.append(term_ix[key])
        sent = d.get("document_sentiment")
        calls.append([
            str(d.get("id", "")), lts, int(d.get("duration") or 0),
            DIRECTIONS.index(direction), staff_ix.get(member, -1),
            d.get("from") or "", d.get("to") or "",
            round(sent, 3) if isinstance(sent, (int, float)) else None,
            mask, matched,
        ])
        texts.append(text if (text_cutoff is None or lts >= text_cutoff) else "")
    dup_legs = mark_duplicate_legs(calls)

    payload = {
        "built": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "rulesFile": rules_file,
        "rulesError": rules_error,
        "textMonths": TRANSCRIPT_MONTHS,
        "textCutoff": text_cutoff,
        "directions": DIRECTIONS,
        "tags": [t.lstrip("#") for t in matcher.tags],
        "staff": staff,
        "terms": terms,
        "calls": calls,
        "texts": texts,
        "dupLegs": dup_legs,
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    blob = base64.b64encode(gzip.compress(raw, 6)).decode("ascii")

    html = PAGE.replace("__DATA__", blob, 1)
    tmp = OUTPUT_FILE.with_suffix(".html.tmp")
    tmp.write_text(html, encoding="utf-8")
    os.replace(tmp, OUTPUT_FILE)
    log(f"wrote {OUTPUT_FILE.name}: {len(calls) - dup_legs} calls ({len(calls)} recordings), {len(html) / 1e6:.1f} MB, "
        f"{time.time() - t0:.0f}s")
    return len(calls)


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Call Transcripts</title>
<style>
:root {
  color-scheme: light;
  --bg: #f4f4f2; --surface: #fcfcfb; --surface-2: #f0efec; --border: #e1e0dc;
  --text: #0b0b0b; --text-2: #52514e; --text-3: #7a7974;
  --accent: #2a78d6; --accent-soft: #e3eefb;
  --s-in: #2a78d6; --s-out: #eb6834; --s-int: #1baf7a; --s-oth: #a9a8a3;
  --seq-0: #f0efec; --seq-1: #cde2fb; --seq-2: #9ec5f4; --seq-3: #5598e7; --seq-4: #256abf; --seq-5: #104281;
  --hl: #fde9a8; --hl-tag: #cde2fb;
  --shadow: 0 1px 2px rgba(0,0,0,.05), 0 4px 16px rgba(0,0,0,.06);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --bg: #121211; --surface: #1a1a19; --surface-2: #232321; --border: #33332f;
    --text: #f0efec; --text-2: #c3c2b7; --text-3: #8f8e86;
    --accent: #3987e5; --accent-soft: #1d2f45;
    --s-in: #3987e5; --s-out: #d95926; --s-int: #199e70; --s-oth: #6b6a66;
    --seq-0: #232321; --seq-1: #184f95; --seq-2: #1c5cab; --seq-3: #2a78d6; --seq-4: #5598e7; --seq-5: #9ec5f4;
    --hl: #5b4a12; --hl-tag: #1d3a5c;
    --shadow: 0 1px 2px rgba(0,0,0,.3), 0 4px 16px rgba(0,0,0,.3);
  }
}
* { box-sizing: border-box; }
html, body { margin: 0; }
body { background: var(--bg); color: var(--text); font: 14px/1.45 "Segoe UI", system-ui, -apple-system, sans-serif; }
button, input, select { font: inherit; color: inherit; }
.wrap { max-width: 1280px; margin: 0 auto; padding: 0 20px 40px; }
header.top { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; flex-wrap: wrap; padding: 22px 0 14px; }
header.top h1 { margin: 0; font-size: 22px; font-weight: 650; letter-spacing: -.01em; }
header.top .meta { color: var(--text-3); font-size: 12.5px; }

.filters { position: sticky; top: 0; z-index: 20; background: var(--bg); padding: 10px 0 12px; border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; gap: 8px 10px; align-items: center; }
.filters .grp { display: flex; align-items: center; gap: 6px; }
.filters label.lbl { color: var(--text-3); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
select, input[type=date], input[type=search] { background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 6px 9px; height: 34px; }
input[type=search] { width: 230px; }
input[type=date] { width: 140px; }
.chip { border: 1px solid var(--border); background: var(--surface); border-radius: 999px; padding: 5px 11px; height: 32px; cursor: pointer; display: inline-flex; align-items: center; gap: 6px; font-size: 13px; }
.chip .sw { width: 9px; height: 9px; border-radius: 3px; display: inline-block; }
.chip[aria-pressed=false] { color: var(--text-3); background: transparent; }
.chip[aria-pressed=false] .sw { opacity: .3; }
.btn { border: 1px solid var(--border); background: var(--surface); border-radius: 8px; padding: 6px 12px; height: 34px; cursor: pointer; }
.btn:hover, .chip:hover { border-color: var(--text-3); }
.btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn.link { border: none; background: none; color: var(--accent); padding: 6px 4px; }

nav.tabs { display: flex; gap: 4px; margin: 16px 0 14px; border-bottom: 1px solid var(--border); }
nav.tabs button { background: none; border: none; padding: 9px 14px; cursor: pointer; color: var(--text-2); border-bottom: 2px solid transparent; margin-bottom: -1px; font-weight: 550; }
nav.tabs button[aria-selected=true] { color: var(--text); border-bottom-color: var(--accent); }
nav.tabs .count { color: var(--text-3); font-weight: 400; margin-left: 4px; }

.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 14px; }
.kpi { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
.kpi .k { color: var(--text-2); font-size: 12.5px; }
.kpi .v { font-size: 26px; font-weight: 650; letter-spacing: -.02em; margin-top: 2px; font-variant-numeric: tabular-nums; }
.kpi .s { color: var(--text-3); font-size: 12px; margin-top: 2px; }

.card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin-bottom: 14px; }
.card h2 { font-size: 15px; margin: 0; font-weight: 650; }
.card .head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.card .sub { color: var(--text-3); font-size: 12.5px; margin-top: 2px; }
.seg { display: inline-flex; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }
.seg button { border: none; background: var(--surface); padding: 5px 11px; cursor: pointer; color: var(--text-2); }
.seg button[aria-pressed=true] { background: var(--accent-soft); color: var(--text); font-weight: 600; }
.legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12.5px; color: var(--text-2); margin: 2px 0 6px; }
.legend span { display: inline-flex; align-items: center; gap: 6px; }
.legend i { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }
.chart { width: 100%; position: relative; }
.chart svg { display: block; width: 100%; overflow: visible; }
.chart text { fill: var(--text-3); font-size: 11px; }
.grid2 { display: grid; grid-template-columns: 1.4fr 1fr; gap: 14px; }
@media (max-width: 900px) { .grid2 { grid-template-columns: 1fr; } }

table.t { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
table.t th { text-align: left; font-weight: 600; color: var(--text-2); font-size: 12.5px; padding: 8px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; user-select: none; }
table.t th.sortable { cursor: pointer; }
table.t th.sortable:hover { color: var(--text); }
table.t td { padding: 7px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
table.t tr.click { cursor: pointer; }
table.t tr.click:hover td { background: var(--surface-2); }
table.t .num { text-align: right; }
.tablewrap { overflow-x: auto; }
.bar { height: 8px; border-radius: 4px; background: var(--accent); min-width: 2px; }
.tagpill { display: inline-block; font-size: 11.5px; padding: 1px 7px; border-radius: 999px; background: var(--accent-soft); color: var(--text-2); margin: 1px 3px 1px 0; white-space: nowrap; }
.dir { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.dir i { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
.muted { color: var(--text-3); }
.note { color: var(--text-3); font-size: 12.5px; margin-top: 8px; }
.pager { display: flex; align-items: center; gap: 10px; justify-content: flex-end; margin-top: 10px; color: var(--text-2); }

#tip { position: fixed; pointer-events: none; z-index: 50; background: var(--surface); border: 1px solid var(--border); box-shadow: var(--shadow); border-radius: 8px; padding: 8px 10px; font-size: 12.5px; min-width: 140px; display: none; }
#tip .tt { font-weight: 650; margin-bottom: 4px; }
#tip .row { display: flex; justify-content: space-between; gap: 14px; }
#tip .row span:first-child { display: inline-flex; align-items: center; gap: 6px; color: var(--text-2); }
#tip i { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }

#drawer { position: fixed; top: 0; right: 0; bottom: 0; width: min(640px, 100vw); background: var(--surface); border-left: 1px solid var(--border); box-shadow: var(--shadow); z-index: 40; transform: translateX(100%); transition: transform .18s ease; display: flex; flex-direction: column; }
#drawer.open { transform: none; }
#drawer .dh { padding: 16px 18px 12px; border-bottom: 1px solid var(--border); }
#drawer .dh h3 { margin: 0 0 6px; font-size: 16px; }
#drawer .dmeta { display: grid; grid-template-columns: auto 1fr; gap: 3px 12px; font-size: 13px; }
#drawer .dmeta div:nth-child(odd) { color: var(--text-3); }
#drawer .db { padding: 14px 18px 30px; overflow-y: auto; white-space: pre-wrap; line-height: 1.6; flex: 1; }
#drawer mark { background: var(--hl); color: inherit; border-radius: 3px; padding: 0 1px; }
#drawer mark.tag { background: var(--hl-tag); }
#drawer .close { position: absolute; top: 12px; right: 12px; }
#loading { padding: 80px 20px; text-align: center; color: var(--text-2); }
.empty { padding: 40px; text-align: center; color: var(--text-3); }
.hidden { display: none !important; }
@media (max-width: 640px) { input[type=search] { width: 100%; } .filters .grp.search { width: 100%; } }
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <h1>Call Transcripts</h1>
    <div class="meta" id="meta"></div>
  </header>
  <div id="loading">Loading call data…</div>
  <div id="app" class="hidden">
    <div class="filters">
      <div class="grp">
        <select id="preset" aria-label="Date range">
          <option value="7">Last 7 days</option>
          <option value="30" selected>Last 30 days</option>
          <option value="90">Last 90 days</option>
          <option value="tm">This month</option>
          <option value="lm">Last month</option>
          <option value="ty">This year</option>
          <option value="all">All time</option>
          <option value="custom">Custom…</option>
        </select>
        <input type="date" id="from" aria-label="From"> <span class="muted">to</span> <input type="date" id="to" aria-label="To">
      </div>
      <div class="grp" id="dirchips"></div>
      <div class="grp"><select id="staff" aria-label="Staff member"></select></div>
      <div class="grp"><select id="tag" aria-label="Tag"></select></div>
      <div class="grp search"><input type="search" id="q" placeholder='Search transcripts, e.g. refund or "travel insurance"' aria-label="Search transcripts"></div>
      <button class="btn link" id="reset">Reset</button>
    </div>

    <nav class="tabs" role="tablist">
      <button role="tab" data-tab="overview" aria-selected="true">Overview</button>
      <button role="tab" data-tab="tags" aria-selected="false">Tag report</button>
      <button role="tab" data-tab="staff" aria-selected="false">Staff</button>
      <button role="tab" data-tab="calls" aria-selected="false">Calls<span class="count" id="callcount"></span></button>
    </nav>

    <section data-panel="overview">
      <div class="kpis" id="kpis"></div>
      <div class="card">
        <div class="head">
          <div><h2>Call volume</h2><div class="sub" id="volsub"></div></div>
          <div style="display:flex; gap:8px; align-items:center">
            <div class="seg" id="gran">
              <button data-g="day" aria-pressed="false">Daily</button>
              <button data-g="week" aria-pressed="true">Weekly</button>
              <button data-g="month" aria-pressed="false">Monthly</button>
            </div>
            <button class="btn" id="voltable">Table</button>
            <button class="btn" id="volcsv">Export CSV</button>
          </div>
        </div>
        <div class="legend" id="vollegend"></div>
        <div class="chart" id="volchart"></div>
        <div class="tablewrap hidden" id="voltablewrap"></div>
      </div>
      <div class="grid2">
        <div class="card">
          <div class="head"><div><h2>Busiest times</h2><div class="sub">Calls by weekday and hour of day</div></div></div>
          <div class="chart" id="heat"></div>
        </div>
        <div class="card">
          <div class="head"><div><h2>Top tags</h2><div class="sub">Share of calls matching each tag</div></div><button class="btn link" data-goto="tags">Full report →</button></div>
          <div id="toptags"></div>
        </div>
      </div>
    </section>

    <section data-panel="tags" class="hidden">
      <div class="card">
        <div class="head">
          <div><h2>Tag report</h2><div class="sub" id="tagsub"></div></div>
          <button class="btn" id="tagcsv">Export CSV</button>
        </div>
        <div class="tablewrap" id="tagtable"></div>
        <div class="note" id="tagnote"></div>
      </div>
    </section>

    <section data-panel="staff" class="hidden">
      <div class="card">
        <div class="head">
          <div><h2>Staff activity</h2><div class="sub">Click a name to filter every view to that person</div></div>
          <button class="btn" id="staffcsv">Export CSV</button>
        </div>
        <div class="tablewrap" id="stafftable"></div>
        <div class="note">Talk time and averages come from Dubber's recorded duration. An internal call counts for every staff member on it, so staff totals add up to more than the overall call count.</div>
      </div>
    </section>

    <section data-panel="calls" class="hidden">
      <div class="card">
        <div class="head">
          <div><h2>Calls</h2><div class="sub" id="callsub"></div></div>
          <div style="display:flex; gap:10px; align-items:center">
            <label class="muted" style="display:flex;gap:6px;align-items:center"><input type="checkbox" id="withtext"> Include transcripts</label>
            <button class="btn primary" id="callcsv">Export call report (CSV)</button>
          </div>
        </div>
        <div class="tablewrap" id="calltable"></div>
        <div class="pager" id="pager"></div>
      </div>
    </section>
  </div>
</div>

<div id="tip"></div>
<aside id="drawer" aria-hidden="true">
  <button class="btn close" id="dclose">Close</button>
  <div class="dh"><h3 id="dtitle"></h3><div class="dmeta" id="dmeta"></div></div>
  <div class="db" id="dbody"></div>
</aside>

<script id="payload" type="application/octet-stream">__DATA__</script>
<script>
"use strict";
const DAY = 86400;
const GROUPS = [
  { name: "Inbound",  v: "--s-in",  dirs: [0] },
  { name: "Outbound", v: "--s-out", dirs: [1] },
  { name: "Internal", v: "--s-int", dirs: [2] },
  { name: "Other",    v: "--s-oth", dirs: [3, 4, 5], note: "meeting, voicemail and unclassified legs" },
];
const DIR_GROUP = [0, 1, 2, 3, 3, 3];
const WD = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const MON = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];

let D, C;            // payload, calls
let low = null;      // lazily built lower-case transcripts
const S = { from: 0, to: 0, dirs: new Set([0,1,2,3,4,5]), staff: -1, tag: "", q: "", tab: "overview",
            gran: "week", sort: { key: "time", dir: -1 }, staffSort: { key: "calls", dir: -1 }, page: 0, showVolTable: false };
let F = [];          // filtered calls, each conversation once (both recordings when filtered to one person)
let FA = [];         // filtered recordings, every leg (Staff tab)
let ALSO = {};       // recording index -> staff indexes of the other recordings of the same call

const $ = (id) => document.getElementById(id);
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtN = (n) => n.toLocaleString("en-AU");
const pct = (a, b) => b ? (100 * a / b).toFixed(1) + "%" : "–";
function fmtDur(s) { s = Math.round(s); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  return h ? `${h}:${String(m).padStart(2,"0")}:${String(x).padStart(2,"0")}` : `${m}:${String(x).padStart(2,"0")}`; }
function fmtHours(s) { const h = s / 3600; return h >= 100 ? fmtN(Math.round(h)) + " h" : h.toFixed(1) + " h"; }
const dt = (lts) => new Date(lts * 1000);
const dayOf = (lts) => Math.floor(lts / DAY);
function ymd(day) { const d = dt(day * DAY); return d.toISOString().slice(0, 10); }
function dLabel(day, withYear) { const d = dt(day * DAY); return `${d.getUTCDate()} ${MON[d.getUTCMonth()]}${withYear ? " " + d.getUTCFullYear() : ""}`; }
function timeStr(lts) { const d = dt(lts); return `${String(d.getUTCHours()).padStart(2,"0")}:${String(d.getUTCMinutes()).padStart(2,"0")}`; }
function todayDay() { const n = new Date(); return Math.floor(Date.UTC(n.getFullYear(), n.getMonth(), n.getDate()) / 1000 / DAY); }
const weekday = (day) => (day + 3) % 7;   // Mon = 0
const tagNames = (mask) => D.tags.filter((_, i) => mask & (1 << i));

// ---------- load ----------
(async function load() {
  try {
    if (typeof DecompressionStream === "undefined") throw new Error("This browser is too old to open the report. Use a current version of Edge or Chrome.");
    const b64 = $("payload").textContent.trim();
    $("loading").textContent = `Loading ${(b64.length / 1e6 * 0.75).toFixed(0)} MB of call data…`;
    const res = await fetch("data:application/octet-stream;base64," + b64);
    const text = await new Response(res.body.pipeThrough(new DecompressionStream("gzip"))).text();
    D = JSON.parse(text); C = D.calls;
    $("payload").textContent = "";
    init();
  } catch (e) {
    $("loading").textContent = "Couldn't load the report: " + e.message;
  }
})();

function init() {
  const newest = C.length ? C[0][1] : 0, oldest = C.length ? C[C.length - 1][1] : 0;
  C.forEach((c, i) => { if (c[10] >= 0) {
    (ALSO[c[10]] = ALSO[c[10]] || []).push(c[4]);
    (ALSO[i] = ALSO[i] || []).push(C[c[10]][4]);
  } });
  const convs = C.length - (D.dupLegs || 0);
  $("meta").textContent = C.length
    ? `${fmtN(convs)} calls · ${dLabel(dayOf(oldest), true)} – ${dLabel(dayOf(newest), true)} · refreshed ${D.built}`
    : `No calls yet · refreshed ${D.built}`;

  const chips = $("dirchips");
  D.directions.forEach((name, i) => {
    const b = document.createElement("button");
    b.className = "chip"; b.setAttribute("aria-pressed", "true"); b.dataset.dir = i;
    b.innerHTML = `<i class="sw" style="background:var(${GROUPS[DIR_GROUP[i]].v})"></i>${name}`;
    b.onclick = () => { S.dirs.has(i) ? S.dirs.delete(i) : S.dirs.add(i); b.setAttribute("aria-pressed", S.dirs.has(i)); S.page = 0; update(); };
    chips.appendChild(b);
  });
  const staffOrder = D.staff.map((n, i) => [n, i]).sort((a, b) => a[0].localeCompare(b[0]));
  $("staff").innerHTML = `<option value="-1">All staff</option>` + staffOrder.map(([n, i]) => `<option value="${i}">${esc(n)}</option>`).join("");
  $("tag").innerHTML = `<option value="">Any tag</option><option value="none">No tag</option><option value="any">Any tagged</option>` +
    D.tags.map((t, i) => `<option value="${i}">${esc(t)}</option>`).join("");

  $("preset").onchange = () => { applyPreset($("preset").value); update(); };
  $("from").onchange = $("to").onchange = () => { $("preset").value = "custom"; readDates(); update(); };
  $("staff").onchange = () => { S.staff = +$("staff").value; S.page = 0; update(); };
  $("tag").onchange = () => { S.tag = $("tag").value; S.page = 0; update(); };
  let qt; $("q").oninput = () => { clearTimeout(qt); qt = setTimeout(() => { S.q = $("q").value.trim(); S.page = 0; update(); }, 250); };
  $("reset").onclick = reset;
  document.querySelectorAll("nav.tabs button").forEach((b) => b.onclick = () => setTab(b.dataset.tab));
  document.querySelectorAll("[data-goto]").forEach((b) => b.onclick = () => setTab(b.dataset.goto));
  $("gran").querySelectorAll("button").forEach((b) => b.onclick = () => { S.gran = b.dataset.g; $("gran").querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", x === b)); renderOverview(); });
  $("voltable").onclick = () => { S.showVolTable = !S.showVolTable; renderOverview(); };
  $("volcsv").onclick = exportVolume;
  $("tagcsv").onclick = exportTags;
  $("staffcsv").onclick = exportStaff;
  $("callcsv").onclick = exportCalls;
  $("dclose").onclick = closeDrawer;
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
  let rt; window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => S.tab === "overview" && renderOverview(), 150); });

  applyPreset("30");
  $("loading").classList.add("hidden"); $("app").classList.remove("hidden");
  update();
}

function reset() {
  S.dirs = new Set([0,1,2,3,4,5]); S.staff = -1; S.tag = ""; S.q = ""; S.page = 0;
  document.querySelectorAll("#dirchips .chip").forEach((b) => b.setAttribute("aria-pressed", "true"));
  $("staff").value = "-1"; $("tag").value = ""; $("q").value = ""; $("preset").value = "30";
  applyPreset("30"); update();
}

function applyPreset(p) {
  const t = todayDay(); let a, b = t;
  const td = dt(t * DAY), y = td.getUTCFullYear(), m = td.getUTCMonth();
  const dayFromDate = (yy, mm, dd) => Math.floor(Date.UTC(yy, mm, dd) / 1000 / DAY);
  if (p === "7" || p === "30" || p === "90") a = t - (+p - 1);
  else if (p === "tm") a = dayFromDate(y, m, 1);
  else if (p === "lm") { a = dayFromDate(y, m - 1, 1); b = dayFromDate(y, m, 0); }
  else if (p === "ty") a = dayFromDate(y, 0, 1);
  else if (p === "all") { a = C.length ? dayOf(C[C.length - 1][1]) : t; b = Math.max(t, C.length ? dayOf(C[0][1]) : t); }
  else { readDates(); return; }
  S.from = a; S.to = b; $("from").value = ymd(a); $("to").value = ymd(b); S.page = 0;
}
function readDates() {
  const f = $("from").value, t = $("to").value;
  if (f) S.from = Math.floor(Date.parse(f + "T00:00:00Z") / 1000 / DAY);
  if (t) S.to = Math.floor(Date.parse(t + "T00:00:00Z") / 1000 / DAY);
  if (S.from > S.to) [S.from, S.to] = [S.to, S.from];
  S.page = 0;
}

function parseQuery(q) {
  const out = []; const re = /"([^"]+)"|(\S+)/g; let m;
  while ((m = re.exec(q))) out.push((m[1] || m[2]).toLowerCase());
  return out;
}

function filter() {
  const lo = S.from * DAY, hi = (S.to + 1) * DAY;
  const terms = parseQuery(S.q);
  if (terms.length && !low) low = D.texts.map((t) => t.toLowerCase());
  const tagBit = S.tag === "" || S.tag === "none" || S.tag === "any" ? 0 : (1 << +S.tag);
  const out = [];
  for (let i = 0; i < C.length; i++) {
    const c = C[i];
    if (c[1] < lo || c[1] >= hi) continue;
    if (!S.dirs.has(c[3])) continue;
    if (S.staff >= 0 && c[4] !== S.staff) continue;
    if (S.tag === "none" && c[8]) continue;
    if (S.tag === "any" && !c[8]) continue;
    if (tagBit && !(c[8] & tagBit)) continue;
    if (terms.length) { const t = low[i]; let ok = true; for (const x of terms) if (t.indexOf(x) < 0) { ok = false; break; } if (!ok) continue; }
    out.push(i);
  }
  return out;
}

function update() {
  FA = filter();
  F = S.staff >= 0 ? FA : FA.filter((i) => !(C[i][10] >= 0));
  $("callcount").textContent = fmtN(F.length);
  render();
}
function setTab(t) {
  S.tab = t;
  document.querySelectorAll("nav.tabs button").forEach((b) => b.setAttribute("aria-selected", b.dataset.tab === t));
  document.querySelectorAll("[data-panel]").forEach((p) => p.classList.toggle("hidden", p.dataset.panel !== t));
  render();
}
function render() {
  if (S.tab === "overview") renderOverview();
  else if (S.tab === "tags") renderTags();
  else if (S.tab === "staff") renderStaff();
  else renderCalls();
}
function rangeLabel() { return S.from === S.to ? dLabel(S.from, true) : `${dLabel(S.from, true)} – ${dLabel(S.to, true)}`; }
function filterSummary() {
  const bits = [rangeLabel()];
  if (S.dirs.size < 6) bits.push([...S.dirs].sort().map((i) => D.directions[i]).join(", "));
  if (S.staff >= 0) bits.push(D.staff[S.staff]);
  if (S.tag === "none") bits.push("untagged"); else if (S.tag === "any") bits.push("tagged"); else if (S.tag !== "") bits.push(D.tags[+S.tag]);
  if (S.q) bits.push(`search: ${S.q}`);
  return bits.join(" · ");
}

// ---------- tooltip ----------
const tip = $("tip");
function showTip(e, html) { tip.innerHTML = html; tip.style.display = "block"; moveTip(e); }
function moveTip(e) { const w = tip.offsetWidth, h = tip.offsetHeight; let x = e.clientX + 14, y = e.clientY + 14;
  if (x + w > innerWidth - 8) x = e.clientX - w - 14; if (y + h > innerHeight - 8) y = e.clientY - h - 14; tip.style.left = x + "px"; tip.style.top = y + "px"; }
function hideTip() { tip.style.display = "none"; }

// ---------- overview ----------
function periodKey(day) {
  if (S.gran === "day") return day;
  if (S.gran === "week") return day - weekday(day);
  const d = dt(day * DAY); return d.getUTCFullYear() * 12 + d.getUTCMonth();
}
function periodLabel(k, long) {
  if (S.gran === "day") return long ? `${WD[weekday(k)]} ${dLabel(k, true)}` : dLabel(k);
  if (S.gran === "week") return long ? `Week of ${dLabel(k, true)}` : dLabel(k);
  return long ? `${MON[k % 12]} ${Math.floor(k / 12)}` : `${MON[k % 12]} ${String(Math.floor(k / 12)).slice(2)}`;
}
function periods() {
  const keys = []; let last = null;
  for (let d = S.from; d <= S.to; d++) { const k = periodKey(d); if (k !== last) { keys.push(k); last = k; } }
  return keys;
}
function volumeData() {
  const keys = periods(), idx = new Map(keys.map((k, i) => [k, i]));
  const rows = keys.map((k) => ({ k, g: [0, 0, 0, 0], total: 0, days: 0, full: 1 }));
  for (let d = S.from; d <= S.to; d++) rows[idx.get(periodKey(d))].days++;
  rows.forEach((r) => { r.full = S.gran === "day" ? 1 : S.gran === "week" ? 7 : new Date(Date.UTC(Math.floor(r.k / 12), r.k % 12 + 1, 0)).getUTCDate(); });
  for (const i of F) { const c = C[i]; const r = rows[idx.get(periodKey(dayOf(c[1])))]; if (!r) continue; r.g[DIR_GROUP[c[3]]]++; r.total++; }
  return rows;
}
function niceMax(v) { if (v <= 5) return 5; const p = Math.pow(10, Math.floor(Math.log10(v))); for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p; return 10 * p; }

function renderOverview() {
  const n = F.length; let talk = 0, inn = 0, out = 0, tagged = 0, sSum = 0, sN = 0;
  const days = new Set();
  for (const i of F) { const c = C[i]; talk += c[2]; if (c[3] === 0) inn++; else if (c[3] === 1) out++; if (c[8]) tagged++; if (c[7] !== null) { sSum += c[7]; sN++; } days.add(dayOf(c[1])); }
  const span = S.to - S.from + 1;
  $("kpis").innerHTML = [
    ["Calls", fmtN(n), `${(n / span).toFixed(1)} per day across ${fmtN(span)} days` +
      (FA.length > F.length ? ` · internal calls counted once` : "")],
    ["Inbound / outbound", `${fmtN(inn)} / ${fmtN(out)}`, `${pct(inn, n)} inbound · ${pct(out, n)} outbound`],
    ["Talk time", fmtHours(talk), `average call ${n ? fmtDur(talk / n) : "–"}`],
    ["Tagged", pct(tagged, n), `${fmtN(tagged)} calls match at least one tag`],
    ["Avg sentiment", sN ? (sSum / sN).toFixed(2) : "–", "Dubber score, −1 to +1"],
  ].map(([k, v, s]) => `<div class="kpi"><div class="k">${k}</div><div class="v">${v}</div><div class="s">${s}</div></div>`).join("");

  const rows = volumeData();
  $("volsub").textContent = filterSummary();
  $("vollegend").innerHTML = GROUPS.map((g) => `<span><i style="background:var(${g.v})"></i>${g.name}${g.note ? ` <span class="muted">(${g.note})</span>` : ""}</span>`).join("") + (rows.some((r) => r.days < r.full) ? `<span class="muted">Faded bars cover only part of a ${S.gran}</span>` : "");
  drawVolume(rows);
  $("voltable").textContent = S.showVolTable ? "Chart" : "Table";
  $("volchart").classList.toggle("hidden", S.showVolTable);
  $("vollegend").classList.toggle("hidden", S.showVolTable);
  $("voltablewrap").classList.toggle("hidden", !S.showVolTable);
  if (S.showVolTable) {
    $("voltablewrap").innerHTML = `<table class="t"><thead><tr><th>Period</th>${GROUPS.map((g) => `<th class="num">${g.name}</th>`).join("")}<th class="num">Total</th></tr></thead><tbody>` +
      rows.map((r) => `<tr><td>${periodLabel(r.k, true)}${r.days < r.full ? ` <span class="muted">(partial, ${r.days} of ${r.full} days)</span>` : ""}</td>${r.g.map((v) => `<td class="num">${fmtN(v)}</td>`).join("")}<td class="num"><b>${fmtN(r.total)}</b></td></tr>`).join("") + "</tbody></table>";
  }
  drawHeat();
  drawTopTags();
}

function topRoundedRect(x, y, w, h, r) {
  r = Math.min(r, w / 2, h);
  if (h <= 0) return "";
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}

function drawVolume(rows) {
  const el = $("volchart"); const W = Math.max(320, el.clientWidth || 800), H = 260;
  const m = { l: 44, r: 8, t: 10, b: 28 }, iw = W - m.l - m.r, ih = H - m.t - m.b;
  const max = niceMax(Math.max(1, ...rows.map((r) => r.total)));
  const n = rows.length, slot = iw / Math.max(1, n), bw = Math.max(1, Math.min(48, slot - (slot > 6 ? 2 : 0.5)));
  const y = (v) => m.t + ih - v / max * ih;
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Call volume chart">`;
  for (let i = 0; i <= 4; i++) { const v = max * i / 4, yy = y(v);
    s += `<line x1="${m.l}" x2="${W - m.r}" y1="${yy}" y2="${yy}" stroke="${css("--border")}" stroke-width="1"/>`;
    s += `<text x="${m.l - 8}" y="${yy + 4}" text-anchor="end">${fmtN(Math.round(v))}</text>`; }
  const surf = css("--surface");
  rows.forEach((r, i) => {
    s += `<rect id="vbg${i}" x="${m.l + i * slot}" y="${m.t}" width="${slot}" height="${ih}" fill="transparent"/>`;
    const x = m.l + i * slot + (slot - bw) / 2; let acc = 0;
    if (r.days < r.full) s += `<g opacity="0.45">`;
    const top = r.g.reduce((t, v, gi) => v ? gi : t, -1);
    r.g.forEach((v, gi) => { if (!v) return;
      const y0 = y(acc + v), h = y(acc) - y0; acc += v;
      const gap = acc < r.total && h > 3 ? 1 : 0;   // 2px surface gap shared between stacked segments
      const col = css(GROUPS[gi].v);
      if (gi === top) s += `<path d="${topRoundedRect(x, y0, bw, Math.max(0, h - gap), bw > 8 ? 4 : 1)}" fill="${col}"/>`;
      else s += `<rect x="${x}" y="${y0 + gap}" width="${bw}" height="${Math.max(0, h - 2 * gap)}" fill="${col}"/>`;
    });
    if (r.days < r.full) s += `</g>`;
    s += `<rect x="${m.l + i * slot}" y="${m.t}" width="${slot}" height="${ih}" fill="transparent" data-i="${i}" class="hit"/>`;
  });
  s += `<line x1="${m.l}" x2="${W - m.r}" y1="${y(0)}" y2="${y(0)}" stroke="${css("--text-3")}" stroke-width="1"/>`;
  const every = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(iw / 70))));
  rows.forEach((r, i) => { if (i % every) return; s += `<text x="${m.l + i * slot + slot / 2}" y="${H - 8}" text-anchor="middle">${periodLabel(r.k)}</text>`; });
  s += "</svg>";
  el.innerHTML = rows.length ? s : `<div class="empty">No calls in this range</div>`;
  el.querySelectorAll(".hit").forEach((h) => {
    const r = rows[+h.dataset.i];
    h.addEventListener("mousemove", (e) => showTip(e, `<div class="tt">${periodLabel(r.k, true)}</div>` +
      (r.days < r.full ? `<div class="muted" style="margin-bottom:4px">Partial: ${r.days} of ${r.full} days in range</div>` : "") +
      GROUPS.map((g, gi) => `<div class="row"><span><i style="background:var(${g.v})"></i>${g.name}</span><b>${fmtN(r.g[gi])}</b></div>`).join("") +
      `<div class="row" style="margin-top:4px"><span>Total</span><b>${fmtN(r.total)}</b></div>`));
    h.addEventListener("mouseleave", hideTip);
    const bg = el.querySelector("#vbg" + h.dataset.i);
    h.addEventListener("mouseenter", () => bg.setAttribute("fill", css("--surface-2")));
    h.addEventListener("mouseout", () => bg.setAttribute("fill", "transparent"));
  });
}

function drawHeat() {
  const grid = Array.from({ length: 7 }, () => new Array(24).fill(0));
  for (const i of F) { const lts = C[i][1]; grid[weekday(dayOf(lts))][dt(lts).getUTCHours()]++; }
  let h0 = 23, h1 = 0;
  grid.forEach((r) => r.forEach((v, h) => { if (v) { h0 = Math.min(h0, h); h1 = Math.max(h1, h); } }));
  if (h0 > h1) { h0 = 7; h1 = 18; }
  const rowsShown = [0,1,2,3,4,5,6].filter((d) => d < 5 || grid[d].some((v) => v));
  const max = Math.max(1, ...grid.flat());
  const el = $("heat"); const W = Math.max(300, el.clientWidth || 500);
  const m = { l: 36, t: 4, b: 22 }, cols = h1 - h0 + 1, cw = (W - m.l) / cols, ch = 26;
  const H = m.t + rowsShown.length * ch + m.b;
  const steps = ["--seq-0","--seq-1","--seq-2","--seq-3","--seq-4","--seq-5"].map(css);
  const step = (v) => v === 0 ? 0 : Math.min(5, 1 + Math.floor(4.999 * v / max));
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Calls by weekday and hour">`;
  rowsShown.forEach((d, ri) => {
    s += `<text x="0" y="${m.t + ri * ch + ch / 2 + 4}">${WD[d]}</text>`;
    for (let h = h0; h <= h1; h++) { const v = grid[d][h];
      s += `<rect class="hc" data-d="${d}" data-h="${h}" x="${m.l + (h - h0) * cw + 1}" y="${m.t + ri * ch + 1}" width="${Math.max(1, cw - 2)}" height="${ch - 2}" rx="3" fill="${steps[step(v)]}"/>`; }
  });
  const every = cw < 22 ? 2 : 1;
  for (let h = h0; h <= h1; h++) if ((h - h0) % every === 0) s += `<text x="${m.l + (h - h0) * cw + cw / 2}" y="${H - 6}" text-anchor="middle">${h}</text>`;
  s += "</svg>";
  el.innerHTML = F.length ? s + `<div class="legend" style="margin-top:6px"><span>Fewer</span>${steps.slice(1).map((c) => `<i style="background:${c}"></i>`).join("")}<span>More calls (busiest hour: ${fmtN(max)})</span></div>` : `<div class="empty">No calls in this range</div>`;
  el.querySelectorAll(".hc").forEach((r) => {
    const d = +r.dataset.d, h = +r.dataset.h;
    r.addEventListener("mousemove", (e) => showTip(e, `<div class="tt">${WD[d]} ${String(h).padStart(2,"0")}:00–${String(h + 1).padStart(2,"0")}:00</div><div class="row"><span>Calls</span><b>${fmtN(grid[d][h])}</b></div>`));
    r.addEventListener("mouseleave", hideTip);
  });
}

function tagCounts() {
  const counts = new Array(D.tags.length).fill(0); let none = 0;
  for (const i of F) { const mask = C[i][8]; if (!mask) { none++; continue; } for (let t = 0; t < D.tags.length; t++) if (mask & (1 << t)) counts[t]++; }
  return { counts, none };
}
function drawTopTags() {
  const { counts } = tagCounts(); const n = F.length;
  const order = counts.map((v, i) => [v, i]).sort((a, b) => b[0] - a[0]).slice(0, 8);
  const max = Math.max(1, ...counts);
  $("toptags").innerHTML = n ? `<table class="t"><tbody>` + order.map(([v, i]) =>
    `<tr class="click" data-tag="${i}"><td style="width:38%">${esc(D.tags[i])}</td><td style="width:42%"><div class="bar" style="width:${100 * v / max}%"></div></td><td class="num">${fmtN(v)}</td><td class="num muted">${pct(v, n)}</td></tr>`).join("") + `</tbody></table>`
    : `<div class="empty">No calls in this range</div>`;
  $("toptags").querySelectorAll("tr[data-tag]").forEach((tr) => tr.onclick = () => { $("tag").value = tr.dataset.tag; S.tag = tr.dataset.tag; S.page = 0; update(); setTab("calls"); });
}

// ---------- tags ----------
function tagMonths() {
  const months = []; const a = dt(S.from * DAY), b = dt(S.to * DAY);
  for (let k = a.getUTCFullYear() * 12 + a.getUTCMonth(); k <= b.getUTCFullYear() * 12 + b.getUTCMonth(); k++) months.push(k);
  return months.length <= 12 ? months : [];
}
function tagReport() {
  const months = tagMonths(), mIdx = new Map(months.map((k, i) => [k, i]));
  const rows = D.tags.map((t) => ({ name: t, total: 0, m: new Array(months.length).fill(0) }));
  const none = { name: "No tag", total: 0, m: new Array(months.length).fill(0) };
  const totals = new Array(months.length).fill(0);
  for (const i of F) { const c = C[i], mask = c[8]; const d = dt(c[1]); const mi = mIdx.get(d.getUTCFullYear() * 12 + d.getUTCMonth());
    if (mi !== undefined) totals[mi]++;
    if (!mask) { none.total++; if (mi !== undefined) none.m[mi]++; continue; }
    for (let t = 0; t < rows.length; t++) if (mask & (1 << t)) { rows[t].total++; if (mi !== undefined) rows[t].m[mi]++; } }
  rows.sort((a, b) => b.total - a.total);
  return { months, rows, none, totals };
}
function renderTags() {
  const { months, rows, none, totals } = tagReport(); const n = F.length;
  $("tagsub").textContent = filterSummary() + ` · ${fmtN(n)} calls`;
  const max = Math.max(1, ...rows.map((r) => r.total));
  const mh = months.map((k) => `<th class="num">${MON[k % 12]} ${String(Math.floor(k / 12)).slice(2)}</th>`).join("");
  const line = (r, i, cls) => `<tr class="click ${cls || ""}" data-tag="${i}"><td><b>${esc(r.name)}</b></td><td class="num">${fmtN(r.total)}</td><td class="num">${pct(r.total, n)}</td><td style="width:22%"><div class="bar" style="width:${100 * r.total / max}%"></div></td>${r.m.map((v) => `<td class="num">${fmtN(v)}</td>`).join("")}</tr>`;
  $("tagtable").innerHTML = n ? `<table class="t"><thead><tr><th>Tag</th><th class="num">Calls</th><th class="num">% of calls</th><th></th>${mh}</tr></thead><tbody>` +
    rows.map((r) => line(r, D.tags.indexOf(r.name))).join("") + line(none, "none") +
    (months.length ? `<tr><td class="muted">All calls</td><td class="num muted">${fmtN(n)}</td><td></td><td></td>${totals.map((v) => `<td class="num muted">${fmtN(v)}</td>`).join("")}</tr>` : "") +
    `</tbody></table>` : `<div class="empty">No calls in this range</div>`;
  $("tagtable").querySelectorAll("tr[data-tag]").forEach((tr) => tr.onclick = () => { $("tag").value = tr.dataset.tag; S.tag = tr.dataset.tag; S.page = 0; update(); setTab("calls"); });
  $("tagnote").innerHTML = (D.rulesError ? `<div style="color:#b42318;margin-bottom:6px"><b>Tag rules problem:</b> ${esc(D.rulesError)}. Fix it in the setup window's Tags tab.</div>` : "") + `Tags are worked out here, not taken from Dubber: the tag rules${D.rulesFile ? ` (<code>${esc(D.rulesFile)}</code>)` : ""} are applied to each transcript as an exact whole-phrase search, ignoring case, accents and punctuation. A call can carry several tags, so the column doesn't add up to the total. Click a tag to see its calls, with the phrases that matched. ` +
    (months.length ? "" : "Monthly columns appear when the range covers 12 months or fewer.");
}

// ---------- staff ----------
function staffRows() {
  const map = new Map();
  for (const i of FA) { const c = C[i]; if (c[4] < 0) continue;
    let r = map.get(c[4]); if (!r) { r = { i: c[4], name: D.staff[c[4]], calls: 0, inb: 0, outb: 0, int: 0, other: 0, talk: 0, sSum: 0, sN: 0, tagged: 0 }; map.set(c[4], r); }
    r.calls++; r.talk += c[2]; if (c[3] === 0) r.inb++; else if (c[3] === 1) r.outb++; else if (c[3] === 2) r.int++; else r.other++;
    if (c[8]) r.tagged++; if (c[7] !== null) { r.sSum += c[7]; r.sN++; } }
  const rows = [...map.values()].map((r) => ({ ...r, avg: r.calls ? r.talk / r.calls : 0, sent: r.sN ? r.sSum / r.sN : null }));
  const { key, dir } = S.staffSort;
  rows.sort((a, b) => key === "name" ? dir * a.name.localeCompare(b.name) : dir * ((a[key] ?? -9) - (b[key] ?? -9)));
  return rows;
}
const STAFF_COLS = [["name","Staff"],["calls","Calls"],["inb","Inbound"],["outb","Outbound"],["int","Internal"],["other","Other"],["talk","Talk time"],["avg","Avg call"],["sent","Avg sentiment"]];
function renderStaff() {
  const rows = staffRows(); const max = Math.max(1, ...rows.map((r) => r.calls));
  const { key, dir } = S.staffSort;
  $("stafftable").innerHTML = rows.length ? `<table class="t"><thead><tr>${STAFF_COLS.map(([k, l]) => `<th class="sortable ${k === "name" ? "" : "num"}" data-k="${k}">${l}${k === key ? (dir < 0 ? " ↓" : " ↑") : ""}</th>`).join("")}<th></th></tr></thead><tbody>` +
    rows.map((r) => `<tr class="click" data-s="${r.i}"><td><b>${esc(r.name)}</b></td><td class="num">${fmtN(r.calls)}</td><td class="num">${fmtN(r.inb)}</td><td class="num">${fmtN(r.outb)}</td><td class="num">${fmtN(r.int)}</td><td class="num">${fmtN(r.other)}</td><td class="num">${fmtHours(r.talk)}</td><td class="num">${fmtDur(r.avg)}</td><td class="num">${r.sent === null ? "–" : r.sent.toFixed(2)}</td><td style="width:16%"><div class="bar" style="width:${100 * r.calls / max}%"></div></td></tr>`).join("") +
    `</tbody></table>` : `<div class="empty">No calls in this range</div>`;
  $("stafftable").querySelectorAll("th[data-k]").forEach((th) => th.onclick = () => { const k = th.dataset.k; S.staffSort = { key: k, dir: S.staffSort.key === k ? -S.staffSort.dir : (k === "name" ? 1 : -1) }; renderStaff(); });
  $("stafftable").querySelectorAll("tr[data-s]").forEach((tr) => tr.onclick = () => { S.staff = +tr.dataset.s; $("staff").value = tr.dataset.s; S.page = 0; update(); setTab("overview"); });
}

// ---------- calls ----------
const PAGE = 100;
function sortedCalls() {
  const { key, dir } = S.sort; const arr = F.slice();
  if (key === "time") { if (dir > 0) arr.reverse(); return arr; }   // F is already newest-first
  const idx = { dur: 2, sent: 7 }[key];
  arr.sort((a, b) => dir * ((C[a][idx] ?? -9) - (C[b][idx] ?? -9)));
  return arr;
}
function otherParty(c) { return c[3] === 0 ? c[5] : (c[3] === 2 ? c[6] : c[6]); }
function renderCalls() {
  const arr = sortedCalls(); const pages = Math.max(1, Math.ceil(arr.length / PAGE)); S.page = Math.min(S.page, pages - 1);
  const slice = arr.slice(S.page * PAGE, (S.page + 1) * PAGE);
  $("callsub").textContent = `${fmtN(arr.length)} calls · ${filterSummary()}`;
  const hdr = (k, l, cls) => `<th class="${k ? "sortable " : ""}${cls || ""}" ${k ? `data-k="${k}"` : ""}>${l}${S.sort.key === k ? (S.sort.dir < 0 ? " ↓" : " ↑") : ""}</th>`;
  $("calltable").innerHTML = arr.length ? `<table class="t"><thead><tr>${hdr("time","Date / time")}${hdr("","Direction")}${hdr("","Staff")}${hdr("","Other party")}${hdr("dur","Duration","num")}${hdr("","Tags")}${hdr("sent","Sentiment","num")}</tr></thead><tbody>` +
    slice.map((i) => { const c = C[i];
      return `<tr class="click" data-i="${i}"><td style="white-space:nowrap">${WD[weekday(dayOf(c[1]))]} ${dLabel(dayOf(c[1]), true)} <span class="muted">${timeStr(c[1])}</span></td>` +
        `<td><span class="dir"><i style="background:var(${GROUPS[DIR_GROUP[c[3]]].v})"></i>${D.directions[c[3]]}</span></td>` +
        `<td>${c[4] >= 0 ? esc(D.staff[c[4]]) : '<span class="muted">–</span>'}</td><td>${esc(otherParty(c))}</td>` +
        `<td class="num">${fmtDur(c[2])}</td><td>${tagNames(c[8]).map((t) => `<span class="tagpill">${esc(t)}</span>`).join("") || '<span class="muted">–</span>'}</td>` +
        `<td class="num">${c[7] === null ? "–" : c[7].toFixed(2)}</td></tr>`; }).join("") + `</tbody></table>`
    : `<div class="empty">No calls match these filters</div>`;
  $("calltable").querySelectorAll("th[data-k]").forEach((th) => th.onclick = () => { const k = th.dataset.k; S.sort = { key: k, dir: S.sort.key === k ? -S.sort.dir : -1 }; S.page = 0; renderCalls(); });
  $("calltable").querySelectorAll("tr[data-i]").forEach((tr) => tr.onclick = () => openDrawer(+tr.dataset.i));
  $("pager").innerHTML = pages > 1 ? `<button class="btn" id="prev" ${S.page ? "" : "disabled"}>Previous</button><span>Page ${S.page + 1} of ${fmtN(pages)}</span><button class="btn" id="next" ${S.page < pages - 1 ? "" : "disabled"}>Next</button>` : "";
  if (pages > 1) { $("prev").onclick = () => { S.page--; renderCalls(); }; $("next").onclick = () => { S.page++; renderCalls(); }; }
}

function openDrawer(i) {
  const c = C[i];
  $("dtitle").textContent = `${WD[weekday(dayOf(c[1]))]} ${dLabel(dayOf(c[1]), true)}, ${timeStr(c[1])}`;
  const terms = c[9].map((t) => D.terms[t]);
  $("dmeta").innerHTML = [
    ["Direction", D.directions[c[3]]], ["From", esc(c[5])], ["To", esc(c[6])], ["Duration", fmtDur(c[2])],
    ["Sentiment", c[7] === null ? "–" : c[7].toFixed(2)],
    ["Tags", tagNames(c[8]).map((t) => `<span class="tagpill">${esc(t)}</span>`).join("") || "–"],
    ["Matched", terms.length ? terms.map(([ti, p]) => `<span class="tagpill">${esc(p)}</span>`).join("") : "–"],
    ...(ALSO[i] ? [["Also recorded for", ALSO[i].map((s) => s >= 0 ? esc(D.staff[s]) : "unknown").join(", ")]] : []),
    ["Recording", `<span class="muted">${esc(c[0])}</span>`],
  ].map(([k, v]) => `<div>${k}</div><div>${v}</div>`).join("");
  const text = D.texts[i];
  $("dbody").innerHTML = text ? highlight(text, parseQuery(S.q), terms.map((t) => t[1]))
    : `<span class="muted">${D.textCutoff && c[1] < D.textCutoff ? `Transcript text isn't kept in this page for calls older than ${D.textMonths} months — it is still in the transcripts folder (${esc(c[0])}.json).` : "No transcript text."}</span>`;
  $("drawer").classList.add("open"); $("drawer").setAttribute("aria-hidden", "false");
}
function closeDrawer() { $("drawer").classList.remove("open"); $("drawer").setAttribute("aria-hidden", "true"); }
const reEsc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
function highlight(text, qTerms, tagTerms) {
  const pats = [];
  qTerms.forEach((t) => pats.push({ re: reEsc(t), cls: "" }));
  tagTerms.forEach((t) => pats.push({ re: "\\b" + t.split(/[^A-Za-z0-9À-ɏ]+/).filter(Boolean).map(reEsc).join("[^A-Za-z0-9]+") + "\\b", cls: "tag" }));
  if (!pats.length) return esc(text);
  const re = new RegExp(pats.map((p) => `(${p.re})`).join("|"), "gi");
  let out = "", last = 0, m;
  while ((m = re.exec(text))) { if (!m[0]) { re.lastIndex++; continue; }
    const gi = m.slice(1).findIndex((x) => x !== undefined);
    out += esc(text.slice(last, m.index)) + `<mark class="${pats[gi].cls}">${esc(m[0])}</mark>`; last = m.index + m[0].length; }
  return out + esc(text.slice(last));
}

// ---------- exports ----------
function csvCell(v) { v = v === null || v === undefined ? "" : String(v); return /[",\n\r]/.test(v) ? `"${v.replace(/"/g, '""')}"` : v; }
function download(name, rows) {
  const blob = new Blob(["﻿" + rows.map((r) => r.map(csvCell).join(",")).join("\r\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = name; document.body.appendChild(a); a.click();
  setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}
const fileRange = () => `${ymd(S.from)}_to_${ymd(S.to)}`;
function exportCalls() {
  const withText = $("withtext").checked;
  const head = ["Recording ID","Date","Time","Weekday","Direction","Staff","Also recorded for","From","To","Duration (sec)","Duration","Tags","Matched phrases","Sentiment"];
  if (withText) head.push("Transcript");
  const rows = [head];
  for (const i of F) { const c = C[i]; const d = dayOf(c[1]);
    const r = [c[0], ymd(d), timeStr(c[1]), WD[weekday(d)], D.directions[c[3]], c[4] >= 0 ? D.staff[c[4]] : "",
      (ALSO[i] || []).map((s) => s >= 0 ? D.staff[s] : "").join("; "), c[5], c[6], c[2], fmtDur(c[2]),
      tagNames(c[8]).join("; "), c[9].map((t) => D.terms[t][1]).join("; "), c[7]];
    if (withText) { const t = D.texts[i]; r.push(t.length > 32000 ? t.slice(0, 32000) + " [truncated: Excel cell limit]" : t); }
    rows.push(r); }
  download(`Call_Report_${fileRange()}.csv`, rows);
}
function exportTags() {
  const { months, rows, none, totals } = tagReport(); const n = F.length;
  const head = ["Tag","Calls","% of calls", ...months.map((k) => `${MON[k % 12]} ${Math.floor(k / 12)}`)];
  const out = [["Tag report", filterSummary()], [], head];
  [...rows, none].forEach((r) => out.push([r.name, r.total, n ? (100 * r.total / n).toFixed(1) : "", ...r.m]));
  out.push(["All calls", n, "", ...totals]);
  download(`Tag_Report_${fileRange()}.csv`, out);
}
function exportStaff() {
  const out = [["Staff activity", filterSummary()], [], ["Staff","Calls","Inbound","Outbound","Internal","Other","Talk time (hours)","Average call","Average sentiment"]];
  staffRows().forEach((r) => out.push([r.name, r.calls, r.inb, r.outb, r.int, r.other, (r.talk / 3600).toFixed(2), fmtDur(r.avg), r.sent === null ? "" : r.sent.toFixed(3)]));
  download(`Staff_Activity_${fileRange()}.csv`, out);
}
function exportVolume() {
  const rows = volumeData();
  const out = [["Call volume", filterSummary()], [], ["Period", ...GROUPS.map((g) => g.name), "Total"]];
  rows.forEach((r) => out.push([periodLabel(r.k, true) + (r.days < r.full ? ` (partial, ${r.days} of ${r.full} days)` : ""), ...r.g, r.total]));
  download(`Call_Volume_${S.gran}_${fileRange()}.csv`, out);
}
</script>
</body>
</html>
"""

