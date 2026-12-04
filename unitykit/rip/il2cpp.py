"""IL2CPP support through il2csharp-improved.

run         python il2csharp.py <game> -o <_unitykit/il2csharp_out> --real-refs ... (streams its output)
transplant  for each AssetRipper stub method (throw null / return default / empty) that il2csharp
            recovered cleanly, copy the recovered body in. Bodies with il2csharp's "couldn't prove this"
            markers (sub_xxx, data_xxx, /*shared body*/, raw pointers, lift failures) are left as stubs.
            Run the compile loop afterwards: in Aggressive mode any transplanted body that still
            doesn't compile gets turned back into a NotImplementedException stub, method by method.
"""
import io
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path

from . import csharp
from .context import StepError, read_text

BAD_BODY = re.compile(r"\bsub_[0-9a-f]+|\bdata_[0-9a-f]+|/\*\s*shared body|/\*\s*vtable slot|lift failed|emit failed|"
                      r"\(byte\*\)|__addr\(|\bunk_[0-9a-f]+", re.I)


IL2CSHARP_REPO = "https://github.com/mynamescrax/il2csharp"
IL2CSHARP_ZIP = IL2CSHARP_REPO + "/archive/refs/heads/main.zip"
METADATA_MAGIC = 0xFAB11BAF


def metadata_version(path):
    """global-metadata.dat version (int32 after the magic), or None if unreadable/encrypted."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(8)
        magic, ver = struct.unpack("<Ii", head)
        return ver if magic == METADATA_MAGIC else None
    except Exception:
        return None


def supported_versions(tool_dir):
    """Metadata versions the installed il2csharp accepts, read from its own version check
    (`if not (24 <= self.version <= 31 or self.version == 39)`). None = can't tell."""
    try:
        src = (Path(tool_dir) / "il2cpp" / "metadata.py").read_text(encoding="utf-8")
    except Exception:
        return None
    m = re.search(r"if not \((.*?)\):\s*\n\s*raise ValueError\('unsupported metadata version", src)
    if not m:
        return None
    cond = m.group(1)
    vers = set()
    for a, b in re.findall(r"(\d+)\s*<=\s*self\.version\s*<=\s*(\d+)", cond):
        vers.update(range(int(a), int(b) + 1))
    for v in re.findall(r"self\.version\s*==\s*(\d+)", cond):
        vers.add(int(v))
    return vers or None


OVERLAY = Path(__file__).resolve().parent / "il2csharp_overlay"


def apply_overlay(ctx, dest):
    """Re-apply RipKit's own il2csharp additions after an update: the ARM64 lifter files (upstream only has a
    scaffold) and the v38/v39 metadata layout for events, interfaces and default values."""
    n = 0
    for src in (OVERLAY / "il2cpp").rglob("*.py"):
        up = dest / "il2cpp" / src.relative_to(OVERLAY / "il2cpp")
        up.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, up)
        n += 1
    meta = dest / "il2cpp" / "metadata.py"
    try:
        t = meta.read_text(encoding="utf-8")
        if "self.v39" in t and "es = 20 + self.type_idx" not in t:
            t2 = t.replace(
                "        self.events = [struct.unpack_from('<6i', d, eo + i * 24) for i in range(ec // 24)]",
                "        if self.v39:\n"
                "            es = 20 + self.type_idx\n"
                "            self.events = []\n"
                "            for i in range(h['eventsCount']):\n"
                "                b = eo + i * es\n"
                "                p = b + 4 + self.type_idx\n"
                "                self.events.append((i32(d, b), self._ridx(b + 4, self.type_idx),\n"
                "                                    i32(d, p), i32(d, p + 4), i32(d, p + 8), i32(d, p + 12)))\n"
                "        else:\n"
                "            self.events = [struct.unpack_from('<6i', d, eo + i * 24) for i in range(ec // 24)]", 1)
            t2 = t2.replace(
                "        self.interfaces = [i32(d, ifo + i * 4) for i in range(ifc // 4)]",
                "        if self.v39:\n"
                "            self.interfaces = [self._ridx(ifo + i * self.type_idx, self.type_idx)\n"
                "                               for i in range(h['interfacesCount'])]\n"
                "        else:\n"
                "            self.interfaces = [i32(d, ifo + i * 4) for i in range(ifc // 4)]", 1)
            if t2 != t:
                meta.write_text(t2, encoding="utf-8")
                ctx.log("  re-applied RipKit's v39 metadata fix (events/interfaces)")
    except Exception as ex:
        ctx.warn(f"couldn't re-apply the v39 metadata fix: {ex}")
    if n:
        ctx.log(f"  re-applied RipKit's ARM64 lifter ({n} file(s))")


