"""Web-port repairs learned on BitLife (ARM64 IL2CPP -> Unity WebGL).

prop_recursion: auto-properties whose recovered accessors read/write the hidden backing field come out of
    the transplant as `get { return this.Name; } set { this.Name = value; }` (the idioms pass renames the
    backing field to the property's own name) -> infinite recursion at runtime. They become `{ get; set; }`.
"""
import re
from .context import read_text

_PROP_HEAD = re.compile(
    r"^([ \t]*)((?:\[[^\]\n]*\]\s*)*)((?:(?:public|private|protected|internal|static|virtual|override|sealed|new|abstract|extern|unsafe)\s+)*)"
    r"([\w.<>\[\], ?:]+?)\s+(\w+)\s*\r?\n\s*\{", re.M)
_ACCESSOR = re.compile(r"((?:\[[^\]\n]*\]\s*)*)((?:(?:private|protected|internal)\s+)*)(get|set|init)\s*\{", re.M)
_NOISE = re.compile(r"^\s*(//[^\n]*)?$")


def _block(t, o):
    """t[o] == '{' -> index of the matching '}' (ignores braces in strings/chars/comments, roughly)."""
    d, i, n = 0, o, len(t)
    while i < n:
        c = t[i]
        if c == '"' or c == "'":
            q = c
            i += 1
            while i < n and t[i] != q:
                i += 2 if t[i] == "\\" else 1
        elif c == "/" and i + 1 < n and t[i + 1] == "/":
            i = t.find("\n", i)
            if i < 0:
                return -1
        elif c == "{":
            d += 1
        elif c == "}":
            d -= 1
            if d == 0:
                return i
        i += 1
    return -1


_TYPE_DECL = re.compile(r"\b(?:class|struct|record|interface)\s+(\w+)")


def _enclosing_type(t, pos):
    """name of the nearest type declared before pos (good enough: members follow their type's header)"""
    best = None
    for m in _TYPE_DECL.finditer(t, max(0, pos - 200000), pos):
        best = m.group(1)
    return best


def _only_stmt(body, rx):
    lines = [l for l in body.replace("\r", "").split("\n") if not _NOISE.match(l)]
    return len(lines) == 1 and rx.match(lines[0].strip())


def fix_properties_text(t):
    """-> (new_text, count)"""
    out, last, count = [], 0, 0
    for m in _PROP_HEAD.finditer(t):
        if m.start() < last:
            continue
        name = m.group(5)
        if name in ("get", "set", "if", "else", "return", "new", "operator") or "(" in m.group(4):
            continue
        o = t.index("{", m.end() - 1)
        c = _block(t, o)
        if c < 0:
            continue
        inner = t[o + 1:c]
        accs = []
        pos = 0
        ok = True
        while True:
            am = _ACCESSOR.search(inner, pos)
            if not am or inner[pos:am.start()].strip():
                if inner[pos:].strip():
                    ok = False
                break
            bo = o + 1 + am.end() - 1
            bc = _block(t, bo)
            if bc < 0:
                ok = False
                break
            accs.append((am.group(2).strip(), am.group(3), t[bo + 1:bc]))
            pos = bc - (o + 1) + 1
        if not ok or not accs:
            continue
        owner = _enclosing_type(t, m.start())
        who = r"(?:this" + (r"|(?:[\w.]+\.)?" + re.escape(owner) if owner else "") + r")"
        self_get = re.compile(r"^return\s+" + who + r"\." + re.escape(name) + r"\s*;$")
        self_set = re.compile(r"^" + who + r"\." + re.escape(name) + r"\s*=\s*value\s*;$")
        bad = []
        for mod, kind, body in accs:
            if kind == "get" and _only_stmt(body, self_get):
                bad.append(kind)
            elif kind in ("set", "init") and _only_stmt(body, self_set):
                bad.append(kind)
            elif "throw" in body or "NotImplementedException" in body or "RipKit stub" in body or not body.strip():
                bad.append(kind)        # a stubbed accessor of an auto-property
        if len(bad) != len(accs) or not any(
                (k == "get" and _only_stmt(b, self_get)) or (k != "get" and _only_stmt(b, self_set)) for _, k, b in accs):
            continue
        mods = {k: md for md, k, _ in accs}
        pmods = m.group(3).split()
        is_override = "override" in pmods
        prop_vis = next((x for x in pmods if x in ("public", "protected", "internal", "private")), "private")
        parts = ["%sget;" % (mods["get"] + " " if mods.get("get") else "")]
        setter = "set" if "set" in mods else ("init" if "init" in mods else None)
        if setter:
            smod = mods.get(setter) or ""
            if smod == prop_vis:
                smod = ""
            parts.append("%s%s;" % (smod + " " if smod else "", setter))
        elif not is_override:
            # recovered code may assign the old backing field: keep a setter, as restricted as allowed
            parts.append("set;" if prop_vis == "private" else "private set;")
        out.append(t[last:o])
        out.append("{ " + " ".join(parts) + " }")
        last = c + 1
        count += 1
    out.append(t[last:])
    return "".join(out), count


def prop_recursion(ctx):
    ctx.require_project()
    root = ctx.assets / "Scripts"
    n_files = n_props = 0
    for p in sorted(root.rglob("*.cs")):
        ctx.check_cancel()
        t, _ = read_text(p)
        if "." not in t:
            continue
        new, n = fix_properties_text(t)
        if n:
            n_files += 1
            n_props += n
            if not ctx.dry_run:
                ctx.write_text(p, new, "webgl_props")
    ctx.ok(f"self-calling properties made auto-properties: {n_props} in {n_files} file(s)")
    return n_props
