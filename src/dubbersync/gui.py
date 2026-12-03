"""Setup window: credentials (with a live test), data folder, daily run time,
permissions, and install / save / uninstall."""

import re
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import APP_NAME, __version__, config, winsetup

DEV_URL = "https://developer.dubber.net/member/register"
PORTAL_URL = "https://au.dubber.net/accounts/"
UNCHANGED = "\u2022" * 10   # shown in place of a saved secret


def confirm_uninstall():
    root = tk.Tk()
    root.withdraw()
    ok = messagebox.askyesno(
        APP_NAME,
        "Remove Dubber Transcript Sync?\n\nThe scheduled task, saved settings and program "
        "are removed. Transcripts, the report page and the log are kept.")
    root.destroy()
    if ok:
        winsetup.uninstall()
        messagebox.showinfo(APP_NAME, "Removed. The data folder was kept.")
    return ok


class Setup(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} setup  ·  v{__version__}")
        self.resizable(False, False)
        try:
            self.saved = config.load() if config.config_path().exists() else None
        except Exception as e:
            messagebox.showwarning(APP_NAME, f"The saved settings couldn't be read ({e}). "
                                             "Enter them again to replace them.")
            self.saved = None
        self.installed = self.saved is not None
        s = self.saved or config.Settings()

        pad = {"padx": 10, "pady": 3}
        frm = ttk.Frame(self, padding=14)
        frm.grid(sticky="nsew")
        ttk.Label(frm, text=APP_NAME, font=("Segoe UI", 14, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Label(frm, text=("Change the settings below and click Save." if self.installed else
                             "Enter the customer's Dubber details, test them, then click Install."),
                  foreground="#555").grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 8))

        self.nb = ttk.Notebook(frm)
        self.nb.grid(row=2, column=0, columnspan=3, sticky="nsew")
        settings_tab = ttk.Frame(self.nb, padding=6)
        self.nb.add(settings_tab, text="Settings")

        acct = ttk.LabelFrame(settings_tab, text="Dubber account", padding=10)
        acct.grid(row=0, column=0, columnspan=3, sticky="ew")
        self.v = {}
        rows = [
            ("account_id", "Account ID", False, None),
            ("mashery_id", "API key", True, ("developer.dubber.net", DEV_URL)),
            ("mashery_secret", "API secret", True, None),
            ("auth_id", "Auth ID", True, ("Dubber portal: My Account > API", PORTAL_URL)),
            ("auth_token", "Auth Token", True, None),
        ]
        self.secret_entries = []
        for r, (key, label, secret, link) in enumerate(rows):
            ttk.Label(acct, text=label).grid(row=r, column=0, sticky="w", **pad)
            val = getattr(s, key)
            if secret and self.installed and val:
                val = UNCHANGED
            var = tk.StringVar(value=val)
            self.v[key] = var
            e = ttk.Entry(acct, textvariable=var, width=42, show="\u2022" if secret else "")
            e.grid(row=r, column=1, sticky="w", **pad)
            if secret:
                self.secret_entries.append(e)
                e.bind("<FocusIn>", lambda ev, var=var: var.get() == UNCHANGED and var.set(""))
            if link:
                l = ttk.Label(acct, text=link[0], foreground="#1a5fb4", cursor="hand2")
                l.grid(row=r, column=2, sticky="w", **pad)
                l.bind("<Button-1>", lambda ev, u=link[1]: webbrowser.open(u))
        r = len(rows)
        ttk.Label(acct, text="Region").grid(row=r, column=0, sticky="w", **pad)
        self.v["region"] = tk.StringVar(value=s.region)
        ttk.Entry(acct, textvariable=self.v["region"], width=8).grid(row=r, column=1, sticky="w", **pad)
        ttk.Label(acct, text="au for Australian accounts", foreground="#555").grid(row=r, column=2, sticky="w", **pad)
        self.show = tk.BooleanVar(value=False)
        ttk.Checkbutton(acct, text="Show values", variable=self.show,
                        command=self._toggle_show).grid(row=r + 1, column=1, sticky="w", **pad)
        tb = ttk.Frame(acct)
        tb.grid(row=r + 2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.test_btn = ttk.Button(tb, text="Test connection", command=self._test)
        self.test_btn.pack(side="left", padx=(10, 8))
        self.test_msg = ttk.Label(tb, text="", wraplength=420)
        self.test_msg.pack(side="left")

        inst = ttk.LabelFrame(settings_tab, text="Install", padding=10)
        inst.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        ttk.Label(inst, text="Data folder").grid(row=0, column=0, sticky="w", **pad)
        self.v["data_dir"] = tk.StringVar(value=s.data_dir)
        ttk.Entry(inst, textvariable=self.v["data_dir"], width=42).grid(row=0, column=1, sticky="w", **pad)
        ttk.Button(inst, text="Browse…", command=self._browse).grid(row=0, column=2, sticky="w", **pad)
        ttk.Label(inst, text="Daily run time").grid(row=1, column=0, sticky="w", **pad)
        self.v["run_time"] = tk.StringVar(value=s.run_time)
        ttk.Entry(inst, textvariable=self.v["run_time"], width=8).grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(inst, text="24-hour HH:MM. A missed run happens when the PC is next on.",
                  foreground="#555").grid(row=1, column=2, sticky="w", **pad)
        ttk.Label(inst, text="First-run history (days)").grid(row=2, column=0, sticky="w", **pad)
        self.v["backfill_days"] = tk.StringVar(value=str(s.backfill_days))
        ttk.Entry(inst, textvariable=self.v["backfill_days"], width=8).grid(row=2, column=1, sticky="w", **pad)
        ttk.Label(inst, text="How far back the first run fetches. About 2 API calls per call recorded;\nthe account allows 5,000 calls a day, so a long history takes several runs.",
                  foreground="#555").grid(row=2, column=2, sticky="w", **pad)
        self.restrict = tk.BooleanVar(value=s.restrict_data)
        ttk.Checkbutton(inst, text="Restrict the data folder to administrators (recommended: transcripts can contain sensitive details)",
                        variable=self.restrict).grid(row=3, column=0, columnspan=3, sticky="w", **pad)
        ttk.Label(inst, text="Also allow read access for").grid(row=4, column=0, sticky="w", **pad)
        self.v["viewers"] = tk.StringVar(value=s.viewers)
        ttk.Entry(inst, textvariable=self.v["viewers"], width=42).grid(row=4, column=1, sticky="w", **pad)
        ttk.Label(inst, text="Optional. Windows users or groups, comma-separated, e.g. DOMAIN\\Managers",
                  foreground="#555").grid(row=4, column=2, sticky="w", **pad)
        self.auto_update = tk.BooleanVar(value=getattr(s, "auto_update", True))
        ttk.Checkbutton(inst, text="Update automatically (checks GitHub for a newer signed version after each nightly run)",
                        variable=self.auto_update).grid(row=6, column=0, columnspan=3, sticky="w", **pad)
        self.tray = tk.BooleanVar(value=getattr(s, "tray", True))
        ttk.Checkbutton(inst, text="Show a tray icon for signed-in users (Sync now, Open report, last sync)",
                        variable=self.tray).grid(row=7, column=0, columnspan=3, sticky="w", **pad)
        self.start_now = tk.BooleanVar(value=not self.installed)
        ttk.Checkbutton(inst, text="Start the first sync straight away (runs in the background and can take hours)",
                        variable=self.start_now).grid(row=5, column=0, columnspan=3, sticky="w", **pad)

        from .gui_tags import TagsTab
        self.tags_tab = TagsTab(self.nb, self.v["data_dir"])
        self.nb.add(self.tags_tab, text="Tags")
        self.protocol("WM_DELETE_WINDOW", self._close)

        self.log = tk.Text(frm, height=7, width=96, state="disabled", font=("Consolas", 9),
                           background="#f6f6f4", relief="flat")
        self.log.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(10, 0))

        bb = ttk.Frame(frm)
        bb.grid(row=5, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(bb, text="Check for updates", command=self._check_updates).pack(side="left", padx=4)
        if self.installed:
            ttk.Button(bb, text="Uninstall…", command=self._uninstall).pack(side="left", padx=4)
            ttk.Button(bb, text="Open data folder", command=self._open_data).pack(side="left", padx=4)
            ttk.Button(bb, text="Open report", command=self._open_report).pack(side="left", padx=4)
        self.go_btn = ttk.Button(bb, text="Save" if self.installed else "Install", command=self._install)
        self.go_btn.pack(side="left", padx=4)
        ttk.Button(bb, text="Close", command=self._close).pack(side="left", padx=4)

    # --- helpers -------------------------------------------------------------
    def _toggle_show(self):
        for e in self.secret_entries:
            e.configure(show="" if self.show.get() else "\u2022")

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.v["data_dir"].get() or "C:\\")
        if d:
            self.v["data_dir"].set(str(Path(d)))

    def _open_data(self):
        import os
        try:
            os.startfile(self.v["data_dir"].get())
        except Exception as e:
            messagebox.showerror(APP_NAME, str(e))

    def _open_report(self):
        import os
        page = Path(self.v["data_dir"].get()) / "call_dashboard.html"
        if not page.exists():
            messagebox.showinfo(APP_NAME, "The report page is created after the first sync finishes.")
            return
        os.startfile(str(page))

    def _say(self, text):
        def do():
            self.log.configure(state="normal")
            self.log.insert("end", text + "\n")
            self.log.see("end")
            self.log.configure(state="disabled")
        self.after(0, do)

    def _settings(self):
        s = config.Settings()
        for k, var in self.v.items():
            val = var.get().strip()
            if val == UNCHANGED and self.saved:
                val = getattr(self.saved, k)
            setattr(s, k, val)
        s.region = s.region or "au"
        try:
            s.backfill_days = int(s.backfill_days)
        except (TypeError, ValueError):
            pass
        s.restrict_data = self.restrict.get()
        s.auto_update = self.auto_update.get()
        s.tray = self.tray.get()
        return s

    def _validate(self, s):
        if s.missing():
            return "Fill in: " + ", ".join(m.replace("_", " ") for m in s.missing())
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", s.run_time):
            return "Daily run time must be HH:MM, 24-hour (e.g. 19:00)."
        if not isinstance(s.backfill_days, int) or not 1 <= s.backfill_days <= 3650:
            return "First-run history must be a whole number of days (e.g. 90)."
        if not s.data_dir or not Path(s.data_dir).is_absolute():
            return "Data folder must be a full path, e.g. C:\\DubberTranscriptSync."
        return None

    def _busy(self, on):
        for b in (self.go_btn, self.test_btn):
            b.configure(state="disabled" if on else "normal")
        self.configure(cursor="watch" if on else "")

    def _test(self):
        s = self._settings()
        self.test_msg.configure(text="Testing…", foreground="#555")
        self._busy(True)

        def work():
            ok, msg = winsetup.test_connection(s)
            self.after(0, lambda: (self.test_msg.configure(text=msg, foreground="#1e7b34" if ok else "#b42318"),
                                   self._busy(False)))
        threading.Thread(target=work, daemon=True).start()

    def _install(self):
        s = self._settings()
        err = self._validate(s)
        if err:
            messagebox.showerror(APP_NAME, err)
            return
        if self.saved and Path(s.data_dir) != Path(self.saved.data_dir):
            if not messagebox.askyesno(APP_NAME, "The data folder has changed. Existing transcripts "
                                       "are not moved, so the next run starts a fresh 90-day backfill "
                                       "in the new folder unless you move them first. Continue?"):
                return
        self._busy(True)
        start_now = self.start_now.get()
        pending_tags = self.tags_tab.collect()[0] if self.tags_tab.dirty else None

        def work():
            self._say("Testing connection…")
            ok, msg = winsetup.test_connection(s)
            self._say(msg)
            if not ok:
                self.after(0, lambda: (self._busy(False), messagebox.showerror(APP_NAME, msg)))
                return
            try:
                if pending_tags is not None:
                    from . import tagrules
                    tagrules.save(tagrules.load(s.data_dir), pending_tags)
                    self.tags_tab.dirty = False
                    self._say(f"Saved {len(pending_tags)} tag(s)")
                exe = winsetup.install(s, start_now=start_now, start_tray=True, log=self._say)
            except Exception as e:
                self._say(f"FAILED: {e}")
                self.after(0, lambda: (self._busy(False), messagebox.showerror(APP_NAME, f"Install failed:\n{e}")))
                return
            done = (f"Installed.\n\nProgram: {exe}\nData folder: {s.data_dir}\n"
                    f"Runs daily at {s.run_time}.\n\n"
                    + ("The first sync is running in the background. Its progress is in "
                       "sync_log.txt in the data folder." if start_now else
                       "Open call_dashboard.html in the data folder after the first run."))
            self.after(0, lambda: (self._busy(False), messagebox.showinfo(APP_NAME, done), self.destroy()))
        threading.Thread(target=work, daemon=True).start()

    def _check_updates(self):
        from . import updater

        def work():
            try:
                info = updater.check()
            except Exception as e:
                self.after(0, lambda: messagebox.showerror(APP_NAME, f"Couldn't check GitHub for updates:\n{e}"))
                return
            if not info["newer"]:
                self.after(0, lambda: messagebox.showinfo(APP_NAME, f"Up to date (version {info['current']})."))
                return
            target = winsetup.installed_exe()

            def ask():
                if not target.exists():
                    messagebox.showinfo(APP_NAME, f"Version {info['latest']} is available. It isn't installed on "
                                        "this PC yet: download the new exe from GitHub and run it.")
                    return
                if messagebox.askyesno(APP_NAME, f"Version {info['latest']} is available (installed: "
                                       f"{info['current']}). Download and install it now?"):
                    def do():
                        try:
                            ok = updater.apply(info, target, self._say)
                        except Exception as e:
                            ok, msg = False, str(e)
                        else:
                            msg = ("Updated. Close this window; the new version is used from now on."
                                   if ok else "The update wasn't installed — see the log above.")
                        self.after(0, lambda: (messagebox.showinfo if ok else messagebox.showerror)(APP_NAME, msg))
                    threading.Thread(target=do, daemon=True).start()
            self.after(0, ask)
        threading.Thread(target=work, daemon=True).start()

    def _close(self):
        self.tags_tab._commit_text()
        if self.tags_tab.dirty and not messagebox.askyesno(
                APP_NAME, "You have unsaved tag changes. Close without saving them?"):
            self.nb.select(self.tags_tab)
            return
        self.destroy()

    def _uninstall(self):
        if confirm_uninstall():
            self.destroy()


def run_setup():
    Setup().mainloop()
    return 0
