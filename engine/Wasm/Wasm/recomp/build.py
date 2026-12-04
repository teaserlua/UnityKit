import json
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from . import pe as pemod
from . import resources
from .lift import SETJMP, Func, Program
from .link import THUNK_BASE, Linker

RUNTIME = Path(__file__).resolve().parents[2] / "runtime"
CHUNK = 400



XFL_DECL = """#ifdef _MSC_VER
extern __declspec(thread) uint64_t rt_xfl;
#else
extern _Thread_local uint64_t rt_xfl;
#endif"""


def write_if_changed(path, text):
    path = Path(path)
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    path.write_text(text, encoding="utf-8")

def implemented_hle():
    names = set()
    for f in RUNTIME.glob("*.c"):
        text = "\n".join(l for l in f.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#define"))
        names.update(re.findall(r"\b(?:HLE|MATH1F?|MATH2F?|STUB)\((\w+)", text))
    return names


def refresh_thunks(gen):
    """binds imports to HLE functions added to the runtime since the lift, so a relink picks them up without lifting again"""
    meta = gen / "meta.c"
    if not meta.exists():
        return 0
    text = meta.read_text(encoding="utf-8")
    hle = implemented_hle()
    have = set(re.findall(r"^void hle_(\w+)\(CPU\*\);", text, re.M))
    listed = set(re.findall(r'^    \{\w+, "([^"]+)", "[^"]*", \w+\},', text, re.M))
    new = sorted({n for n in re.findall(r'^    \{NULL, "(\w+)", "[^"]*", NULL\},', text, re.M) if n in hle} - have)
    extra = sorted(hle - listed - have)
    if "RT_G32" not in text:
        text += "const int RT_G32 = 0;\nconst unsigned short rt_thunk_pops[] = {0};\n"
        if not new and not extra:
            write_if_changed(meta, text)
    if not new and not extra:
        return 0
    text = re.sub(r'^    \{NULL, "(\w+)", ("[^"]*"), NULL\},',
                  lambda m: f'    {{hle_{m[1]}, "{m[1]}", {m[2]}, T_{m[1]}}},' if m[1] in new else m[0], text, flags=re.M)
    # functions nothing imports, for GetProcAddress
    if extra:
        j = text.index("};", text.index("const Thunk rt_thunks[] = {"))
        text = text[:j] + "".join(f'    {{hle_{n}, "{n}", "hle", T_{n}}},\n' for n in extra) + text[j:]
        text = re.sub(r"const size_t rt_thunk_count = (\d+);", lambda m: f"const size_t rt_thunk_count = {int(m[1]) + len(extra)};", text)
        if "const int RT_G32 = 1;" in text:
            from . import stdcall
            add = ", ".join(str(stdcall.pops("", n) or 0) for n in extra)
            text = re.sub(r"(const unsigned short rt_thunk_pops\[\] = \{[^}]*)\};", lambda m: m[1] + ", " + add + "};", text)
    new = sorted(set(new) | set(extra))
    decl = "".join(f"void hle_{n}(CPU*);\n" for n in new)
    decl += "".join(f"static void T_{n}(CPU* c) {{ if (rt_trace_on > 0) rt_trace_call(c, \"{n}\"); hle_{n}(c); c->r[4] += 8; "
                    f"if (--rt_hle_budget < 0) rt_hle_tick_nl(c); }}\n" for n in new)
    if "void rt_hle_tick_nl(CPU*);" not in text:
        decl = "void rt_hle_tick_nl(CPU*);\n" + decl
    i = text.index("const Thunk rt_thunks[] = {")
    write_if_changed(meta, text[:i] + decl + text[i:])
    return len(new)


# lifted files with host setjmps: guest setjmp sites and functions that can catch C++ exceptions
SJ_DECL = ("#include <setjmp.h>\njmp_buf* rt_sj_slot(CPU* c, uint64_t jb, uint64_t frame, uint64_t rip);\n"
           "jmp_buf* rt_sj_slot32(CPU* c, uint64_t jb, uint64_t rip);\n"
           "jmp_buf* rt_eh_slot32(CPU* c, uint64_t frame, uint64_t fn);\nvoid rt_eh_land(CPU* c);")


def eh_entry(fn, off):
    """first line of a 32-bit function with a try block: its frame (ebp = entry esp - off) can take a catch's
    continuation, which the runtime resumes here with a longjmp (rt_eh_slot32)"""
    return f"    if (setjmp(*rt_eh_slot32(c, (uint32_t)R(4) - {off}, 0x{fn:x}ull))) {{ rt_eh_land(c); return; }}"


def steam_appid(exe):
    """the game's Steam app id (offline Steam reports it): steam_appid.txt beside the exe, or the Steam library manifest
    whose install folder holds the game; 0 when neither says"""
    exe = Path(exe)
    for d in [exe.parent, *list(exe.parents)[:4]]:
        f = d / "steam_appid.txt"
        if f.is_file():
            m = re.match(r"\s*(\d+)", f.read_text(errors="replace"))
            if m:
                return int(m[1])
    parts = [p.lower() for p in exe.parts]
    if "common" in parts and "steamapps" in parts:
        i = parts.index("common")
        if i + 1 < len(parts):
            apps = Path(*exe.parts[:i])
            for mf in apps.glob("appmanifest_*.acf"):
                try:
                    t = mf.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                m = re.search(r'"installdir"\s*"([^"]*)"', t)
                a = re.search(r'"appid"\s*"(\d+)"', t)
                if m and a and m[1].lower() == parts[i + 1]:
                    return int(a[1])
    return 0


def thunk_pops(thunks, bits):
    """rt_thunk_pops[]: argument bytes each import's callee pops (32-bit stdcall); unknown ones are listed"""
    if bits != 32:
        return "const unsigned short rt_thunk_pops[] = {0};"
    from . import stdcall
    vals, unknown = [], []
    for name, dll in thunks:
        # the DirectX SDK's XAPOFX (1.x) exports CreateFX as __cdecl (XAPOFX_STDAPI); XAudio 2.8+'s CreateFX is __stdcall
        if dll.lower().startswith("xapofx") or (dll.lower().startswith("x3daudio") and name.startswith("X3DAudio")):
            vals.append(0)
            continue
        v = stdcall.pops(dll if dll != "hle" else "", name)
        if v is None:
            if dll != "hle":
                unknown.append(name)
            v = 0
        vals.append(v)
    stdcall.save()
    if unknown:
        print(f"  stack argument size unknown for {len(unknown)} imports (taken as 0): {', '.join(unknown[:12])}")
    return "const unsigned short rt_thunk_pops[] = {" + ", ".join(map(str, vals)) + "};"


_W = {}

# Win64: a call may change these (rax rcx rdx r8-r11); rsp comes back moved by the callee's ret
VOLATILE = {0, 1, 2, 4, 8, 9, 10, 11}
_WRITE = re.compile(r"\bR\((\d+)\)\s*(?:[-+&|^]|<<|>>)?=(?!=)")


_XREF = re.compile(r"c->x\[(\d+)\]")
_XWRITE = re.compile(r"&c->x\[(\d+)\]|c->x\[(\d+)\](?:\.\w+\[\d+\])?\s*(?:[-+*/&|^]|<<|>>)?=(?!=)")
XVOLATILE = set(range(6))   # Win64: xmm6-15 survive calls


def regs_local(body, bits=64):
    """expands SPILL/FILL/FILLV for one lifted function: spill only registers it writes, reload only ones it reads
    (after a guest call, only those the callee may have changed; 32-bit code has no fixed convention to lean on).
    XMM registers live in locals too (x<n>_), so SSE code stays in wasm registers instead of the CPU struct; functions
    that hand the whole register file to the runtime (FXSAVE, setjmp) keep them in memory"""
    text = "\n".join(body)
    used = sorted({int(n) for n in re.findall(r"\bR\((\d+)\)", text)})
    wrote = sorted({int(n) for n in _WRITE.findall(text)})
    spill = "".join(f"c->r[{n}] = r{n}_; " for n in wrote) or ""
    fill = "".join(f"r{n}_ = c->r[{n}]; " for n in used)
    fillv = "".join(f"r{n}_ = c->r[{n}]; " for n in used if n in VOLATILE or bits == 32)
    xused = []
    if "rt_fxsave(" not in text and "rt_fxrstor(" not in text and "setjmp(" not in text:
        xused = sorted({int(n) for n in _XREF.findall(text)})
        xwrote = sorted({int(x or y) for x, y in _XWRITE.findall(text)})
        spill += "".join(f"c->x[{n}] = x{n}_; " for n in xwrote)
        fill += "".join(f"x{n}_ = c->x[{n}]; " for n in xused)
        fillv += "".join(f"x{n}_ = c->x[{n}]; " for n in xused if n in XVOLATILE or bits == 32)
        body = [_XREF.sub(lambda m: f"x{m.group(1)}_", l) for l in body]
    out = [l.replace("SPILL(); ", spill).replace("FILLV();", fillv).replace("FILL();", fill) for l in body]
    return out, xused


def _init_worker(all_roots, comments, mode="high"):
    resources.set_mode(mode)
    resources.lower_this_process()
    _W["roots"] = all_roots
    _W["comments"] = comments
    _W["progs"] = {}


def _lift_chunk(args):
    path, base, roots, blocks, ends, out_path, jt, flag_ret = args
    prog = _W["progs"].get(path)
    if prog is None:
        prog = Program(pemod.load(path), base)
        prog.roots = _W["roots"]
        prog.comments = _W["comments"]
        _W["progs"][path] = prog
    prog.blocks = blocks
    prog.ends = ends
    prog.jt = jt
    prog.flag_ret = flag_ret
    prog.unsupported.clear()
    prog.unsupported_at.clear()
    out = ['#define LIFTED 1', '#include "rt.h"', '#include "funcs.h"', ""]
    bad = 0
    for r in roots:
        fn = Func(prog, r)
        bad += fn.lift()
        if r in getattr(prog, "eh_starts", {}):
            fn.out.insert(0, eh_entry(r, prog.eh_starts[r]))
        out.append(f"void F_{r:x}(CPU* __restrict c) {{")
        entry = "2" if prog.func_start(r) or not prog.flags_live(r) else "rt_xfl"
        body, xused = regs_local(fn.out, prog.bits)
        used = sorted({int(n) for l in body for n in re.findall(r"\bR\((\d+)\)", l)})
        decl = (" uint64_t " + ", ".join(f"r{n}_ = c->r[{n}]" for n in used) + ";") if used else ""
        if xused:
            decl += " XMM " + ", ".join(f"x{n}_ = c->x[{n}]" for n in xused) + ";"
        out.append(f"    uint8_t* const mem_ = MEM; Flags F = {{0}}; F.fop = F_RAW; F.rawfl = {entry}; F.fsz = 64;{decl}")
        if any("setjmp(" in l for l in body):
            # a frame that holds a host setjmp can't be replaced by a tail call
            body = [l.replace("TAIL ", "") for l in body]
        out.extend(body)
        out.append("}")
        out.append("")
    prog.cache.clear()
    text = "\n".join(out)
    if "rt_sj_slot(" in text or "rt_sj_slot32(" in text or "rt_eh_slot32(" in text:
        text = text.replace('#include "funcs.h"', '#include "funcs.h"\n' + SJ_DECL, 1)
    if "rt_xfl" in text:
        text = text.replace('#include "funcs.h"', '#include "funcs.h"\n' + XFL_DECL, 1)
    # declare only the functions this file calls: funcs.h names every function in the game (tens of MB on big
    # titles), and parsing it was over a third of each file's compile time

    called = sorted(set(_FREF.findall(text)))
    text = text.replace('#include "funcs.h"', "".join(f"void F_{n}(CPU* __restrict);\n" for n in called).rstrip("\n"), 1)
    write_if_changed(out_path, text)
    return dict(prog.unsupported), {k: [hex(a) for a in v] for k, v in prog.unsupported_at.items()}, bad


_FREF = re.compile(r"\bF_([0-9a-f]+)\b")


def _lifted(ex, tasks, progress):
    for n, r in enumerate(ex.map(_lift_chunk, tasks, chunksize=4)):
        progress("lift", n + 1, len(tasks))
        yield r


def c_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def nop_progress(stage, done, total):
    pass


# ends[r] is only where a root's first block stops, not the whole function: a switch jump can sit far past it, so
# a file gets every table from its first root up to this far past its last one (extra entries are harmless)
JT_REACH = 0x40000


def _lift_python(link, gen, comments, jobs, log, progress, t0):
    progs = []
    all_roots = set()
    sizes = [m.pe.image_size for m in link.order]
    for k, m in enumerate(link.order):
        progress("analyze", sum(sizes[:k]), sum(sizes))
        prog = Program(m.pe, m.base)
        prog.discover()
        progs.append((m, prog))
        all_roots.update(prog.blocks)
        log(f"  {m.name}: {len(prog.blocks)} functions at 0x{m.base:x}")
    roots = sorted(all_roots)
    log(f"{len(link.order)} modules, {len(roots)} functions ({time.time() - t0:.1f}s)")
    write_if_changed(gen / "funcs.h", '#pragma once\n#include "rt.h"\n' + "".join(f"void F_{r:x}(CPU* __restrict);\n" for r in roots))

    tasks = []
    for m, prog in progs:
        mroots = sorted(prog.blocks)
        # one file per 32 KB address window (as rustlift): a change rewrites only its own file, so rebuilds stay small
        windows = {}
        for r in mroots:
            windows.setdefault(r >> 15, []).append(r)
        for w, ch in sorted(windows.items()):
            jt = {k: v for k, v in prog.jt.items() if m.base <= k < m.base + m.pe.image_size}
            tasks.append((str(m.path), m.base, ch, {r: prog.blocks[r] for r in ch}, {r: prog.ends.get(r) for r in ch},
                          str(gen / f"funcs_{m.base:08x}_{w << 15:08x}.c"), {k: v for k, v in jt.items() if ch[0] <= k < ch[-1] + JT_REACH},
                          prog.flag_ret))
    unsupported = Counter()
    where = {}
    bad = 0
    call_args = {}
    for _, prog in progs:
        call_args.update(prog.call_args)
        prog.cache.clear()
    workers = jobs or resources.plan()["lift_workers"]
    progress("analyze", 1, 1)
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(all_roots, comments, resources.mode())) as ex:
        try:
            results = list(_lifted(ex, tasks, progress))
        except BaseException:
            ex.shutdown(wait=False, cancel_futures=True)
            raise
        for u, at, b in results:
            unsupported.update(u)
            for k, v in at.items():
                where.setdefault(k, v)
            bad += b
    return roots, [Path(t[5]).name for t in tasks], unsupported, where, bad, call_args


