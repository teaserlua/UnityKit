"""Just-enough C# structure: mask strings/comments, match braces, find the method around a line,
and swap a method body for a stub. Good enough for decompiler output; it is not a parser."""
import re

CONTROL = {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "fixed", "else",
           "do", "try", "finally", "checked", "unchecked", "unsafe", "return", "new", "await", "yield",
           "when", "throw", "case"}
TYPE_KW = re.compile(r"\b(class|struct|interface|record|enum|namespace|delegate)\b")
ACCESSOR_RE = re.compile(r"(?:^|[\s\]])(get|set|init|add|remove)$")
STUB = 'throw new System.NotImplementedException("RipKit stub: {why}");'


def mask(src):
    """Return a copy of src where strings, chars and comments are blanked (newlines kept),
    so brace/paren counting only sees code."""
    out = list(src)
    n = len(src)
    i = 0

    def blank(a, b):
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    def skip_string(i, verbatim, interp):
        """i points at the opening quote; returns index after the closing quote."""
        j = i + 1
        depth = 0
        while j < n:
            c = src[j]
            if depth == 0:
                if interp and c == "{":
                    if j + 1 < n and src[j + 1] == "{":
                        j += 2
                        continue
                    depth = 1
                    j += 1
                    continue
                if verbatim:
                    if c == '"':
                        if j + 1 < n and src[j + 1] == '"':
                            j += 2
                            continue
                        return j + 1
                else:
                    if c == "\\":
                        j += 2
                        continue
                    if c == '"' or c == "\n":
                        return j + 1
                j += 1
            else:  # inside an interpolation hole: code, but may contain nested strings
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                elif c == '"':
                    j = skip_string(j, False, False)
                    continue
                elif c in "$@" and j + 1 < n and src[j + 1] in '"$@':
                    k = j
                    v = it = False
                    while k < n and src[k] in "$@":
                        v |= src[k] == "@"
                        it |= src[k] == "$"
                        k += 1
                    if k < n and src[k] == '"':
                        j = skip_string(k, v, it)
                        continue
                j += 1
        return n

    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif src.startswith('"""', i):
            j = src.find('"""', i + 3)
            j = n if j < 0 else j + 3
            blank(i, j)
            i = j
        elif c == '"' or (c in "$@" and i + 1 < n and src[i + 1] in '"$@'):
            k = i
            v = it = False
            while k < n and src[k] in "$@":
                v |= src[k] == "@"
                it |= src[k] == "$"
                k += 1
            if k < n and src[k] == '"':
                j = skip_string(k, v, it)
                blank(i, j)
                i = j
            else:
                i += 1
        elif c == "'":
            # char literal: 'x', '\n', '\'', 'A'
            m = re.match(r"'(?:\\.[^']*|[^'\\\n])'", src[i:i + 10])
            if m:
                blank(i, i + m.end())
                i += m.end()
            else:
                i += 1
        else:
            i += 1
    return "".join(out)


def blocks(code):
    """Matching brace pairs [(open, close)] on masked code."""
    stack, pairs = [], []
    for i, c in enumerate(code):
        if c == "{":
            stack.append(i)
        elif c == "}" and stack:
            pairs.append((stack.pop(), i))
    pairs.sort()
    return pairs


def header_before(code, open_idx):
    j = open_idx - 1
    while j >= 0 and code[j] not in ";{}":
        j -= 1
    return code[j + 1:open_idx].strip(), j + 1


def _strip_parens(s):
    out, d = [], 0
    for c in s:
        if c == "(":
            d += 1
        elif c == ")":
            d -= 1
        elif d == 0:
            out.append(c)
    return "".join(out)


def is_method_header(h):
    if not h:
        return False
    h1 = re.sub(r"\[[^\]]*\]", " ", h).strip()   # drop attributes
    if not h1:
        return False
    if ACCESSOR_RE.search(h1):
        return True
    if not re.search(r"\)\s*(?:where\s[^{]*)?$", h1) and not re.search(r"\)\s*:\s*(base|this)\s*\(.*\)$", h1, re.S):
        return False
    first = re.match(r"[A-Za-z_]\w*", h1)
    if first and first.group(0) in CONTROL:
        return False
    if TYPE_KW.search(_strip_parens(h1)):
        return False
    outer = _strip_parens(h1)
    if "=" in outer.replace("=>", "") or re.search(r"\b(new|return)\b", outer):
        return False
    if "=>" in h1:
        return False
    return True


