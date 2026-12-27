import bisect
import re
from collections import Counter, defaultdict

import iced_x86 as I

MN = {v: k for k, v in vars(I.Mnemonic).items() if isinstance(v, int)}
RN = {v: k for k, v in vars(I.Register).items() if isinstance(v, int)}
CCN = {v: k for k, v in vars(I.ConditionCode).items() if isinstance(v, int)}
OK = I.OpKind
FC = I.FlowControl

_G64 = ["RAX", "RCX", "RDX", "RBX", "RSP", "RBP", "RSI", "RDI"] + [f"R{i}" for i in range(8, 16)]
_G32 = ["EAX", "ECX", "EDX", "EBX", "ESP", "EBP", "ESI", "EDI"] + [f"R{i}D" for i in range(8, 16)]
_G16 = ["AX", "CX", "DX", "BX", "SP", "BP", "SI", "DI"] + [f"R{i}W" for i in range(8, 16)]
_G8 = ["AL", "CL", "DL", "BL", "SPL", "BPL", "SIL", "DIL"] + [f"R{i}L" for i in range(8, 16)]
REG = {}
for i, n in enumerate(_G64):
    REG[getattr(I.Register, n)] = ("g", i, 8)
for i, n in enumerate(_G32):
    REG[getattr(I.Register, n)] = ("g", i, 4)
for i, n in enumerate(_G16):
    REG[getattr(I.Register, n)] = ("g", i, 2)
for i, n in enumerate(_G8):
    REG[getattr(I.Register, n)] = ("g", i, 1)
for i, n in enumerate(["AH", "CH", "DH", "BH"]):
    REG[getattr(I.Register, n)] = ("h", i, 1)
for i in range(16):
    REG[getattr(I.Register, f"XMM{i}")] = ("x", i, 16)
    REG[getattr(I.Register, f"YMM{i}")] = ("y", i, 32)
for i in range(8):
    REG[getattr(I.Register, f"MM{i}")] = ("m", i, 8)

IMM = {OK.IMMEDIATE8, OK.IMMEDIATE8_2ND, OK.IMMEDIATE16, OK.IMMEDIATE32, OK.IMMEDIATE64,
       OK.IMMEDIATE8TO16, OK.IMMEDIATE8TO32, OK.IMMEDIATE8TO64, OK.IMMEDIATE32TO64}
# selector values a 32-bit Windows process sees
SEGS = {I.Register.CS: 0x23, I.Register.SS: 0x2B, I.Register.DS: 0x2B, I.Register.ES: 0x2B, I.Register.FS: 0x53, I.Register.GS: 0x2B}
MASK = {1: "0xFFull", 2: "0xFFFFull", 4: "0xFFFFFFFFull", 8: "~0ull"}
UT = {1: "uint8_t", 2: "uint16_t", 4: "uint32_t", 8: "uint64_t"}
ST = {1: "int8_t", 2: "int16_t", 4: "int32_t", 8: "int64_t"}


class Unsupported(Exception):
    pass


def h(v):
    return f"0x{v & 0xFFFFFFFFFFFFFFFF:x}ull"


SETJMP = {"_setjmp", "_setjmpex", "setjmp", "_setjmp3", "__intrinsic_setjmp", "__intrinsic_setjmpex"}
# MSVC x64's statically linked _setjmp (UnityPlayer and GameAssembly carry their own): rdx, rbx, rbp, rsi, rdi into the buffer
SETJMP64_SIG = bytes.fromhex("488911" "48895908" "48896918" "48897120" "48897928")


def find_setjmp64(img, base, text):
    """addresses of static x64 _setjmp copies in the executable sections; calls to them are setjmp sites like the import"""
    found = set()
    for s in text:
        blob = img[s.rva:s.rva + s.vsize]
        i = blob.find(SETJMP64_SIG)
        while i >= 0:
            found.add(base + s.rva + i)
            i = blob.find(SETJMP64_SIG, i + 1)
    return found


