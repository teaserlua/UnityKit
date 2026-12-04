"""Compile-error loop: read Unity's log, fix the error classes that have a mechanical fix, repeat.

Safe fixes (always on):
  CS0104  ambiguous reference          -> using alias (prefers UnityEngine.*)
  CS0507  wrong access on override     -> copy the base member's access
  CS0260  missing partial              -> add partial
  CS0122  inaccessible member/type     -> make the declaration public
  CS1729  base has no 0-arg ctor       -> add : base(...) to the stub constructor
  CS0136/CS0128 duplicate local name   -> rename the inner one
Aggressive (opt-in):
  CS0115  override with nothing to override -> drop `override`
  anything else inside a method        -> replace that method body with a NotImplementedException stub
                                          (logged to _unitykit/stubbed_methods.md so you can come back to it)
Missing types/namespaces (CS0246/CS0234) are reported grouped by name: they usually mean a package to install.
"""
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from . import build, csharp
from .context import StepError, read_text

ERR_RE = re.compile(r"^(?P<file>[^\r\n()]+?\.cs)\((?P<line>\d+),(?P<col>\d+)\):\s*error\s+(?P<code>CS\d{4}):\s*(?P<msg>.*?)\s*$", re.M)
ACCESS_RE = re.compile(r"\b((?:public|protected|internal|private)(?:\s+(?:protected|internal|private))?)\s+(?=(?:[\w<>\[\],.?]+\s+)*override\b)")


def bee_log_text(project):
    """Compiler output Unity's build system keeps in Library/Bee/tundra.log.json (works while the editor is open)."""
    import json
    f = Path(project) / "Library" / "Bee" / "tundra.log.json"
    if not f.exists():
        return ""
    out = []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        for k in ("stdout", "stderr"):
            if isinstance(o, dict) and o.get(k):
                out.append(o[k])
    return "\n".join(out)


def read_log(path):
    path = Path(path)
    if path.name == "tundra.log.json":
        return bee_log_text(path.parent.parent.parent)
    return path.read_text(encoding="utf-8", errors="replace")


def parse_log(text):
    text = text.replace("\\", "/")
    seen = set()
    out = []
    for m in ERR_RE.finditer(text):
        key = (m.group("file"), m.group("line"), m.group("col"), m.group("code"), m.group("msg"))
        if key in seen:
            continue
        seen.add(key)
        out.append({"file": m.group("file").strip(), "line": int(m.group("line")), "col": int(m.group("col")),
                    "code": m.group("code"), "msg": m.group("msg")})
    return out


_NAME_CACHE = {}


def _resolve(ctx, f):
    p = Path(f)
    if not p.is_absolute():
        p = ctx.project / f
    if p.exists():
        return p
    key = (str(ctx.project), Path(f).name)
    if key not in _NAME_CACHE:
        hits = list(ctx.assets.rglob(Path(f).name))
        _NAME_CACHE[key] = hits[0] if len(hits) == 1 else None
    return _NAME_CACHE[key]


def _line_span(src, line):
    s = csharp.line_to_pos(src, line)
    e = src.find("\n", s)
    return s, (len(src) if e < 0 else e)


