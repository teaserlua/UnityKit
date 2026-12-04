"""Ahead-of-time compiled C# for Mono games.

Mono's JIT writes the game's C# as x86-64 at run time, and in the browser that code can only be interpreted
(runtime/dynx64.c): Side Effects spent ~80% of every frame there and ran at 20 fps. The game's own Mono runtime also
carries Mono's AOT compiler, so before the build every assembly is compiled to native code with it
(monoaot.exe → `mono --aot=asmonly`), assembled with Emscripten's clang and linked with its lld into
`<assembly>.dll.dll`, the file Mono looks for next to each assembly. Those DLLs are lifted to wasm like the rest of the
game, and Mono runs the precompiled methods instead of JIT-compiling them; only what AOT can't cover (some generic
instantiations, wrappers) still goes through the JIT.
"""
from __future__ import annotations

import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VSWHERE = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft Visual Studio/Installer/vswhere.exe"


def tool(log=print) -> Path:
    """monoaot.exe, built with MSVC the first time"""
    exe = HERE / "monoaot.exe"
    if exe.exists() and (getattr(__import__("sys"), "frozen", False) or exe.stat().st_mtime >= (HERE / "monoaot.c").stat().st_mtime):
        return exe
    if not VSWHERE.exists():
        raise RuntimeError("monoaot.exe needs Visual Studio's C++ tools (cl) to be built once")
    vs = subprocess.run([str(VSWHERE), "-latest", "-property", "installationPath"], capture_output=True, text=True).stdout.strip()
    vcvars = Path(vs) / "VC/Auxiliary/Build/vcvars64.bat"
    log("[aot] building monoaot.exe")
    r = subprocess.run(f'call "{vcvars}" >nul && cl /nologo /O2 /Fe:monoaot.exe monoaot.c', shell=True, cwd=HERE,
                       capture_output=True, text=True, creationflags=NOWIN)
    if not exe.exists():
        raise RuntimeError("building monoaot.exe failed:\n" + r.stdout[-2000:] + r.stderr[-2000:])
    return exe


def llvm_bin(emsdk: str | None = None) -> Path:
    em = Path(emsdk or os.environ.get("UEWASM_EMSDK") or Path.home() / "emsdk")
    return em / "upstream" / "bin"


def compile_assembly(game, asm: Path, out: Path, emsdk=None) -> tuple[Path | None, str]:
    """one assembly → out/<name>.dll.dll (None and the reason when Mono can't compile it)"""
    mono = Path(game.mono_runtime)
    managed = asm.parent
    etc = mono.parent.parent / "etc"
    dst = out / (asm.name + ".dll")
    if dst.exists() and dst.stat().st_mtime >= asm.stat().st_mtime and dst.stat().st_mtime >= mono.stat().st_mtime:
        return dst, "cached"
    s = out / (asm.name + ".s")
    o = out / (asm.name + ".o")
    r = subprocess.run([str(tool()), str(mono), str(managed), str(etc), f"--aot=asmonly,outfile={s}", str(asm)],
                       capture_output=True, text=True, errors="replace", creationflags=NOWIN)
    if r.returncode or not s.exists():
        return None, (r.stdout + r.stderr).strip().splitlines()[-1:] and (r.stdout + r.stderr).strip().splitlines()[-1] or f"exit {r.returncode}"
    bin_ = llvm_bin(emsdk)
    r = subprocess.run([str(bin_ / "clang.exe"), "--target=x86_64-w64-windows-gnu", "-c", str(s), "-o", str(o)],
                       capture_output=True, text=True, creationflags=NOWIN)
    if r.returncode:
        return None, "assembler: " + r.stderr.strip()[-300:]
    r = subprocess.run([str(bin_ / "lld.exe"), "-flavor", "link", "-dll", "-noentry", "-machine:x64",
                        "-export:mono_aot_file_info", f"-out:{dst}", str(o)], capture_output=True, text=True, creationflags=NOWIN)
    if r.returncode or not dst.exists():
        return None, "linker: " + (r.stdout + r.stderr).strip()[-300:]
    s.unlink(missing_ok=True)
    o.unlink(missing_ok=True)
    return dst, "compiled"


def compile_game(game, out: Path, skip=(), emsdk=None, log=print) -> list[Path]:
    """every managed assembly of a Mono game, in parallel; returns the AOT DLLs made (or still current)"""
    if game.backend != "mono" or not game.mono_runtime or not game.data_dir:
        return []
    managed = Path(game.data_dir) / "Managed"
    pats = [re.compile(p, re.I) for p in skip]
    asms = [p for p in sorted(managed.glob("*.dll")) if not any(p_.search(p.name) for p_ in pats)]
    out = Path(out) / "aot"
    out.mkdir(parents=True, exist_ok=True)
    tool(log)
    done, failed = [], []
    with ThreadPoolExecutor(max_workers=max(1, (os.cpu_count() or 4) // 2)) as ex:
        for asm, (dll, why) in zip(asms, ex.map(lambda a: compile_assembly(game, a, out, emsdk), asms)):
            (done if dll else failed).append((asm, dll, why))
    size = sum(d.stat().st_size for _, d, _ in done)
    log(f"[aot] {len(done)} of {len(asms)} assemblies compiled ahead of time ({size >> 20} MB of native code)")
    for asm, _, why in failed[:12]:
        log(f"[aot]   {asm.name}: {why}")
    return [d for _, d, _ in done]
