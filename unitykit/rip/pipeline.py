"""Every RipKit step in one registry, shared by the GUI and the CLI."""
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import (build, detect, doctor, errors, euphoria_bridge, export, il2cpp, middleware, packages, restore,
               scripts, shaders, webgl, webtune)
from .context import StepError


@dataclass
class Step:
    id: str
    page: str
    title: str
    desc: str
    fn: object
    auto: bool = True          # part of "Auto Port"
    needs: str = "project"     # "project" | "game" | "any"
    backend: str = ""          # "IL2CPP" -> only for IL2CPP games
    unity: bool = False        # launches Unity
    danger: bool = False
    options: dict = field(default_factory=dict)


def _recon(ctx, o):
    return detect.run(ctx)


def _export(ctx, o):
    if ctx.project:
        ctx.log("  Project already exported - skipping")
        return
    return export.export(ctx, scripts=o.get("script_mode"))


def _il2_run(ctx, o):
    return il2cpp.run(ctx, only=o.get("il2_only", "Assembly-CSharp"), real_refs=o.get("il2_realrefs", True),
                      publicize=o.get("il2_publicize", True), extra=o.get("il2_extra", ""))


def _il2_transplant(ctx, o):
    return il2cpp.transplant(ctx)


def _il2_idioms(ctx, o):
    return il2cpp.idioms(ctx)


def _scripts(ctx, o):
    passes = [p for p in ("cpp2il", "tidy", "aliases", "uitk", "report") if o.get("pass_" + p, True)]
    return scripts.clean(ctx, passes)


def _pkg_plan(ctx, o):
    return packages.plan(ctx)


def _pkg_apply(ctx, o):
    return packages.apply(ctx)


def _compile(ctx, o):
    return errors.compile_loop(ctx, max_passes=int(o.get("max_passes", 16)), aggressive=o.get("aggressive", False))


def _fixlog(ctx, o):
    return errors.fix_from_log(ctx, o.get("log_path") or errors.default_editor_log(), aggressive=o.get("aggressive", False))


def _sh_inv(ctx, o):
    infos, pkg, pipe = shaders.inventory(ctx)
    ctx._shaders = (infos, pkg, pipe)


def _sh_cache(ctx):
    if not getattr(ctx, "_shaders", None):
        ctx._shaders = shaders.inventory(ctx, write_report=False)
    return ctx._shaders


def _sh_fix(ctx, o):
    infos, pkg, pipe = _sh_cache(ctx)
    shaders.fix_in_place(ctx, infos, o.get("sh_tags", True), o.get("sh_dedupe", True), o.get("sh_target", True))


def _sh_remap(ctx, o):
    infos, pkg, pipe = _sh_cache(ctx)
    shaders.remap_package_copies(ctx, infos, pkg)
    ctx._shaders = None


def _sh_replace(ctx, o):
    infos, pkg, pipe = _sh_cache(ctx)
    buckets = [b for b in ("huge", "stub", "no-webgl", "birp-in-urp") if o.get("rb_" + b, True)]
    shaders.replace_shaders(ctx, infos, pipe, buckets)
    ctx._shaders = None


def _sh_from_log(ctx, o):
    names = set()
    remembered = ctx.notes / "failed_shaders.txt"
    if remembered.exists():
        names |= {n for n in remembered.read_text(encoding="utf-8").split("\n") if n}
    for src in [ctx.notes / "unity_compile.log", ctx.notes / "unity_build.log", Path(o.get("log_path") or errors.default_editor_log())]:
        if src.exists():
            names |= set(shaders.failed_shader_names(src.read_text(encoding="utf-8", errors="replace")))
    if not names:
        ctx.ok("No shader compile failures recorded (run the compile loop or a build first)")
        return
    ctx.log(f"  {len(names)} shader(s) failed to compile in Unity")
    infos, pkg, pipe = _sh_cache(ctx)
    shaders.replace_shaders(ctx, infos, pipe, names=names)
    ctx._shaders = None
    if remembered.exists() and not ctx.dry_run:
        ctx.note("failed_shaders.txt", "")


def _eu(which):
    return lambda ctx, o: euphoria_bridge.run(ctx, which)


def _trim(ctx, o):
    return webgl.trim_streaming_assets(ctx, o.get("trim_aa", True))


def _link(ctx, o):
    return webgl.write_link_xml(ctx)


def _menu(ctx, o):
    return webgl.install_build_menu(ctx, o.get("out_dir"))


def _probe(ctx, o):
    return webgl.install_probe(ctx)


def _optimize(ctx, o):
    if not (ctx.assets / "Editor" / "RipKit" / "RipKitWebPort.cs").exists():
        webgl.install_build_menu(ctx, o.get("out_dir"))
    code, log = build.run_unity(ctx, ["-quit", "-executeMethod", "RipKitWebPort.OptimizeFromCommandLine"], "unity_optimize.log")
    if code != 0 and not ctx.dry_run:
        raise StepError(f"Optimize failed (see {log})")