class Fixer:
    def __init__(self, ctx, aggressive=False):
        self.ctx = ctx
        self.aggressive = aggressive
        self.cache = {}      # path -> text (edits batched per file, written once)
        self.dirty = set()
        self.log = []
        self.stubbed = []
        self.missing = Counter()
        self.unfixed = Counter()
        self.type_decl_index = None
        self.stub_ranges = defaultdict(list)
        self.pending_usings = defaultdict(set)

    def text(self, p):
        if p not in self.cache:
            self.cache[p] = read_text(p)[0]
        return self.cache[p]

    def set(self, p, t):
        if t != self.cache.get(p):
            self.cache[p] = t
            self.dirty.add(p)
            return True
        return False

    def flush(self):
        for p, lines in self.pending_usings.items():
            t = self.text(p)
            nl = "\r\n" if "\r\n" in t else "\n"
            add = nl.join(sorted(l for l in lines if l not in t))
            if add:
                usings = list(re.finditer(r"^[ \t]*using\s+[\w.]+\s*;[ \t]*\r?$", t, re.M))
                if usings:
                    k = usings[-1].end()
                    t = t[:k] + nl + add + t[k:]
                else:
                    t = add + nl + t
                self.set(p, t)
        self.pending_usings.clear()
        for p in sorted(self.dirty):
            self.ctx.write_text(p, self.cache[p], "compilefix")
        n = len(self.dirty)
        self.dirty.clear()
        self.cache.clear()
        return n

    # ------------------------------------------------------------- fixers
    def cs0104(self, p, e):
        m = re.search(r"'([\w]+)' is an ambiguous reference between '([\w.`<>]+)' and '([\w.`<>]+)'", e["msg"])
        if not m:
            return False
        name, a, b = m.groups()
        # UnityEngine wins for the everyday engine types; for anything else (GUID, Debug in a plugin, ...)
        # the third-party namespace is usually what the code is calling into (e.g. FMOD.GUID for FMOD APIs)
        engine = {"Debug", "Random", "Object", "Color", "Color32", "Vector2", "Vector3", "Vector4", "Quaternion",
                  "Mathf", "Time", "Application", "Input", "Camera", "Light", "Plane", "Ray", "Physics", "Screen",
                  "Cursor", "Gizmos", "Resources", "Transform", "GameObject", "Component", "Bounds", "Rect", "Matrix4x4"}
        ue = a if a.startswith("UnityEngine.") else b if b.startswith("UnityEngine.") else None
        other = b if ue == a else a
        if ue and name in engine:
            pick = ue
        elif ue and not other.startswith("System."):
            pick = other
        else:
            pick = ue or a
        if "<" in pick or "`" in pick:
            return False
        t = self.text(p)
        line = f"using {name} = {pick};"
        if line in t or line in self.pending_usings[p]:
            return True
        # inserted at flush time: adding a line now would shift the line numbers of the errors still queued
        self.pending_usings[p].add(line)
        return True

    def cs0507(self, p, e):
        m = re.search(r"when overriding '([\w ]+?)' inherited member", e["msg"])
        if not m:
            return False
        want = m.group(1).strip()
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        if "override" not in ln:
            return False
        ln2, n = ACCESS_RE.subn(want + " ", ln, count=1)
        if not n:
            ln2 = re.sub(r"\boverride\b", want + " override", ln, count=1)
        return self.set(p, t[:s] + ln2 + t[en:])

    def cs0260(self, p, e):
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        if re.search(r"\bpartial\b", ln):
            return False
        ln2 = re.sub(r"\b(class|struct|interface|record)\b", r"partial \1", ln, count=1)
        return self.set(p, t[:s] + ln2 + t[en:])

    def _build_type_index(self):
        idx = defaultdict(list)
        decl = re.compile(r"\b(?:class|struct|enum|interface|record|delegate\s+[\w<>\[\],.?]+)\s+([A-Za-z_]\w*)")
        for cs in (self.ctx.assets).rglob("*.cs"):
            idx[cs.stem].append(cs)
            try:
                for name in set(decl.findall(csharp.mask(read_text(cs)[0]))):
                    if name != cs.stem:
                        idx[name].append(cs)
            except Exception:
                pass
        self.type_decl_index = idx

    def cs0122(self, p, e):
        m = re.search(r"'([\w.<>,`]+?)(?:\([^']*\))?' is inaccessible due to its protection level", e["msg"])
        if not m:
            return False
        full = re.sub(r"<[^>]*>", "", m.group(1))
        parts = full.split(".")
        name = parts[-1]
        owner = parts[-2] if len(parts) > 1 else None
        if self.type_decl_index is None:
            self._build_type_index()
        cands = []
        for key in ([owner] if owner else []) + [name]:
            cands += self.type_decl_index.get(key, [])
        decl_type = re.compile(r"\b(?:private|internal|protected(?:\s+internal)?|private\s+protected)(\s+(?:sealed|static|abstract|readonly|unsafe|partial|new)\s+)*\s*(class|struct|enum|interface|delegate|record)\s+" + re.escape(name) + r"\b")
        decl_member = re.compile(r"(^[ \t]*(?:\[[^\]]*\]\s*)*)(?:private|internal|protected(?:\s+internal)?|private\s+protected)\b(?=[^;{=\n]*\b" + re.escape(name) + r"\s*[({;=<])", re.M)
        for c in cands:
            t = self.text(c)
            t2, n = decl_type.subn(lambda mm: "public" + (mm.group(1) or " ") + mm.group(2) + " " + name, t, count=1)
            if not n and owner:
                t2, n = decl_member.subn(lambda mm: mm.group(1) + "public", t, count=1)
            if n and self.set(c, t2):
                return True
        return self._try_near(self.cs0122_unity, p, e)

    def cs0136(self, p, e):
        m = re.search(r"named '(\w+)'", e["msg"])
        if not m:
            return False
        name = m.group(1)
        t = self.text(p)
        code = csharp.mask(t)
        pos = csharp.line_to_pos(t, e["line"], e["col"])
        inner = None
        for o, c in csharp.blocks(code):
            if o < pos <= c and (inner is None or o > inner[0]):
                inner = (o, c)
        if not inner:
            return False
        start = csharp.line_to_pos(t, e["line"])
        new = name + "_" + str(e["line"])
        rx = re.compile(r"(?<![\w.@])" + re.escape(name) + r"\b")
        segment_code = code[start:inner[1]]
        out = []
        last = 0
        seg = t[start:inner[1]]
        for mm in rx.finditer(segment_code):
            out.append(seg[last:mm.start()])
            out.append(new)
            last = mm.end()
        if not out:
            return False
        out.append(seg[last:])
        return self.set(p, t[:start] + "".join(out) + t[inner[1]:])

    # Base classes whose constructors all take arguments; what a stub constructor should pass (unambiguous casts).
    BASE_ARGS = {"AndroidJavaProxy": "(string)null", "AndroidJavaObject": "(string)null",
                 "AndroidJavaClass": "(string)null", "Exception": "", "Attribute": ""}

    def cs7036(self, p, e):
        """No argument for a required parameter of the BASE constructor, reported on a constructor header that
        has no initializer (its body wasn't recovered): add `: base(default(T1), ...)` from the message's
        signature, e.g. 'ActivityLazyCsvBase.ActivityLazyCsvBase(Life)'."""
        m = re.search(r"of '([\w.<>`]+)\.(\w+)\((.*)\)'\s*$", e["msg"])
        if not m:
            return False
        owner, name, plist = m.group(1), m.group(2), m.group(3)
        if owner.split(".")[-1].split("<")[0] != name:
            return False                     # not a constructor
        parts, depth, cur = [], 0, ""
        for ch in plist:
            if ch in "<([":
                depth += 1
            elif ch in ">)]":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(cur.strip())
                cur = ""
            else:
                cur += ch
        if cur.strip():
            parts.append(cur.strip())
        types = [re.sub(r"^(ref|out|in|params)\s+", "", x) for x in parts]
        t = self.text(p)
        for line in (e["line"], e["line"] - 1, e["line"] + 1):
            if line < 1:
                continue
            s, en = _line_span(t, line)
            ln = t[s:en].rstrip("\r")
            if re.search(r"\)\s*:\s*(base|this)\s*\(", ln) or not re.search(r"\w+\s*\([^;{}]*\)\s*$", ln):
                continue
            # pass the derived constructor's own parameter through when one has the same type
            own = {}
            pm = re.search(r"\(([^;{}]*)\)\s*$", ln)
            for decl in (pm.group(1).split(",") if pm and pm.group(1).strip() else []):
                bits = decl.strip().rsplit(None, 1)
                if len(bits) == 2:
                    own.setdefault(bits[0].strip(), bits[1].strip())
            args = ", ".join(own.get(ty, "default(%s)" % ty) for ty in types)
            return self.set(p, t[:s] + ln + " : base(" + args + ")" + t[s + len(ln):])
        return False

    def cs0171(self, p, e):
        """Field must be fully assigned before control leaves a struct constructor: start it with this = default;"""
        t = self.text(p)
        for line in (e["line"], e["line"] + 1, e["line"] - 1):
            if line < 1:
                continue
            s, en = _line_span(t, line)
            i = t.find("{", s)
            if i < 0 or i > en + 200:
                continue
            seg = t[s:i]
            if "(" not in seg or ";" in seg:
                continue
            if t[i + 1:i + 120].lstrip().startswith("this = default;"):
                return False
            return self.set(p, t[:i + 1] + " this = default; " + t[i + 1:])
        return False

    def cs0052(self, p, e):
        """Inconsistent accessibility: a member made public (CS0122 fix / --publicize) uses a nested type
        that is still private/internal -> make that type public too."""
        m = re.search(r"type '([\w.<>]+)' is less accessible", e["msg"])
        if not m:
            return False
        name = m.group(1).split("<")[0].split(".")[-1]
        t = self.text(p)
        rx = re.compile(r"^([ \t]*)((?:(?:private|internal|protected|public|sealed|static|abstract|partial|readonly|ref|unsafe)\s+)*)"
                        r"(enum|class|struct|interface|record|delegate\s+[\w<>\[\],. ]+?)\s+" + re.escape(name) + r"\b", re.M)
        mm = rx.search(t)
        if not mm:
            return False
        mods = re.sub(r"\b(private|internal|protected|public)\s+", "", mm.group(2))
        new = mm.group(1) + "public " + mods + mm.group(3) + " " + name
        return self.set(p, t[:mm.start()] + new + t[mm.start() + len(mm.group(0)):])

    def cs0546(self, p, e):
        """cannot override because 'X' does not have an overridable set accessor -> drop the setter"""
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        seg = t[s:min(len(t), en + 400)]
        mm = re.search(r"\{\s*get;\s*((?:private|protected|internal)\s+)?set;\s*\}", seg)
        if mm:
            a = s + mm.start()
            return self.set(p, t[:a] + "{ get; }" + t[a + len(mm.group(0)):])
        return False

    def cs0273(self, p, e):
        """accessor modifier must be more restrictive than the property -> drop the accessor modifier"""
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        seg = t[s:min(len(t), en + 400)]
        mm = re.search(r"\b(private|protected|internal)\s+(set|get|init);", seg)
        if mm:
            a = s + mm.start()
            return self.set(p, t[:a] + mm.group(2) + ";" + t[a + len(mm.group(0)):])
        return False

    def cs0723(self, p, e):
        """Cannot declare a variable of static type 'Random': the `using Random = UnityEngine.Random`
        alias (Debug/Random/Object ambiguity fix) hid a System.Random field/local."""
        m = re.search(r"static type '(\w+)'", e["msg"])
        if not m or m.group(1) != "Random":
            return False
        t = self.text(p)
        rx = re.compile(r"(?<![\w.])Random(?=\s+\w+\s*[;=,)]|\s+\w+\s*$)")
        for line in (e["line"], e["line"] - 1, e["line"] + 1):
            if line < 1:
                continue
            s, en = _line_span(t, line)
            ln = t[s:en]
            mm = rx.search(ln)
            if mm:
                return self.set(p, t[:s] + ln[:mm.start()] + "System.Random" + ln[mm.end():] + t[en:])
        return False

    # ---- fixers learned on BitLife (ARM64 port) ----
    UNITY_PRIVATE = {"m_Text": "text", "m_Padding": "padding", "m_fontAsset": "font", "m_fontSize": "fontSize",
                     "m_isRichText": "richText", "m_Interactable": "interactable", "m_CaretPosition": "caretPosition"}
    SYSTEM_TYPES = {"DateTime", "TimeSpan", "Guid", "Math", "Random", "Exception", "Action", "Func", "Type",
                    "Convert", "Array", "Tuple", "Enum", "EventArgs", "IDisposable", "Lazy", "Nullable"}

    @staticmethod
    def _split_top(s):
        parts, depth, cur = [], 0, ""
        for ch in s:
            if ch in "<([{":
                depth += 1
            elif ch in ">)]}":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append(cur.strip())
                cur = ""
            else:
                cur += ch
        if cur.strip():
            parts.append(cur.strip())
        return parts

    @staticmethod
    def _params_of_header(ln):
        """(start, end) of the parameter list of a method/ctor header line, balanced; end = index of ')'."""
        i = ln.find("(")
        if i < 0:
            return None
        d = 0
        for j in range(i, len(ln)):
            if ln[j] == "(":
                d += 1
            elif ln[j] == ")":
                d -= 1
                if d == 0:
                    return i, j
        return None

    def _own_params(self, plist):
        own = {}
        for decl in self._split_top(plist):
            decl = decl.split("=")[0].strip()
            decl = re.sub(r"^(ref|out|in|params|this)\s+", "", decl)
            bits = decl.rsplit(None, 1)
            if len(bits) == 2:
                own.setdefault(bits[0].strip(), bits[1].strip())
        return own

    def _header_add_base(self, p, line, choose):
        """Add ` : base(...)` to the constructor header near `line`; choose(own_params) -> args text or None."""
        t = self.text(p)
        for ln_no in (line, line - 1, line + 1):
            if ln_no < 1:
                continue
            s, en = _line_span(t, ln_no)
            ln = t[s:en].rstrip("\r")
            pr = self._params_of_header(ln)
            if not pr or ";" in ln or re.search(r"\)\s*:\s*(base|this)\s*\(", ln):
                continue
            if ln[pr[1] + 1:].strip():
                continue
            args = choose(self._own_params(ln[pr[0] + 1:pr[1]]))
            if args is None:
                return False
            return self.set(p, t[:s] + ln[:pr[1] + 1] + " : base(" + args + ")" + ln[pr[1] + 1:] + t[s + len(ln):])
        return False

    def _try_near(self, fn, p, e):
        """Unity's reported line and RipKit's line counting can differ by one: try the neighbours too."""
        for d in (0, -1, 1):
            if e["line"] + d >= 1 and fn(p, dict(e, line=e["line"] + d)):
                return True
        return False

    def cs1729(self, p, e):
        """'Base' does not contain a constructor that takes N arguments.
        On a header without initializer: find Base's constructors (same file or anywhere) and pass own params.
        On a header with `: base(...)` of the wrong arity: replace it the same way."""
        m = re.search(r"'([\w.]+)' does not contain a constructor that takes (\d+) arguments?", e["msg"])
        if not m:
            return False
        base = m.group(1).split(".")[-1]
        t = self.text(p)
        sigs = self._ctor_sigs(base, t)
        here = ""
        for d in (0, -1, 1):
            hs, he = _line_span(t, max(1, e["line"] + d))
            pr = self._params_of_header(t[hs:he])
            if pr and re.search(r"\b" + re.escape(base) + r"\s*\(", t[hs:he]):
                here = t[hs:he][pr[0] + 1:pr[1]]
                break
        sigs = [x for x in sigs if x != here] or sigs
        def choose(own):
            best = None
            for plist in sigs:
                types = [re.sub(r"^(ref|out|in|params)\s+", "", x.split("=")[0].strip()).rsplit(None, 1)[0]
                         for x in self._split_top(plist) if x.strip()]
                args = [own.get(ty) for ty in types]
                score = sum(a is not None for a in args) - 0.01 * len(types)
                text = ", ".join(a if a is not None else "default(%s)" % ty for a, ty in zip(args, types))
                if best is None or score > best[0]:
                    best = (score, text)
            if best is None:
                return self.BASE_ARGS.get(base, "default")
            return best[1]
        # wrong-arity initializer already present: drop it, then add the right one
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        mm = re.search(r"\)\s*:\s*base\s*\((?:[^()]|\([^()]*\))*\)", ln)
        if mm:
            self.set(p, t[:s] + ln[:mm.start() + 1] + ln[mm.end():] + t[en:])
        return self._header_add_base(p, e["line"], choose)

    def _ctor_sigs(self, cls, text_here):
        rx = re.compile(r"(?:public|protected|internal|private)\s+(?:protected\s+)?" + re.escape(cls) + r"\s*\(")
        out = []
        sources = [text_here]
        if self.type_decl_index is None:
            self._build_type_index()
        for c in self.type_decl_index.get(cls, [])[:3]:
            try:
                sources.append(self.text(c))
            except Exception:
                pass
        for src in sources:
            for mm in rx.finditer(src):
                pr = self._params_of_header(src[mm.start():mm.start() + 600])
                if pr:
                    seg = src[mm.start() + pr[0] + 1: mm.start() + pr[1]]
                    if seg not in out:
                        out.append(seg)
            if out:
                break
        return out

    def cs0121(self, p, e):
        """Ambiguous call. Constructor header `: base(default)` -> pass own params matching a candidate;
        generic method call -> cast the arguments to the first candidate's parameter types."""
        cands = re.findall(r"'([\w.<>`]+)\(([^']*)\)'", e["msg"])
        if not cands:
            return False
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        if re.search(r":\s*base\s*\(", ln):
            for owner, plist in cands:
                types = self._split_top(plist)
                def choose(own, types=types):
                    if all(ty in own for ty in types):
                        return ", ".join(own[ty] for ty in types)
                    return None
                mm = re.search(r"\s*:\s*base\s*\((?:[^()]|\([^()]*\))*\)", ln)
                stripped = ln[:mm.start()] + ln[mm.end():]
                t2 = t[:s] + stripped + t[en:]
                own = self._own_params((self._params_of_header(stripped) and
                                        stripped[self._params_of_header(stripped)[0] + 1:self._params_of_header(stripped)[1]]) or "")
                if choose(own) is not None:
                    self.set(p, t2)
                    return self._header_add_base(p, e["line"], choose)
            types = self._split_top(cands[0][1])
            mm = re.search(r"\s*:\s*base\s*\((?:[^()]|\([^()]*\))*\)", ln)
            self.set(p, t[:s] + ln[:mm.start()] + ln[mm.end():] + t[en:])
            return self._header_add_base(p, e["line"], lambda own: ", ".join(own.get(ty, "default(%s)" % ty) for ty in types))
        # generic call: Name<Targs>(args)
        owner, plist = cands[0]
        mname = owner.split("<")[0].split(".")[-1]
        gpar = re.search(r"<([^<>]*)>$", owner.split("(")[0])
        col = max(0, e["col"] - 1)
        mm = re.compile(re.escape(mname) + r"\s*(<[^()]*>)?\s*\(").search(ln, max(0, col - 2))
        if not mm:
            return False
        targs = self._split_top(mm.group(1)[1:-1]) if mm.group(1) else []
        gnames = self._split_top(gpar.group(1)) if gpar else []
        ptypes = self._split_top(plist)
        sub = dict(zip(gnames, targs))
        ptypes = [re.sub(r"\b(" + "|".join(map(re.escape, sub)) + r")\b", lambda a: sub[a.group(1)], pt) if sub else pt
                  for pt in ptypes]
        a0 = mm.end()
        d, j = 1, a0
        while j < len(ln) and d:
            d += ln[j] == "("
            d -= ln[j] == ")"
            j += 1
        args = self._split_top(ln[a0:j - 1])
        if len(args) != len(ptypes) or any(g in " ".join(ptypes).split() for g in gnames if g not in sub):
            return False
        newargs = ", ".join("(%s)(%s)" % (pt, a) for pt, a in zip(ptypes, args))
        return self.set(p, t[:s] + ln[:a0] + newargs + ln[j - 1:] + t[en:])

    def cs0030(self, p, e):
        """`(T)typeof(X).TypeHandle` is a static-array initializer Cpp2IL couldn't read: use an empty value."""
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        def empty(mm):
            ty = mm.group(1)
            arr = re.match(r"^(.*)\[\]$", ty)
            if arr:
                return "new %s[0]" % arr.group(1)
            src = mm.group(2)
            sarr = re.match(r"^(.*)\[\]$", src)
            if sarr:
                return "(%s)new %s[0]" % (ty, sarr.group(1))
            return "default(%s)" % ty
        ln2 = re.sub(r"\(([\w.<>\[\], ]+)\)typeof\(([\w.<>\[\], ]+)\)\.TypeHandle", empty, ln)
        ln2 = re.sub(r"\((?:byte|int|long|short)\)\((?:byte|int|long|short)\)typeof\([^)]*\)\.TypeHandle", "0", ln2)
        ln2 = re.sub(r"\((?:byte|int|long|short)\)typeof\([^)]*\)\.TypeHandle", "0", ln2)
        if ln2 == ln:
            return False
        return self.set(p, t[:s] + ln2 + t[en:])

    NS_OF = {"IList": "System.Collections.Generic", "List": "System.Collections.Generic",
             "Dictionary": "System.Collections.Generic", "IEnumerable": "System.Collections.Generic",
             "HashSet": "System.Collections.Generic", "IReadOnlyList": "System.Collections.Generic",
             "KeyValuePair": "System.Collections.Generic", "ICollection": "System.Collections.Generic",
             "IDictionary": "System.Collections.Generic", "ArrayList": "System.Collections",
             "Hashtable": "System.Collections", "IEnumerator": "System.Collections"}

    def cs0246(self, p, e):
        """Missing type: core System type -> `using System;`; a collection -> its namespace;
        a stray generic parameter in a call `Name<T>(...)` -> let C# infer it."""
        m = re.search(r"name '(\w+)(<[,]*>)?' could not be found", e["msg"])
        if not m:
            return False
        name, generic = m.group(1), m.group(2)
        t = self.text(p)
        ns = "System" if name in self.SYSTEM_TYPES else self.NS_OF.get(name)
        if ns:
            if re.search(r"^\s*using\s+" + re.escape(ns) + r"\s*;", t, re.M):
                return False
            return self.set(p, "using %s;\n" % ns + t)
        if not generic and re.match(r"^T\w*$", name):
            s, en = _line_span(t, e["line"])
            ln = t[s:en]
            ln2 = re.sub(r"(\w)<" + re.escape(name) + r">\s*\(", r"\1(", ln)
            if ln2 != ln:
                return self.set(p, t[:s] + ln2 + t[en:])
        return False

    def cs0029(self, p, e):
        """Cannot implicitly convert 'int' to 'bool': 0/1 literals on that line become false/true."""
        if "'int' to 'bool'" not in e["msg"]:
            return False
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        ln2 = re.sub(r"([?:=]\s*|return\s+)0(\s*[;:)])", r"\1false\2", ln)
        ln2 = re.sub(r"([?:=]\s*|return\s+)1(\s*[;:)])", r"\1true\2", ln2)
        if ln2 == ln:
            return False
        return self.set(p, t[:s] + ln2 + t[en:])

    def cs0126(self, p, e):
        """`return;` in a method that returns a value: the recovered body was cut short -> stub it."""
        return self.stub(p, e) if self.aggressive else False

    def cs0266(self, p, e):
        """Cannot implicitly convert 'A' to 'B' (explicit conversion exists): cast the expression the
        compiler points at (Unity's column); fall back to the whole right-hand side."""
        m = re.search(r"convert type '([^']+)' to '([^']+)'", e["msg"])
        if not m:
            return False
        dst = m.group(2)
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        c = max(0, e["col"] - 1)
        if c < len(ln) and re.match(r"[\w(]", ln[c]) and not ln[c:].startswith("(%s)" % dst):
            j, d = c, 0
            while j < len(ln):
                ch = ln[j]
                if ch in "([":
                    d += 1
                elif ch in ")]":
                    if d == 0:
                        break
                    d -= 1
                elif d == 0 and not (ch.isalnum() or ch in "_."):
                    break
                j += 1
            expr = ln[c:j]
            if expr and not ln[:c].rstrip().endswith("(" + dst + ")"):
                return self.set(p, t[:s] + ln[:c] + "(%s)%s" % (dst, expr) + ln[j:] + t[en:])
        mm = re.match(r"^(\s*(?:return\s+|[\w.\[\]]+\s*[-+*/|&]?=\s*))([^;]+);(\s*)$", ln.rstrip("\r"))
        if not mm:
            return False
        rhs = mm.group(2)
        while rhs.startswith("(%s)" % dst):          # an earlier, too-narrow cast of ours
            rhs = rhs[len(dst) + 2:]
        if mm.group(2).startswith("(%s)(" % dst) and mm.group(2).endswith(")") and rhs != mm.group(2)[len(dst) + 2:]:
            return False
        return self.set(p, t[:s] + mm.group(1) + "(%s)(%s);" % (dst, rhs) + ln[len(mm.group(0)):] + t[en:])

    def cs0122_unity(self, p, e):
        """Private Unity member (package code we can't publicize) -> its public property."""
        m = re.search(r"'[\w.<>]*\.(m_\w+)' is inaccessible", e["msg"])
        if not m:
            return False
        priv = m.group(1)
        pub = self.UNITY_PRIVATE.get(priv) or (priv[2].lower() + priv[3:])
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        ln2 = re.sub(r"\." + re.escape(priv) + r"\b", "." + pub, ln)
        if ln2 == ln:
            return False
        return self.set(p, t[:s] + ln2 + t[en:])

    def cs0843(self, p, e):
        """struct constructor that doesn't assign every auto-property: chain `: this()` (zero-init first)"""
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        if ": this(" in ln or ": base(" in ln:
            return False
        m = re.search(r"\)\s*$", ln.rstrip("\r\n"))
        if not m:
            return False
        body = ln.rstrip("\r\n")
        tail = ln[len(body):]
        return self.set(p, t[:s] + body + " : this()" + tail + t[en:])

    def cs1061(self, p, e):
        """'Slider' does not contain 'm_MaxValue': IL2CPP inlined a property getter down to its private
        backing field (Unity package types we can't publicize) -> the public property."""
        m = re.search(r"does not contain a definition for '(m_\w+)'", e["msg"])
        if not m:
            return False
        priv = m.group(1)
        pub = self.UNITY_PRIVATE.get(priv) or (priv[2].lower() + priv[3:])
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        ln2 = re.sub(r"\." + re.escape(priv) + r"\b", "." + pub, ln)
        if ln2 == ln:
            return False
        return self.set(p, t[:s] + ln2 + t[en:])

    def cs0115(self, p, e):
        if not self.aggressive:
            return False
        t = self.text(p)
        s, en = _line_span(t, e["line"])
        ln = t[s:en]
        ln2 = re.sub(r"\boverride\s+", "", ln, count=1)
        return self.set(p, t[:s] + ln2 + t[en:])

    def stub(self, p, e):
        t = self.text(p)
        code = csharp.mask(t)
        blk = csharp.method_block_at(t, csharp.line_to_pos(t, e["line"], e["col"]), code)
        new, what = csharp.stub_at_line(t, e["line"], e["col"], f"{e['code']} {e['msg'][:70]}")
        if new is None:
            return False
        if blk:
            self.stub_ranges[p].append((t.count("\n", 0, blk[0]) + 1, t.count("\n", 0, blk[1]) + 1))
        self.stubbed.append(f"- `{self.ctx.rel(p)}:{e['line']}` {e['code']}: {e['msg'][:160]}  \n  stubbed: `{what}`")
        return self.set(p, new)

    def apply(self, errors):
        handlers = {"CS0104": self.cs0104, "CS0507": self.cs0507, "CS0260": self.cs0260, "CS0122": self.cs0122, "CS1061": lambda p, e: self._try_near(self.cs1061, p, e), "CS0843": self.cs0843,
                    "CS0136": self.cs0136, "CS0128": self.cs0136, "CS0115": self.cs0115, "CS1729": self.cs1729, "CS0723": self.cs0723, "CS0052": self.cs0052, "CS0171": self.cs0171, "CS7036": self.cs7036, "CS0121": lambda p, e: self._try_near(self.cs0121, p, e), "CS0266": lambda p, e: self._try_near(self.cs0266, p, e), "CS0030": lambda p, e: self._try_near(self.cs0030, p, e), "CS0246": self.cs0246, "CS0029": lambda p, e: self._try_near(self.cs0029, p, e), "CS0126": self.cs0126, "CS0546": lambda p, e: self._try_near(self.cs0546, p, e), "CS0273": lambda p, e: self._try_near(self.cs0273, p, e)}
        fixed = Counter()
        # one fix per file+line per pass; bottom-up so line numbers above stay valid
        errors = sorted(errors, key=lambda e: (e["file"], -e["line"]))
        done_lines = set()
        stubbed_files_lines = set()
        for e in errors:
            self.ctx.check_cancel()
            if e["code"] in ("CS0246", "CS0234", "CS0400"):
                m = re.search(r"'([\w.]+)'", e["msg"])
                self.missing[m.group(1) if m else e["msg"][:60]] += 1
            p = _resolve(self.ctx, e["file"])
            if not p:
                continue
            if "PackageCache" in str(p) or "/Packages/" in str(p).replace("\\", "/"):
                self.unfixed[e["code"]] += 1
                continue
            key = (p, e["line"])
            if key in done_lines or any(a <= e["line"] <= b for a, b in self.stub_ranges.get(p, ())):
                continue
            h = handlers.get(e["code"])
            ok = False
            try:
                ok = bool(h and h(p, e))
            except Exception as ex:
                self.ctx.warn(f"{e['code']} fixer failed on {p.name}:{e['line']}: {ex}")
            # aggressive: a body error no fixer could repair stubs its method (a fixer that gave up included);
            # declaration-level errors are left alone, a stub can't fix them
            if not ok and self.aggressive and e["code"] not in ("CS0246", "CS0234", "CS0400", "CS0507", "CS0260",
                                                                 "CS0115", "CS0052", "CS0723", "CS0546", "CS0273",
                                                                 "CS0104", "CS0136", "CS0128"):
                if key not in stubbed_files_lines:
                    ok = self.stub(p, e)
                    stubbed_files_lines.add(key)
                    if ok:
                        e = dict(e, code="stub")
            if ok:
                fixed[e["code"]] += 1
                done_lines.add(key)
            else:
                self.unfixed[e["code"]] += 1
        files = self.flush()
        self.stub_ranges.clear()
        return fixed, files


