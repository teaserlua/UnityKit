"""Shared state for every RipKit step: paths, settings, logging, backups and quarantine.

Two rules from the porting guide are enforced here so no step can forget them:
  * never delete anything - files are *moved* into <base>/UpgradeQuarantine/<topic>/<relative path>
  * back up a file before editing it - into <base>/_unitykit/backup_<topic>/<relative path>,
    and never overwrite a backup that already exists (the first backup is the original).
Every write also respects dry-run mode, so any step can be previewed first.
"""
import json
import os
import shutil
import time
from pathlib import Path

SETTINGS_PATH = Path.home() / ".unitykit.json"

DEFAULT_SETTINGS = {
    # tools
    "assetripper_exe": "",
    "il2csharp_dir": "",
    "euphoria_py": "",
    "unity_editors_dir": r"C:\Program Files\Unity\Hub\Editor",
    "unity_exe_override": "",
    "python_exe": "",
    # webgl
    "webgl_memory_initial": 512,
    "webgl_memory_max": 2048,
    "webgl_memory_legacy": 1024,
    "webgl_compression": "Gzip",
    "webgl_exceptions": "FullWithoutStacktrace",
    "webgl_max_texture": 2048,
    "webgl_particle_cap": 1000,
    "webgl_debug_build": False,
    "webgl_template": True,
    "webgl_max_dpr": 1.25,
    "split_mb": 19,
    "serve_port": 3000,
    "auto_export": True,
    # middleware
    "fmod_package": "",
    "webworks_url": "",
    # shaders
    "huge_shader_mb": 4.0,
    # misc
    "theme": "Dark Blue",
    "last_target": "",
    "custom_tools": [],
}


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        if SETTINGS_PATH.exists():
            s.update(json.loads(SETTINGS_PATH.read_text(encoding="utf-8")))
    except Exception:
        pass
    for k in [k for k in s if k.startswith("credit_")]:      # RipKit's menu credit is not part of UnityKit
        s.pop(k)
    import sys
    if getattr(sys, "frozen", False) and not s.get("python_exe"):
        s["python_exe"] = ""       # il2csharp runs on UnityKit.exe's own Python (--run-py)
    return s


def save_settings(s):
    try:
        SETTINGS_PATH.write_text(json.dumps(s, indent=2), encoding="utf-8")
    except Exception:
        pass


def guess_tool_paths(s):
    """Fill empty tool paths: AssetRipper and il2csharp come from UnityKit's own finders (tools/ in UnityKit, then
    Downloads), Euphoria.py from Downloads. Nothing is copied: tools are used where they are installed."""
    from .. import ripper
    if not s.get("assetripper_exe") or not Path(s["assetripper_exe"]).exists():
        ar = ripper.find_assetripper()
        s["assetripper_exe"] = str(ar) if ar else ""
    if not s.get("il2csharp_dir") or not (Path(s["il2csharp_dir"]) / "il2csharp.py").exists():
        il = ripper.find_il2csharp()
        s["il2csharp_dir"] = str(il.parent) if il else ""
    if not s.get("euphoria_py") or not Path(s["euphoria_py"]).exists():
        dl = Path.home() / "Downloads"
        for c in [dl / "Euphoria.py", dl / "euphoria.py", dl / "Euphoria" / "Euphoria.py"]:
            if c.exists():
                s["euphoria_py"] = str(c)
                break
    return s

class StepError(Exception):
    pass