def method_block_at(src, pos, code=None, pairs=None):
    """Outermost method/accessor block that contains pos -> (open, close) or None."""
    code = code or mask(src)
    pairs = pairs or blocks(code)
    for o, c in pairs:  # sorted by open: outermost first
        if o < pos <= c:
            h, _ = header_before(code, o)
            if is_method_header(h):
                return o, c
    return None


_LINE_BREAK = re.compile("\r\n|[\n\r\u2028\u2029\x85]")


def line_to_pos(src, line, col=1):
    """1-based line/col -> offset, counting line breaks the way the C# compiler does
    (\r\n, \n, a lone \r, U+2028/2029/0085) so Unity's error lines land on the right text."""
    idx = 0
    n = max(0, line - 1)
    if n:
        for k, m in enumerate(_LINE_BREAK.finditer(src), 1):
            if k == n:
                idx = m.end()
                break
        else:
            return len(src)
    return min(len(src), idx + max(0, col - 1))


def stub_body(src, o, c, why="decompiled body did not compile"):
    """Replace the body between braces o..c with a throw. Returns new source."""
    ls = src.rfind("\n", 0, o) + 1
    indent = re.match(r"[ \t]*", src[ls:]).group(0)
    nl = "\r\n" if "\r\n" in src else "\n"
    hdr = header_before(mask(src), o)[0]
    if is_ctor_header(hdr):
        # a throwing (static) constructor makes the whole type unusable (TypeInitializationException) and
        # breaks every scene object of that class: never throw. Rebuild the obvious part instead:
        # parameters that match a field by name get assigned; structs start from `this = default`.
        lines = ["// RipKit: constructor body did not compile (" + why.replace("\n", " ")[:90] + ") - rebuilt from parameter names"]
        kind, fields = enclosing_type_fields(src, o)
        if kind == "struct" and not re.search(r"\bstatic\b", hdr):
            lines.append("this = default;")
        pm = re.search(r"\((.*)\)", re.sub(r"\[[^\]]*\]", " ", hdr), re.S)
        params = [re.split(r"\s+", p.split("=")[0].strip())[-1] for p in (pm.group(1).split(",") if pm and pm.group(1).strip() else [])]
        low = {re.sub(r"^_+", "", f).lower(): f for f in fields}
        for p in params:
            fld = low.get(re.sub(r"^_+", "", p).lower())
            if fld:
                lines.append(f"this.{fld} = {p};")
        body = nl + "".join(indent + "\t" + l + nl for l in lines) + indent
        return src[:o + 1] + body + src[c:]
    lines = benign_stub_lines(src, o, hdr, why)
    body = nl + "".join(indent + "\t" + l + nl for l in lines) + indent
    return src[:o + 1] + body + src[c:]


SINGLETON_AWAKE = ["if (Instance != null && Instance != this)", "{", "\tUnityEngine.Object.Destroy(this.gameObject);",
                   "\treturn;", "}", "Instance = this;"]


def benign_stub_lines(src, o, hdr, why):
    """A stub that does nothing instead of throwing. Throwing stubs abort the whole Unity callback (and every
    caller up the chain) once per frame; ports run far better with silent defaults. Marked `// RipKit stub:` so
    later Transplant runs still see it as a stub and can refill it."""
    h = re.sub(r"\[[^\]]*\]", " ", hdr or "").strip()
    # the parameter list is the LAST balanced (...) - return types may contain tuples: Dictionary<(int, int), X> Foo(...)
    before = h
    if h.endswith(")"):
        d = 0
        for i in range(len(h) - 1, -1, -1):
            if h[i] == ")":
                d += 1
            elif h[i] == "(":
                d -= 1
                if d == 0:
                    before = h[:i]
                    break
    else:
        before = h.split("(")[0]
    name = (re.findall(r"([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*$", before) or [""])[0]
    lines = ["// RipKit stub: " + why.replace("\n", " ")[:120]]
    plist = h[len(before):].strip()[1:-1] if h.endswith(")") else ""
    if plist.strip():
        for p in re.split(r",(?![^<>()]*[>)])", plist):
            if re.match(r"\s*out\s", p):
                lines.append(re.split(r"\s+", p.split("=")[0].strip())[-1] + " = default;")
    ret_part = re.sub(r"\b(?:public|private|protected|internal|static|virtual|override|sealed|new|extern|unsafe|async|partial|abstract)\b", " ", before).split()
    ret = " ".join(ret_part[:-1]) if len(ret_part) >= 2 else ""
    if name == "Awake" and re.search(r"\bInstance__BackingField\b|\bstatic\s+[\w<>]+\s+Instance\b", src):
        target = "Instance"
        for cand in ("Instance__BackingField", "_instance", "s_instance", "instance"):
            if re.search(r"\bstatic\s+[\w<>.]+\s+" + cand + r"\b", src):
                target = cand
                break
        lines += SINGLETON_AWAKE[:-1] + [f"{target} = this;"]
    elif re.match(r"(?:get|set|add|remove)$", h) or h in ("get", "set", "add", "remove"):
        if h == "get":
            lines.append("return default;")
    elif ret in ("", "void") or re.search(r"\basync\b", h):
        if re.search(r"\basync\b", h) and ret not in ("", "void"):
            lines.append("await System.Threading.Tasks.Task.CompletedTask;" if "Task" in ret and "UniTask" not in ret else "await Cysharp.Threading.Tasks.UniTask.CompletedTask;")
            if "<" in ret:
                lines.append("return default;")
    elif re.search(r"\bIEnumera(?:tor|ble)\b", ret):
        lines.append("yield break;")
    else:
        lines.append("return default;")
    return lines