def report(ctx, fixer, errors_left):
    lines = ["# Compile fix report", ""]
    if fixer.missing:
        lines.append("## Missing types / namespaces (usually a package to install, or a stripped DLL)")
        for k, v in fixer.missing.most_common(60):
            lines.append(f"- `{k}` x{v}")
        lines.append("")
    if fixer.stubbed:
        lines.append(f"## Stubbed methods ({len(fixer.stubbed)}) - these throw NotImplementedException now")
        lines += fixer.stubbed
        lines.append("")
    if errors_left:
        lines.append(f"## Errors still left ({len(errors_left)})")
        for e in errors_left[:400]:
            lines.append(f"- `{e['file']}:{e['line']}` {e['code']} {e['msg']}")
    p = ctx.note("compile_report.md", "\n".join(lines))
    if fixer.stubbed:
        old = (ctx.notes / "stubbed_methods.md")
        prev = old.read_text(encoding="utf-8") if old.exists() else "# Methods RipKit stubbed\n\n"
        ctx.note("stubbed_methods.md", prev + "\n".join(fixer.stubbed) + "\n")
    return p


def fix_from_log(ctx, log_path, aggressive=False):
    """One pass over an existing Editor.log (no Unity run)."""
    ctx.require_project()
    log_path = Path(log_path)
    errs = parse_log(read_log(log_path)) if log_path.exists() else []
    if not errs:
        bee = ctx.project / "Library" / "Bee" / "tundra.log.json"
        if bee.exists():
            ctx.log(f"  No errors in {log_path.name if log_path.exists() else 'the given log'} - using Unity's build log (Library/Bee)")
            log_path = bee
            errs = parse_log(bee_log_text(ctx.project))
        elif not log_path.exists():
            raise StepError(f"Log not found: {log_path}")
    ctx.log(f"  {len(errs)} compile error(s) in {log_path.name}")
    by = Counter(e["code"] for e in errs)
    ctx.log("  " + ", ".join(f"{k} x{v}" for k, v in by.most_common(12)))
    f = Fixer(ctx, aggressive)
    fixed, files = f.apply(errs)
    ctx.ok(f"fixed {sum(fixed.values())} error(s) in {files} file(s): " + ", ".join(f"{k} x{v}" for k, v in fixed.items()))
    p = report(ctx, f, [])
    ctx.log(f"  Report: {p}")
    return fixed


