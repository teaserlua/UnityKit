"""Reads .NET assemblies (ECMA-335 metadata, no dependencies) and reports what will break under IL2CPP/WebGL.

The Unity WebGL rebuild keeps a game's original DLLs, so problems in them only show up after a long import. This finds
them first:
  * native functions ([DllImport]) with their C signatures (also used to write correctly typed stubs);
  * APIs that don't exist or don't work in an AOT, single-threaded browser build;
  * assembly references that nothing in the folder provides (Unity unloads such an assembly as "broken").

    python -m unitykit.managed <Managed folder or .dll>"""
from __future__ import annotations

import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path


class NotManaged(Exception):
    pass


@dataclass
class PInvoke:
    name: str            # entry point
    module: str
    ret: str             # C types
    params: list
    by_value_struct: bool = False


@dataclass
class Assembly:
    path: Path
    name: str = ""
    refs: list = field(default_factory=list)          # referenced assembly names
    types: set = field(default_factory=set)           # referenced type full names
    members: set = field(default_factory=set)         # "Type::Member" references
    pinvokes: list = field(default_factory=list)


# column kinds: int = fixed bytes; "S"/"G"/"B" heaps; ("T", n) table index; ("C", bits, tables) coded index
_TDOR = ("C", 2, (2, 1, 27))
_HASCONST = ("C", 2, (4, 8, 23))
_HASCA = ("C", 5, (6, 4, 1, 2, 8, 9, 10, 0, 14, 23, 20, 17, 26, 27, 32, 35, 38, 39, 40, 42, 44, 43))
_SCHEMA = {
    0: (2, "S", "G", "G", "G"), 1: (("C", 2, (0, 26, 35, 1)), "S", "S"),
    2: (4, "S", "S", _TDOR, ("T", 4), ("T", 6)), 3: (("T", 4),), 4: (2, "S", "B"), 5: (("T", 6),),
    6: (4, 2, 2, "S", "B", ("T", 8)), 7: (("T", 8),), 8: (2, 2, "S"), 9: (("T", 2), _TDOR),
    10: (("C", 3, (2, 1, 26, 6, 27)), "S", "B"), 11: (2, _HASCONST, "B"),
    12: (_HASCA, ("C", 3, (-1, -1, 6, 10, -1)), "B"), 13: (("C", 1, (4, 8)), "B"), 14: (2, ("C", 2, (2, 6, 32)), "B"),
    15: (2, 4, ("T", 2)), 16: (4, ("T", 4)), 17: ("B",), 18: (("T", 2), ("T", 20)), 19: (("T", 20),), 20: (2, "S", _TDOR),
    21: (("T", 2), ("T", 23)), 22: (("T", 23),), 23: (2, "S", "B"), 24: (2, ("T", 6), ("C", 1, (20, 23))),
    25: (("T", 2), ("C", 1, (6, 10)), ("C", 1, (6, 10))), 26: ("S",), 27: ("B",),
    28: (2, ("C", 1, (4, 6)), "S", ("T", 26)), 29: (4, ("T", 4)), 30: (4, 4), 31: (4,),
    32: (4, 2, 2, 2, 2, 4, "B", "S", "S"), 33: (4,), 34: (4, 4, 4), 35: (2, 2, 2, 2, 4, "B", "S", "S", "B"),
}

_PRIM = {1: "void", 2: "int32_t", 3: "uint16_t", 4: "int8_t", 5: "uint8_t", 6: "int16_t", 7: "uint16_t", 8: "int32_t",
         9: "uint32_t", 10: "int64_t", 11: "uint64_t", 12: "float", 13: "double", 0x18: "intptr_t", 0x19: "uintptr_t"}


