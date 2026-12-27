"""Ahead-of-time compiled C# for Mono games.

Mono's JIT writes the game's C# as x86-64 at run time, and in the browser that code can only be interpreted
(runtime/dynx64.c). Side Effects spent ~80% of every frame there and ran at 20 fps. The game's own Mono runtime also
carries Mono's AOT compiler, so before the build every assembly is compiled to native code with it
(monoaot.exe → `mono --aot=asmonly`), assembled with Emscripten's clang and linked with its lld into
`<assembly>.dll.dll`, the file Mono looks for next to each assembly. Those DLLs are lifted to wasm like the rest of the
game, and Mono runs the precompiled methods instead of JIT-compiling them; only what AOT can't cover (some generic
instantiations, wrappers) still goes through the JIT.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
VSWHERE = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft Visual Studio/Installer/vswhere.exe"

# Bump this whenever the AOT command line or output handling changes. Existing DLLs without a matching
# sidecar are deliberately rebuilt once; this prevents old or partially-written images being trusted.
AOT_PIPELINE_VERSION = 3
AOT_OPTIONS = "--aot=asmonly"
AOT_CLANG_FLAGS = ("--target=x86_64-w64-windows-gnu", "-c")
AOT_LLD_FLAGS = ("-flavor", "link", "-dll", "-noentry", "-machine:x64", "-export:mono_aot_file_info")


def _proc_flags() -> dict:
    """Use the same priority and no-console policy as the rest of UnityKit's build workers."""
    try:
        from Wasm.recomp import resources
        return resources.proc_flags()
    except Exception:
        return {"creationflags": NOWIN} if os.name == "nt" else {}


def tool(log=print) -> Path:
    """monoaot.exe, built by MSVC the first time it is needed."""
    exe = HERE / "monoaot.exe"
    if exe.exists() and (
        getattr(__import__("sys"), "frozen", False)
        or exe.stat().st_mtime_ns >= (HERE / "monoaot.c").stat().st_mtime_ns
    ):
        return exe

    if not VSWHERE.exists():
        raise RuntimeError("monoaot.exe needs Visual Studio's C++ tools (cl) to be built once")

    vs_result = subprocess.run(
        [str(VSWHERE), "-latest", "-property", "installationPath"],
        capture_output=True,
        text=True,
        errors="replace",
        **_proc_flags(),
    )
    if vs_result.returncode:
        raise RuntimeError("could not locate Visual Studio:\n" + vs_result.stderr[-1500:])

    vs = vs_result.stdout.strip()
    vcvars = Path(vs) / "VC/Auxiliary/Build/vcvars64.bat"
    if not vcvars.is_file():
        raise RuntimeError(f"Visual Studio C++ environment not found: {vcvars}")

    log("[aot] building monoaot.exe")
    r = subprocess.run(
        f'call "{vcvars}" >nul && cl /nologo /O2 /Fe:monoaot.exe monoaot.c',
        shell=True,
        cwd=HERE,
        capture_output=True,
        text=True,
        errors="replace",
        **_proc_flags(),
    )
    if r.returncode or not exe.exists():
        raise RuntimeError(
            "building monoaot.exe failed:\n"
            + r.stdout[-1500:]
            + r.stderr[-1500:]
        )
    return exe


def llvm_bin(emsdk: str | None = None) -> Path:
    em = Path(emsdk or os.environ.get("UEWASM_EMSDK") or Path.home() / "emsdk")
    return em / "upstream" / "bin"


def _file_key(path: Path) -> list:
    """Fast incremental-build identity; nanosecond timestamps and sizes catch normal tool/input updates."""
    p = Path(path)
    st = p.stat()
    return [str(p.resolve()), st.st_size, st.st_mtime_ns]


def _directory_key(path: Path) -> list:
    """Track Mono configuration files without re-hashing them on every assembly."""
    p = Path(path)
    if not p.is_dir():
        return []
    result = []
    for item in sorted(p.rglob("*")):
        try:
            if item.is_file():
                st = item.stat()
                result.append([item.relative_to(p).as_posix(), st.st_size, st.st_mtime_ns])
        except OSError:
            # An unreadable optional config file should not abort the build; the root path still remains in the key.
            result.append([item.relative_to(p).as_posix(), "unavailable"])
    return result


def _cache_common(mono: Path, managed: Path, etc: Path, aot_tool: Path, clang: Path, lld: Path) -> dict:
    return {
        "pipeline": AOT_PIPELINE_VERSION,
        "options": AOT_OPTIONS,
        "clang_flags": list(AOT_CLANG_FLAGS),
        "lld_flags": list(AOT_LLD_FLAGS),
        "managed_dir": str(managed.resolve()),
        "etc_dir": str(etc.resolve()),
        # Mono AOT can bake dependency/generic information from sibling assemblies into an image.
        # Stat the managed set once per build so a changed dependency invalidates dependent caches.
        "managed_assemblies": [
            _file_key(p) for p in sorted(managed.glob("*.dll")) if p.is_file()
        ],
        "mono": _file_key(mono),
        "monoaot": _file_key(aot_tool),
        "clang": _file_key(clang),
        "lld": _file_key(lld),
        "etc_files": _directory_key(etc),
    }


