"""UnityKit window (tkinter): one page per stage, the game and project boxes on top, the log below.

Every button runs the command line (unitykit.py, or UnityKit.exe itself) in a child process: the window never
freezes, Stop ends the whole process tree (AssetRipper, Unity, the server), and the window and the CLI can't drift
apart. The pages and their steps come from stages.py, the same list `unitykit steps` prints.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __version__
from .paths import BUILDS, HOME, cli_prefix, webgl_dir
from .stages import STAGES, STATIC_FITS, WEBGL_FITS, by_stage

PREFS = Path(os.environ.get("APPDATA") or Path.home()) / "UnityKit" / "gui.json"
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GROUP_NOTES = {
    "Static recompile": "Fits: " + STATIC_FITS,
    "Unity WebGL rebuild": "Fits: " + WEBGL_FITS,
    "IL2CPP scripts": "Only for IL2CPP games, after a 'decompile' export.",
    "IL2CPP": "Only for IL2CPP games.",
    "Euphoria (needs Euphoria.py)": "Runs Euphoria.py's own fixers (set its path in Settings; not bundled).",
    "Quick repair": "Start here for a Mono export, then the steps below as needed. 'Auto port' runs the (auto) steps in order.",
}
# the window's colors: plain black, gray text
BG, FIELD, BTN, BTN_ON, LINE = "#000000", "#0d0d0d", "#161616", "#2a2a2a", "#333333"
FG, DIM, OFF = "#e6e6e6", "#9a9a9a", "#5a5a5a"
APK_TYPES = [("Game, exe or Android package", "*.exe *.apk *.xapk *.apks *.apkm"), ("All files", "*.*")]


def load_prefs() -> dict:
    try:
        return json.loads(PREFS.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def dark_theme(root: tk.Tk):
    """every widget black. The native Windows theme ignores colors, so this is built on clam, which takes them all"""
    style = ttk.Style(root)
    style.theme_use("clam")
    root.configure(bg=BG)
    style.configure(".", background=BG, foreground=FG, fieldbackground=FIELD, bordercolor=LINE, lightcolor=BG, darkcolor=BG,
                    troughcolor=BG, focuscolor=BG, insertcolor=FG, selectbackground="#3a3a3a", selectforeground="#ffffff",
                    font=("Segoe UI", 9))
    style.map(".", foreground=[("disabled", OFF)])
    style.configure("TButton", background=BTN, lightcolor=BTN, darkcolor=BTN, bordercolor=LINE, focuscolor=DIM, padding=(8, 3))
    style.map("TButton", background=[("disabled", BG), ("pressed", "#3a3a3a"), ("active", BTN_ON)],
              lightcolor=[("disabled", BG), ("active", BTN_ON)], darkcolor=[("disabled", BG), ("active", BTN_ON)],
              foreground=[("disabled", OFF)])
    for n in ("TEntry", "TCombobox"):
        style.configure(n, fieldbackground=FIELD, background=BTN, foreground=FG, bordercolor=LINE, lightcolor=FIELD,
                        darkcolor=FIELD, arrowcolor=FG, padding=3)
        style.map(n, fieldbackground=[("readonly", FIELD), ("disabled", BG)], foreground=[("disabled", OFF)],
                  background=[("active", BTN_ON)], bordercolor=[("focus", "#6a6a6a")], lightcolor=[("focus", FIELD)],
                  selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", FG)])
    style.configure("TCheckbutton", indicatorbackground=FIELD, indicatorforeground="#ffffff", upperbordercolor="#5a5a5a",
                    lowerbordercolor="#5a5a5a", focuscolor=DIM)
    style.map("TCheckbutton", background=[("active", BG)], indicatorbackground=[("active", BTN_ON), ("!active", FIELD)])
    for n in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(n, background=BTN_ON, troughcolor=BG, bordercolor=BG, lightcolor=BTN_ON, darkcolor=BTN_ON,
                        arrowcolor=DIM, gripcount=0, gripsize=0)
        style.map(n, background=[("disabled", BG), ("active", "#444444")], lightcolor=[("disabled", BG)],
                  darkcolor=[("disabled", BG)], arrowcolor=[("disabled", BG)])
    style.configure("TPanedwindow", background=LINE)
    style.configure("Sash", background=LINE, bordercolor=LINE, lightcolor=LINE, darkcolor=LINE, sashthickness=5, gripcount=0)
    # the combobox's drop-down list is a plain tk Listbox
    for k, v in (("background", FIELD), ("foreground", FG), ("selectBackground", "#3a3a3a"), ("selectForeground", "#ffffff")):
        root.option_add("*TCombobox*Listbox." + k, v)
    return style


def dark_titlebar(win):
    """Windows 10/11: dark title bar (black on 11); other systems keep theirs"""
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        for attr, val in ((20, 1), (35, 0x000000)):      # DWMWA_USE_IMMERSIVE_DARK_MODE, DWMWA_CAPTION_COLOR
            v = ctypes.c_int(val)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), 4)
    except Exception:
        pass


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.prefs = load_prefs()
        self.proc: subprocess.Popen | None = None
        self.q: queue.Queue = queue.Queue()
        root.title(f"UnityKit {__version__}")
        root.geometry(self.prefs.get("geometry", "1120x780"))
        root.minsize(900, 600)
        try:
            root.iconphoto(True, tk.PhotoImage(file=str(Path(__file__).resolve().parent / "assets" / "unitykit.png")))
        except tk.TclError:
            pass
        style = dark_theme(root)
        dark_titlebar(root)
        style.configure("Nav.TButton", anchor="w", padding=(12, 8), font=("Segoe UI", 10))
        style.configure("NavOn.TButton", anchor="w", padding=(12, 8), font=("Segoe UI Semibold", 10), foreground="#ffffff",
                        background=BTN_ON, lightcolor=BTN_ON, darkcolor=BTN_ON, bordercolor="#5a5a5a")
        style.configure("Nav.TButton", background=BG, lightcolor=BG, darkcolor=BG, bordercolor=BG)
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 15))
        style.configure("Group.TLabel", font=("Segoe UI Semibold", 10))
        style.configure("Step.TLabel", font=("Segoe UI Semibold", 9))
        style.configure("Dim.TLabel", foreground=DIM)
        style.configure("Status.TLabel", foreground="#c0c0c0", font=("Segoe UI", 9))

        self.v = {k: tk.StringVar(value=self.prefs.get(k, d)) for k, d in {
            "game": "", "project": "", "build_dir": "", "log_file": "", "scripts": "auto", "renderer": "webgpu",
            "threads": "coop", "port": "8080", "fmod": "", "webworks": "", "undo_topic": "", "address": "",
            "unity_version": ""}.items()}
        self.b = {k: tk.BooleanVar(value=self.prefs.get(k, d)) for k, d in {
            "dry_run": False, "aggressive": False, "install": False, "debug_build": False, "compress": True,
            "relift": False}.items()}
        self.status = tk.StringVar(value="Pick a game: a folder with <Game>.exe and <Game>_Data, the .exe, or an .apk/.xapk.")

        self._header()
        body = ttk.Panedwindow(root, orient="vertical")
        body.pack(fill="both", expand=True)
        top = ttk.Frame(body)
        body.add(top, weight=3)
        self._nav(top)
        self.page_host = ttk.Frame(top)
        self.page_host.pack(side="left", fill="both", expand=True)
        self._log(body)
        self.pages = {}
        self.show(self.prefs.get("page", "game"))
        self.v["game"].trace_add("write", lambda *_: self._game_changed())
        self._game_changed()
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(80, self._pump)

    # ------------------------------------------------------------------------------------------------- layout
    def _header(self):
        h = ttk.Frame(self.root, padding=(12, 10, 12, 4))
        h.pack(fill="x")
        h.columnconfigure(1, weight=1)
        ttk.Label(h, text="Game").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(h, textvariable=self.v["game"]).grid(row=0, column=1, sticky="ew")
        ttk.Button(h, text="Folder...", command=self.pick_game_dir).grid(row=0, column=2, padx=(6, 0))
        ttk.Button(h, text="File...", command=self.pick_game_file).grid(row=0, column=3, padx=(4, 0))
        ttk.Button(h, text="Settings", command=self.settings).grid(row=0, column=4, padx=(14, 0))
        ttk.Label(h, text="Project").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        ttk.Entry(h, textvariable=self.v["project"]).grid(row=1, column=1, sticky="ew", pady=(6, 0))
        ttk.Button(h, text="Folder...", command=lambda: self.pick_dir("project")).grid(row=1, column=2, padx=(6, 0), pady=(6, 0))
        ttk.Label(h, text="AssetRipper export / Unity project (filled in by Export)", style="Dim.TLabel").grid(
            row=1, column=3, columnspan=2, sticky="w", padx=(6, 0), pady=(6, 0))
        ttk.Label(h, textvariable=self.status, style="Status.TLabel").grid(row=2, column=1, columnspan=4, sticky="w", pady=(6, 0))

    def _nav(self, parent):
        nav = ttk.Frame(parent, padding=(8, 8))
        nav.pack(side="left", fill="y")
        self.nav_buttons = {}
        for sid, title, _ in STAGES:
            b = ttk.Button(nav, text=title, style="Nav.TButton", width=16, command=lambda s=sid: self.show(s))
            b.pack(fill="x", pady=1)
            self.nav_buttons[sid] = b
        tk.Frame(parent, width=1, bg=LINE).pack(side="left", fill="y")

    def _log(self, body):
        f = ttk.Frame(body, padding=(8, 4, 8, 8))
        body.add(f, weight=2)
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        ttk.Label(bar, text="Log", style="Group.TLabel").pack(side="left")
        self.run_label = ttk.Label(bar, text="", style="Dim.TLabel")
        self.run_label.pack(side="left", padx=10)
        ttk.Button(bar, text="Clear", command=lambda: self.text.delete("1.0", "end")).pack(side="right")
        self.stop_btn = ttk.Button(bar, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="right", padx=4)
        ttk.Checkbutton(bar, text="Dry run (project steps: preview, write nothing)", variable=self.b["dry_run"]).pack(side="right", padx=12)
        wrap = ttk.Frame(f)
        wrap.pack(fill="both", expand=True, pady=(4, 0))
        self.text = tk.Text(wrap, height=12, wrap="word", font=("Consolas", 9), bg=FIELD, fg=FG, relief="flat",
                            borderwidth=1, highlightthickness=1, highlightbackground=LINE, highlightcolor=LINE,
                            insertbackground=FG, selectbackground="#3a3a3a", selectforeground="#ffffff")
        sb = ttk.Scrollbar(wrap, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("cmd", foreground="#6fb3ff")
        self.text.tag_configure("err", foreground="#ff6b6b")
        self.text.tag_configure("ok", foreground="#5fd38d")

    def show(self, sid):
        if sid not in self.nav_buttons:
            sid = "game"
        for k, b in self.nav_buttons.items():
            b.configure(style="NavOn.TButton" if k == sid else "Nav.TButton")
        for p in self.pages.values():
            p.pack_forget()
        if sid not in self.pages:
            self.pages[sid] = self._page(sid)
        self.pages[sid].pack(fill="both", expand=True)
        self.page = sid

    def _page(self, sid):
        title, desc = next((t, d) for s, t, d in STAGES if s == sid)
        outer = ttk.Frame(self.page_host)
        canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0, bg=BG)
        sb = ttk.Scrollbar(outer, command=canvas.yview)
        inner = ttk.Frame(canvas, padding=(16, 12, 16, 16))
        win = canvas.create_window(0, 0, window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        wheel = lambda e: canvas.yview_scroll(int(-e.delta / 120), "units")
        outer.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", wheel))
        outer.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        inner.columnconfigure(1, weight=1)
        ttk.Label(inner, text=title, style="Title.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        d = ttk.Label(inner, text=desc, style="Dim.TLabel", wraplength=760, justify="left")
        d.grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 6))
        inner.bind("<Configure>", lambda e, d=d: d.configure(wraplength=max(400, e.width - 40)), add="+")
        r = 2
        extra = getattr(self, "_extra_" + sid, None)
        if extra:
            r = extra(inner, r)
        for group, entries in by_stage(sid).items():
            entries = [e for e in entries if e.gui]
            if not entries:
                continue
            ttk.Label(inner, text=group, style="Group.TLabel").grid(row=r, column=0, columnspan=3, sticky="w", pady=(12, 0))
            r += 1
            if group in GROUP_NOTES:
                n = ttk.Label(inner, text=GROUP_NOTES[group], style="Dim.TLabel", wraplength=760, justify="left")
                n.grid(row=r, column=0, columnspan=3, sticky="w")
                inner.bind("<Configure>", lambda e, n=n: n.configure(wraplength=max(400, e.width - 40)), add="+")
                r += 1
            tk.Frame(inner, height=1, bg=LINE).grid(row=r, column=0, columnspan=3, sticky="ew", pady=(2, 4))
            r += 1
            for e in entries:
                ttk.Button(inner, text="Run" if e.id not in ("info",) else "Detect", width=9,
                           command=lambda e=e: self.run_entry(e)).grid(row=r, column=0, sticky="nw", pady=3)
                row = ttk.Frame(inner)
                row.grid(row=r, column=1, columnspan=2, sticky="ew", padx=(10, 0), pady=3)
                ttk.Label(row, text=e.title + ("  (auto)" if e.auto else ""), style="Step.TLabel").pack(anchor="w")
                dl = ttk.Label(row, text=e.desc, style="Dim.TLabel", wraplength=700, justify="left")
                dl.pack(anchor="w")
                row.bind("<Configure>", lambda ev, dl=dl: dl.configure(wraplength=max(300, ev.width - 10)))
                opt = getattr(self, "_opt_" + e.id, None)
                if opt:
                    o = ttk.Frame(row)
                    o.pack(anchor="w", pady=(3, 0))
                    opt(o)
                r += 1
        return outer

    # ---------------------------------------------------------------------------------- per-page extras / options
    def _field(self, parent, label, key, width=48, browse=None):
        ttk.Label(parent, text=label).pack(side="left")
        ttk.Entry(parent, textvariable=self.v[key], width=width).pack(side="left", padx=4)
        if browse == "dir":
            ttk.Button(parent, text="...", width=3, command=lambda: self.pick_dir(key)).pack(side="left")
        elif browse:
            ttk.Button(parent, text="...", width=3, command=lambda: self.pick_file(key, browse)).pack(side="left")

    def _combo(self, parent, label, key, values, width=10):
        ttk.Label(parent, text=label).pack(side="left", padx=(0, 2))
        ttk.Combobox(parent, textvariable=self.v[key], values=values, width=width, state="readonly").pack(side="left", padx=(0, 10))

    def _extra_fix(self, inner, r):
        f = ttk.Frame(inner)
        f.grid(row=r, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Button(f, text="Auto port", command=lambda: self.run_steps("auto")).pack(side="left")
        ttk.Label(f, text="runs every (auto) step in order; IL2CPP-only steps are skipped on Mono games",
                  style="Dim.TLabel").pack(side="left", padx=8)
        return r + 1

    def _extra_serve(self, inner, r):
        f = ttk.Frame(inner)
        f.grid(row=r, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self._field(f, "Build folder", "build_dir", 60, "dir")
        self._field(f, "  Port", "port", 6)
        return r + 1

    def _extra_logs(self, inner, r):
        f = ttk.Frame(inner)
        f.grid(row=r, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self._field(f, "Log file", "log_file", 70, [("Logs", "*.txt *.log"), ("All files", "*.*")])
        return r + 1

    def _opt_export(self, o):
        self._combo(o, "Scripts", "scripts", ["auto", "dll", "decompile"])
        ttk.Label(o, text="auto: dll for Mono, decompile for IL2CPP", style="Dim.TLabel").pack(side="left")

    def _opt_compile(self, o):
        ttk.Checkbutton(o, text="Aggressive (stub what can't be fixed)", variable=self.b["aggressive"]).pack(side="left")

    def _opt_fixlog(self, o):
        self._field(o, "Editor.log", "log_file", 50, [("Logs", "*.log *.txt"), ("All files", "*.*")])

    def _opt_fmod_swap(self, o):
        self._field(o, "FMOD for Unity package", "fmod", 44, [("Unity package", "*.unitypackage")])

    def _opt_webworks(self, o):
        self._field(o, "Server URL", "webworks", 40)

    def _opt_build(self, o):
        self._combo(o, "Renderer", "renderer", ["webgpu", "webgl2"])
        self._combo(o, "Threads", "threads", ["coop", "real"], 6)
        ttk.Checkbutton(o, text="Compress", variable=self.b["compress"]).pack(side="left")
        ttk.Checkbutton(o, text="Lift again", variable=self.b["relift"]).pack(side="left", padx=(10, 0))
        ttk.Button(o, text="Overrides folder", command=self.open_overrides).pack(side="left", padx=(10, 0))
        ttk.Label(o, text="rebuilds recompile only what changed", style="Dim.TLabel").pack(side="left", padx=6)

    def open_overrides(self):
        """builds/<game>/overrides: files there replace the game's own in the web package (the game is never touched)"""
        from .detect import detect
        g = detect(self.v["game"].get().strip().strip('"')) if self.v["game"].get().strip() else None
        if not g:
            return messagebox.showinfo("UnityKit", "Pick a Windows game first (the Game box at the top).")
        d = BUILDS / (g.name or g.source.stem).replace(" ", "_") / "overrides"
        d.mkdir(parents=True, exist_ok=True)
        readme = d / "README.txt"
        if not readme.exists():
            readme.write_text("Put edited game files here at their path under the game folder, e.g.\n"
                              f"  {g.data_dir.name}/StreamingAssets/some.bundle\n"
                              "They replace the game's own files in the web build (Build > Static recompile). "
                              "The game folder is never changed.\n", encoding="utf-8")
        os.startfile(str(d))

    def _opt_emsdk(self, o):
        ttk.Button(o, text="Install Emscripten", command=lambda: self.run(["emsdk", "--install"])).pack(side="left")

    def _opt_webgl(self, o):
        ttk.Checkbutton(o, text="Install Unity automatically (Hub, the game's Editor + WebGL, several GB)",
                        variable=self.b["install"]).pack(side="left")

    def _opt_build_step(self, o):
        ttk.Checkbutton(o, text="Debug build (symbols + stack traces)", variable=self.b["debug_build"]).pack(side="left")

    def _opt_unity(self, o):
        self._field(o, "Install version", "unity_version", 14)
        ttk.Button(o, text="Install", command=self.install_unity).pack(side="left", padx=4)

    def _opt_addr(self, o):
        self._field(o, "Address (hex)", "address", 18)

    def _opt_undo(self, o):
        self._field(o, "Topic", "undo_topic", 20)
        ttk.Label(o, text="names come from 'List what can be undone'", style="Dim.TLabel").pack(side="left", padx=6)

    # ------------------------------------------------------------------------------------------- picking things
    def pick_game_dir(self):
        d = filedialog.askdirectory(title="Game folder (with <Game>.exe and <Game>_Data), or split-APK folder")
        if d:
            self.v["game"].set(str(Path(d)))

    def pick_game_file(self):
        f = filedialog.askopenfilename(title="Game .exe or Android package", filetypes=APK_TYPES)
        if f:
            self.v["game"].set(str(Path(f)))

    def pick_dir(self, key):
        d = filedialog.askdirectory(title=key.replace("_", " ").capitalize())
        if d:
            self.v[key].set(str(Path(d)))

    def pick_file(self, key, types):
        f = filedialog.askopenfilename(filetypes=types)
        if f:
            self.v[key].set(str(Path(f)))

    def _game_changed(self):
        g = self.v["game"].get().strip().strip('"')
        if not g:
            return
        threading.Thread(target=self._quick_detect, args=(g,), daemon=True).start()

    def _quick_detect(self, g):
        """the status line: what the game is, without unpacking anything (Detect does the full check)"""
        from . import apk
        from .detect import detect
        try:
            p = Path(g)
            if not p.exists():
                text = "Not found: " + g
            elif (w := detect(p)):
                text = (f"{w.name}  ·  Unity {w.unity_version or '?'}  ·  {w.backend.upper()}  ·  Windows {w.arch}  ·  "
                        + ("Static recompile and the Unity WebGL rebuild both fit (WebGL rebuild is the fast path)"
                           if w.backend == "mono" else "Static recompile fits" if w.backend == "il2cpp" else ""))
                self.root.after(0, self._default_project, w.name or p.name)
            elif apk.is_apk_input(p):
                if p.is_dir() and (p / "assets" / "bin" / "Data").is_dir():
                    a = apk.inspect(p, log=lambda *_: None)
                    text = (f"{a.name}  ·  Unity {a.unity_version or '?'}  ·  {a.backend.upper()}  ·  Android "
                            f"{', '.join(a.abis)}" + ("  ·  PROTECTED: " + "; ".join(a.protections) if a.protected else ""))
                else:
                    text = "Android package: press Detect (Game page) to unpack it and check it"
            else:
                text = "Not a Unity game folder I know (expected <Game>.exe + <Game>_Data, or an APK)"
        except Exception as e:
            text = f"Couldn't read it: {e}"
        self.root.after(0, self.status.set, text)

    def _default_project(self, name):
        if not self.v["project"].get().strip():
            proj = webgl_dir(name) / "project" / "ExportedProject"
            if (proj / "Assets").is_dir():
                self.v["project"].set(str(proj))

    # --------------------------------------------------------------------------------------------- running things
    def need(self, key, what):
        val = self.v[key].get().strip().strip('"')
        if not val:
            messagebox.showinfo("UnityKit", f"Set the {what} first.")
            return None
        return val

    def ctx_args(self, need_game=False, need_project=False):
        game = self.v["game"].get().strip().strip('"')
        proj = self.v["project"].get().strip().strip('"')
        if need_game and not game:
            messagebox.showinfo("UnityKit", "Pick a game first (the Game box at the top).")
            return None
        if need_project and not proj:
            messagebox.showinfo("UnityKit", "Set the Project box first (run Rip / Export, or pick an export).")
            return None
        args = []
        if game:
            args += ["--game", game]
        if proj:
            args += ["--project", proj]
        if self.b["dry_run"].get():
            args.append("--dry-run")
        return args

    def run_steps(self, ids, need_game=False, extra=()):
        a = self.ctx_args(need_game=need_game, need_project=not need_game)
        if a is None:
            return
        self.run(["run", ids, *a, *extra])

    def run_entry(self, e):
        v = lambda k: self.v[k].get().strip().strip('"')
        if e.kind == "step":
            extra = []
            if e.id == "export":
                a = self.ctx_args(need_game=True)
                if a is None:
                    return
                if v("scripts") != "auto":
                    a += ["--scripts", v("scripts")]
                return self.run(["run", "export", *a])
            if e.id in ("recon",):
                a = self.ctx_args()
                if not a or a == ["--dry-run"]:
                    return messagebox.showinfo("UnityKit", "Pick a game or a project first.")
                return self.run(["run", "recon", *a])
            if e.id == "il2_run":
                return self.run_steps("il2_run", need_game=True)
            if e.id == "compile" and self.b["aggressive"].get():
                extra.append("--aggressive")
            if e.id in ("fixlog", "sh_from_log") and v("log_file"):
                extra += ["--log", v("log_file")]
            if e.id == "fmod_swap" and v("fmod"):
                extra += ["--fmod-package", v("fmod")]
            if e.id == "webworks" and v("webworks"):
                extra += ["--webworks-url", v("webworks")]
            if e.id in ("split", "host_ps"):
                b = self.need("build_dir", "Build folder (Serve / Test page)")
                if not b:
                    return
                extra += ["--build-dir", b]
            if e.id == "build_step":
                self._save_setting("webgl_debug_build", self.b["debug_build"].get())
            if e.id == "undo":
                t = self.need("undo_topic", "undo topic")
                if not t:
                    return
                if not messagebox.askyesno("UnityKit", f"Undo '{t}'? The current files are saved first."):
                    return
                extra += ["--undo-topic", t]
            if e.id == "eu_guids" and not messagebox.askyesno("UnityKit", "Regenerating script GUIDs breaks "
                                                              "AssetRipper's scene links. Run it anyway?"):
                return
            return self.run_steps(e.id, extra=extra)
        # commands
        game = v("game")
        if e.id in ("info", "apk", "symbols", "build", "webgl") and not game:
            return messagebox.showinfo("UnityKit", "Pick a game first (the Game box at the top).")
        if e.id == "info":
            return self.run(["info", game])
        if e.id == "apk":
            return self.run(["apk", game])
        if e.id == "symbols":
            return self.run(["symbols", game, "-o", str(BUILDS / (Path(game).stem.replace(" ", "_") + "-symbols.txt"))])
        if e.id == "fixproject":
            p = self.need("project", "Project box")
            if p:
                self.run(["fixproject", p] + (["--dry-run"] if self.b["dry_run"].get() else []))
            return
        if e.id == "build":
            return self.run(["build", game, "--renderer", v("renderer"), "--threads", v("threads")]
                            + ([] if self.b["compress"].get() else ["--no-compress"])
                            + (["--relift"] if self.b["relift"].get() else []))
        if e.id == "webgl":
            a = ["webgl", game] + (["--install"] if self.b["install"].get() else [])
            p = v("project")
            if p:
                a += ["--project", str(Path(p).parent if Path(p).name == "ExportedProject" else p)]
            return self.run(a)
        if e.id in ("emsdk", "unity", "doctor", "selftest", "tools"):
            return self.run([e.id])
        if e.id in ("serve", "recompress", "addr"):
            b = self.need("build_dir", "Build folder")
            if not b:
                return
            if e.id == "serve":
                return self.run(["serve", b, "--port", v("port") or "8080"])
            if e.id == "recompress":
                return self.run(["recompress", b])
            ad = self.need("address", "address")
            return ad and self.run(["addr", b, ad])
        if e.id == "logs":
            f = self.need("log_file", "Log file")
            if f:
                self.run(["logs", f] + (["--project", v("project")] if v("project") else []))
            return
        messagebox.showinfo("UnityKit", f"'{e.id}' runs from the command line: unitykit {e.usage}")

    def install_unity(self):
        ver = self.need("unity_version", "Unity version to install (e.g. 2019.4.36f1)")
        if ver:
            self.run(["unity", "--install", ver])

    def _save_setting(self, key, value):
        from .rip.context import load_settings, save_settings
        s = load_settings()
        s[key] = value
        save_settings(s)

    def run(self, args):
        if self.proc and self.proc.poll() is None:
            messagebox.showinfo("UnityKit", "Something is still running. Stop it first (Stop, above the log).")
            return
        self.save_prefs()
        cmd = cli_prefix() + [str(a) for a in args]
        self.say("> unitykit " + " ".join(f'"{a}"' if " " in str(a) else str(a) for a in args), "cmd")
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        try:
            self.proc = subprocess.Popen(cmd, cwd=str(HOME), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, env=env, creationflags=NOWIN)
        except OSError as ex:
            self.say(f"couldn't start: {ex}", "err")
            return
        self.stop_btn.configure(state="normal")
        self.run_label.configure(text="running: " + str(args[0]) + (" " + str(args[1]) if args[0] == "run" else ""))
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()

    def _reader(self, proc):
        for raw in iter(proc.stdout.readline, b""):
            self.q.put(("line", raw.decode("utf-8", errors="replace").rstrip("\r\n")))
        proc.wait()
        self.q.put(("end", proc.returncode))

    def _pump(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "line":
                    self._on_line(val)
                else:
                    self.stop_btn.configure(state="disabled")
                    self.run_label.configure(text="")
                    self.say(f"(finished, exit code {val})" if val == 0 else f"(stopped, exit code {val})",
                             "ok" if val == 0 else "err")
        except queue.Empty:
            pass
        self.root.after(80, self._pump)

    def _on_line(self, line):
        tag = "err" if re.search(r"✖|^error|Traceback|PROTECTED", line) else ("ok" if "✓" in line else None)
        self.say(line, tag)
        m = re.match(r"\s*project:\s+(.+ExportedProject)\s*$", line) or re.match(r"^project:\s+(.+)$", line)
        if m and Path(m.group(1).strip()).is_dir():
            self.v["project"].set(m.group(1).strip())
        m = re.match(r"^done:\s+(.+)$", line) or re.search(r'serve "(.+?)"', line) or \
            re.search(r"Build succeeded -> (.+)$", line)
        if m and Path(m.group(1).strip()).is_dir():
            self.v["build_dir"].set(m.group(1).strip())

    def say(self, line, tag=None):
        at_end = self.text.yview()[1] > 0.98
        self.text.insert("end", line + "\n", tag or ())
        if int(self.text.index("end-1c").split(".")[0]) > 20000:
            self.text.delete("1.0", "2000.0")
        if at_end:
            self.text.see("end")

    def stop(self):
        p = self.proc
        if p and p.poll() is None:
            self.say("(stopping...)", "err")
            if os.name == "nt":       # the whole tree: AssetRipper, Unity, Emscripten, the server
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, creationflags=NOWIN)
            else:
                p.terminate()

    # ----------------------------------------------------------------------------------------------- settings
    def settings(self):
        from .rip.context import guess_tool_paths, load_settings, save_settings
        s = guess_tool_paths(load_settings())
        w = tk.Toplevel(self.root)
        w.title("UnityKit settings")
        w.configure(bg=BG)
        w.transient(self.root)
        w.after(1, dark_titlebar, w)       # once transient() has given it its final frame
        f = ttk.Frame(w, padding=14)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        rows = [("assetripper_exe", "AssetRipper .exe", "file"), ("unity_exe_override", "Unity.exe (instead of the "
                "game's version)", "file"), ("il2csharp_dir", "il2csharp folder", "dir"),
                ("euphoria_py", "Euphoria.py (optional)", "file"), ("python_exe", "Python for helper scripts", "file"),
                ("fmod_package", "FMOD for Unity package", "file"), ("serve_port", "Port for Unity WebGL builds", "")]
        vars_ = {}
        for i, (k, label, kind) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=3)
            vars_[k] = tk.StringVar(value=str(s.get(k, "") or ""))
            ttk.Entry(f, textvariable=vars_[k], width=70).grid(row=i, column=1, sticky="ew", padx=6)
            if kind:
                def pick(k=k, kind=kind):
                    x = filedialog.askdirectory() if kind == "dir" else filedialog.askopenfilename()
                    if x:
                        vars_[k].set(str(Path(x)))
                ttk.Button(f, text="...", width=3, command=pick).grid(row=i, column=2)
        ttk.Label(f, text=f"Saved in {Path.home() / '.unitykit.json'}. Empty boxes are found automatically.",
                  style="Dim.TLabel").grid(row=len(rows), column=0, columnspan=3, sticky="w", pady=(8, 0))

        def save():
            for k, var in vars_.items():
                val = var.get().strip()
                s[k] = int(val) if k == "serve_port" and val.isdigit() else val
            save_settings(s)
            w.destroy()
        b = ttk.Frame(f)
        b.grid(row=len(rows) + 1, column=0, columnspan=3, sticky="e", pady=(10, 0))
        ttk.Button(b, text="Save", command=save).pack(side="right")
        ttk.Button(b, text="Cancel", command=w.destroy).pack(side="right", padx=6)

    def save_prefs(self):
        d = {k: v.get() for k, v in self.v.items()}
        d.update({k: v.get() for k, v in self.b.items()})
        d["page"] = getattr(self, "page", "game")
        d["geometry"] = self.root.geometry()
        try:
            PREFS.parent.mkdir(parents=True, exist_ok=True)
            PREFS.write_text(json.dumps(d, indent=1), "utf-8")
        except OSError:
            pass

    def close(self):
        if self.proc and self.proc.poll() is None:
            if not messagebox.askyesno("UnityKit", "Something is still running. Stop it and close?"):
                return
            self.stop()
        self.save_prefs()
        self.root.destroy()


def main():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
