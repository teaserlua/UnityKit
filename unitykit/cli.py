"""UnityKit command line. `unitykit steps` lists every step by stage; with no arguments the window opens.

  Game          info <game|apk>   apk <file> [-o]   run recon   symbols <game>
  Rip / Export  run export [--scripts dll|decompile]   run il2_run,il2_transplant   rip <game> <out>
  Fix project   fixproject <project>   run <step,step,...|auto> --game G --project P [--dry-run]
  Build         build <game> (static recompile)   webgl <game> (one-click Unity WebGL rebuild)
                run build_step --project P   run split   unity [--install VER]   emsdk [--install]
  Serve / Test  serve <build> [--port]   run host_ps --build-dir B   recompress <build>   addr <build> <hex>...
  Logs          logs <console.txt|Editor.log> [--project P]   doctor   selftest
  Undo          run undo_list --project P   run undo --undo-topic T --project P
"""
from __future__ import annotations

import argparse
import bisect
import os
import sys
from pathlib import Path

from . import __version__
from .detect import detect
from .paths import BUILDS, FROZEN, ROOT

HOW = "UnityKit.exe" if FROZEN else "python unitykit.py"


def _game(path):
    g = detect(path)
    if not g:
        sys.exit(f"{path}: not a Unity game (expected a folder with <Game>.exe and <Game>_Data)")
    return g


def cmd_info(a):
    from . import apk
    from .stages import methods_for
    if apk.is_apk_input(a.game) and not detect(a.game):
        g = apk.inspect(a.game, log=print)
        print("\n".join(g.summary()))
        if g.is_unity:
            _recon_lines(g.folder)
        print("\nwhich method fits:")
        for line in methods_for("android", g.backend, g.protected):
            print("  " + line)
        return 3 if g.protected else (0 if g.is_unity else 2)
    g = _game(a.game)
    print("\n".join(l.replace("status:   can be rebuilt for the web", "static:   can be recompiled")
                    .replace("status:   not supported", "static:   static recompilation not supported") for l in g.summary()))
    _recon_lines(g.source)
    print("\nwhich method fits:")
    for line in methods_for("windows", g.backend, bool(g.anticheat), g.supported):
        print("  " + line)
    return 0


def _recon_lines(folder):
    try:
        from .rip import detect as recon
        r = recon.recon_game(folder)
        extra = r.summary_lines()[3:]
        if extra:
            print("\nrecon:")
            for line in extra:
                print("  " + line)
    except Exception as e:      # recon is extra information; never fail Detect over it
        print(f"(recon skipped: {e})")


def cmd_apk(a):
    from . import apk
    from .stages import methods_for
    g = apk.inspect(a.apk, a.out, log=print)
    print("\n".join(g.summary()))
    for line in methods_for("android", g.backend, g.protected):
        print("  " + line)
    return 3 if g.protected else (0 if g.is_unity else 2)


def cmd_symbols(a):
    from .il2cpp import metadata, registration
    g = _game(a.game)
    if g.backend != "il2cpp" or not g.metadata:
        sys.exit("symbols need an IL2CPP game with its global-metadata.dat")
    meta = metadata.load(g.metadata)
    b = registration.load_binary(g.game_assembly)
    syms = registration.method_addresses(b, meta)
    dest = Path(a.output or f"{g.name or 'game'}-symbols.txt")
    registration.write_symbols(b, syms, dest)
    print(f"metadata v{meta.version:g}: {len(meta.images)} assemblies, {meta.method_count} methods, "
          f"{len(syms)} with native code -> {dest} (addresses relative to the image base 0x{b.base:x})")


def cmd_build(a):
    g = _game(a.game)
    print("\n".join(g.summary()))
    if not g.supported:
        sys.exit("this game can't be rebuilt (see the warnings above)")
    if a.emsdk:
        os.environ["UEWASM_EMSDK"] = a.emsdk
    out = Path(a.output or BUILDS / (g.name or g.source.stem).replace(" ", "_"))
    w, h = (int(x) for x in a.resolution.lower().split("x"))
    if a.mem_mb is None:
        a.mem_mb = 6144 if a.memory64 else 3584
    elif a.mem_mb > 3584 and not a.memory64:
        sys.exit("more than 3584 MB of game memory needs --memory64 (a 32-bit wasm has 4 GB in all)")
    from .backends import windows
    web = windows.build(g, out, opt=a.opt, threads=a.threads, renderer=a.renderer, lifter=a.lifter, size=(w, h),
                        mem_mb=a.mem_mb, mem_limit_gb=a.mem_limit_gb, part_mb=a.part_mb, compress=a.compress,
                        single_file=a.single_file, fps=a.fps and not a.publish, names=a.names,
                        debug_panel=not (a.no_debug_panel or a.publish), publish=a.publish,
                        game_args=a.game_arg, skip_dlls=a.skip_dll, keep_incremental_gc=a.keep_incremental_gc,
                        wasm_opt=a.wasm_opt, lift_only=a.lift_only, aot=a.aot, memory64=a.memory64,
                        relift=a.relift)
    print(f"\ndone: {web}")
    if not a.lift_only:
        print(f"try it with:  {HOW} serve \"{web}\"  (or the Serve / Test page)")