_FIELD_DECL = re.compile(r"^\s*(?:\[[^\]]*\]\s*)*(?:(?:public|private|protected|internal|readonly|volatile|new)\s+)+(?!static\b|const\b)[\w<>\[\],.?() ]+?\s+([A-Za-z_]\w*)\s*(?:=[^;]*)?;", re.M)


def enclosing_type_fields(src, pos):
    """('class'|'struct'|None, [instance field names]) of the innermost type declaration around pos."""
    code = mask(src)
    best = None
    for o, c in blocks(code):
        if o < pos < c:
            h, _ = header_before(code, o)
            m = re.search(r"\b(class|struct|record)\s+[A-Za-z_]\w*", re.sub(r"\[[^\]]*\]", " ", h))
            if m and (best is None or o > best[0]):
                best = (o, c, m.group(1))
    if not best:
        return None, []
    o, c, kind = best
    # members at depth 1 inside the type body only
    depth, start, chunks = 0, o + 1, []
    for i in range(o + 1, c):
        ch = code[i]
        if ch == "{":
            if depth == 0:
                chunks.append(code[start:i])
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                start = i + 1
    chunks.append(code[start:c])
    flat = "".join(chunks)
    return kind, [n for n in _FIELD_DECL.findall(flat)]


_CTOR_HDR = re.compile(r"^(?:(?:public|private|protected|internal|static|unsafe|extern)\s+)*([A-Za-z_]\w*)\s*\([^)]*\)\s*(?::\s*(?:base|this)\s*\(.*\))?\s*$", re.S)


def is_ctor_header(h):
    """True for `public Foo(...)`, `static Foo()`, `Foo() : base()` - no return type before the name."""
    h = re.sub(r"\[[^\]]*\]", " ", h or "").strip()
    return bool(_CTOR_HDR.match(h))


def stub_expression_member(src, pos, code=None, why="decompiled body did not compile"):
    """For `X Foo() => expr;` members: replace `expr` with a throw. Returns new source or None.
    The `=>` must belong to the same member statement as pos (no ; { } between them)."""
    code = code or mask(src)
    start = max(code.rfind(";", 0, pos), code.rfind("{", 0, pos), code.rfind("}", 0, pos)) + 1
    arrow = code.find("=>", start, pos + 2)
    if arrow < 0:
        return None
    if any(ch in code[start:arrow] for ch in ";{}"):
        return None
    d = 0
    j = arrow + 2
    while j < len(code):
        ch = code[j]
        if ch in "([{":
            d += 1
        elif ch in ")]}":
            d -= 1
            if d < 0:
                return None
        elif ch == ";" and d == 0:
            break
        j += 1
    if j >= len(code) or j < pos - 1:
        return None
    stub = STUB.format(why=why.replace('"', "'"))[:-1]
    return src[:arrow + 2] + " " + stub + src[j:]


def stub_at_line(src, line, col=1, why="decompiled body did not compile"):
    """Stub whatever member holds this line. Returns (new_src, description) or (None, reason)."""
    code = mask(src)
    pos = line_to_pos(src, line, col)
    blk = method_block_at(src, pos, code)
    if blk:
        o, c = blk
        if ("RipKit stub:" in src[o:c] or STUB.split("(")[0] in src[o:c]) and src[o:c].count("\n") <= 9:
            return None, "already stubbed"
        h, hs = header_before(code, o)
        return stub_body(src, o, c, why), " ".join(src[hs:o].split())[:120]
    new = stub_expression_member(src, pos, code, why)
    if new:
        return new, "expression-bodied member"
    return None, "not inside a method (field initializer or type declaration)"


