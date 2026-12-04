"""x64 MSVC exception handling, found statically so the lifted code can resume at a catch or an __except block.

On x64 every function with a try block (or __try/__except) has a language handler in its .pdata unwind info, with
handler data in one of three formats:
  - __CxxFrameHandler4 (FH4, also behind __GSHandlerCheck_EH4): an RVA of a compressed FuncInfo4
  - __CxxFrameHandler3 (FH3): an RVA of a FuncInfo starting with a 0x1993052x magic
  - __C_specific_handler (also __GSHandlerCheck_SEH): a scope table { count; { begin, end, handler, target } }
The handlers are ordinary code (lifted with the game, or in the lifted vcruntime DLLs); the runtime does what ntdll
does (RtlUnwindEx, RtlRestoreContext). Resuming at a catch continuation or an __except target means re-entering the
function's body with its frame: the lifter gives each such function a host setjmp on entry (rt_eh_slot64, keyed by
its entry rsp) and lifts each continuation as an entry point.

analyze() returns (starts, conts, roots): absolute function starts to instrument, continuation addresses, and other
entry points (catch funclets, filters, finally blocks) that the lifter should treat as functions."""
import bisect
import re
import struct

FH3_MAGIC = (0x19930520, 0x19930521, 0x19930522)
_NEG = (1, 2, 1, 3, 1, 2, 1, 4, 1, 2, 1, 3, 1, 2, 1, 5)
_SHIFT = (25, 18, 25, 11, 25, 18, 25, 4, 25, 18, 25, 11, 25, 18, 25, 0)


class _Bad(Exception):
    pass