def cmd_addr(a):
    build = Path(a.build)
    f = next((p for p in (build / "symbols.txt", build.parent / "symbols.txt", build / "work" / "symbols.txt") if p.exists()), None)
    if not f:
        sys.exit(f"no symbols.txt in {build}")
    rows = []
    for line in f.read_text(encoding="utf-8").splitlines():
        k, _, n = line.partition(" ")
        rows.append((int(k, 16), n))
    rows.sort()
    keys = [r[0] for r in rows]
    for s in a.address:
        x = int(s, 16)
        i = bisect.bisect_right(keys, x) - 1
        print(f"{x:#x}  " + (f"{rows[i][1]} +{x - rows[i][0]:#x}" if i >= 0 else "?"))


def is_unity_webgl(folder: Path) -> bool:
    return (folder / "index.html").exists() and (folder / "Build").is_dir() and any((folder / "Build").glob("*.loader.js"))


def cmd_serve(a):
    import threading
    import webbrowser
    build = Path(a.build)
    if not (build / "index.html").exists() and (build / "web" / "index.html").exists():
        build = build / "web"
    if not (build / "index.html").exists():
        sys.exit(f"no index.html in {build}: pick a finished build folder")
    url = f"http://localhost:{a.port}/"
    if not a.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    if is_unity_webgl(build):
        # a Unity WebGL build: RipKit's server (wasm/gzip types, no cache, Service-Worker-Allowed for sw.js)
        import runpy
        print(f"Unity WebGL build: serving {build} at {url}  (Stop ends it)", flush=True)
        sys.argv = ["serve_local.py", str(build), str(a.port)]
        runpy.run_path(str(Path(__file__).resolve().parent / "rip" / "webport" / "serve_local.py"), run_name="__main__")
        return
    sys.path.insert(0, str(ROOT / "engine" / "Wasm"))
    from Wasm.serve import serve
    print(f"static recompile build: serving {build} at {url}  (Chrome/Edge: WebGPU + JSPI)", flush=True)
    serve(str(build), a.port)


def cmd_recompress(a):
    sys.path.insert(0, str(ROOT / "engine" / "Wasm"))
    from Wasm.recomp.recompress import recompress
    web = Path(a.build)
    if not (web / "data" / "index.txt").exists() and (web / "web" / "data" / "index.txt").exists():
        web = web / "web"
    recompress(web, a.level)


def cmd_rip(a):
    from .ripper import rip, SHADER_MODES
    rip(a.game, a.out, a.assetripper, not a.no_fix, il2csharp=a.il2csharp, bodies=not a.no_bodies,
        settings={"ShaderExportMode": SHADER_MODES[a.shaders]})


def cmd_webgl(a):
    from .webgl import build
    from .paths import webgl_dir
    g = detect(a.game)
    out = a.output or str(webgl_dir(g.name if g else Path(a.game).stem))
    build(a.game, out, a.unity, a.unity_version, a.install, a.assetripper, a.project, compression=a.compression)
    print(f"try it with:  {HOW} serve \"{Path(out) / 'web'}\"  (or the Serve / Test page)")


def cmd_aot(a):
    from . import managed
    p = Path(a.path)
    g = detect(p)
    if g and g.data_dir and (g.data_dir / "Managed").is_dir():
        p = g.data_dir / "Managed"
    if not p.exists():
        raise SystemExit(f"{p}: not found")
    print("\n".join(managed.report(p)))


def cmd_unity(a):
    from . import webgl
    eds = webgl.installed_editors()
    print(f"Unity Hub: {webgl.hub_exe() or 'not installed'}")
    for v, p in sorted(eds.items()):
        print(f"  Unity {v}: {p}  ({'WebGL ok' if webgl.has_webgl(p) else 'no WebGL module'})")
    if not eds:
        print("  no Unity Editor installed")
    if a.install:
        webgl.install_editor(a.install, root=a.dir)