def _is_pe(path: Path) -> bool:
    """Reject truncated files and non-x64/non-DLL outputs before exposing them to Mono."""
    try:
        size = path.stat().st_size
        if size < 512:
            return False
        with path.open("rb") as f:
            if f.read(2) != b"MZ":
                return False
            f.seek(0x3C)
            raw = f.read(4)
            if len(raw) != 4:
                return False
            pe_off = int.from_bytes(raw, "little")
            # DOS header + PE signature + COFF header + at least a PE32+ optional header.
            if pe_off < 0x40 or pe_off + 24 > size:
                return False
            f.seek(pe_off)
            if f.read(4) != b"PE\0\0":
                return False
            coff = f.read(20)
            if len(coff) != 20:
                return False
            machine = int.from_bytes(coff[0:2], "little")
            optional_size = int.from_bytes(coff[16:18], "little")
            characteristics = int.from_bytes(coff[18:20], "little")
            if machine != 0x8664 or not (characteristics & 0x2000):
                return False
            if optional_size < 2 or pe_off + 24 + optional_size > size:
                return False
            optional = f.read(optional_size)
            return len(optional) == optional_size and int.from_bytes(optional[:2], "little") == 0x20B
    except OSError:
        return False


def _last_error(stdout: str, stderr: str, fallback: str) -> str:
    output = (stdout + "\n" + stderr).strip()
    return output.splitlines()[-1][-300:] if output else fallback