def default_editor_log():
    la = os.environ.get("LOCALAPPDATA")
    if la:
        return Path(la) / "Unity" / "Editor" / "Editor.log"
    return Path.home() / ".config" / "unity3d" / "Editor.log"


def remember_failed_shaders(ctx, text):
    names = set(re.findall(r"Shader error in '([^']+)'", text))
    if not names:
        return
    f = ctx.notes / "failed_shaders.txt"
    old = set(f.read_text(encoding="utf-8").split("\n")) if f.exists() else set()
    ctx.note("failed_shaders.txt", "\n".join(sorted((old | names) - {""})))
    ctx.warn(f"{len(names)} shader(s) failed to compile: {', '.join(sorted(names)[:6])}{' ...' if len(names) > 6 else ''}")


def compile_loop(ctx, max_passes=16, aggressive=False):
    """Compile in Unity -> fix -> repeat until clean, stuck, or out of passes."""
    ctx.require_project()
    prev = None
    errs = []
    fixer = Fixer(ctx, aggressive)
    for n in range(1, max_passes + 1):
        ctx.log(f"  ── compile pass {n} ──")
        code, log = build.compile_project(ctx)
        if ctx.dry_run:
            return
        text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        errs = parse_log(text)
        remember_failed_shaders(ctx, text)
        if "another Unity instance is running" in text:
            raise StepError("Another Unity instance has this project open - close it (or work on a copy)")
        compiled = re.search(r"script compilation time|Tundra build (success|failed)|Scripts have compiler errors|"
                             r"CompileScripts|Reloading assemblies", text)
        if code != 0 and not errs and not compiled:
            # batch Unity quit before compiling anything: almost always the editor has the project open
            if (ctx.project / "Temp" / "__Backupscenes").exists():
                raise StepError("Unity quit without compiling - the project is open in the Unity editor. "
                                "Close the editor (or check its Console), then run the compile loop again")
            raise StepError(f"Unity quit (exit {code}) without compiling anything - see {log}")
        ctx.log(f"  {len(errs)} error(s)")
        if not errs:
            ctx.ok("Zero compile errors")
            break
        by = Counter(e["code"] for e in errs)
        ctx.log("  " + ", ".join(f"{k} x{v}" for k, v in by.most_common(10)))
        sig = sorted((e["file"], e["line"], e["code"]) for e in errs)
        if sig == prev:
            ctx.warn("Same errors as last pass - stopping")
            break
        prev = sig
        fixed, files = fixer.apply(errs)
        ctx.log(f"  fixed {sum(fixed.values())} in {files} file(s): " + ", ".join(f"{k} x{v}" for k, v in fixed.items()))
        if not files:
            ctx.warn("Nothing left that RipKit can fix automatically" + ("" if aggressive else " (try Aggressive mode to stub the rest)"))
            break
    p = report(ctx, fixer, errs)
    ctx.log(f"  Report: {p}")
    return errs
