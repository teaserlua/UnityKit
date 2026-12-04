"""Windows Unity IL2CPP games -> WebAssembly, on the Wasm recompiler (engine/Wasm).

A Unity Windows build is ordinary x64 (or x86) machine code: <Game>.exe is a small launcher that calls UnityMain in
UnityPlayer.dll (the engine, Direct3D 11), and the engine loads GameAssembly.dll (the game's C# compiled by IL2CPP).
The Wasm engine's loader links the exe and every DLL into one guest address space, lifts each function to C, and builds it with
Emscripten against its Win32 / Direct3D 11 -> WebGPU runtime. What this module adds for Unity:

  * the right DLL set (GameAssembly.dll is loaded with LoadLibrary, so nothing imports it; crash reporters left out);
  * Unity launch arguments: windowed at the page's size, Direct3D 11, no render thread and no job worker threads in
    cooperative builds (they would only take turns on the one browser thread anyway);
  * boot.config without incremental GC (gc-max-time-slice): incremental collection relies on write barriers made of
    page protection or write watching, which the recompiled code can't provide;
  * the names of every C# method at its guest address (symbols.txt), for crash reports and profiling.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from ..detect import UnityGame

ENGINE = Path(__file__).resolve().parents[2] / "engine" / "Wasm"
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))

# DLLs Unity ships that must not be recompiled: crash handlers (they start a watchdog process) and anti-cheat. sentry.dll
# stays: games P/Invoke it at start-up (Sentry.Unity) and an unhandled DllNotFoundException ends them
UNITY_SKIP = re.compile(r"^(UnityCrashHandler|crashpad|easyanticheat|eosoverlay|start_protected_game|"
                        r"GfxPluginNVIDIAReflex|NVIDIA|nvngx|amd_ags|GameOverlayRenderer|BugSplat)", re.I)


def unity_args(threads: str, size, extra=()) -> list[str]:
    w, h = size
    args = ["-force-d3d11", "-screen-fullscreen", "0", "-window-mode", "windowed", "-screen-width", str(w),
            "-screen-height", str(h), "-logFile", "-"]
    if threads == "coop":
        # one browser thread runs everything: no render thread, jobs run where they are scheduled
        args += ["-force-gfx-direct", "-job-worker-count", "0"]
    return args + list(extra)


def patched_boot_config(game: UnityGame, out: Path, keep_incremental=False) -> dict:
    """{path under the game folder: rewritten file} for build_wasm's replace_files"""
    src = game.data_dir / "boot.config"
    if not src.exists() or keep_incremental:
        return {}
    lines = src.read_text(encoding="utf-8", errors="replace").splitlines()
    kept = [l for l in lines if not l.startswith("gc-max-time-slice")]
    # no multithreaded rendering / graphics jobs (Unity reads these here too)
    kept = [l for l in kept if not l.startswith(("gfx-enable-gfx-jobs", "gfx-enable-native-gfx-jobs", "gfx-threading-mode"))]
    kept += ["gfx-enable-gfx-jobs=0", "gfx-enable-native-gfx-jobs=0"]
    dest = out / "unity" / "boot.config"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(kept) + "\n", encoding="utf-8")
    rel = (game.data_dir / "boot.config").relative_to(game.source).as_posix()
    return {rel: dest}


def override_files(out: Path) -> dict:
    """<build>/overrides/<path under the game folder>: files served in place of the game's own (an edited bundle, say);
    the game folder itself is never touched"""
    root = out / "overrides"
    if not root.is_dir():
        return {}
    return {p.relative_to(root).as_posix(): p for p in sorted(root.rglob("*"))
            if p.is_file() and not (p.parent == root and p.name == "README.txt")}