def compile_assembly(
    game,
    asm: Path,
    out: Path,
    emsdk=None,
    *,
    aot_tool: Path | None = None,
    clang: Path | None = None,
    lld: Path | None = None,
    cache_common: dict | None = None,
) -> tuple[Path | None, str]:
    """Compile one Managed DLL to out/<name>.dll.dll; preserve a prior good output on failure."""
    mono = Path(game.mono_runtime)
    managed = asm.parent
    etc = mono.parent.parent / "etc"
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)

    aot_tool = Path(aot_tool or tool())
    bin_dir = llvm_bin(emsdk)
    clang = Path(clang or (bin_dir / "clang.exe"))
    lld = Path(lld or (bin_dir / "lld.exe"))

    dst = out / (asm.name + ".dll")
    stamp = out / (asm.name + ".dll.aot.json")
    common = cache_common or _cache_common(mono, managed, etc, aot_tool, clang, lld)
    key = {**common, "assembly": _file_key(asm)}

    # Do not trust timestamp-only cache entries. The AOT image is reusable only when the input,
    # Mono runtime, AOT launcher, assembler, linker, and relevant Mono config all match.
    if dst.is_file() and _is_pe(dst):
        try:
            if json.loads(stamp.read_text(encoding="utf-8")) == key:
                return dst, "cached"
        except (OSError, ValueError):
            pass

    # Unique temporary names make interrupted builds and two separate UnityKit runs less likely to
    # overwrite each other's intermediate files. The final DLL is replaced atomically after validation.
    token = f"{os.getpid()}.{threading.get_ident()}"
    stem = f".{asm.name}.{token}"
    s = out / f"{stem}.s"
    o = out / f"{stem}.o"
    tmp_dst = out / f"{stem}.tmp.dll"
    tmp_stamp = out / f"{stem}.aot.json"
    flags = _proc_flags()

    try:
        r = subprocess.run(
            [str(aot_tool), str(mono), str(managed), str(etc), f"{AOT_OPTIONS},outfile={s}", str(asm)],
            capture_output=True,
            text=True,
            errors="replace",
            **flags,
        )
        if r.returncode or not s.is_file() or s.stat().st_size == 0:
            return None, _last_error(r.stdout, r.stderr, f"Mono AOT exited {r.returncode} without producing assembly")

        r = subprocess.run(
            [str(clang), *AOT_CLANG_FLAGS, str(s), "-o", str(o)],
            capture_output=True,
            text=True,
            errors="replace",
            **flags,
        )
        if r.returncode or not o.is_file() or o.stat().st_size == 0:
            return None, "assembler: " + _last_error(r.stdout, r.stderr, f"clang exited {r.returncode} without producing an object")

        r = subprocess.run(
            [
                str(lld),
                *AOT_LLD_FLAGS,
                f"-out:{tmp_dst}",
                str(o),
            ],
            capture_output=True,
            text=True,
            errors="replace",
            **flags,
        )
        if r.returncode or not _is_pe(tmp_dst):
            return None, "linker: " + _last_error(r.stdout, r.stderr, f"lld exited {r.returncode} without producing a valid PE DLL")

        os.replace(tmp_dst, dst)
        try:
            tmp_stamp.write_text(json.dumps(key, sort_keys=True, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp_stamp, stamp)
        except OSError as e:
            # The image is valid and usable even if its cache metadata cannot be written.
            return dst, f"compiled (cache stamp unavailable: {e})"
        return dst, "compiled"
    except OSError as e:
        return None, f"tool launch or file error: {e}"
    finally:
        for p in (s, o, tmp_dst, tmp_stamp):
            p.unlink(missing_ok=True)


def _aot_workers(total: int) -> int:
    """Use physical cores, the active build priority, and the existing RAM budget."""
    try:
        from Wasm.recomp import resources
        plan = resources.plan()
        physical = int(plan.get("physical") or max(1, (os.cpu_count() or 4) // 2))
        compile_jobs = int(plan.get("compile_jobs") or physical)
        budget_mb = int(plan.get("budget_mb") or 4096)
    except Exception:
        physical = max(1, (os.cpu_count() or 4) // 2)
        compile_jobs = physical
        budget_mb = 4096

    # Reserve roughly 768 MB per Mono AOT worker. The 1-worker minimum keeps small-memory
    # machines usable; the physical-core cap avoids oversubscribing SMT for CPU-heavy AOT jobs.
    limit = max(1, min(physical, compile_jobs, budget_mb // 768))
    override = os.environ.get("UEW_AOT_JOBS")
    if override:
        try:
            limit = min(limit, max(1, int(override)))
        except ValueError as e:
            raise RuntimeError("UEW_AOT_JOBS must be a positive integer") from e
    return max(1, min(total, limit))


def compile_game(game, out: Path, skip=(), emsdk=None, log=print) -> list[Path]:
    """AOT eligible Mono assemblies concurrently; return outputs in stable assembly order."""
    if game.backend != "mono" or not game.mono_runtime or not game.data_dir:
        return []

    mono = Path(game.mono_runtime)
    if not mono.is_file():
        log(f"[aot] Mono runtime not found: {mono}")
        return []

    managed = Path(game.data_dir) / "Managed"
    if not managed.is_dir():
        log(f"[aot] Managed directory not found: {managed}")
        return []

    pats = [re.compile(p, re.I) for p in skip]
    asms = [p for p in sorted(managed.glob("*.dll")) if not any(p_.search(p.name) for p_ in pats)]
    if not asms:
        log("[aot] no eligible managed assemblies")
        return []

    out = Path(out) / "aot"
    out.mkdir(parents=True, exist_ok=True)

    # Resolve tools and common cache dependencies once, outside the worker threads.
    aot_tool = tool(log)
    bin_dir = llvm_bin(emsdk)
    clang, lld = bin_dir / "clang.exe", bin_dir / "lld.exe"
    missing = [str(p) for p in (aot_tool, clang, lld) if not p.is_file()]
    if missing:
        raise RuntimeError("AOT toolchain files are missing:\n  " + "\n  ".join(missing))

    etc = mono.parent.parent / "etc"
    common = _cache_common(mono, managed, etc, aot_tool, clang, lld)

    workers = _aot_workers(len(asms))
    log(f"[aot] compiling {len(asms)} eligible assemblies with {workers} worker(s)")
    results: dict[Path, tuple[Path | None, str]] = {}
    new_count = cached_count = 0
    failed: list[tuple[Path, str]] = []
    started = time.perf_counter()
    report_every = max(1, len(asms) // 20)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="UnityKit-AOT") as ex:
        futures = {
            ex.submit(
                compile_assembly,
                game,
                asm,
                out,
                emsdk,
                aot_tool=aot_tool,
                clang=clang,
                lld=lld,
                cache_common=common,
            ): asm
            for asm in asms
        }

        # Consume by completion order: ThreadPoolExecutor.map yielded in input order and could hide
        # completed work behind one slow early assembly, making AOT appear frozen for minutes.
        for completed, future in enumerate(as_completed(futures), 1):
            asm = futures[future]
            try:
                dll, why = future.result()
            except Exception as e:
                dll, why = None, f"worker error: {e}"
            results[asm] = (dll, why)

            if dll:
                if why == "cached":
                    cached_count += 1
                else:
                    new_count += 1
            else:
                failed.append((asm, why))
                log(f"[aot] failed {asm.name}: {why}")

            if completed == 1 or completed == len(asms) or completed % report_every == 0:
                elapsed = time.perf_counter() - started
                log(
                    f"[aot] {completed}/{len(asms)} ({completed * 100 // len(asms)}%): "
                    f"{new_count} new, {cached_count} cached, {len(failed)} failed "
                    f"({elapsed:.1f}s elapsed; last: {asm.name})"
                )

    done = [(asm, results[asm][0], results[asm][1]) for asm in asms if results[asm][0] is not None]
    size = sum(d.stat().st_size for _, d, _ in done)
    elapsed = time.perf_counter() - started
    log(
        f"[aot] {len(done)} of {len(asms)} assemblies compiled ahead of time "
        f"({size >> 20} MB of native code; {new_count} new, {cached_count} cached, "
        f"{len(failed)} failed; {elapsed:.1f}s)"
    )
    for asm, why in failed[:12]:
        log(f"[aot]   {asm.name}: {why}")
    return [dll for _, dll, _ in done]