def _build(ctx, o):
    webgl.web_compat(ctx)
    webgl.install_build_menu(ctx, o.get("out_dir"))     # refresh settings (debug/release, template) before building
    out = build.build_webgl(ctx, o.get("out_dir"))
    ctx._last_build = out
    return out


def _last_build(ctx, o):
    b = o.get("build_dir") or getattr(ctx, "_last_build", None)
    if not b:
        name = ctx.recon.name.replace(" ", "") + "-Port" if ctx.recon else "WebGL-Port"
        cand = ctx.base / name
        if (cand / "index.html").exists():
            b = cand
    if not b:
        raise StepError("No build folder - build first or pick one")
    return Path(b)


def _fmod(ctx, o):
    return middleware.fmod_swap(ctx, o.get("fmod_package") or ctx.settings.get("fmod_package") or None)


def _webworks(ctx, o):
    return middleware.webworks_fix(ctx, o.get("webworks_url") or ctx.settings.get("webworks_url", ""))


def _stripped(ctx, o):
    return middleware.stripped_scripts(ctx, create=o.get("stripped_create", True))


def _web_settings(ctx, o):
    return webtune.tune_settings(ctx)


def _web_urp(ctx, o):
    return webtune.tune_urp(ctx)


def _hot(ctx, o):
    return webtune.hot_paths(ctx)


def _host_ps(ctx, o):
    return build.write_host_script(ctx, _last_build(ctx, o))


def _doctor(ctx, o):
    return doctor.run(ctx, o.get("log_path") or errors.default_editor_log())


def _undo_list(ctx, o):
    return restore.list_topics(ctx)


def _undo(ctx, o):
    return restore.undo(ctx, o.get("undo_topic", ""))


def _audio_pause(ctx, o):
    return webgl.install_audio_pause(ctx)


def _save_migrate(ctx, o):
    return webgl.install_save_migrate(ctx)


def _split(ctx, o):
    return build.split_build(ctx, _last_build(ctx, o))


def _serve(ctx, o):
    return build.serve(ctx, _last_build(ctx, o))