def cmd_fixproject(a):
    from .projectfix import fix
    p = Path(a.project)
    if not (p / "Assets").is_dir() and (p / "ExportedProject" / "Assets").is_dir():
        p = p / "ExportedProject"
    fix(p, a.keep_dll, a.dry_run)


def cmd_emsdk(a):
    sys.path.insert(0, str(ROOT / "engine" / "Wasm"))
    from Wasm import deps
    root = deps.find_emsdk()
    if root and not a.install:
        print(f"Emscripten: {root}")
        return
    if not a.install:
        print("Emscripten: not installed (run: unitykit emsdk --install)")
        return 1
    dest = Path(a.dest) if a.dest else deps.default_emsdk_dir()
    print(f"Installing Emscripten into {dest} (about 2.5 GB download; this takes a while)...")
    root = deps.install_emsdk(dest)
    print(f"done: Emscripten installed in {root}")


def cmd_doctor(a):
    print(f"UnityKit {__version__}, Python {sys.version.split()[0]}")
    for mod, why in (("iced_x86", "x86/x64 disassembler (Windows games)"), ("psutil", "build resource planning")):
        try:
            __import__(mod)
            print(f"  {mod}: ok")
        except ImportError:
            print(f"  {mod}: MISSING ({why}) -> pip install -r requirements.txt")
    sys.path.insert(0, str(ROOT / "engine" / "Wasm"))
    from Wasm.deps import status
    st = status()
    no_em = "not found (install it in %USERPROFILE%\\emsdk or pass --emsdk)"
    print(f"  emscripten: {st['emsdk'] or no_em}")
    print(f"  rust (fast lifter): {st['rust'] or 'not found; use --lifter python'}")
    from . import ripper, webgl
    ar = ripper.find_assetripper()
    print(f"  AssetRipper: {ar or 'not found (the free one is downloaded on first export)'}")
    il = ripper.find_il2csharp()
    print(f"  il2csharp: {il.parent if il else 'not found (IL2CPP method bodies stay stubs)'}")
    eds = webgl.installed_editors()
    print("  Unity Editors: " + (", ".join(f"{v}{'' if webgl.has_webgl(p) else ' (no WebGL)'}" for v, p in sorted(eds.items())) or "none"))
    try:
        import tkinter  # noqa: F401
        print("  tkinter (window): ok")
    except ImportError:
        print("  tkinter (window): MISSING - install Python from python.org")


# ------------------------------------------------------------------------------------------- project steps (RipKit)
def _context(a):
    """a RipKit Context for --game / --project (an APK is unpacked first, and refused when protected)"""
    from .rip import detect as recon
    from .rip.context import Context, guess_tool_paths, load_settings
    s = guess_tool_paths(load_settings())
    ctx = Context(s, log=lambda m: print(m, flush=True), dry_run=getattr(a, "dry_run", False))
    project = getattr(a, "project", None)
    dest = Path(project).expanduser() if project else None
    if dest and (not dest.exists() or (dest.is_dir() and not any(dest.iterdir()))):
        project = None            # not a project yet: the export writes there
    if project:
        ctx.set_target(project)
    game = getattr(a, "game", None)
    if game:
        from . import apk
        if Path(game).is_file() and apk.is_apk_input(game):
            g = apk.inspect(game, log=print)
            print("\n".join(g.summary()), flush=True)
            if g.protected:
                raise SystemExit(3)
            if not g.is_unity:
                raise SystemExit(2)
            game = g.folder
        keep = (ctx.project, ctx.export_root)
        ctx.set_target(game)
        if keep[0]:
            ctx.project, ctx.export_root = keep
    if dest and not project:
        ctx.export_dest = dest
    if ctx.game_dir or ctx.project:
        ctx.recon = recon.recon_game(ctx.game_dir) if ctx.game_dir else recon.recon_project(ctx.project)
        if ctx.game_dir:
            from . import apk
            prot = apk.scan_protection(ctx.game_dir) if (ctx.game_dir / "assets" / "bin" / "Data").is_dir() else []
            if prot:
                print("PROTECTED: " + "; ".join(prot) + " - UnityKit stops here (it doesn't remove or bypass protections)")
                raise SystemExit(3)
    return ctx


