import re, os, sys
from il2cpp.prelude import *  # noqa: F401,F403
from il2cpp.dec import Decompiler


_LIST_ADD = re.compile(
    r"^(?P<ind>[ \t]*)(?P<x>[\w.\[\]()]+)\._version (?:\+= 1|= (?P=x)\._version \+ 1);\n"
    r"(?P=ind)if \((?P=x)\._size >= (?P=x)\._items\.Length\)\n"
    r"(?P=ind)\{\n(?P<slow>(?:(?P=ind)[ \t]+(?:/\*[^\n]*\*/|\w+ = [^;\n]+;|(?P=x)\.AddWithResize\([^;\n]*\);)\n)*)"
    r"(?P=ind)\}\n"
    r"(?P=ind)else\n"
    r"(?P=ind)\{\n(?P<pre>(?:(?P=ind)[ \t]+\w+ = [^;\n]+;\n)*)"
    r"(?P=ind)[ \t]+(?P=x)\._size (?:\+= 1|= (?P=x)\._size \+ 1);\n"
    r"(?P=ind)[ \t]+(?P=x)\._items\[[^\n]*\] = (?P<v>[^;\n]+);\n"
    r"(?P<post>(?:(?P=ind)[ \t]+\w+ = [^;\n]+;\n)*)"
    r"(?P=ind)\}\n", re.M)


_LIST_CLEAR = re.compile(
    r"^(?P<ind>[ \t]*)(?P<x>[\w.\[\]()]+)\._size = 0;\n"
    r"(?P=ind)(?P=x)\._version (?:\+= 1|= (?P=x)\._version \+ 1);\n"
    r"(?P<mid>(?:(?P=ind)\w+ = [^;\n]+;\n)*)"
    r"(?:(?P=ind)if \((?P=x)\._size >= 1\)\n(?P=ind)\{\n"
    r"(?:(?P=ind)[ \t]+(?:(?:System\.)?Array\.Clear\([^;\n]*\._items, [^;\n]*\);|\w+ = [^;\n]+;)\n)*"
    r"(?P=ind)\}\n)?", re.M)


_LV = r"[\w.\[\]()]+"


def _a64_list_add2(text):
    """the value-type / unchecked shapes of an inlined List<T>.Add (see _a64_list_add)"""
    # aliases of the backing array: num8 = X._items;
    alias = dict((m.group(1), m.group(2)) for m in re.finditer(r"^\s*(\w+) = (" + _LV + r")\._items;$", text, re.M))
    def items_of(v):
        v = v.strip()
        if v.endswith("._items"):
            return v[:-7]
        return alias.get(v)
    # 1. `X._size += 1; <items>[..] = V;` -> X.Add(V)
    rx = re.compile(r"^(?P<ind>[ \t]*)(?P<x>" + _LV + r")\._size (?:\+= 1|= (?P=x)\._size \+ 1);\n"
                    r"(?P=ind)(?P<arr>" + _LV + r")\[[^\n]*\] = (?P<v>[^;\n]+);\n", re.M)
    def r1(m):
        owner = items_of(m.group("arr"))
        if owner is None:
            return m.group(0)
        return "%s%s.Add(%s);\n" % (m.group("ind"), m.group("x"), m.group("v"))
    text = rx.sub(r1, text)
    # 2. version bumps are bookkeeping only
    text = re.sub(r"^[ \t]*" + _LV + r"\._version (?:\+= 1|= [^;\n]*\._version \+ 1);\n", "", text, flags=re.M)
    # 3. capacity check whose fast path is now X.Add(V): the slow path (AddWithResize) does the same
    rx3 = re.compile(r"^(?P<ind>[ \t]*)if \((?P<x>" + _LV + r")\._size >= (?P<arr>" + _LV + r")\.Length\)\n"
                     r"(?P=ind)\{\n(?:(?P=ind)[ \t]+[^{}\n]*\n)*(?P=ind)\}\n"
                     r"(?P=ind)else\n(?P=ind)\{\n(?P<body>(?:(?P=ind)[ \t]+[^{}\n]*\n)*)(?P=ind)\}\n", re.M)
    def r3(m):
        body = [l.strip() for l in m.group("body").splitlines() if l.strip()]
        adds = [l for l in body if re.match(r"^" + re.escape(m.group("x")) + r"\.Add\(", l)]
        if len(adds) != 1 or items_of(m.group("arr")) is None:
            return m.group(0)
        rest = [l for l in body if l not in adds and not re.match(r"^\w+ = [\w.\[\]()]+\._items;$", l)]
        if any(not re.match(r"^\w+ = [^;]+;$", l) for l in rest):
            return m.group(0)
        return "".join(m.group("ind") + l + "\n" for l in adds + rest)
    text = rx3.sub(r3, text)
    # 4. array aliases nobody reads any more
    for a in list(alias):
        uses = re.findall(r"\b%s\b" % re.escape(a), text)
        defs = re.findall(r"^\s*%s = [\w.\[\]()]+\._items;$" % re.escape(a), text, re.M)
        if len(uses) == len(defs) + text.count("%s = default;" % a):
            text = re.sub(r"^[ \t]*%s = [\w.\[\]()]+\._items;\n" % re.escape(a), "", text, flags=re.M)
    return text


