"""Runs Euphoria.py's fixers from inside RipKit, with RipKit's backups and dry-run.

Euphoria writes files with Path.write_text. While one of its fixers runs, RipKit wraps that method so
every file is backed up (to _unitykit/backup_euphoria) before Euphoria changes it - or, in dry-run, the
write is only logged. Euphoria itself is not modified.
"""
import importlib.util
import pathlib
import sys
from contextlib import contextmanager
from pathlib import Path

from .context import StepError

_mod = None

FIXES = {
    "tmp_shader": ("Inject WASM TMP shader + apply to TMP materials", "Fixes invisible/pink TextMeshPro text on WebGL"),
    "broken_shaders": ("Fix broken material shader refs", "Materials pointing at missing shaders -> best project match or Standard"),
    "missing_scripts": ("Re-link missing script refs", "MonoBehaviours with a zero/missing m_Script -> best-matching script"),
    "tmp_scan": ("Scan TMP components (read-only)", "Lists every TextMeshPro object and where it lives"),
    "script_guids": ("Regenerate script GUIDs (DANGER)", "Rewrites every .cs.meta GUID from a hash. Breaks AssetRipper scene links "
                                                         "unless you re-link afterwards - only for projects you built by hand"),
}


def load(ctx):
    global _mod
    if _mod is not None:
        return _mod
    p = ctx.settings.get("euphoria_py")
    if not p or not Path(p).exists():
        raise StepError("Euphoria.py not found - set its path in Settings")
    spec = importlib.util.spec_from_file_location("euphoria_ext", p)
    m = importlib.util.module_from_spec(spec)
    sys.modules["euphoria_ext"] = m
    try:
        spec.loader.exec_module(m)
    except Exception as e:
        sys.modules.pop("euphoria_ext", None)
        raise StepError(f"Couldn't load Euphoria.py: {e}")
    _mod = m
    return m


@contextmanager
def guarded(ctx):
    orig_write = pathlib.Path.write_text
    orig_mkdir = pathlib.Path.mkdir

    def write_text(self, data, *a, **kw):
        if ctx.dry_run:
            ctx.log(f"    (dry run) would write {ctx.rel(self)}")
            return len(data)
        if self.exists():
            ctx.backup(self, "euphoria")
        return orig_write(self, data, *a, **kw)

    def mkdir(self, *a, **kw):
        if ctx.dry_run:
            return None
        return orig_mkdir(self, *a, **kw)
    pathlib.Path.write_text = write_text
    pathlib.Path.mkdir = mkdir
    try:
        yield
    finally:
        pathlib.Path.write_text = orig_write
        pathlib.Path.mkdir = orig_mkdir


def run(ctx, which):
    proj = ctx.project
    if not proj:
        raise StepError("Euphoria fixes need a Unity project")
    m = load(ctx)
    log = lambda s: ctx.log("  " + str(s))
    with guarded(ctx):
        if which == "tmp_shader":
            ok, msg = m.inject_shader(Path(proj))
            log(msg)
            if not ok:
                raise StepError(msg)
            if ctx.dry_run:
                log("(dry run: materials not patched because the shader wasn't written)")
                return
            n, errs = m.apply_wasm_shader_to_tmp_materials(Path(proj), log)
            return n
        if which == "broken_shaders":
            return m.fix_broken_shaders(Path(proj), log)
        if which == "missing_scripts":
            return m.fix_missing_script_refs(Path(proj), log)
        if which == "tmp_scan":
            return m.scan_tmp_components(Path(proj), log)
        if which == "script_guids":
            return m.fix_script_guids(Path(proj), log)
    raise StepError(f"unknown Euphoria fix {which}")


def launch_gui(ctx):
    import subprocess
    p = ctx.settings.get("euphoria_py")
    if not p or not Path(p).exists():
        raise StepError("Euphoria.py not found - set its path in Settings")
    py = ctx.settings.get("python_exe") or sys.executable
    pyw = Path(py).with_name("pythonw.exe")
    subprocess.Popen([str(pyw if pyw.exists() else py), p], cwd=str(Path(p).parent))
    ctx.ok("Euphoria opened")
