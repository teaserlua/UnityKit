"""WebGL prep: install the RipKit build menu, write link.xml,
and move browser-useless content out of the build (quarantined, never deleted)."""
import json
import re
from pathlib import Path

from .context import StepError, read_text

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / "templates"
CORNERS = {"Bottom Left": 0, "Bottom Right": 1, "Top Left": 2, "Top Right": 3}


def _cs_string(s):
    return (s or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def install_build_menu(ctx, out_dir=None):
    ctx.require_project()
    s = ctx.settings
    from .build import project_unity_version
    # the template uses Unity 2020's {{{ }}} / #if syntax, which older editors copy as it is
    template = bool(s.get("webgl_template", True)) and not re.match(r"(5|201\d)\.", project_unity_version(ctx.project) or "")
    d = ctx.assets / "Editor" / "RipKit"
    src = (TEMPLATES / "RipKitWebPort.cs").read_text(encoding="utf-8")
    ctx.write_text(d / "RipKitWebPort.cs", src, "webgl")
    cfg = {
        "outDir": str(Path(out_dir).resolve()) if out_dir else "",
        "memoryInitial": int(s.get("webgl_memory_initial", 512)),
        "memoryMax": int(s.get("webgl_memory_max", 2048)),
        "memoryLegacy": int(s.get("webgl_memory_legacy", 1024)),
        "compression": s.get("webgl_compression", "Gzip"),
        "exceptions": s.get("webgl_exceptions", "FullWithoutStacktrace"),
        "maxTexture": int(s.get("webgl_max_texture", 2048)),
        "particleCap": int(s.get("webgl_particle_cap", 1000)),
        "debugBuild": bool(s.get("webgl_debug_build", False)),
        "template": "RipKit" if template else "",
    }
    ctx.write_text(d / "ripkit_settings.json", json.dumps(cfg, indent=2), "webgl")
    # Play always starts from build scene 0, so boot/splash scenes set up their managers like the real game
    if template:
        install_template(ctx)
    elif s.get("webgl_template", True):
        ctx.log("  Unity 2019 or older: using Unity's own WebGL template (the full-window one needs 2020+)")
    ctx.write_text(d / "RipKitPlayFromBoot.cs", (TEMPLATES / "RipKitPlayFromBoot.cs").read_text(encoding="utf-8"), "webgl")
    ctx.ok(f"Build menu installed: {ctx.rel(d / 'RipKitWebPort.cs')} (menu 'RipKit' in the editor)")


def install_template(ctx):
    """Assets/WebGLTemplates/RipKit: full-window canvas, plain loading bar, render resolution capped on high-DPI
    screens (webgl_max_dpr). Keeps the lines webport_split.py hooks into."""
    s = ctx.settings
    src = TEMPLATES / "WebGLTemplate"
    dst = ctx.assets / "WebGLTemplates" / "RipKit"
    try:
        dpr = max(0.5, float(s.get("webgl_max_dpr", 1.25)))
    except ValueError:
        dpr = 1.25
    for f in src.rglob("*"):
        if f.is_file():
            t = f.read_text(encoding="utf-8").replace("__MAX_DPR__", f"{dpr:g}").replace("__CREDIT__", "")
            ctx.write_text(dst / f.relative_to(src), t, "webgl")
    ctx.ok(f"WebGL template installed: {ctx.rel(dst)} (render resolution capped at {dpr:g}x)")


def _html(v):
    return (v or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


UNITY_ASM = re.compile(r"^(Unity\.|UnityEngine|UnityEditor|System|Mono\.|mscorlib|netstandard|Microsoft\.)")


def write_link_xml(ctx):
    """Preserve game assemblies from IL2CPP stripping (reflection / JSON users break otherwise)."""
    ctx.require_project()
    a = ctx.assets
    names = {"Assembly-CSharp", "Assembly-CSharp-firstpass"}
    if (a / "Plugins").is_dir():
        for dll in (a / "Plugins").rglob("*.dll"):
            parts = {x.lower() for x in dll.relative_to(a).parts}
            if "x86_64" in parts or "x86" in parts or "editor" in parts:
                continue
            if not UNITY_ASM.match(dll.stem):
                names.add(dll.stem)
    if (a / "Scripts").is_dir():
        for d in (a / "Scripts").iterdir():
            if d.is_dir() and not UNITY_ASM.match(d.name):
                names.add(d.name)
    for asmdef in a.rglob("*.asmdef"):
        m = re.search(r'"name"\s*:\s*"([^"]+)"', read_text(asmdef)[0])
        if m and "Editor" not in m.group(1):
            names.add(m.group(1))
    path = a / "link.xml"
    existing = read_text(path)[0] if path.exists() else ""
    have = set(re.findall(r'<assembly\s+fullname="([^"]+)"', existing))
    add = sorted(n for n in names if n not in have)
    if not add:
        ctx.log("  link.xml already preserves every game assembly")
        return
    lines = "\n".join(f'  <assembly fullname="{n}" preserve="all"/>' for n in add)
    if existing and "</linker>" in existing:
        new = existing.replace("</linker>", lines + "\n</linker>", 1)
    else:
        new = "<linker>\n  <!-- written by RipKit: keep game code that is reached through reflection/JSON -->\n" + lines + "\n</linker>\n"
    ctx.write_text(path, new, "webgl")
    ctx.ok(f"link.xml: preserving {len(add)} more assembl{'y' if len(add) == 1 else 'ies'}: {', '.join(add[:8])}{' ...' if len(add) > 8 else ''}")


TRIM = re.compile(r"(?i)\.(exe|dll|pdb|so|dylib|bat|cmd|ps1)$|vosk|whisper|ggml|\.onnx$|sherpa|piper")


def trim_streaming_assets(ctx, include_addressables=True):
    """Move Windows-only files (and the shipped Addressables 'aa' folder) out of StreamingAssets."""
    ctx.require_project()
    sa = ctx.assets / "StreamingAssets"
    if not sa.is_dir():
        ctx.log("  No StreamingAssets folder")
        return 0
    moved = 0
    saved = 0
    aa = sa / "aa"
    if include_addressables and aa.is_dir():
        size = sum(p.stat().st_size for p in aa.rglob("*") if p.is_file())
        ctx.quarantine(aa, "streamingassets_windows")
        moved += 1
        saved += size
        ctx.log("    StreamingAssets/aa (shipped Windows Addressables - rebuild content for WebGL)")
    for p in sorted(sa.rglob("*")):
        if p.is_file() and not p.name.endswith(".meta") and TRIM.search(str(p.relative_to(sa))):
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            ctx.quarantine(p, "streamingassets_windows")
            moved += 1
            saved += size
            ctx.log(f"    {p.relative_to(sa)}")
    ctx.ok(f"moved {moved} item(s) out of StreamingAssets ({saved / 1048576:.1f} MB smaller build)")
    return moved


def web_compat(ctx):
    """What AssetRipper exports need before any WebGL build: a template setting Unity can read, game DLLs that don't use
    the Editor's reserved name, and (Unity 2020 and older) a dlopen that fails instead of aborting the player."""
    from .. import managed
    from ..webgl import NO_DLOPEN, OLD_EMSCRIPTEN, PLUGIN_META, _write_meta
    from .build import project_unity_version
    ctx.require_project()
    done = []
    ps = ctx.project / "ProjectSettings" / "ProjectSettings.asset"
    if ps.exists():
        t, _ = read_text(ps)
        new = re.sub(r"(?m)^(\s*webGLTemplate:)[ \t]*(?=\r?$)", r"\1 APPLICATION:Default", t)
        if new != t:
            ctx.write_text(ps, new, "webcompat")
            done.append("empty WebGL template -> Default")
    n = managed.rename_reserved(ctx.project, ctx.log, ctx)
    if n:
        done.append(f"reserved assembly name changed in {n} DLLs")
    if OLD_EMSCRIPTEN.match(project_unity_version(ctx.project) or ""):
        js = ctx.assets / "Plugins" / "WebGL" / "UnityKitDlopen.jslib"
        if not js.exists():
            ctx.write_text(js, NO_DLOPEN, "webcompat")
            if not ctx.dry_run:
                _write_meta(js, PLUGIN_META)
            ctx.record_added(js, "webcompat")
            done.append("native DLL calls throw DllNotFoundException instead of stopping the player")
    for d in done:
        ctx.log("    " + d)
    ctx.ok(f"{len(done)} WebGL compatibility fix(es)" if done else "WebGL compatibility: nothing to fix")


def install_probe(ctx):
    """Editor-only play-mode probe: logs cameras/canvases/screen-covering UI to Editor.log."""
    ctx.require_project()
    ctx.write_text(ctx.assets / "RipKit" / "RipKitProbe.cs", (TEMPLATES / "RipKitProbe.cs").read_text(encoding="utf-8"), "webgl")
    ctx.ok("Probe installed: press Play, then read [RipKitProbe] lines in Editor.log")


def install_audio_pause(ctx):
    """FMOD silent while loading (WebGL) - needs the FMOD source package (Fix project > Middleware / FMOD > Swap FMOD)."""
    ctx.require_project()
    if not any(ctx.assets.rglob("RuntimeManager.cs")):
        raise StepError("Needs FMOD as source (FMODUnity.RuntimeManager) - run Fix project > Middleware / FMOD > Swap FMOD first")
    ctx.write_text(ctx.assets / "RipKit" / "RipKitAudioLoadPause.cs",
                   (TEMPLATES / "RipKitAudioLoadPause.cs").read_text(encoding="utf-8"), "porttemplates")
    ctx.ok("Audio pause installed: FMOD's mixer is suspended while scenes load in the browser")


SLASH_RX = re.compile(r'(?<!@)"[^"\n]*\\\\[^"\n]*"|\'\\\\\'|@"[^"\n]*\\[^"\n]*"')


def install_save_migrate(ctx):
    """Copies saves written with '\\' paths to real folders at start-up; reports code that still builds such paths."""
    ctx.require_project()
    ctx.write_text(ctx.assets / "RipKit" / "RipKitSaveMigrate.cs",
                   (TEMPLATES / "RipKitSaveMigrate.cs").read_text(encoding="utf-8"), "porttemplates")
    ctx.write_text(ctx.assets / "Plugins" / "WebGL" / "RipKitSave.jslib",
                   (TEMPLATES / "RipKitSave.jslib").read_text(encoding="utf-8"), "porttemplates")
    rows = []
    for cs in ctx.assets.rglob("*.cs"):
        parts = {x.lower() for x in cs.relative_to(ctx.assets).parts}
        if "editor" in parts or "ripkit" in parts or "plugins" in parts:
            continue
        try:
            lines = read_text(cs)[0].splitlines()
        except Exception:
            continue
        for i, line in enumerate(lines, 1):
            if SLASH_RX.search(line) and not line.strip().startswith("//"):
                rows.append(f"| {ctx.rel(cs).as_posix()}:{i} | `{line.strip()[:140]}` |")
    rep = ctx.note("save_paths.md", "# Code that builds paths with a backslash\n\nReplace with Path.Combine or '/' "
                   "so saves land in real folders in the browser; RipKitSaveMigrate then moves old saves.\n\n"
                   "| where | line |\n|---|---|\n" + "\n".join(rows) + "\n")
    ctx.ok(f"Save migration installed; {len(rows)} line(s) still build '\\' paths - see {ctx.rel(rep)}")