def _a64_block(out, i):
    """out[i] is `<ind>{`: -> (index of its matching `<ind>}`, inner lines) or None"""
    ind = re.match(r'^(\s*)\{\s*$', out[i]) if i < len(out) else None
    if not ind:
        return None
    ind = ind.group(1)
    for j in range(i + 1, len(out)):
        if out[j] == ind + '}':
            return j, out[i + 1:j]
    return None


def _a64_delegate_combine(out):
    """IL2CPP's `F += d` / `F -= d` on a delegate field:
    var t = Delegate.Combine(F, d); if (t == null) { F = null; } else { var c = t as D; F = c; ... }  ->  F += d;"""
    if 'Delegate.' not in '\n'.join(out):
        return out
    i = 0
    res = list(out)
    while i < len(res):
        m = re.match(r'^(\s*)var (tmp\d+) = (?:System\.)?Delegate\.(Combine|Remove)\((.+), (\w+)\);\s*$', res[i])
        if not m or i + 1 >= len(res):
            i += 1
            continue
        ind, t, op, fld, d = m.groups()
        mi = re.match(r'^' + re.escape(ind) + r'if \(' + t + r' (==|!=) null\)\s*$', res[i + 1])
        if not mi:
            i += 1
            continue
        b1 = _a64_block(res, i + 2)
        if not b1:
            i += 1
            continue
        end = b1[0]
        b2 = None
        if end + 2 < len(res) and res[end + 1] == ind + 'else':
            b2 = _a64_block(res, end + 2)
            if not b2:
                i += 1
                continue
            end = b2[0]
        nullb, nonb = (b1[1], b2[1] if b2 else []) if mi.group(1) == '==' else (b2[1] if b2 else [], b1[1])
        casts = set()
        target = None
        extras_non, extras_null = [], []
        ok = True
        k = 0
        nonb = [l.strip() for l in nonb]
        while k < len(nonb):
            l = nonb[k]
            mc = re.match(r'^var (tmp\d+) = ' + t + r' as [\w.<>, ]+;$', l)
            if mc:
                casts.add(mc.group(1))
                if k + 3 < len(nonb) and nonb[k + 1] == 'if (%s == null)' % mc.group(1) and nonb[k + 2] == '{' \
                        and nonb[k + 3] == 'throw null;':
                    k += 5      # castclass failure check
                    continue
                k += 1
                continue
            ma = re.match(r'^([\w.]+) = (tmp\d+);$', l)
            if ma and ma.group(2) in casts and target is None:
                target = ma.group(1)
                k += 1
                continue
            if re.match(r'^\w+ = [^;]+;$', l):
                extras_non.append(l)
                k += 1
                continue
            ok = False
            break
        for l in [x.strip() for x in nullb]:
            mz = re.match(r'^([\w.]+) = (null|default);$', l)
            if mz and (target is None or mz.group(1) == target) and not any(x.startswith(mz.group(1) + ' =') for x in extras_null):
                target = target or mz.group(1)
                if mz.group(1) == target:
                    continue
            if re.match(r'^\w+ = [^;]+;$', l):
                extras_null.append(l)
                continue
            ok = False
        if not ok or target is None or sorted(extras_non) != sorted(extras_null):
            i += 1
            continue
        tail = end + 1
        if target != fld:
            # result went through a register local: `F = numN;` right after
            if tail < len(res) and res[tail].strip() == '%s = %s;' % (fld, target):
                tail += 1
            else:
                i += 1
                continue
        new = [ind + '%s %s= %s;' % (fld, '+' if op == 'Combine' else '-', d)] + [ind + l for l in extras_non]
        res[i:tail] = new
        i += len(new)
    return res