RUST_DIR = Path(__file__).resolve().parents[2] / "rustlift"


def rust_lifter(log=print):
    """the Rust lifter's executable, built with cargo the first time it is wanted; None without a Rust toolchain"""
    exe = RUST_DIR / "target" / "release" / ("uewlift.exe" if os.name == "nt" else "uewlift")
    srcs = list((RUST_DIR / "src").glob("*.rs")) + [RUST_DIR / "Cargo.toml"]
    # the packaged app ships the lifter with its sources (unpacking doesn't keep file times)
    if exe.exists() and (getattr(__import__("sys"), "frozen", False) or exe.stat().st_mtime >= max(p.stat().st_mtime for p in srcs)):
        return exe
    cargo = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / ("cargo.exe" if os.name == "nt" else "cargo"))
    if not Path(cargo).exists():
        return None
    log("building the Rust lifter (first use)")
    r = resources.run([cargo, "build", "--release", "--manifest-path", str(RUST_DIR / "Cargo.toml")], capture_output=True, text=True)
    if r.returncode or not exe.exists():
        raise RuntimeError("could not build the Rust lifter:\n" + r.stderr[-2000:])
    return exe


def _lift_rust(link, out, gen, lo, log, progress, t0):
    """discovery and lifting in uewlift (rustlift/): the same C as the Python lifter, far faster"""
    exe = rust_lifter(log)
    if exe is None:
        raise RuntimeError("the Rust lifter needs a Rust toolchain (https://rustup.rs); or use the Python lifter")
    mods = []
    for m in link.order:
        pe = m.pe
        exports = [v for v in list(pe.exports.values()) + list(pe.exports_ord.values()) if isinstance(v, int)]
        sj = [m.base + i.iat_rva for i in pe.imports if i.name in SETJMP] if pe.bits == 64 else []
        if pe.bits == 64:
            from .lift import find_setjmp64
            sj += sorted(find_setjmp64(pe.image(m.base), m.base, [s for s in pe.sections if s.executable]))
        eh_starts, eh_conts = {}, set()
        if pe.bits == 32:
            from . import eh32
            eh_starts, eh_conts = eh32.analyze(pe.image(m.base), m.base, [(s.rva, s.vsize, s.executable) for s in pe.sections])
        else:
            from . import eh64
            st, ct, rt = eh64.analyze(pe.image(m.base), m.base, [(s.rva, s.vsize, s.executable) for s in pe.sections],
                                      pe.functions, pe.unwind, pe.family)
            eh_starts, eh_conts = {a: 0 for a in st}, ct | rt
        mods.append({"eh_starts": sorted([a, o] for a, o in eh_starts.items()), "eh_conts": sorted(eh_conts),"base": m.base, "bits": pe.bits, "image_size": pe.image_size, "entry_rva": pe.entry_rva,
                     "sections": [[s.rva, s.vsize, s.executable] for s in pe.sections], "functions": [list(f) for f in pe.functions],
                     "unwind": list(pe.unwind), "family": [[b, r] for b, r in pe.family.items()], "exports": exports,
                     "tls_callbacks": list(pe.tls_callbacks), "relocs": list(pe.relocs), "sj_slots": sj,
                     # read-only sections (no IMAGE_SCN_MEM_WRITE): fixed-address loads there are plain (rt.h LDS)
                     "ro": [[m.base + s.rva, m.base + s.rva + s.vsize] for s in pe.sections if not s.flags & 0x80000000]})
    job = out / "lift_job.json"
    job.write_text(json.dumps({"image": str(out / "image.bin"), "lo": lo, "gen": str(gen), "runtime": str(RUNTIME), "chunk": CHUNK,
                               "modules": mods}), encoding="utf-8")
    progress("analyze", 0, 0)
    r = resources.run([str(exe), str(job)], capture_output=True, text=True)
    job.unlink()
    if r.returncode:
        raise RuntimeError("the Rust lifter failed:\n" + (r.stderr or r.stdout)[-3000:])
    res = json.loads(r.stdout)
    all_roots = set()
    call_args = {}
    for m, mr in zip(link.order, res["modules"]):
        all_roots.update(mr["roots"])
        call_args.update((a, n) for a, n in mr.get("call_args", []))
        log(f"  {m.name}: {len(mr['roots'])} functions at 0x{m.base:x}")
    roots = sorted(all_roots)
    log(f"{len(link.order)} modules, {len(roots)} functions ({time.time() - t0:.1f}s; Rust lifter: discovery {res['seconds'][0]:.1f}s, "
        f"lifting {res['seconds'][1]:.1f}s)")
    write_if_changed(gen / "funcs.h", '#pragma once\n#include "rt.h"\n' + "".join(f"void F_{r:x}(CPU* __restrict);\n" for r in roots))
    unsupported, where, bad = Counter(), {}, 0
    for ch in res["chunks"]:
        unsupported.update(ch["u"])
        for k, v in ch["at"].items():
            where.setdefault(k, v)
        bad += ch["bad"]
    progress("lift", 1, 1)
    return roots, res["files"], unsupported, where, bad, call_args


