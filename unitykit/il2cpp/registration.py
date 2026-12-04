"""Finds where IL2CPP put each C# method in GameAssembly.dll.

IL2CPP keeps one Il2CppCodeGenModule per assembly (metadata 24.2 and later):

    struct Il2CppCodeGenModule { const char* moduleName; size_t methodPointerCount; const Il2CppMethodPointer* methodPointers; ... }

Its moduleName points at the assembly's file name ("Assembly-CSharp.dll"). So: find that string, find a pointer to
it whose next word equals the number of methods the metadata lists for the assembly, and the word after that is the
method pointer table, indexed by (method token & 0xFFFFFF) - 1. Older metadata (up to 24.1) has a single
methodPointers table in Il2CppCodeRegistration, indexed by the method's methodIndex; it is found by its length.

The result names every C# method's native function (symbols.txt, the "addr" command).
"""
from __future__ import annotations

import struct
import sys
from dataclasses import dataclass
from pathlib import Path

from .metadata import Metadata



@dataclass
class Binary:
    path: Path
    kind: str            # "pe" or "elf"
    word: int            # pointer size, 4 or 8
    base: int            # address mem[0] is at
    mem: bytes           # the image as loaded (relocations applied for ELF)
    exec_ranges: list    # [(start, end)] addresses of code
    thumb: bool = False  # 32-bit ARM: pointers carry the Thumb bit

    def is_code(self, va: int) -> bool:
        return any(a <= va < b for a, b in self.exec_ranges)

    def word_at(self, va: int):
        o = va - self.base
        if 0 <= o <= len(self.mem) - self.word:
            return int.from_bytes(self.mem[o:o + self.word], "little")
        return None


def _load_pe(path: Path, data: bytes) -> Binary:
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError("not a PE file")
    nsec, = struct.unpack_from("<H", data, pe + 6)
    opt_size, = struct.unpack_from("<H", data, pe + 20)
    opt = pe + 24
    magic, = struct.unpack_from("<H", data, opt)
    word = 8 if magic == 0x20B else 4
    base = struct.unpack_from("<Q" if word == 8 else "<I", data, opt + (24 if word == 8 else 28))[0]
    size_img, = struct.unpack_from("<I", data, opt + 56)
    mem = bytearray(size_img)
    mem[:0x1000] = data[:0x1000]
    execs = []
    sec = opt + opt_size
    for i in range(nsec):
        o = sec + i * 40
        vsize, va, rsize, rptr = struct.unpack_from("<IIII", data, o + 8)
        ch, = struct.unpack_from("<I", data, o + 36)
        n = min(rsize, vsize or rsize, len(data) - rptr)
        if n > 0:
            mem[va:va + n] = data[rptr:rptr + n]
        if ch & 0x20000000:
            execs.append((base + va, base + va + max(vsize, rsize)))
    return Binary(path, "pe", word, base, bytes(mem), execs)


def load_binary(path: str | Path) -> Binary:
    path = Path(path)
    data = path.read_bytes()
    if data[:2] == b"MZ":
        return _load_pe(path, data)
    if data[:4] == b"\x7fELF":
        return _load_elf(path, data)
    raise ValueError(f"{path.name}: neither PE nor ELF")


def _find_all(mem: bytes, needle: bytes, align: int = 1):
    i = mem.find(needle)
    while i >= 0:
        if i % align == 0:
            yield i
        i = mem.find(needle, i + 1)


def _table(b: Binary, va: int, n: int):
    o = va - b.base
    if o < 0 or o + n * b.word > len(b.mem):
        return None
    fmt = "<" + ("Q" if b.word == 8 else "I") * n
    return struct.unpack_from(fmt, b.mem, o)


def _plausible(b: Binary, ptrs) -> bool:
    if not ptrs:
        return False
    m = ~1 if b.thumb else ~0
    good = sum(1 for p in ptrs if p == 0 or b.is_code(p & m))
    return good >= 0.9 * len(ptrs) and any(ptrs)


def method_addresses(b: Binary, meta: Metadata) -> dict:
    """{address: "Assembly.dll Type::Method"} for every method that has native code"""
    out = {}
    m = ~1 if b.thumb else ~0
    w = b.word
    if meta.version >= 24.2:
        for img in meta.images:
            if not img.methods:
                continue
            want = max((t & 0xFFFFFF) for t, _ in img.methods)
            name = img.name.encode() + b"\0"
            for so in _find_all(b.mem, name):
                if so and b.mem[so - 1] != 0:
                    continue    # a longer string ending in the same name
                va = (b.base + so).to_bytes(w, "little")
                hit = None
                for po in _find_all(b.mem, va, w):
                    cnt = int.from_bytes(b.mem[po + w:po + 2 * w], "little")
                    if cnt and want - 8 <= cnt <= want + 8:
                        tbl = int.from_bytes(b.mem[po + 2 * w:po + 3 * w], "little")
                        ptrs = _table(b, tbl, cnt)
                        if ptrs and _plausible(b, ptrs):
                            hit = ptrs
                            break
                if hit:
                    for tok, full in img.methods:
                        i = (tok & 0xFFFFFF) - 1
                        if 0 <= i < len(hit) and hit[i]:
                            out.setdefault(hit[i] & m, f"{img.name} {full}")
                    break
    else:
        # one global table: Il2CppCodeRegistration { methodPointersCount; methodPointers; ... }, indexed by methodIndex
        names = [(i, f"{img.name} {full}") for img in meta.images for i, full in img.indexed]
        if not names:
            return out
        n = max(i for i, _ in names) + 1
        for po in _find_all(b.mem, n.to_bytes(w, "little"), w):
            tbl = int.from_bytes(b.mem[po + w:po + 2 * w], "little")
            ptrs = _table(b, tbl, n) if tbl else None
            if ptrs and _plausible(b, ptrs):
                for i, full in names:
                    if ptrs[i]:
                        out.setdefault(ptrs[i] & m, full)
                break
    return out


def write_symbols(b: Binary, syms: dict, dest: Path) -> None:
    """symbols.txt: "<rva hex> <name>" lines, sorted by address (rva = address - image base)"""
    lines = [f"{a - b.base:08x} {n}" for a, n in sorted(syms.items())]
    Path(dest).write_text("\n".join(lines) + "\n", encoding="utf-8")