def _a64_goto_return(out):
    """`L_x: return ...;` reached by gotos from outside its block (C# forbids jumping into a block):
    each goto becomes that return; the label goes when nothing jumps to it"""
    labels = {}
    for i, ln in enumerate(out[:-1]):
        m = re.match(r'^\s*(L_[0-9a-f]+):\s*$', ln)
        if m and re.match(r'^\s*return\b[^;]*;\s*$', out[i + 1]):
            labels[m.group(1)] = out[i + 1].strip()
    if not labels:
        return out
    res = []
    for ln in out:
        m = re.match(r'^(\s*)goto (L_[0-9a-f]+);\s*$', ln)
        if m and m.group(2) in labels:
            ln = m.group(1) + labels[m.group(2)]
        res.append(ln)
    left = set(re.findall(r'goto (L_[0-9a-f]+);', '\n'.join(res)))
    return [ln for ln in res if not (re.match(r'^\s*(L_[0-9a-f]+):\s*$', ln)
                                     and re.match(r'^\s*(L_[0-9a-f]+)', ln).group(1) in labels
                                     and re.match(r'^\s*(L_[0-9a-f]+)', ln).group(1) not in left)]


def _a64_list_add(out):
    """IL2CPP inlines List<T>.Add (_version++, capacity check, AddWithResize slow path): put the call back"""
    text = '\n'.join(out) + '\n'
    if '._version' not in text:
        return out
    def rep(m):
        ind = m.group('ind')
        extra = [l.strip() for l in (m.group('pre') + m.group('post')).splitlines() if l.strip()]
        return ind + '%s.Add(%s);\n' % (m.group('x'), m.group('v')) + ''.join(ind + l + '\n' for l in extra)
    new = _LIST_ADD.sub(rep, text)
    new = _LIST_CLEAR.sub(lambda m: m.group('ind') + m.group('x') + '.Clear();\n' + m.group('mid'), new)
    new = _a64_list_add2(new)
    return new[:-1].split('\n') if new != text else out


def Arm64Dec_bool_ternary(e):
    """the 0/1 results of a (nested) ternary assigned to a bool: false/true (conditions untouched)"""
    e = re.sub(r'(\? )([01])( :)', lambda m: m.group(1) + ('true' if m.group(2) == '1' else 'false') + m.group(3), e)
    e = re.sub(r'(: )([01])(?=\s*(?:\)|$))', lambda m: m.group(1) + ('true' if m.group(2) == '1' else 'false'), e)
    return e


