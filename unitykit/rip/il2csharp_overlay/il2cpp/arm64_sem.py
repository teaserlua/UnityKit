import os, sys
"""ARM64 (AArch64) symbolic execution for IL2CPP method bodies.

Turns the capstone instructions of one CFG block into C# statements, using the
same metadata lookups as the x64 lifter (call names, metadata usage slots,
instance/static field offsets). Covered, roughly in order of how often IL2CPP
emits it:
  - register moves/consts, integer + float arithmetic, compares/branches
  - field loads/stores off typed objects, statics via klass->static_fields
  - metadata usage cells (adrp+ldr): string literals, typeof, MethodInfo
  - direct calls (bl / tail b) with AAPCS64 argument mapping, vtable calls
  - array length / element access
  - IL2CPP plumbing (runtime-metadata init guards, class-init checks,
    null/bounds-check throw stubs) is recognised and dropped
Anything not understood becomes `/* lift failed: ... */`, so RipKit's
transplant keeps the stub instead of trusting a half-lifted body.
"""
import re

KLASS_STATIC_FIELDS = 0xB8
KLASS_INITIALIZED = 0xE4
KLASS_VTABLE = 0x138
METHOD_KLASS = 0x28          # MethodInfo->klass (Unity 2022+/6 layout)
ARR_LEN = 0x18
ARR_DATA = 0x20

E_VOID, E_BOOL, E_CHAR, E_I1, E_U1, E_I2, E_U2, E_I4, E_U4, E_I8, E_U8, E_R4, E_R8, E_STR = range(1, 15)
E_VALUETYPE, E_CLASS, E_GENINST, E_I, E_U, E_OBJECT, E_SZARRAY = 0x11, 0x12, 0x15, 0x18, 0x19, 0x1C, 0x1D
INTS = (E_I1, E_U1, E_I2, E_U2, E_I4, E_U4, E_I8, E_U8, E_CHAR, E_I, E_U)

# Il2CppDefaults field offsets (corlib, corlib_gen, then the *_class pointers) -> C# type
_IL2CPP_DEFAULTS = {'0x10': 'object', '0x18': 'byte', '0x28': 'bool', '0x30': 'sbyte', '0x38': 'short',
                    '0x40': 'ushort', '0x48': 'int', '0x50': 'uint', '0x58': 'IntPtr', '0x60': 'UIntPtr',
                    '0x68': 'long', '0x70': 'ulong', '0x78': 'float', '0x80': 'double', '0x88': 'char', '0x90': 'string'}

# pseudo types for values whose metadata type we only know by kind
T_STR, T_BOOL, T_I4, T_R4, T_R8 = ('#str',), ('#bool',), ('#i4',), ('#r4',), ('#r8',)
_PSEUDO_E = {T_STR: E_STR, T_BOOL: E_BOOL, T_I4: E_I4, T_R4: E_R4, T_R8: E_R8}
_PSEUDO_N = {T_STR: 'string', T_BOOL: 'bool', T_I4: 'int', T_R4: 'float', T_R8: 'double'}

_COND = {'eq': '==', 'ne': '!=', 'lt': '<', 'ge': '>=', 'gt': '>', 'le': '<=',
         'lo': '<', 'hs': '>=', 'hi': '>', 'ls': '<=', 'cc': '<', 'cs': '>=',
         'mi': '<', 'pl': '>='}
_SIMPLE_RX = re.compile(r'^[\w.\[\]@]+$|^"(?:[^"\\]|\\.)*"$|^-?\d+(\.\d+)?f?$')


def _movi_bytes(op_str):
    """bytes (16) a `movi` writes: 'v0.2s, #1, lsl #16' / 'v0.4h, #1' / 'd0, #0xff00..' / 'v0.2d, #0xffff..'"""
    import re as _re
    m = _re.match(r'\s*(?:v\d+\.(\d+)([bhsd])|d\d+)\s*,\s*#(0x[0-9a-fA-F]+|\d+)(?:\s*,\s*(lsl|msl)\s*#(\d+))?\s*$', op_str)
    if not m:
        return None
    cnt, kind, imm, sh, amt = m.groups()
    imm = int(imm, 16) if imm.startswith('0x') else int(imm)
    if cnt is None:                      # movi dN, #imm64 (upper 64 bits zeroed)
        return (imm & 0xFFFFFFFFFFFFFFFF).to_bytes(8, 'little') + bytes(8)
    lane = {'b': 1, 'h': 2, 's': 4, 'd': 8}[kind]
    cnt = int(cnt)
    if sh == 'lsl':
        imm <<= int(amt)
    elif sh == 'msl':
        imm = (imm << int(amt)) | ((1 << int(amt)) - 1)
    raw = (imm & ((1 << (8 * lane)) - 1)).to_bytes(lane, 'little') * cnt
    return raw + bytes(16 - len(raw))


class Unsupported(Exception):
    pass


class Val:
    """kind: expr | zero | saved | sp | page | addr | meta | klass | statics |
    plumb | klassof | vfn | vmeth | arrdata | elemptr | addrof | bad"""
    __slots__ = ('text', 'ty', 'kind', 'x', 'lanes', 'raw')

    def __init__(self, text, ty=None, kind='expr', x=None):
        self.text, self.ty, self.kind, self.x = text, ty, kind, x
        self.lanes = None        # 2-lane float vectors (v.2s): (lane0 Val, lane1 Val)
        self.raw = None          # known constant bytes (rodata loads, movi patterns, fmov immediates)

    def __repr__(self):
        return 'Val(%r,%s)' % (self.text, self.kind)

    def imm(self):
        if self.kind == 'zero':
            return 0
        return self.x[1] if isinstance(self.x, tuple) and self.x[0] == 'imm' else None


def canon(r):
    """capstone register name -> state key: x0..x30 / v0..v31 / sp / zr"""
    r = r.lower()
    if r in ('xzr', 'wzr'):
        return 'zr'
    if r in ('sp', 'wsp'):
        return 'sp'
    if r == 'fp':
        return 'x29'
    if r == 'lr':
        return 'x30'
    if r[0] in 'xw' and r[1:].isdigit():
        return 'x' + r[1:]
    if r[0] in 'bhsdqv' and r[1:].split('.')[0].isdigit():
        return 'v' + r[1:].split('.')[0]
    return r


def par(t):
    if _SIMPLE_RX.match(t):
        return t
    if t.startswith('(') and t.endswith(')'):
        d = 0
        for i, ch in enumerate(t):
            d += ch == '('
            d -= ch == ')'
            if d == 0 and i < len(t) - 1:
                break
        else:
            return t
    if re.match(r'^[\w.]+\([^()]*\)$', t):
        return t
    return '(%s)' % t