def analyze(img, base, sections, functions, unwind, family):
    """img: the module image at base; functions: (begin, end) RVAs from .pdata; unwind: begin -> unwind info RVA;
    family: begin -> the begin of the function a chained entry belongs to"""
    code = [(rva, rva + size) for rva, size, x in sections if x]
    n = len(img)

    def in_code(r):
        return any(s <= r < e for s, e in code)

    def u8(o):
        if not 0 <= o < n:
            raise _Bad
        return img[o]

    def u32(o):
        if not 0 <= o <= n - 4:
            raise _Bad
        return struct.unpack_from("<I", img, o)[0]

    def i32(o):
        v = u32(o)
        return v - (1 << 32) if v >> 31 else v

    begins = sorted(b for b, _ in functions)
    ends = dict(functions)

    def owner(r):
        """the family root of the .pdata function holding rva r"""
        k = bisect.bisect_right(begins, r) - 1
        if k < 0 or r >= ends[begins[k]]:
            return None
        b = begins[k]
        return family.get(b, b)

    def funclet_conts(h, root, out):
        """a catch funclet's returns: lea rax, [rip+continuation] (FH3, and FH4 without continuations in metadata)"""
        e = ends.get(h, h + 2048)
        blob = img[h:min(e, h + 8192)]
        for m in re.finditer(rb"\x48\x8D\x05", blob):
            t = h + m.end() + 4 + struct.unpack_from("<i", blob, m.end())[0] if m.end() + 4 <= len(blob) else None
            if t is not None and in_code(t) and owner(t) == root:
                out.add(t)

    def uns(p):
        """FH4's compressed unsigned: the low bits of the first byte give the length"""
        ln = _NEG[u8(p[0]) & 15]
        v = u32(p[0] + ln - 4) >> _SHIFT[u8(p[0]) & 15]
        p[0] += ln
        return v

    def rint(p):
        v = i32(p[0])
        p[0] += 4
        return v

    def fh4(fi, fbegin, root, conts, roots):
        """FuncInfo4: header; [bbt flags]; [unwind map]; [try block map]; ip-to-state map (or segment table); [frame]"""
        p = [fi]
        hdr = u8(fi)
        if hdr & 0x80:
            raise _Bad
        p[0] += 1
        if hdr & 0x04:
            uns(p)
        if hdr & 0x08:
            rint(p)
        tmap = rint(p) if hdr & 0x10 else 0
        ip2 = rint(p)
        if not 0 < ip2 < n:
            raise _Bad
        if not tmap:
            return False
        if not 0 < tmap < n:
            raise _Bad
        q = [tmap]
        ntry = uns(q)
        if not 0 < ntry < 4096:
            raise _Bad
        for _ in range(ntry):
            uns(q), uns(q), uns(q)              # try low, try high, catch high
            hmap = rint(q)
            if not 0 < hmap < n:
                raise _Bad
            r = [hmap]
            nh = uns(r)
            if not 0 < nh < 1024:
                raise _Bad
            for _ in range(nh):
                hh = u8(r[0])
                r[0] += 1
                if hh & 1:
                    uns(r)                       # adjectives
                if hh & 2:
                    rint(r)                      # type
                if hh & 4:
                    uns(r)                       # catch object
                funclet = rint(r)
                if not in_code(funclet):
                    raise _Bad
                roots.add(funclet)
                for _ in range((hh >> 4) & 3):
                    t = rint(r) if hh & 8 else fbegin + uns(r)
                    if in_code(t):
                        conts.add(t)
                funclet_conts(funclet, root, conts)
        return True

    def fh3(fi, root, conts, roots):
        """FuncInfo { magic, max state, unwind map, try blocks, try map, ... }; TryBlockMapEntry (20 bytes);
        HandlerType { adjectives, type, catch object, handler, frame } (20 bytes)"""
        ntry, tmap = u32(fi + 12), u32(fi + 16)
        if not ntry:
            return False
        if ntry > 4096:
            raise _Bad
        for i in range(ntry):
            nc, hs = u32(tmap + 20 * i + 12), u32(tmap + 20 * i + 16)
            if nc > 1024:
                raise _Bad
            for k in range(nc):
                h = u32(hs + 20 * k + 12)
                if not in_code(h):
                    raise _Bad
                roots.add(h)
                funclet_conts(h, root, conts)
        return True

    def scopes(t, b, root, conts, roots):
        """C scope table: { count; { begin, end, handler (filter, finally block or 1), target (0: __finally) } }"""
        cnt = u32(t)
        if not 0 < cnt < 256:
            raise _Bad
        catch = False
        for i in range(cnt):
            sb, se, hnd, tgt = (u32(t + 4 + 16 * i + 4 * k) for k in range(4))
            if not (sb < se and owner(sb) == root):
                raise _Bad
            if hnd != 1 and not in_code(hnd):
                raise _Bad
            if tgt and owner(tgt) != root:
                raise _Bad
        for i in range(cnt):
            sb, se, hnd, tgt = (u32(t + 4 + 16 * i + 4 * k) for k in range(4))
            if hnd != 1:
                roots.add(hnd)
            if tgt:
                conts.add(tgt)
                catch = True
        return catch

    # each handler's data in one format: try them all and keep, per handler, the format most of its users fit
    by_handler = {}
    for b, _e in functions:
        u = unwind.get(b)
        if u is None or family.get(b, b) != b:
            continue
        try:
            flags, cnt = u8(u) >> 3, u8(u + 2)
        except _Bad:
            continue
        if not flags & 1 or flags & 4:
            continue
        ho = u + 4 + 2 * ((cnt + 1) & ~1)
        try:
            by_handler.setdefault(u32(ho), []).append((b, ho + 4))
        except _Bad:
            pass

    starts, conts, roots = set(), set(), set()
    for h, users in by_handler.items():
        best = None
        for kind in ("fh3", "fh4", "seh"):
            res, ok = [], 0
            for b, hd in users:
                c2, r2 = set(), set()
                try:
                    if kind == "fh3":
                        fi = u32(hd)
                        if u32(fi) not in FH3_MAGIC:
                            raise _Bad
                        catch = fh3(fi, b, c2, r2)
                    elif kind == "fh4":
                        catch = fh4(u32(hd), b, b, c2, r2)
                    else:
                        catch = scopes(hd, b, b, c2, r2)
                except _Bad:
                    continue
                ok += 1
                res.append((b, catch, c2, r2))
            if ok and (best is None or ok > best[0]):
                best = (ok, res)
        if best is None or best[0] * 10 < len(users) * 9:
            continue
        for b, catch, c2, r2 in best[1]:
            if catch:
                starts.add(base + b)
            conts.update(base + t for t in c2)
            roots.update(base + t for t in r2)
    # debugging: UEW_EH_EXTRA=rva,rva... instruments more functions (their entries show in the sehdebug ring)
    import os
    for x in filter(None, os.environ.get("UEW_EH_EXTRA", "").split(",")):
        if int(x, 16) in ends:
            starts.add(base + int(x, 16))
    return starts, conts, roots