class Program:
    def __init__(self, pe, base):
        self.pe = pe
        self.base = base
        self.img = pe.image(base)
        self.relocset = set(pe.relocs)
        self.text = [s for s in pe.sections if s.executable]
        # read-only sections (no IMAGE_SCN_MEM_WRITE): fixed-address loads there are plain (ms(), rt.h LDS)
        self.ro = [(base + s.rva, base + s.rva + s.vsize) for s in pe.sections if not s.flags & 0x80000000]
        self.roots = set()
        self.ends = {}
        self.cache = {}
        self.jt = {}
        self.comments = False
        self.unsupported = Counter()
        self.unsupported_at = defaultdict(list)
        self.sj_slots = ({base + i.iat_rva for i in pe.imports if i.name in SETJMP} | find_setjmp64(self.img, base, self.text)
                         if pe.bits == 64 else set())
        self.bits = pe.bits
        self.ptr = pe.bits // 8
        self.sj_funcs = self.find_setjmp32() if pe.bits == 32 else set()
        # 32-bit C++ try/catch: functions to give a host setjmp ({start: frame pointer offset}) and catch continuations
        self.eh_starts, self.eh_conts = ({}, set())
        if pe.bits == 32:
            from . import eh32
            self.eh_starts, self.eh_conts = eh32.analyze(self.img, base, [(s.rva, s.vsize, s.executable) for s in pe.sections])

    def find_setjmp32(self):
        """MSVC's static _setjmp/_setjmp3 (no symbols in a shipped exe): mov edx,[esp+4] then ebp/ebx/edi/esi/esp into the buffer"""
        sig = bytes.fromhex("8B54240489 2A895A04897A0889720C896210".replace(" ", ""))
        found = set()
        for s in self.text:
            blob = self.img[s.rva:s.rva + s.vsize]
            i = blob.find(sig)
            while i >= 0:
                found.add(self.base + s.rva + i)
                i = blob.find(sig, i + 1)
        return found

    def is_setjmp(self, t):
        """t is the IAT slot of _setjmp, or a 'jmp [slot]' import stub for it"""
        if t in self.sj_slots:
            return True
        o = t - self.base
        if 0 <= o < len(self.img) - 6 and self.img[o] == 0xFF and self.img[o + 1] == 0x25:
            return t + 6 + int.from_bytes(self.img[o + 2:o + 6], "little", signed=True) in self.sj_slots
        return False

    def fam(self, a):
        if not hasattr(self, "_fstarts"):
            self._funcs = sorted(self.pe.functions)
            self._fstarts = [b for b, _ in self._funcs]
        rva = a - self.base
        i = bisect.bisect_right(self._fstarts, rva) - 1
        if i < 0 or not (self._funcs[i][0] <= rva < self._funcs[i][1]):
            return None
        return self.pe.family.get(self._funcs[i][0], self._funcs[i][0])

    def flags_read_first(self, a):
        """code at a reads the status flags before writing them, along straight-line code (no jumps or calls followed):
        a call there has to hand the caller's flags over"""
        written, p = 0, a
        for _ in range(64):
            try:
                ins = self.decode(p)
            except Exception:
                return False
            if ins.code == I.Code.INVALID:
                return False
            if ins.rflags_read & 0x3F & ~written:
                return True
            written |= ins.rflags_modified
            if (written & 0x3F) == 0x3F or ins.flow_control != FC.NEXT:
                return False
            p = ins.next_ip
        return False

    def flags_live_after_call(self, a):
        """after a call returns to a, the callee's flags are read: by the next instructions, or by code the next call
        hands them to (the CRT's x87 helpers return results in the flags: _CIlog checks its argument that way)"""
        written, p = 0, a
        for _ in range(64):
            try:
                ins = self.decode(p)
            except Exception:
                return False
            if ins.code == I.Code.INVALID:
                return False
            if ins.rflags_read & 0x3F & ~written:
                return True
            written |= ins.rflags_modified
            if (written & 0x3F) == 0x3F:
                return False
            if ins.flow_control == FC.CALL:
                near = ins.op_kind(0) in (OK.NEAR_BRANCH64, OK.NEAR_BRANCH32)
                t = ins.near_branch_target if near else 0
                return bool(near and not written & 0x3F and not self.func_start(t) and self.flags_read_first(t))
            if ins.flow_control != FC.NEXT:
                return False
            p = ins.next_ip
        return False

    def site_args(self, root, lab, labels, out):
        """bytes pushed for each call through a register or vtable in the block at lab: counted from the end of the
        function's prologue, the block's start or the last call (rustlift: site_args)"""
        R, M = I.Register, I.Mnemonic
        a, n, prev, prologue = lab, 0, None, lab == root
        for _ in range(4096):
            try:
                ins = self.decode(a)
            except Exception:
                return
            if ins.code == I.Code.INVALID:
                return
            fc = ins.flow_control
            if prologue and _prologue_ins(ins, prev):
                prev = ins
            else:
                prologue = False
                k0 = ins.op0_kind if ins.op_count else None
                if fc in (FC.CALL, FC.INDIRECT_CALL):
                    if fc == FC.INDIRECT_CALL and (k0 == OK.REGISTER or (k0 == OK.MEMORY and ins.memory_base != R.NONE)):
                        out[ins.next_ip] = n
                    n = 0
                elif ins.mnemonic == M.PUSH:
                    n += 4
                elif ins.mnemonic == M.POP:
                    n = max(0, n - 4)
                elif ins.mnemonic in (M.SUB, M.ADD) and k0 == OK.REGISTER and ins.op0_register == R.ESP \
                        and ins.op1_kind in (OK.IMMEDIATE8TO32, OK.IMMEDIATE32):
                    v = ins.immediate(1) & 0xFFFFFFFF
                    n = n + v if ins.mnemonic == M.SUB else max(0, n - v)
                elif (k0 == OK.REGISTER and ins.op0_register == R.ESP) or ins.mnemonic == M.LEAVE:
                    n = 0
            if fc not in (FC.NEXT, FC.CALL, FC.INDIRECT_CALL):
                return
            a = ins.next_ip
            if a in labels:
                return

    def find_flag_returns(self):
        """32-bit: every direct call target whose flags are read after it returns (its rets then hand them over), and the
        bytes pushed for each indirect call (call_args)"""
        self.call_args = {}
        for r in sorted(self.blocks):
            labels = self.blocks[r]
            for lab in sorted(labels):
                self.site_args(r, lab, labels, self.call_args)
        out = set()
        for labels in self.blocks.values():
            for lab in labels:
                a = lab
                for _ in range(4096):
                    try:
                        ins = self.decode(a)
                    except Exception:
                        break
                    if ins.code == I.Code.INVALID:
                        break
                    fc = ins.flow_control
                    if fc == FC.CALL and ins.op_kind(0) in (OK.NEAR_BRANCH64, OK.NEAR_BRANCH32) and self.flags_live_after_call(ins.next_ip):
                        out.add(ins.near_branch_target)
                    if fc not in (FC.NEXT, FC.CALL):
                        break
                    a = ins.next_ip
                    if a in labels:
                        break
        self.flag_ret = out

    def flags_live(self, a):
        """code at a may read the status flags before setting them (so a jump there has to hand them over)"""
        cache = self.__dict__.setdefault("_flags_live", {})
        if a in cache:
            return cache[a]
        live, written, p = True, 0, a
        for _ in range(64):
            try:
                ins = self.decode(p)
            except Exception:
                break
            if ins.code == I.Code.INVALID:
                break
            if ins.rflags_read & 0x3F & ~written:
                break
            written |= ins.rflags_modified
            fc = ins.flow_control
            if (written & 0x3F) == 0x3F or fc in (FC.CALL, FC.RETURN):
                live = False
                break
            if fc not in (FC.NEXT,):
                break
            p = ins.next_ip
        cache[a] = live
        return live

    def func_start(self, a):
        """a begins a function of its own (not a chained fragment or a bare jump target)"""
        rva = a - self.base
        return rva in self.pe.unwind and self.pe.family.get(rva, rva) == rva

    def in_code(self, a):
        rva = a - self.base
        return any(s.rva <= rva < s.rva + s.vsize for s in self.text)

    def decode(self, a):
        ins = self.cache.get(a)
        if ins is None:
            rva = a - self.base
            d = I.Decoder(self.bits, self.img[rva:rva + 16], ip=a)
            ins = d.decode()
            self.cache[a] = ins
        return ins

    def code_table_target(self, site, v):
        """32-bit images without a function table sometimes keep pointer tables inside .text (the CRT's initializer
        lists in msvcr90, for one): a relocated pointer there counts when it is aligned and its target follows a ret or
        padding, as a function start does (jump-table case labels usually don't)"""
        if self.bits != 32 or site & 3:
            return False
        t = v - self.base
        if t < 3 or t > len(self.img):
            return False
        if self.img[t - 1] in (0xCC, 0x90, 0xC3) or self.img[t - 3] == 0xC2:
            return True
        if self.zero_bounded(site) and not looks_data(self.img[t:t + 16]) and self.plausible(v):
            return True
        # zero alignment padding (msvcrt): only on a 16-byte boundary after four zero bytes
        return t % 16 == 0 and t >= 4 and self.img[t - 4:t] == bytes(4)

    def plausible(self, a):
        """whether a looks like the start of code: its first instructions (up to the first return, jump or call) decode
        and none is in NOT_CODE (rustlift: Program::plausible). Decodes outside the cache, which marks decoded code"""
        p = a
        for _ in range(16):
            rva = p - self.base
            if not 0 <= rva < len(self.img):
                return False
            ins = I.Decoder(self.bits, self.img[rva:rva + 16], ip=p).decode()
            if ins.code == I.Code.INVALID or MN[ins.mnemonic] in NOT_CODE:
                return False
            if ins.flow_control in (FC.RETURN, FC.UNCONDITIONAL_BRANCH, FC.INDIRECT_BRANCH, FC.CALL, FC.INDIRECT_CALL,
                                    FC.INTERRUPT, FC.EXCEPTION):
                return True
            p = ins.next_ip
        return True

    def zero_bounded(self, site):
        """a CRT initializer list kept in .text (msvcr100's __xi_a..__xi_z): a run of relocated slots with a zero word on
        each side; its code is lifted even when a `push offset` to the list made the list look like code"""
        lo = hi = site
        while lo >= 4 and lo - 4 in self.relocset:
            lo -= 4
        while hi + 4 in self.relocset:
            hi += 4
        return lo >= 4 and self.img[lo - 4:lo] == bytes(4) and self.img[hi + 4:hi + 8] == bytes(4) and (hi - lo) // 4 < 64

    def discover(self):
        pe = self.pe
        # a chained unwind entry (code the compiler moved out of its function: shrink-wrapped prologues, cold paths) is
        # lifted inside the function it belongs to, not as a function of its own reached by tail calls
        for b, e in pe.functions:
            if pe.family.get(b, b) != b:
                continue
            self.roots.add(self.base + b)
            self.ends[self.base + b] = self.base + e
        self.roots.add(self.base + pe.entry_rva)
        for cb in pe.tls_callbacks:
            self.roots.add(self.base + cb)
        # where a C++ catch resumes: entered from the runtime with the catching function's frame (rt_eh_land)
        for t in sorted(self.eh_conts):
            if self.in_code(t):
                self.roots.add(t)
        for rva in list(pe.exports.values()) + list(pe.exports_ord.values()):
            if isinstance(rva, int) and self.in_code(self.base + rva):
                self.roots.add(self.base + rva)
        for rva in pe.relocs:
            v = int.from_bytes(self.img[rva:rva + self.ptr], "little")
            if self.in_code(v) and (not self.in_code(self.base + rva) or self.code_table_target(rva, v)):
                self.roots.add(v)
        if self.bits == 32:
            self.data_pointers()
        # address order throughout (not set order), so the result is the same every run and matches the Rust lifter
        self.starts = sorted(self.roots)
        work = list(self.starts)
        seen = set()
        self.blocks = {}
        # rounds: functions reached only through data kept inside the code section show up once that section is decoded
        for _round in range(8):
            self._discover_round(work, seen)
            more = self.embedded_pointers()
            if not more:
                break
            for t in more:
                if t not in self.roots:
                    self.roots.add(t)
                    bisect.insort(self.starts, t)
                work.append(t)
        self.flag_ret = set()
        self.call_args = {}
        if self.bits == 32:
            self.find_flag_returns()
        return self

    def embedded_pointers(self):
        """32-bit DLLs that merge .rdata into .text (msvcr100, msvcp100, msvcrt): their vtables, initializer lists and EH
        tables sit in the code section. A relocated slot no decoded instruction covers is data; the code it points at
        is entered from there (rustlift: Program::embedded_pointers)"""
        if self.bits != 32 or not self.relocset:
            return []
        spans = sorted((a, a + i.len) for a, i in self.cache.items() if i.code != I.Code.INVALID)
        starts = [s[0] for s in spans]

        def covered(x):
            j = bisect.bisect_right(starts, x)
            while j > 0:
                j -= 1
                if spans[j][0] + 16 < x:
                    break
                if x < spans[j][1]:
                    return True
            return False
        jt = {t for v in self.jt.values() for t in v}
        out = set()
        for rva in self.pe.relocs:
            site = self.base + rva
            if not self.in_code(site) or covered(site) or covered(site + 3):
                continue
            v = int.from_bytes(self.img[rva:rva + 4], "little")
            if not self.in_code(v) or v in self.roots or v in jt:
                continue
            if covered(v) and v not in self.cache:
                continue
            t = v - self.base
            b = self.img[t:t + 16]
            if len(b) < 4 or looks_data(b):
                continue
            if not self.plausible(v):
                continue
            out.add(v)
        return sorted(out)

    def _discover_round(self, work, seen):
        while work:
            r = work.pop()
            if r in seen:
                continue
            seen.add(r)
            labels, extra = self.scan(r)
            self.blocks[r] = labels
            for t in sorted(extra):
                if t not in self.roots:
                    self.roots.add(t)
                    bisect.insort(self.starts, t)
                    work.append(t)
        # roots found late may sit inside regions scanned earlier: rescan those so no root's code is copied into another,
        # until no rescan turns up a new root
        for _ in range(100):
            stale = [r for r in self.blocks if any(l != r and l in self.roots for l in self.blocks[r])]
            if not stale:
                break
            for r in stale:
                self.blocks[r], extra = self.scan(r)
                work += [t for t in sorted(extra) if t not in self.roots]
            while work:
                r = work.pop()
                if r in self.roots and r in self.blocks:
                    continue
                self.roots.add(r)
                bisect.insort(self.starts, r)
                self.blocks[r], extra = self.scan(r)
                work += [t for t in sorted(extra) if t not in self.roots]

    def data_pointers(self):
        """32-bit images often carry no relocations: every aligned word in the data sections that points into code is
        taken as a function (vtables, callback tables, function pointer globals)"""
        lo = min(s.rva for s in self.text) + self.base
        hi = max(s.rva + s.vsize for s in self.text) + self.base
        for s in self.pe.sections:
            if s.executable:
                continue
            blob = self.img[s.rva:s.rva + s.vsize]
            for o in range(0, len(blob) - 3, 4):
                v = int.from_bytes(blob[o:o + 4], "little")
                if lo <= v < hi and self.in_code(v):
                    self.roots.add(v)

    def region_end(self, r):
        if r in self.ends:
            return self.ends[r]
        i = bisect.bisect_right(self.starts, r)
        nxt = self.starts[i] if i < len(self.starts) else r + 0x100000
        for s in self.text:
            if s.rva <= r - self.base < s.rva + s.vsize:
                nxt = min(nxt, self.base + s.rva + s.vsize)
        return nxt

    def window(self, ins, span=96):
        """the instructions just before ins in address order: decoding from a little earlier until it lands exactly on
        ins (the bounds check guarding a jump table may belong to code the scan reached from elsewhere)"""
        best = []
        for back in range(span, 0, -1):
            a = ins.ip - back
            rva = a - self.base
            if rva < 0:
                continue
            got = []
            for x in I.Decoder(self.bits, self.img[rva:rva + back + 16], ip=a):
                if x.ip >= ins.ip or x.code == I.Code.INVALID:
                    break
                got.append(x)
            if got and got[-1].next_ip == ins.ip and len(got) > len(best):
                best = got
                if len(best) >= 12:
                    break
        return best[-11:] + [ins]

    def jump_table(self, r, end, insns):
        targets = set()
        bound = None
        # the bound is a compare on the table's index register (or a register copied into it); a compare on anything
        # else nearby says nothing about the table's length
        load = None
        for ins in insns:
            k = 0 if MN[ins.mnemonic] == "JMP" else 1
            if MN[ins.mnemonic] in ("MOV", "MOVSXD", "JMP") and ins.op_count > k and ins.op_kind(k) == OK.MEMORY \
                    and ins.memory_index != I.Register.NONE and ins.memory_index_scale == 4:
                load = ins
        alias = set()
        if load is not None and load.memory_index in REG:
            alias.add(REG[load.memory_index][1])
        for idx in range(len(insns) - 1, -1, -1):
            ins = insns[idx]
            if load is not None and ins.ip >= load.ip:
                continue
            m = MN[ins.mnemonic]
            # a compare bounds the index only when the jump after it leaves on out-of-range values (ja/jae/jg/jge);
            # "cmp r, 3; jb table" jumps *to* the table, which is reached from elsewhere too (same rule as prog.rs)
            if m == "CMP" and (MN[insns[idx + 1].mnemonic] if idx + 1 < len(insns) else "") not in ("JA", "JAE", "JG", "JGE"):
                if ins.op_count == 2 and ins.op_kind(0) == OK.REGISTER and ins.op_register(0) in REG and REG[ins.op_register(0)][1] in alias:
                    break
                continue
            if m in ("MOV", "MOVZX", "MOVSXD") and ins.op_count == 2 and ins.op_kind(0) == OK.REGISTER and ins.op_register(0) in REG \
                    and REG[ins.op_register(0)][1] in alias:
                if ins.op_kind(1) == OK.REGISTER and ins.op_register(1) in REG:
                    alias.add(REG[ins.op_register(1)][1])
                elif ins.op_kind(1) == OK.MEMORY and ins.memory_index in REG:
                    alias.add(REG[ins.memory_index][1])
            elif m == "CMP" and ins.op_count == 2 and ins.op_kind(0) == OK.REGISTER and ins.op_kind(1) in IMM \
                    and ins.op_register(0) in REG and REG[ins.op_register(0)][1] in alias:
                v = ins.immediate(1)
                if 0 <= v < 4096:
                    bound = v + 1
                break
        # two-level tables (MSVC for sparse cases): movzx idx, byte [base + idx + bytes]; mov t, [base + idx*4 + dwords]. The
        # compare bounds the byte table; the dword table has one entry per distinct value in it
        if bound:
            # the byte lookup right before the table load (an earlier movzx may read something else entirely)
            for ins in reversed(insns):
                if MN[ins.mnemonic] == "MOVZX" and ins.op_kind(1) == OK.MEMORY and I.MemorySizeInfo(ins.memory_size).size == 1                         and ins.memory_index != I.Register.NONE and ins.memory_index_scale == 1:
                    bt = (ins.memory_displacement & 0xFFFFFFFF) - (self.base if self.bits == 32 else 0)
                    if 0 < bt and bt + bound <= len(self.img):
                        bound = max(self.img[bt:bt + bound]) + 1
                    break
        if self.bits == 32:
            # absolute tables: jmp [table + idx*4] (or a load of one), entries are addresses
            for ins in insns:
                k = 0 if MN[ins.mnemonic] == "JMP" else 1
                if MN[ins.mnemonic] not in ("JMP", "MOV") or ins.op_count <= k or ins.op_kind(k) != OK.MEMORY \
                        or ins.memory_index == I.Register.NONE or ins.memory_index_scale != 4 or ins.memory_base != I.Register.NONE:
                    continue
                tbl = (ins.memory_displacement & 0xFFFFFFFF) - self.base
                if not (0 < tbl < self.pe.image_size):
                    continue
                if self.relocset and bound is None:
                    # with relocations the entries are exactly the relocated slots: forwards from the base, and
                    # backwards too (memmove indexes with a negated count); an unused first slot may overlap code
                    def ok(p):
                        return p in self.relocset and p + 4 <= len(self.img) and self.in_code(int.from_bytes(self.img[p:p + 4], "little"))
                    p = tbl if ok(tbl) else tbl + 4
                    while ok(p) and p < tbl + 4096:
                        targets.add(int.from_bytes(self.img[p:p + 4], "little"))
                        p += 4
                    p = tbl - 4
                    while p >= 0 and tbl - p <= 4096 and ok(p):
                        targets.add(int.from_bytes(self.img[p:p + 4], "little"))
                        p -= 4
                    continue
                for n in range(bound or 1024):
                    p = tbl + 4 * n
                    if p + 4 > len(self.img):
                        break
                    t = int.from_bytes(self.img[p:p + 4], "little")
                    if not self.in_code(t):
                        break
                    targets.add(t)
            return targets
        for ins in insns:
            if MN[ins.mnemonic] in ("MOV", "MOVSXD") and ins.op_count == 2 and ins.op_kind(1) == OK.MEMORY \
                    and ins.memory_index != I.Register.NONE and ins.memory_index_scale == 4 \
                    and I.MemorySizeInfo(ins.memory_size).size == 4:
                tbl = ins.memory_displacement & 0xFFFFFFFF
                if not (0 < tbl < self.pe.image_size):
                    continue
                for k in range(bound or 4096):
                    p = tbl + 4 * k
                    if p + 4 > len(self.img):
                        break
                    t = self.base + int.from_bytes(self.img[p:p + 4], "little")
                    if bound:
                        if not self.in_code(t):
                            break
                    elif not (r <= t < end) and (self.fam(t) is None or self.fam(t) != self.fam(r)):
                        break
                    targets.add(t)
        # clang style: lea rB, [table]; movsxd rX, [rB + idx*4]; add rX, rB -- entries are relative to the table
        lea = {}
        for ins in insns:
            m = MN[ins.mnemonic]
            if m == "LEA" and ins.is_ip_rel_memory_operand:
                lea[ins.op_register(0)] = ins.ip_rel_memory_address
            elif m == "MOVSXD" and ins.op_kind(1) == OK.MEMORY and ins.memory_base in lea and ins.memory_index_scale == 4 \
                    and ins.memory_displacement == 0:
                tbl = lea[ins.memory_base]
                for k in range(bound or 4096):
                    p = tbl - self.base + 4 * k
                    if not (0 <= p and p + 4 <= len(self.img)):
                        break
                    t = tbl + int.from_bytes(self.img[p:p + 4], "little", signed=True)
                    if not self.in_code(t) or (not bound and not (r <= t < end) and (self.fam(t) is None or self.fam(t) != self.fam(r))):
                        break
                    targets.add(t)
        return targets

    def own(self, r, t, end):
        """t is lifted inside root r (else it is reached by a jump to another root)"""
        inside = r <= t < end or (self.fam(t) is not None and self.fam(t) == self.fam(r))
        return inside and (t == r or t not in self.roots)

    def scan(self, r):
        end = self.region_end(r)
        labels = {r}
        work = [r]
        done = set()
        extra = set()
        insns = []
        while work:
            a = work.pop()
            while a not in done:
                if a != r and a in self.roots:
                    extra.add(a)
                    break
                done.add(a)
                try:
                    ins = self.decode(a)
                except Exception:
                    break
                if ins.code == I.Code.INVALID:
                    break
                insns.append(ins)
                fc = ins.flow_control
                nxt = ins.next_ip
                if fc == FC.CONDITIONAL_BRANCH:
                    t = ins.near_branch_target
                    if self.own(r, t, end):
                        labels.add(t)
                        work.append(t)
                    elif self.in_code(t):
                        # a branch out of the module's code (data decoded as code) stays a runtime lookup
                        extra.add(t)
                    if nxt == r or nxt not in self.roots:
                        labels.add(nxt)
                elif fc == FC.UNCONDITIONAL_BRANCH:
                    t = ins.near_branch_target
                    if self.own(r, t, end):
                        labels.add(t)
                        work.append(t)
                    elif self.in_code(t):
                        extra.add(t)
                    break
                elif fc == FC.INDIRECT_BRANCH:
                    # the code just before the jump in address order (decode order follows branches, so the bounds
                    # check guarding the table may have been decoded long before)
                    tbl = self.jump_table(r, end, self.window(ins))
                    if tbl:
                        self.jt[ins.ip] = sorted(tbl)
                    for t in tbl:
                        if self.own(r, t, end):
                            labels.add(t)
                            work.append(t)
                        else:
                            extra.add(t)
                    break
                elif fc == FC.CALL:
                    t = ins.near_branch_target
                    if self.in_code(t):
                        extra.add(t)
                elif fc in (FC.RETURN, FC.EXCEPTION) or MN[ins.mnemonic] in ("INT3", "UD2", "HLT"):
                    break
                elif fc == FC.INTERRUPT:
                    break
                if MN[ins.mnemonic] == "LEA" and ins.is_ip_rel_memory_operand and self.in_code(ins.ip_rel_memory_address):
                    extra.add(ins.ip_rel_memory_address)
                if self.bits == 32:
                    # push offset fn / mov [x], offset fn
                    for i in range(ins.op_count):
                        if ins.op_kind(i) in (OK.IMMEDIATE32, OK.IMMEDIATE8TO32):
                            v = ins.immediate(i) & 0xFFFFFFFF
                            if self.in_code(v) and not looks_data(self.img[v - self.base:v - self.base + 16]) and self.plausible(v):
                                extra.add(v)
                a = nxt
        self.ends.setdefault(r, end)
        return labels, extra


