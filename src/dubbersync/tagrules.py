"""Reading, writing and trying out the report page's tag rules.

The rules live in the data folder as tag_rules.json:

    {"rules": {"#Billing": ["invoice", "trust account"], ...}}

Older installs may have dubber_tag_rules_corrected.json (key "corrected_rules")
instead; it is read and saved in place so nothing is duplicated. Other keys in
the file (notes, change logs) are kept when saving.
"""

import json
import os
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

FILE_NAMES = ("tag_rules.json", "dubber_tag_rules_corrected.json")


class RulesFile:
    def __init__(self, path, key="rules", rules=None, extra=None, error=None):
        self.path = Path(path)
        self.key = key
        self.rules = rules or {}
        self.extra = extra or {}
        self.error = error


def find(data_dir):
    for name in FILE_NAMES:
        p = Path(data_dir) / name
        if p.exists():
            return p
    return None


def load(data_dir) -> RulesFile:
    """Never raises. A file that can't be read comes back with .error set
    (and no rules), naming the line where the problem is."""
    p = find(data_dir)
    if p is None:
        return RulesFile(Path(data_dir) / FILE_NAMES[0])
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        return RulesFile(p, error=f"{p.name} line {e.lineno}, column {e.colno}: {e.msg}")
    except OSError as e:
        return RulesFile(p, error=f"{p.name} can't be read: {e}")
    if not isinstance(data, dict):
        return RulesFile(p, error=f"{p.name}: expected {{\"rules\": {{...}}}}")
    key = "rules" if "rules" in data else ("corrected_rules" if "corrected_rules" in data else None)
    raw = data.get(key) if key else data
    if not isinstance(raw, dict):
        return RulesFile(p, error=f"{p.name}: \"rules\" should map each tag to a list of phrases")
    rules, bad = {}, []
    for tag, phrases in raw.items():
        if tag.startswith("_"):
            continue
        if isinstance(phrases, list) and all(isinstance(x, str) for x in phrases):
            rules[tag] = phrases
        else:
            bad.append(tag)
    extra = {k: v for k, v in data.items() if k != key} if key else {}
    err = (f"{p.name}: skipped {', '.join(bad)} (each tag needs a list of phrases in quotes)"
           if bad else None)
    return RulesFile(p, key or "rules", rules, extra, err)


def clean(rules):
    """Tidy what the editor collected: '#' prefix, trimmed phrases, no blanks
    or repeats. Returns (rules, problems)."""
    from .dashboard import norm
    out, problems = {}, []
    for tag, phrases in rules.items():
        name = tag.strip()
        if not name:
            continue
        if not name.startswith("#"):
            name = "#" + name
        seen, keep = set(), []
        for ph in phrases:
            ph = ph.strip()
            n = norm(ph)
            if not ph:
                continue
            if not n:
                problems.append(f"{name}: \"{ph}\" has no letters or numbers, so it can never match")
                continue
            if n in seen:
                continue
            seen.add(n)
            keep.append(ph)
        if not keep:
            problems.append(f"{name} has no phrases, so it will never be used")
        if name.lower() in (t.lower() for t in out):
            problems.append(f"{name} appears twice; the phrases were merged")
            existing = next(t for t in out if t.lower() == name.lower())
            out[existing] += [p for p in keep if p not in out[existing]]
            continue
        out[name] = keep
    return out, problems


def save(rf: RulesFile, rules):
    data = dict(rf.extra)
    data[rf.key] = rules
    rf.path.parent.mkdir(parents=True, exist_ok=True)
    if rf.error and rf.path.exists():
        # The file had a problem: keep the original before replacing it.
        import shutil
        shutil.copy2(rf.path, rf.path.with_name(rf.path.name + ".bak"))
    tmp = rf.path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, rf.path)
    rf.rules = rules
    rf.error = None


def preview(data_dir, rules, days=90, progress=None):
    """How many calls in the last `days` each tag would match.
    Returns (calls_checked, {tag: count}, {tag: [example phrase hits]})."""
    from .dashboard import TagMatcher
    matcher = TagMatcher(rules)
    tags = matcher.tags
    counts = {t: 0 for t in tags}
    hits = {t: {} for t in tags}
    cutoff = datetime.now() - timedelta(days=days)
    first_month = cutoff.year * 12 + cutoff.month - 1
    files = []
    for p in (Path(data_dir) / "transcripts").glob("[12][0-9][0-9][0-9]/[01][0-9]/*.json"):
        try:
            if int(p.parent.parent.name) * 12 + int(p.parent.name) - 1 >= first_month:
                files.append(p)
        except ValueError:
            pass
    checked = 0
    for i, p in enumerate(files):
        if progress and i % 500 == 0:
            progress(i, len(files))
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if parsedate_to_datetime(d["start_time"]).replace(tzinfo=None) < cutoff:
                continue
        except Exception:
            continue
        checked += 1
        for tag_i, phrases in matcher.match(d.get("transcript_text") or "").items():
            t = tags[tag_i]
            counts[t] += 1
            for ph in phrases:
                hits[t][ph] = hits[t].get(ph, 0) + 1
    top = {t: sorted(h, key=h.get, reverse=True)[:5] for t, h in hits.items()}
    return checked, counts, top