TYPE_DECL_RE = re.compile(r"\b(?:class|struct|interface|record)\s+([A-Za-z_]\w*)")


def norm_type_name(n):
    """Compiler-generated names come out as _003CFoo_003Ed__4 (AssetRipper) or _Foo_d__4 (il2csharp)."""
    n = n.replace("_003C", "_").replace("_003E", "_")
    return re.sub(r"_+", "_", n).strip("_").lower()


def method_bodies(src, qualified=False):
    """{key: (open, close, header)} for methods/accessors at member level. key = name/paramcount.
    qualified=True prefixes the key with the enclosing type chain (Outer.Nested::), so methods of
    different nested types (every iterator has its own MoveNext/Dispose) can't be confused."""
    code = mask(src)
    pairs = blocks(code)
    type_of = {}
    if qualified:
        for o, c in pairs:
            h, _ = header_before(code, o)
            m = TYPE_DECL_RE.search(re.sub(r"\[[^\]]*\]", " ", h))
            if m:
                type_of[(o, c)] = norm_type_name(m.group(1))
    out = {}
    taken = []
    for o, c in pairs:
        if any(a < o and c < b for a, b in taken):
            continue  # nested inside a method we already have
        h, hs = header_before(code, o)
        if not is_method_header(h):
            continue
        h1 = re.sub(r"\[[^\]]*\]", " ", h).strip()
        acc = ACCESSOR_RE.search(h1)
        if acc:
            # property accessor: name comes from the property header above
            po = max(k for k, kc in pairs if k < o < kc) if any(k < o < kc for k, kc in pairs) else None
            pname = "?"
            if po is not None:
                ph, _ = header_before(code, po)
                m = re.search(r"([A-Za-z_]\w*)\s*$", re.sub(r"\[[^\]]*\]", " ", ph).strip())
                pname = m.group(1) if m else "this[]"
            key = f"{pname}.{acc.group(1)}"
        else:
            m = re.search(r"([A-Za-z_]\w*)\s*(<[^()]*>)?\s*\(", h1)
            if not m:
                continue
            name = m.group(1)
            ps = h1[m.end():]
            d, cnt, seen = 1, 0, False
            for ch in ps:
                if ch in "(<[":
                    d += 1
                elif ch in ")>]":
                    d -= 1
                    if d == 0:
                        break
                elif ch == "," and d == 1:
                    cnt += 1
                if not ch.isspace() and d >= 1:
                    seen = True
            nparams = cnt + 1 if seen and ps.split(")")[0].strip() else 0
            key = f"{name}/{nparams}"
        if qualified:
            chain = [type_of[p] for p in sorted(type_of) if p[0] < o and o < p[1]]
            if re.search(r"\bstatic\b", h1) and not acc:
                key = "static " + key      # static ctor vs instance ctor share name/0
            key = ".".join(chain) + "::" + key
        if key in out:
            key += f"#{len(out)}"
        out[key] = (o, c, h)
        taken.append((o, c))
    return out


STUB_BODY_RE = re.compile(
    r"^\s*(?:throw\s+null\s*;|throw\s+new\s+[\w.]*(?:NotImplementedException|AnalysisFailedException)\([^)]*\)\s*;|"
    r"return(?:\s+default(?:\([^)]*\))?|\s+null|\s+false|\s+0)?\s*;)?\s*$", re.S)


_SINGLETON_PLACEHOLDER = re.compile(r"^\s*if\s*\(\s*Instance\s*!=\s*null\s*&&\s*Instance\s*!=\s*this\s*\)\s*\{\s*UnityEngine\.Object\.Destroy\(\s*this\.gameObject\s*\)\s*;\s*return\s*;\s*\}\s*Instance\s*=\s*this\s*;\s*$", re.S)


def is_stub_body(body_text):
    m = mask(body_text)
    if STUB_BODY_RE.match(m):
        return True
    # placeholder bodies (a stub's out-param defaults, or the singleton-only Awake placeholder) are stubs too
    m2 = re.sub(r"\b\w+\s*=\s*default\s*;", " ", m)
    return bool(STUB_BODY_RE.match(m2) or _SINGLETON_PLACEHOLDER.match(m2))
