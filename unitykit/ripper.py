"""Decompiles a Unity game into a Unity project with AssetRipper, then repairs the project (projectfix).

AssetRipper runs headless and is driven over its local web API (the same requests its own page sends), so no window
opens. Its location: --assetripper, the UEW_ASSETRIPPER variable, or the usual download folder.

    python -m unitykit.ripper <game folder> <output folder> [--assetripper PATH] [--no-fix]

The project lands in <output>/ExportedProject (AssetRipper's layout), with AuxiliaryFiles beside it."""
from __future__ import annotations

import argparse
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from .paths import TOOLS as TOOLS_DIR

# AssetRipper built into UnityKit: tools/AssetRipper (inside UnityKit.exe it travels as tools/AssetRipper.zip and is
# unpacked once into %LOCALAPPDATA%/UnityKit/tools/AssetRipper, so each run doesn't re-extract 150 MB)
LOCAL_TOOLS = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "UnityKit" / "tools"
DEFAULT_PATHS = [
    TOOLS_DIR / "AssetRipper",
    LOCAL_TOOLS / "AssetRipper",
    Path(os.environ.get("USERPROFILE", "")) / "Downloads" / "AssetRipper_win_x64" / "AssetRipper_win_x64",
    Path(os.environ.get("USERPROFILE", "")) / "Downloads" / "AssetRipper_win_x64",
    Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "UnityKit" / "AssetRipper",      # the free one, downloaded
]


def unpack_bundled_assetripper():
    """UnityKit.exe: unpack the AssetRipper it carries (tools/AssetRipper.zip) next to the user's data, once per version"""
    z = TOOLS_DIR / "AssetRipper.zip"
    if not z.is_file():
        return None
    dest = LOCAL_TOOLS / "AssetRipper"
    stamp = dest / ".unitykit_zip"
    sig = f"{z.stat().st_size}"
    try:
        if stamp.read_text("utf-8") == sig:
            return dest
    except OSError:
        pass
    import zipfile
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(z) as zf:
        zf.extractall(dest)
    stamp.write_text(sig, "utf-8")
    return dest
def full_assetripper(exe):
    """True for the licensed AssetRipper build (its key beside the exe): shader decompile works there"""
    exe = Path(exe)
    return (exe.parent / "premium-access.key").is_file() or "Premium" in exe.name


EXE_NAMES = ["AssetRipper.GUI.Premium.exe", "AssetRipper.GUI.Free.exe", "AssetRipper.GUI.exe", "AssetRipper.exe"]

# settings that give a project closest to the original: decompiled game scripts with package code kept as DLLs
# (projectfix turns those into real packages), decompiled shaders (Dummy on the free build), real textures
SETTINGS = {
    "EnableStaticMeshSeparation": "true", "PreferOriginalTextureExtension": "true",
    "DefaultVersion": "0.0.0a0", "TargetVersion": "0.0.0a0",
    "BundledAssetsExportMode": "DirectExport", "ScriptContentLevel": "Level2", "AudioExportFormat": "Default",
    "ImageExportFormat": "Png", "LightmapTextureExportFormat": "Image", "SpriteExportMode": "Yaml",
    "ShaderExportMode": "Decompile", "TextExportMode": "Parse", "ScriptLanguageVersion": "AutoSafe", "ScriptExportMode": "Hybrid",
}


IL2CSHARP_PATHS = [
    TOOLS_DIR / "il2csharp-improved",                     # bundled (MIT, with RipKit's ARM64 lifter)
    Path(os.environ.get("USERPROFILE", "")) / "Downloads" / "il2csharp-main" / "il2csharp-main",
    Path(os.environ.get("USERPROFILE", "")) / "Downloads" / "il2csharp-main",
    Path(os.environ.get("USERPROFILE", "")) / "Downloads" / "il2csharp-improved",
]


def find_il2csharp(given=None):
    cands = ([Path(given)] if given else []) + ([Path(os.environ["UEW_IL2CSHARP"])] if os.environ.get("UEW_IL2CSHARP") else []) + IL2CSHARP_PATHS
    for c in cands:
        f = c if c.name == "il2csharp.py" else c / "il2csharp.py"
        if f.is_file():
            return f
    return None


def il2cpp_bodies(game, out, tool=None, only="Assembly-CSharp", log=print):
    """IL2CPP games: AssetRipper can only give empty methods; il2csharp rebuilds the bodies from the native code.
    Written to <out>/Il2CppSource (beside the project, not compiled by Unity) as a reference to port code from."""
    script = find_il2csharp(tool)
    if not script:
        log("  il2csharp not found (pass --il2csharp or set UEW_IL2CSHARP): IL2CPP scripts stay as signatures only")
        return None
    dest = Path(out) / "Il2CppSource"
    log(f"il2csharp: rebuilding method bodies of {only} into {dest}")
    # inside UnityKit.exe, sys.executable is the exe: its --run-py runs a script with the packaged Python
    py = [sys.executable, "--run-py"] if getattr(sys, "frozen", False) else [sys.executable]
    cmd = [*py, str(script), str(game), "-o", str(dest), "--publicize", "--workers", "0", "-q", "--json"]
    if only:
        cmd += ["--only", only]
    r = subprocess.run(cmd, cwd=str(script.parent), capture_output=True, text=True, encoding="utf-8", errors="replace")
    text = (r.stdout + r.stderr).strip()
    if "not a global-metadata.dat" in text or "could not read metadata" in text:
        log("  the game's global-metadata.dat is encrypted or in a custom format (anti-tamper); il2csharp and AssetRipper "
            "can't read it, so the project has no script code")
        return None
    for line in text.splitlines()[-3:]:
        log("  " + line[:300])
    return dest if dest.is_dir() else None