def update_il2csharp(ctx, py):
    """Install the latest il2csharp from GitHub into UnityKit/tools/il2csharp-improved.
    The old copy is moved to tools/_replaced/ (never deleted), then requirements are installed."""
    from ..ripper import TOOLS_DIR as TOOLS
    dest = TOOLS / "il2csharp-improved"
    ctx.log(f"  downloading the latest il2csharp ({IL2CSHARP_REPO}) ...")
    if ctx.dry_run:
        return dest
    with urllib.request.urlopen(IL2CSHARP_ZIP, timeout=120) as resp:
        data = resp.read()
    tmp = Path(tempfile.mkdtemp(prefix="ripkit_il2csharp_"))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        z.extractall(tmp)
    roots = [p for p in tmp.iterdir() if (p / "il2csharp.py").exists()]
    if not roots:
        raise StepError("downloaded il2csharp archive has no il2csharp.py")
    if dest.exists():
        old = TOOLS / "_replaced" / f"il2csharp-improved_{time.strftime('%Y%m%d_%H%M%S')}"
        old.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(dest), str(old))
        ctx.log(f"  old copy moved to {old}")
    shutil.move(str(roots[0]), str(dest))
    (dest / "RIPKIT_VERSION.txt").write_text(f"upstream {IL2CSHARP_REPO} main, fetched {time.ctime()}\n", encoding="utf-8")
    apply_overlay(ctx, dest)
    ctx.settings["il2csharp_dir"] = str(dest)
    try:
        from .context import save_settings
        save_settings(ctx.settings)
    except Exception:
        pass
    req = dest / "requirements.txt"
    if req.exists():
        ctx.log("  installing il2csharp requirements ...")
        subprocess.run([py, "-m", "pip", "install", "-r", str(req)], capture_output=True, text=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    ctx.ok(f"il2csharp updated -> {dest}")
    return dest


def ensure_supports(ctx, py, version):
    """Make sure the installed il2csharp reads this metadata version; update from GitHub if not."""
    if version is None:
        return
    vers = supported_versions(ctx.settings.get("il2csharp_dir", ""))
    if vers is None or version in vers:
        return
    ctx.warn(f"global-metadata.dat is version {version}; the installed il2csharp supports "
             f"{min(vers)}-{max(vers)}" + (f" (+{sorted(v for v in vers if v > 31)})" if any(v > 31 for v in vers) else "")
             + " - updating it")
    update_il2csharp(ctx, py)
    vers = supported_versions(ctx.settings["il2csharp_dir"])
    if vers is not None and version not in vers:
        raise StepError(f"metadata version {version} isn't supported even by the latest il2csharp ({IL2CSHARP_REPO})")


def il2csharp_script(ctx):
    d = ctx.settings.get("il2csharp_dir")
    if not d or not (Path(d) / "il2csharp.py").exists():
        raise StepError("il2csharp-improved not found - set its folder in Settings")
    return Path(d) / "il2csharp.py"


def check_arm64_backend(ctx, py):
    """ARM64 (Android libil2cpp.so) bodies need capstone; install it on first use."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if py == FROZEN_PY:
        return _frozen_has("capstone", "iced_x86") or ctx.warn("this UnityKit.exe has no capstone: ARM64 bodies are skipped")
    try:
        if subprocess.run([py, "-c", "import capstone, iced_x86"], capture_output=True, creationflags=flags).returncode == 0:
            return True
        ctx.log("  installing capstone + iced-x86 for il2csharp's ARM64 lifter...")
        if ctx.dry_run:
            return True
        r = subprocess.run([py, "-m", "pip", "install", "capstone>=5,<6", "iced-x86>=1.21,<2"], capture_output=True,
                           text=True, creationflags=flags)
        if r.returncode == 0:
            ctx.ok("capstone + iced-x86 installed")
            return True
        ctx.warn("couldn't install capstone - ARM64 bodies will be skipped. Fix: "
                 f"\"{py}\" -m pip install capstone")
    except Exception as ex:
        ctx.warn(f"capstone check failed: {ex}")
    return False


def check_backend(ctx, py):
    r = getattr(ctx, "recon", None)
    ga = getattr(r, "game_assembly", None) if r else None
    if ga is not None and str(ga).lower().endswith(".so"):
        return check_arm64_backend(ctx, py)
    if py == FROZEN_PY:
        return _frozen_has("iced_x86")
    try:
        r = subprocess.run([py, "-c", "import iced_x86"], capture_output=True, text=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            ctx.warn("iced-x86 isn't installed for this Python, so il2csharp will skip method bodies. "
                     f"Fix: \"{py}\" -m pip install -r \"{Path(ctx.settings['il2csharp_dir']) / 'requirements.txt'}\"")
            return False
    except Exception:
        pass
    return True


def run(ctx, only="Assembly-CSharp", real_refs=True, publicize=True, workers=0, extra=""):
    script = il2csharp_script(ctx)
    r = ctx.recon
    target = None
    if ctx.game_dir:
        target = ctx.game_dir
    if not target:
        raise StepError("il2csharp needs the original game folder (with GameAssembly.dll) - pick it on the Game page")
    out = ctx.notes / "il2csharp_out"
    py = console_python(ctx.settings.get("python_exe") or sys.executable)
    meta = r.metadata_file if r and r.metadata_file else None
    if meta and not ctx.dry_run:
        ensure_supports(ctx, py, metadata_version(meta))
        script = il2csharp_script(ctx)
    check_backend(ctx, py)
    return _run_once(ctx, py, script, target, out, r, only, real_refs, publicize, workers, extra, retry=True)


FROZEN_PY = "<UnityKit.exe>"


def _py(py):
    """the command that runs a Python script: python.exe, or UnityKit.exe --run-py (its bundled Python)"""
    return [sys.executable, "--run-py"] if py == FROZEN_PY else [py]


def _frozen_has(*mods):
    import importlib
    try:
        for m in mods:
            importlib.import_module(m)
        return True
    except ImportError:
        return False


def console_python(py):
    """pythonw.exe (what the GUI runs under) has no console streams; use python.exe beside it for tools."""
    if getattr(sys, "frozen", False) and (not py or Path(py).resolve() == Path(sys.executable).resolve()):
        return FROZEN_PY
    p = Path(py)
    if p.name.lower() == "pythonw.exe" and (p.parent / "python.exe").exists():
        return str(p.parent / "python.exe")
    return py


def supported_flags(py, script):
    """Option names the installed il2csharp accepts (from --help), so RipKit never passes a flag a
    newer/older version dropped (e.g. --real-refs is gone in r10+). None = couldn't ask."""
    try:
        script = Path(script).resolve()
        r = subprocess.run([*_py(py), str(script), "--help"], cwd=str(script.parent), capture_output=True,
                           text=True, timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return set(re.findall(r"(--[a-z][a-z0-9-]*)", r.stdout)) or None
    except Exception:
        return None


def _run_once(ctx, py, script, target, out, r, only, real_refs, publicize, workers, extra, retry):
    args = [*_py(py), str(script), str(target), "-o", str(out), "--workers", str(workers)]
    if r and r.metadata_file and r.game_assembly:
        args += ["--metadata", str(r.metadata_file), "--binary", str(r.game_assembly)]
    if only:
        args += ["--only", only]
    if real_refs:
        args.append("--real-refs")
    if publicize:
        args.append("--publicize")
    if extra.strip():
        args += extra.split()
    flags = supported_flags(py, script)
    if flags:
        head = len(_py(py)) + 1                       # the interpreter (+ --run-py) and the script itself
        dropped = [a for a in args[head:] if a.startswith("--") and a not in flags]
        if dropped:
            ctx.warn("this il2csharp version doesn't have " + ", ".join(dropped) + " - skipping")
            keep, skip = args[:head], False
            for a in args[head:]:
                if a in dropped:
                    skip = a in ("--workers", "--only", "--metadata", "--binary")   # flags that take a value
                    continue
                if skip:
                    skip = False
                    continue
                keep.append(a)
            args = keep
    ctx.log("  $ " + " ".join(f'"{a}"' if " " in a else a for a in args))
    if ctx.dry_run:
        return out
    out.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(args, cwd=str(script.parent), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    n = 0
    unsupported = False
    unknown = []
    for line in proc.stdout:
        n += 1
        if "unsupported metadata version" in line:
            unsupported = True
        m = re.search(r"unrecognized arguments: (.+)", line)
        if m:
            unknown = m.group(1).split()
        if n < 2000 or "error" in line.lower():
            ctx.log("    " + line.rstrip())
        if ctx.cancel_flag:
            proc.kill()
            raise StepError("cancelled")
    proc.wait()
    if proc.returncode != 0:
        if unknown and retry:
            ctx.warn("il2csharp doesn't know " + " ".join(unknown) + " - retrying without")
            extra2 = " ".join(a for a in extra.split() if a not in unknown)
            return _run_once(ctx, py, script, target, out, r, only,
                             real_refs and "--real-refs" not in unknown,
                             publicize and "--publicize" not in unknown, workers, extra2, retry=False)
        if unsupported and retry:
            ctx.warn("il2csharp is too old for this game's metadata - updating it and retrying once")
            update_il2csharp(ctx, py)
            return _run_once(ctx, py, il2csharp_script(ctx), target, out, r, only, real_refs, publicize,
                             workers, extra, retry=False)
        raise StepError(f"il2csharp exited with {proc.returncode}")
    files = sum(1 for _ in out.rglob("*.cs"))
    ctx.ok(f"il2csharp wrote {files} file(s) to {out}")
    return out


def _index(root):
    by_rel, by_stem = {}, {}
    for p in Path(root).rglob("*.cs"):
        rel = p.relative_to(root)
        if not rel.parts:
            continue
        asm = rel.parts[0]
        by_rel[str(rel).lower().replace("\\", "/")] = p
        by_stem.setdefault((asm.lower(), p.stem.lower()), []).append(p)
    return by_rel, by_stem


def _reindent(body, indent):
    # il2csharp output written on Windows is CRLF: drop the \r here, the caller re-joins with the file's newline.
    # (Leaving it produced \r\r\n, which Roslyn counts as TWO lines, so every compile error line after it
    # pointed at the wrong method and the compile loop stubbed the wrong code.)
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = body.rstrip().lstrip("\n").split("\n")
    ws = [len(l) - len(l.lstrip()) for l in lines if l.strip()]
    cut = min(ws) if ws else 0
    return "\n".join((indent + l[cut:]) if l.strip() else "" for l in lines)


def _is_ctor(key):
    """method_bodies(qualified=True) key 'outer.inner::Name/N' -> is Name the enclosing type's name?"""
    chain, _, rest = key.rpartition("::")
    name = rest.split("/")[0].replace("static ", "")
    owner = chain.split(".")[-1] if chain else ""
    return bool(owner) and csharp.norm_type_name(name) == owner


_CTOR_DROP = re.compile(r"^[ \t]*(?:sub_[0-9a-f]+[^;\n]*;[ \t]*(?:return;)?|[^;\n]*\b(?:data_|unk_)[0-9a-f]+[^;\n]*;)[ \t]*$", re.M)


_INIT_RX = re.compile(r"\)\s*:\s*((?:base|this)\s*\((?:[^()]|\([^()]*\))*\))\s*$")


def _ctor_initializer(src_text, brace_pos):
    """il2csharp's `: base(...)` / `: this(...)` on the constructor whose body opens at brace_pos."""
    head = src_text[max(0, brace_pos - 600):brace_pos]
    m = _INIT_RX.search(head.rstrip())
    if not m or BAD_BODY.search(m.group(1)):
        return None
    if re.match(r"base\s*\(\s*\)$", m.group(1)):
        return None           # a bare base() adds nothing
    return m.group(1)


def _header_close_paren(text, brace_pos):
    """Position of the ')' closing a constructor's parameter list, if it has no initializer yet."""
    head = text[max(0, brace_pos - 600):brace_pos]
    stripped = head.rstrip()
    if not stripped.endswith(")") or re.search(r"\)\s*:\s*(base|this)\s*\(", stripped[-300:]):
        return None
    return max(0, brace_pos - 600) + len(stripped) - 1


def _sanitize_ctor(body):
    """Constructors are mostly field initializers + a base-ctor call il2csharp can't name (sub_xxx(this)).
    Drop the base call and any initializer that reads an unresolved data_/unk_ address (MonoBehaviour fields
    are overwritten by serialized data anyway); keep the rest."""
    body = body.replace("\r\n", "\n")
    return _CTOR_DROP.sub("", body)


_CLOSURE_HDR = re.compile(r"\bclass\s+(__c\w*|_c__DisplayClass\w*|_\w+_d__\d+)\b")
_OUTER_HDR = re.compile(r"\b(?:class|struct)\s+([A-Za-z_]\w*)")


def _add_closure_types(st, dt, nl):
    """AssetRipper drops compiler-generated lambda/closure classes (<>c, <>c__DisplayClass); recovered bodies
    reference them (`__c.__9__12_0`), so copy them over from the il2csharp output into the same outer type."""
    from .csharp import mask, blocks, header_before
    sm = mask(st)
    spairs = blocks(sm)
    added = 0
    for o, cl in spairs:
        hdr, hs = header_before(sm, o)
        m = _CLOSURE_HDR.search(hdr)
        if not m:
            continue
        name = m.group(1)
        outer = None
        for o2, c2 in spairs:                       # innermost enclosing type
            if o2 < o and c2 > cl:
                h2, _ = header_before(sm, o2)
                m2 = _OUTER_HDR.search(h2)
                if m2 and not _CLOSURE_HDR.search(h2):
                    outer = m2.group(1)
        if not outer:
            continue
        dm = mask(dt)
        target = None
        for o3, c3 in blocks(dm):
            h3, _ = header_before(dm, o3)
            m3 = _OUTER_HDR.search(h3)
            if m3 and m3.group(1) == outer and re.search(r"\b(class|struct)\b", h3):
                target = (o3, c3)
                break
        if not target or re.search(r"\bclass\s+" + re.escape(name) + r"\b",
                                   re.sub(r"_003[CE]", "_", dm[target[0]:target[1]])):
            continue
        ls = hs
        while ls < o and st[ls] in " \t\r\n":
            ls += 1
        block = "\t" + st[ls:cl + 1]
        hi = block.find("{")
        block = re.sub(r"\b(?:public|internal|protected)\s+(?=(?:sealed\s+|static\s+|partial\s+)*class\b)", "private ",
                       block[:hi], count=1) + block[hi:]
        bm = csharp.method_bodies(block)
        for key, (bo, bc, bh) in sorted(bm.items(), key=lambda kv: kv[1][0], reverse=True):
            body = block[bo + 1:bc]
            if re.search(r"\bstatic\s+" + re.escape(name) + r"\s*\(", bh):
                body = (" " + name + ".__9 = new " + name + "(); ") if "__9;" in block else " "
            elif BAD_BODY.search(body):
                body = " throw null; "
            else:
                continue
            block = block[:bo + 1] + body + block[bc:]
        block = block.replace("\r\n", "\n").replace("\n", nl)
        ins = dt.rfind("\n", 0, target[1]) + 1
        dt = dt[:ins] + "\t// [RipKit] compiler-generated closure type recovered by il2csharp" + nl + block + nl + dt[ins:]
        added += 1
    return dt, added


def transplant(ctx, src_root=None, dst_root=None):
    ctx.require_project()
    src_root = Path(src_root) if src_root else ctx.notes / "il2csharp_out"
    dst_root = Path(dst_root) if dst_root else ctx.assets / "Scripts"
    if not src_root.is_dir():
        raise StepError(f"No il2csharp output at {src_root} - run il2csharp first")
    by_rel, by_stem = _index(src_root)
    c = Counter()
    for dst in dst_root.rglob("*.cs"):
        ctx.check_cancel()
        rel = str(dst.relative_to(dst_root)).lower().replace("\\", "/")
        src = by_rel.get(rel)
        if not src:
            cands = by_stem.get((dst.relative_to(dst_root).parts[0].lower(), dst.stem.lower()), [])
            src = cands[0] if len(cands) == 1 else None
        if not src:
            c["no match"] += 1
            continue
        try:
            dt, nl = read_text(dst)
            st, _ = read_text(src)
        except Exception:
            continue
        dmeth = csharp.method_bodies(dt, qualified=True)
        smeth = csharp.method_bodies(st, qualified=True)
        edits = []
        for key, (o, cl, h) in dmeth.items():
            if not csharp.is_stub_body(dt[o + 1:cl]):
                continue
            c["stub methods"] += 1
            if key not in smeth:
                c["not recovered"] += 1
                continue
            so, sc, _ = smeth[key]
            body = st[so + 1:sc]
            ctor = _is_ctor(key)
            if not re.sub(r"/\*\s*(empty|nothing)\s*\*/", "", body).strip() and not ctor:
                c["empty in native code"] += 1   # native code is a bare `ret`: empty beats throwing
                body = ""
            elif csharp.is_stub_body(body):
                c["not recovered"] += 1
                if not ctor:
                    continue
                body = ""                     # a throwing (static) constructor kills the whole type: go empty
            elif not body.strip():
                c["empty in native code"] += 1   # Dispose() etc: really empty, so empty beats throwing
            if ctor:
                body = _sanitize_ctor(body)
                if BAD_BODY.search(body):
                    body = ""
                c["constructors made safe"] += 1
            elif BAD_BODY.search(body):
                c["unsafe (markers)"] += 1
                continue
            ls = dt.rfind("\n", 0, o) + 1
            indent = re.match(r"[ \t]*", dt[ls:]).group(0)
            new = (nl + indent + "\t// [RipKit] body recovered by il2csharp" + nl +
                   _reindent(body, indent + "\t").replace("\n", nl) + nl + indent)
            edits.append((o, cl, new))
            if ctor:
                init = _ctor_initializer(st, so)
                if init:
                    hp = _header_close_paren(dt, o)
                    if hp is not None:
                        edits.append((hp, hp, " : " + init))   # AssetRipper dropped the base(...) call
                        c["base calls restored"] += 1
        if edits:
            for o, cl, new in sorted(edits, key=lambda e: e[0], reverse=True):
                if o == cl and new.startswith(" : "):
                    dt = dt[:o + 1] + new + dt[o + 1:]
                    continue
                dt = dt[:o + 1] + new + dt[cl:]
        if edits or "__c." in dt or "_c__DisplayClass" in dt or "_d__" in dt:
            try:
                dt, nadd = _add_closure_types(st, dt, nl)
            except Exception:
                nadd = 0
            c["closure types added"] += nadd
        if edits or c.get("_last_add") != c["closure types added"]:
            c["_last_add"] = c["closure types added"]
            ctx.write_text(dst, dt, "il2csharp_transplant")
            c["bodies transplanted"] += len(edits)
            c["files changed"] += 1
    for k in ("files changed", "bodies transplanted", "stub methods", "not recovered", "unsafe (markers)",
              "constructors made safe", "base calls restored", "empty in native code", "closure types added", "no match"):
        ctx.log(f"    {k}: {c[k]}")
    idioms(ctx, dst_root)
    ctx.ok("Transplant done. Next: Compile loop (Aggressive) to stub out whatever still doesn't compile.")
    return c


# ---------------------------------------------------------------------------------------------
# idioms: mechanical rewrites of Cpp2IL / il2csharp output that never compiles as written.
# Run after transplant (also its own step). Every rule is safe to run twice.
_ARITY = re.compile(r"\b([A-Z][A-Za-z0-9]*)_([1-9])<")                              # List_1<T> -> List<T>
_PTR_VAL = re.compile(r"\(\((u?int|u?long|u?short|s?byte|float|double|bool|char)\*\)(\([^()]*(?:\([^()]*\))*[^()]*\)|[^()]*?)\)->m_value")
_PTR_VEC = re.compile(r"\(\((Vector[234]|Color|Quaternion)\*\)\(nint\)([A-Za-z_][\w.]*)\)->([xyzwrgba])\b")
_CTOR_CALL = re.compile(r"^[ \t]*(?:base|\(\([\w.]+\)this\))\._002Ector\(\);[ \t]*\r?\n", re.M)
_STATE_DISPOSE = re.compile(r"(int value = \(\(int\)\(_003C_003E1__state\)\);\r?\n)[ \t]*\(\(IDisposable\)this\)\.Dispose\(\);\r?\n")
_VEC_BITS = re.compile(r"\((Vector2|Vector3|Vector4|Color|Quaternion)\)(-?\d+)L\b")
_MANGLED = re.compile(r"_003[CE]")                                                    # <Foo>d__4 spelled two ways
_BACKING = re.compile(r"\b__field_([A-Za-z_]\w*)")                                   # il2csharp auto-property backing field
_LIST_SIZE = re.compile(r"(?<!this)\.(_size|_count)\b")
_LIST_ITEMS = re.compile(r"\._items\[")
# il2csharp iterator factory: `IEnumerator e = new Outer._Foo_d__3(); e.__1__state = 0; e.__4__this = this;`
_ITER_NEW = re.compile(r"(?:System\.Collections\.(?:Generic\.)?)?IEnumer(?:ator|able)(?:<[^>]*>)?\s+(\w+)\s*=\s*new\s+([\w.]+_d__\d+)\(\)\s*;")
_ITER_FIELDS = re.compile(r"\bprivate\s+(int\s+__1__state|object\s+__2__current|int\s+__l__initialThreadId)\s*;")
_THROW_OBJ = re.compile(r"object\s+(\w+)\s*=\s*(new\s+[\w.]*Exception\([^;]*\))\s*;\s*throw\s+\1\s*;")
# shared generic call il2csharp couldn't name: FixedString.Format<__Il2CppFullySharedGenericStructType>(go, GameObject.AddComponent<T>, objA, objB)
_SHARED_COMPONENT = re.compile(r"FixedString\.Format<__Il2CppFullySharedGenericStructType>\(([^,;]+?),\s*GameObject\.(AddComponent|GetComponent)<([\w.]+)>,\s*obj\d+,\s*obj\d+\)")
_UOBJ_NEW = re.compile(r"\b(?:UnityEngine\.)?Object\s+(\w+)\s*=\s*new\s+")
_OBJ_NEW = re.compile(r"\bobject\s+(\w+)\s*=\s*new\s+")
_UNITY_INTERNALS = {"m_OnClick": "onClick", "m_Sprite": "sprite", "m_OnValueChanged": "onValueChanged",
                    # Bounds / Rect private fields -> public properties
                    "m_Extents": "extents", "m_Center": "center", "m_Width": "width", "m_Height": "height",
                    "m_XMin": "xMin", "m_YMin": "yMin",
                    # TMP_Text private fields -> public properties
                    "m_spriteAsset": "spriteAsset", "m_fontStyle": "fontStyle", "m_fontSize": "fontSize",
                    "m_text": "text", "m_fontColor": "color"}
# il2csharp rebuilds struct copies field by field: new X { m_State = o.m_State, m_ActionIndex = o.m_ActionIndex } -> o
_STRUCT_COPY = re.compile(r"new\s+[\w.]+\s*\{\s*(m_\w+)\s*=\s*([A-Za-z_]\w*)\.\1\s*(?:,\s*(m_\w+)\s*=\s*\2\.\3\s*)*\}")


def _f32(bits):
    import struct as _s
    v = _s.unpack("<f", _s.pack("<I", bits & 0xFFFFFFFF))[0]
    if v != v:
        return "float.NaN"
    if v in (float("inf"), float("-inf")):
        return "float.PositiveInfinity" if v > 0 else "float.NegativeInfinity"
    return repr(v) + "f"


def _vec_bits(m):
    v = int(m.group(2)) & 0xFFFFFFFFFFFFFFFF
    n = {"Vector2": 2, "Vector3": 3}.get(m.group(1), 4)
    comps = [_f32(v & 0xFFFFFFFF), _f32(v >> 32)] + ["0f"] * (n - 2)
    return f"new {m.group(1)}({', '.join(comps)})"


def idioms_text(t):
    """Returns (new_text, Counter of rule hits)."""
    c = Counter()

    def sub(name, rx, rep, s):
        s2, k = rx.subn(rep, s)
        c[name] += k
        return s2

    t = sub("generic arity", _ARITY, r"\1<", t)
    for _ in range(6):                                   # nested ((int*)((int*)x)->m_value)->m_value
        t2 = sub("pointer value reads", _PTR_VAL, lambda m: f"(({m.group(1)}){m.group(2) if m.group(2).startswith('(') else '(' + m.group(2) + ')'})", t)
        if t2 == t:
            break
        t = t2
    t = sub("pointer vector writes", _PTR_VEC, r"\2.\3", t)
    t = sub("_002Ector calls", _CTOR_CALL, "", t)
    t = sub("iterator ctor Dispose", _STATE_DISPOSE, r"\1", t)
    t = sub("vector bit literals", _VEC_BITS, _vec_bits, t)
    t = sub("mangled <> names", _MANGLED, "_", t)
    t = sub("backing fields", _BACKING, r"\1", t)
    own_fields = set(re.findall(r"\b(?:private|public|protected|internal)[^;=(){}]*\b(_size|_count)\s*[;=]", t))
    if not own_fields:
        t = sub("List internals", _LIST_SIZE, ".Count", t)
    t = sub("List internals", _LIST_ITEMS, "[", t)
    t = sub("struct field copies", _STRUCT_COPY, r"\2", t)
    t = sub("iterator factories", _ITER_NEW, r"var \1 = new \2(0);", t)
    t = sub("iterator fields public", _ITER_FIELDS, r"public \1;", t)
    t = sub("throw object", _THROW_OBJ, r"throw \2;", t)
    t = sub("object x = new -> var", _OBJ_NEW, r"var \1 = new ", t)
    t = sub("shared AddComponent<T>", _SHARED_COMPONENT, r"((GameObject)(\1)).\2<\3>()", t)
    t = sub("Object x = new -> var", _UOBJ_NEW, r"var \1 = new ", t)
    t = sub("open generic typeof", re.compile(r"\btypeof\(([\w.]*[A-Za-z])_([1-9])\)"),
            lambda m: "typeof(%s<%s>)" % (m.group(1), "," * (int(m.group(2)) - 1)), t)
    for a, b in _UNITY_INTERNALS.items():
        t = sub("Unity internals", re.compile(r"\." + a + r"\b"), "." + b, t)
    return t, c


_GENERIC_LOCAL = re.compile(r"^([ \t]*)(T|TValue|TKey|TResult|TElement|TState)\s+(\w+)\s*=\s*(default\s*;|[^;]+;)", re.M)


def generic_locals_text(t):
    """il2csharp inlines shared generic bodies into NON-generic methods and keeps their `T x = ...` locals.
    Outside a generic method T doesn't exist: use `var` (or `object` for `= default`)."""
    meth = csharp.method_bodies(t)
    edits, n = [], 0
    for key, (o, c, h) in meth.items():
        if "<" in h.split("(")[0]:
            continue                      # generic method: T is real
        seg = t[o:c]
        def rep(m):
            nonlocal n
            n += 1
            if m.group(4).startswith("default"):
                return f"{m.group(1)}object {m.group(3)} = null;"
            return f"{m.group(1)}var {m.group(3)} = {m.group(4)}"
        seg2 = _GENERIC_LOCAL.sub(rep, seg)
        if seg2 != seg:
            edits.append((o, c, seg2))
    for o, c, seg2 in sorted(edits, reverse=True):
        t = t[:o] + seg2 + t[c:]
    return t, n


def accessor_recursion_text(t):
    """il2csharp's `__field_X` (auto-property backing field) is rewritten to `X`; inside X's own get/set that is
    infinite recursion (stack overflow at runtime). Point it at the declared backing field instead."""
    meth = csharp.method_bodies(t)
    edits, n = [], 0
    for key, (o, c, h) in meth.items():
        m = re.match(r"(\w+)\.(get|set)(?:#\d+)?$", key)
        if not m:
            continue
        prop = m.group(1)
        bf = re.search(r"\b(\w*\b" + re.escape(prop) + r"(?:_k)?__BackingField|_" + re.escape(prop) + r"_k__BackingField)\b", t)
        if not bf:
            continue
        seg = t[o:c]
        if "[RipKit] body recovered" not in seg:
            continue                      # AssetRipper's own accessor already uses the backing field
        seg2, k = re.subn(r"(?<![\w.])(?:(?:this|[A-Z]\w*)\.)?" + re.escape(prop) + r"\b(?!\s*\()", bf.group(1), seg)
        if k:
            n += k
            edits.append((o, c, seg2))
    for o, c, seg2 in sorted(edits, reverse=True):
        t = t[:o] + seg2 + t[c:]
    return t, n


def fix_empty_ctors_text(t):
    """Re-run the constructor stub (param -> field assignments, struct `this = default`) on constructors an
    older RipKit left empty."""
    marker = "- left empty so the type still loads"
    n = 0
    while marker in t:
        i = t.index(marker)
        o = t.rfind("{", 0, i)
        c = t.index("}", i)
        why = t[t.rfind("(", 0, i) + 1:i].rstrip(") ").strip()
        t = csharp.stub_body(t, o, c, why)
        n += 1
    return t, n


def idioms(ctx, root=None):
    ctx.require_project()
    root = Path(root) if root else ctx.assets / "Scripts"
    tot, files = Counter(), 0
    for p in Path(root).rglob("*.cs"):
        ctx.check_cancel()
        try:
            t, nl = read_text(p)
        except Exception:
            continue
        if "Hand-written" in t[:400]:
            continue
        t2, c = idioms_text(t)
        t2, k = generic_locals_text(t2)
        c["generic locals in non-generic methods"] += k
        t2, k = fix_empty_ctors_text(t2)
        c["empty constructors rebuilt"] += k
        t2, k = accessor_recursion_text(t2)
        c["property self-recursion fixed"] += k
        if t2 != t:
            ctx.write_text(p, t2, "il2csharp_idioms")
            files += 1
            tot.update(c)
    for k, v in tot.most_common():
        ctx.log(f"    {k}: {v}")
    ctx.ok(f"il2csharp idioms: {sum(tot.values())} rewrite(s) in {files} file(s)")
    merge_usings(ctx, root)
    return tot


_USING_RE = re.compile(r"^using\s+([A-Za-z_][\w.]*)\s*;\s*$", re.M)
_USING_SKIP = ("Unity.IL2CPP", "UnityEngine.U2D.Common", "UnityEngine.UIElements.Internal", "Cpp2IlInjected")
_USING_HINTS = {  # add when the file uses these names but lacks the namespace
    "Unity.Mathematics": re.compile(r"\b(?:float[234]|int[234]|uint[234]|math\.)"),
    "System": re.compile(r"\b(?:Action|Func|Nullable|ValueTuple|Comparison|Predicate|Exception|Math|Delegate|Type)\b\s*[<.(]"),
    "System.Text": re.compile(r"\bStringBuilder\b"),
    "UnityEngine.Events": re.compile(r"\bUnityAction\b"),
    "Steamworks": re.compile(r"\bSteam(?:Friends|User|Apps|Utils|UserStats|API)\b"),
    "UnityEngine.InputSystem": re.compile(r"\b(?:Keyboard|Mouse|Gamepad|Touchscreen|InputAction)\b\s*[.<(\s]"),
    "UnityEngine.InputSystem.Controls": re.compile(r"\b(?:ButtonControl|KeyControl|Vector2Control|AxisControl)\b"),
    "DG.Tweening": re.compile(r"\b(?:Tweener|Sequence|Ease|DOTween)\b"),
    "DG.Tweening.Core": re.compile(r"\b(?:TweenerCore|DOGetter|DOSetter)\b"),
    "DG.Tweening.Plugins.Options": re.compile(r"\b(?:VectorOptions|FloatOptions|ColorOptions|StringOptions|QuaternionOptions)\b"),
    "UnityEngine.EventSystems": re.compile(r"\b(?:EventSystem|PointerEventData)\b"),
    "UnityEngine.SceneManagement": re.compile(r"\b(?:SceneManager|Scene)\b\s*[.\s]"),
}
_ALIASES = {"System": [("Random", "UnityEngine.Random"), ("Object", "UnityEngine.Object")],
            "System.Diagnostics": [("Debug", "UnityEngine.Debug")]}


def merge_usings_text(t, src_text=None):
    """Add the namespaces the recovered bodies need. Returns (text, added list)."""
    have = set(_USING_RE.findall(t))
    want = set(_USING_RE.findall(src_text or ""))
    code = mask_code(t)
    for ns, rx in _USING_HINTS.items():
        if rx.search(code):
            want.add(ns)
    add = sorted(n for n in want - have if not n.startswith(_USING_SKIP))
    if not add:
        return t, []
    lines = [f"using {n};" for n in add]
    have_alias = set(re.findall(r"^using\s+(\w+)\s*=", t, re.M))
    for ns in add:
        for name, full in _ALIASES.get(ns, []):
            if name not in have_alias and "UnityEngine" in have | set(add) and re.search(r"\b" + name + r"\b", code):
                lines.append(f"using {name} = {full};")
                have_alias.add(name)
    nl = "\r\n" if "\r\n" in t else "\n"
    m = list(re.finditer(r"^using\s+[A-Za-z_][\w.]*\s*;[ \t]*(?:\r?\n|$)", t, re.M))
    pos = m[-1].end() if m else 0
    if m and not t[:pos].endswith("\n"):
        lines[0] = nl + lines[0]
    ins = "".join(l + nl for l in lines)
    return t[:pos] + ins + t[pos:], add


def mask_code(t):
    from .csharp import mask
    return mask(t)


def merge_usings(ctx, root=None, src_root=None):
    ctx.require_project()
    root = Path(root) if root else ctx.assets / "Scripts"
    src_root = Path(src_root) if src_root else ctx.notes / "il2csharp_out"
    by_rel, by_stem = _index(src_root) if src_root.is_dir() else ({}, {})
    files, added = 0, Counter()
    for p in Path(root).rglob("*.cs"):
        ctx.check_cancel()
        try:
            t, _ = read_text(p)
        except Exception:
            continue
        rel = str(p.relative_to(root)).lower().replace("\\", "/")
        src = by_rel.get(rel)
        st = None
        if src:
            try:
                st, _ = read_text(src)
            except Exception:
                st = None
        if "il2csharp" not in t and not st:
            continue                         # only touch files that got recovered bodies
        if "Hand-written" in t[:400]:
            continue                         # rewritten by hand: its usings are deliberate
        t2, add = merge_usings_text(t, st)
        if add:
            ctx.write_text(p, t2, "il2csharp_idioms")
            files += 1
            added.update(add)
    for k, v in added.most_common(12):
        ctx.log(f"    using {k}: {v}")
    ctx.ok(f"usings: added to {files} file(s)")
    return added


# ---------------------------------------------------------------------------------------------
# API stubs: replace a Cpp2IL/AssetRipper stub DLL (no real code, sometimes INVALID IL that crashes Mono when
# a serialized object of one of its types is created) with C# source that has the same types, fields and
# signatures, and bodies that never throw. Built from il2csharp output (run it with --only <Assembly>, no
# --publicize). Scene/prefab references to the DLL's scripts are then pointed at the new .cs files.
_STUB_SKIP_FILES = ("PrivateImplementationDetails", "UnitySourceGeneratedAssemblyMonoScriptTypes", "__SharedBodyStubs")
_RVA = re.compile(r"^[ \t]*// (?:RVA|Decompiled by|COMPILE-GATE).*\n", re.M)
_FIELD_OFFSET = re.compile(r";[ \t]*// (?:static @)?0x[0-9a-fA-F]+[ \t]*$", re.M)


def _out_params(header):
    m = re.search(r"\((.*)\)", header, re.S)
    if not m:
        return []
    return [re.split(r"\s+", p.strip())[-1] for p in m.group(1).split(",") if re.match(r"\s*out\s", p)]


def stub_source_text(t):
    """il2csharp type file -> compilable never-throwing stub. Returns new text."""
    from .csharp import method_bodies, mask, is_ctor_header
    t = _RVA.sub("", t)
    t = re.sub(r"^using static __SharedBodyStubs;\s*\n", "", t, flags=re.M)
    t = _FIELD_OFFSET.sub(";", t)
    t, _ = idioms_text(t)
    # Try*(…, ref T x) is how il2csharp spells `out`
    t = re.sub(r"(\bbool\s+Try\w*\s*(?:<[^>]*>)?\s*\([^)]*?)\bref\s+", r"\1out ", t)
    # drop compiler-generated nested types (async/iterator state machines, closures): the stub has no logic
    from .csharp import blocks, header_before
    code = mask(t)
    gen = []
    for o, c in blocks(code):
        h, hs = header_before(code, o)
        if re.search(r"\b(?:class|struct)\s+(?:_\w+_d__\d+(?:_\d+)?|__c\w*|_c__DisplayClass\w*)\b", h):
            gen.append((hs, c + 1))
    for s, e in sorted(gen, reverse=True):
        if not any(a < s and e < b for a, b in gen):
            t = t[:s] + t[e:]
    t = re.sub(r"^[ \t]*\[(?:AsyncStateMachine|IteratorStateMachine)\([^\]]*\)\][ \t]*\n", "", t, flags=re.M)
    meth = method_bodies(t)
    edits = []
    for key, (o, c, h) in meth.items():
        hh = re.sub(r"\[[^\]]*\]", " ", h).strip()
        name = key.split("/")[0]
        lines = [f"{p} = default;" for p in _out_params(hh)]
        if is_ctor_header(hh):
            body = t[o + 1:c].replace("\r\n", "\n")
            keep = [l.strip() for l in body.split("\n")
                    if re.match(r"\s*(?:this\.)?\w+\s*=\s*(?:-?[\d.]+f?|true|false|null|\"[^\"]*\"|new [\w.<>\[\], ]+\(\))\s*;\s*$", l)]
            lines = keep + lines
        elif name.endswith(".set") or name.endswith(".add") or name.endswith(".remove") or re.search(r"\bvoid\b", hh.split("(")[0]):
            pass
        elif re.search(r"\b(?:IEnumerator|IEnumerable)\b", hh.split("(")[0]) and "yield" not in t[o:c]:
            lines.append("yield break;")
        else:
            lines.append("return default;")
        ls = t.rfind("\n", 0, o) + 1
        ind = re.match(r"[ \t]*", t[ls:]).group(0)
        edits.append((o, c, "\n" + "".join(ind + "    " + l + "\n" for l in lines) + ind))
    for o, c, new in sorted(edits, reverse=True):
        t = t[:o + 1] + new + t[c:]
    return "// RipKit API stub (generated from il2csharp declarations): same API as the original assembly, no logic.\n" + t


def _new_guid():
    import uuid
    return uuid.uuid4().hex


def write_meta(path, guid, importer="MonoImporter"):
    if importer == "MonoImporter":
        meta = (f"fileFormatVersion: 2\nguid: {guid}\nMonoImporter:\n  externalObjects: {{}}\n  serializedVersion: 2\n"
                "  defaultReferences: []\n  executionOrder: 0\n  icon: {instanceID: 0}\n  userData: \n  assetBundleName: \n  assetBundleVariant: \n")
    elif importer == "folder":
        meta = f"fileFormatVersion: 2\nguid: {guid}\nfolderAsset: yes\nDefaultImporter:\n  externalObjects: {{}}\n  userData: \n  assetBundleName: \n  assetBundleVariant: \n"
    else:
        meta = f"fileFormatVersion: 2\nguid: {guid}\n{importer}:\n  externalObjects: {{}}\n  userData: \n  assetBundleName: \n  assetBundleVariant: \n"
    Path(str(path) + ".meta").write_text(meta, encoding="utf-8")


def build_api_stubs(ctx, il2csharp_out, assemblies, dest=None, extra_refs=()):
    """For each assembly name: generate stubs into Assets/Plugins/RipKitStubs/<asm>/, remap scene references from
    Assets/Plugins/<asm>.dll to the new scripts, quarantine the DLL. Returns {asm: (files, refs)}."""
    from .md4 import unity_file_id
    from .unityfiles import guid_of, rewrite_refs
    ctx.require_project()
    dest = Path(dest) if dest else ctx.assets / "Plugins" / "RipKitStubs"
    il2csharp_out = Path(il2csharp_out)
    ns_of_asm = {}
    for asm in assemblies:
        ns_of_asm[asm] = {m for f in (il2csharp_out / asm).rglob("*.cs")
                          for m in re.findall(r"^namespace\s+([\w.]+)", f.read_text(encoding="utf-8", errors="replace"), re.M)}
    result, ref_map, to_move = {}, {}, []
    for asm in assemblies:
        src_dir = il2csharp_out / asm
        dll = ctx.assets / "Plugins" / f"{asm}.dll"
        out = dest / asm
        out.mkdir(parents=True, exist_ok=True)
        files = 0
        types = {}
        uses = set()
        for f in sorted(src_dir.rglob("*.cs")):
            if any(s in f.name for s in _STUB_SKIP_FILES):
                continue
            text = stub_source_text(f.read_text(encoding="utf-8", errors="replace"))
            uses.update(re.findall(r"^using\s+([\w.]+)\s*;", text, re.M))
            target = out / f.name
            guid = _new_guid()
            target.write_text(text, encoding="utf-8")
            write_meta(target, guid)
            ns = (re.findall(r"^namespace\s+([\w.]+)", text, re.M) or [""])[0]
            types[(ns, f.stem)] = guid
            files += 1
        refs = [r for r in extra_refs if r != asm]   # assembly-to-assembly refs are added after all are generated
        asmdef = {"name": asm, "references": sorted(set(refs)), "includePlatforms": [], "excludePlatforms": [],
                  "allowUnsafeCode": True, "overrideReferences": False, "precompiledReferences": [], "autoReferenced": True,
                  "defineConstraints": [], "versionDefines": [], "noEngineReferences": False}
        import json as _json
        ad = out / f"{asm}.asmdef"
        ad.write_text(_json.dumps(asmdef, indent=4), encoding="utf-8")
        write_meta(ad, _new_guid(), "AssemblyDefinitionImporter")
        if dll.exists():
            dg = guid_of(dll)
            for (ns, cls), g in types.items():
                ref_map[(unity_file_id(ns, cls), dg)] = (11500000, g, 3)
            to_move.append(dll)
        result[asm] = files
        ctx.log(f"    {asm}: {files} stub file(s), refs {asmdef['references']}")
    # stub-to-stub references by type usage (namespaces are shared, e.g. DG.Tweening), cycles broken by weight
    names = {a: {p.stem for p in (dest / a).glob("*.cs")} for a in assemblies}
    texts = {a: "\n".join(p.read_text(encoding="utf-8") for p in (dest / a).glob("*.cs")) for a in assemblies}
    weight = {}
    for a in assemblies:
        for b in assemblies:
            if a != b:
                own = names[a]
                hits = sum(1 for n in names[b] - own if re.search(r"\b" + re.escape(n) + r"\b", texts[a]))
                if hits:
                    weight[(a, b)] = hits
    for (a, b), w in list(weight.items()):
        if (b, a) in weight and weight[(b, a)] >= w and (a, b) in weight:
            del weight[(a, b)]
    import json as _json
    for a in assemblies:
        ad = dest / a / f"{a}.asmdef"
        d = _json.loads(ad.read_text(encoding="utf-8"))
        d["references"] = sorted(set(d["references"]) | {b for (x, b) in weight if x == a})
        ad.write_text(_json.dumps(d, indent=4), encoding="utf-8")
        ctx.log(f"    {a} -> {d['references']}")
    f2, r2 = rewrite_refs(ctx, ref_map, "apistubs")
    for p in to_move:
        ctx.quarantine(p, "stub_dll_replaced")
    ctx.ok(f"API stubs: {sum(result.values())} file(s); {r2} scene/prefab reference(s) in {f2} file(s) repointed; {len(to_move)} DLL(s) quarantined")
    return result