# instructions a compiler never emits in game code: I/O, privileged and obsolete BCD ones. Data decoded as code is full of
# them (text, float tables), so code that starts with one isn't a function (rustlift: NOT_CODE)
NOT_CODE = {"IN", "INSB", "INSW", "INSD", "OUT", "OUTSB", "OUTSW", "OUTSD", "HLT", "CLI", "STI", "IRET", "IRETD", "ARPL", "BOUND", "INTO", "LES", "LDS", "AAA", "AAS", "DAA", "DAS", "AAM", "AAD", "SALC", "INT1", "RETF", "SLDT", "SGDT", "SIDT", "INVD", "CLTS", "VERR", "VERW", "POPA", "POPAD", "LSL", "LAR"}


def looks_data(b):
    """what a pointer into a code section that merges .rdata finds when it points at data: zeros or small integers, -1
    scope-table entries, text (rustlift: looks_data)"""
    if len(b) < 4:
        return True
    # a length-prefixed name: msvcr's x87 maths descriptors (04 "fmod" 00, 05 "atan2" 00) ahead of their handler tables
    n = b[0]
    if 2 <= n < 12 and n + 1 < len(b) and all(chr(x).isalnum() or x == 0x5F for x in b[1:n + 1]) and b[n + 1] == 0:
        return True
    return (b[1] == 0 and b[0] < 0x10) or (b[0] == 0xFF and b[1] == 0xFF) or all(0x20 <= x < 0x7F for x in b[:4])


