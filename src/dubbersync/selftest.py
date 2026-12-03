"""Checks run by the Windows build (`DubberTranscriptSync.exe selftest`) and by
the unit tests: encryption round trip, settings file, task definition, report
page build and tag matching. No network, no system changes."""

import json
import os
import sys
import tempfile
import xml.dom.minidom
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone
from pathlib import Path


def main():
    from . import config, dashboard, sync, winsetup, __version__
    failures = []

    def check(name, cond):
        print(("PASS " if cond else "FAIL ") + name)
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        os.environ["DUBBERSYNC_CONFIG_DIR"] = str(tmp / "cfg")

        if os.name == "nt":
            secret = "s3cr\u00e9t-value"
            check("DPAPI round trip", config.unprotect(config.protect(secret)) == secret)
            s = config.Settings(account_id="acct", mashery_id="mid", mashery_secret="msec",
                                auth_id="aid", auth_token="atok", data_dir=str(tmp / "data"))
            config.save(s)
            raw = config.config_path().read_text(encoding="utf-8")
            check("secrets not stored in plain text", all(v not in raw for v in ("msec", "atok", "aid")))
            back = config.load()
            check("settings load back", (back.mashery_secret, back.auth_token, back.data_dir) ==
                  ("msec", "atok", str(tmp / "data")) and back.source == "config")

        xml_text = winsetup.task_xml(Path(r"C:\Program Files\DubberTranscriptSync\DubberTranscriptSync.exe"),
                                     Path(r"C:\DubberTranscriptSync"), "19:05")
        dom = xml.dom.minidom.parseString(xml_text.replace('encoding="UTF-16"', 'encoding="UTF-8"').encode())
        check("task XML: runs as SYSTEM", dom.getElementsByTagName("UserId")[0].firstChild.data == "S-1-5-18")
        check("task XML: catches up missed runs",
              dom.getElementsByTagName("StartWhenAvailable")[0].firstChild.data == "true")
        check("task XML: time", "T19:05:00" in dom.getElementsByTagName("StartBoundary")[0].firstChild.data)

        data = tmp / "data"
        tz = timezone(timedelta(hours=10))
        calls = [("Jo Smith", "+61400000001", "I'm not happy, I want to cancel."),
                 ("+61400000002", "Jo Smith", "Can I make a booking?"),
                 ("Jo Smith", "meeting", "Morning all.")]
        for i, (f, t, text) in enumerate(calls):
            d = datetime(2026, 11, 18, 9 + i, tzinfo=tz)
            p = data / "transcripts" / "2026" / "11"
            p.mkdir(parents=True, exist_ok=True)
            (p / f"{i}.json").write_text(json.dumps({
                "id": str(i), "start_time": format_datetime(d), "duration": 60, "from": f, "to": t,
                "dub_point_id": "x", "transcript_text": text, "document_sentiment": 0.1}))
        example = winsetup.resource("tag_rules_example.json")
        check("example tag rules bundled", example.exists())
        if example.exists():
            (data / "tag_rules.json").write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        dashboard.configure(data)
        n = dashboard.build()
        page = data / "call_dashboard.html"
        check("report page built", n == 3 and page.exists() and page.stat().st_size > 20000)
        m = dashboard.TagMatcher({"#Cancel": ["cancel"], "#Book": ["make a booking"]})
        check("tag matching", set(m.match("I want to CANCEL. Can I make-a booking?")) == {0, 1})
        check("direction rules", [dashboard.classify(f, t)[0] for f, t, _ in calls] ==
              ["Outbound", "Inbound", "Meeting"])
        C = dashboard.classify
        check("Dubber call_type used when both sides are numbers",
              C("+61740001111", "+61400000001", "outbound", "Jo Smith") == ("Outbound", "Jo Smith")
              and C("+61400000001", "+61740001111", "inbound", "Jo Smith") == ("Inbound", "Jo Smith")
              and C("+61400000001", "+61740001111", "inbound", None) == ("Inbound", "+61740001111"))
        I = dashboard.DIRECTIONS.index("Internal"); O = dashboard.DIRECTIONS.index("Outbound")
        def leg(t, dur, d, staff, f="2005", to="2001"):
            return ["x", t, dur, d, staff, f, to, None, 0, []]
        legs = [leg(1000, 41, I, 0), leg(1002, 41, I, 1),            # one call, both ends recorded
                leg(5000, 103, I, 0, to="2006"), leg(5001, 104, I, 2, to="2006"),
                leg(9000, 5, I, 0), leg(9030, 5, I, 1),               # 30 s apart: two calls
                leg(12000, 7, I, 1, "2001", "2003"), leg(12001, 531, I, 3, "2001", "2003"),  # lengths differ
                leg(15000, 60, O, 0, "2005", "+61400000001"), leg(15000, 60, O, 1, "2005", "+61400000001"),
                leg(20000, 30, I, 0), leg(20001, 30, I, 0)]           # same person twice
        n_dup = dashboard.mark_duplicate_legs(legs)
        check("internal call recorded twice counted once",
              n_dup == 2 and legs[1][10] == 0 and legs[3][10] == 2 and legs[0][10] == -1)
        check("separate or different-length internal calls kept",
              all(l[10] == -1 for l in legs[4:]))
        check("extension to extension is Internal", C("201", "305", "outbound", "Reception")[0] == "Internal")
        check("no call_type and both numbers stays Other", C("+61400000001", "+61740001111")[0] == "Other")
        sync.configure(data, "acct", "au")
        check("sync paths follow data folder", sync.OUTPUT_DIR == data / "transcripts"
              and sync.STATE_FILE == data / "sync_state.json")
        from . import updater
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives import serialization
        import base64
        k = Ed25519PrivateKey.generate()
        pub = base64.b64encode(k.public_key().public_bytes(serialization.Encoding.Raw,
                                                           serialization.PublicFormat.Raw)).decode()
        blob = b"exe bytes" * 1000
        sig = base64.b64encode(k.sign(blob)).decode()
        check("update signature accepted", updater.verify(blob, sig, [pub]))
        check("tampered update refused", not updater.verify(blob + b"x", sig, [pub]))
        check("update signed by another key refused", not updater.verify(blob, sig))
        check("version compare", updater.parse_version("v1.0.10") > updater.parse_version("1.0.9"))
        check("release key embedded", len(base64.b64decode(updater.PUBLIC_KEYS[0])) == 32)
        from . import tagrules
        tdir = tmp / "tags"; tdir.mkdir()
        (tdir / "tag_rules.json").write_text('{"_about": "x", "rules": {"#A": ["one" "two"]}}')
        rf = tagrules.load(tdir)
        check("broken tag file reported, not raised", rf.error and "line 1" in rf.error and rf.rules == {})
        dashboard.configure(tdir); (tdir / "transcripts").mkdir()
        check("report still builds with a broken tag file", dashboard.build() == 0)
        tagrules.save(rf, {"#A": ["one", "two"]})
        check("broken file kept as .bak on save", (tdir / "tag_rules.json.bak").exists()
              and tagrules.load(tdir).rules == {"#A": ["one", "two"]})
        (tdir / "tag_rules.json").write_text('{"_about": "keep", "rules": {"#B": ["x"]}}')
        rf = tagrules.load(tdir); tagrules.save(rf, {"#B": ["x", "y"]})
        check("notes in the tag file kept on save",
              json.loads((tdir / "tag_rules.json").read_text())["_about"] == "keep")
        cleaned, probs = tagrules.clean({"Billing": [" invoice ", "Invoice", "", "!!"], "#billing": ["fee"]})
        check("tag clean-up", cleaned == {"#Billing": ["invoice", "fee"]} and len(probs) == 2)
        from .cli import configure_modules
        configure_modules(config.Settings(account_id="acct", data_dir=str(data), backfill_days=7))
        check("first-run history setting applied", sync.BACKFILL_CUTOFF_DAYS == 7)
        check("ids on disk", sync.ids_on_disk(sync.OUTPUT_DIR) == {"0", "1", "2"})

    print(f"\nDubber Transcript Sync {__version__}: "
          + ("all checks passed" if not failures else f"{len(failures)} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