class Arm64Decompiler(Decompiler):
    """ARM64 bodies: capstone CFG -> Arm64Sem symbolic execution per block ->
    the shared _structure/_final_text pipeline.

    Pass A runs the semantics once to find IL2CPP plumbing (metadata-init
    guards, class-init checks, null/bounds-check throw stubs); those branches
    are folded out of the CFG (skip / make unconditional). Pass B lifts the
    cleaned CFG for real. Registers written outside the entry block and read
    in another block become typed locals (numN / fnumN)."""

    def lift_method(self, m, td):
        from iced_x86 import FlowControl
        from il2cpp.arm64_sem import Arm64Sem
        self._var_types = {}
        L = self.L
        self.eh = None
        inss = L._decode_method(m)
        if not inss:
            return ['/* no code */']
        self.entry_ip = inss[0].ip
        self.last_ip = inss[-1].next_ip
        self._flat_insns = inss
        self._flat_ip_idx = {ins.ip: i for i, ins in enumerate(inss)}
        self._pad_bids = set()
        L._var_types = {}
        L._type_hints = {}
        sem = Arm64Sem(L, m, td)
        ip_idx = self._flat_ip_idx
        sem.inside = lambda va: va in ip_idx
        # calls that never return (throw helpers) end their block
        for ins in inss:
            if ins.kind == 'bl' and ins.target is not None and sem.is_noreturn(ins.target):
                ins.flow_control = FlowControl.INTERRUPT
        returns = self._returns_value(m) and m.name != '.ctor'
        # inline interface-method lookup: `ldrh wC,[klass,#count]; cbz C, SLOW; ldr xP,[klass,#offsets]` + a scan
        # loop. Always take the slow path (the resolver call with obj/interface/slot), which reads as one call.
        for k in range(len(inss) - 2):
            a0 = inss[k]
            try:
                if a0.mnemonic != 'ldrh' or a0.cs.operands[1].type != 3:
                    continue
                o0 = a0.cs.operands
                r0 = a0.cs.reg_name(o0[0].reg)[1:]
                for j in range(k + 1, min(k + 6, len(inss) - 1)):
                    a1 = inss[j]
                    if a1.mnemonic != 'cbz':
                        continue
                    if a1.cs.reg_name(a1.cs.operands[0].reg)[1:] != r0:
                        break
                    a2 = inss[j + 1]
                    o2 = a2.cs.operands
                    if a2.mnemonic == 'ldr' and o2[1].type == 3 and o2[1].mem.base == o0[1].mem.base \
                            and o2[1].mem.disp > 0x80:
                        a1.flow_control = FlowControl.UNCONDITIONAL_BRANCH
                    break
            except Exception:
                pass

        # inline class cast/isinst: depth compare (`ldrb [klass,#d]` x2, cmp, b.lo FAIL) then hierarchy slot compare
        # (`ldur [..,#-8]`, cmp, b.ne FAIL). Take the success path and give the object the target class.
        sem.cast_marks = {}
        for k in range(len(inss) - 10):
            try:
                a0, a1 = inss[k], inss[k + 1]
                if not (a0.mnemonic == 'ldrb' and a1.mnemonic == 'ldrb'):
                    continue
                m0, m1 = a0.cs.operands[1], a1.cs.operands[1]
                if m0.type != 3 or m1.type != 3 or m0.mem.disp != m1.mem.disp or m0.mem.disp < 0x100:
                    continue
                klass_reg = a0.cs.reg_name(m0.mem.base)
                tgt_reg = a1.cs.reg_name(m1.mem.base)
                if inss[k + 2].mnemonic != 'cmp' or inss[k + 3].mnemonic != 'b.lo':
                    continue
                j = k + 4
                end = None
                while j < min(k + 10, len(inss)):
                    if inss[j].mnemonic == 'b.ne' and inss[j - 1].mnemonic == 'cmp':
                        end = j
                        break
                    j += 1
                if end is None:
                    continue
                obj_reg = None
                for q in range(k - 1, max(k - 8, -1), -1):
                    o = inss[q].cs.operands
                    if inss[q].mnemonic == 'ldr' and len(o) == 2 and o[1].type == 3 and o[1].mem.disp == 0 \
                            and inss[q].cs.reg_name(o[0].reg) == klass_reg:
                        obj_reg = inss[q].cs.reg_name(o[1].mem.base)
                        break
                if obj_reg is None:
                    continue
                inss[k + 3].flow_control = FlowControl.NEXT
                inss[end].flow_control = FlowControl.NEXT
                sem.cast_marks[inss[end].ip] = (obj_reg, tgt_reg)
                for q in range(k, end):
                    sem.cast_marks[inss[q].ip] = None       # plumbing of the check itself
            except Exception:
                pass

        skip = set()
        plumb = {}
        for _pass in range(3):
            blocks, bmap = self._a64_blocks(inss, skip)
            if blocks is None:
                return ['/* empty */']
            sem.spills_prev = dict(sem.spills)
            sem.decls = {}
            sem.spills = {}
            sem.tmp_n = 0
            plumb_now = {}
            self._a64_run(sem, blocks, plumb_now, returns)
            changed = False
            for ip in plumb_now:
                if ip not in skip:
                    skip.add(ip)
                    changed = True
            # branches into pure throw stubs (null / bounds checks)
            for b in blocks:
                if not b.term or b.term[0] != 'jcc':
                    continue
                last = b.insns[-1]
                _, ti, fi = b.term
                if ti >= 0 and self._a64_throw_stub(blocks[ti]) and last.ip not in skip:
                    skip.add(last.ip)
                    changed = True
                elif fi >= 0 and self._a64_throw_stub(blocks[fi]) and ti >= 0 \
                        and not self._a64_throw_stub(blocks[ti]) and last.flow_control != FlowControl.UNCONDITIONAL_BRANCH:
                    last.flow_control = FlowControl.UNCONDITIONAL_BRANCH
                    changed = True
            if not changed and (_pass > 0 or not sem.spills):
                break
        if not any(b.stmts or b.cond is not None or b.ret is not None for b in blocks):
            return ['/* nothing */']
        out = self._final_text(self._structure(blocks, bmap, m))
        if returns and any(ln.strip() == 'return;' for ln in out):
            out = ['/* lift failed: bare return in a value-returning method (truncated body) */'] + out
        out = [re.sub(r'(\?\s*[^:;]*(?:!=|==|<=|>=|<|>|\btrue\b|\bfalse\b)[^:;]*:\s*)0(\s*;)', r'\1false\2', ln)
               if ' ? ' in ln else ln for ln in out]
        # locals the structurer named but no pass declared (joins resolved after the last decl sweep)
        for n in sorted(set(re.findall(r'\b((?:f?num|stk)\d+)\b', '\n'.join(out)))):
            if n not in sem.decls:
                sem.decls[n] = 'double' if n.startswith('f') else 'long'
        # locals whose own value said nothing about their type take the type they're used as
        numeric = {'long', 'int', 'short', 'byte', 'sbyte', 'ushort', 'uint', 'ulong', 'double', 'float', 'char',
                   'decimal', 'bool'}
        for n, t in list(sem.decls.items()):
            h = sem.local_hints.get(n)
            ht = sem.tname(h) if h is not None else None
            if ht and t in ('long', 'double', 'int'):
                if ht not in numeric:
                    # the register also carried integers (0/1 flags, counters): it is not one ref-typed variable
                    rx = re.compile(r'^\s*%s = (?:-?[1-9]\d*|.+ \? -?\d+ : -?\d+|.+ \? -?[1-9]\d* : .+|.+ \? .+ : -?[1-9]\d*'
                                    r'|[^?]*(?:==|!=|<=|>=| < | > )[^?]*);\s*$' % n)
                    if any(rx.match(ln) for ln in out):
                        continue
                sem.decls[n] = ht
        # a long-typed local only ever given one freshly constructed object: that object's type
        body = '\n'.join(out)
        news = dict(re.findall(r'\bvar (tmp\d+) = new ([\w.]+(?:<[^()]*>)?)\(', body))
        for n, t in list(sem.decls.items()):
            if t not in ('long', 'double'):
                continue
            srcs = set(re.findall(r'^\s*%s = ([^;]+);' % n, body, re.M))
            srcs.discard('default')
            if srcs and all(x in news for x in srcs) and len({news[x] for x in srcs}) == 1:
                sem.decls[n] = news[srcs.pop()]
        # a long-typed local that is returned takes the method's return type (unless it also held numbers)
        try:
            rtn = sem.tname(sem.ty(m.return_type))
        except Exception:
            rtn = None
        if rtn and rtn not in ('void', 'long', 'double'):
            for n, t in list(sem.decls.items()):
                if t not in ('long', 'double') or not re.search(r'^\s*return %s;' % n, body, re.M):
                    continue
                if rtn not in numeric:
                    rx = re.compile(r'^\s*%s = (?:-?[1-9]\d*|.+ \? -?\d+ : -?\d+|[^?]*(?:==|!=|<=|>=| < | > )[^?]*);\s*$' % n)
                    if any(rx.match(ln) for ln in out):
                        continue
                sem.decls[n] = rtn
        out = self._a64_fix_literals(out, sem)
        if os.environ.get('A64_DUMP'): print(repr(out), file=sys.stderr)
        out = _a64_list_add(out)
        out = _a64_goto_return(out)
        out = _a64_delegate_combine(out)
        used = set(re.findall(r'\b((?:f?num|stk)\d+)\b', '\n'.join(out)))
        decls = ['%s %s = default;' % (t, n) for n, t in sorted(sem.decls.items()) if n in used]
        return decls + out if decls else out

    @staticmethod
    def _a64_fix_literals(out, sem):
        """`numN = 0;` / `= 1;` against the local's final type: false/true for bool, null/default for the rest"""
        types = sem.decls
        rx = re.compile(r'^(\s*)((?:num|fnum|stk)\d+) = (-?\d+);\s*$')
        res = []
        for ln in out:
            m = rx.match(ln)
            if m and m.group(2) in types:
                t, v = types[m.group(2)], m.group(3)
                if t == 'bool':
                    ln = '%s%s = %s;' % (m.group(1), m.group(2), 'false' if v == '0' else 'true')
                elif t not in ('long', 'int', 'short', 'byte', 'sbyte', 'ushort', 'uint', 'ulong', 'double',
                               'float', 'char', 'decimal') and v == '0':
                    ln = '%s%s = default;' % (m.group(1), m.group(2))
            m2 = re.match(r'^(\s*)((?:num|fnum|stk)\d+) = (.+ \? .+);\s*$', ln)
            if m2 and types.get(m2.group(2)) == 'bool':
                ln = '%s%s = %s;' % (m2.group(1), m2.group(2), Arm64Dec_bool_ternary(m2.group(3)))
            res.append(ln)
        return res

    # ------------------------------------------------------------------
    def _a64_blocks(self, inss, skip):
        self.skip_ips = set(skip)
        kept, _over = self._trace_reachable(inss, self.entry_ip, self.last_ip)
        if not kept:
            return None, None
        blocks, bmap = self._make_blocks(kept, self.skip_ips)
        if not blocks:
            return None, None
        if len(blocks) > 3000:
            raise RuntimeError('cfg too large (%d blocks)' % len(blocks))
        self.rpo = self._rpo(blocks)
        self.phi_pre = {}
        return blocks, bmap

    @staticmethod
    def _a64_throw_stub(b):
        s = [x for x in b.stmts if x.strip()]
        return bool(s) and all(x == 'throw null;' for x in s) and bool(b.term) and b.term[0] in ('abort', 'stop')

    # ------------------------------------------------------------------
    def _a64_rw(self, sem, ins, returns):
        """registers read / written by one instruction (state keys)"""
        from il2cpp.arm64_sem import canon
        cs = ins.cs
        rd, wr = set(), set()
        try:
            r, w = cs.regs_access()
            rd = {canon(cs.reg_name(x)) for x in r}
            wr = {canon(cs.reg_name(x)) for x in w}
        except Exception:
            pass
        mn = ins.mnemonic
        if mn in ('bl', 'blr') or (mn == 'b' and ins.target is not None and not sem.inside(ins.target)):
            md = None
            if ins.target is not None:
                md, _ = sem.callee(ins.target)
            if md is not None:
                gi = 0 if md.flags & 0x10 else 1
                vi = 0
                for p in sem.meta.method_params(md):
                    t = sem.ty(p.type)
                    if sem.is_float(t) and not sem.byref(t):
                        vi += 1
                    else:
                        gi += 1
                rd |= {'x%d' % i for i in range(gi)} | {'v%d' % i for i in range(vi)}
            else:
                rd |= {'x0', 'x1', 'x2', 'x3'}
            clob = {'x%d' % i for i in range(19)} | {'v%d' % i for i in list(range(8)) + list(range(16, 32))}
            wr = (wr - clob) | ({'x0', 'v0'} & clob)
        if mn == 'ret' and returns:
            rd |= {'x0', 'v0'}
        # callee-saved restores in epilogues are not real writes
        if mn in ('ldp', 'ldr') and '[sp' in cs.op_str:
            wr = {x for x in wr if not ((x.startswith('x') and x[1:].isdigit() and int(x[1:]) >= 19)
                                        or (x.startswith('v') and x[1:].isdigit() and 8 <= int(x[1:]) <= 15))}
        wr.discard('sp')
        rd.discard('sp')
        return rd, wr

    def _a64_run(self, sem, blocks, plumb, returns):
        n = len(blocks)
        rws = [[self._a64_rw(sem, ins, returns) for ins in b.insns] for b in blocks]
        use, defs = [set() for _ in range(n)], [set() for _ in range(n)]
        for i, b in enumerate(blocks):
            for rd, wr in rws[i]:
                use[i] |= (rd - defs[i])
                defs[i] |= wr
        live_in = [set() for _ in range(n)]
        changed = True
        while changed:
            changed = False
            for i in reversed(range(n)):
                out = set()
                for s in blocks[i].succs:
                    out |= live_in[s]
                new = use[i] | (out - defs[i])
                if new != live_in[i]:
                    live_in[i] = new
                    changed = True
        entry = next((b.bid for b in blocks if b.is_entry), 0)
        written_late = set()
        for i in range(n):
            if i != entry:
                written_late |= defs[i]
        writers = {}
        for i in range(n):
            for r in defs[i]:
                writers.setdefault(r, set()).add(i)
        var_ty = getattr(sem, '_var_ty', {})
        entry_end = None
        order = [b.bid for b in blocks if b.bid == entry] + [bid for bid in self.rpo if bid != entry]
        seen = set(order)
        order += [b.bid for b in blocks if b.bid not in seen]
        pos = {bid: i for i, bid in enumerate(order)}
        # a block needs locals when control merges there (or arrives on a back edge)
        joins = {b.bid for b in blocks if b.bid != entry and (len(b.preds) > 1 or any(
            pos.get(p, 1 << 30) >= pos[b.bid] for p in b.preds))}
        var_regs = set()
        for j in joins:
            var_regs |= (live_in[j] & written_late)
        from il2cpp.arm64_sem import Val
        end_states = {}
        for bid in order:
            b = blocks[bid]
            if bid == entry:
                st = sem.entry_state()
            else:
                preds = [p for p in b.preds if p in end_states]
                if bid not in joins and preds:
                    st = dict(end_states[preds[0]])          # straight edge: everything carries
                else:
                    st = {}
                    if entry_end is not None:
                        for k, v in entry_end.items():
                            if k not in var_regs and k != 'flags':
                                st[k] = v
                    inert = ('plumb', 'klassof', 'klass', 'page', 'cellptr', 'statics', 'meta')
                    if preds:
                        full = len(preds) == len(b.preds)
                        first = end_states[preds[0]]
                        for k, v in first.items():
                            if k in st or k in var_regs or k == 'flags':
                                continue
                            if not full and v.kind not in inert:
                                continue
                            if all(k in end_states[p] and end_states[p][k].text == v.text
                                   and end_states[p][k].kind == v.kind for p in preds[1:]):
                                st[k] = v
                    for off, v in getattr(sem, 'spills_prev', {}).items():
                        if v.text.startswith('stk') and ('stk', off) not in st:
                            st[('stk', off)] = v
                    for r in live_in[bid]:
                        if r in var_regs:
                            # runtime plumbing every predecessor agrees on (a class's statics, a klass) is
                            # not a variable: carry it instead of inventing a typed local for it
                            if preds and len(preds) == len(b.preds):
                                v0 = end_states[preds[0]].get(r)
                                if v0 is not None and v0.kind in inert and all(
                                        end_states[p].get(r) is not None and end_states[p][r].kind == v0.kind
                                        and end_states[p][r].text == v0.text for p in preds[1:]):
                                    st[r] = v0
                                    continue
                            # written by one block only (a loop preheader loading a class cell): every path
                            # into here carries that block's value
                            w = writers.get(r, set())
                            if len(w) == 1:
                                wb = next(iter(w))
                                if wb in end_states and wb != bid:
                                    v0 = end_states[wb].get(r)
                                    if v0 is not None and v0.kind in inert:
                                        st[r] = v0
                                        continue
                            st[r] = Val(sem.var_name(r), var_ty.get(sem.var_name(r)))
            live_out = set()
            for s in b.succs:
                if s in joins:
                    live_out |= {r for r in live_in[s] if r in var_regs}
            sem.base_ctor = None
            sem.tail = False
            stmts = sem.run_block(b, st, live_out, plumb, returns)
            # record types of materialised locals for the next pass
            for r in live_out:
                v = st.get(r)
                if v is not None and v.ty is not None:
                    var_ty[sem.var_name(r)] = v.ty
            b.stmts = stmts
            b.cond = sem.cond if b.term and b.term[0] == 'jcc' else None
            b.ret = sem.ret if b.term and b.term[0] == 'ret' else None
            if b.term and b.term[0] == 'ret' and b.ret is None:
                b.ret = '' if not returns else None
                if returns:
                    b.stmts.append('/* lift failed: return value */')
            st['flags'] = Val('flags', kind='flags', x=sem.flags)
            end_states[bid] = dict(st)
            if bid == entry:
                entry_end = dict(st)
        sem._var_ty = var_ty