STEPS = [
    Step("recon", "Game", "Recon", "Unity version, Mono or IL2CPP, render pipeline, networking, natives, size", _recon, needs="any"),
    Step("export", "Game", "Export with AssetRipper", "Built-in AssetRipper, run hidden: exports a Unity project into a new "
         "'<Game> Export' folder next to the game and loads it", _export, needs="game"),
    Step("il2_run", "IL2CPP", "Run il2csharp-improved", "Recovers real C# method bodies from GameAssembly.dll + metadata", _il2_run, needs="game", backend="IL2CPP"),
    Step("il2_transplant", "IL2CPP", "Transplant recovered bodies", "Fills AssetRipper's stub methods with il2csharp bodies that look safe", _il2_transplant, backend="IL2CPP"),
    Step("il2_idioms", "IL2CPP", "Fix il2csharp idioms", "List_1<T>, ->m_value, _002Ector, <>-mangled names, __field_X, List._size... (also runs after transplant)", _il2_idioms, auto=False),
    Step("prop_recursion", "Scripts", "Fix self-calling properties", "Auto-properties whose recovered accessors read their "
         "own name (get { return this.X; }) -> { get; set; }; otherwise every access is a stack overflow",
         lambda ctx, opts: __import__("unitykit.rip.webgl_port", fromlist=["x"]).prop_recursion(ctx)),
    Step("event_fix", "Scripts", "Fix stub events", "Compiler-generated events whose add/remove throw -> field-like "
         "(or wired to the existing backing field)", lambda ctx, opts: __import__("unitykit.rip.webgl_sdk", fromlist=["x"]).event_fix(ctx)),
    Step("sdk_strip", "WebGL", "Neutralize mobile SDKs", "Ads/analytics/attribution/consent/IAP/native wrappers -> safe "
         "no-ops; rewarded ads complete instantly (SDK DLLs in an IL2CPP rip are empty shells)",
         lambda ctx, opts: __import__("unitykit.rip.webgl_sdk", fromlist=["x"]).sdk_strip(ctx)),
    Step("scripts_clean", "Scripts", "Clean scripts", "Strip Cpp2IL attributes, fix Debug/Random/Object ambiguity, UI Toolkit partials, WebGL risk report", _scripts),
    Step("pkg_plan", "Scripts", "Find package copies", "Exported Unity package code that should be the real package", _pkg_plan, auto=False),
    Step("pkg_apply", "Scripts", "Swap package copies for packages", "Re-point scene/prefab refs to package scripts, quarantine the copies", _pkg_apply, auto=False),
    Step("compile", "Scripts", "Compile loop", "Unity batch compile -> auto-fix errors -> repeat", _compile, unity=True),
    Step("fixlog", "Scripts", "Fix errors from a log", "One fix pass over an existing Editor.log, no Unity run", _fixlog, auto=False),
    Step("sh_inventory", "Shaders", "Shader inventory", "Sort every shader into buckets (package copy, huge, stub, no-webgl, ...)", _sh_inv),
    Step("sh_fix", "Shaders", "Fix shaders in place", "QUEUE tag case, duplicate globals (gles3), #pragma target 3.5", _sh_fix),
    Step("sh_remap", "Shaders", "Remap package-shader copies", "Materials -> the real package/built-in shader; quarantine the copy", _sh_remap),
    Step("sh_replace", "Shaders", "Replace broken shaders", "Same name/properties/GUID, simple working body (keeps materials alive)", _sh_replace),
    Step("sh_from_log", "Shaders", "Replace shaders that failed in Unity", "Reads 'Shader error in' from the last Unity log", _sh_from_log, auto=False),
    Step("eu_tmp", "Euphoria", "WASM TMP shader", euphoria_bridge.FIXES["tmp_shader"][1], _eu("tmp_shader")),
    Step("eu_shaders", "Euphoria", "Fix broken material shaders", euphoria_bridge.FIXES["broken_shaders"][1], _eu("broken_shaders"), auto=False),
    Step("eu_scripts", "Euphoria", "Re-link missing scripts", euphoria_bridge.FIXES["missing_scripts"][1], _eu("missing_scripts"), auto=False),
    Step("eu_tmpscan", "Euphoria", "Scan TMP components", euphoria_bridge.FIXES["tmp_scan"][1], _eu("tmp_scan"), auto=False),
    Step("eu_guids", "Euphoria", "Regenerate script GUIDs", euphoria_bridge.FIXES["script_guids"][1], _eu("script_guids"), auto=False, danger=True),
    Step("fmod_swap", "Middleware", "Swap FMOD for the official package",
         "Precompiled FMODUnity.dll is Windows-only (no web code, imports 'fmodstudio'): install FMOD for Unity (same "
         "version as the banks), re-point every FMOD component, enable the html5 lib, patch ripped-settings crashes", _fmod),
    Step("webworks", "Middleware", "Webworks shim fixes",
         "Callback<T>.DispatchDelegate for precompiled Mirror transports, throttle the per-frame party-beacon poll, "
         "fresh editor connections, server URL in shim.config.txt", _webworks),
    Step("stripped", "Middleware", "Placeholders for stripped scripts",
         "Missing scripts with no serialized fields get an empty script with the original GUID (stops the "
         "'referenced script is missing' spam and spawn hitches); report of the rest", _stripped, auto=False),
    Step("audio_pause", "Middleware", "Audio pause while loading (FMOD)", "Port template from Raft: suspends FMOD's "
         "mixer while scenes load in the browser (where FMOD's web mixer crashed). Needs FMOD as source.", _audio_pause, auto=False),
    Step("save_migrate", "Middleware", "Fix backslash save paths", "Port template from Raft: moves saves written with "
         "'\\' paths into real folders at start-up, and lists the code that still builds such paths", _save_migrate, auto=False),
    Step("trim", "WebGL", "Trim StreamingAssets", "Quarantine .exe/.dll/speech models and the shipped Windows Addressables", _trim),
    Step("web_compat", "WebGL", "WebGL compatibility", "Empty WebGL template, the reserved Assembly-CSharp DLL name, "
         "dlopen that aborts the player (Unity 2020 and older)", lambda ctx, o: webgl.web_compat(ctx)),
    Step("linkxml", "WebGL", "Write link.xml", "Keep game assemblies from IL2CPP stripping", _link),
    Step("menu", "WebGL", "Install WebGL build menu", "RipKit menu: WebGL settings, build, texture/particle caps", _menu),
    Step("probe", "WebGL", "Install play-mode probe", "Logs cameras, canvases and screen-covering UI to Editor.log (for blank screens)", _probe, auto=False),
    Step("web_settings", "WebGL", "Web release settings", "Decompression fallback, no Log/Warning stack traces, "
         "valid WebGL default quality level", _web_settings),
    Step("web_urp", "WebGL", "Lighten URP for browsers", "Cap shadow maps (2048), cascades (2), shadow distance (80), "
         "MSAA (x2), per-object lights (4); half-res SSAO from depth", _web_urp),
    Step("hot_paths", "WebGL", "Per-frame hot spot report", "Find*/GetComponents*/Debug.Log inside Update - the usual "
         "host-side lag", _hot, auto=False),
    Step("optimize", "WebGL", "Optimize (Unity)", "Cap WebGL texture size and particle counts", _optimize, auto=False, unity=True),
    Step("build", "Build", "Build WebGL", "Unity batch build of every enabled scene", _build, unity=True),
    Step("split", "Build", "Split big files", "Split files over the host limit + install sw.js joiner", _split),
    Step("serve", "Build", "Host locally", "serve_local.py with correct wasm MIME type", _serve, auto=False),
    Step("doctor", "Build", "Log doctor", "Reads a saved browser console or Editor.log and names the fix for every "
         "known problem (FMOD, Webworks, shaders, crashes...)", _doctor, auto=False, needs="none"),
    Step("undo_list", "Undo", "List what can be undone", "Every topic RipKit backed up or quarantined", _undo_list, auto=False),
    Step("undo", "Undo", "Undo a topic", "Restore the backups and move quarantined files home; the replaced versions "
         "are saved first, so this can be undone too", _undo, auto=False, danger=True),
    Step("host_ps", "Build", "Add no-install host script", "Puts serve.ps1 + 'Host on localhost.bat' in the build "
         "folder - double-click to host it, no Python needed", _host_ps, auto=False),
]
BY_ID = {s.id: s for s in STEPS}
# order for multi-step runs: fix shaders before compiling so Unity sees the fixed versions
ORDER = ["recon", "export", "il2_run", "il2_transplant", "il2_idioms", "prop_recursion", "event_fix", "scripts_clean", "sdk_strip", "pkg_plan", "pkg_apply",
         "sh_inventory", "sh_fix", "sh_remap", "sh_replace", "eu_tmp", "eu_shaders", "eu_scripts", "eu_tmpscan", "eu_guids",
         "fmod_swap", "webworks", "stripped", "trim", "web_compat", "linkxml", "menu", "probe", "web_settings", "web_urp",
         "hot_paths", "compile", "sh_from_log", "fixlog", "optimize", "build", "split", "serve", "host_ps", "doctor", "audio_pause", "save_migrate", "undo_list", "undo"]