def recompile(exe, out, mem_mb=1024, comments=False, jobs=None, log=print, search=(), extra=(), system_dlls=True, progress=nop_progress,
              lifter="python"):
    """progress(stage, done, total) is called as work completes; total 0 means the stage has no measurable size.
    lifter: "python" (default) or "rust" (rustlift/, built with cargo on first use; far faster on big games)"""
    out = Path(out)
    gen = out / "gen"
    gen.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    hle = implemented_hle()
    link = Linker(exe, search=search, hle_names=hle, recompile_system=system_dlls, extra=extra)
    images = link.images()

    lo = link.order[0].base
    span = bytearray(link.end - lo)
    for m, img in images:
        span[m.base - lo:m.base - lo + len(img)] = img
    (out / "image.bin").write_bytes(bytes(span))
    del span
    if lifter == "rust" and not comments:
        roots, files, unsupported, where, bad, call_args = _lift_rust(link, out, gen, lo, log, progress, t0)
    else:
        roots, files, unsupported, where, bad, call_args = _lift_python(link, gen, comments, jobs, log, progress, t0)
    log(f"lifted into {len(files)} C files ({time.time() - t0:.1f}s), {bad} instructions unsupported")

    lines = ['#include "host.h"', '#include "funcs.h"', ""]
    lines.append(f"const uint64_t IMAGE_LO = 0x{lo:x}ull, IMAGE_HI = 0x{link.end:x}ull, GUEST_MEM_MB = {mem_mb}ull;")
    lines.append(f"const int RT_G32 = {int(link.bits == 32)};")
    cbs = []
    lines.append("const ModuleInfo rt_modules[] = {")
    for m in link.init_order:
        t = m.pe.tls
        first = len(cbs)
        cbs += [m.base + x for x in m.pe.tls_callbacks]
        tls = (m.base + t["start"], m.base + t["end"], m.base + t["index"], t["zero"]) if t else (0, 0, 0, 0)
        lines.append(f"    {{{c_str(m.name)}, 0x{m.base:x}ull, 0x{m.pe.image_size:x}ull, 0x{m.pe.entry_rva:x}ull, {int(m.is_dll)}, "
                     f"0x{tls[0]:x}ull, 0x{tls[1]:x}ull, 0x{tls[2]:x}ull, {tls[3]}ull, {first}, {len(cbs) - first}}},")
    lines.append("};")
    lines.append(f"const size_t rt_module_count = {len(link.init_order)};")
    lines.append("const uint64_t rt_tls_callbacks[] = {" + ", ".join(f"0x{x:x}ull" for x in cbs + [0]) + "};")
    # every implemented HLE function gets a thunk, so GetProcAddress and delay-loads find ones nothing imports
    imported = {n for n, _ in link.thunks}
    thunks = list(link.thunks) + [(n, "hle") for n in sorted(hle - imported)]
    impl = sorted({n for n, _ in thunks if n in hle})
    # the wrappers also run straight from call-site caches, outside rt_call's lock: the tick takes the lock itself
    lines.append("void rt_hle_tick_nl(CPU*);")
    lines += [f"void hle_{n}(CPU*);" for n in impl]
    lines += [f"static void T_{n}(CPU* c) {{ if (rt_trace_on > 0) rt_trace_call(c, {c_str(n)}); hle_{n}(c); c->r[4] += 8; "
              f"if (--rt_hle_budget < 0) rt_hle_tick_nl(c); }}" for n in impl]
    lines.append("const Thunk rt_thunks[] = {")
    for name, dll in thunks:
        fn, call = (f"hle_{name}", f"T_{name}") if name in hle else ("NULL", "NULL")
        lines.append(f"    {{{fn}, {c_str(name)}, {c_str(dll)}, {call}}},")
    lines.append("};")
    lines.append(f"const size_t rt_thunk_count = {len(thunks)};")
    lines.append(thunk_pops(thunks, link.bits))
    lines.append("const FnEntry rt_fn_table[] = {")
    lines += [f"    {{0x{r:x}ull, F_{r:x}}}," for r in roots]
    lines.append("    {0, NULL}};")
    lines.append(f"const size_t rt_fn_count = {len(roots)};")
    # 32-bit: bytes pushed for each indirect call, by return address, for runtime stand-ins called through vtables
    # whose argument counts aren't known (offline Steam interfaces)
    sites = sorted(call_args.items())
    lines.append("const uint32_t rt_call_args[] = {" + (", ".join(f"0x{a:x}, {n}" for a, n in sites) or "0, 0") + "};")
    lines.append(f"const size_t rt_call_arg_count = {len(sites)};")
    lines.append(f"const uint32_t rt_steam_appid = {steam_appid(exe)};")
    write_if_changed(gen / "meta.c", "\n".join(lines) + "\n")
    keep = set(files) | {"meta.c", "funcs.h"}
    for f in gen.iterdir():
        if f.name not in keep:
            f.unlink()

    report = {
        "exe": str(exe), "modules": {m.name: str(m.path) for m in link.order}, "functions": len(roots),
        "imports": sum(len(m.pe.imports) for m in link.order),
        "unsupported_total": bad, "unsupported": dict(unsupported.most_common()),
        "unsupported_examples": where, "missing_imports": link.missing,
        "seconds": round(time.time() - t0, 1),
    }
    (out / "coverage.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report



def emsdk_env():
    from ..deps import find_emsdk
    root = find_emsdk()
    if not root:
        raise RuntimeError("Emscripten SDK not found (choose it in the app's Tools tab, pass --emsdk, or run 'Wasm install-emsdk')")
    env = dict(os.environ)
    env["EMSDK"] = str(root)
    env["EM_CONFIG"] = str(root / ".emscripten")
    py = sorted((root / "python").glob("*/python.exe"))
    if py:
        env["EMSDK_PYTHON"] = str(py[-1])
    node = sorted((root / "node").glob("*/bin")) or sorted(p for p in (root / "node").glob("*") if (p / "node.exe").exists())
    env["PATH"] = os.pathsep.join([str(root), str(root / "upstream/emscripten")] + [str(n) for n in node[-1:]] + [env.get("PATH", "")])
    emcc = root / "upstream/emscripten" / ("emcc.exe" if os.name == "nt" else "emcc")
    if not emcc.exists():
        emcc = root / "upstream/emscripten/emcc.bat"
    nexe = shutil.which("node") or (str(node[-1] / "node.exe") if node else "node")
    return env, str(emcc), nexe


def jspi_flag(node):
    """newer Node ships JSPI enabled and rejects the old flag"""
    r = resources.run([node, "-e", "process.exit(typeof WebAssembly.Suspending == 'function' ? 0 : 1)"])
    return [] if r.returncode == 0 else ["--experimental-wasm-jspi"]


SHELL = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="icon" href="__ICON__">
<style>
  :root { color-scheme: dark; }
  html, body { margin: 0; height: 100%; background: #000; overflow: hidden; }
  canvas { position: absolute; inset: 0; margin: auto; max-width: 100%; max-height: 100%; aspect-ratio: __W__ / __H__;
           width: 100%; height: auto; outline: none; }
  @media (min-aspect-ratio: __W__ / __H__) { canvas { width: auto; height: 100%; } }
  #splash { position: fixed; inset: 0; z-index: 5; background: #000; display: flex; align-items: center; justify-content: center;
            transition: opacity 0.8s ease; }
  #splash img { max-width: 100%; max-height: 100%; object-fit: contain; }
  #splash.gone { opacity: 0; pointer-events: none; }
  #status { position: fixed; left: 50%; bottom: 28px; transform: translateX(-50%); z-index: 6; pointer-events: none;
            min-width: 260px; padding: 12px 18px 14px; background: #0d0d0fe6; border: 1px solid #26262b; border-radius: 10px;
            box-shadow: 0 10px 30px #0009; font: 13px "Segoe UI", system-ui, sans-serif; color: #d4d4d8; text-align: center; }
  #status:empty { display: none; }
  #status::before { content: "UnityKit"; display: block; margin-bottom: 6px; font: 600 10px "Segoe UI", system-ui, sans-serif;
                    letter-spacing: 1.6px; text-transform: uppercase; color: #71717a; }
  #status::after { content: ""; display: block; height: 2px; margin-top: 10px; border-radius: 2px;
                   background: linear-gradient(90deg, #27272a 0%, #a1a1aa 50%, #27272a 100%); background-size: 200% 100%;
                   animation: uwbar 1.4s linear infinite; }
  @keyframes uwbar { from { background-position: 100% 0; } to { background-position: -100% 0; } }
  #fps { position: fixed; left: 10px; top: 8px; pointer-events: none; display: none; padding: 5px 9px; border-radius: 6px;
         background: #000000b3; border: 1px solid #ffffff14; color: #f4f4f5; white-space: pre; text-align: right;
         font: 500 12px/1.35 "Cascadia Mono", "JetBrains Mono", "SF Mono", Menlo, Consolas, monospace; font-variant-numeric: tabular-nums; }