def cmd_run(a):
    from .rip import pipeline
    from .rip.context import StepError
    from .stages import pipeline_id
    try:
        ctx = _context(a)
    except StepError as e:
        print(f"  ✖ {e}")
        return 1
    opts = {"aggressive": a.aggressive, "log_path": a.log, "out_dir": a.out, "fmod_package": a.fmod_package,
            "webworks_url": a.webworks_url, "undo_topic": a.undo_topic or "", "script_mode": a.scripts,
            "build_dir": a.build_dir}
    ids = pipeline.auto_ids(ctx, opts) if a.steps == "auto" else [pipeline_id(x.strip()) for x in a.steps.split(",") if x.strip()]
    for i in ids:
        if i not in pipeline.BY_ID:
            print(f"unknown step {i} (see: unitykit steps)")
            return 2
    failed = 0
    for i in ids:
        try:
            pipeline.run_step(ctx, i, opts)
        except StepError as e:
            print(f"  ✖ {e}", flush=True)
            failed += 1
            if a.steps != "auto" or pipeline.BY_ID[i].unity:
                return 1
    if ctx.project:
        print(f"project: {ctx.project}")
    return 1 if failed else 0


def cmd_logs(a):
    from .rip import doctor
    from .rip.context import Context, StepError, load_settings
    ctx = Context(load_settings(), log=lambda m: print(m, flush=True))
    try:
        if a.project:
            ctx.set_target(a.project)
        doctor.run(ctx, a.log)
    except StepError as e:
        print(f"  ✖ {e}")
        return 1


def cmd_steps(a):
    from .stages import STAGES, by_stage
    for sid, title, desc in STAGES:
        if a.stage and a.stage != sid:
            continue
        print(f"\n== {title} ==  {desc}")
        for group, entries in by_stage(sid).items():
            print(f"  [{group}]")
            for e in entries:
                print(f"    {e.usage:<22} {e.title} - {e.desc}" + ("  (auto)" if e.auto else ""))
    print("\n'run a,b,c' takes --game / --project; 'run auto' runs every step marked (auto) in order.")


def cmd_tools(a):
    """the tools UnityKit carries (AssetRipper, il2csharp) and where each one runs from"""
    from . import ripper
    from .paths import TOOLS
    ar = ripper.find_assetripper()
    built_in = ar and (TOOLS in ar.parents or ripper.LOCAL_TOOLS in ar.parents)
    print(f"AssetRipper: {ar or 'not found (the free one is downloaded on first export)'}")
    if ar:
        full = ripper.full_assetripper(ar)
        print("  " + ("all features (shader decompile)" if full else "free build")
              + (", built into UnityKit" if built_in else ", outside UnityKit (Settings / Downloads)"))
        if full:
            print("  your licence: keep this UnityKit to yourself (build_exe.py --public leaves AssetRipper out)")
    il = ripper.find_il2csharp()
    print(f"il2csharp: {il.parent if il else 'not found'}")
    if il:
        v = il.parent / "RIPKIT_VERSION.txt"
        print("  " + ("built into UnityKit" if TOOLS in il.parents else "outside UnityKit")
              + (" - " + v.read_text("utf-8", errors="replace").splitlines()[0] if v.exists() else ""))
    py = "UnityKit.exe's own Python" if FROZEN else sys.executable
    missing = [m for m in ("iced_x86", "capstone") if not _has(m)]
    print(f"  runs on {py}" + (f"; missing: {', '.join(missing)} (pip install -r tools/il2csharp-improved/requirements.txt)"
                                 if missing else "; iced_x86 + capstone ok (x64 and ARM64 bodies)"))
    return 0 if ar and il else 1


def _has(mod):
    try:
        __import__(mod)
        return True
    except ImportError:
        return False