SHADER_MODES = {"decompile": "Decompile", "yaml": "Yaml", "dummy": "Dummy"}


def find_assetripper(given=None):
    unpack_bundled_assetripper()
    cands = [Path(given)] if given else []
    if os.environ.get("UEW_ASSETRIPPER"):
        cands.append(Path(os.environ["UEW_ASSETRIPPER"]))
    cands += DEFAULT_PATHS
    for c in cands:
        if c.is_file():
            return c
        for n in EXE_NAMES:
            if (c / n).is_file():
                return c / n
    return None


def download_assetripper(log=print):
    """the free AssetRipper (GPL, github.com/AssetRipper/AssetRipper), downloaded once into %LOCALAPPDATA%/UnityKit"""
    import io
    import json
    import zipfile
    dest = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "UnityKit" / "AssetRipper"
    found = find_assetripper(dest)
    if found:
        return found
    req = urllib.request.Request("https://api.github.com/repos/AssetRipper/AssetRipper/releases/latest",
                                 headers={"User-Agent": "UnityKit", "Accept": "application/vnd.github+json"})
    rel = json.loads(urllib.request.urlopen(req, timeout=30).read())
    asset = next((a for a in rel.get("assets", []) if re.search(r"win.*x64.*\.zip$", a["name"], re.I)), None)
    if not asset:
        raise SystemExit("could not find AssetRipper for Windows on GitHub; download it and pass --assetripper")
    log(f"Downloading AssetRipper {rel.get('tag_name', '')} ({asset['size'] / 1048576:.0f} MB)...")
    data = urllib.request.urlopen(urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "UnityKit"}),
                                  timeout=600).read()
    dest.mkdir(parents=True, exist_ok=True)
    zipfile.ZipFile(io.BytesIO(data)).extractall(dest)
    for sub in [dest, *[d for d in dest.rglob("*") if d.is_dir()]]:
        found = find_assetripper(sub)
        if found:
            return found
    raise SystemExit(f"AssetRipper was downloaded to {dest} but its .exe was not found")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class AssetRipper:
    def __init__(self, exe, log=print):
        self.exe, self.log = Path(exe), log
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc = subprocess.Popen([str(self.exe), "--headless", "--port", str(self.port)], cwd=str(self.exe.parent),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for _ in range(120):
            try:
                urllib.request.urlopen(self.base + "/", timeout=2).read(1)
                return
            except OSError:
                if self.proc.poll() is not None:
                    raise RuntimeError("AssetRipper exited at startup")
                time.sleep(0.5)
        raise RuntimeError("AssetRipper did not start")

    def post(self, path, fields, timeout=6 * 3600):
        req = urllib.request.Request(self.base + path, data=urllib.parse.urlencode(fields).encode(), method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        try:
            return urllib.request.build_opener(NoRedirect).open(req, timeout=timeout).status
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303):
                return e.code
            raise

    def premium(self):
        return full_assetripper(self.exe)

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def rip(game, out, exe=None, fix=True, settings=None, il2csharp=None, bodies=True, log=print):
    exe = find_assetripper(exe) or download_assetripper(log)
    game, out = Path(game).resolve(), Path(out).resolve()
    if game.is_file():
        game = game.parent
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty; choose a new folder")
    out.mkdir(parents=True, exist_ok=True)
    ar = AssetRipper(exe, log)
    try:
        s = dict(SETTINGS, **(settings or {}))
        if not ar.premium() and s["ShaderExportMode"] == "Decompile":
            s["ShaderExportMode"] = "Dummy"
        ar.post("/Settings/Update", s)
        log(f"AssetRipper ({exe.name}): loading {game}")
        t0 = time.time()
        ar.post("/LoadFolder", {"Path": str(game)})
        log(f"  loaded in {time.time() - t0:.0f} s; exporting the Unity project to {out}")
        t0 = time.time()
        ar.post("/Export/UnityProject", {"Path": str(out)})
        log(f"  exported in {time.time() - t0:.0f} s")
    finally:
        ar.close()
    project = out / "ExportedProject"
    if not project.is_dir():
        raise SystemExit("AssetRipper produced no project (see its log beside the exe)")
    if fix:
        from .projectfix import fix as fix_project
        fix_project(project, log=log)
    if bodies and (game / "GameAssembly.dll").exists():
        il2cpp_bodies(game, out, il2csharp, log=log)
    return project


def main(argv=None):
    ap = argparse.ArgumentParser(description="decompile a Unity game into a Unity project (AssetRipper) and repair it")
    ap.add_argument("game")
    ap.add_argument("out")
    ap.add_argument("--assetripper")
    ap.add_argument("--no-fix", action="store_true")
    ap.add_argument("--il2csharp", help="il2csharp folder (IL2CPP games: method bodies)")
    ap.add_argument("--no-bodies", action="store_true")
    ap.add_argument("--shaders", choices=["decompile", "yaml", "dummy"], default="decompile")
    a = ap.parse_args(argv)
    rip(a.game, a.out, a.assetripper, not a.no_fix, il2csharp=a.il2csharp, bodies=not a.no_bodies,
        settings={"ShaderExportMode": SHADER_MODES[a.shaders]})


if __name__ == "__main__":
    sys.exit(main())