class Context:
    """Paths + logging + safe file operations for one project."""

    def __init__(self, settings=None, log=None, dry_run=False):
        self.settings = settings if settings is not None else load_settings()
        self._log = log or (lambda msg: print(msg))
        self.dry_run = dry_run
        self.game_dir = None       # the shipped game install (has <Name>_Data)
        self.export_root = None    # AssetRipper export root (holds ExportedProject)
        self.project = None        # the Unity project (holds Assets)
        self.recon = None          # detect.Recon, once run
        self.export_dest = None    # where the export step should write (a Project path that doesn't hold a project yet)
        self.stats = {}
        self.cancel_flag = False

    # ------------------------------------------------------------------ logging
    def log(self, msg=""):
        self._log(str(msg))

    def warn(self, msg):
        self._log("  ⚠  " + str(msg))

    def ok(self, msg):
        self._log("  ✓  " + str(msg))

    def check_cancel(self):
        if self.cancel_flag:
            raise StepError("cancelled")

    # ------------------------------------------------------------------ paths
    def set_target(self, path):
        """Accept a game folder, an AssetRipper export root, or a Unity project, and work out the rest."""
        p = Path(path).expanduser().resolve()
        if not p.exists():
            raise StepError(f"Not found: {p}")
        self.game_dir = self.export_root = self.project = None
        if p.is_file():
            p = p.parent
        # people often pick <Game>_Data itself: the game folder is the one that holds it
        if p.name.endswith("_Data") and p.is_dir() and not (p / "Assets").is_dir():
            p = p.parent
        if (p / "assets" / "bin" / "Data").is_dir() and not (p / "ProjectSettings").exists():
            self.game_dir = p          # unzipped Android APK (checked first: 'assets' == 'Assets' on Windows)
        elif (p / "Assets").is_dir() and (p / "ProjectSettings").exists():
            self.project = p
            if p.name == "ExportedProject":
                self.export_root = p.parent
        elif (p / "ExportedProject" / "Assets").is_dir():
            self.export_root = p
            self.project = p / "ExportedProject"
        elif (p / "Assets").is_dir():
            self.project = p
        elif any(c.name.endswith("_Data") and c.is_dir() for c in p.iterdir()):
            self.game_dir = p
        else:
            raise StepError("Couldn't tell what this folder is. Pick a game folder (with <Game>_Data, or an unzipped APK), "
                            "an AssetRipper export, or a Unity project (with Assets).")
        return self

    @property
    def base(self):
        """Where notes, backups and quarantine live (never inside Assets)."""
        if self.export_root:
            return self.export_root
        if self.project:
            return self.project
        if self.game_dir:
            # never write next to the game (a Steam library, Program Files): UnityKit's builds/<game>_webgl
            from ..paths import webgl_dir
            from .assetripper import game_name
            return webgl_dir(game_name(self.game_dir))
        raise StepError("No game or project selected")

    @property
    def notes(self):
        return self.base / "_unitykit"

    @property
    def assets(self):
        if not self.project:
            raise StepError("This step needs a Unity project (export the game first)")
        return self.project / "Assets"

    def require_project(self):
        return self.assets

    def rel(self, path):
        path = Path(path)
        for root in [self.project, self.export_root, self.game_dir]:
            if root:
                try:
                    return path.resolve().relative_to(root.resolve())
                except Exception:
                    pass
        return Path(path.name)

    # ------------------------------------------------------------------ safe ops
    def backup(self, path, topic):
        path = Path(path)
        if not path.exists():
            return None
        dest = self.notes / ("backup_" + topic) / self.rel(path)
        if dest.exists() or self.dry_run:
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        return dest

    def write_text(self, path, text, topic, encoding="utf-8", bom=None):
        """Back up then write. Keeps an existing UTF-8 BOM unless told otherwise."""
        path = Path(path)
        if self.dry_run:
            self.stats["would_write"] = self.stats.get("would_write", 0) + 1
            return False
        if path.exists():
            if bom is None:
                with open(path, "rb") as f:
                    bom = f.read(3) == b"\xef\xbb\xbf"
            self.backup(path, topic)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode(encoding)
        if bom:
            data = b"\xef\xbb\xbf" + data
        with open(path, "wb") as f:
            f.write(data)
        self.stats["written"] = self.stats.get("written", 0) + 1
        return True

    def record_added(self, path, topic):
        """Remember a file a step added, so undoing the topic sets it aside."""
        if self.dry_run:
            return
        f = self.notes / f"added_{topic}.txt"
        rel = self.rel(path).as_posix()
        old = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
        if rel not in old:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("\n".join(old + [rel]) + "\n", encoding="utf-8")

    def quarantine(self, path, topic):
        """Move a file or folder (plus its .meta) out of the way. Never deletes."""
        path = Path(path)
        if not path.exists():
            return None
        dest = self.base / "UpgradeQuarantine" / topic / self.rel(path)
        if self.dry_run:
            return dest
        if dest.exists():
            dest = dest.with_name(dest.name + ".dup" + time.strftime("%Y%m%d%H%M%S"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(dest))
        meta = Path(str(path) + ".meta")
        if meta.exists():
            shutil.move(str(meta), str(dest) + ".meta")
        self.stats["quarantined"] = self.stats.get("quarantined", 0) + 1
        return dest

    def note(self, name, text):
        """Write a report into the notes folder (reports are written even in dry-run)."""
        self.notes.mkdir(parents=True, exist_ok=True)
        p = self.notes / name
        p.write_text(text, encoding="utf-8")
        return p


def read_text(path):
    """Read source text tolerant of BOMs and odd encodings. Returns (text, newline)."""
    with open(path, "rb") as f:
        b = f.read()
    if b.startswith(b"\xef\xbb\xbf"):
        b = b[3:]
    try:
        t = b.decode("utf-8")
    except UnicodeDecodeError:
        t = b.decode("latin-1")
    nl = "\r\n" if "\r\n" in t else "\n"
    return t, nl