def cmd_selftest(a):
    from .rip import selftest
    return 0 if selftest.selftest() else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="unitykit", description="Port Unity games you own to the web: static "
                                 "recompilation (Windows IL2CPP and Mono) or a Unity WebGL rebuild (Mono: the fast path)")
    ap.add_argument("--version", action="version", version=f"UnityKit {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("info", help="identify a Unity game")
    s.add_argument("game")
    s.set_defaults(f=cmd_info)
    s = sub.add_parser("symbols", help="write C# method names at their native addresses")
    s.add_argument("game")
    s.add_argument("-o", "--output")
    s.set_defaults(f=cmd_symbols)
    b = sub.add_parser("build", help="recompile a Unity game for the web")
    b.add_argument("game", help="game folder or its .exe")
    b.add_argument("-o", "--output", help="build folder (default builds/<game>)")
    b.add_argument("--opt", choices=["-O2", "-O3", "-Os"], default="-O2")
    b.add_argument("--threads", choices=["coop", "real"], default="coop",
                   help="coop: every game thread takes turns on one browser thread (default); real: several cores")
    b.add_argument("--renderer", choices=["webgpu", "webgl2"], default="webgpu", help="Direct3D 11 on WebGPU or WebGL 2")
    b.add_argument("--lifter", choices=["rust", "python"], default="rust", help="rust is several times faster")
    b.add_argument("--resolution", default="1280x720")
    b.add_argument("--mem-mb", type=int, default=None, help="guest memory (default 3584 MB; 6144 with --memory64)")
    b.add_argument("--memory64", action="store_true", help="64-bit wasm memory, for games that need more than ~3.5 GB "
                   "(Unity 6 3D games): needs a browser with memory64 (Chrome/Edge 133+, Firefox 134+) and runs somewhat slower")
    b.add_argument("--mem-limit-gb", type=float, default=8)
    b.add_argument("--part-mb", type=int, default=16, help="largest output file (Cloudflare Pages allows 25)")
    b.add_argument("--compress", action="store_true", default=True, help="compress game files for a smaller download (default)")
    b.add_argument("--no-compress", dest="compress", action="store_false", help="store game files as they are (faster build)")
    b.add_argument("--single-file", action="store_true", help="also write one .html that plays from disk (small games)")
    b.add_argument("--fps", action="store_true", help="show an FPS counter")
    b.add_argument("--names", action="store_true", help="keep function names in the wasm for the browser profiler")
    b.add_argument("--wasm-opt", action="store_true", help="run Binaryen (smaller module, much more RAM)")
    b.add_argument("--no-debug-panel", action="store_true")
    b.add_argument("--publish", action="store_true", help="build to publish: no debug panel or FPS counter, a plain "
                   "'Compilando…' screen while every game file downloads and the recorded shaders compile, then the game")
    b.add_argument("--game-arg", action="append", default=[], help="extra Unity launch argument (repeat for more)")
    b.add_argument("--skip-dll", action="append", default=[], help="regex of a game DLL to leave out (repeat for more)")
    b.add_argument("--keep-incremental-gc", action="store_true", help="leave boot.config's incremental GC on")
    b.add_argument("--lift-only", action="store_true", help="stop after lifting to C (no Emscripten build)")
    b.add_argument("--relift", action="store_true", help="lift again even if the game binaries and the lifter are unchanged "
                   "(normally a rebuild reuses gen/ and recompiles only the C files that changed)")
    b.add_argument("--emsdk", help="Emscripten SDK folder")
    b.add_argument("--aot", action="store_true", help="Mono games: compile C# ahead of time (experimental: Unity's Mono only "
                   "accepts some assemblies' AOT images)")
    b.add_argument("--debug", action="store_true")
    b.set_defaults(f=cmd_build)
    s = sub.add_parser("addr", help="name the C# method at an address")
    s.add_argument("build")
    s.add_argument("address", nargs="+")
    s.set_defaults(f=cmd_addr)
    s = sub.add_parser("serve", help="serve a web build locally")
    s.add_argument("build")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--no-browser", action="store_true", help="don't open the browser")
    s.set_defaults(f=cmd_serve)
    s = sub.add_parser("recompress", help="compress a finished build's game files")
    s.add_argument("build")
    s.add_argument("--level", type=int, default=9)
    s.set_defaults(f=cmd_recompress)
    s = sub.add_parser("rip", help="decompile a game into a Unity project (AssetRipper) and repair it")
    s.add_argument("game")
    s.add_argument("out")
    s.add_argument("--assetripper", help="AssetRipper folder or .exe")
    s.add_argument("--no-fix", action="store_true", help="leave the exported project as AssetRipper wrote it")
    s.add_argument("--il2csharp", help="il2csharp folder: IL2CPP games get their method bodies rebuilt (default: Downloads)")
    s.add_argument("--no-bodies", action="store_true", help="IL2CPP: don't run il2csharp")
    s.add_argument("--shaders", choices=["decompile", "yaml", "dummy"], default="decompile",
                   help="decompile (real shader code; slow on huge shaders), yaml, or dummy (fastest, pink)")
    s.set_defaults(f=cmd_rip)
    s = sub.add_parser("aot", help="what a Mono game's DLLs use that IL2CPP/WebGL can't do, before building")
    s.add_argument("path", help="game folder, Managed folder, project or .dll")
    s.set_defaults(f=cmd_aot)
    s = sub.add_parser("webgl", help="rebuild a Mono game with Unity's own WebGL player (fastest in the browser)")
    s.add_argument("game", help="game folder or its .exe")
    s.add_argument("-o", "--output", help="output folder (default builds/<game>_webgl)")
    s.add_argument("--unity", help="Unity.exe to use (default: the installed Editor with the game's version)")
    s.add_argument("--unity-version", help="Unity version to build with (default: the game's own)")
    s.add_argument("--install", action="store_true", help="install Unity Hub, the Editor and WebGL support if missing")
    s.add_argument("--assetripper", help="AssetRipper folder or .exe")
    s.add_argument("--project", help="Unity project folder (reused when it already exists)")
    s.add_argument("--compression", choices=["Gzip", "Brotli", "Disabled"], default="Gzip")
    s.set_defaults(f=cmd_webgl)
    s = sub.add_parser("emsdk", help="show where Emscripten is, or install it (--install)")
    s.add_argument("--install", action="store_true", help="download and install the Emscripten SDK")
    s.add_argument("--dest", help="install folder (default: the emsdk folder in your user folder)")
    s.set_defaults(f=cmd_emsdk)
    s = sub.add_parser("unity", help="list installed Unity Editors, or install one with WebGL support")
    s.add_argument("--install", metavar="VERSION", help="install this Unity version with the WebGL module")
    s.add_argument("--dir", help="install folder: Unity Hub in <dir>/Unity Hub, Editors in <dir>/Editor (e.g. D:/Unity)")
    s.set_defaults(f=cmd_unity)
    s = sub.add_parser("fixproject", help="repair a Unity project exported by AssetRipper")
    s.add_argument("project")
    s.add_argument("--keep-dll", action="append", default=[], help="package id to leave as DLLs")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(f=cmd_fixproject)
    s = sub.add_parser("doctor", help="check the toolchain")
    s.set_defaults(f=cmd_doctor)
    s = sub.add_parser("apk", help="unpack and identify an Android .apk/.xapk/.apks or split-APK folder")
    s.add_argument("apk")
    s.add_argument("-o", "--out", help="unpack folder (default builds/<name>_apk)")
    s.set_defaults(f=cmd_apk)
    s = sub.add_parser("steps", help="list every step by stage")
    s.add_argument("--stage", choices=["game", "rip", "fix", "build", "serve", "logs", "undo"])
    s.set_defaults(f=cmd_steps)
    s = sub.add_parser("run", help="run project steps (unitykit steps lists them): run a,b,c or run auto")
    s.add_argument("steps")
    s.add_argument("--game", help="game folder, .exe or APK")
    s.add_argument("--project", help="AssetRipper export folder or Unity project (or an empty folder to export into)")
    s.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    s.add_argument("--aggressive", action="store_true", help="compile loop: stub methods it can't fix")
    s.add_argument("--scripts", choices=["dll", "decompile"], help="export: keep game DLLs (Mono) or decompile")
    s.add_argument("--log", help="Editor.log / console for fixlog, sh_from_log")
    s.add_argument("--out", help="WebGL build output folder")
    s.add_argument("--build-dir", help="a finished Unity WebGL build (split, host_ps)")
    s.add_argument("--fmod-package", help="FMOD for Unity .unitypackage for fmod_swap")
    s.add_argument("--webworks-url", help="public Webworks server URL")
    s.add_argument("--undo-topic", help="topic for undo (see run undo_list)")
    s.set_defaults(f=cmd_run)
    s = sub.add_parser("logs", help="log doctor: name the fix for each known problem in a console log or Editor.log")
    s.add_argument("log")
    s.add_argument("--project", help="also write _unitykit/log_doctor.md in this project")
    s.set_defaults(f=cmd_logs)
    s = sub.add_parser("tools", help="the built-in AssetRipper and il2csharp, and where they run from")
    s.set_defaults(f=cmd_tools)
    s = sub.add_parser("selftest", help="run every Unity-free project step on a throw-away project")
    s.set_defaults(f=cmd_selftest)
    s = sub.add_parser("gui", help="open the desktop window (the default with no arguments)")
    s.set_defaults(f=lambda a: __import__("unitykit.gui", fromlist=["main"]).main())
    if argv is None and len(sys.argv) == 1:
        argv = ["gui"]
    a = ap.parse_args(argv)
    return a.f(a) or 0