def _fs_load(ins):
    return ins.mnemonic == I.Mnemonic.MOV and ins.op0_kind == OK.REGISTER and ins.op0_register == I.Register.EAX \
        and ins.op1_kind == OK.MEMORY and ins.memory_segment == I.Register.FS


def _prologue_ins(ins, prev):
    """part of a 32-bit MSVC prologue: frame, saved registers, locals, EH registration, /GS cookie (rustlift: prologue_ins)"""
    m, k0, R = ins.mnemonic, ins.op0_kind, I.Register
    imm = (OK.IMMEDIATE8TO32, OK.IMMEDIATE32)
    if m == I.Mnemonic.PUSH:
        if k0 == OK.REGISTER:
            r = ins.op0_register
            if r in (R.EBP, R.EBX, R.ESI, R.EDI, R.ECX):
                return True
            return r == R.EAX and prev is not None and (_fs_load(prev) or (prev.mnemonic == I.Mnemonic.XOR and prev.op0_kind == OK.REGISTER
                                                                            and prev.op0_register == R.EAX))
        if k0 in imm:
            return (ins.immediate(0) & 0xFFFFFFFF) in (0xFFFFFFFF, 0xFFFFFFFE) or (
                prev is not None and prev.mnemonic == I.Mnemonic.PUSH and prev.op0_kind in imm)
        return False
    if m == I.Mnemonic.MOV:
        if k0 == OK.REGISTER and ins.op0_register == R.EBP:
            return ins.op1_kind == OK.REGISTER and ins.op1_register == R.ESP
        if k0 == OK.REGISTER and ins.op0_register == R.EAX and ins.op1_kind == OK.MEMORY:
            return ins.memory_segment == R.FS or (ins.memory_base == R.NONE and ins.memory_index == R.NONE)
        if k0 == OK.MEMORY and ins.op1_kind == OK.REGISTER and ins.op1_register == R.EAX:
            return ins.memory_segment == R.FS or ins.memory_base in (R.EBP, R.ESP)
        return False
    if m == I.Mnemonic.SUB:
        return k0 == OK.REGISTER and ins.op0_register == R.ESP and ins.op1_kind in imm
    if m == I.Mnemonic.XOR:
        return k0 == OK.REGISTER and ins.op0_register == R.EAX and ins.op1_kind == OK.REGISTER and ins.op1_register in (R.EBP, R.ESP)
    if m == I.Mnemonic.LEA:
        return k0 == OK.REGISTER and ins.op0_register == R.EAX and ins.memory_base in (R.EBP, R.ESP)
    return False