def _cli_spans(data: bytes) -> dict:
    """metadata stream name -> (file offset, size)"""
    try:
        if data[:2] != b"MZ":
            raise NotManaged
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe:pe + 4] != b"PE\0\0":
            raise NotManaged
        nsec, optsz = struct.unpack_from("<H", data, pe + 6)[0], struct.unpack_from("<H", data, pe + 20)[0]
        opt = pe + 24
        dirs = opt + (112 if struct.unpack_from("<H", data, opt)[0] == 0x20B else 96)
        cli = struct.unpack_from("<I", data, dirs + 14 * 8)[0]
        secs = [struct.unpack_from("<IIII", data, opt + optsz + i * 40 + 8) for i in range(nsec)]
    except struct.error:
        raise NotManaged from None

    def off(rva):
        for vs, va, rs, ro in secs:
            if va <= rva < va + max(vs, rs):
                return rva - va + ro
        raise NotManaged
    if not cli:
        raise NotManaged
    md = off(struct.unpack_from("<I", data, off(cli) + 8)[0])
    if data[md:md + 4] != b"BSJB":
        raise NotManaged
    p = md + 16 + struct.unpack_from("<I", data, md + 12)[0]
    n = struct.unpack_from("<H", data, p + 2)[0]
    p += 4
    streams = {}
    for _ in range(n):
        o, sz = struct.unpack_from("<II", data, p)
        e = data.index(b"\0", p + 8)
        streams[data[p + 8:e].decode("ascii", "replace")] = (md + o, sz)
        p = p + 8 + ((e - p - 8) // 4 + 1) * 4
    return streams


def _cli_metadata(data: bytes) -> dict:
    return {n: data[o:o + sz] for n, (o, sz) in _cli_spans(data).items()}


class _Tables:
    def __init__(self, streams):
        t = streams.get("#~") or streams.get("#-")
        if not t:
            raise NotManaged
        self.strings, self.blob = streams.get("#Strings", b""), streams.get("#Blob", b"")
        heap, valid = t[6], struct.unpack_from("<Q", t, 8)[0]
        p, self.rows = 24, [0] * 64
        for i in range(64):
            if valid >> i & 1:
                self.rows[i] = struct.unpack_from("<I", t, p)[0]
                p += 4
        if heap & 0x40:
            p += 4
        w = {"S": 4 if heap & 1 else 2, "G": 4 if heap & 2 else 2, "B": 4 if heap & 4 else 2}

        def width(c):
            if isinstance(c, int):
                return c
            if isinstance(c, str):
                return w[c]
            if c[0] == "T":
                return 4 if self.rows[c[1]] > 0xFFFF else 2
            return 4 if max((self.rows[x] for x in c[2] if x >= 0), default=0) >= 1 << (16 - c[1]) else 2
        self.cols, self.start, self.size, self.data = {}, {}, {}, t
        for i in sorted(_SCHEMA):           # tables after 35 aren't needed and come last
            ws = [width(c) for c in _SCHEMA[i]]
            self.cols[i], self.start[i], self.size[i] = ws, p, sum(ws)
            p += sum(ws) * self.rows[i]

    def row(self, table, idx):              # 1-based
        if not 1 <= idx <= self.rows[table]:
            return None
        p, out = self.start[table] + (idx - 1) * self.size[table], []
        for w in self.cols[table]:
            out.append(int.from_bytes(self.data[p:p + w], "little"))
            p += w
        return out

    def all(self, table):
        return (self.row(table, i) for i in range(1, self.rows[table] + 1))

    def s(self, off):
        e = self.strings.find(b"\0", off)
        return self.strings[off:e if e >= 0 else None].decode("utf-8", "replace")

    def b(self, off):
        n, p = _uint(self.blob, off)
        return self.blob[p:p + n]


def _uint(b, p):
    x = b[p]
    if not x & 0x80:
        return x, p + 1
    if not x & 0x40:
        return (x & 0x3F) << 8 | b[p + 1], p + 2
    return (x & 0x1F) << 24 | b[p + 1] << 16 | b[p + 2] << 8 | b[p + 3], p + 4


def _type_name(t, coded):
    """full name of a TypeDefOrRef (TypeSpecs have none)"""
    tag, idx = coded & 3, coded >> 2
    if tag > 1:
        return ""
    r = t.row((2, 1)[tag], idx)
    if not r:
        return ""
    return (t.s(r[2]) + "." if r[2] else "") + t.s(r[1])


def _enum_type(t, coded):
    """the C type of an enum defined in this assembly, else None"""
    if coded & 3:
        return None
    i = coded >> 2
    r = t.row(2, i)
    if not r or _type_name(t, r[3]) != "System.Enum":
        return None
    nxt = t.row(2, i + 1)
    for f in range(r[4], nxt[4] if nxt else t.rows[4] + 1):
        fr = t.row(4, f)
        if fr and not fr[0] & 0x10:         # the instance field value__
            sig = t.b(fr[2])
            return _PRIM.get(sig[1]) if len(sig) > 1 else None
    return "int32_t"


def _sig_type(t, b, p):
    """-> (C type, next position, struct passed by value)"""
    e = b[p]
    p += 1
    while e in (0x1F, 0x20):                # custom modifiers
        _, p = _uint(b, p)
        e = b[p]
        p += 1
    if e in (0x10, 0x0F, 0x1D, 0x45):       # byref, pointer, array, pinned
        _, p, _ = _sig_type(t, b, p)
        return "void*", p, False
    if e in _PRIM:
        return _PRIM[e], p, False
    if e in (0x11, 0x12):
        c, p = _uint(b, p)
        if e == 0x12:
            return "void*", p, False
        n = _enum_type(t, c)
        return (n, p, False) if n else ("void*", p, True)
    if e in (0x13, 0x1E):
        _, p = _uint(b, p)
        return "void*", p, False
    if e == 0x15:                           # generic instance
        p += 1
        _, p = _uint(b, p)
        n, p = _uint(b, p)
        for _ in range(n):
            _, p, _ = _sig_type(t, b, p)
        return "void*", p, False
    if e == 0x14:                           # multi-dimensional array
        _, p, _ = _sig_type(t, b, p)
        _, p = _uint(b, p)
        for _ in range(2):
            n, p = _uint(b, p)
            for _ in range(n):
                _, p = _uint(b, p)
        return "void*", p, False
    if e == 0x1B:                           # function pointer
        _, _, _, p = _method_sig(t, b, p)
    return "void*", p, False                # (also string, object, typedref)


def _method_sig(t, b, p=0):
    cc = b[p]
    p += 1
    if cc & 0x10:
        _, p = _uint(b, p)
    n, p = _uint(b, p)
    ret, p, sv = _sig_type(t, b, p)
    ps = []
    for _ in range(n):
        ct, p, v = _sig_type(t, b, p)
        ps.append(ct)
        sv = sv or v
    return ret, ps, sv, p


def read(path) -> Assembly:
    path = Path(path)
    t = _Tables(_cli_metadata(path.read_bytes()))
    a = Assembly(path, path.stem)
    r = t.row(32, 1)
    if r:
        a.name = t.s(r[7])
    a.refs = [t.s(r[6]) for r in t.all(35)]
    trefs = [None]
    for r in t.all(1):
        trefs.append((t.s(r[2]) + "." if r[2] else "") + t.s(r[1]))
    a.types = {x for x in trefs if x}
    for r in t.all(10):
        parent = r[0] >> 3
        if r[0] & 7 == 1 and parent < len(trefs):
            a.members.add(f"{trefs[parent]}::{t.s(r[1])}")
        elif r[0] & 7 == 4:                 # a generic instance: Expression`1<...>::Compile
            spec = t.row(27, parent)
            sig = t.b(spec[0]) if spec else b""
            if len(sig) > 2 and sig[0] == 0x15:
                a.members.add(f"{_type_name(t, _uint(sig, 2)[0])}::{t.s(r[1])}")
    for r in t.all(28):
        if not r[1] & 1:
            continue
        m, mod = t.row(6, r[1] >> 1), t.row(26, r[3])
        if not m:
            continue
        try:
            ret, ps, sv, _ = _method_sig(t, t.b(m[4]))
        except IndexError:
            ret, ps, sv = "int32_t", [], True
        if not m[1] & 0x80:                 # PreserveSig off: HRESULT return, result through a pointer
            ps, ret = ps + ([] if ret == "void" else ["void*"]), "int32_t"
        a.pinvokes.append(PInvoke(t.s(r[2]) or t.s(m[3]), t.s(mod[0]) if mod else "", ret, ps, sv))
    return a


def scan(folder) -> list:
    out, folder = [], Path(folder)
    files = [folder] if folder.is_file() else sorted(folder.rglob("*.dll"))
    for f in files:
        try:
            out.append(read(f))
        except (NotManaged, OSError, IndexError, ValueError, struct.error):
            pass                            # native DLL, or damaged metadata
    return out


# ------------------------------------------------------------------------------------------------ rename
RESERVED = {"Assembly-CSharp": "Assembly_CSharp", "Assembly-CSharp-firstpass": "Assembly_CSharp-firstpass"}


def renamed(data: bytes, mapping: dict) -> bytes:
    """the assembly with its own name, its references and the type names it mentions changed; each new name must be as
    long as the old one, so nothing moves"""
    assert all(len(a) == len(b) for a, b in mapping.items())
    spans = _cli_spans(data)
    t = _Tables({n: data[o:o + sz] for n, (o, sz) in spans.items()})
    out = bytearray(data)
    for off in [r[7] for r in t.all(32)] + [r[6] for r in t.all(35)]:
        new = mapping.get(t.s(off))
        if new:
            p = spans["#Strings"][0] + off
            out[p:p + len(new)] = new.encode("ascii")
    for stream, enc in (("#US", "utf-16-le"), ("#Blob", "utf-8")):      # "Type, Assembly-CSharp" in strings and attributes
        if stream in spans:
            o, sz = spans[stream]
            part = bytes(out[o:o + sz])
            for a, b in mapping.items():
                part = part.replace((", " + a).encode(enc), (", " + b).encode(enc))
            out[o:o + sz] = part
    return bytes(out)


def rename_reserved(project, log=print, ctx=None, topic="webcompat") -> int:
    """The Editor keeps the name Assembly-CSharp for the project's own scripts: scripts in a DLL of that name have no class,
    so their scene data is written without fields. Gives the exported DLLs another name. With a Context, originals are
    backed up or quarantined (undo), and a dry run only counts."""
    import re
    assets = Path(project) / "Assets"
    if any((assets / "Scripts" / a).is_dir() for a in RESERVED):
        return 0                    # a decompiled export: sources, which really are Assembly-CSharp
    dry = bool(ctx and ctx.dry_run)
    n = 0
    for f in sorted(assets.rglob("*.dll")):
        data = f.read_bytes()
        try:
            new = renamed(data, RESERVED)
        except (NotManaged, IndexError, ValueError, struct.error):
            continue
        dst = f.with_name(RESERVED.get(f.stem, f.stem) + f.suffix)
        if new == data or dst != f and dst.exists():
            continue
        n += 1
        if dry:
            continue
        meta, dmeta = f.with_name(f.name + ".meta"), dst.with_name(dst.name + ".meta")
        if dst == f:
            if ctx:
                ctx.backup(f, topic)
            f.write_bytes(new)
            continue
        guid = meta.read_bytes() if meta.exists() else None             # the GUID, and so every reference, stays
        if ctx:
            ctx.quarantine(f, topic)
            ctx.record_added(dst, topic)
        else:
            f.unlink()
            if guid is not None:
                meta.unlink()
        dst.write_bytes(new)
        if guid is not None:
            dmeta.write_bytes(guid)
    if not n or dry:
        if n:
            log(f"  [dry run] would rename Assembly-CSharp to Assembly_CSharp in {n} DLLs")
        return n
    pat = re.compile(rb"((?:, |asm: |assembly fullname=\"))Assembly-CSharp(?=-firstpass\b|[^\w-])")
    for f in assets.rglob("*"):
        if f.suffix.lower() in (".unity", ".prefab", ".asset", ".xml", ".playable", ".controller", ".anim") and f.is_file():
            old = f.read_bytes()
            new = pat.sub(rb"\1Assembly_CSharp", old)
            if new != old:
                if ctx:
                    ctx.backup(f, topic)
                f.write_bytes(new)
    log(f"  renamed Assembly-CSharp to Assembly_CSharp in {n} DLLs (the Editor reserves that name)")
    return n


# ------------------------------------------------------------------------------------------------ report
RISKS = [   # (severity, prefix of a type or Type::Member, what happens)
    ("breaks", "System.Reflection.Emit.", "run-time code generation: not possible under IL2CPP"),
    ("check", "System.Linq.Expressions.Expression`1::Compile", "expressions run interpreted under IL2CPP: slow, some fail"),
    ("breaks", "System.Reflection.Assembly::Load", "loading assemblies at run time is not possible under IL2CPP"),
    ("breaks", "System.AppDomain::CreateDomain", "application domains don't exist under IL2CPP"),
    ("breaks", "System.Threading.Thread::Start", "managed threads don't run on WebGL"),
    ("breaks", "System.Threading.ThreadPool::", "the thread pool doesn't run on WebGL"),
    ("breaks", "System.Threading.Tasks.Task::Run", "tasks on the thread pool never finish on WebGL"),
    ("breaks", "System.Threading.Tasks.Task::Wait", "blocking waits deadlock the single browser thread"),
    ("breaks", "System.Net.Sockets.", "raw sockets don't exist in a browser"),
    ("breaks", "System.Net.HttpWebRequest", "use UnityWebRequest on WebGL"),
    ("breaks", "System.Net.Http.HttpClient", "use UnityWebRequest on WebGL"),
    ("breaks", "System.Diagnostics.Process::Start", "starting programs is not possible in a browser"),
    ("breaks", "Microsoft.Win32.Registry", "there is no Windows registry"),
    ("breaks", "UnityEngine.Microphone::", "Microphone is not available on WebGL"),
    ("breaks", "UnityEngine.MovieTexture", "MovieTexture is not available on WebGL"),
    ("check", "System.Reflection.MethodInfo::MakeGenericMethod", "generic code that AOT didn't see may be missing"),
    ("check", "System.Type::MakeGenericType", "generic code that AOT didn't see may be missing"),
    ("check", "System.IO.FileStream::.ctor", "files live in memory; persistentDataPath needs FS.syncfs to last"),
    ("check", "System.Runtime.Serialization.Formatters.Binary.", "BinaryFormatter needs its types kept by link.xml"),
    ("check", "System.IO.Ports.", "serial ports don't exist in a browser"),
]


def is_framework(name: str) -> bool:
    return name in ("mscorlib", "netstandard", "System", "WindowsBase") or name.startswith(
        ("System.", "Mono.", "Microsoft.", "Unity.", "UnityEngine", "UnityEditor", "I18N"))


def risks(a: Assembly) -> list:
    hits = []
    for sev, pre, why in RISKS:
        if "::" in pre:
            found = any(m.startswith(pre) for m in a.members)
        else:
            found = any(x == pre or x.startswith(pre) and pre.endswith(".") for x in a.types)
        if found:
            hits.append((sev, pre.rstrip(".:"), why))
    return hits


def missing_refs(asms: list) -> dict:
    have = {a.name.lower() for a in asms}
    out = {}
    for a in asms:
        miss = sorted(r for r in a.refs if r.lower() not in have and not is_framework(r))
        if miss:
            out[a.name] = miss
    return out


def report(folder) -> list[str]:
    asms = scan(folder)
    game = [a for a in asms if not is_framework(a.name)]
    lines = [f"{len(asms)} assemblies ({len(game)} of the game)"]
    for a in game:
        hits = risks(a)
        if not hits and not a.pinvokes:
            continue
        lines.append(f"{a.name}:")
        lines += [f"  {s}: {p}  ({why})" for s, p, why in hits]
        mods = sorted({p.module for p in a.pinvokes})
        if mods:
            lines.append(f"  native: {len(a.pinvokes)} functions from {', '.join(mods[:10])}")
        sv = sorted({p.name for p in a.pinvokes if p.by_value_struct})
        if sv:
            lines.append(f"  check: structs by value in {', '.join(sv[:6])}: write those stubs by hand")
    for n, miss in missing_refs(game).items():
        lines.append(f"{n}: breaks: references nothing here provides: {', '.join(miss)}")
    return lines


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or not Path(argv[0]).exists():
        print(__doc__)
        return 2
    print("\n".join(report(argv[0])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
