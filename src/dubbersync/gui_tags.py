"""Tags tab of the setup window: add, rename and delete tags, edit their
phrases, try them against recent calls, save, and rebuild the report."""

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

from . import APP_NAME, tagrules

HINT = ("One phrase per line. A call gets the tag when its transcript contains any of the phrases "
        "as whole words; case, accents and punctuation are ignored (\"Cover-More\" matches \"cover more\"). "
        "Use phrases people actually say, and avoid short words that turn up in everyday speech.")


class TagsTab(ttk.Frame):
    def __init__(self, parent, data_dir_var):
        super().__init__(parent, padding=10)
        self.data_dir_var = data_dir_var
        self.rules = {}           # tag -> [phrases], edited in place
        self.current = None
        self.dirty = False
        self.rf = None

        top = ttk.Frame(self)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.file_lbl = ttk.Label(top, text="", foreground="#555")
        self.file_lbl.pack(side="left")
        ttk.Button(top, text="Reload", command=self.reload).pack(side="right")

        left = ttk.Frame(self)
        left.grid(row=1, column=0, sticky="ns", pady=(8, 0))
        ttk.Label(left, text="Tags").pack(anchor="w")
        self.listbox = tk.Listbox(left, height=14, width=30, exportselection=False, activestyle="none")
        self.listbox.pack(fill="y", expand=True)
        self.listbox.bind("<<ListboxSelect>>", lambda e: self._select())
        lb = ttk.Frame(left)
        lb.pack(fill="x", pady=(6, 0))
        ttk.Button(lb, text="Add…", command=self.add).pack(side="left")
        ttk.Button(lb, text="Rename…", command=self.rename).pack(side="left", padx=4)
        ttk.Button(lb, text="Delete", command=self.delete).pack(side="left")
        self.example_btn = ttk.Button(left, text="Start from the example tags", command=self.load_example)
        self.example_btn.pack(fill="x", pady=(6, 0))

        right = ttk.Frame(self)
        right.grid(row=1, column=1, sticky="nsew", padx=(14, 0), pady=(8, 0))
        self.phr_lbl = ttk.Label(right, text="Phrases")
        self.phr_lbl.pack(anchor="w")
        self.text = tk.Text(right, height=14, width=58, wrap="word", font=("Segoe UI", 10), undo=True)
        self.text.pack(fill="both", expand=True)
        self.text.bind("<<Modified>>", self._text_changed)
        ttk.Label(right, text=HINT, foreground="#555", wraplength=470, justify="left").pack(anchor="w", pady=(6, 0))

        bb = ttk.Frame(self)
        bb.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        self.status = ttk.Label(bb, text="", wraplength=430, justify="left")
        self.status.pack(side="left")
        self.save_btn = ttk.Button(bb, text="Save tags", command=self.save)
        self.save_btn.pack(side="right")
        self.preview_btn = ttk.Button(bb, text="Try on last 90 days", command=self.preview)
        self.preview_btn.pack(side="right", padx=6)

        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)
        self._q = queue.Queue()      # background threads hand window updates to the main thread
        self.after(100, self._poll)
        self.reload()

    def _ui(self, fn):
        self._q.put(fn)

    def _poll(self):
        try:
            while True:
                self._q.get_nowait()()
        except queue.Empty:
            pass
        try:
            self.after(100, self._poll)
        except tk.TclError:
            pass   # window closed

    # --- data --------------------------------------------------------------
    def data_dir(self):
        return Path(self.data_dir_var.get().strip() or ".")

    def reload(self):
        if self.dirty and not messagebox.askyesno(APP_NAME, "Discard unsaved tag changes?"):
            return
        self.rf = tagrules.load(self.data_dir())
        self.rules = {t: list(p) for t, p in self.rf.rules.items()}
        self.current = None
        self.dirty = False
        exists = self.rf.path.exists()
        self.file_lbl.configure(text=f"{self.rf.path}" + ("" if exists else "  (not created yet)"))
        if self.rf.error and not self.rules:
            self._say(f"The rules file can't be read ({self.rf.error}). Fix it and click Reload, or add the "
                      "tags here and Save: the old file is kept as a .bak copy.", error=True)
        elif self.rf.error:
            self._say(f"Problem in the rules file: {self.rf.error}. The readable tags are shown; "
                      "Save rewrites the file correctly.", error=True)
        else:
            self._say(f"{len(self.rules)} tag(s)." if self.rules else
                      "No tags yet. Add one, or start from the example tags.")
        self._refresh_list()

    def _refresh_list(self, select=None):
        self.listbox.delete(0, "end")
        for t in self.rules:
            self.listbox.insert("end", t)
        self.example_btn.configure(state="normal" if not self.rules else "disabled")
        if select in self.rules:
            i = list(self.rules).index(select)
            self.listbox.selection_set(i)
            self.listbox.see(i)
            self._select()
        else:
            self._show(None)

    def _commit_text(self):
        """Copy the phrase box back into the rules for the selected tag."""
        if self.current in self.rules:
            lines = [l for l in self.text.get("1.0", "end").splitlines()]
            self.rules[self.current] = [l for l in lines if l.strip()]

    def _show(self, tag):
        self.current = tag
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        if tag is None:
            self.phr_lbl.configure(text="Phrases (select a tag)")
            self.text.configure(state="disabled")
        else:
            self.phr_lbl.configure(text=f"Phrases for {tag}")
            self.text.insert("1.0", "\n".join(self.rules[tag]))
        self.text.edit_modified(False)

    def _select(self):
        self._commit_text()
        sel = self.listbox.curselection()
        self._show(self.listbox.get(sel[0]) if sel else None)

    def _text_changed(self, _=None):
        if self.text.edit_modified():
            self.dirty = True
            self.text.edit_modified(False)

    def _say(self, text, error=False):
        self.status.configure(text=text, foreground="#b42318" if error else "#1e7b34")

    # --- actions ------------------------------------------------------------
    def _ask_name(self, title, initial=""):
        name = simpledialog.askstring(APP_NAME, title, initialvalue=initial, parent=self)
        if name is None:
            return None
        name = name.strip()
        if not name:
            return None
        if not name.startswith("#"):
            name = "#" + name
        return name

    def add(self):
        self._commit_text()
        name = self._ask_name("Name of the new tag (e.g. Conveyancing):")
        if not name:
            return
        if name.lower() in (t.lower() for t in self.rules):
            messagebox.showinfo(APP_NAME, f"{name} already exists.")
            return
        self.rules[name] = []
        self.dirty = True
        self._refresh_list(select=name)
        self.text.focus_set()

    def rename(self):
        if not self.current:
            return
        self._commit_text()
        old = self.current
        name = self._ask_name(f"New name for {old}:", old)
        if not name or name == old:
            return
        if name.lower() in (t.lower() for t in self.rules if t != old):
            messagebox.showinfo(APP_NAME, f"{name} already exists.")
            return
        self.rules = {(name if t == old else t): p for t, p in self.rules.items()}
        self.dirty = True
        self._refresh_list(select=name)

    def delete(self):
        if not self.current:
            return
        if not messagebox.askyesno(APP_NAME, f"Delete the tag {self.current}?"):
            return
        del self.rules[self.current]
        self.current = None
        self.dirty = True
        self._refresh_list()

    def load_example(self):
        import json
        from .winsetup import resource
        try:
            data = json.loads(resource("tag_rules_example.json").read_text(encoding="utf-8"))
            self.rules = {t: list(p) for t, p in data["rules"].items()}
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Couldn't read the example tags: {e}")
            return
        self.dirty = True
        self._refresh_list(select=next(iter(self.rules), None))
        self._say("Example tags loaded. Change them to suit the customer, then Save tags.")

    def collect(self):
        self._commit_text()
        return tagrules.clean(self.rules)

    def preview(self):
        rules, problems = self.collect()
        if not rules:
            self._say("Add a tag with at least one phrase first.", error=True)
            return
        if not (self.data_dir() / "transcripts").exists():
            self._say("No transcripts in the data folder yet; try again after the first sync.", error=True)
            return
        self.preview_btn.configure(state="disabled")
        self._say("Checking recent calls…")
        data_dir = self.data_dir()   # read the field here: Tk can't be touched from the worker

        def work():
            try:
                n, counts, top = tagrules.preview(
                    data_dir, rules,
                    progress=lambda i, total: self._ui(lambda: self._say(f"Checking calls… {i:,} of {total:,}")))
            except Exception as e:
                msg = f"Couldn't check calls: {e}"
                self._ui(lambda: (self._say(msg, error=True), self.preview_btn.configure(state="normal")))
                return
            lines = [f"{n:,} calls in the last 90 days.\n"]
            for t in rules:
                c = counts.get(t, 0)
                pct = f"{100 * c / n:.1f}%" if n else "–"
                lines.append(f"{t}: {c:,} calls ({pct})")
                if top.get(t):
                    lines.append("    most matched: " + ", ".join(top[t]))
            lines.append("\nA tag on a large share of calls usually has a phrase that's too common; "
                         "one on almost none may need phrases people really say.")
            if problems:
                lines.append("\nNote: " + "; ".join(problems))
            self._ui(lambda: (self._say(f"Checked {n:,} calls."), self.preview_btn.configure(state="normal"),
                                   messagebox.showinfo(f"{APP_NAME}: tag preview", "\n".join(lines))))
        threading.Thread(target=work, daemon=True).start()

    def save(self):
        rules, problems = self.collect()
        if problems and not messagebox.askyesno(APP_NAME, "Save anyway?\n\n" + "\n".join(problems)):
            return
        try:
            if self.rf is None or Path(self.rf.path).parent != self.data_dir():
                self.rf = tagrules.load(self.data_dir())
            tagrules.save(self.rf, rules)
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Couldn't save the tags:\n{e}")
            return
        self.rules = {t: list(p) for t, p in rules.items()}
        self.dirty = False
        self._refresh_list(select=self.current if self.current in rules else None)
        self.file_lbl.configure(text=str(self.rf.path))
        self._say(f"Saved {len(rules)} tag(s).")
        if (self.data_dir() / "transcripts").exists() and messagebox.askyesno(
                APP_NAME, "Tags saved. Rebuild the report now so it uses them? "
                          "(Otherwise it happens at the next sync.)"):
            self.rebuild()

    def rebuild(self):
        self.save_btn.configure(state="disabled")
        self._say("Rebuilding the report…")
        data_dir = self.data_dir()

        def work():
            try:
                from . import dashboard
                dashboard.configure(data_dir)
                dashboard.build()
                msg, err = "Report rebuilt with the new tags.", False
            except Exception as e:
                msg, err = f"Report not rebuilt: {e}", True
            self._ui(lambda: (self._say(msg, error=err), self.save_btn.configure(state="normal")))
        threading.Thread(target=work, daemon=True).start()