def ordered(ids):
    return sorted(dict.fromkeys(ids), key=lambda i: ORDER.index(i) if i in ORDER else 999)
PAGES = ["Game", "IL2CPP", "Scripts", "Shaders", "Euphoria", "Middleware", "WebGL", "Build", "Undo"]


def applicable(ctx, step):
    if step.backend and ctx.recon and step.backend not in (ctx.recon.backend or ""):
        return False, f"only for {step.backend} games"
    if step.needs == "project" and not ctx.project:
        return False, "needs an exported project"
    if step.needs == "game" and not ctx.game_dir:
        return False, "needs the game folder"
    return True, ""


def run_step(ctx, step_id, opts=None):
    s = BY_ID[step_id]
    ok, why = applicable(ctx, s)
    if not ok:
        ctx.log(f"▸ {s.title}: skipped ({why})")
        return None
    ctx.log(f"▸ {s.title}" + ("   [dry run]" if ctx.dry_run else ""))
    return s.fn(ctx, opts or {})


def auto_ids(ctx, opts):
    ids = ordered([s.id for s in STEPS if s.auto])
    if not opts.get("auto_unity", True):
        ids = [i for i in ids if not BY_ID[i].unity]
    if opts.get("auto_split", True) and "build" in ids:
        pass
    else:
        ids = [i for i in ids if i != "split"]
    # after the compile loop, swap in replacements for shaders that failed in Unity
    if "compile" in ids:
        ids.insert(ids.index("compile") + 1, "sh_from_log")
    return ids


def run_custom_tool(ctx, tool):
    """tool: {name, command, args} with {project} {assets} {game} {export} {notes} {python} placeholders."""
    vals = {
        "project": str(ctx.project or ""), "assets": str(ctx.assets) if ctx.project else "",
        "game": str(ctx.game_dir or ""), "export": str(ctx.export_root or ""), "notes": str(ctx.notes),
        "python": ctx.settings.get("python_exe") or sys.executable,
    }
    cmd = tool.get("command", "").format(**vals)
    args = shlex.split(tool.get("args", "").format(**vals), posix=(sys.platform != "win32"))
    if cmd.lower().endswith(".py"):
        full = [vals["python"], cmd] + args
    else:
        full = [cmd] + args
    ctx.log(f"▸ {tool.get('name', 'tool')}")
    ctx.log("  $ " + " ".join(full))
    if ctx.dry_run:
        return
    p = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace", cwd=str(Path(cmd).parent) if Path(cmd).exists() else None,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for line in p.stdout:
        ctx.log("    " + line.rstrip())
    p.wait()
    (ctx.ok if p.returncode == 0 else ctx.warn)(f"exit code {p.returncode}")