</style>
</head>
<body>
<canvas id="canvas" width="__W__" height="__H__" tabindex="0"></canvas>
<div id="splash"><img src="splash.png" alt="" onerror="this.parentNode.remove()"></div>
<div id="status">Loading…</div>
<script>
  // splash: shown from the first moment while the game downloads and compiles, faded out once the game has drawn its
  // first frames (its own intro screens follow), and kept up at least 3 s
  (() => {
    const el = document.getElementById("splash");
    if (!el) return;
    const t0 = performance.now();
    const tick = () => {
      const n = (window.Module && Module.uewPresents) || 0;
      if (n >= 5 && performance.now() - t0 >= 3000) { el.classList.add("gone"); setTimeout(() => el.remove(), 900); return; }
      requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  })();
</script>
<div id="fps"></div>
<script>
  // frame counter: Ctrl+Shift+F toggles it (remembered), ?fps=1 or ?fps=0 in the address overrides
  (() => {
    const el = document.getElementById("fps");
    let on = __FPS__;
    try { const v = localStorage.getItem("uewFps"); if (v !== null) on = v === "1"; } catch (e) {}
    const q = new URLSearchParams(location.search).get("fps");
    if (q !== null) on = q !== "0";
    const show = () => { el.style.display = on ? "block" : "none"; };
    show();
    addEventListener("keydown", e => {
      if (e.ctrlKey && e.shiftKey && e.code === "KeyF") {
        on = !on; show();
        try { localStorage.setItem("uewFps", on ? "1" : "0"); } catch (err) {}
        e.preventDefault(); e.stopImmediatePropagation();
      }
    }, true);
    let last = performance.now(), frames = 0, worst = 0, prev = 0, prevT = last;
    const tick = now => {
      const n = (window.Module && Module.uewPresents) || 0;
      if (n !== prev) { worst = Math.max(worst, now - prevT); prev = n; prevT = now; }
      if (now - last >= 500) {
        const fps = (n - frames) * 1000 / (now - last);
        if (on) el.textContent = `${fps.toFixed(0)} fps
${fps ? (1000 / fps).toFixed(1) : "0"} ms`;
        frames = n; last = now; worst = 0;
      }
      requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  })();
</script>
<script>
  const status = document.getElementById("status");
  const parts = __PARTS__;
  var Module = {
    canvas: document.getElementById("canvas"),
    arguments: __ARGS__.concat(new URLSearchParams(location.search).getAll("arg")),
    uewSave: __SAVE__,
    uewSeed: __SEED__,
    uewTiers: __TIERS__,
    uewAsyncShaders: __ASYNC__,
    uewDebugPanel: __DEBUG__,
    uewNetPlaceholders: __PLACEHOLDERS__,
    uewCacheMB: __CACHEMB__,
    uewGpuMB: __GPUMB__,
    print: t => console.log(t),
    printErr: t => console.log(t),
    setStatus: t => { if (t) status.textContent = t; },
    onRuntimeInitialized: () => { status.textContent = ""; },
  };
  if (parts.length) {
    // the parts download together and are fed in order to a streaming compile, which runs while they arrive
    Module.instantiateWasm = (imports, done) => {
      let got = 0;
      const res = parts.map(u => fetch(u));
      const body = new ReadableStream({
        async start(ctl) {
          for (let i = 0; i < res.length; i++) {
            const r = await res[i];
            if (!r.ok) throw new Error(`HTTP ${r.status} for ${parts[i]}`);
            const rd = r.body.getReader();
            for (;;) {
              const { done: end, value } = await rd.read();
              if (end) break;
              got += value.length;
              status.textContent = `Loading code ${Math.round(got / 1048576)} MB`;
              ctl.enqueue(value);
            }
          }
          status.textContent = "Compiling…";
          ctl.close();
        }
      });
      WebAssembly.instantiateStreaming(new Response(body, { headers: { "Content-Type": "application/wasm" } }), imports)
        .then(r => done(r.instance, r.module))
        .catch(e => { status.textContent = "Failed to load: " + e.message; });
      return {};
    };
  }
</script>
<script src="game.js"></script>
</body>
</html>
"""


def _epic_args(exe_rel):
    # the game signs in to the offline account over WinInet, which the runtime answers (runtime/web/backends/epic.js)
    app = re.sub(r"(Client|Game)?-Win64-Shipping$", "", exe_rel.stem)
    return ["-HTTP=WinInet", "-AUTH_TYPE=epic", "-AUTH_LOGIN=Player", "-AUTH_PASSWORD=offline", f"-epicapp={app}", "-epicenv=Prod",
            "-epiclocale=en-us", "-epicportal", "-skippatchcheck", "-nobe", "-noeac", "-fromfl=none", "-fltoken=none"]


# offline stand-ins for online services: a script the page loads, and launch arguments that point the game at it
BACKENDS = {"epic": {"script": "epic.js", "args": _epic_args}}


def engine_of(exe):
    """which Unreal Engine generation an installed game is, from its folder layout: "Unreal Engine 3" (cooked packages
    in <Game>/Cooked*, binaries in Binaries/Win32 or Win64 at the top), "Unreal Engine 4/5" (Engine/Binaries and
    <Project>/Content/Paks), "Unreal Engine" when it's Unreal but unclear, or None"""
    for top in list(Path(exe).parents)[:5]:
        if not (top / "Engine").is_dir():
            continue
        try:
            kids = [d for d in top.iterdir() if d.is_dir() and d.name.lower() != "engine"]
            if any(c.is_dir() and c.name.lower().startswith("cooked") for d in kids for c in d.iterdir()):
                return "Unreal Engine 3"
        except OSError:
            pass
        if (top / "Engine" / "Binaries").is_dir() or any(top.glob("*/Content/Paks")):
            return "Unreal Engine 4/5"
        return "Unreal Engine"
    return None


def default_args(exe):
    """launch arguments a game needs here: Unreal games that can pick D3D12 are told to use D3D11, which this runtime
    translates to WebGPU"""
    try:
        data = Path(exe).read_bytes()
    except OSError:
        return []
    if engine_of(exe) == "Unreal Engine 3":
        # UE3 picks D3D11 when it can, but a game cooked only with SM3 shaders (no *ShaderCache-PC-D3D-SM5*) has nothing to
        # draw with there: run its D3D9 path (also the one the runtime supports for 32-bit games)
        top = next((p for p in list(Path(exe).parents)[:5] if (p / "Engine").is_dir()), None)
        caches = [c.name.upper() for c in top.glob("*/Cooked*/*ShaderCache-PC-D3D-*")] if top else []
        if "-d3d9".encode("utf-16-le") in data and not any("SM5" in c for c in caches):
            return ["-d3d9"]
        return []
    return ["-dx11"] if b"D3D11RHI" in data and b"D3D12RHI" in data else []


# Unreal Engine 3 graphics presets the page picks from by device (uew_save.js): [SystemSettings] keys of the game's
# Default*SystemSettings.ini, and the largest texture size ("_tex", UI textures left alone). Low is for school
# Chromebooks and the like: a smaller 3D resolution scaled up, no shadows or post effects, low detail
UE3_TIERS = {
    "low": {"ScreenPercentage": "60.000000", "UpscaleScreenPercentage": "True", "DetailMode": "0", "DynamicShadows": "False",
            "LightEnvironmentShadows": "False", "DynamicLights": "False", "CompositeDynamicLights": "True", "Bloom": "False",
            "AmbientOcclusion": "False", "DepthOfField": "False", "MotionBlur": "False", "bAllowLightShafts": "False",
            "LensFlares": "False", "Distortion": "False", "FilteredDistortion": "False", "DropParticleDistortion": "True",
            "bAllowHighQualityMaterials": "False", "MaxAnisotropy": "0", "MaxMultiSamples": "1", "bAllowD3D9MSAA": "False",
            "bAllowTemporalAA": "False", "SkeletalMeshLODBias": "1", "ParticleLODBias": "2", "MaxDrawDistanceScale": "0.8",
            "AllowApexCloth": "False", "bAllowFracturedDamage": "False", "DynamicDecals": "False", "UseVsync": "False",
            "AllowRadialBlur": "False", "bAllowSeparateTranslucency": "False", "AllowSubsurfaceScattering": "False",
            "AllowImageReflections": "False", "_tex": 512},
    "medium": {"ScreenPercentage": "80.000000", "UpscaleScreenPercentage": "True", "DetailMode": "0", "DynamicShadows": "False",
               "LightEnvironmentShadows": "True", "Bloom": "False", "AmbientOcclusion": "False", "DepthOfField": "False",
               "MotionBlur": "False", "bAllowLightShafts": "False", "LensFlares": "False", "bAllowHighQualityMaterials": "False",
               "MaxAnisotropy": "2", "MaxMultiSamples": "1", "bAllowD3D9MSAA": "False", "ParticleLODBias": "1",
               "AllowApexCloth": "False", "bAllowFracturedDamage": "False", "UseVsync": "False", "_tex": 1024},
    # high is the game's own settings unchanged: raising detail (DetailMode 2 brings Rocket League's 3D grass) or turning on
    # bloom / light shafts drew wrong through the D3D9 path (neon green grass, a doubled picture)
    "high": {"DetailMode": "0", "bAllowHighQualityMaterials": "False", "_tex": 100000},
}


def ue3_tier_files(game_root, exe_rel):
    """{tier: {path under the game folder: ini text}}: the game's Default*SystemSettings.ini with UE3_TIERS applied. The
    page writes the one for its device into the save folder, where it takes the place of the shipped file (reads look
    in the save folder first); a changed Default file makes UE3 regenerate the player's settings from it"""
    import re as _re
    root = Path(game_root)
    if not game_root or engine_of(root / exe_rel) != "Unreal Engine 3":
        return {}
    out = {t: {} for t in UE3_TIERS}
    for ini in root.glob("*/Config/Default*SystemSettings.ini"):
        if ini.parent.parent.name.lower() == "engine":
            continue
        try:
            raw = ini.read_bytes()
        except OSError:
            continue
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("latin-1")
        lines = text.replace("\r\n", "\n").split("\n")
        try:
            start = next(i for i, l in enumerate(lines) if l.strip().lower() == "[systemsettings]")
        except StopIteration:
            continue
        end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
        rel = ini.relative_to(root).as_posix()
        for tier, keys in UE3_TIERS.items():
            body, seen = [], set()
            for l in lines[start + 1:end]:
                m = _re.match(r"\s*([A-Za-z_][\w]*)\s*=", l)
                k = m.group(1) if m else None
                if k in keys and not k.startswith("_"):
                    l = f"{k}={keys[k]}"
                    seen.add(k)
                elif k and k.startswith("TEXTUREGROUP_") and k not in ("TEXTUREGROUP_UI", "TEXTUREGROUP_RenderTarget"):
                    l = _re.sub(r"MaxLODSize=(\d+)", lambda g: f"MaxLODSize={min(int(g.group(1)), keys['_tex'])}", l)
                body.append(l)
            while body and not body[-1].strip():
                body.pop()
            body += [f"{k}={v}" for k, v in keys.items() if not k.startswith("_") and k not in seen] + [""]
            out[tier][rel] = "\r\n".join(lines[:start + 1] + body + lines[end:])
    return out if any(out.values()) else {}


QUALITY = {"low": 0, "medium": 1, "high": 2, "epic": 3}
SCALABILITY = ("ShadowQuality", "PostProcessQuality", "EffectsQuality", "FoliageQuality", "ViewDistanceQuality", "AntiAliasingQuality",
               "ReflectionQuality", "GlobalIlluminationQuality", "ShadingQuality", "LandscapeQuality")


def quality_files(exe_rel, quality):
    """Unreal scalability groups for the page to put in the game's own settings file (GameUserSettings.ini, where the
    game's options menu keeps them); textures are left alone. UE5 reads Saved/Config/Windows, UE4 .../WindowsNoEditor"""
    parts = Path(exe_rel).parts
    if quality not in QUALITY or "Binaries" not in parts or parts.index("Binaries") < 1:
        return {}
    project = parts[parts.index("Binaries") - 1]
    # shadows stay at least medium: with none, lights shine through everything and scenes look plainly wrong
    text = "[ScalabilityGroups]\n" + "".join(f"sg.{g}={max(QUALITY[quality], 1) if g == 'ShadowQuality' else QUALITY[quality]}\n" for g in SCALABILITY)
    base = f"Users/Player/AppData/Local/{project}/Saved/Config"
    files = {f"{base}/{p}/GameUserSettings.ini": text for p in ("Windows", "WindowsNoEditor")}
    # low and medium post-processing turn off auto exposure (dark rooms come out far too dark) and the tonemapper's
    # contrast and vignette (corners too bright); together they cost one small pass, so they stay on
    if QUALITY[quality] < 2:
        ea = "".join(f"[PostProcessQuality@{i}]\nr.EyeAdaptationQuality=2\nr.Tonemapper.Quality=5\n" for i in (0, 1))
        files.update({f"{base}/{p}/Scalability.ini": ea for p in ("Windows", "WindowsNoEditor")})
    return files


def memory_split(limit_gb, guest_mb):
    """how a running game's memory limit is shared: the wasm heap (guest memory plus ~700 MB of runtime), the file
    download cache, and the rest for the GPU (reported to the game as video memory)"""
    total = int(limit_gb * 1024)
    # kept modest: the file cache refills from the server cheaply, and the video memory reported to the game sizes its
    # texture pools (UE3 streams up to it), so a big number only fills RAM with textures (a 32-bit game ran to 5 GB)
    cache = max(192, min(320, total // 24))
    gpu = min(1536, max(512, total - guest_mb - 700 - cache))
    return cache, gpu


COI_SW = """// Real-thread builds need cross-origin isolation (SharedArrayBuffer). Hosts that can't send the headers get them from
// this service worker, which adds them to every response of the page.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", e => {
  const r = e.request;
  if (r.cache === "only-if-cached" && r.mode !== "same-origin") return;
  e.respondWith(fetch(r).then(res => {
    if (res.status === 0) return res;
    const h = new Headers(res.headers);
    h.set("Cross-Origin-Embedder-Policy", "require-corp");
    h.set("Cross-Origin-Opener-Policy", "same-origin");
    h.set("Cross-Origin-Resource-Policy", "cross-origin");
    return new Response(res.body, { status: res.status, statusText: res.statusText, headers: h });
  }));
});
"""

COI_LOAD = """<script>
  // real threads: start once the page is cross-origin isolated (headers from the host, or coi-sw.js)
  if (self.crossOriginIsolated) document.write('<script src="game.js"><\\/script>');
  else if (navigator.serviceWorker && window.isSecureContext) {
    status.textContent = "Setting up threads…";
    navigator.serviceWorker.register("coi-sw.js").then(() => navigator.serviceWorker.ready).then(() => {
      if (sessionStorage.getItem("uewCoi") === location.href) status.textContent = "This host blocks the isolation real threads need; rebuild with cooperative threads.";
      else { sessionStorage.setItem("uewCoi", location.href); location.reload(); }
    });
  } else status.textContent = "Real threads need https (or localhost) to run.";
</script>
"""


PUBLISH_STATUS = "Compilando…"


def publish_shell(web, html):
    """published build: one plain status line while everything loads, the recorded shaders compiled up front
    (uew_warm.js + shaderpack.json) and every game file downloaded before the game starts (uew_files.js uewPreloadAll).
    shaderpack.json / bootplan.txt recorded with ?record=1 are kept beside the web folder and copied in"""
    for n in ("shaderpack.json", "bootplan.txt"):
        src = web.parent / n
        if src.is_file():
            shutil.copyfile(src, web / n)
    shutil.copyfile(RUNTIME / "web" / "uew_warm.js", web / "uew_warm.js")
    s = PUBLISH_STATUS
    for a, b in [('#status::before { content: "UnityKit";', '#status::before { content: none;'),
                 ('<div id="status">Loading…</div>', f'<div id="status">{s}</div>\n<script src="uew_warm.js"></script>'),
                 ('status.textContent = `Loading code ${Math.round(got / 1048576)} MB`;', f'status.textContent = "{s}";'),
                 ('status.textContent = "Compiling…";', f'status.textContent = "{s}";'),
                 ('status.textContent = "Setting up threads…";', f'status.textContent = "{s}";'),
                 ('setStatus: t => { if (t) status.textContent = t; },', 'setStatus: t => {},\n    uewPreloadAll: true,')]:
        if a in html:
            html = html.replace(a, b)
    return html


def write_shell(web, args, title="Game", size=(1280, 720), save="", part_mb=24, show_fps=False, async_shaders=True, exe=None, debug_panel=True,
                placeholders=False, cache_mb=320, gpu_mb=2048, threads="coop", seed=None, tiers=None, publish=False):
    """index.html for a web build; game.wasm is cut into parts when it is too big for static hosts"""
    import json
    wasm = web / "game.wasm"
    for old in web.glob("game.wasm.*"):
        old.unlink()
    parts = []
    if wasm.stat().st_size > part_mb << 20:
        data = wasm.read_bytes()
        step = part_mb << 20
        for i in range(0, len(data), step):
            (web / f"game.wasm.{i // step}").write_bytes(data[i:i + step])
            parts.append(f"game.wasm.{i // step}")
        wasm.unlink()
    from .icon import write_favicon
    icon = write_favicon(web, exe) or "data:,"
    # splash.png / .jpg / .webp in the build folder: shown while the game loads (the page shows nothing when there is none)
    for old_splash in web.glob("splash.*"):
        old_splash.unlink()
    splash = next((web.parent / n for n in ("splash.png", "splash.jpg", "splash.webp") if (web.parent / n).is_file()), None)
    if splash:
        # always served as splash.png (the page names it so); browsers go by the bytes, so a JPEG or WebP shows too
        shutil.copyfile(splash, web / "splash.png")
    html = (SHELL.replace("__ICON__", icon).replace("__TITLE__", title).replace("__W__", str(size[0])).replace("__H__", str(size[1]))
            .replace("__PARTS__", json.dumps(parts)).replace("__ARGS__", json.dumps(args)).replace("__SAVE__", json.dumps(save)).replace("__SEED__", json.dumps(seed or {})).replace("__TIERS__", json.dumps(tiers or {}))
            .replace("__FPS__", "true" if show_fps else "false")
            .replace("__ASYNC__", "true" if async_shaders else "false")
            .replace("__DEBUG__", "true" if debug_panel else "false").replace("__PLACEHOLDERS__", "true" if placeholders else "false")
            .replace("__CACHEMB__", str(int(cache_mb))).replace("__GPUMB__", str(int(gpu_mb))))
    if threads == "real":
        html = html.replace('<script src="game.js"></script>\n', COI_LOAD)
        (web / "coi-sw.js").write_text(COI_SW, encoding="utf-8")
    elif (web / "coi-sw.js").exists():
        (web / "coi-sw.js").unlink()
    if publish:
        html = publish_shell(web, html)
    (web / "index.html").write_text(html, encoding="utf-8")
    # Cloudflare Pages reads this; other hosts ignore it
    (web / "_headers").write_text("\n".join([
        "/*", "  Cross-Origin-Opener-Policy: same-origin", "  Cross-Origin-Embedder-Policy: require-corp", "",
        "/game.wasm*", "  Content-Type: application/wasm", "",
        "/data/*", "  Content-Type: application/octet-stream", "  Cache-Control: public, max-age=3600, must-revalidate", ""]),
        encoding="utf-8")


EMBED_JS = """<script>
  // single-file build: the code and game files are in this page; each piece becomes a Blob (kept outside the script heap)
  (() => {
    const dec = s => Uint8Array.fromBase64 ? Uint8Array.fromBase64(s) : Uint8Array.from(atob(s), ch => ch.charCodeAt(0));
    const parts = new Map(), wasm = [];
    let index = "";
    for (const el of [...document.querySelectorAll('script[type="application/x-uew"]')]) {
      const n = el.dataset.n, t = el.textContent;
      el.remove();
      if (n == "index") index = t;
      else if (n.startsWith("wasm.")) wasm[+n.slice(5)] = new Blob([dec(t)]);
      else parts.set(n, new Blob([dec(t)]));
    }
    Module.uewEmbed = { index, part: n => parts.get(n) };
    Module.instantiateWasm = (imports, done) => {
      status.textContent = "Compiling…";
      const code = new Response(new Blob(wasm).stream().pipeThrough(new DecompressionStream("gzip")), { headers: { "Content-Type": "application/wasm" } });
      WebAssembly.instantiateStreaming(code, imports).then(r => { wasm.length = 0; done(r.instance, r.module); })
        .catch(e => { status.textContent = "Failed to load: " + e.message; });
      return {};
    };
  })();
</script>
"""


def write_single_file(web, dest, log=print, chunk_mb=16):
    """one .html holding the whole web build (code and game files), for opening straight from disk with no server.
    Only for cooperative-thread builds: real threads need cross-origin isolation, which a file:// page can't have."""
    import base64
    import gzip
    web, dest = Path(web), Path(dest)
    html = (web / "index.html").read_text(encoding="utf-8")
    if "game.js" not in html:
        raise RuntimeError("not a web build: " + str(web))
    ico = web / "favicon.ico"
    if ico.exists():
        html = html.replace('href="favicon.ico"', 'href="data:image/x-icon;base64,' + base64.b64encode(ico.read_bytes()).decode() + '"')
    parts = sorted(web.glob("game.wasm.*"), key=lambda p: int(p.suffix[1:]))
    code = b"".join(p.read_bytes() for p in parts) if parts else (web / "game.wasm").read_bytes()
    data = web / "data"
    js = (web / "game.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
    i = html.index('<script src="game.js"></script>')
    tmp = dest.with_suffix(".tmp")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write(html[:i])

        def put(name, b):
            f.write(f'<script type="application/x-uew" data-n="{name}">')
            f.write(base64.b64encode(b).decode("ascii"))
            f.write("</script>\n")
        z = gzip.compress(code, 6)
        step = chunk_mb << 20
        for k in range(0, len(z), step):
            put(f"wasm.{k // step}", z[k:k + step])
        if (data / "index.txt").exists():
            # script text isn't entity-decoded; only "</script" would end it early
            f.write('<script type="application/x-uew" data-n="index">' + (data / "index.txt").read_text(encoding="utf-8")
                    .replace("</script", "<\\/script") + "</script>\n")
            for p in sorted(data.iterdir()):
                if p.name != "index.txt":
                    put(p.name, p.read_bytes())
        f.write(EMBED_JS)
        f.write("<script>\n" + js + "\n</script>\n")
        f.write(html[i + len('<script src="game.js"></script>'):])
    tmp.replace(dest)
    mb = dest.stat().st_size / 1048576
    log(f"single file: {dest} ({mb:.0f} MB; code {len(code) / 1048576:.0f} MB, {len(z) / 1048576:.0f} MB compressed)")
    if mb > 1500:
        log("note: browsers may not open a page this big; single-file builds suit smaller games")
    return dest


def mem_budget_mb():
    """RAM the compile jobs may share (see resources.plan; UEW_BUILD_MB overrides)"""
    return resources.plan()["budget_mb"]


def run_jobs(jobs, what, progress=nop_progress):
    """jobs: (name, cmd, env, estimated MB). Biggest first, as many at once as the cores and the memory budget allow.
    Progress is reported by estimated size, which tracks compile time."""
    import tempfile
    pending = sorted(jobs, key=lambda j: -j[3])
    workers = resources.plan()["compile_jobs"]
    budget = mem_budget_mb()
    running, used = [], 0
    total = sum(j[3] for j in jobs) or 1
    done = 0
    started, times = {}, []
    failed = []
    progress(what, 0, total)
    try:
        while pending or running:
            while pending and len(running) < workers and (not running or used + pending[0][3] <= budget):
                name, cmd, env, mb = pending.pop(0)
                log_f = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
                running.append((subprocess.Popen(cmd, env=env, stdout=log_f, stderr=subprocess.STDOUT, **resources.proc_flags()), name, mb, log_f))
                started[name] = time.time()
                used += mb
            time.sleep(0.05)
            for job in running[:]:
                p, name, mb, log_f = job
                if p.poll() is None:
                    continue
                running.remove(job)
                times.append((time.time() - started[name], name))
                used -= mb
                done += mb
                progress(what, done, total)
                if p.returncode:
                    log_f.seek(0)
                    failed.append((name, cmd, env, mb, log_f.read()))
                log_f.close()
        # a clang crash under load (out of memory with many jobs at once, or an optimizer bug on one function) is
        # retried alone, then at lower optimization, before the build gives up
        for name, cmd, env, mb, first_log in failed:
            last = first_log
            for opt_flag in (None, "-O1", "-O0"):
                c = list(cmd) if opt_flag is None else [opt_flag if a in ("-O2", "-O3", "-Os", "-Oz") else a for a in cmd]
                r = subprocess.run(c, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                   **resources.proc_flags())
                # a .bat wrapper (emcc.bat) can exit 0 after a compile error: trust the object file, not the code
                out_o = c[c.index("-o") + 1] if "-o" in c else None
                if r.returncode == 0 and (out_o is None or Path(out_o).exists()):
                    print(f"{what}: {name} compiled on retry" + (f" at {opt_flag}" if opt_flag else " (alone)"))
                    break
                last = r.stdout
            else:
                head = "\n".join(l for l in last.splitlines()[:25] if l.strip())
                raise RuntimeError(f"{what} failed on {name}:\n{head}\n...\n{last[-1500:]}")
    finally:
        for p, *_ in running:
            p.kill()
        # developer hook: UEW_TIMES=<file> records how long each job took (slowest first)
        if os.environ.get("UEW_TIMES") and times:
            Path(os.environ["UEW_TIMES"]).write_text("".join(f"{t:8.1f} {n}\n" for t, n in sorted(times, reverse=True)), encoding="utf-8")


# emscripten ports the runtime links (native stand-ins for game DLLs); fetched into the emsdk cache on first use
PORTS = ["-sUSE_OGG=1", "-sUSE_VORBIS=1"]


def build_wasm(out, log=print, opt="-O2", mem_mb=None, embed=True, node_fs=False, threads="coop", renderer="webgpu",
               game_root=None, exe_rel=None, title=None, size=(1280, 720), part_mb=16, compress=False, names=False, progress=nop_progress, video_height=0, video_mode="fast",
               wasm_opt=False, game_args=None, quality=None, simd=True, show_fps=False, async_shaders=True, debug_panel=True, backend=None,
               placeholders=False, aes_key=None, mem_limit_gb=8, single_file=False, web_name="web", replace_files=None, memory64=False, publish=False):
    """aes_key: the game's pak key (32 bytes); encrypted paks are checked against it (a wrong key fails the build) and
    older-format ones are packaged decrypted, so they compress.
    wasm_opt: also run Binaryen over the linked module. It trims ~10% off the size but needs roughly 20x the
    module size in RAM (11 GB for a 550 MB game), so it is off unless asked for.
    memory64: a wasm64 module, for more than ~3.5 GB of game memory (the generated code is compiled again for it)."""
    if renderer not in ("webgpu", "webgl2"):
        raise ValueError("renderer must be webgpu or webgl2")
    if threads not in ("coop", "real"):
        raise ValueError("threads must be coop or real")
    if threads == "real" and renderer != "webgpu":
        raise ValueError("real threads need the WebGPU renderer (WebGL only works from the page's own thread)")
    if single_file and threads == "real":
        raise ValueError("a single-file build can't use real threads (a page opened from disk can't be cross-origin isolated); use --threads coop")
    if single_file:
        compress = True
    out = Path(out)
    mt = threads == "real"
    # real threads compile every file differently (shared memory, atomics), so their objects are kept apart
    # developer hook: UEW_LTO=thin builds with ThinLTO (small lifted functions inlined across files) into its own objects
    lto = os.environ.get("UEW_LTO") == "thin"
    obj = out / (("wobj_mt" if mt else "wobj") + ("_lto" if lto else "") + ("64" if memory64 else ""))
    obj.mkdir(exist_ok=True)
    env, emcc, _ = emsdk_env()
    # simd: wasm SIMD (every current browser) lets clang turn the emulated SSE lanes into real vector ops
    cflags = [opt, "-w", "-mtail-call", *(["-msimd128"] if simd else []), "-sSUPPORT_LONGJMP=wasm", "-DUEW_WEB_GPU", f"-I{RUNTIME}", f"-I{out / 'gen'}", "-D_CRT_SECURE_NO_WARNINGS", "-fno-strict-aliasing"]
    # developer hook: extra compiler flags for every file (e.g. -DUEW_STORE_CHECK for a store-checking debug build)
    cflags += os.environ.get("UEW_EXTRA_CFLAGS", "").split()
    if renderer == "webgpu":
        cflags.append("-DUEW_WEBGPU")
    if memory64:
        cflags.append("-sMEMORY64=1")
    if mt:
        cflags += ["-pthread", "-DUEW_THREADS"]
    if lto:
        cflags.append("-flto=thin")
    # generated code only depends on rt.h/sse.h and the opt level; the runtime is always rebuilt (it is small)
    stamp = obj / "flags.txt"
    key = " ".join(cflags)
    if not stamp.exists() or stamp.read_text() != key:
        for o in obj.glob("*.o"):
            o.unlink()
        stamp.write_text(key)
    newest_h = max((RUNTIME / n).stat().st_mtime for n in ("rt.h", "sse.h"))
    bound = refresh_thunks(out / "gen")
    if bound:
        log(f"{bound} imports bound to runtime functions added since the lift")
    gen = sorted((out / "gen").glob("*.c"))
    for o in obj.glob("*.o"):
        if not (out / "gen" / (o.stem + ".c")).exists() and not (RUNTIME / (o.stem + ".c")).exists():
            o.unlink()

    # developer hook: UEW_HOT_LIST=<file> names files (stems, one per line) compiled at UEW_HOT_OPT (default -O2) instead
    # of the global level. Kept apart from flags.txt so the rest of the objects stay valid; hot_opt.txt records what
    # each listed object was built with, and a file entering or leaving the list is recompiled
    hot_list, hot_opt = set(), os.environ.get("UEW_HOT_OPT", "-O2")
    if os.environ.get("UEW_HOT_LIST") and Path(os.environ["UEW_HOT_LIST"]).exists():
        hot_list = {l.split("#")[0].strip() for l in Path(os.environ["UEW_HOT_LIST"]).read_text(encoding="utf-8").splitlines()} - {""}
    hot_stamp = obj / "hot_opt.txt"
    hot_prev = dict(l.split("\t", 1) for l in hot_stamp.read_text(encoding="utf-8").splitlines() if "\t" in l) if hot_stamp.exists() else {}
    hot_want = {n: hot_opt for n in hot_list}
    hot_changed = {n for n in set(hot_prev) | set(hot_want) if hot_prev.get(n) != hot_want.get(n)}
    if hot_list:
        log(f"hot files at {hot_opt}: {len(hot_list)} ({len(hot_changed)} changed)")

    def file_flags(p):
        return [hot_opt if (a == opt and p.stem in hot_list) else a for a in cflags]

    def stale(p):
        o = obj / (p.stem + ".o")
        return not o.exists() or o.stat().st_mtime < max(p.stat().st_mtime, newest_h) or p.stem in hot_changed
    gen_srcs = [p for p in gen if stale(p)]
    srcs = gen_srcs + sorted(RUNTIME.glob("*.c"))
    log(f"{len(gen_srcs)} of {len(gen)} game files to recompile" + (" (everything is up to date)" if not gen_srcs else
        " (all: first build, new compiler flags, or rt.h/sse.h changed)" if len(gen_srcs) == len(gen) else
        "; the rest are reused"))
    t0 = time.time()
    # generated files go straight to clang with emcc's own flags, skipping emcc's per-file startup
    clang = Path(emcc).parents[1] / "bin" / ("clang.exe" if os.name == "nt" else "clang")
    import shlex
    em = shlex.split(resources.run([emcc, "--cflags", *cflags], env=env, capture_output=True, text=True).stdout)
    direct = clang.exists() and em
    # the debug panel and what it drives (UE console enabler, game speed, call tracing) are only built in when wanted, so
    # a build without them carries none of that code (nothing for a game's anti-cheat to find)
    debug_defs = ["-DUEW_DEBUG_TOOLS"] if debug_panel else []
    exports = ["_main", "_uew_ctx_start", "_uew_threads", "_uew_dynhot"] + (["_uew_set_trace", "_uew_set_speed", "_uew_ue_console", "_uew_d3d9_trace", "_uew_mem_base"] if debug_panel else [])
    jobs = []
    for src in srcs:
        o = str(obj / (src.stem + ".o"))
        # peak clang memory measured on generated files: ~175 MB plus ~60 MB per MB of source
        mb = 190 + 62 * src.stat().st_size / 1048576
        ff = file_flags(src)
        if direct and src in gen_srcs:
            jobs.append((src.name, [str(clang), *em, *(f for f in ff if not f.startswith("-s")), "-c", str(src), "-o", o], env, mb))
        else:
            jobs.append((src.name, [emcc, *ff, *PORTS, *debug_defs, "-c", str(src), "-o", o], env, mb + 200))
    run_jobs(jobs, "wasm compile", progress)
    hot_stamp.write_text("".join(f"{n}\t{v}\n" for n, v in sorted(hot_want.items())), encoding="utf-8")
    progress("link", 0, 0)
    web = out / web_name
    web.mkdir(exist_ok=True)
    orsp = out / "emlink.rsp"
    orsp.write_text("\n".join(f'"{p.as_posix()}"' for p in obj.glob("*.o")), encoding="utf-8")
    link = [emcc, opt if wasm_opt else "-O1", *(["-flto=thin", "-Wl,--lto-O2", f"-Wl,--thinlto-jobs={resources.plan()['compile_jobs']}"] if lto else []), "-mtail-call", *(["-msimd128"] if simd else []), f"@{orsp}", "-o", str(web / "game.js"),
            "-sALLOW_MEMORY_GROWTH=1", "-sALLOW_TABLE_GROWTH=1", "-sINITIAL_MEMORY=64MB", f"-sMAXIMUM_MEMORY={'16GB' if memory64 else '4GB'}", "-sSTACK_SIZE=16MB", "-sENVIRONMENT=web,node",
            "-sEXIT_RUNTIME=1", "-sMODULARIZE=0", "-sINVOKE_RUN=1", *PORTS,
            "-sMIN_WEBGL_VERSION=2", "-sMAX_WEBGL_VERSION=2", "-sSUPPORT_LONGJMP=wasm", "-sJSPI", "-sJSPI_EXPORTS=['uew_ctx_start']", "-sEXPORTED_FUNCTIONS=" + ",".join(exports)]
    if memory64:
        link.append("-sMEMORY64=1")
    libs = [RUNTIME / "web" / "uew_host.js"] + ([RUNTIME / "web" / "uew_webgpu.js"] if renderer == "webgpu" else [])
    for lib in libs:
        link += ["--js-library", str(lib)]
    # the JS functions' signatures, from their C prototypes: emscripten then hands them pointers as plain numbers
    from . import jssig
    _, unsigned = jssig.write(RUNTIME, libs, out / "uew_sigs.js")
    if unsigned:
        log(f"note: no C prototype for JS functions {', '.join(unsigned)} (left without a signature)")
    link += ["--js-library", str(out / "uew_sigs.js")]
    if mt:
        # one worker per core is started with the page (the scheduler's carriers), so none has to load mid-game
        link += ["-pthread", "-sPTHREAD_POOL_SIZE=Math.min(4,(globalThis.navigator&&navigator.hardwareConcurrency)||4)",
                 "-sPTHREAD_POOL_SIZE_STRICT=0"]
        link[link.index("-sENVIRONMENT=web,node")] = "-sENVIRONMENT=web,worker,node"
    if names:
        link.append("--profiling-funcs")
    # developer hook: UEW_SYMMAP=1 writes game.js.symbols (function index -> name) without adding names to the wasm
    if os.environ.get("UEW_SYMMAP"):
        link.append("--emit-symbol-map")
    if game_root:
        embed = False
        link += ["--pre-js", str(RUNTIME / "web" / "uew_files.js"), "--pre-js", str(RUNTIME / "web" / "uew_save.js"), *(["--pre-js", str(RUNTIME / "web" / "uew_debug.js")] if debug_panel else []), "-lidbfs.js",
                 "-sFORCE_FILESYSTEM=1"]
        if backend:
            link += ["--pre-js", str(RUNTIME / "web" / "backends" / BACKENDS[backend]["script"])]
    if node_fs:
        link = [x for x in link if not x.startswith("-sENVIRONMENT=")] + ["-sNODERAWFS=1", "-sENVIRONMENT=node"]
    elif embed:
        link += ["--embed-file", f"{out / 'image.bin'}@image.bin"]
    r = resources.run(link, env=env, capture_output=True, text=True)
    progress("link", 1, 1)
    if r.returncode:
        errs = [l for l in r.stderr.splitlines() if "error" in l.lower() and len(l) < 600]
        raise RuntimeError("emcc link failed:\n" + "\n".join(errs[:20] or [r.stderr[-3000:]]))
    wasm_mb = (web / "game.wasm").stat().st_size / 1e6
    # browsers refuse modules over 1 GiB (V8's limit)
    wasm_bytes = (web / "game.wasm").stat().st_size
    if wasm_bytes > 1 << 30:
        log(f"warning: the code is {wasm_bytes / 1048576:.0f} MiB, over the 1024 MiB browsers accept; rebuild with --opt -Os "
            "(and --wasm-opt if there is enough memory) to make it smaller")
    elif wasm_bytes > 900 << 20:
        log(f"note: the code is {wasm_bytes / 1048576:.0f} MiB, close to the 1024 MiB browsers accept")
    if game_root:
        from .package import package
        replace = {}
        if aes_key:
            from .upak import decrypt_paks
            replace = decrypt_paks(game_root, aes_key, out, log=log, progress=progress)
        if video_height:
            from .media import shrink
            replace.update(shrink(game_root, Path(game_root) / exe_rel, out, video_height, video_mode, log=log, progress=progress, key=aes_key))
        # UnityWasm: files served in place of the game's own (a rewritten boot.config), by path under the game folder
        replace.update(replace_files or {})
        package(game_root, web, extra={"/image.bin": out / "image.bin"}, part_mb=part_mb, compress=compress, log=log, progress=progress,
                replace=replace)
        save = "/save/" + re.sub(r"[^A-Za-z0-9_-]", "", Path(exe_rel).stem)
        if game_args is None:
            game_args = default_args(Path(game_root) / exe_rel)
        if backend:
            game_args = [*game_args, *BACKENDS[backend]["args"](Path(exe_rel))]
        args = ["--image", "/image.bin", "--root", "/game", "--save", save, "--exe", exe_rel, *game_args]
        guest = mem_mb or json.loads((out / "options.json").read_text()).get("mem_mb", 3072) if (out / "options.json").exists() else (mem_mb or 3072)
        cache_mb, gpu_mb = memory_split(mem_limit_gb, guest)
        log(f"memory limit {mem_limit_gb} GB: {guest} MB game memory, {cache_mb} MB download cache, {gpu_mb} MB video memory")
        write_shell(web, args, title or Path(exe_rel).stem, size, save, show_fps=show_fps, async_shaders=async_shaders,
                    exe=Path(game_root) / exe_rel, debug_panel=debug_panel, placeholders=placeholders, cache_mb=cache_mb, gpu_mb=gpu_mb,
                    threads=threads, seed=quality_files(exe_rel, quality), tiers=ue3_tier_files(game_root, exe_rel), publish=publish)
        if single_file:
            name = re.sub(r'[<>:"/\\|?*]', "", title or Path(exe_rel).stem).strip() or "game"
            write_single_file(web, out / "single" / f"{name}.html", log=log)
    log(f"wasm build: {web} ({renderer}, {len(srcs)} files compiled, {time.time() - t0:.1f}s, {wasm_mb:.1f} MB wasm)")
    return web


def msvc_env(arch="x64"):
    vswhere = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft Visual Studio/Installer/vswhere.exe"
    path = resources.run([str(vswhere), "-latest", "-products", "*", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                           "-property", "installationPath"], capture_output=True, text=True).stdout.strip().splitlines()[0]
    bat = Path(path) / f"VC/Auxiliary/Build/vcvars{'64' if arch == 'x64' else '32'}.bat"
    comspec = os.environ.get("ComSpec", r"C:\Windows\System32\cmd.exe")
    out = resources.run(f'"{comspec}" /d /s /c "call "{bat}" >nul && set"', capture_output=True, text=True).stdout
    env = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k.upper()] = v
    if "VCTOOLSINSTALLDIR" not in env:
        raise RuntimeError("couldn't set up the MSVC environment")
    return env


def tool(env, name):
    p = shutil.which(name, path=env.get("PATH"))
    if not p:
        raise RuntimeError(f"{name} not found")
    return p


def build_native(out, log=print, debug=False, progress=nop_progress):
    out = Path(out)
    obj = out / "obj"
    obj.mkdir(exist_ok=True)
    env = msvc_env()
    gen = sorted((out / "gen").glob("*.c"))
    stale = [p for p in gen if not (obj / (p.stem + ".obj")).exists() or (obj / (p.stem + ".obj")).stat().st_mtime < p.stat().st_mtime]
    if (out / "gen" / "funcs.h").exists() and any((obj / (p.stem + ".obj")).exists() for p in gen):
        newest_h = max((RUNTIME / n).stat().st_mtime for n in ("rt.h", "sse.h"))
        stale = [p for p in gen if p in stale or (obj / (p.stem + ".obj")).stat().st_mtime < newest_h]
    for o in obj.glob("*.obj"):
        if not (out / "gen" / (o.stem + ".c")).exists():
            o.unlink()
    srcs = stale + sorted(RUNTIME.glob("*.c"))
    flags = ["/nologo", "/c", "/O1" if not debug else "/Od", "/W0", "/bigobj",
             f"/I{RUNTIME}", f"/I{out / 'gen'}", f"/Fo{obj}\\", "/D_CRT_SECURE_NO_WARNINGS", "/std:c11"]
    if debug:
        flags.append("/Z7")
    t0 = time.time()
    cl = tool(env, "cl")
    run_jobs([(p.name, [cl, *flags, str(p)], env, 80 + 40 * p.stat().st_size / 1048576) for p in srcs], "native compile", progress)
    progress("native link", 0, 0)
    exe = out / "native.exe"
    lrsp = out / "link.rsp"
    lrsp.write_text("\n".join(f'"{p}"' for p in obj.glob("*.obj")), encoding="utf-8")
    r = resources.run([tool(env, "link"), "/nologo", f"/OUT:{exe}", "/STACK:268435456", f"/MAP:{out / 'native.map'}", f"@{lrsp}"],
                       env=env, capture_output=True, text=True)
    progress("native link", 1, 1)
    if r.returncode:
        raise RuntimeError("link failed:\n" + r.stdout[-2000:])
    log(f"native build: {exe} ({len(stale)} generated files rebuilt, {time.time() - t0:.1f}s)")
    return exe