def _file_sig(p: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


def _rel(p: Path, root: Path) -> str:
    try:
        return p.relative_to(root).as_posix()        # moving the game folder must not force a new lift
    except ValueError:
        return p.name


def lift_inputs(game: UnityGame, dlls, mem_mb: int, lifter: str) -> dict:
    """what the lift depends on: the game's binaries (content hashes), the lifter (Rust exe or Python recompiler
    sources) and the options. Same inputs -> the lifted C in gen/ is still right, so the lift can be skipped."""
    recomp = ENGINE / "Wasm" / "recomp"
    lifter_files = sorted(recomp.glob("*.py")) + sorted(recomp.glob("*.json"))
    rl = ENGINE / "rustlift"
    if lifter == "rust":
        lifter_files += sorted((rl / "src").rglob("*.rs")) + [rl / "Cargo.toml"]
    return {"mem_mb": mem_mb, "lifter": lifter,
            "binaries": {_rel(p, game.source): _file_sig(p) for p in [game.exe, *dlls]},
            "lifter_files": {p.relative_to(ENGINE).as_posix(): _file_sig(p) for p in lifter_files if p.is_file()}}


def game_dll_list(game: UnityGame, skip=()) -> list[Path]:
    from Wasm.recomp.link import game_dlls
    _, found = game_dlls(game.exe)
    pats = [re.compile(p, re.I) for p in skip]
    keep = [p for p in found if not UNITY_SKIP.search(p.name) and not any(r.search(p.name) for r in pats)]
    # GameAssembly.dll is the game itself: it must be there even if a pattern above matched it
    if game.game_assembly and game.game_assembly not in keep:
        keep.append(game.game_assembly)
    return keep


def module_bases(gen: Path) -> dict:
    """{module name (lower case): guest base address} from the lifted program's module table"""
    text = (gen / "meta.c").read_text(encoding="utf-8", errors="replace")
    return {m[1].lower(): int(m[2], 16) for m in re.finditer(r'\{"([^"]+)", 0x([0-9a-f]+)ull', text)}


def write_symbols(game: UnityGame, out: Path, log=print) -> int:
    """symbols.txt: "<guest address> <assembly> <Type::Method>" for every C# method, sorted by address"""
    from ..il2cpp import metadata, registration
    try:
        meta = metadata.load(game.metadata)
        b = registration.load_binary(game.game_assembly)
        syms = registration.method_addresses(b, meta)
    except Exception as e:     # names are a convenience: never fail the build over them
        log(f"[unitykit] no C# method names ({e})")
        return 0
    base = module_bases(out / "gen").get(game.game_assembly.name.lower(), b.base)
    lines = [f"{base + a - b.base:x} {n}" for a, n in sorted(syms.items())]
    (out / "symbols.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"[unitykit] {len(lines)} C# methods named (IL2CPP metadata v{meta.version:g}) -> {out / 'symbols.txt'}")
    return len(lines)


# assemblies left to the JIT: big libraries that don't run every frame (their AOT code would only grow the wasm), and
# ones Mono's AOT compiler itself fails on (UnsafeUtility's shared generics)
AOT_SKIP = (r"^System\.(Xml|Data|Drawing|Runtime\.Serialization|Security|ComponentModel|ServiceModel|Configuration|Web|"
            r"Transactions|EnterpriseServices|DirectoryServices|Design|Windows|IO\.Compression)", r"^Mono\.", r"^Newtonsoft",
            r"^Sirenix", r"websocket", r"VisualScripting", r"^Unity\.Mathematics", r"^Unity\.Collections",
            r"^UnityEngine\.(CoreModule|UIElementsModule)", r"^Unity\.Networking\.Transport", r"2D\.Runtime",
            r"^netstandard", r"^Microsoft\.", r"[Ee]ditor", r"Tests?\.dll$")


def build(game: UnityGame, out: Path, opt="-O2", threads="coop", renderer="webgpu", lifter="rust", size=(1280, 720),
          mem_mb=3072, mem_limit_gb=8, part_mb=16, compress=False, single_file=False, fps=False, names=False,
          debug_panel=True, game_args=(), skip_dlls=(), keep_incremental_gc=False, wasm_opt=False, lift_only=False,
          aot=False, memory64=False, relift=False, publish=False, log=print, progress=None):
    from Wasm.recomp import build as ub
    from Wasm.recomp import resources
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    prog = progress or ub.nop_progress
    resources.set_mode("high")
    resources.lower_this_process()
    dlls = game_dll_list(game, skip_dlls)
    log(f"[unitykit] {game.exe.name} + {len(dlls)} DLLs: {', '.join(p.name for p in dlls)}")
    if aot and game.backend == "mono":
        # the game's C# compiled ahead of time (unitykit/aot): lifted like any DLL, so it isn't interpreted
        from .. import aot as monoaot
        dlls += monoaot.compile_game(game, out, skip=AOT_SKIP, log=log)
    if threads == "real":
        log("[unitykit] note: real threads are experimental for Unity (the IL2CPP GC stops threads only when they "
            "next enter the runtime)")
    search = sorted({str(d.parent) for d in dlls})
    # developer hook: UEW_SKIP_LIFT=1 keeps the lifted C already in out/gen (e.g. hand-instrumented for a diagnosis)
    stamp = out / "lift_inputs.json"
    inputs = lift_inputs(game, dlls, mem_mb, lifter)
    same = False
    try:
        same = json.loads(stamp.read_text("utf-8")) == inputs
    except (OSError, ValueError):
        pass
    if os.environ.get("UEW_SKIP_LIFT") and (out / "gen").is_dir():
        log("[unitykit] UEW_SKIP_LIFT: using the lifted C already in gen/")
    elif same and not relift and (out / "gen" / "meta.c").exists() and (out / "image.bin").exists():
        log("[unitykit] game binaries and lifter unchanged since the last lift: reusing gen/ (--relift lifts again)")
    else:
        if stamp.exists():
            try:
                old = json.loads(stamp.read_text("utf-8"))
            except ValueError:
                old = {}
            why = [k for k in ("binaries", "lifter_files", "mem_mb", "lifter") if old.get(k) != inputs.get(k)]
            log(f"[unitykit] lifting again: changed {', '.join(why) or 'nothing (forced)'}")
        stamp.unlink(missing_ok=True)       # a lift that stops half way must not look finished
        r = ub.recompile(game.exe, out, mem_mb=mem_mb, extra=dlls, search=search, lifter=lifter, log=log, progress=prog)
        log(f"[unitykit] {r['functions']} functions in {len(r['modules'])} modules, {r['unsupported_total']} unsupported "
            f"instructions, {len(r['missing_imports'])} system functions not implemented")
        stamp.write_text(json.dumps(inputs, indent=1), "utf-8")
    (out / "options.json").write_text(json.dumps({"renderer": renderer, "threads": threads, "opt": opt, "mem_mb": mem_mb, "memory64": memory64}, indent=2))
    if game.metadata:
        write_symbols(game, out, log)
    if lift_only:
        return out
    exe_rel = game.exe.relative_to(game.source).as_posix()
    overrides = override_files(out)
    if overrides:
        log(f"[unitykit] {len(overrides)} file(s) from {out / 'overrides'} replace the game's own: "
            + ", ".join(sorted(overrides)[:8]) + (" ..." if len(overrides) > 8 else ""))
    web = ub.build_wasm(out, opt=opt, threads=threads, renderer=renderer, game_root=game.source, exe_rel=exe_rel,
                        title=game.name, size=size, part_mb=part_mb, compress=compress, wasm_opt=wasm_opt, show_fps=fps,
                        debug_panel=debug_panel, mem_limit_gb=mem_limit_gb, single_file=single_file, names=names,
                        game_args=unity_args(threads, size, game_args), quality="game", progress=prog, log=log,
                        replace_files={**patched_boot_config(game, out, keep_incremental_gc), **overrides},
                        memory64=memory64, publish=publish)
    if publish:
        (Path(web) / "symbols.txt").unlink(missing_ok=True)
    elif (out / "symbols.txt").exists():
        (Path(web) / "symbols.txt").write_bytes((out / "symbols.txt").read_bytes())
    return web
