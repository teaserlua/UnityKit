"""Script cleanup for decompiled game code (Mono or IL2CPP exports).

Passes (each can be switched off):
  cpp2il      remove Cpp2IL's injected attributes ([Address], [Token], [CallerCount], ...) and usings
  tidy        drop il2csharp's `// RVA:` comments and trailing whitespace
  aliases     fix the classic CS0104 ambiguities (Debug / Random / Object) before Unity complains
  uitk        [UxmlElement] classes -> partial, [UxmlAttribute] get-only -> get; set;
  report      WebGL risk report (Steam, threads, sync Addressables, File IO on StreamingAssets, ...)
"""
import re
from collections import Counter
from pathlib import Path

from . import csharp
from .context import read_text

CPP2IL_ATTRS = ("Address|Token|CallerCount|Calls|CalledBy|CallAnalysisFailed|CallAnalysisNotSupported|"
                "DeduplicatedMethod|CallsUnknownMethods|CallsDeduplicatedMethods|ContainsUnimplementedInstructions|"
                "ContainsInvalidInstructions|Cpp2ILInjected\\.\\w+")
_ARG = r"(?:\((?:[^()\"]|\"[^\"]*\"|\((?:[^()\"]|\"[^\"]*\")*\))*\))?"
ONE_ATTR = rf"(?:(?:{CPP2IL_ATTRS})\s*{_ARG}|FieldOffset\s*\(\s*Offset\s*=\s*\"[^\"]*\"\s*\))"
CPP2IL_LINE = re.compile(rf"^[ \t]*\[\s*{ONE_ATTR}(?:\s*,\s*{ONE_ATTR})*\s*\][ \t]*\r?\n", re.M)
CPP2IL_INLINE = re.compile(rf"\[\s*{ONE_ATTR}(?:\s*,\s*{ONE_ATTR})*\s*\]\s*")
CPP2IL_USING = re.compile(r"^[ \t]*using\s+Cpp2ILInjected[\w.]*\s*;[ \t]*\r?\n", re.M)
RVA_COMMENT = re.compile(r"[ \t]*//\s*(?:RVA|VA|Offset)\s*:?\s*0x[0-9A-Fa-f]+[^\r\n]*")

RISKS = [
    ("Steam", re.compile(r"\bSteam(?:API|Client|Manager|Friends|User|Apps)\b|using Steamworks;")),
    ("Threads (no threads on WebGL)", re.compile(r"\bnew\s+(?:System\.Threading\.)?Thread\s*\(|\bThreadPool\.|Parallel\.For")),
    ("Task.Run (runs on main thread or not at all)", re.compile(r"\bTask\.Run\s*\(")),
    ("Sync Addressables (throws on WebGL)", re.compile(r"\.WaitForCompletion\s*\(")),
    ("File IO under StreamingAssets (it's a URL on WebGL)", re.compile(r"(?:File\.\w+|Directory\.\w+)\s*\([^;]*streamingAssetsPath")),
    ("Native DllImport", re.compile(r"\[DllImport\s*\(\s*\"(?!__Internal)")),
    ("Sockets", re.compile(r"\bnew\s+(?:TcpClient|UdpClient|Socket|TcpListener)\s*\(")),
    ("Process.Start", re.compile(r"\bProcess\.Start\s*\(")),
    ("Application.Quit (can kill the page)", re.compile(r"\bApplication\.Quit\s*\(")),
    ("System.IO.Ports / Registry", re.compile(r"\b(?:SerialPort|Registry\.)")),
    ("Embedded VideoClip (use URL mode)", re.compile(r"\.clip\s*=|VideoClip\b")),
    ("WWW (removed API)", re.compile(r"\bnew\s+WWW\s*\(")),
]


def script_roots(ctx, only=None):
    a = ctx.assets
    if only:
        return [Path(only)]
    roots = [a / "Scripts"] if (a / "Scripts").is_dir() else [a]
    return roots


def iter_cs(roots):
    for r in roots:
        for p in Path(r).rglob("*.cs"):
            yield p


def _add_using(t, nl, line):
    if line in t:
        return t
    usings = list(re.finditer(r"^[ \t]*using\s+[\w.]+\s*;[ \t]*\r?$", t, re.M))
    if usings:
        e = usings[-1].end()
        return t[:e] + nl + line + t[e:]
    return line + nl + t