class Arm64Sem:
    def __init__(self, L, m, td):
        self.L, self.il, self.meta, self.bin = L, L.il, L.meta, L.bin
        self.m, self.td = m, td
        self.tmp_n = 0
        self.decls = {}          # local name -> C# type
        self.spills = {}         # stack offset -> Val (named local) seen anywhere in the method
        self.local_hints = {}    # local name -> type it is stored/returned/passed as
        self.inside = lambda va: False
        cache = getattr(L, '_a64_noreturn', None)
        if cache is None:
            cache = L._a64_noreturn = {}
        self.noreturn_cache = cache

    # ---------------- type helpers ----------------
    def ty(self, idx):
        try:
            return self.il.types[idx]
        except Exception:
            return None

    @staticmethod
    def etype(t):
        if not t:
            return 0
        if t in _PSEUDO_E:
            return _PSEUDO_E[t]
        try:
            return (t[1] >> 16) & 0xFF
        except Exception:
            return 0

    @staticmethod
    def byref(t):
        try:
            return bool(t) and t not in _PSEUDO_E and bool((t[1] >> 30) & 1)
        except Exception:
            return False

    def tname(self, t):
        if t in _PSEUDO_N:
            return _PSEUDO_N[t]
        if self.etype(t) in (0x13, 0x1E) and self.m.generic_container == -1 and self.td.generic_container == -1:
            return None
        try:
            n = self.il.type_name(t)
        except Exception:
            return None
        return re.sub(r'_\d+<', '<', n) if n else n

    def td_of(self, t):
        if not t or t in _PSEUDO_E:
            return None
        try:
            return self.il.td_of_ty(t)
        except Exception:
            return None

    def is_enum_ty(self, t):
        td = self.td_of(t)
        return td is not None and self.meta.typedefs[td].is_enum

    def is_struct(self, t):
        e = self.etype(t)
        if e in (E_VALUETYPE, E_GENINST):
            td = self.td_of(t)
            if td is None:
                return e == E_VALUETYPE
            d = self.meta.typedefs[td]
            return d.is_valuetype and not d.is_enum
        return False

    def is_float(self, t):
        return self.etype(t) in (E_R4, E_R8)

    def is_ref(self, t):
        e = self.etype(t)
        return e in (E_STR, E_CLASS, E_OBJECT, E_SZARRAY) or (e == E_GENINST and not self.is_struct(t)
                                                            and not self.is_enum_ty(t))

    @staticmethod
    def safe(nm):
        try:
            from il2cpp.names import safe_ident
            return safe_ident(nm)
        except Exception:
            return nm

    # ---------------- entry state ----------------
    def entry_state(self):
        st = {('x%d' % i): Val('saved_x%d' % i, kind='saved') for i in range(19, 31)}
        st.update({('v%d' % i): Val('saved_v%d' % i, kind='saved') for i in range(8, 16)})
        st['sp'] = Val('sp', kind='sp', x=('sp', 0))
        m = self.m
        gi = vi = 0
        if not (m.flags & 0x10):  # instance method: x0 = this (a pointer for struct methods)
            tty = None
            if not self.td.is_valuetype and self.td.generic_container == -1:
                try:
                    tty = self.ty_of_td(self.td.index)     # so a local copied from `this` keeps its type
                except Exception:
                    tty = None
            st['x0'] = Val('this', tty, kind='addrof' if self.td.is_valuetype else 'expr', x=('this',))
            gi = 1
        for p in self.meta.method_params(m):
            t = self.ty(p.type)
            nm = self.safe(p.name)
            if self.byref(t):
                st['x%d' % gi] = Val(nm, t, kind='addrof')
                gi += 1
            elif self.is_struct(t):
                lay = self.struct_layout(t)
                if lay and lay['hfa'] and vi + lay['hfa'][0] <= 8:
                    for k, (_, fname, ft) in enumerate(lay['fields']):
                        st['v%d' % (vi + k)] = Val('%s.%s' % (nm, fname), ft)
                    vi += lay['hfa'][0]
                elif lay and lay['size'] <= 16:
                    st['x%d' % gi] = Val(nm, t)
                    if lay['size'] > 8:
                        st['x%d' % (gi + 1)] = Val(nm, t, kind='structhi')
                    gi += 1 if lay['size'] <= 8 else 2
                else:
                    st['x%d' % gi] = Val(nm, t, kind='addrof')     # large structs arrive by reference
                    gi += 1
            elif self.is_float(t):
                st['v%d' % vi] = Val(nm, t)
                vi += 1
            else:
                st['x%d' % gi] = Val(nm, t)
                gi += 1
        return st

    def this_td(self, v):
        if isinstance(v.x, tuple) and v.x[0] == 'this':
            return self.td.index
        return self.td_of(v.ty)

    # ---------------- metadata cells ----------------
    def decode_cell(self, va):
        il = self.il
        for probe in (lambda: va, lambda: self.bin.qword(va)):
            try:
                a = probe()
                r = il.decode_slot(a) if a else None
            except Exception:
                r = None
            if r:
                return r
        return None

    def global_load(self, va):
        """value loaded from a global: an encoded cell decodes now; a GOT
        entry (pointer to a cell) gives a cellptr that a second load decodes"""
        try:
            q = self.bin.qword(va)
        except Exception:
            q = None
        if q and not (q & 1) and self.decode_cell_direct(va) is None:
            return Val('cell', kind='cellptr', x=('va', q))
        return self.meta_val(va)

    def static_string_table(self, va, limit=1024):
        """a .data.rel.ro table of pointers to string-literal cells (switch on an
        index returning a literal, e.g. SystemLanguage -> ISO code): each entry is
        relocated to a lazy-init cell whose token decodes to a StringLiteral"""
        out = []
        for i in range(limit):
            try:
                a = self.bin.qword(va + 8 * i)
            except Exception:
                a = None
            r = self.decode_cell_direct(a) if a else None
            if not r or r.get('kind') != 5:
                break
            out.append(r['text'])
        return out if len(out) >= 2 else None

    def decode_cell_direct(self, va):
        try:
            return self.il.decode_slot(va)
        except Exception:
            return None

    def meta_val(self, va):
        r = self.decode_cell(va)
        if not r:
            return Val('data_%x' % va, kind='plumb', x=('global', va))
        k = r.get('kind')
        if k == 5:
            return Val(r['text'], T_STR, x=('lit',))
        if k in (1, 2):
            return Val(r.get('text', 'typeof(?)'), r.get('type'), kind='klass', x=('td', r.get('td')))
        if k == 3:
            return Val(r.get('text', '?'), kind='meta', x=('method', r.get('method')))
        if k == 6:
            return Val(r.get('text', '?'), kind='meta', x=('spec', r.get('idx')))
        if k == 4:
            return Val(r.get('text', '?'), kind='meta', x=('field', r.get('field')))
        return Val(r.get('text', '?'), kind='meta')

    # ---------------- noreturn callees ----------------
    def is_unbox_helper(self, target):
        """il2cpp's Object::Unbox: `add x0, x0, #0x10; ret`, possibly behind `b` thunks."""
        c = self.L.__dict__.setdefault('_a64_unbox', {})
        if target in c:
            return c[target]
        res = False
        try:
            if not (target in self.il.addr_to_method or self.il.addr_candidates.get(target)):
                from capstone import Cs, CS_ARCH_ARM64, CS_MODE_LITTLE_ENDIAN
                cs = Cs(CS_ARCH_ARM64, CS_MODE_LITTLE_ENDIAN)
                a = target
                for _ in range(3):
                    ins = list(cs.disasm(self.bin.read(a, 8) or b'', a))
                    if not ins:
                        break
                    if ins[0].mnemonic == 'b':
                        a = int(ins[0].op_str.lstrip('#'), 16)
                        continue
                    res = (len(ins) == 2 and ins[0].mnemonic == 'add' and ins[0].op_str.replace(' ', '') == 'x0,x0,#0x10'
                           and ins[1].mnemonic == 'ret')
                    break
        except Exception:
            res = False
        c[target] = res
        return res

    def is_noreturn(self, target, depth=0):
        c = self.noreturn_cache
        if target in c:
            return c[target]
        c[target] = False
        res = False
        try:
            if not (target in self.il.addr_to_method or self.il.addr_candidates.get(target)):
                from capstone import Cs, CS_ARCH_ARM64, CS_MODE_LITTLE_ENDIAN
                cs = Cs(CS_ARCH_ARM64, CS_MODE_LITTLE_ENDIAN)
                code = self.bin.read(target, 0x300) or b''
                n = 0
                ended = None
                saved_lr = called = restored = branched = False
                bl_targets = set()
                prev_bl = False
                for ins in cs.disasm(code, target):
                    n += 1
                    mn = ins.mnemonic
                    if prev_bl and ins.address in bl_targets:
                        ended = 'brk'   # fell from a call straight into a function it called: the call never returned
                        break
                    prev_bl = False
                    if n <= 4 and mn in ('str', 'stp') and 'x30' in ins.op_str:
                        saved_lr = True
                    if mn == 'bl':
                        called = True
                        prev_bl = True
                        try:
                            t2 = int(ins.op_str.lstrip('#'), 16)
                        except ValueError:
                            t2 = None
                        if t2 is not None:
                            bl_targets.add(t2)
                            if depth < 2 and t2 != target and self.is_noreturn(t2, depth + 1):
                                ended = 'brk'   # calls something that never returns
                                break
                    if mn in ('ldr', 'ldp') and 'x30' in ins.op_str:
                        restored = True
                    if saved_lr and not restored and mn == 'b':
                        branched = True   # a jump inside a frame-saving function (tail calls restore lr first)
                        continue
                    if saved_lr and called and not restored and mn == 'ret':
                        ended = 'brk'   # returning without restoring lr: the call never came back
                        break
                    if n > 1 and mn in ('str', 'stp') and 'x30' in ins.op_str and ins.op_str.endswith('!'):
                        ended = 'brk'   # ran into the next function's prologue: never returned
                        break
                    if mn.startswith('b.') or mn in ('cbz', 'cbnz', 'tbz', 'tbnz'):
                        branched = True
                        if not saved_lr:
                            ended = 'ret'      # leaf-ish code with branches: assume it can return
                            break
                        continue               # a frame-saving function returns only through an lr restore
                    if mn in ('ret', 'br'):
                        ended = 'ret'
                        break
                    if mn == 'brk':
                        ended = 'brk'
                        break
                    if mn == 'b':
                        try:
                            t2 = int(ins.op_str.lstrip('#'), 16)
                        except ValueError:
                            t2 = None
                        ended = 'tail' if t2 is not None and depth < 2 and self.is_noreturn(t2, depth + 1) else 'ret'
                        break
                    if n > 160:
                        break
                # straight-line code that only calls out and never returns
                # (a long function with branches that just ran past the window is assumed to return)
                res = ended in ('brk', 'tail') or (ended is None and n > 0 and not branched)
        except Exception:
            res = False
        c[target] = res
        return res

    # ---------------- call targets ----------------
    def callee(self, target):
        """-> (MethodDef or None, generic display name / 'shared' / export name / None)"""
        il = self.il
        cands = il.addr_candidates.get(target)
        info = cands[0] if cands and len(cands) == 1 else None
        if info is None and not cands:
            info = il.addr_to_method.get(target)
        if info and info[0] == 'method':
            return self.meta.methods[info[1]], None
        if info and info[0] == 'generic':
            md = None
            try:
                spec = il.method_specs[info[1]]
                md = self.meta.methods[spec[0]]
            except Exception:
                md = None
            return md, il.generic_method_name(info[1])
        if cands and len(cands) > 1 and all(c[0] == 'generic' for c in cands):
            # one generic-class method shared by every instantiation (List<__Canon>.AddWithResize): the
            # open definition, rendered against the receiver's own instantiated type
            try:
                ids = {il.method_specs[c[1]][0] for c in cands}
            except Exception:
                ids = set()
            if len(ids) == 1:
                md = self.meta.methods[ids.pop()]
                if not (md.flags & 0x10) and md.generic_container == -1:
                    return md, None
        if cands and len(cands) > 1:
            # shared body: settle it when every candidate has the same signature shape
            mds = [self.meta.methods[c[1]] for c in cands if c[0] == 'method']
            if mds and len({(m.name, m.param_count) for m in mds}) == 1 and len(mds) == len(cands):
                return None, 'shared'
            return None, 'shared'
        nm = self.bin.exports.get(target) if hasattr(self.bin, 'exports') else None
        return None, nm

    def type_ref(self, td):
        nss = self.L.__dict__.get('_a64_ns_heads')
        if nss is None:
            try:
                al = self.il.all_namespaces
                al = al() if callable(al) else al
                nss = {seg for ns in al for seg in ns.split('.')}
            except Exception:
                nss = set()
            self.L._a64_ns_heads = nss
        if td.declaring < 0 and td.name in nss and '`' not in td.name:
            # the short name would bind to a namespace of the same name: spell it out
            return 'global::' + (td.namespace + '.' if td.namespace else '') + td.name
        ns = td.namespace + '.' if td.namespace else ''
        try:
            from il2cpp.common import csharp_type_name
            return csharp_type_name(ns + td.name)
        except Exception:
            return td.name

    # ---------------- block execution ----------------
    def run_block(self, b, st, live_out, plumb, ret_value):
        self.st = st
        self.stmts = []
        fl = st.pop('flags', None)
        self.flags = fl.x if fl is not None else None
        self.cond = None
        self.ret = None
        self.plumb = plumb
        self.ret_value = ret_value
        self.ok = True
        for ins in b.insns:
            self.ins = ins
            try:
                self.step(ins)
            except Unsupported as ex:
                self.ok = False
                self.stmts.append('/* lift failed: %s */' % str(ex).replace('*/', '* /')[:120])
                if ins.kind in ('cb', 'tb', 'bc'):
                    self.cond = 'false /* lift failed */'
        # registers that are read in a successor get a local
        mats = []
        for r in sorted(live_out, key=str):
            v = st.get(r)
            name = self.var_name(r)
            if v is None or v.text == name or v.kind in ('saved', 'sp'):
                continue
            if v.kind == 'zero':
                v = Val('0', None)
            if v.kind != 'expr':
                continue
            mats.append((r, name, v))
        # the branch condition was computed from the values *before* these assignments (`subs x23, x23, #1;
        # b.ne` -> `num23 - 1 != 0`): if an assignment overwrites a local the condition reads, evaluate the
        # condition first
        if self.cond and mats and not self.cond.startswith('false /*'):
            names = {n for _, n, _ in mats}
            if any(re.search(r'\b%s\b' % n, self.cond) for n in names):
                tn = self.new_tmp()
                self.stmts.append('var %s = %s;' % (tn, self.cond))
                self.cond = tn
        for r, name, v in mats:
            self.decl(name, v.ty)
            self.stmts.append('%s = %s;' % (name, v.text))
            st[r] = Val(name, v.ty)
        return self.stmts

    @staticmethod
    def var_name(r):
        return ('num' + r[1:]) if r.startswith('x') else ('fnum' + r[1:])

    def decl(self, name, ty):
        t = self.tname(ty) if ty else None
        if t and self.decls.get(name) in (None, 'long', 'double'):
            self.decls[name] = t
        elif name not in self.decls:
            self.decls[name] = 'double' if name.startswith('f') else 'long'

    # ---------------- operands ----------------
    def get(self, r):
        r = canon(r)
        if r == 'zr':
            return Val('0', kind='zero')
        v = self.st.get(r)
        if v is None:
            raise Unsupported('read of undefined %s' % r)
        if v.kind == 'bad':
            raise Unsupported('use of unlifted value (%s)' % v.text)
        return v

    def put(self, r, v):
        r = canon(r)
        if r != 'zr':
            self.st[r] = v

    def reg_of(self, op):
        return self.ins.cs.reg_name(op.reg)

    def src(self, op):
        from capstone import arm64_const as A
        if op.type == A.ARM64_OP_REG:
            v = self.get(self.reg_of(op))
            if op.shift.type and op.shift.value:
                v = self.shifted(v, op.shift.type, op.shift.value)
            return v
        if op.type == A.ARM64_OP_IMM:
            val = op.imm
            if op.shift.type and op.shift.value:
                val <<= op.shift.value
            return Val(str(val), x=('imm', val))
        if op.type == A.ARM64_OP_FP:
            return Val(repr(float(op.fp)), x=('fimm', op.fp))
        raise Unsupported('operand type %d' % op.type)

    def shifted(self, v, st, amt):
        from capstone import arm64_const as A
        o = {A.ARM64_SFT_LSL: '<<', A.ARM64_SFT_LSR: '>>', A.ARM64_SFT_ASR: '>>'}.get(st)
        if not o:
            raise Unsupported('shift kind')
        if v.kind != 'expr':
            raise Unsupported('shift of %s' % v.kind)
        return Val('%s %s %d' % (par(v.text), o, amt), v.ty)

    # ---------------- memory ----------------
    def mem(self, op):
        from capstone import arm64_const as A
        if op.type != A.ARM64_OP_MEM:
            raise Unsupported('memory operand')
        base = self.get(self.ins.cs.reg_name(op.mem.base)) if op.mem.base else None
        idx = self.get(self.ins.cs.reg_name(op.mem.index)) if op.mem.index else None
        if base is None:
            raise Unsupported('memory without base')
        return base, op.mem.disp, idx

    def field_at(self, base, disp):
        k = base.kind
        if k == 'sp':
            v = self.st.get(('stk', base.x[1] + disp))
            if v is None:
                raise Unsupported('stack read sp+%#x' % (base.x[1] + disp))
            return v
        if k in ('page', 'addr'):
            return self.global_load(base.x[1] + disp)
        if k == 'vidata':
            if disp == 0:
                return Val('ifn', kind='ifn', x=base.x)
            return Val('ifmeth', kind='plumb')
        if k == 'cellptr':
            if disp == 0:
                return self.meta_val(base.x[1])
            return Val('cell+%#x' % disp, kind='plumb')
        if k == 'meta':
            if disp == METHOD_KLASS:
                return Val('klass', kind='plumb')
            return Val('methodinfo+%#x' % disp, kind='plumb')
        if k == 'klass':
            if disp == KLASS_STATIC_FIELDS:
                return Val(base.text, base.ty, kind='statics', x=base.x)
            if disp == KLASS_INITIALIZED:
                return Val('cctor_done', kind='plumb', x=('clinit', base.text))
            return Val('klass+%#x' % disp, kind='plumb')
        if k == 'plumb':
            return Val('%s+%#x' % (base.text, disp), kind='plumb')
        if k == 'statics':
            td = base.x[1] if isinstance(base.x, tuple) and base.x[0] == 'td' else None
            if td is None:
                raise Unsupported('static of unknown class')
            hit = (self.il.static_off_names(td) or {}).get(disp)
            if not hit:
                raise Unsupported('static +%#x of %s' % (disp, self.meta.typedefs[td].name))
            return Val('%s.%s' % (self.type_ref(self.meta.typedefs[td]), self.safe(hit[0])), self.ty(hit[1]))
        if k == 'klassof':
            rel = disp - KLASS_VTABLE
            if rel >= 0 and rel % 16 in (0, 8):
                return Val('vslot', kind='vfn' if rel % 16 == 0 else 'vmeth', x=(base.x, rel // 16))
            return Val('klass+%#x' % disp, kind='plumb')
        if k == 'arrdata':
            raise Unsupported('array data +%#x' % disp)
        if k == 'elemptr':
            arr, idx = base.x
            if disp == ARR_DATA:
                return self.elem(arr, idx)
            raise Unsupported('element ptr +%#x' % disp)
        if k == 'newobj':
            self.materialize_new(base)
            return self.field_at(base, disp)
        if k == 'addrof':
            return self.vt_field(base, disp)
        if k == 'expr':
            if disp == 0:
                return Val('klassof', kind='klassof', x=base)
            e = self.etype(base.ty)
            if e == E_SZARRAY and disp == ARR_LEN:
                return Val('%s.Length' % par(base.text), T_I4)
            if e == E_SZARRAY and disp >= ARR_DATA:
                el = self.elem(base, Val('0'))
                sz = self.size_of(el.ty)
                if sz and (disp - ARR_DATA) % sz == 0:
                    return self.elem(base, Val(str((disp - ARR_DATA) // sz)))
                raise Unsupported('array element +%#x' % disp)
            if e == E_STR and disp == 0x10:
                return Val('%s.Length' % par(base.text), T_I4)
            td = self.this_td(base)
            if td is None:
                raise Unsupported('field +%#x of untyped value' % disp)
            if self.meta.typedefs[td].is_valuetype:
                raise Unsupported('field of boxed valuetype')
            chain = self.il.instance_field_chain(td) or {}
            hit = chain.get(disp)
            if not hit:
                cs = self.containing_struct_field(chain, disp)
                if cs:
                    return self.sub_field('%s.%s' % (par(base.text), cs[1]), cs[2], disp - cs[0])
                raise Unsupported('field +%#x of %s' % (disp, self.meta.typedefs[td].name))
            return Val('%s.%s' % (par(base.text), self.safe(hit[0])), self.ty(hit[1]))
        raise Unsupported('load from %s' % k)

    def vt_field(self, base, disp):
        """field of a value type reached through its address (ref param / &obj.field / struct this)"""
        t = base.ty
        td = self.this_td(base) if base.x == ('this',) else self.td_of(t)
        if td is None:
            raise Unsupported('field of untyped address')
        d = self.meta.typedefs[td]
        if not d.is_valuetype:
            # ref to a reference: deref then field
            if disp == 0:
                return Val(base.text, t)
            raise Unsupported('field through ref of class')
        chain = self.il.instance_field_chain(td) or {}
        hit = chain.get(disp + 0x10) or chain.get(disp)
        if not hit:
            if disp == 0 and d.is_enum:
                return Val(base.text, t)
            try:
                return self.sub_field(base.text, self.ty_of_td(td) or t, disp)
            except Unsupported:
                raise Unsupported('valuetype field +%#x of %s' % (disp, d.name))
        return Val('%s.%s' % (par(base.text), self.safe(hit[0])), self.ty(hit[1]))

    def struct_layout(self, t):
        """value type -> dict(fields=[(rel, name, ftype)], size, hfa=(count, 'f'|'d') or None)"""
        td = self.td_of(t)
        if td is None:
            return None
        cache = self.L.__dict__.setdefault('_a64_layout', {})
        if td in cache:
            return cache[td]
        lay = None
        try:
            chain = self.il.instance_field_chain(td) or {}
            items = sorted(chain.items())
            if items:
                base = 0x10 if min(o for o, _ in items) >= 0x10 else 0
                fields = [(o - base, self.safe(nm), self.ty(fi)) for o, (nm, fi) in items]
                size = None
                try:
                    size = self.il.value_type_size(td)
                except Exception:
                    size = None
                if not size:
                    last = fields[-1]
                    size = last[0] + (self.size_of(last[2]) or 8)
                es = {self.etype(ft) for _, _, ft in fields}
                hfa = None
                if len(fields) <= 4 and es == {E_R4} and size == 4 * len(fields):
                    hfa = (len(fields), 'f')
                elif len(fields) <= 4 and es == {E_R8} and size == 8 * len(fields):
                    hfa = (len(fields), 'd')
                lay = {'fields': fields, 'size': size, 'hfa': hfa}
        except Exception:
            lay = None
        cache[td] = lay
        return lay

    def sub_field(self, text, t, rel, depth=0):
        """member of a struct value `text` (type t) at byte offset rel -> Val, recursing into nested structs"""
        lay = self.struct_layout(t)
        if not lay or depth > 4:
            raise Unsupported('member +%#x of struct' % rel)
        for frel, name, ft in reversed(lay['fields']):
            if frel <= rel:
                fsz = self.size_of(ft) or (self.struct_layout(ft) or {}).get('size') or 0
                if rel == frel and not self.is_struct(ft):
                    return Val('%s.%s' % (par(text), name), ft)
                if self.is_struct(ft) and rel < frel + fsz:
                    return self.sub_field('%s.%s' % (par(text), name), ft, rel - frel, depth + 1)
                break
        raise Unsupported('member +%#x of struct' % rel)

    def containing_struct_field(self, chain, disp):
        """object field map + disp inside a struct-typed field -> (off, name, ftype) or None"""
        best = None
        for off, (nm, fi) in chain.items():
            if off <= disp and (best is None or off > best[0]):
                best = (off, nm, fi)
        if best is None:
            return None
        ft = self.ty(best[2])
        if not self.is_struct(ft):
            return None
        lay = self.struct_layout(ft)
        if lay and disp < best[0] + lay['size']:
            return best[0], self.safe(best[1]), ft
        return None

    def size_of(self, t):
        e = self.etype(t)
        if e in (E_BOOL, E_I1, E_U1):
            return 1
        if e in (E_I2, E_U2, E_CHAR):
            return 2
        if e in (E_I4, E_U4, E_R4):
            return 4
        if e in (E_I8, E_U8, E_R8, E_I, E_U) or self.is_ref(t):
            return 8
        if self.is_enum_ty(t):
            return 4
        return None

    def ty_of_td(self, td):
        """some Il2CppType tuple for a typedef (byval), for layout lookups"""
        cache = self.L.__dict__.setdefault('_a64_td_ty', None)
        if cache is None:
            cache = {}
            for t in self.il.types:
                try:
                    k = self.il.td_of_ty(t)
                except Exception:
                    k = None
                if k is not None and k not in cache and not self.byref(t):
                    cache[k] = t
            self.L._a64_td_ty = cache
        return cache.get(td)

    def elem(self, arr, idx):
        et = None
        try:
            if self.etype(arr.ty) == E_SZARRAY:
                et = self.il.type_from_ptr(arr.ty[0])
        except Exception:
            et = None
        return Val('%s[%s]' % (par(arr.text), idx.text), et)

    def store(self, base, disp, v, width=8):
        if base.kind == 'sp':
            off = base.x[1] + disp
            if v.kind == 'expr' and not re.match(r'^(this|tmp\d+|num\d+|fnum\d+|stk\d+|-?\d+)$', v.text):
                name = 'stk%d' % (off & 0xFFFF if off >= 0 else (-off) & 0xFFFF)
                self.decl(name, v.ty)
                self.stmts.append('%s = %s;' % (name, v.text))
                v = Val(name, v.ty)
            elif v.kind == 'expr' and re.match(r'^(tmp\d+|num\d+|fnum\d+)$', v.text):
                name = 'stk%d' % (off & 0xFFFF if off >= 0 else (-off) & 0xFFFF)
                self.decl(name, v.ty)
                self.stmts.append('%s = %s;' % (name, v.text))
                v = Val(name, v.ty)
            self.st[('stk', off)] = v
            self.spills[off] = v
            return
        if v.kind == 'saved':
            return
        if base.kind in ('page', 'addr'):
            if self.meta_val(base.x[1] + disp).kind == 'plumb':
                return  # init-guard flag write
            raise Unsupported('store to metadata cell')
        if base.kind == 'plumb':
            return
        if base.kind == 'newobj':
            self.materialize_new(base)
        tgt = self.field_at(base, disp)
        if tgt.kind != 'expr':
            raise Unsupported('store to %s' % tgt.kind)
        if v.lanes and width == 8:
            # a 2-lane float vector written as one 8-byte store: two member stores
            for k in range(2):
                self.store(base, disp + 4 * k, v.lanes[k], 4)
            return
        for _ in range(4):
            # a scalar store into the first member of a struct-typed field
            if not (tgt.ty is not None and self.is_struct(tgt.ty)) or (v.ty is not None and self.is_struct(v.ty)):
                break
            lay = self.struct_layout(tgt.ty)
            if not lay or width >= lay['size']:
                break
            try:
                tgt = self.sub_field(tgt.text, tgt.ty, 0)
            except Unsupported:
                break
        fsz = self.size_of(tgt.ty) if tgt.ty is not None else None
        rb = self.const_bytes(v, width)
        if rb is not None and ((fsz and width > fsz) or v.kind == 'vconst'
                               or (tgt.ty is not None and self.is_struct(tgt.ty) and not (v.ty is not None and self.is_struct(v.ty)))):
            self.split_const_store(base, disp, rb)
            return
        if rb is not None and v.imm() is not None and tgt.ty is not None and fsz == width \
                and self.etype(tgt.ty) in (E_R4, E_R8) and not (v.ty is not None and self.etype(v.ty) in (E_R4, E_R8)):
            # an integer register holding a float's bit pattern (mov w8, #0x41a00000; str w8, [x0, #f])
            self.stmts.append('%s = %s;' % (tgt.text, self.const_literal(rb, tgt.ty)))
            return
        if fsz and width > fsz and not self.is_struct(tgt.ty):
            iv = v.imm()
            if iv is None:
                raise Unsupported('%d-byte store over a %d-byte field' % (width, fsz))
            off = disp
            while off < disp + width:     # one constant written over several adjacent fields
                f = self.field_at(base, off)
                sz = self.size_of(f.ty) if f.kind == 'expr' and f.ty is not None else None
                if not sz:
                    raise Unsupported('store spans an unknown field')
                part = (iv >> (8 * (off - disp))) & ((1 << (8 * sz)) - 1)
                txt = self.zero_for(f.ty) if part == 0 else self.coerce(str(part), None, f.ty)
                self.stmts.append('%s = %s;' % (f.text, txt))
                off += sz
            return
        if v.kind == 'zero':
            val = self.zero_for(tgt.ty)
        elif v.kind == 'expr':
            val = self.coerce(v.text, v.ty, tgt.ty)
        else:
            raise Unsupported('store of %s' % v.kind)
        self.stmts.append('%s = %s;' % (tgt.text, val))

    def const_bytes(self, v, width):
        """the bytes a constant value writes with a `width`-byte store, or None when not a known constant"""
        if v.kind == 'zero':
            return bytes(width)
        if getattr(v, 'raw', None) is not None:
            r = v.raw
            return r[:width] if len(r) >= width else r + bytes(width - len(r))
        iv = v.imm()
        if iv is not None:
            return (iv & ((1 << (8 * width)) - 1)).to_bytes(width, 'little')
        return None

    def const_literal(self, part, ty):
        import struct as _st
        e = self.etype(ty)
        if e == E_R4 and len(part) == 4:
            f = _st.unpack('<f', part)[0]
            if f != f or f in (float('inf'), float('-inf')):
                raise Unsupported('non-finite float constant')
            return self.coerce(repr(f), None, T_R4)
        if e == E_R8 and len(part) == 8:
            f = _st.unpack('<d', part)[0]
            if f != f or f in (float('inf'), float('-inf')):
                raise Unsupported('non-finite double constant')
            return self.coerce(repr(f), None, T_R8)
        if e == E_BOOL:
            return 'true' if any(part) else 'false'
        if e in INTS or (ty is not None and self.is_enum_ty(ty)):
            signed = e in (E_I1, E_I2, E_I4, E_I8, E_I)
            iv = int.from_bytes(part, 'little', signed=signed)
            return self.zero_for(ty) if iv == 0 else self.coerce(str(iv), None, ty)
        if not any(part):
            return self.zero_for(ty)
        raise Unsupported('constant bytes for a %s field' % self.tname(ty))

    def split_const_store(self, base, disp, rb):
        """one constant written over several adjacent fields (or a struct's members): one assignment per leaf"""
        out = []
        off = disp
        end = disp + len(rb)
        parent = None                     # (text, type, start, size) of the struct being walked
        while off < end:
            f = None
            if parent is not None and parent[2] <= off < parent[2] + parent[3]:
                f = self.sub_field(parent[0], parent[1], off - parent[2])
            else:
                parent = None
                f = self.field_at(base, off)
                if f.kind != 'expr' or f.ty is None:
                    raise Unsupported('store spans an unknown field')
                if self.is_struct(f.ty):
                    lay = self.struct_layout(f.ty)
                    if not lay:
                        raise Unsupported('struct of unknown layout')
                    parent = (f.text, f.ty, off, lay['size'])
                    f = self.sub_field(f.text, f.ty, 0)
            for _ in range(6):            # nested structs: descend to the leaf at this offset
                if f.ty is None or not self.is_struct(f.ty):
                    break
                f = self.sub_field(f.text, f.ty, 0)
            if f.kind != 'expr' or f.ty is None:
                raise Unsupported('store spans an unknown field')
            sz = self.size_of(f.ty)
            if not sz:
                raise Unsupported('store spans an unsized field')
            if off + sz > end:
                raise Unsupported('constant ends inside a field')
            out.append('%s = %s;' % (f.text, self.const_literal(rb[off - disp:off - disp + sz], f.ty)))
            off += sz
        self.stmts.extend(out)

    def zero_for(self, t):
        e = self.etype(t)
        if e == E_BOOL:
            return 'false'
        if e == E_R4:
            return '0f'
        if e == E_R8:
            return '0.0'
        if self.is_enum_ty(t):
            return '(%s)0' % self.tname(t)
        if self.is_ref(t):
            return 'null'
        return '0'

    def coerce(self, text, src_t, dst_t):
        if dst_t is not None and re.match(r'^(num|fnum|stk)\d+$', text):
            self.local_hints.setdefault(text, dst_t)    # how the local is actually used
        e = self.etype(dst_t)
        if e == E_BOOL and text in ('0', '1'):
            return 'false' if text == '0' else 'true'
        if e == E_BOOL and src_t is not None and self.etype(src_t) in INTS:
            return '%s != 0' % par(text)
        if e == E_CHAR and re.match(r'^\d+$', text):
            n = int(text)
            if 32 <= n < 127 and chr(n) not in "'\\":
                return "'%s'" % chr(n)
            return '(char)%s' % text
        if self.is_enum_ty(dst_t) and re.match(r'^-?\d+$', text):
            return '(%s)%s' % (self.tname(dst_t), text)
        if src_t is not None and dst_t is not None and self.tname(src_t) != self.tname(dst_t):
            if self.is_enum_ty(src_t) and e in INTS:
                return '(%s)%s' % (self.tname(dst_t), par(text))
            if self.is_enum_ty(dst_t) and self.etype(src_t) in INTS:
                return '(%s)%s' % (self.tname(dst_t), par(text))
        if re.match(r'^(num|stk)\d+$', text) and self.is_enum_ty(dst_t) and (src_t is None or self.etype(src_t) in INTS):
            return '(%s)%s' % (self.tname(dst_t), text)     # an integer-typed local into an enum slot
        if re.match(r'^(num|stk)\d+$', text) and self.decls.get(text) == 'long' and e in (E_I4, E_U4, E_I2, E_U2, E_I1, E_U1, E_CHAR):
            return '(%s)%s' % (self.tname(dst_t), text)
        if e == E_R4 and re.match(r'^-?\d+\.\d+(e[+-]?\d+)?$', text):
            return text + 'f'            # e+NN exponents too (float.MaxValue stores were CS0664)
        if e in (E_R4, E_R8) and text in ('inf', '-inf', 'nan'):
            ft = 'float' if e == E_R4 else 'double'
            return {'inf': ft + '.PositiveInfinity', '-inf': ft + '.NegativeInfinity', 'nan': ft + '.NaN'}[text]
        return text

    # ---------------- dispatcher ----------------
    def step(self, ins):
        cm = getattr(self, 'cast_marks', None)
        if cm and ins.ip in cm:
            if cm[ins.ip] is None:
                return
            return self.apply_cast(*cm[ins.ip])
        mn = ins.mnemonic
        h = getattr(self, 'op_' + mn.replace('.', '_'), None)
        if h is None and mn.startswith('b.'):
            h = self.op_bcond
        if h is None:
            raise Unsupported(mn)
        h(ins, ins.cs.operands)

    def dst(self, ops):
        return self.reg_of(ops[0])

    # moves / consts
    def op_mov(self, ins, ops):
        if len(ops) > 1 and ops[1].type == 1 and getattr(ops[1], 'vector_index', -1) is not None \
                and getattr(ops[1], 'vector_index', -1) >= 0:
            v = self.get(self.reg_of(ops[1]))
            return self.put(self.dst(ops), self._lane(ops[1], v, 0))
        self.put(self.dst(ops), self.src(ops[1]))

    def op_fmov(self, ins, ops):
        v = self.src(ops[1])
        d = self.reg_of(ops[0])
        if ops[1].type == 1 and self.reg_of(ops[1])[:1] in ('w', 'x') and d[:1] in ('s', 'd') \
                and (v.imm() is not None or v.kind == 'zero'):
            import struct as _st
            bits = v.imm() or 0
            if d.startswith('s'):
                f = _st.unpack('<f', _st.pack('<I', bits & 0xFFFFFFFF))[0]
                t = T_R4
            else:
                f = _st.unpack('<d', _st.pack('<Q', bits & 0xFFFFFFFFFFFFFFFF))[0]
                t = T_R8
            if f != f or f in (float('inf'), float('-inf')):
                txt = ('float' if t == T_R4 else 'double') + ('.NaN' if f != f else
                                                               '.PositiveInfinity' if f > 0 else '.NegativeInfinity')
            else:
                txt = self.coerce(repr(f), None, t)
            fv = Val(txt, t)
            fv.raw = (bits & 0xFFFFFFFF).to_bytes(4, 'little') if t == T_R4 else (bits & 0xFFFFFFFFFFFFFFFF).to_bytes(8, 'little')
            return self.put(d, fv)     # bit pattern moved into a float register
        if ops[1].type == 1 and self.reg_of(ops[1])[:1] in ('w', 'x') and d[:1] in ('s', 'd') and v.kind == 'expr':
            if d.startswith('s'):
                return self.put(d, Val('global::System.BitConverter.Int32BitsToSingle((int)%s)' % par(v.text), T_R4))
            return self.put(d, Val('global::System.BitConverter.Int64BitsToDouble((long)%s)' % par(v.text), T_R8))
        if isinstance(v.x, tuple) and v.x[0] == 'fimm':
            import struct as _st
            nv = Val(self.coerce(v.text, None, T_R4 if d.startswith('s') else T_R8),
                     T_R4 if d.startswith('s') else T_R8)
            try:
                fval = float(v.text.rstrip('f'))
                nv.raw = _st.pack('<f', fval) if d.startswith('s') else _st.pack('<d', fval)
            except ValueError:
                pass
            v = nv
        self.put(d, v)

    op_movz = op_mov

    def op_movk(self, ins, ops):
        r = self.dst(ops)
        old = self.get(r).imm()
        if old is None:
            raise Unsupported('movk on non-constant')
        sh = ops[1].shift.value if ops[1].shift.type else 0
        v = (old & ~(0xFFFF << sh)) | ((ops[1].imm & 0xFFFF) << sh)
        if r.startswith('w'):
            v &= 0xFFFFFFFF
            if v >= 1 << 31:
                v -= 1 << 32
        elif v >= 1 << 63:
            v -= 1 << 64
        self.put(r, Val(str(v), x=('imm', v)))

    def op_movn(self, ins, ops):
        v = ~(ops[1].imm << (ops[1].shift.value if ops[1].shift.type else 0))
        self.put(self.dst(ops), Val(str(v), x=('imm', v)))

    def op_movi(self, ins, ops):
        if ops[1].type == 2 and ops[1].imm == 0 and 'lsl' not in ins.op_str and 'msl' not in ins.op_str:
            self.put(self.dst(ops), Val('0', kind='zero'))
            return
        raw = _movi_bytes(ins.op_str)
        if raw is None:
            raise Unsupported('movi')
        v = Val('0', kind='zero') if not any(raw) else Val('vconst', kind='vconst')
        v.raw = raw
        self.put(self.dst(ops), v)

    def op_adrp(self, ins, ops):
        self.put(self.dst(ops), Val('page', kind='page', x=('va', ops[1].imm)))

    def op_adr(self, ins, ops):
        self.put(self.dst(ops), Val('addr', kind='addr', x=('va', ops[1].imm)))

    # arithmetic
    def _lane(self, op, v, k):
        """lane k of operand op/v (a .2s vector register, a v.s[i] element, or a broadcast scalar)"""
        vi = getattr(op, 'vector_index', -1)
        if vi is not None and vi >= 0:
            if v.lanes:
                return v.lanes[vi]
            if vi == 0:
                return v
            raise Unsupported('vector element without lanes')
        if v.kind == 'zero':
            return v
        if v.lanes:
            return v.lanes[k]
        raise Unsupported('vector op without lanes')

    def _vbin(self, ins, ops, op):
        res = []
        for k in range(2):
            a = self._lane(ops[1], self.src(ops[1]), k)
            b = self._lane(ops[2], self.src(ops[2]), k)
            if a.kind == 'zero' and op in ('+', '-'):
                t = b.text if op == '+' else '-%s' % par(b.text)
            elif b.kind == 'zero' and op in ('+', '-'):
                t = a.text
            else:
                t = '%s %s %s' % (par(a.zero_text() if hasattr(a, 'zero_text') else a.text), op, par(b.text))
            res.append(Val(t, T_R4))
        v = Val(res[0].text, T_R4)
        v.lanes = (res[0], res[1])
        self.put(self.dst(ops), v)

    def _bin(self, ins, ops, op):
        if len(ops) > 2 and any(getattr(o, 'vas', 0) for o in ops[:3]) and self.reg_of(ops[0]).startswith('v'):
            return self._vbin(ins, ops, op)
        a = self.src(ops[1])
        b = self.src(ops[2]) if len(ops) > 2 else None
        bi = b.imm() if b is not None else None
        d = self.dst(ops)
        if a.kind == 'page' and op == '+' and bi is not None:
            return self.put(d, Val('addr', kind='addr', x=('va', a.x[1] + bi)))
        if a.kind == 'sp' and bi is not None:
            return self.put(d, Val('sp', kind='sp', x=('sp', a.x[1] + (bi if op == '+' else -bi))))
        if a.kind == 'expr' and op == '+' and self.etype(a.ty) == E_SZARRAY:
            if bi == ARR_DATA:
                return self.put(d, Val('data', kind='arrdata', x=(a,)))
            if bi is None and ops[2].type == 1 and (ops[2].shift.type or ops[2].ext):
                return self.put(d, Val('elem', kind='elemptr', x=(a, self.get(self.reg_of(ops[2])))))
        if op == '+' and bi is not None and a.kind == 'addrof':
            f = self.vt_field(a, bi)    # &structThis.field / &ref.field
            return self.put(d, Val(f.text, f.ty, kind='addrof'))
        if op == '+' and bi is not None and bi >= 0x10 and (a.kind == 'expr' and self.is_ref_obj(a)):
            f = self.field_at(a, bi)   # &obj.field: a ref/receiver argument
            return self.put(d, Val(f.text, f.ty, kind='addrof'))
        if a.kind == 'zero' and op in ('+', '|', '^') and b is not None:
            return self.put(d, b)
        if a.kind == 'plumb' or (b is not None and b.kind == 'plumb'):
            return self.put(d, Val('plumb', kind='plumb'))
        for v in (a, b):
            if v is not None and v.kind not in ('expr', 'zero'):
                raise Unsupported('%s on %s' % (ins.mnemonic, v.kind))
        if b is None:
            raise Unsupported(ins.mnemonic)
        if bi == 0 and op in ('+', '-', '|', '^', '<<', '>>'):
            return self.put(d, a)
        if op == '&' and bi == 1 and self.etype(a.ty) == E_BOOL:
            return self.put(d, a)
        if op == '^' and bi == 1 and (self.etype(a.ty) == E_BOOL or (a.ty is None and re.search(
                r'(==|!=|<=|>=|<|>|^!|&&|\|\|)', a.text) and ' ? ' not in a.text)):
            t = a.text
            m = re.match(r'^!(\w[\w.]*)$', t)
            return self.put(d, Val(m.group(1) if m else '!%s' % par(t), T_BOOL))   # eor #1 on a bool: logical not
        if op in ('&', '|', '^') and self.etype(a.ty) == E_BOOL and b is not None and self.etype(b.ty) == E_BOOL:
            return self.put(d, Val('%s %s %s' % (par(a.text), op, par(b.text)), T_BOOL))
        if b.kind == 'zero':
            b = Val('0')
        if a.kind == 'zero':
            a = Val('0')
        self.put(d, Val('%s %s %s' % (par(a.text), op, par(b.text)), a.ty or b.ty))

    def is_ref_obj(self, v):
        if isinstance(v.x, tuple) and v.x[0] == 'this':
            return not self.td.is_valuetype
        return v.ty is not None and self.is_ref(v.ty) and self.etype(v.ty) not in (E_STR, E_SZARRAY)

    def op_add(self, i, o): self._bin(i, o, '+')
    def op_sub(self, i, o): self._bin(i, o, '-')
    def op_mul(self, i, o): self._bin(i, o, '*')
    def op_sdiv(self, i, o): self._bin(i, o, '/')
    def op_udiv(self, i, o): self._bin(i, o, '/')
    def op_and(self, i, o): self._bin(i, o, '&')
    def op_orr(self, i, o): self._bin(i, o, '|')
    def op_eor(self, i, o): self._bin(i, o, '^')
    def op_lsl(self, i, o): self._bin(i, o, '<<')
    def op_lsr(self, i, o): self._bin(i, o, '>>')
    def op_asr(self, i, o): self._bin(i, o, '>>')
    def op_fadd(self, i, o): self._bin(i, o, '+')
    def op_fsub(self, i, o): self._bin(i, o, '-')
    def op_fmul(self, i, o): self._bin(i, o, '*')
    def op_fdiv(self, i, o): self._bin(i, o, '/')

    def op_neg(self, ins, ops):
        a = self.src(ops[1])
        self.put(self.dst(ops), Val('-%s' % par(a.text), a.ty))
    op_fneg = op_neg

    def op_mvn(self, ins, ops):
        a = self.src(ops[1])
        self.put(self.dst(ops), Val('~%s' % par(a.text), a.ty))

    def op_msub(self, ins, ops):
        a, b, c = (self.src(ops[i]) for i in (1, 2, 3))
        self.put(self.dst(ops), Val('%s - %s * %s' % (par(c.text), par(a.text), par(b.text)), a.ty))

    def op_madd(self, ins, ops):
        a, b, c = (self.src(ops[i]) for i in (1, 2, 3))
        self.put(self.dst(ops), Val('%s + %s * %s' % (par(c.text), par(a.text), par(b.text)), a.ty))
    op_fmadd = op_madd

    def _cast(self, ins, ops, cast, t=None):
        a = self.src(ops[1])
        if a.kind == 'zero':
            a = Val('0')
        if a.kind != 'expr':
            raise Unsupported('%s of %s' % (ins.mnemonic, a.kind))
        self.put(self.dst(ops), Val(('(%s)%s' % (cast, par(a.text))) if cast else a.text, t or a.ty))

    def op_sxtw(self, i, o): self._cast(i, o, None)
    def op_uxtw(self, i, o): self._cast(i, o, None)
    def op_sxtb(self, i, o): self._cast(i, o, 'sbyte')
    def op_uxtb(self, i, o): self._cast(i, o, 'byte')
    def op_sxth(self, i, o): self._cast(i, o, 'short')
    def op_uxth(self, i, o): self._cast(i, o, 'ushort')

    def op_scvtf(self, ins, ops):
        f = self.reg_of(ops[0]).startswith('s')
        self._cast(ins, ops, 'float' if f else 'double', T_R4 if f else T_R8)
    op_ucvtf = op_scvtf

    def op_fcvt(self, ins, ops):
        f = self.reg_of(ops[0]).startswith('s')
        self._cast(ins, ops, 'float' if f else 'double', T_R4 if f else T_R8)

    def op_fcvtzs(self, ins, ops):
        self._cast(ins, ops, 'long' if self.reg_of(ops[0]).startswith('x') else 'int', T_I4)
    op_fcvtzu = op_fcvtzs

    # flags
    def _cmp(self, ins, ops, neg=False):
        a, b = self.src(ops[0]), self.src(ops[1])
        kinds = {a.kind, b.kind}
        if 'klassof' in kinds:
            obj, k = (a, b) if a.kind == 'klassof' else (b, a)
            if k.kind == 'klass' and obj.x is not None:
                self.flags = ('cmp', Val('%s.GetType()' % par(obj.x.text)), Val(k.text))
                return
            dn = _IL2CPP_DEFAULTS.get(k.text[5:]) if k.kind == 'plumb' and k.text.startswith('cell+') else None
            if dn and obj.x is not None and getattr(obj.x, 'text', None):
                # il2cpp_defaults.<x>_class: a castclass/unbox check against a corlib primitive (or string/object)
                self.flags = ('cmp', Val('%s.GetType()' % par(obj.x.text)), Val('typeof(%s)' % dn))
                return
            raise Unsupported('type check against a runtime-filled class cell')
        if 'plumb' in kinds:
            if kinds <= {'plumb', 'zero', 'klass'} or (b.imm() is not None or a.imm() is not None):
                self.flags = ('plumb',)
                return
            raise Unsupported('compare against runtime data')
        for v in (a, b):
            if v.kind not in ('expr', 'zero'):
                raise Unsupported('compare of %s' % v.kind)
        if neg:
            b = Val('-%s' % par(b.text), b.ty)
        self.flags = ('cmp', a, b)

    def op_cmp(self, i, o): self._cmp(i, o)
    def op_fcmp(self, i, o): self._cmp(i, o)
    def op_cmn(self, i, o): self._cmp(i, o, neg=True)

    def op_tst(self, ins, ops):
        a, b = self.src(ops[0]), self.src(ops[1])
        if a.kind == 'plumb':
            self.flags = ('plumb',)
            return
        if a.kind != 'expr':
            raise Unsupported('tst of %s' % a.kind)
        if self.etype(a.ty) == E_BOOL and b.imm() == 1:
            self.flags = ('cmp', a, Val('0', kind='zero'))
            return
        self.flags = ('cmp', Val('%s & %s' % (par(a.text), par(b.text))), Val('0', kind='zero'))

    def op_subs(self, ins, ops):
        if self.dst(ops) in ('xzr', 'wzr'):
            return self._cmp(ins, ops[1:])
        self._bin(ins, ops, '-')
        if self.get(self.dst(ops)).kind == 'plumb':
            self.flags = ('plumb',)
            return
        self.flags = ('cmp', self.get(self.dst(ops)), Val('0', kind='zero'))

    def op_ands(self, ins, ops):
        self._bin(ins, ops, '&')
        self.flags = ('cmp', self.get(self.dst(ops)), Val('0', kind='zero'))

    def cond_text(self, cc):
        f = self.flags
        if f is None:
            raise Unsupported('branch without compare')
        if f[0] == 'plumb':
            return None
        _, a, b = f
        o = _COND.get(cc)
        if o is None:
            raise Unsupported('condition %s' % cc)
        if b.kind == 'zero':
            if self.etype(a.ty) == E_BOOL and o in ('==', '!='):
                return ('!%s' % par(a.text)) if o == '==' else a.text
            bt = self.zero_for(a.ty) if a.ty else '0'
        else:
            if b.ty is not None and re.match(r'^(num|fnum|stk)\d+$', a.text):
                self.local_hints.setdefault(a.text, b.ty)
            bt = self.coerce(b.text, b.ty, a.ty) if a.ty else b.text
            if b.ty and a.kind == 'expr' and re.match(r'^-?\d+$', a.text):
                return '%s %s %s' % (self.coerce(a.text, a.ty, b.ty), o, par(bt))
        return '%s %s %s' % (par(a.text), o, par(bt))

    def set_cond(self, c):
        if c is None:
            self.plumb[self.ins.ip] = 'plumb'
            self.cond = 'false'
        else:
            self.cond = c

    def op_bcond(self, ins, ops):
        self.set_cond(self.cond_text(ins.mnemonic[2:]))

    def op_cbz(self, ins, ops):
        v = self.src(ops[0])
        if v.kind == 'plumb':
            if isinstance(v.x, tuple) and v.x[0] == 'clinit':
                self.clinit_guard = v.x[1]
            return self.set_cond(None)
        if v.kind not in ('expr', 'zero'):
            raise Unsupported('cbz on %s' % v.kind)
        self.flags = ('cmp', v, Val('0', kind='zero'))
        self.set_cond(self.cond_text('eq' if ins.mnemonic == 'cbz' else 'ne'))
    op_cbnz = op_cbz

    def op_tbz(self, ins, ops):
        v = self.src(ops[0])
        bit = ops[1].imm
        if v.kind == 'plumb':
            return self.set_cond(None)
        if v.kind != 'expr':
            raise Unsupported('tbz on %s' % v.kind)
        z = ins.mnemonic == 'tbz'
        if bit == 0 and self.etype(v.ty) == E_BOOL:
            self.set_cond(('!%s' % par(v.text)) if z else v.text)
        elif bit in (31, 63):
            self.set_cond('%s %s 0' % (par(v.text), '>=' if z else '<'))
        else:
            self.set_cond('(%s & %d) %s 0' % (par(v.text), 1 << bit, '==' if z else '!='))
    op_tbnz = op_tbz

    def _cc(self, ins):
        return ins.cs.op_str.split(',')[-1].strip()

    def op_cset(self, ins, ops):
        c = self.cond_text(self._cc(ins))
        if c is None:
            raise Unsupported('cset on plumbing')
        self.put(self.dst(ops), Val(c, T_BOOL))

    def op_csel(self, ins, ops):
        a, b = self.src(ops[1]), self.src(ops[2])
        c = self.cond_text(self._cc(ins))
        if c is None:
            raise Unsupported('csel on plumbing')
        fdst = ops[0].type == 1 and self.reg_of(ops[0])[:1] in ('s', 'd')
        def looks_bool(v):
            if fdst:
                return False                    # fcsel: a float/double select, never bool
            if v.ty is not None:
                return self.etype(v.ty) == E_BOOL
            if ' ? ' in v.text:
                return False
            return bool(re.search(r'(==|!=|<|>|^!|\btrue\b|\bfalse\b)', v.text))
        if fdst:
            ft = a.ty if a.kind != 'zero' and a.ty is not None else b.ty
            if ft is None:
                ft = T_R4 if self.reg_of(ops[0]).startswith('s') else T_R8
        at = (('false' if looks_bool(b) else self.zero_for(ft if fdst else b.ty)) if a.kind == 'zero' else a.text)
        bt = (('false' if looks_bool(a) else self.zero_for(ft if fdst else a.ty)) if b.kind == 'zero' else b.text)
        if a.kind != 'zero' and b.kind != 'zero' and looks_bool(a) != looks_bool(b):
            if a.imm() in (0, 1):
                at = 'true' if a.imm() else 'false'
            if b.imm() in (0, 1):
                bt = 'true' if b.imm() else 'false'
        self.put(self.dst(ops), Val('%s ? %s : %s' % (par(c), at, bt), a.ty or b.ty))
    op_fcsel = op_csel

    def op_csinc(self, ins, ops):
        a, b = self.src(ops[1]), self.src(ops[2])
        c = self.cond_text(self._cc(ins))
        if c is None:
            raise Unsupported('csinc on plumbing')
        self.put(self.dst(ops), Val('%s ? %s : %s + 1' % (par(c), a.text, par(b.text)), a.ty))

    # loads / stores
    def _ld(self, ins, ops, regs, size):
        memop = ops[len(regs)]
        base, disp, idx = self.mem(memop)
        post = len(ops) > len(regs) + 1
        ea = 0 if post else disp
        if idx is not None:
            if base.kind == 'arrdata':
                vals = [self.elem(base.x[0], idx)]
            elif base.kind == 'expr' and self.etype(base.ty) == E_SZARRAY:
                vals = [self.elem(base, self.biased_index(memop, idx, ea))]
            elif base.kind == 'addr' and len(regs) == 1 and regs[0][:1] == 'x' and size == 8:
                tab = self.static_string_table(base.x[1] + ea)
                if tab is None:
                    raise Unsupported('indexed load off addr')
                vals = [Val('strtab', kind='strtab', x=('tab', tab, idx.text))]
            else:
                raise Unsupported('indexed load off %s' % base.kind)
        elif base.kind == 'strtab' and ea == 0 and len(regs) == 1:
            tab, it = base.x[1], base.x[2]
            vals = [Val('new string[] { %s }[%s]' % (', '.join(tab), it), T_STR)]
        elif base.kind == 'unboxptr' and ea == 0 and len(regs) == 1:
            mn = ins.mnemonic
            r = regs[0]
            if r[:1] == 's':
                cn = 'float'
            elif r[:1] == 'd':
                cn = 'double'
            elif mn in ('ldrb', 'ldurb', 'ldarb'):
                cn = 'bool'
            elif mn in ('ldrsb', 'ldursb'):
                cn = 'sbyte'
            elif mn in ('ldrh', 'ldurh'):
                cn = 'ushort'
            elif mn in ('ldrsh', 'ldursh'):
                cn = 'short'
            elif r[:1] == 'w' or mn in ('ldrsw', 'ldursw'):
                cn = 'int'
            else:
                cn = 'long'
            ty = {'bool': T_BOOL, 'int': T_I4, 'float': T_R4, 'double': T_R8}.get(cn)
            if ty is None:
                raise Unsupported('unbox to %s' % cn)
            o = base.x[0]
            vals = [Val('((%s)%s)' % (cn, par(o.text)), ty)]
        elif base.kind == 'sp':
            vals = [self.stack_value(base.x[1] + ea + k * size) for k in range(len(regs))]
        elif base.kind in ('page', 'addr') and all(r[:1] in ('s', 'd', 'q') for r in regs):
            vals = [self.float_const(base.x[1] + ea + k * size, r) for k, r in enumerate(regs)]
        else:
            vals = [self.field_at(base, ea + k * size) for k in range(len(regs))]
        rw = {'b': 1, 'h': 2, 's': 4, 'w': 4, 'd': 8, 'x': 8, 'q': 16}
        for i, (r, v) in enumerate(zip(regs, vals)):
            # a scalar register loading the first member of a struct-typed field: that member, not the struct
            for _ in range(4):
                if not (v.kind == 'expr' and v.ty is not None and self.is_struct(v.ty)):
                    break
                lay = self.struct_layout(v.ty)
                if not lay or rw.get(r[:1], 8) >= lay['size']:
                    break
                try:
                    v = self.sub_field(v.text, v.ty, 0)
                except Unsupported:
                    break
            if r[:1] == 'd' and idx is None and base.kind != 'sp' and v.kind == 'expr' \
                    and self.etype(v.ty) == E_R4:
                try:
                    v1 = self.field_at(base, ea + i * size + 4)
                    for _ in range(4):
                        if not (v1.kind == 'expr' and v1.ty is not None and self.is_struct(v1.ty)):
                            break
                        v1 = self.sub_field(v1.text, v1.ty, 0)
                    if v1.kind == 'expr' and self.etype(v1.ty) == E_R4:
                        nv = Val(v.text, v.ty, v.kind, v.x)
                        nv.lanes = (v, v1)
                        v = nv
                except Unsupported:
                    pass
            vals[i] = v
        for r, v in zip(regs, vals):
            self.put(r, v)
        self._writeback(ins, ops, regs, base, disp, post)

    def biased_index(self, memop, idx, disp):
        """`ldr x0, [arr, x23, lsl #3]` with x23 = i + 4: the compiler folded the 0x20 array header into the
        index, so the element is arr[x23 - 4]"""
        sh = memop.shift.value if memop.shift.type else 0
        size = 1 << sh
        if (ARR_DATA - disp) % size:
            raise Unsupported('array index with odd bias')
        bias = (ARR_DATA - disp) // size
        if idx.kind == 'zero':
            raise Unsupported('array index into the header')
        iv = idx.imm()
        if iv is not None:
            return Val(str(iv - bias), T_I4)
        m = re.match(r'^\(?(.+?) \+ (\d+)\)?$', idx.text)
        if m and int(m.group(2)) == bias:
            return Val(m.group(1), idx.ty)
        return Val('%s - %d' % (par(idx.text), bias) if bias else idx.text, idx.ty)

    def float_const(self, va, reg):
        """a float/double literal the compiler put in read-only data (ldr s1, [x8, #:lo12:const])"""
        import struct as _st
        n = 4 if reg.startswith('s') else (16 if reg.startswith('q') else 8)
        raw = self.bin.read(va, n)
        if n == 16:
            if not raw or len(raw) < 16:
                raise Unsupported('vector constant at %#x' % va)
            vc = Val('0', kind='zero') if not any(raw) else Val('vconst', kind='vconst')
            vc.raw = bytes(raw)
            return vc
        if not raw or len(raw) < n:
            raise Unsupported('float constant at %#x' % va)
        f = _st.unpack('<f' if n == 4 else '<d', raw)[0]
        t = T_R4 if n == 4 else T_R8
        if f != f or f in (float('inf'), float('-inf')):
            txt = ('float' if n == 4 else 'double') + ('.NaN' if f != f else
                                                       '.PositiveInfinity' if f > 0 else '.NegativeInfinity')
        else:
            txt = self.coerce(repr(f), None, t)
        fv = Val(txt, t)
        fv.raw = bytes(raw)
        return fv

    def stack_value(self, off):
        v = self.st.get(('stk', off))
        if v is not None:
            return v
        for key, sv in self.st.items():
            if isinstance(key, tuple) and key[0] == 'stk' and key[1] < off and sv.kind == 'expr' \
                    and sv.ty is not None and self.is_struct(sv.ty):
                lay = self.struct_layout(sv.ty)
                if lay and off < key[1] + lay['size']:
                    try:
                        return self.sub_field(sv.text, sv.ty, off - key[1])
                    except Unsupported:
                        break
        return Val('stack', kind='bad')

    def _writeback(self, ins, ops, regs, base, disp, post):
        if not (ins.cs.writeback or post):
            return
        if base.kind != 'sp':
            raise Unsupported('writeback on %s' % base.kind)
        rb = ins.cs.reg_name(ops[len(regs)].mem.base)
        inc = ops[len(regs) + 1].imm if post else disp
        self.put(rb, Val('sp', kind='sp', x=('sp', base.x[1] + inc)))

    def op_ldr(self, ins, ops):
        if ops[1].type != 3:
            raise Unsupported('pc-relative ldr')
        self._ld(ins, ops, [self.reg_of(ops[0])], 8)
    op_ldrb = op_ldrh = op_ldrsb = op_ldrsh = op_ldrsw = op_ldr
    op_ldur = op_ldurb = op_ldurh = op_ldursb = op_ldursh = op_ldursw = op_ldr
    op_ldar = op_ldarb = op_ldapr = op_ldaprb = op_ldr

    def op_ldp(self, ins, ops):
        r0 = self.reg_of(ops[0])
        sz = 4 if r0[0] in 'ws' else (16 if r0[0] == 'q' else 8)
        self._ld(ins, ops, [r0, self.reg_of(ops[1])], sz)
    op_ldpsw = op_ldp

    def _st(self, ins, ops, regs, size):
        memop = ops[len(regs)]
        base, disp, idx = self.mem(memop)
        post = len(ops) > len(regs) + 1
        ea = 0 if post else disp
        if idx is not None:
            if base.kind == 'expr' and self.etype(base.ty) == E_SZARRAY:
                t = self.elem(base, self.biased_index(memop, idx, ea))
            elif base.kind != 'arrdata':
                raise Unsupported('indexed store off %s' % base.kind)
            else:
                t = self.elem(base.x[0], idx)
            v = self.get(regs[0])
            val = self.zero_for(t.ty) if v.kind == 'zero' else v.text
            if v.kind not in ('expr', 'zero'):
                raise Unsupported('store of %s' % v.kind)
            self.stmts.append('%s = %s;' % (t.text, val))
            return
        for k, r in enumerate(regs):
            v = self.get(r)
            if size == 16 and base.kind != 'sp' and self.const_bytes(v, 16) is None:
                lay = self.struct_layout(v.ty) if (v.kind == 'expr' and v.ty is not None and self.is_struct(v.ty)) else None
                if not (lay and lay['size'] == 16 and len(regs) == 1):
                    raise Unsupported('vector store')   # (a whole 16-byte struct copied through a q register is fine)
            self.store(base, ea + k * size, v, size)
        self._writeback(ins, ops, regs, base, disp, post)

    def op_str(self, ins, ops):
        r = self.reg_of(ops[0])
        mn = ins.mnemonic
        w = 1 if mn.endswith('b') else 2 if mn.endswith('h') else (4 if r[0] in 'ws' else 16 if r[0] == 'q' else 8)
        self._st(ins, ops, [r], w)
    op_strb = op_strh = op_stur = op_sturb = op_sturh = op_stlr = op_stlrb = op_str

    def op_stp(self, ins, ops):
        r0 = self.reg_of(ops[0])
        sz = 4 if r0[0] in 'ws' else (16 if r0[0] == 'q' else 8)
        self._st(ins, ops, [r0, self.reg_of(ops[1])], sz)

    def op_nop(self, ins, ops):
        pass
    op_hint = op_prfm = op_dmb = op_dsb = op_isb = op_bti = op_paciasp = op_autiasp = op_nop

    # calls
    def args_for(self, md):
        gi = vi = 0
        recv = None
        if not (md.flags & 0x10):
            r0 = self.st.get('x0')
            stale = r0 is None or r0.kind in ('bad', 'zero') or (
                r0.kind == 'expr' and r0.ty is not None and self.etype(r0.ty) in (E_BOOL, E_R4, E_R8) + tuple(INTS))
            if stale and not (self.m.flags & 0x10) and not self.td.is_valuetype \
                    and (md.declaring == self.td.index or self._is_base(md.declaring)):
                # clang saw the callee never reads `this` and didn't bother loading x0: it's ours
                recv = Val('this', None, x=('this',))
            else:
                recv = self.get('x0')
            if recv.kind == 'sp':
                # a struct method called on a local spilled to the stack: `&stk48` -> stk48
                sv = self.st.get(('stk', recv.x[1]))
                if sv is not None and sv.kind == 'expr':
                    recv = Val(sv.text, sv.ty)
            gi = 1
        args = []
        for p in self.meta.method_params(md):
            t = self.ty(p.type)
            br = self.byref(t)
            if not br and self.is_struct(t):
                v, gi, vi = self.struct_arg(t, gi, vi)
                args.append(v)
                continue
            reg = ('v%d' % vi) if (self.is_float(t) and not br) else ('x%d' % gi)
            if self.is_float(t) and not br:
                vi += 1
            else:
                gi += 1
            if self.st.get(canon(reg)) is None and not br and (self.is_float(t) or self.etype(t) in (E_BOOL,) + tuple(INTS)
                                                               or self.is_enum_ty(t)):
                # the caller never set this argument register: the native callee ignores the value
                # (clang only skips the move for a parameter the callee never reads), so any value is equivalent
                v = Val('0', kind='zero')
            else:
                v = self.get(reg)
            if v.kind == 'zero':
                z = self.zero_for(t)
                tn = self.tname(t) if z == 'null' else None
                v = Val(('(%s)null' % tn) if tn else z, t)
            elif v.kind == 'addrof':
                v = Val(('ref ' if br else '') + v.text, v.ty)
            elif v.kind == 'klass' and self.etype(t) in (E_CLASS, E_OBJECT):
                v = Val(v.text, t)   # typeof(X) passed as Type
            elif v.kind != 'expr':
                raise Unsupported('argument of kind %s' % v.kind)
            else:
                v = Val(self.coerce(v.text, v.ty, t), v.ty)
            args.append(v)
        return recv, args

    def struct_arg_from(self, t, comps):
        saved = {('v%d' % k): self.st.get('v%d' % k) for k in range(len(comps))}
        for k, c in enumerate(comps):
            self.st['v%d' % k] = c
        try:
            return self.struct_arg(t, 0, 0)
        finally:
            for k, v in saved.items():
                if v is None:
                    self.st.pop(k, None)
                else:
                    self.st[k] = v

    def struct_arg(self, t, gi, vi):
        lay = self.struct_layout(t)
        if not lay:
            raise Unsupported('struct argument of unknown layout')
        tn = self.tname(t)
        if lay['hfa']:
            n = lay['hfa'][0]
            comps = [self.get('v%d' % (vi + k)) for k in range(n)]
            names = [f[1] for f in lay['fields']]
            if all(c.kind == 'zero' for c in comps):
                return Val('default(%s)' % tn, t), gi, vi + n
            texts = []
            for c in comps:
                if c.kind == 'zero':
                    texts.append('0f' if lay['hfa'][1] == 'f' else '0.0')
                elif c.kind == 'expr':
                    texts.append(c.text)
                else:
                    raise Unsupported('struct component of kind %s' % c.kind)
            pre = None
            for tx, nm in zip(texts, names):
                if not tx.endswith('.' + nm):
                    pre = None
                    break
                p = tx[:-len(nm) - 1]
                if pre is None:
                    pre = p
                elif p != pre:
                    pre = None
                    break
            if pre is not None:
                return Val(pre, t), gi, vi + n
            td = self.td_of(t)
            if td is not None and n in self.ctor_arities(td):
                return Val('new %s(%s)' % (tn, ', '.join(texts)), t), gi, vi + n
            raise Unsupported('struct built from loose components')
        if lay['size'] <= 16:
            v = self.get('x%d' % gi)
            nregs = 1 if lay['size'] <= 8 else 2
            if v.kind == 'zero':
                return Val('default(%s)' % tn, t), gi + nregs, vi
            if v.kind == 'expr' and v.ty is not None and self.tname(v.ty) == tn:
                return v, gi + nregs, vi
            raise Unsupported('small struct argument of unknown origin')
        v = self.get('x%d' % gi)
        if v.kind == 'sp':
            sv = self.st.get(('stk', v.x[1]))
            if sv is not None and sv.kind == 'expr' and sv.ty is not None and self.tname(sv.ty) == tn:
                return sv, gi + 1, vi
        if v.kind == 'addrof' and v.ty is not None and self.tname(v.ty) == tn:
            return Val(v.text, t), gi + 1, vi
        raise Unsupported('large struct argument')

    def render_call(self, md, recv, args, gname=None):
        td = self.meta.typedefs[md.declaring]
        mname = md.name if md.name.startswith('.') else md.name.rsplit('.', 1)[-1]
        name = self.safe(mname.lstrip('.').replace('|', '_'))
        a = ', '.join(x.text for x in args)
        if gname and '<' in gname and '<' not in name:
            head = gname.split('<')[0]
            if head.rsplit('.', 1)[-1] == md.name:
                name = self.safe(md.name) + gname[len(head):]
        special = md.flags & 0x800
        if md.name == '.ctor':
            if recv is not None and isinstance(recv.x, tuple) and recv.x[0] == 'this':
                if md.index == self.m.index:
                    raise Unsupported('constructor calling itself (folded body)')
                if re.search(r'\b(tmp|num|fnum|stk)\d+\b', a):
                    raise Unsupported('constructor initializer needs locals')
                if md.declaring != self.td.index:
                    ptd = self.td_of(self.ty(self.td.parent)) if self.td.parent >= 0 else None
                    if ptd is not None and md.declaring != ptd:
                        # the parent's trivial ctor was inlined: the call goes to a further ancestor
                        if self.ctor_arities(ptd) in (set(), {0}) or 0 in self.ctor_arities(ptd):
                            return ('ctor', '')
                        raise Unsupported('base ctor of a further ancestor')
                    if ptd is not None and md.param_count not in self.ctor_arities(ptd) and self.ctor_arities(ptd):
                        raise Unsupported('base ctor arity mismatch')
                return ('ctor', a)
            if recv is not None and recv.kind == 'newobj':
                if len(recv.x) > 2:
                    self.L.__dict__.setdefault('_a64_roles', {})[recv.x[2]] = 'new'
                ktd = recv.x[1] if isinstance(recv.x, tuple) and recv.x[0] == 'td' and recv.x[1] is not None else None
                if ktd is not None and ('<' in self.meta.typedefs[ktd].name or '>' in self.meta.typedefs[ktd].name) \
                        and not self.cg_ok(ktd):
                    raise Unsupported('allocation of a compiler-generated type')
                if ktd is not None and ktd != md.declaring and self.cg_ok(ktd) and not args \
                        and 1 in self.ctor_arities(ktd) and 0 not in self.ctor_arities(ktd):
                    # iterator class: its (int state) ctor was inlined down to System.Object..ctor
                    kn = self.tname(recv.ty) if recv.ty is not None else None
                    if not kn or re.search(r'_\d+$', kn.split('<')[0]):
                        kn = self.type_ref(self.meta.typedefs[ktd])
                    return ('new', recv, 'new %s(0)' % kn)
                if ktd is not None and self.ctor_arities(ktd) and len(args) not in self.ctor_arities(ktd):
                    consts = all(re.match(r'^(-?\d+(\.\d+)?f?|true|false|null|\(\w[\w.<>]*\)(null|-?\d+)|"(?:[^"\\]|\\.)*")$', x.text)
                                 for x in args)
                    if ktd != md.declaring and 0 in self.ctor_arities(ktd) and consts:
                        args = []    # the derived ctor (inlined) passed constants to its base
                        a = ''
                    else:
                        raise Unsupported('no %d-arg constructor on %s' % (len(args), self.meta.typedefs[ktd].name))
                kname = self.tname(recv.ty) if recv.ty is not None else None
                if kname and re.search(r'_\d+$', kname.split('<')[0]):
                    kname = None
                if ktd is not None and ktd != md.declaring:
                    kd = self.meta.typedefs[ktd]
                    if kd.generic_container != -1 and not (kname and '<' in kname):
                        raise Unsupported('generic allocation without type arguments')
                    if args and not any(self.meta.methods[mi].name == '.ctor' and self.meta.methods[mi].param_count == len(args)
                                        for mi in range(kd.method_start, kd.method_start + kd.method_count)):
                        raise Unsupported('base ctor with args on derived allocation')
                    return ('new', recv, 'new %s(%s)' % (kname or self.type_ref(kd), a))
                if td.generic_container != -1:
                    if not (kname and '<' in kname):
                        raise Unsupported('generic allocation without type arguments')
                    return ('new', recv, 'new %s(%s)' % (kname, a))
                return ('new', recv, 'new %s(%s)' % (kname or self.type_ref(td), a))
            raise Unsupported('ctor call on an existing object')
        if recv is None:
            head = self.type_ref(td)
            if td.generic_container != -1:
                raise Unsupported('static call on open generic class %s' % td.name)
        elif recv.kind == 'zero':
            raise Unsupported('call on null')
        elif recv.kind in ('expr', 'addrof'):
            if recv.kind == 'addrof' and recv.x == ('this',) and md.declaring == self.td.index:
                head = 'this'
            elif isinstance(recv.x, tuple) and recv.x[0] == 'this' and md.declaring != self.td.index \
                    and md.slot == 0xFFFF and not (md.flags & 0x40):
                head = 'base' if self._is_base(md.declaring) else 'this'
            else:
                head = par(recv.text)
        else:
            raise Unsupported('receiver %s' % recv.kind)
        if mname == 'get_Item' and args and recv is not None:
            return '%s[%s]' % (head, a)
        if mname == 'set_Item' and len(args) >= 2 and recv is not None:
            return ('set', '%s[%s]' % (head, ', '.join(x.text for x in args[:-1])), args[-1].text)
        if special and mname.startswith('get_') and not args:
            return '%s.%s' % (head, name[4:])
        if special and mname.startswith('set_') and len(args) == 1:
            return ('set', '%s.%s' % (head, name[4:]), a)
        if special and md.name.startswith('op_'):
            ops = {'op_Equality': '==', 'op_Inequality': '!=', 'op_Implicit': None, 'op_Addition': '+',
                   'op_Subtraction': '-', 'op_Multiply': '*', 'op_Division': '/', 'op_LessThan': '<',
                   'op_GreaterThan': '>', 'op_LessThanOrEqual': '<=', 'op_GreaterThanOrEqual': '>='}
            o = ops.get(md.name, '?')
            if o and o != '?' and len(args) == 2:
                return '%s %s %s' % (par(args[0].text), o, par(args[1].text))
            if o is None and len(args) == 1:
                return args[0].text
        return '%s.%s(%s)' % (head, name, a)

    def ctor_arities(self, td):
        d = self.meta.typedefs[td]
        return {self.meta.methods[mi].param_count for mi in range(d.method_start, d.method_start + d.method_count)
                if self.meta.methods[mi].name == '.ctor'}

    def _is_base(self, decl_td):
        try:
            return decl_td in self.il.base_chain_tds(self.td.index)
        except Exception:
            return False

    def materialize_new(self, v):
        """newobj whose fields are touched without a ctor call -> `var tmp = new T();` (IL2CPP inlined a
        trivial constructor). Only when T really has a parameterless (or no) constructor."""
        ktd = v.x[1] if v.x and len(v.x) > 1 else None
        if ktd is None:
            raise Unsupported('fresh object of unknown class')
        d = self.meta.typedefs[ktd]
        cargs = ''
        if '<' in d.name and self.cg_ok(ktd) and not d.is_valuetype:
            # closure / iterator class (RipKit copies these into the project): its trivial ctor was inlined;
            # an iterator's ctor takes the start state, which the following field store sets again anyway
            if self.ctor_arities(ktd) and 0 not in self.ctor_arities(ktd):
                if 1 not in self.ctor_arities(ktd):
                    raise Unsupported('inlined constructor of %s' % d.name)
                cargs = '0'
        elif '<' in d.name or (self.ctor_arities(ktd) and 0 not in self.ctor_arities(ktd)) or d.is_valuetype:
            raise Unsupported('inlined constructor of %s' % d.name)
        name = self.tname(v.ty) if v.ty is not None else None
        if not name or re.search(r'_\d+$', name.split('<')[0]):
            if d.generic_container != -1:
                raise Unsupported('generic allocation without type arguments')
            name = self.type_ref(d)
        if len(v.x) > 2:
            self.L.__dict__.setdefault('_a64_roles', {})[v.x[2]] = 'new'
        tn = self.new_tmp()
        self.stmts.append('var %s = new %s(%s);' % (tn, name, cargs))
        v.kind, v.text = 'expr', tn

    def box_call(self, t):
        """il2cpp Box(klass, &value): x0 a class (often il2cpp_defaults.int32_class, read as plumb), x1 the
        address of a stack slot we just wrote -> `(object)value`"""
        x0, x1 = self.st.get('x0'), self.st.get('x1')
        if x0 is None or x1 is None or x1.kind != 'sp' or x0.kind not in ('klass', 'plumb'):
            return None
        if x0.kind == 'plumb' and not x0.text.startswith('cell+'):
            return None
        v = self.st.get(('stk', x1.x[1]))
        if v is None or v.kind not in ('expr', 'zero'):
            return None
        if self.callee(t)[0] is not None:
            return None
        txt = '0' if v.kind == 'zero' else v.text
        if x0.kind == 'klass' and x0.text.startswith('typeof(') and self.is_enum_ty(x0.ty):
            txt = '(%s)%s' % (self.tname(x0.ty), par(txt))
        return Val('(object)%s' % par(txt), self.obj_ty())

    def obj_ty(self):
        t = self.L.__dict__.get('_a64_obj_ty')
        if t is None:
            for td in self.meta.typedefs:
                if td.name == 'Object' and td.namespace == 'System':
                    t = self.ty_of_td(td.index)
                    break
            self.L._a64_obj_ty = t
        return t

    def apply_cast(self, obj_reg, tgt_reg):
        """end of an inline class cast that we assume succeeds: the object now has the target class"""
        obj, tgt = self.st.get(canon(obj_reg)), self.st.get(canon(tgt_reg))
        if obj is None or tgt is None or obj.kind != 'expr' or tgt.kind != 'klass' or not tgt.text.startswith('typeof('):
            return
        ktd = tgt.x[1] if isinstance(tgt.x, tuple) and tgt.x[0] == 'td' else None
        tn = tgt.text[7:-1]
        nty = tgt.ty if tgt.ty is not None else (self.ty_of_td(ktd) if ktd is not None else None)
        if nty is None:
            return
        new = Val('(%s as %s)' % (obj.text, tn), nty)
        for k, v in list(self.st.items()):
            if isinstance(v, Val) and v.kind == 'expr' and v.text == obj.text:
                self.st[k] = new
            elif isinstance(v, Val) and v.kind == 'klassof' and isinstance(v.x, Val) and v.x.text == obj.text:
                self.st[k] = Val('klassof', kind='klassof', x=new)
        self.flags = None

    def cg_ok(self, ktd):
        """compiler-generated nested classes RipKit transplants: <>c, <>c__DisplayClassN_M, <Foo>d__N"""
        d = self.meta.typedefs[ktd]
        return d.declaring >= 0 and bool(re.match(r'^(<>c(__DisplayClass\d+_\d+)?|<\w+>d__\d+)$', d.name))

    def is_delegate_td(self, td):
        try:
            chain = list(self.il.base_chain_tds(td))
        except Exception:
            return False
        return any(self.meta.typedefs[c].name == 'MulticastDelegate' for c in chain if c != td)

    def delegate_ctor(self, md):
        """IL2CPP builds `new D(target.Method)` as D..ctor(newobj, target, MethodInfo*) -> C# text"""
        recv, tgt, mth = self.st.get('x0'), self.st.get('x1'), self.st.get('x2')
        if recv is None or recv.kind != 'newobj' or mth is None or mth.kind != 'meta' or not mth.x:
            raise Unsupported('delegate construction')
        if mth.x[0] == 'method' and mth.x[1] is not None:
            m2 = self.meta.methods[mth.x[1]]
            mname = self.safe(m2.name.rsplit('.', 1)[-1])
            static = bool(m2.flags & 0x10)
            owner = self.type_ref(self.meta.typedefs[m2.declaring])
        elif mth.x[0] == 'spec' and mth.x[1] is not None:
            g = self.il.generic_method_name(mth.x[1])
            if 'FullySharedGeneric' in g:
                raise Unsupported('delegate to a fully shared generic method')
            head = g.split('<')[0]
            mname = head.rsplit('.', 1)[-1] + g[len(head):]
            m2 = self.meta.methods[self.il.method_specs[mth.x[1]][0]]
            static = bool(m2.flags & 0x10)
            owner = self.type_ref(self.meta.typedefs[m2.declaring])
        else:
            raise Unsupported('delegate target method')
        if static or tgt is None or tgt.kind == 'zero':
            target = '%s.%s' % (owner, mname)
        elif tgt.kind == 'expr' or (tgt.kind == 'addrof' and tgt.x == ('this',)):
            target = '%s.%s' % (par(tgt.text), mname)
        else:
            raise Unsupported('delegate target of kind %s' % tgt.kind)
        dname = self.tname(recv.ty) if recv.ty is not None else None
        if not dname or re.search(r'_\d+$', dname.split('<')[0]):
            dname = self.type_ref(self.meta.typedefs[md.declaring])
            if self.meta.typedefs[md.declaring].generic_container != -1:
                raise Unsupported('generic delegate without type arguments')
        tn = self.new_tmp()
        self.clobber()
        self.stmts.append('var %s = new %s(%s);' % (tn, dname, target))
        recv.kind, recv.text = 'expr', tn

    def do_call(self, md, gname, tail=False):
        if md.name == '.ctor' and self.is_delegate_td(md.declaring) and md.param_count == 2:
            return self.delegate_ctor(md)
        if md.name == 'GetTypeFromHandle' and self.meta.typedefs[md.declaring].name == 'Type':
            x0 = self.st.get('x0')
            if x0 is not None and x0.kind == 'klass' and x0.text.startswith('typeof('):
                self.clobber()                      # Type.GetTypeFromHandle(klass->byval_arg): typeof(X)
                if tail:
                    self.stmts.append('return %s;' % x0.text if self.ret_value else x0.text + ';')
                    return
                self.put('x0', Val(x0.text, self.ty(md.return_type)))
                return
        if gname and 'FullySharedGeneric' in gname:
            raise Unsupported('fully shared generic call %s' % gname.split('<')[0])
        if md.generic_container != -1 and not gname:
            raise Unsupported('generic method without its instantiation')
        rt0 = self.ty(md.return_type)
        if self.etype(rt0) in (0x13, 0x1E) and not gname:
            raise Unsupported('open generic return type')
        if gname and '<' in gname and self.m.generic_container == -1 and self.td.generic_container == -1:
            gps = self.L.__dict__.get('_a64_gp_names')
            if gps is None:
                try:
                    gps = {gp[1] for gp in self.meta.generic_parameters if gp and len(gp) > 1}
                except Exception:
                    gps = set()
                self.L._a64_gp_names = gps
            toks = set(re.split(r'[<>,\s\[\]]+', gname[gname.index('<'):]))
            if toks & gps:
                raise Unsupported('open generic argument in %s' % gname.split('<')[0])
        sret = None
        rt = self.ty(md.return_type)
        if rt and self.is_struct(rt):
            lay = self.struct_layout(rt)
            if not lay:
                raise Unsupported('struct return of unknown layout')
            if not lay['hfa'] and lay['size'] > 16:
                x8 = self.st.get('x8')
                if x8 is None or x8.kind != 'sp':
                    raise Unsupported('struct return buffer')
                sret = x8.x[1]
        recv, args = self.args_for(md)
        txt = self.render_call(md, recv, args, gname)
        if rt and self.is_struct(rt) and isinstance(txt, str) and not tail:
            lay = self.struct_layout(rt)
            tn = self.new_tmp()
            self.stmts.append('var %s = %s;' % (tn, txt))
            self.clobber()
            if lay['hfa']:
                for k, (_, fname, ft) in enumerate(lay['fields']):
                    self.put('v%d' % k, Val('%s.%s' % (tn, fname), ft))
            elif sret is not None:
                self.st[('stk', sret)] = Val(tn, rt)
            else:
                self.put('x0', Val(tn, rt))
                if lay['size'] > 8:
                    self.put('x1', Val(tn, rt, kind='structhi'))
            return
        if rt and self.is_struct(rt) and tail:
            raise Unsupported('struct return tail call')
        self.clobber()
        void = self.etype(rt) == E_VOID
        if isinstance(txt, tuple) and txt[0] == 'new':
            v = txt[1]
            tn = self.new_tmp()
            self.stmts.append('var %s = %s;' % (tn, txt[2]))
            v.kind, v.text = 'expr', tn   # every register holding the fresh object now names it
            return
        if isinstance(txt, tuple):
            if txt[0] == 'set':
                self.stmts.append('%s = %s;' % (txt[1], txt[2]))
            else:
                if self.m.name == '.ctor':
                    # the emitter promotes this into the `: base(...)` / `: this(...)` initializer
                    who = 'this' if md.declaring == self.td.index else 'base'
                    self.stmts.append('%s..ctor(%s);' % (who, txt[1]))
                else:
                    self.stmts.append('/* lift failed: ctor call */')
        elif void and tail and self.ret_value:
            raise Unsupported('tail call to a void method from a value-returning method')
        elif void:
            self.stmts.append(txt + ';')
        elif tail:
            self.stmts.append('return %s;' % txt if self.ret_value else txt + ';')
        else:
            tn = 'tmp%d' % self.tmp_n
            self.tmp_n += 1
            self.stmts.append('var %s = %s;' % (tn, txt))
            self.put('v0' if self.is_float(rt) else 'x0', Val(tn, rt))
            return
        if tail:
            if void or isinstance(txt, tuple):
                self.stmts.append('return;')

    def is_exception(self, t):
        td = self.td_of(t)
        if td is None:
            return False
        try:
            chain = [td] + list(self.il.base_chain_tds(td))
        except Exception:
            chain = [td]
        return any(self.meta.typedefs[c].name == 'Exception' and self.meta.typedefs[c].namespace == 'System'
                   for c in chain)

    def new_tmp(self):
        tn = 'tmp%d' % self.tmp_n
        self.tmp_n += 1
        return tn

    def clobber(self):
        for i in range(19):
            self.st.pop('x%d' % i, None)
        for i in list(range(8)) + list(range(16, 32)):
            self.st.pop('v%d' % i, None)

    def op_bl(self, ins, ops):
        self.call_target(ops[0].imm, tail=False)

    def hidden_spec(self):
        for i in range(8):
            v = self.st.get('x%d' % i)
            if v is not None and v.kind == 'meta' and isinstance(v.x, tuple) and v.x[0] == 'spec' and v.x[1] is not None:
                return v.x[1]
        return None

    def call_target(self, t, tail):
        self._guard = getattr(self, 'clinit_guard', None)
        self.clinit_guard = None
        # every delegate .ctor has the same body, so identical-code folding points them all at one address
        # that resolves to some arbitrary method: recognise the shape (fresh delegate object, MethodInfo in x2)
        r0, r2 = self.st.get('x0'), self.st.get('x2')
        if r0 is not None and r0.kind == 'newobj' and r2 is not None and r2.kind == 'meta' and not tail \
                and isinstance(r0.x, tuple) and r0.x[0] == 'td' and r0.x[1] is not None \
                and self.is_delegate_td(r0.x[1]):
            d = self.meta.typedefs[r0.x[1]]
            ctor = next((self.meta.methods[mi] for mi in range(d.method_start, d.method_start + d.method_count)
                         if self.meta.methods[mi].name == '.ctor'), None)
            if ctor is not None:
                return self.delegate_ctor(ctor)
        md, nm = self.callee(t)
        sp = self.hidden_spec()
        if sp is not None and (md is None or nm is not None):
            try:
                md = self.meta.methods[self.il.method_specs[sp][0]]
                nm = self.il.generic_method_name(sp)
            except Exception:
                pass
        if md is not None:
            return self.do_call(md, nm, tail)
        x0 = self.st.get('x0')
        bx = self.box_call(t)
        if bx is not None:
            self.clobber()
            self.put('x0', bx)
            return
        if x0 is not None and x0.kind == 'expr' and not tail and self.is_unbox_helper(t):
            self.clobber()   # il2cpp Object::Unbox(obj) == obj + 0x10: a pointer to the boxed value
            self.put('x0', Val('unbox', kind='unboxptr', x=(x0,)))
            return
        if self.is_noreturn(t):
            self.clobber()
            self.stmts.append('throw %s;' % x0.text if x0 is not None and x0.kind == 'expr'
                              and x0.text.startswith('tmp') and self.is_exception(x0.ty) else 'throw null;')
            return
        x1 = self.st.get('x1')
        x2 = self.st.get('x2')
        if x0 is not None and x0.kind == 'expr' and x1 is not None and x1.kind == 'plumb' \
                and x1.text.endswith('+0x40') and not tail:
            self.clobber()   # array store covariance check
            self.put('x0', Val('checked', kind='plumb'))
            return
        if x0 is not None and x0.kind == 'klassof' and x1 is not None and x1.kind == 'klass' \
                and x2 is not None and x2.imm() is not None and not tail:
            ktd = x1.x[1] if isinstance(x1.x, tuple) and x1.x[0] == 'td' else None
            if ktd is not None:
                self.clobber()
                self.put('x0', Val('vid', kind='vidata', x=(x0.x, ktd, x2.imm())))
                return
        if x0 is not None and x0.kind == 'expr' and x1 is not None and x1.kind == 'klass' and not tail:
            ktd = x1.x[1] if isinstance(x1.x, tuple) and x1.x[0] == 'td' else None
            kd = self.meta.typedefs[ktd] if ktd is not None else None
            is_iface = kd is not None and bool(kd.flags & 0x20)
            if is_iface and x2 is not None and x2.imm() is not None:
                self.clobber()
                self.put('x0', Val('vid', kind='vidata', x=(x0, ktd, x2.imm())))
                self.put('x1', Val('ifmeth', kind='plumb'))
                return
            if x2 is None or x2.kind not in ('expr',) or is_iface:
                self.clobber()
                tn = self.new_tmp()
                self.stmts.append('var %s = %s as %s;' % (tn, par(x0.text), x1.text[7:-1] if x1.text.startswith('typeof(') else x1.text))
                self.put('x0', Val(tn, x1.ty))
                return
        roles = self.L.__dict__.setdefault('_a64_roles', {})
        g = self._guard
        if g and x0 is not None and x0.kind == 'klass' and x0.text == g and roles.get(t) != 'new':
            roles[t] = 'clinit'
        if roles.get(t) == 'clinit':
            self.clobber()
            if tail:
                self.stmts.append('return;')
            return
        if x0 is not None and x0.kind == 'klass' and not tail:
            kt = x0.ty
            x1 = self.st.get('x1')
            self.clobber()
            if kt is not None and self.etype(kt) == E_SZARRAY and x1 is not None and x1.kind in ('expr',):
                try:
                    et = self.tname(self.il.type_from_ptr(kt[0]))
                except Exception:
                    et = None
                if not et:
                    raise Unsupported('array of unknown element type')
                tn = self.new_tmp()
                self.stmts.append('var %s = new %s[%s];' % (tn, et, x1.text))
                self.put('x0', Val(tn, kt))
            else:
                # object_new or class init: becomes `new T(...)` if a ctor consumes it
                self.put('x0', Val('newobj', kt, kind='newobj', x=(x0.x[0], x0.x[1], t) if x0.x else ('td', None, t)))
            return
        if x0 is not None and (x0.kind in ('meta', 'klass', 'plumb', 'cellptr') or (x0.x == ('lit',))):
            self.clobber()   # runtime-metadata init / class-init helpers
            if tail:
                self.stmts.append('return;')
            return
        if nm == 'shared':
            raise Unsupported('shared-body call %#x' % t)
        if nm:
            raise Unsupported('runtime call %s' % nm)
        if os.environ.get('A64_DBG_UNK'):
            print('UNK %#x x0=%r x1=%r x2=%r' % (t, self.st.get('x0'), self.st.get('x1'), self.st.get('x2')), file=sys.stderr)
        raise Unsupported('call to unknown %#x' % t)

    def op_blr(self, ins, ops):
        f = self.get(self.reg_of(ops[0]))
        if f.kind in ('ifn', 'vidata'):
            obj, itd, slot = f.x
            d = self.meta.typedefs[itd]
            md = None
            for mi in range(d.method_start, d.method_start + d.method_count):
                if self.meta.methods[mi].slot == slot:
                    md = self.meta.methods[mi]
                    break
            if md is None:
                raise Unsupported('interface slot %d of %s' % (slot, d.name))
            return self.do_call(md, None)
        if f.kind != 'vfn':
            raise Unsupported('indirect call')
        recv_v, slot = f.x
        td = self.this_td(recv_v)
        if td is None:
            raise Unsupported('virtual call on untyped receiver')
        md = self.vslot_method(td, slot)
        if md is None:
            raise Unsupported('vtable slot %d of %s' % (slot, self.meta.typedefs[td].name))
        self.do_call(md, None)

    def vslot_method(self, td, slot):
        try:
            chain = [td] + [t for t in self.il.base_chain_tds(td) if t != td]
        except Exception:
            chain = [td]
        for t in chain:
            d = self.meta.typedefs[t]
            for mi in range(d.method_start, d.method_start + d.method_count):
                md = self.meta.methods[mi]
                if md.slot == slot:
                    return md
        return None

    def op_b(self, ins, ops):
        t = ops[0].imm
        if not self.inside(t):
            self.call_target(t, tail=True)
            self.tail = True

    def op_br(self, ins, ops):
        # `br xN` holding a vtable/interface method pointer is an indirect TAIL call
        # (`ldr x3,[klass,#slot]; br x3`), not a switch jump table.
        f = self.get(self.reg_of(ops[0]))
        if f is not None and f.kind in ('ifn', 'vidata', 'vfn'):
            if f.kind in ('ifn', 'vidata'):
                obj, itd, slot = f.x
                d = self.meta.typedefs[itd]
                md = None
                for mi in range(d.method_start, d.method_start + d.method_count):
                    if self.meta.methods[mi].slot == slot:
                        md = self.meta.methods[mi]
                        break
                if md is None:
                    raise Unsupported('interface slot %d of %s' % (slot, d.name))
            else:
                recv_v, slot = f.x
                td = self.this_td(recv_v)
                if td is None:
                    raise Unsupported('virtual tail call on untyped receiver')
                md = self.vslot_method(td, slot)
                if md is None:
                    raise Unsupported('vtable slot %d of %s' % (slot, self.meta.typedefs[td].name))
            self.do_call(md, None, tail=True)
            self.tail = True
            return
        raise Unsupported('jump table')

    def op_ret(self, ins, ops):
        rt = self.ty(self.m.return_type)
        if not self.ret_value:
            self.ret = ''
            return
        if self.is_struct(rt):
            lay = self.struct_layout(rt)
            if lay and lay['hfa']:
                n = lay['hfa'][0]
                comps = [self.st.get('v%d' % k) for k in range(n)]
                if any(c is None for c in comps):
                    raise Unsupported('struct return components')
                v, _, _ = self.struct_arg_from(rt, comps)
                self.ret = v.text
                return
            if lay and lay['size'] <= 16:
                v = self.st.get('x0')
                if v is not None and v.kind == 'expr' and v.ty is not None and self.tname(v.ty) == self.tname(rt):
                    self.ret = v.text
                    return
                if v is not None and v.kind == 'zero':
                    self.ret = 'default(%s)' % self.tname(rt)
                    return
            raise Unsupported('struct return')
        v = self.st.get('v0' if self.is_float(rt) else 'x0')
        if v is None:
            raise Unsupported('return of clobbered register')
        if v.kind == 'zero':
            self.ret = self.zero_for(rt)
        elif v.kind == 'expr':
            self.ret = self.coerce(v.text, v.ty, rt)
        elif v.kind == 'klass' and self.etype(rt) in (E_CLASS, E_OBJECT):
            self.ret = v.text
        else:
            raise Unsupported('return of %s' % v.kind)

    def op_brk(self, ins, ops):
        self.stmts.append('throw null;')