class Func:
    def __init__(self, prog, root):
        self.p = prog
        self.root = root
        self.labels = prog.blocks[root]
        self.out = []
        self.ins = None
        self.cas = False

    def emit(self, s):
        self.out.append("    " + s)

    def reg(self, r):
        info = REG.get(r)
        if info is None:
            raise Unsupported(f"reg {RN.get(r, r)}")
        return info

    def size(self, i):
        k = self.ins.op_kind(i)
        if k == OK.REGISTER:
            return self.reg(self.ins.op_register(i))[2]
        if k == OK.MEMORY:
            return I.MemorySizeInfo(self.ins.memory_size).size
        return {OK.IMMEDIATE8: 1, OK.IMMEDIATE16: 2, OK.IMMEDIATE32: 4, OK.IMMEDIATE64: 8}.get(k, 8)

    def addr(self):
        ins = self.ins
        if ins.is_ip_rel_memory_operand:
            a = h(ins.ip_rel_memory_address)
        else:
            parts = []
            if ins.memory_base != I.Register.NONE:
                k, n, sz = self.reg(ins.memory_base)
                parts.append(f"R({n})" if sz == 8 else f"(uint32_t)R({n})")
            if ins.memory_index != I.Register.NONE:
                k, n, sz = self.reg(ins.memory_index)
                v = f"R({n})" if sz == 8 else f"(uint32_t)R({n})"
                parts.append(v if ins.memory_index_scale == 1 else f"{v}*{ins.memory_index_scale}")
            if ins.memory_displacement:
                parts.append(h(ins.memory_displacement))
            a = "(" + "+".join(parts or ["0"]) + ")"
        seg = ins.memory_segment
        if seg in (I.Register.GS, I.Register.FS):
            a = f"(c->gsbase+{a})"
        return a

    def ms(self):
        """"S" when the memory operand is the thread's own stack (rsp/esp plus a constant): the LDS/STS macros, which
        threaded builds compile as plain accesses instead of volatile ones (see rt.h)"""
        ins = self.ins
        if ins.memory_index != I.Register.NONE or ins.memory_segment in (I.Register.GS, I.Register.FS):
            return ""
        # a fixed address in a read-only section (constants, the import table): nothing writes it while the game runs
        a = ins.ip_rel_memory_address if ins.is_ip_rel_memory_operand else ins.memory_displacement if ins.memory_base == I.Register.NONE else None
        if a is not None:
            # up to 16 bytes read (an SSE constant): the whole of it must be inside the section
            return "S" if any(lo <= a and a + 16 <= hi for lo, hi in self.p.ro) else ""
        return "S" if ins.memory_base in (I.Register.RSP, I.Register.ESP) else ""

    def rd(self, i, sz=None):
        ins = self.ins
        k = ins.op_kind(i)
        if k == OK.REGISTER:
            kind, n, rsz = self.reg(ins.op_register(i))
            if kind == "g":
                return f"R({n})" if rsz == 8 else f"(uint64_t)({UT[rsz]})R({n})"
            if kind == "h":
                return f"((R({n})>>8)&0xFF)"
            raise Unsupported("xmm as gpr")
        if k == OK.MEMORY:
            if self.cas:
                return "ov_"
            s = sz or self.size(i)
            return f"LD{self.ms()}{s * 8}({self.addr()})"
        if k in IMM:
            s = sz or self.size(0)
            return h(ins.immediate(i) & int(MASK[s][:-3] if s < 8 else "0xFFFFFFFFFFFFFFFF", 16))
        raise Unsupported(f"opkind {k}")

    def wr(self, i, v):
        ins = self.ins
        k = ins.op_kind(i)
        if k == OK.REGISTER:
            kind, n, rsz = self.reg(ins.op_register(i))
            if kind == "h":
                self.emit(f"R({n}) = (R({n}) & ~0xFF00ull) | ((uint64_t)(uint8_t)({v}) << 8);")
            elif rsz == 8:
                self.emit(f"R({n}) = {v};")
            elif rsz == 4:
                self.emit(f"R({n}) = (uint32_t)({v});")
            else:
                self.emit(f"R({n}) = (R({n}) & ~{MASK[rsz]}) | ({UT[rsz]})({v});")
        elif k == OK.MEMORY:
            if self.cas:
                self.emit(f"nv_ = {v};")
                return
            s = self.size(i)
            self.emit(f"ST{self.ms()}{s * 8}({self.addr()}, {v});")
        else:
            raise Unsupported("write to non-lvalue")

    def sext(self, v, s):
        return f"(uint64_t)(int64_t)({ST[s]})({v})"

    def xmm(self, i):
        k, n, _ = self.reg(self.ins.op_register(i))
        if k != "x":
            raise Unsupported("ymm")
        return n

    def mmx(self, i):
        k, n, _ = self.reg(self.ins.op_register(i))
        if k != "m":
            raise Unsupported("not an MMX register")
        return n

    def xsrc(self, i, sz=None):
        ins = self.ins
        if ins.op_kind(i) == OK.REGISTER:
            return f"c->x[{self.xmm(i)}]"
        if ins.op_kind(i) == OK.MEMORY:
            return f"XLD{self.ms()}({self.addr()}, {sz or self.size(i)})"
        raise Unsupported("xmm src")

    def target(self, t):
        if t in self.labels:
            # a jump backwards closes a loop: LOOPMARK records where (empty unless built with -DUEW_LOOPTRACK), so the
            # thread dump can show which loop a busy thread is stuck in
            ins = getattr(self, "ins", None)
            if ins is not None and t <= ins.ip:
                if self.spin_loop(t, ins):
                    # a spin-wait on memory another thread changes: the call makes the compiler read it again each
                    # time round, and lets the other green threads on this carrier run now and then
                    return f"SPILL(); rt_pause(c); FILL(); LOOPMARK({h(ins.ip)}) goto L_{t:x};"
                return f"if (--rt_loop_budget < 0) {{ SPILL(); rt_loop_tick(c, {h(ins.ip)}); FILL(); }} LOOPMARK({h(ins.ip)}) goto L_{t:x};"
            return f"goto L_{t:x};"
        # flags can be live across a jump into a fragment, so hand them over
        fl = "SPILL(); " if self.p.func_start(t) or not self.p.flags_live(t) else "rt_xfl = rt_flags(&F); SPILL(); "
        if t in self.p.roots:
            return f"{fl}TAIL F_{t:x}(c); return;"
        return f"{fl}TAIL rt_jump_fn(c, {h(t)})(c); return;"

    def lift(self):
        self.out = []
        order = sorted(self.labels)
        bad = 0
        for lab in order:
            self.out.append(f"L_{lab:x}:")
            a = lab
            while True:
                try:
                    ins = self.p.decode(a)
                except Exception:
                    self.emit(f"SPILL(); rt_trap(c, {h(a)}, \"decode\"); return;")
                    break
                self.ins = ins
                if ins.code == I.Code.INVALID:
                    self.emit(f"SPILL(); rt_trap(c, {h(a)}, \"invalid\"); return;")
                    break
                self.emit(f"/* {a:x}: {ins} */") if self.p.comments else None
                try:
                    stop = self.one(ins)
                except Unsupported as e:
                    m = MN[ins.mnemonic]
                    self.p.unsupported[m] += 1
                    if len(self.p.unsupported_at[m]) < 5:
                        self.p.unsupported_at[m].append(a)
                    self.emit(f"SPILL(); rt_trap(c, {h(a)}, \"{m}: {str(e)[:40]}\"); return;")
                    bad += 1
                    stop = True
                if stop:
                    break
                a = ins.next_ip
                if a in self.labels:
                    self.emit(f"goto L_{a:x};")
                    break
                if a in self.p.roots:
                    # runs on into another root's code
                    self.emit(self.target(a))
                    break
        return bad

    def labels_switch(self, v):
        self.emit(f"switch ({v}) {{")
        for t in sorted(self.labels):
            self.emit(f"case {h(t)}: goto L_{t:x};")
        self.emit(f"default: SPILL(); TAIL rt_jump_fn(c, {v})(c); return;")
        self.emit("}")

    def flags(self, op, s, a, b, r):
        self.emit(f"FL({op}, {s * 8}, {a}, {b}, {r});")

    def one(self, ins):
        m = MN[ins.mnemonic]
        fn = getattr(self, "op_" + m, None)
        sse_fn = None if fn else SSE.get(m)
        if fn is None and sse_fn is None:
            raise Unsupported("no handler")
        # locked read-modify-writes (and xchg with memory, locked implicitly) run under ATOMIC_BEGIN/END: nothing in
        # cooperative builds, a lock per address in builds with real threads
        mem0 = ins.op_count > 0 and ins.op_kind(0) == OK.MEMORY
        mem1 = ins.op_count > 1 and ins.op_kind(1) == OK.MEMORY
        locked = (mem0 and ins.has_lock_prefix) or (m == "XCHG" and (mem0 or mem1))
        # an instruction that turns out unsupported halfway leaves nothing behind (its partial lines could leave a
        # brace open); the caller then emits the trap
        mark = len(self.out)
        try:
            if locked and self.atomic(ins, m, mem0):
                return
            if locked:
                self.emit(f"{{ uint64_t lk_ = {self.addr()}; ATOMIC_BEGIN(lk_);")
            r = sse_fn(self, ins, m) if sse_fn else fn(ins)
            if locked:
                self.emit("ATOMIC_END(lk_); }")
            return r
        except Unsupported:
            del self.out[mark:]
            raise

    # read-modify-writes that can loop on a compare-and-swap: the body only reads the memory operand once (as ov_) and
    # writes it once (nv_), and its flag updates come out the same when it runs again
    CAS_LOOP = {"ADD", "SUB", "AND", "OR", "XOR", "INC", "DEC", "NOT", "NEG", "BTS", "BTR", "BTC"}

    def spin_loop(self, t, jmp):
        """t..jmp is a short loop that only waits on memory: it reads, writes nothing to memory, calls nothing, and
        every address it reads is built from registers the loop leaves alone (so it can only end when another thread
        changes that memory). x86 code spins like this with plain loads; in C those could be hoisted out of the loop"""
        if jmp.ip - t > 40:
            return False
        try:
            body = []
            a = t
            while a < jmp.ip:
                x = self.p.decode(a)
                if x.code == I.Code.INVALID:
                    return False
                body.append(x)
                a = x.next_ip
            if a != jmp.ip or not body or len(body) > 10:
                return False
            reads, written = [], set()
            info = I.InstructionInfoFactory()
            for x in body:
                if x.flow_control not in (FC.NEXT, FC.CONDITIONAL_BRANCH, FC.UNCONDITIONAL_BRANCH):
                    return False
                if x.has_lock_prefix or MN[x.mnemonic] in ("XCHG", "CMPXCHG", "XADD"):
                    return False
                ii = info.info(x)
                for m in ii.used_memory():
                    if m.access in (I.OpAccess.WRITE, I.OpAccess.READ_WRITE, I.OpAccess.COND_WRITE, I.OpAccess.READ_COND_WRITE):
                        return False
                    reads.append(m)
                for r in ii.used_registers():
                    if r.access in (I.OpAccess.WRITE, I.OpAccess.READ_WRITE, I.OpAccess.COND_WRITE, I.OpAccess.READ_COND_WRITE):
                        written.add(I.RegisterExt.full_register(r.register))
            if not reads:
                return False
            for m in reads:
                for r in (m.base, m.index):
                    if r != I.Register.NONE and r != I.Register.RIP and I.RegisterExt.full_register(r) in written:
                        return False
            return True
        except Exception:
            return False

    def spin_wait(self, ins):
        """the instruction is the body of a tight loop: the next one jumps back to just before it"""
        try:
            nxt = self.p.decode(ins.next_ip)
        except Exception:
            return False
        if nxt.flow_control != FC.CONDITIONAL_BRANCH and nxt.flow_control != FC.UNCONDITIONAL_BRANCH:
            return False
        t = nxt.near_branch_target
        return t <= ins.ip and ins.ip - t <= 24

    def atomic(self, ins, m, mem0):
        """locked instructions as real atomic operations (AT* in rt.h: plain code in cooperative builds). False leaves
        the instruction to the ATOMIC_BEGIN/END fallback"""
        mi = 0 if mem0 else 1
        s = self.size(mi)
        if s not in (1, 2, 4, 8):
            return False
        b = s * 8
        if m == "XCHG":
            ri = 1 - mi
            self.emit(f"{{ uint64_t o_ = ATXCHG{b}({self.addr()}, {self.rd(ri)});")
            self.wr(ri, "o_")
            self.emit("}")
            return True
        if m == "CMPXCHG":
            acc = f"(R(0) & {MASK[s]})"
            self.emit(f"{{ uint64_t e_ = {acc}, d_ = ATCAS{b}({self.addr()}, e_, {self.rd(1)}), r_ = (e_ - d_) & {MASK[s]}; "
                      f"FL(F_SUB, {b}, e_, d_, r_);")
            if s == 4:
                self.emit("if (d_ != e_) R(0) = (uint32_t)d_; }")
            elif s == 8:
                self.emit("if (d_ != e_) R(0) = d_; }")
            else:
                self.emit(f"if (d_ != e_) R(0) = (R(0) & ~{MASK[s]}) | d_; }}")
            if self.spin_wait(ins):
                # a spin-wait on this CAS (often an atomic read: CAS 0 -> 0, which always "succeeds"): let the other
                # green threads on this carrier run now and then, since the one it waits for may be among them
                self.emit("SPILL(); rt_pause(c); FILL();")
            return True
        if m == "XADD":
            self.emit(f"{{ uint64_t b_ = {self.rd(1)}, a_ = ATADD{b}({self.addr()}, b_), r_ = (a_ + b_) & {MASK[s]}; FL(F_ADD, {b}, a_, b_, r_);")
            self.wr(1, "a_")
            self.emit("}")
            return True
        if m in ("BTS", "BTR", "BTC") and ins.op_kind(1) == OK.REGISTER:
            k, n, rs = self.reg(ins.op_register(1))
            off = f"(int64_t)({ST[rs]})R({n})"
            fn = {"BTS": "ATOR8", "BTR": "ATAND8", "BTC": "ATXOR8"}[m]
            bit = "(1ull << n_)" if m != "BTR" else "~(1ull << n_)"
            self.emit(f"{{ uint64_t ea_ = {self.addr()} + (({off}) >> 3); unsigned n_ = ({off}) & 7; uint64_t v_ = {fn}(ea_, {bit});")
            self.emit("rt_setcf(&F, (v_ >> n_) & 1); }")
            return True
        if m in self.CAS_LOOP and mem0:
            mark = len(self.out)
            self.emit(f"{{ uint64_t lk_ = {self.addr()}, ov_, nv_; do {{ ov_ = LD{b}(lk_);")
            self.cas = True
            try:
                getattr(self, "op_" + m)(ins)
            finally:
                self.cas = False
            body = "\n".join(self.out[mark + 1:])
            if body.count("nv_ = ") != 1 or re.search(r"\b(ST|LD)(8|16|32|64)\(", body):
                del self.out[mark:]
                return False
            self.emit(f"}} while (!ATCASOK{b}(lk_, ov_, nv_)); }}")
            return True
        return False

    # ---- data movement
    def op_MOV(self, ins):
        if ins.op_kind(0) == OK.REGISTER and ins.op_register(0) in SEGS:
            return
        if ins.op_kind(1) == OK.REGISTER and ins.op_register(1) in SEGS:
            self.wr(0, h(SEGS[ins.op_register(1)]))
            return
        if ins.op_kind(0) == OK.REGISTER and self.reg(ins.op_register(0))[0] == "x":
            raise Unsupported("mov xmm")
        self.wr(0, self.rd(1, self.size(0)))

    def op_MOVZX(self, ins):
        self.wr(0, self.rd(1))

    def op_MOVSX(self, ins):
        self.wr(0, self.sext(self.rd(1), self.size(1)))

    op_MOVSXD = op_MOVSX

    def op_LEA(self, ins):
        self.wr(0, self.addr())

    def op_XCHG(self, ins):
        self.emit(f"{{ uint64_t a_ = {self.rd(0)}, b_ = {self.rd(1)};")
        self.wr(0, "b_")
        self.wr(1, "a_")
        self.emit("}")

    def op_PUSH(self, ins):
        if self.p.bits == 32:
            v = self.rd(0, 4) if ins.op_kind(0) not in IMM else h(ins.immediate(0) & 0xFFFFFFFF)
            self.emit(f"{{ uint64_t v_ = {v}; R(4) -= 4; STS32(R(4), v_); }}")
            return
        v = self.rd(0, 8) if ins.op_kind(0) not in IMM else h(ins.immediate(0))
        self.emit(f"{{ uint64_t v_ = {v}; R(4) -= 8; STS64(R(4), v_); }}")

    def op_POP(self, ins):
        if self.p.bits == 32:
            self.emit("{ uint64_t v_ = LDS32(R(4)); R(4) += 4;")
        else:
            self.emit("{ uint64_t v_ = LDS64(R(4)); R(4) += 8;")
        self.wr(0, "v_")
        self.emit("}")

    def op_PUSHAD(self, ins):
        self.emit("{ uint64_t s_ = R(4); R(4) -= 32; STS32(R(4) + 28, R(0)); STS32(R(4) + 24, R(1)); STS32(R(4) + 20, R(2)); STS32(R(4) + 16, R(3));"
                  " STS32(R(4) + 12, s_); STS32(R(4) + 8, R(5)); STS32(R(4) + 4, R(6)); STS32(R(4), R(7)); }")

    def op_POPAD(self, ins):
        self.emit("R(7) = LDS32(R(4)); R(6) = LDS32(R(4) + 4); R(5) = LDS32(R(4) + 8); R(3) = LDS32(R(4) + 16); R(2) = LDS32(R(4) + 20);"
                  " R(1) = LDS32(R(4) + 24); R(0) = LDS32(R(4) + 28); R(4) += 32;")

    def op_PUSHFD(self, ins):
        self.emit("R(4) -= 4; STS32(R(4), rt_flags(&F));")

    def op_POPFD(self, ins):
        self.emit("rt_setflags(&F, LDS32(R(4))); R(4) += 4;")

    def op_PUSHFQ(self, ins):
        self.emit("R(4) -= 8; STS64(R(4), rt_flags(&F));")

    def op_POPFQ(self, ins):
        self.emit("rt_setflags(&F, LDS64(R(4))); R(4) += 8;")

    def op_LAHF(self, ins):
        self.emit("R(0) = (R(0) & ~0xFF00ull) | ((rt_flags(&F) & 0xD5) << 8) | 0x200;")

    def op_SAHF(self, ins):
        self.emit("rt_setflags(&F, (rt_flags(&F) & ~0xD5ull) | ((R(0) >> 8) & 0xD5));")

    def op_CLC(self, ins):
        self.emit("rt_setflags(&F, rt_flags(&F) & ~1ull);")

    def op_STC(self, ins):
        self.emit("rt_setflags(&F, rt_flags(&F) | 1);")

    def op_CMC(self, ins):
        self.emit("rt_setflags(&F, rt_flags(&F) ^ 1);")

    def op_CLD(self, ins):
        if self.p.bits == 32:
            self.emit("c->df = 0;")

    def op_STD(self, ins):
        self.emit("c->df = 1;")

    def op_NOP(self, ins):
        pass

    def op_PAUSE(self, ins):
        self.emit("SPILL(); rt_pause(c); FILL();")

    op_LFENCE = op_MFENCE = op_SFENCE = op_PREFETCHT0 = op_PREFETCHT1 = op_PREFETCHT2 = op_NOP
    # x87 is only touched for control/status words on x64 (CRT float setup); keep the defaults
    op_FLDCW = op_FNINIT = op_FNCLEX = op_FWAIT = op_WAIT = op_FNOP = op_NOP

    def op_FNSTCW(self, ins):
        self.wr(0, "0x27F")

    def op_FNSTSW(self, ins):
        self.wr(0, "0")

    op_FSTCW, op_FSTSW, op_FINIT, op_FCLEX = op_FNSTCW, op_FNSTSW, op_NOP, op_NOP
    op_PREFETCHNTA = op_PREFETCHW = op_ENDBR64 = op_ENDBR32 = op_NOP
    # CET shadow stack: without CET these leave the register untouched
    op_RDSSPQ = op_RDSSPD = op_INCSSPQ = op_INCSSPD = op_SETSSBSY = op_SAVEPREVSSP = op_RSTORSSP = op_NOP

    def op_XLATB(self, ins):
        base = "(uint32_t)R(3)" if self.p.bits == 32 else "R(3)"
        self.emit(f"R(0) = (R(0) & ~0xFFull) | LD8({base} + (uint8_t)R(0));")

    def op_CBW(self, ins):
        self.emit("R(0) = (R(0) & ~0xFFFFull) | (uint16_t)(int16_t)(int8_t)R(0);")

    def op_CWDE(self, ins):
        self.emit("R(0) = (uint32_t)(int32_t)(int16_t)R(0);")

    def op_CDQE(self, ins):
        self.emit("R(0) = (uint64_t)(int64_t)(int32_t)R(0);")

    def op_CWD(self, ins):
        self.emit("R(2) = (R(2) & ~0xFFFFull) | (((int16_t)R(0) < 0) ? 0xFFFF : 0);")

    def op_CDQ(self, ins):
        self.emit("R(2) = ((int32_t)R(0) < 0) ? 0xFFFFFFFFull : 0;")

    def op_CQO(self, ins):
        self.emit("R(2) = ((int64_t)R(0) < 0) ? ~0ull : 0;")

    def op_BSWAP(self, ins):
        s = self.size(0)
        self.wr(0, f"BSWAP{s * 8}({self.rd(0)})")

    # ---- arithmetic
    def _alu(self, ins, op, expr, flag, store=True):
        s = self.size(0)
        a, b = self.rd(0), self.rd(1, s)
        if ins.op_kind(1) in IMM:
            b = h(ins.immediate(1) & ((1 << (8 * s)) - 1))
        self.emit(f"{{ uint64_t a_ = {a}, b_ = {b}, r_ = ({expr}) & {MASK[s]};")
        self.flags(flag, s, "a_", "b_", "r_")
        if store:
            self.wr(0, "r_")
        self.emit("}")

    def op_ADD(self, ins):
        self._alu(ins, "+", "a_ + b_", "F_ADD")

    def op_SUB(self, ins):
        self._alu(ins, "-", "a_ - b_", "F_SUB")

    def op_CMP(self, ins):
        self._alu(ins, "-", "a_ - b_", "F_SUB", False)

    def op_AND(self, ins):
        self._alu(ins, "&", "a_ & b_", "F_LOGIC")

    def op_TEST(self, ins):
        self._alu(ins, "&", "a_ & b_", "F_LOGIC", False)

    def op_OR(self, ins):
        self._alu(ins, "|", "a_ | b_", "F_LOGIC")

    def op_XOR(self, ins):
        if ins.op_kind(0) == OK.REGISTER and ins.op_kind(1) == OK.REGISTER and ins.op_register(0) == ins.op_register(1):
            s = self.size(0)
            self.wr(0, "0")
            self.flags("F_LOGIC", s, "0", "0", "0")
            return
        self._alu(ins, "^", "a_ ^ b_", "F_LOGIC")

    def op_ADC(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t ci_ = CF(&F), a_ = {self.rd(0)}, b_ = {self.rd(1, s)}, r_ = (a_ + b_ + ci_) & {MASK[s]};")
        self.emit(f"F.fcin = ci_; FL(F_ADC, {s * 8}, a_, b_, r_);")
        self.wr(0, "r_")
        self.emit("}")

    def op_SBB(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t ci_ = CF(&F), a_ = {self.rd(0)}, b_ = {self.rd(1, s)}, r_ = (a_ - b_ - ci_) & {MASK[s]};")
        self.emit(f"F.fcin = ci_; FL(F_SBB, {s * 8}, a_, b_, r_);")
        self.wr(0, "r_")
        self.emit("}")

    def op_INC(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t a_ = {self.rd(0)}, r_ = (a_ + 1) & {MASK[s]}; F.fcin = CF(&F); FL(F_INC, {s * 8}, a_, 1, r_);")
        self.wr(0, "r_")
        self.emit("}")

    def op_DEC(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t a_ = {self.rd(0)}, r_ = (a_ - 1) & {MASK[s]}; F.fcin = CF(&F); FL(F_DEC, {s * 8}, a_, 1, r_);")
        self.wr(0, "r_")
        self.emit("}")

    def op_NEG(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t b_ = {self.rd(0)}, r_ = (0 - b_) & {MASK[s]}; FL(F_SUB, {s * 8}, 0, b_, r_);")
        self.wr(0, "r_")
        self.emit("}")

    def op_NOT(self, ins):
        s = self.size(0)
        self.wr(0, f"(~{self.rd(0)}) & {MASK[s]}")

    def _shift(self, ins, kind):
        s = self.size(0)
        cnt = "R(1)" if ins.op_kind(1) == OK.REGISTER else h(ins.immediate(1))
        cm = 63 if s == 8 else 31
        self.emit(f"{{ unsigned n_ = (unsigned)({cnt}) & {cm}; if (n_) {{ uint64_t a_ = {self.rd(0)}, r_;")
        if kind in ("RCL", "RCR"):
            w = s * 8
            mod = f" % {w + 1}" if w < 32 else ""
            self.emit(f"unsigned k_ = n_{mod}; uint64_t fl_ = rt_flags(&F), cf_ = fl_ & 1, of_; r_ = a_;")
            if kind == "RCL":
                self.emit(f"for (unsigned i_ = 0; i_ < k_; i_++) {{ uint64_t o_ = (r_ >> {w - 1}) & 1; r_ = ((r_ << 1) | cf_) & {MASK[s]}; cf_ = o_; }}")
                self.emit(f"of_ = ((r_ >> {w - 1}) & 1) ^ cf_;")
            else:
                self.emit(f"of_ = ((a_ >> {w - 1}) & 1) ^ cf_;")
                self.emit(f"for (unsigned i_ = 0; i_ < k_; i_++) {{ uint64_t o_ = r_ & 1; r_ = (r_ >> 1) | (cf_ << {w - 1}); cf_ = o_; }}")
            self.emit("rt_setflags(&F, (fl_ & ~0x801ull) | cf_ | (of_ << 11));")
        if kind == "SHL":
            self.emit(f"r_ = (a_ << n_) & {MASK[s]}; FL(F_SHL, {s * 8}, a_, n_, r_);")
        elif kind == "SHR":
            self.emit(f"r_ = a_ >> n_; FL(F_SHR, {s * 8}, a_, n_, r_);")
        elif kind == "SAR":
            self.emit(f"r_ = (uint64_t)(({ST[s]})a_ >> (n_ > {s * 8 - 1} ? {s * 8 - 1} : n_)) & {MASK[s]}; FL(F_SAR, {s * 8}, a_, n_, r_);")
        elif kind in ("ROL", "ROR"):
            self.emit(f"unsigned k_ = n_ % {s * 8}; r_ = {kind}{s * 8}(a_, k_);")
            self.emit(f"rt_rotflags(&F, r_, {s * 8}, {1 if kind == 'ROL' else 0});")
        self.wr(0, "r_")
        self.emit("}" + self._zext_on_zero(ins) + " }")

    def _zext_on_zero(self, ins):
        if self.size(0) == 4 and ins.op_kind(0) == OK.REGISTER:
            n = self.reg(ins.op_register(0))[1]
            return f" else R({n}) = (uint32_t)R({n});"
        return ""

    def op_RCL(self, ins):
        self._shift(ins, "RCL")

    def op_RCR(self, ins):
        self._shift(ins, "RCR")

    def op_SHL(self, ins):
        self._shift(ins, "SHL")

    op_SAL = op_SHL

    def op_SHR(self, ins):
        self._shift(ins, "SHR")

    def op_SAR(self, ins):
        self._shift(ins, "SAR")

    def op_ROL(self, ins):
        self._shift(ins, "ROL")

    def op_ROR(self, ins):
        self._shift(ins, "ROR")

    def _shxd(self, ins, left):
        s = self.size(0)
        cnt = "R(1)" if ins.op_kind(2) == OK.REGISTER else h(ins.immediate(2))
        cm = 63 if s == 8 else 31
        w = s * 8
        self.emit(f"{{ unsigned n_ = (unsigned)({cnt}) & {cm}; if (n_) {{ uint64_t a_ = {self.rd(0)}, b_ = {self.rd(1)}, r_;")
        if left:
            self.emit(f"r_ = ((a_ << n_) | (b_ >> ({w} - n_))) & {MASK[s]}; FL(F_SHL, {w}, a_, n_, r_);")
        else:
            self.emit(f"r_ = ((a_ >> n_) | (b_ << ({w} - n_))) & {MASK[s]}; FL(F_SHR, {w}, a_, n_, r_);")
        self.wr(0, "r_")
        self.emit("}" + self._zext_on_zero(ins) + " }")

    def op_SHLD(self, ins):
        self._shxd(ins, True)

    def op_SHRD(self, ins):
        self._shxd(ins, False)

    def op_IMUL(self, ins):
        if ins.op_count == 1:
            s = self.size(0)
            src = self.rd(0)
            if s == 8:
                self.emit(f"{{ int64_t hi_; uint64_t lo_ = MULS64((int64_t)R(0), (int64_t){src}, &hi_); R(0) = lo_; R(2) = (uint64_t)hi_;")
                self.emit("F.fcin = (hi_ != ((int64_t)lo_ >> 63)); FL(F_MUL, 64, 0, 0, lo_); }")
            else:
                w = s * 8
                self.emit(f"{{ int64_t p_ = (int64_t)({ST[s]})R(0) * (int64_t)({ST[s]}){src};")
                if s == 1:
                    self.emit("R(0) = (R(0) & ~0xFFFFull) | (uint16_t)p_;")
                elif s == 2:
                    self.emit("R(0) = (R(0) & ~0xFFFFull) | (uint16_t)p_; R(2) = (R(2) & ~0xFFFFull) | (uint16_t)(p_ >> 16);")
                else:
                    self.emit("R(0) = (uint32_t)p_; R(2) = (uint32_t)(p_ >> 32);")
                self.emit(f"F.fcin = (p_ != ({ST[s]})p_); FL(F_MUL, {w}, 0, 0, (uint64_t)p_ & {MASK[s]}); }}")
            return
        s = self.size(0)
        a = self.rd(1, s) if ins.op_count == 3 else self.rd(0)
        b = h(ins.immediate(2)) if ins.op_count == 3 else self.rd(1, s)
        w = s * 8
        if s == 8:
            self.emit(f"{{ int64_t hi_; uint64_t r_ = MULS64((int64_t){a}, (int64_t){b}, &hi_); F.fcin = (hi_ != ((int64_t)r_ >> 63));")
        else:
            self.emit(f"{{ int64_t p_ = (int64_t)({ST[s]}){a} * (int64_t)({ST[s]}){b}; uint64_t r_ = (uint64_t)p_ & {MASK[s]}; F.fcin = (p_ != ({ST[s]})p_);")
        self.emit(f"FL(F_MUL, {w}, 0, 0, r_);")
        self.wr(0, "r_")
        self.emit("}")

    def op_MUL(self, ins):
        s = self.size(0)
        src = self.rd(0)
        if s == 8:
            self.emit(f"{{ uint64_t hi_, lo_ = MULU64(R(0), {src}, &hi_); R(0) = lo_; R(2) = hi_; F.fcin = hi_ != 0; FL(F_MUL, 64, 0, 0, lo_); }}")
        elif s == 4:
            self.emit(f"{{ uint64_t p_ = (uint64_t)(uint32_t)R(0) * (uint32_t){src}; R(0) = (uint32_t)p_; R(2) = p_ >> 32; F.fcin = (p_ >> 32) != 0; FL(F_MUL, 32, 0, 0, (uint32_t)p_); }}")
        elif s == 2:
            self.emit(f"{{ uint32_t p_ = (uint32_t)(uint16_t)R(0) * (uint16_t){src}; R(0) = (R(0) & ~0xFFFFull) | (uint16_t)p_; R(2) = (R(2) & ~0xFFFFull) | (p_ >> 16); F.fcin = (p_ >> 16) != 0; FL(F_MUL, 16, 0, 0, (uint16_t)p_); }}")
        else:
            self.emit(f"{{ uint32_t p_ = (uint32_t)(uint8_t)R(0) * (uint8_t){src}; R(0) = (R(0) & ~0xFFFFull) | (uint16_t)p_; F.fcin = (p_ >> 8) != 0; FL(F_MUL, 8, 0, 0, (uint8_t)p_); }}")

    def _div(self, ins, signed):
        s = self.size(0)
        src = self.rd(0)
        fn = "IDIV" if signed else "DIV"
        # the instruction's address, for the report if it divides by zero
        self.emit(f"rt_div_ip = {h(ins.ip)}; SPILL(); rt_{fn.lower()}{s * 8}(c, {src}); FILL();")

    def op_DIV(self, ins):
        self._div(ins, False)

    def op_IDIV(self, ins):
        self._div(ins, True)

    def op_CMPXCHG(self, ins):
        s = self.size(0)
        acc = f"(R(0) & {MASK[s]})"
        self.emit(f"{{ uint64_t d_ = {self.rd(0)}, r_ = ({acc} - d_) & {MASK[s]}; FL(F_SUB, {s * 8}, {acc}, d_, r_);")
        self.emit(f"if (d_ == {acc}) {{")
        self.wr(0, self.rd(1))
        self.emit("} else {")
        if s == 4:
            self.emit("R(0) = (uint32_t)d_;")
        elif s == 8:
            self.emit("R(0) = d_;")
        else:
            self.emit(f"R(0) = (R(0) & ~{MASK[s]}) | d_;")
        self.emit("SPILL(); rt_cas_miss(c); FILL();")
        self.emit("} }")

    def op_CMPXCHG16B(self, ins):
        self.emit(f"SPILL(); rt_cmpxchg16b(c, &F, {self.addr()}); FILL();")

    def op_XADD(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t a_ = {self.rd(0)}, b_ = {self.rd(1)}, r_ = (a_ + b_) & {MASK[s]}; FL(F_ADD, {s * 8}, a_, b_, r_);")
        self.wr(1, "a_")
        self.wr(0, "r_")
        self.emit("}")

    def _bt(self, ins, op):
        s = self.size(0)
        if ins.op_kind(0) == OK.MEMORY and ins.op_kind(1) == OK.REGISTER:
            k, n, rs = self.reg(ins.op_register(1))
            off = f"(int64_t)({ST[rs]})R({n})"
            self.emit(f"{{ uint64_t ea_ = {self.addr()} + (({off}) >> 3); unsigned n_ = ({off}) & 7; uint64_t v_ = LD8(ea_);")
            self.emit("rt_setcf(&F, (v_ >> n_) & 1);")
            if op:
                self.emit(f"ST8(ea_, {op.replace('V', 'v_').replace('B', '(1ull << n_)')});")
            self.emit("}")
            return
        bits = s * 8
        cnt = self.rd(1) if ins.op_kind(1) != OK.REGISTER else self.rd(1)
        self.emit(f"{{ uint64_t v_ = {self.rd(0)}; unsigned n_ = (unsigned)({cnt}) & {bits - 1};")
        self.emit("rt_setcf(&F, (v_ >> n_) & 1);")
        if op:
            self.wr(0, op.replace("V", "v_").replace("B", "(1ull << n_)"))
        self.emit("}")

    def op_BT(self, ins):
        self._bt(ins, None)

    def op_BTS(self, ins):
        self._bt(ins, "V | B")

    def op_BTR(self, ins):
        self._bt(ins, "V & ~B")

    def op_BTC(self, ins):
        self._bt(ins, "V ^ B")

    def op_BSF(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t v_ = {self.rd(1)}; rt_setzf(&F, v_ == 0); if (v_) {{")
        self.wr(0, "CTZ64(v_)")
        self.emit("} }")

    def op_BSR(self, ins):
        self.emit(f"{{ uint64_t v_ = {self.rd(1)}; rt_setzf(&F, v_ == 0); if (v_) {{")
        self.wr(0, "63 - CLZ64(v_)")
        self.emit("} }")

    def op_TZCNT(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t v_ = {self.rd(1)}; uint64_t r_ = v_ ? CTZ64(v_) : {s * 8}; rt_setcfzf(&F, v_ == 0, r_ == 0);")
        self.wr(0, "r_")
        self.emit("}")

    def op_LZCNT(self, ins):
        s = self.size(0)
        self.emit(f"{{ uint64_t v_ = {self.rd(1)}; uint64_t r_ = v_ ? CLZ64(v_) - {64 - s * 8} : {s * 8}; rt_setcfzf(&F, v_ == 0, r_ == 0);")
        self.wr(0, "r_")
        self.emit("}")

    def op_POPCNT(self, ins):
        self.emit(f"{{ uint64_t r_ = POPCNT64({self.rd(1)}); rt_setflags(&F, r_ ? 0 : 0x40);")
        self.wr(0, "r_")
        self.emit("}")

    # ---- conditionals
    def cc(self, ins):
        return f"CC_{CCN[ins.condition_code]}(&F)"

    def op_SETcc(self, ins):
        self.wr(0, self.cc(ins))

    def op_CMOVcc(self, ins):
        s = self.size(0)
        self.emit(f"if ({self.cc(ins)}) {{")
        self.wr(0, self.rd(1))
        self.emit("}")
        if s == 4:
            self.emit(f"else {{ {self._zext32(ins)} }}")

    def _zext32(self, ins):
        k, n, _ = self.reg(ins.op_register(0))
        return f"R({n}) = (uint32_t)R({n});"

    # ---- control flow
    def op_Jcc(self, ins):
        t = ins.near_branch_target
        self.emit(f"if ({self.cc(ins)}) {{ {self.target(t)} }}")

    def op_JMP(self, ins):
        if ins.op_kind(0) in (OK.NEAR_BRANCH64, OK.NEAR_BRANCH32):
            self.emit(self.target(ins.near_branch_target))
            return True
        v = self.rd(0, self.p.ptr)
        targets = [t for t in self.p.jt.get(ins.ip, []) if t in self.labels or t in self.p.roots]
        if not targets:
            self.emit(f"{{ static IC ic_ = IC_INIT; uint64_t t_ = {v}; SPILL(); GuestFn f_ = t_ == ic_.a ? ic_.f : rt_ic_fn(c, t_, &ic_); TAIL f_(c); return; }}")
            return True
        self.emit(f"switch ({v}) {{")
        for t in targets:
            self.emit(f"case {h(t)}: {self.target(t)}")
        self.emit(f"default: SPILL(); TAIL rt_jump_fn(c, {v})(c); return;")
        self.emit("}")
        return True

    def op_CALL(self, ins):
        nxt = h(ins.next_ip)
        near = ins.op_kind(0) in (OK.NEAR_BRANCH64, OK.NEAR_BRANCH32)
        sj = ins.near_branch_target if near else (ins.ip_rel_memory_address if ins.is_ip_rel_memory_operand else 0)
        if sj and self.p.is_setjmp(sj):
            # returns twice: the host setjmp has to live in this frame
            # after a longjmp lands here the runtime has put the restored registers in the CPU struct
            self.emit(f"{{ SPILL(); jmp_buf* sj_ = rt_sj_slot(c, R(1), R(2), {nxt}); if (!setjmp(*sj_)) R(0) = 0; else FILL(); }}")
            return
        P = self.p.ptr
        push = f"R(4) -= {P}; ST{P * 8}(R(4), {nxt});"
        if near and ins.near_branch_target in self.p.sj_funcs:
            # the guest setjmp fills its buffer; a host setjmp here is where a longjmp to this return address lands
            t = ins.near_branch_target
            call = f"F_{t:x}(c);" if t in self.p.roots else f"rt_call(c, {h(t)});"
            self.emit(f"{push} SPILL(); {call} FILL(); {{ SPILL(); jmp_buf* sj_ = rt_sj_slot32(c, LDS32(R(4)), {nxt}); if (setjmp(*sj_)) FILL(); }}")
            return
        if near:
            t = ins.near_branch_target
            call = f"F_{t:x}(c);" if t in self.p.roots else f"rt_call(c, {h(t)});"
            # 32-bit code that hands flags across a call: to a target that reads them on entry, or back from a callee
            # whose flags are read after it returns
            pre = post = ""
            if self.p.bits == 32:
                if not self.p.func_start(t) and self.p.flags_read_first(t):
                    pre = "rt_xfl = rt_flags(&F); "
                if self.p.flags_live_after_call(ins.next_ip):
                    post = " F.fop = F_RAW; F.rawfl = rt_xfl;"
            self.emit(f"{push} {pre}SPILL(); {call} FILLV();{post}")
        else:
            self.emit(f"{{ static IC ic_ = IC_INIT; uint64_t t_ = {self.rd(0, P)}; {push} SPILL(); if (t_ == ic_.a) ic_.f(c); else rt_call_ic(c, t_, &ic_); FILLV(); }}")

    def op_RET(self, ins):
        extra = ins.immediate(0) if ins.op_count else 0
        fl = "rt_xfl = rt_flags(&F); " if self.root in getattr(self.p, "flag_ret", ()) else ""
        self.emit(f"{fl}R(4) += {self.p.ptr + extra}; SPILL(); return;")
        return True

    def op_INT3(self, ins):
        self.emit(f"SPILL(); rt_trap(c, {h(ins.ip)}, \"int3\"); return;")
        return True

    def op_UD2(self, ins):
        self.emit(f"SPILL(); rt_trap(c, {h(ins.ip)}, \"ud2\"); return;")
        return True

    def op_INT(self, ins):
        self.emit(f"SPILL(); rt_trap(c, {h(ins.ip)}, \"int\"); return;")
        return True

    op_HLT = op_INT

    def op_LEAVE(self, ins):
        if self.p.bits == 32:
            self.emit("R(4) = (uint32_t)R(5); R(5) = LDS32(R(4)); R(4) += 4;")
        else:
            self.emit("R(4) = R(5); R(5) = LDS64(R(4)); R(4) += 8;")

    def op_FXSAVE(self, ins):
        self.emit(f"rt_fxsave(c, {self.addr()});")

    def op_FXSAVE64(self, ins):
        self.op_FXSAVE(ins)

    def op_FXRSTOR(self, ins):
        self.emit(f"rt_fxrstor(c, {self.addr()});")

    def op_FXRSTOR64(self, ins):
        self.op_FXRSTOR(ins)

    def op_CPUID(self, ins):
        self.emit("SPILL(); rt_cpuid(c); FILL();")

    def op_XGETBV(self, ins):
        self.emit("SPILL(); rt_xgetbv(c); FILL();")

    def op_RDTSC(self, ins):
        self.emit("SPILL(); rt_rdtsc(c); FILL();")

    def op_RDTSCP(self, ins):
        self.emit("SPILL(); rt_rdtsc(c); FILL(); R(1) = 0;")

    def _string(self, ins, name):
        s = I.MemorySizeInfo(ins.memory_size).size
        rep = "1" if ins.has_rep_prefix else ("2" if ins.has_repne_prefix else "0")
        fl = "&F, " if name in ("scas", "cmps") else ""
        self.emit(f"SPILL(); rt_{name}(c, {fl}{s}, {rep}); FILL();")

    def op_MOVSB(self, ins):
        self._string(ins, "movs")

    op_MOVSW = op_MOVSQ = op_MOVSB

    def op_STOSB(self, ins):
        self._string(ins, "stos")

    op_STOSW = op_STOSD = op_STOSQ = op_STOSB

    def op_LODSB(self, ins):
        self._string(ins, "lods")

    op_LODSW = op_LODSD = op_LODSQ = op_LODSB

    def op_SCASB(self, ins):
        self._string(ins, "scas")

    op_SCASW = op_SCASD = op_SCASQ = op_SCASB

    def op_CMPSB(self, ins):
        self._string(ins, "cmps")

    op_CMPSW = op_CMPSQ = op_CMPSB

    def op_MOVSD(self, ins):
        if ins.op_count == 0 or ins.op_kind(0) in (OK.MEMORY_ESRDI, OK.MEMORY_ESEDI, OK.MEMORY_ESDI):
            return self._string(ins, "movs")
        return SSE["MOVSD"](self, ins, "MOVSD")

    def op_CMPSD(self, ins):
        if ins.op_count == 0 or ins.op_kind(0) != OK.REGISTER:
            return self._string(ins, "cmps")
        return SSE.get("CMPSD")(self, ins, "CMPSD")


for _cc in ("O", "NO", "B", "AE", "E", "NE", "BE", "A", "S", "NS", "P", "NP", "L", "GE", "LE", "G"):
    setattr(Func, "op_SET" + _cc, Func.op_SETcc)
    setattr(Func, "op_CMOV" + _cc, Func.op_CMOVcc)
    setattr(Func, "op_J" + _cc, Func.op_Jcc)
for _a, _b in (("JZ", "E"), ("JNZ", "NE"), ("JC", "B"), ("JNC", "AE")):
    setattr(Func, "op_" + _a, Func.op_Jcc)

from .sse import SSE  # noqa: E402
from . import x87  # noqa: E402,F401