def fix_aliases(t, nl):
    changed = []
    if "using UnityEngine;" not in t:
        return t, changed
    code = csharp.mask(t)
    if ("using System.Diagnostics;" in t and re.search(r"(?<![\w.])Debug\.", code)
            and "using Debug = " not in t and not re.search(r"\b(class|struct)\s+Debug\b", code)):
        t = _add_using(t, nl, "using Debug = UnityEngine.Debug;")
        changed.append("Debug")
    if ("using System;" in t and re.search(r"(?<![\w.])Random\.", code) and not re.search(r"new\s+Random\s*\(", code)
            and "using Random = " not in t and not re.search(r"\b(class|struct)\s+Random\b", code)):
        t = _add_using(t, nl, "using Random = UnityEngine.Random;")
        changed.append("Random")
    if ("using System;" in t and re.search(r"(?<![\w.])Object\b(?!\s*=)", code) and "using Object = " not in t
            and not re.search(r"\b(class|struct)\s+Object\b", code)):
        t = _add_using(t, nl, "using Object = UnityEngine.Object;")
        changed.append("Object")
    return t, changed


def fix_uitk(t):
    changed = []
    t2 = re.sub(r"(\[UxmlElement[^\]]*\]\s*(?:\[[^\]]*\]\s*)*(?:public|internal)?\s*(?:sealed\s+|abstract\s+)?)class\b",
                lambda m: m.group(1) + "partial class" if "partial" not in m.group(1) else m.group(0), t)
    if t2 != t:
        changed.append("UxmlElement partial")
        t = t2
    t2 = re.sub(r"(\[UxmlAttribute[^\]]*\]\s*(?:public|internal|protected|private)?\s*[\w<>\[\],. ]+?\s+\w+\s*\{\s*get;)\s*\}",
                r"\1 set; }", t)
    if t2 != t:
        changed.append("UxmlAttribute setter")
        t = t2
    return t, changed


def clean(ctx, passes=("cpp2il", "tidy", "aliases", "uitk", "report"), only=None):
    ctx.require_project()
    roots = script_roots(ctx, only)
    files = list(iter_cs(roots))
    ctx.log(f"  Cleaning {len(files)} script(s) in {', '.join(str(ctx.rel(r)) for r in roots)}")
    counts = Counter()
    risks = {}
    stubs = Counter()
    for i, p in enumerate(files):
        ctx.check_cancel()
        try:
            t, nl = read_text(p)
        except Exception as e:
            ctx.warn(f"{p.name}: {e}")
            continue
        orig = t
        if "cpp2il" in passes:
            n0 = len(t)
            t = CPP2IL_USING.sub("", t)
            t = CPP2IL_LINE.sub("", t)
            t = CPP2IL_INLINE.sub("", t)
            if len(t) != n0:
                counts["cpp2il files"] += 1
        if "tidy" in passes:
            t2 = RVA_COMMENT.sub("", t)
            t2 = re.sub(r"[ \t]+(\r?\n)", r"\1", t2)
            if t2 != t:
                counts["tidied files"] += 1
                t = t2
        if "aliases" in passes:
            t, ch = fix_aliases(t, nl)
            for c in ch:
                counts[f"alias {c}"] += 1
        if "uitk" in passes:
            t, ch = fix_uitk(t)
            for c in ch:
                counts[c] += 1
        if "report" in passes:
            code = csharp.mask(t)
            for label, rx in RISKS:
                for m in rx.finditer(code):
                    line = code.count("\n", 0, m.start()) + 1
                    risks.setdefault(label, []).append(f"{ctx.rel(p)}:{line}")
            for k, (o, c, h) in csharp.method_bodies(t).items():
                if csharp.is_stub_body(t[o + 1:c]):
                    stubs["stub"] += 1
                else:
                    stubs["real"] += 1
        if t != orig:
            ctx.write_text(p, t, "scripts")
            counts["files changed"] += 1
        if i and i % 500 == 0:
            ctx.log(f"    ... {i}/{len(files)}")
    for k, v in sorted(counts.items()):
        ctx.ok(f"{k}: {v}")
    if "report" in passes:
        lines = ["# WebGL risk report", ""]
        total = stubs["stub"] + stubs["real"]
        if total:
            pct = 100.0 * stubs["stub"] / total
            lines.append(f"Method bodies: {stubs['real']} real, {stubs['stub']} empty/stub ({pct:.0f}% stubbed)")
            ctx.log(f"  Method bodies: {stubs['real']} real, {stubs['stub']} stub ({pct:.0f}%)")
            if pct > 50:
                ctx.warn("Most bodies are stubs (IL2CPP export) - run il2csharp-improved on the IL2CPP page")
            lines.append("")
        for label, hits in risks.items():
            ctx.warn(f"{label}: {len(hits)} place(s)")
            lines.append(f"## {label} ({len(hits)})")
            lines += [f"- {h}" for h in hits[:300]]
            lines.append("")
        p = ctx.note("webgl_risks.md", "\n".join(lines))
        ctx.log(f"  Report: {p}")
    if ctx.dry_run:
        ctx.log("  (dry run - nothing was written)")
    return counts
