"""Repairs a Unity project exported by AssetRipper so it opens in the Editor with far fewer errors.

What AssetRipper leaves behind, and what is done about it:

  * Unity's packages (URP, uGUI/TextMeshPro, Input System, Cinemachine, ...) come out as loose DLLs in Assets/Plugins and
    are missing from Packages/manifest.json: no package editors, URP shaders that can't compile (pink), and duplicate
    assemblies once a package is added by hand. -> the DLLs are removed, the packages are added to the manifest, and
    every component that pointed into a DLL is pointed at the package's own script (same class, the package's GUID).
  * Shaders that belong to a package (URP Lit, TextMeshPro SDF, ...) are exported as copies, often broken. -> materials
    are pointed at the package's shader (or Unity's built-in one) and the copy is deleted. TextMeshPro's Essential
    Resources are imported the way the Editor would.
  * Prefabs, materials and other assets that reference objects inside a scene make the Editor loop on
    "Do not use ReadObjectThreaded on scene objects!" until it crashes. -> those references are cleared.
  * Netcode for GameObjects: decompiled scripts override its generated members with the wrong access modifier
    (error CS0507). -> fixed in the source.
  * Decompiled code that needs 'unsafe' -> allowed for the project.

    python -m unitykit.projectfix <project folder> [--keep-dll <package id>...] [--dry-run]

Nothing outside the project is changed. Package sources are downloaded once from Unity's registry (or read from a
local Unity Editor install) into %USERPROFILE%/.unitykit/upm and only read."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import struct
import sys
import tarfile
import urllib.parse
import urllib.request
from pathlib import Path

REGISTRY = "https://packages.unity.com"
CACHE = Path(os.environ.get("USERPROFILE") or Path.home()) / ".unitykit" / "upm"
if not CACHE.exists() and CACHE.parents[1].joinpath(".unitywasm", "upm").is_dir():   # moved over from the old name, once
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.parents[1].joinpath(".unitywasm", "upm").rename(CACHE)
    except OSError:
        CACHE = CACHE.parents[1] / ".unitywasm" / "upm"
BUILTIN_GUID = "0000000000000000f000000000000000"

# package id -> assembly names it builds (a DLL with one of these names in Assets/Plugins belongs to it).
# scripts=False: no components in it, so its source isn't needed. core=True: ships inside the Editor (Unity 2021+),
# so the version is the Editor's own.
PACKAGES = {
    "com.unity.render-pipelines.universal": dict(core=True, scripts=True, asm=[
        "Unity.RenderPipelines.Universal.Runtime", "Unity.RenderPipelines.Universal.2D.Runtime", "Unity.RenderPipelines.Universal.Shaders",
        "Unity.RenderPipeline.Universal.ShaderLibrary", "Unity.RenderPipelines.Universal.Config.Runtime"]),
    "com.unity.render-pipelines.core": dict(core=True, scripts=True, asm=[
        "Unity.RenderPipelines.Core.Runtime", "Unity.RenderPipelines.Core.Runtime.Shared", "Unity.RenderPipelines.Core.ShaderLibrary",
        "Unity.RenderPipelines.GPUDriven.Runtime", "Unity.Rendering.LightTransport.Runtime"]),
    "com.unity.shadergraph": dict(core=True, scripts=False, asm=["Unity.RenderPipelines.ShaderGraph.ShaderGraphLibrary"]),
    "com.unity.ugui": dict(core=True, scripts=True, asm=["UnityEngine.UI", "Unity.TextMeshPro"]),
    "com.unity.inputsystem": dict(scripts=True, asm=["Unity.InputSystem", "Unity.InputSystem.ForUI"]),
    "com.unity.cinemachine": dict(scripts=True, asm=["Unity.Cinemachine", "Cinemachine"]),
    "com.unity.ai.navigation": dict(scripts=True, asm=["Unity.AI.Navigation"]),
    "com.unity.animation.rigging": dict(scripts=True, asm=["Unity.Animation.Rigging", "Unity.Animation.Rigging.DocCodeExamples"]),
    "com.unity.timeline": dict(scripts=True, asm=["Unity.Timeline"]),
    "com.unity.postprocessing": dict(scripts=True, asm=["Unity.Postprocessing.Runtime"]),
    "com.unity.splines": dict(scripts=True, asm=["Unity.Splines"]),          # a dependency of Cinemachine 3
    "com.unity.mathematics": dict(scripts=False, asm=["Unity.Mathematics"]),
    "com.unity.burst": dict(scripts=False, asm=["Unity.Burst", "Unity.Burst.Unsafe"]),
    "com.unity.collections": dict(scripts=False, asm=["Unity.Collections", "Unity.Collections.LowLevel.ILSupport"]),
}
# left as DLLs unless asked: their code generators would run a second time over already-generated decompiled code
KEEP_DLL = {"com.unity.netcode.gameobjects"}

# Editor-bundled versions of the core packages, by Editor version (Unity upgrades a lower one to its own)
CORE_VERSIONS = [
    ("6000.2", {"srp": "17.2.0", "com.unity.ugui": "2.0.0"}),
    ("6000.1", {"srp": "17.1.0", "com.unity.ugui": "2.0.0"}),
    ("6000.0", {"srp": "17.0.3", "com.unity.ugui": "2.0.0"}),
    ("2023.2", {"srp": "16.0.6", "com.unity.ugui": "2.0.0"}),
    ("2022.3", {"srp": "14.0.11", "com.unity.ugui": "1.0.0"}),
    ("2021.3", {"srp": "12.1.15", "com.unity.ugui": "1.0.0"}),
    ("2020.3", {"srp": "10.10.1", "com.unity.ugui": "1.0.0"}),
    ("2019.4", {"srp": "7.7.1", "com.unity.ugui": "1.0.0"}),
]
# before 2023.2, TextMeshPro is a package of its own (com.unity.textmeshpro, same script GUIDs)
TMP_VERSIONS = [("2022.3", "3.0.9"), ("2021.3", "3.0.9"), ("2020.3", "3.0.9"), ("2019.4", "2.1.6")]
# Unity's built-in shaders (unity_builtin_extra), by name -> fileID
BUILTIN_SHADERS = {"Standard": 46, "UI/Default": 10770, "Sprites/Default": 10753}

YAML_EXT = {".unity", ".prefab", ".asset", ".mat", ".controller", ".overridecontroller", ".anim", ".playable", ".mask",
            ".physicmaterial", ".physicsmaterial2d", ".lighting", ".rendertexture", ".flare", ".cubemap", ".spriteatlas",
            ".guiskin", ".fontsettings", ".mixer", ".signal", ".terrainlayer", ".brush", ".preset", ".giparams"}
REF = re.compile(rb"\{fileID: (-?\d+), guid: ([0-9a-f]{32}), type: (\d)\}")


# ---- Unity's script fileID for a class inside a DLL: MD4("s\0\0\0" + namespace + name), first 4 bytes ----
def _md4(data: bytes) -> bytes:
    def f(x, y, z): return (x & y) | (~x & z)
    def g(x, y, z): return (x & y) | (x & z) | (y & z)
    def h(x, y, z): return x ^ y ^ z
    def rol(v, s): v &= 0xFFFFFFFF; return ((v << s) | (v >> (32 - s))) & 0xFFFFFFFF
    msg = data + b"\x80" + b"\0" * ((55 - len(data)) % 64) + struct.pack("<Q", len(data) * 8)
    a, b, c, d = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476
    for off in range(0, len(msg), 64):
        X = struct.unpack("<16I", msg[off:off + 64])
        aa, bb, cc, dd = a, b, c, d
        for i in range(16):
            k, s = i, (3, 7, 11, 19)[i % 4]
            if i % 4 == 0: a = rol(a + f(b, c, d) + X[k], s)
            elif i % 4 == 1: d = rol(d + f(a, b, c) + X[k], s)
            elif i % 4 == 2: c = rol(c + f(d, a, b) + X[k], s)
            else: b = rol(b + f(c, d, a) + X[k], s)
        for i in range(16):
            k, s = (i % 4) * 4 + i // 4, (3, 5, 9, 13)[i % 4]
            if i % 4 == 0: a = rol(a + g(b, c, d) + X[k] + 0x5A827999, s)
            elif i % 4 == 1: d = rol(d + g(a, b, c) + X[k] + 0x5A827999, s)
            elif i % 4 == 2: c = rol(c + g(d, a, b) + X[k] + 0x5A827999, s)
            else: b = rol(b + g(c, d, a) + X[k] + 0x5A827999, s)
        for i in range(16):
            k, s = (0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15)[i], (3, 9, 11, 15)[i % 4]
            if i % 4 == 0: a = rol(a + h(b, c, d) + X[k] + 0x6ED9EBA1, s)
            elif i % 4 == 1: d = rol(d + h(a, b, c) + X[k] + 0x6ED9EBA1, s)
            elif i % 4 == 2: c = rol(c + h(d, a, b) + X[k] + 0x6ED9EBA1, s)
            else: b = rol(b + h(c, d, a) + X[k] + 0x6ED9EBA1, s)
        a, b, c, d = (a + aa) & 0xFFFFFFFF, (b + bb) & 0xFFFFFFFF, (c + cc) & 0xFFFFFFFF, (d + dd) & 0xFFFFFFFF
    return struct.pack("<4I", a, b, c, d)


def script_file_id(namespace: str, name: str) -> int:
    return struct.unpack("<i", _md4(b"s\0\0\0" + (namespace + name).encode("utf-8"))[:4])[0]


def _vkey(v):
    return [int(x) if x.isdigit() else -1 for x in re.split(r"[.\-]", v.split("-")[0])]


def _editor_version(project):
    t = (project / "ProjectSettings" / "ProjectVersion.txt").read_text(errors="replace")
    return re.search(r"m_EditorVersion: (\S+)", t).group(1)


def _editor_install(ver):
    """a local Unity Editor of that version (its bundled packages are the exact ones)"""
    bases = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Unity" / "Hub" / "Editor", Path(r"C:\Program Files\Unity\Editor")]
    try:
        from .webgl import editor_roots, installed_editors
        bases += editor_roots()
        exe = installed_editors().get(ver)          # also an Editor set by hand in Settings
        if exe:
            bases.append(Path(exe).parent.parent.parent)
    except Exception:
        pass
    for base in bases:
        p = base / ver / "Editor" / "Data" / "Resources" / "PackageManager" / "BuiltInPackages"
        if p.is_dir():
            return p
    return None


def _registry_versions(pkg):
    with urllib.request.urlopen(f"{REGISTRY}/{pkg}", timeout=60) as r:
        return json.load(r)["versions"]


def _pick_version(versions, editor):
    """newest release that supports this Editor (no previews unless that's all there is)"""
    ek = _vkey(editor.split("f")[0].split("b")[0].split("a")[0])
    ok = [v for v, m in versions.items() if _vkey(m.get("unity", "0")) <= ek[:2]]
    rel = [v for v in ok if "-" not in v] or ok or list(versions)
    return max(rel, key=_vkey)


def package_source(pkg, editor, log=print):
    """folder with the package's files: the Editor's bundled copy if installed, else downloaded from the registry"""
    inst = _editor_install(editor)
    if inst and (inst / pkg).is_dir():
        return inst / pkg, None
    vers = _registry_versions(pkg)
    v = _pick_version(vers, editor)
    dest = CACHE / f"{pkg}@{v}"
    if not (dest / "package.json").exists():
        log(f"  downloading {pkg} {v} (for its GUIDs)")
        with urllib.request.urlopen(vers[v]["dist"]["tarball"], timeout=600) as r:
            blob = r.read()
        tmp = dest.with_suffix(".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as t:
            t.extractall(tmp, filter="data")
        shutil.rmtree(dest, ignore_errors=True)
        (tmp / "package").rename(dest)
        shutil.rmtree(tmp, ignore_errors=True)
    return dest, v


def _guid_of(meta: Path):
    try:
        m = re.search(rb"guid: ([0-9a-f]{32})", meta.read_bytes()[:400])
        return m.group(1).decode() if m else None
    except OSError:
        return None


NS = re.compile(r"^\s*namespace\s+([\w.]+)", re.M)


def package_scripts(src: Path):
    """script fileID (as a DLL would have it) -> the package script's GUID, for every class named like its file"""
    out = {}
    for cs in src.rglob("*.cs"):
        if "Editor" in cs.relative_to(src).parts or "Tests" in cs.relative_to(src).parts:
            continue
        g = _guid_of(cs.with_name(cs.name + ".meta"))
        if not g:
            continue
        text = cs.read_text(encoding="utf-8", errors="replace")
        name = cs.stem
        if not re.search(r"\b(class|struct)\s+" + re.escape(name) + r"\b", text):
            continue
        # the namespace around the class (the last one opened before it)
        pos = re.search(r"\b(class|struct)\s+" + re.escape(name) + r"\b", text).start()
        nss = [m.group(1) for m in NS.finditer(text[:pos])]
        out[script_file_id(nss[-1] if nss else "", name)] = g
    return out


GRAPHICS_REPO = "Unity-Technologies/Graphics"


def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "unitykit-projectfix", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def graphics_repo_scripts(pkg, editor, wanted, namespaces, log=print):
    """URP/Core/ShaderGraph for Unity 2021+ ship inside the Editor and aren't in the registry; Unity's Graphics repository
    has the same files (with their .meta) on a branch per Editor version. Only the scripts whose fileID is wanted are
    looked up: by file name (the class Unity takes from a script file) and the namespaces the package uses."""
    branch = ".".join(editor.split(".")[:2]) + "/staging"
    cache = CACHE / f"github-{pkg}@{branch.replace('/', '_')}.json"
    known = json.loads(cache.read_text()) if cache.exists() else {}
    found = {int(k): v for k, v in known.items() if int(k) in wanted}
    missing = set(wanted) - set(found)
    if not missing:
        return found
    try:
        top = _get_json(f"https://api.github.com/repos/{GRAPHICS_REPO}/contents/Packages?ref={urllib.parse.quote(branch)}")
        sha = next(d["sha"] for d in top if d["name"] == pkg)
        tree = _get_json(f"https://api.github.com/repos/{GRAPHICS_REPO}/git/trees/{sha}?recursive=1")["tree"]
    except Exception as e:                      # offline, rate-limited, or no such branch: keep what we have
        log(f"  (Graphics repository not reachable for {pkg} {branch}: {e})")
        return found
    for t in tree:
        p = t["path"]
        if not p.endswith(".cs") or "Editor/" in p or "Tests/" in p:
            continue
        stem = p.rsplit("/", 1)[-1][:-3]
        for ns in namespaces:
            fid = script_file_id(ns, stem)
            if fid in missing:
                url = f"https://raw.githubusercontent.com/{GRAPHICS_REPO}/{branch}/Packages/{pkg}/{p}.meta"
                try:
                    with urllib.request.urlopen(url, timeout=60) as r:
                        m = re.search(rb"guid: ([0-9a-f]{32})", r.read())
                    if m:
                        found[fid] = known[str(fid)] = m.group(1).decode()
                        missing.discard(fid)
                except OSError:
                    pass
    CACHE.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(known))
    return found


def package_namespaces(src: Path):
    out = {""}
    for cs in src.rglob("*.cs"):
        out.update(m.group(1) for m in NS.finditer(cs.read_text(encoding="utf-8", errors="replace")))
    return out


SHADER_NAME = re.compile(rb'^\s*Shader\s+"([^"]+)"', re.M)


def package_shaders(src: Path):
    out = {}
    for sh in src.rglob("*.shader"):
        m = SHADER_NAME.search(sh.read_bytes()[:4000])
        g = _guid_of(sh.with_name(sh.name + ".meta"))
        if m and g:
            out[m.group(1).decode(errors="replace")] = g
    return out


def import_unitypackage(pkg_file: Path, project: Path, log=print):
    """what the Editor's 'Import Package' does: each entry's asset and .meta at its recorded path"""
    n = 0
    with tarfile.open(pkg_file, "r:gz") as t:
        items = {}
        for m in t.getmembers():
            parts = m.name.strip("./").split("/")
            if len(parts) == 2 and m.isfile():
                items.setdefault(parts[0], {})[parts[1]] = m
        for guid, f in items.items():
            if "pathname" not in f:
                continue
            rel = t.extractfile(f["pathname"]).read().decode("utf-8").splitlines()[0].strip()
            dest = (project / rel).resolve()
            if not str(dest).startswith(str(project.resolve())):
                continue
            if "asset" in f:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not dest.exists():
                    dest.write_bytes(t.extractfile(f["asset"]).read())
                    n += 1
            if "asset.meta" in f:
                meta = dest.with_name(dest.name + ".meta")
                meta.parent.mkdir(parents=True, exist_ok=True)
                if not meta.exists():
                    meta.write_bytes(t.extractfile(f["asset.meta"]).read())
    log(f"  imported {n} files from {pkg_file.name}")
    return n


def _yaml_files(project):
    for root in (project / "Assets", project / "ProjectSettings"):
        for p in root.rglob("*"):
            if p.suffix.lower() in YAML_EXT and p.is_file():
                yield p


def fix(project, keep_dll=(), dry_run=False, log=print):
    project = Path(project).resolve()
    assets = project / "Assets"
    if not assets.is_dir():
        raise SystemExit(f"{project}: no Assets folder (is this an exported project?)")
    editor = _editor_version(project)
    log(f"project {project} (Unity {editor})")
    report = []

    # every asset's GUID and path
    by_guid = {}
    for meta in assets.rglob("*.meta"):
        g = _guid_of(meta)
        if g:
            by_guid[g] = meta.with_name(meta.name[:-5])
    log(f"  {len(by_guid)} assets")

    # ---- 1. packages exported as DLLs -> real packages ----
    keep = set(KEEP_DLL) | set(keep_dll)
    dll_pkg = {a.lower(): p for p, info in PACKAGES.items() for a in info["asm"]}
    dlls = {}                                 # package -> [(dll path, guid)]
    for g, p in by_guid.items():
        if p.suffix.lower() == ".dll":
            pkg = dll_pkg.get(p.stem.lower())
            if pkg and pkg not in keep:
                dlls.setdefault(pkg, []).append((p, g))
    remap = {}                                # (dll guid, fileID) -> new reference
    shader_guid = {}                          # shader name -> GUID that should be used
    ems = editor.split(".")
    core = next((v for pre, v in CORE_VERSIONS if editor.startswith(pre)), CORE_VERSIONS[0][1])
    if _vkey(editor)[:2] < [2023, 2]:
        tmp_ver = next((v for pre, v in TMP_VERSIONS if editor.startswith(pre)), "2.1.6" if _vkey(editor)[0] < 2020 else "3.0.9")
        core = {**core, "com.unity.ugui": "1.0.0"}
    else:
        tmp_ver = None
    manifest_add, srcs = {}, {}
    for pkg, files in sorted(dlls.items()):
        info = PACKAGES[pkg]
        if info.get("core"):
            ver = core.get(pkg) or core["srp"]
        else:
            ver = _pick_version(_registry_versions(pkg), editor)
        manifest_add[pkg] = ver
        if info["scripts"] or pkg.startswith("com.unity.render-pipelines") or pkg == "com.unity.ugui":
            src, got = package_source(pkg, editor, log)
            srcs[pkg] = src
            ids = package_scripts(src)
            if pkg == "com.unity.ugui":
                # TextMeshPro's classes kept the GUIDs of the old com.unity.textmeshpro package when it moved into uGUI;
                # newer uGUI builds moved some of them (TMP_FontAsset...), so the old package fills the gaps
                try:
                    tmp_src, _ = package_source("com.unity.textmeshpro", "2022.3.0f1", log)
                    for k, v in package_scripts(tmp_src).items():
                        ids.setdefault(k, v)
                except Exception as e:
                    log(f"  (com.unity.textmeshpro not available: {e})")
            for _, dg in files:
                for fid, pg in ids.items():
                    remap[(dg, fid)] = b"{fileID: 11500000, guid: %s, type: 3}" % pg.encode()
            shader_guid.update(package_shaders(src))
            if pkg == "com.unity.ugui":
                ess = next(src.rglob("TMP Essential Resources.unitypackage"), None)
                if tmp_ver and any(p.stem.lower() == "unity.textmeshpro" for p, _ in files):
                    manifest_add["com.unity.textmeshpro"] = tmp_ver
                    try:
                        tsrc, _ = package_source("com.unity.textmeshpro", editor, log)
                        ess = next(tsrc.rglob("TMP Essential Resources.unitypackage"), None) or ess
                    except Exception as e:
                        log(f"  (com.unity.textmeshpro {tmp_ver} not available: {e})")
                if ess and not dry_run and not (assets / "TextMesh Pro").exists():
                    import_unitypackage(ess, project, log)
                    for sh in (assets / "TextMesh Pro").rglob("*.shader"):
                        m = SHADER_NAME.search(sh.read_bytes()[:4000])
                        g = _guid_of(sh.with_name(sh.name + ".meta"))
                        if m and g:
                            shader_guid[m.group(1).decode()] = g
                            by_guid[g] = sh
        report.append(f"package {pkg} {ver}: replaces {', '.join(p.name for p, _ in files)}")
    log(f"  packages: {', '.join(f'{k} {v}' for k, v in manifest_add.items()) or 'none found as DLLs'}")

    # classes the project uses that the downloaded package version lacks (newer than the registry's copy): look them
    # up in Unity's Graphics repository at this Editor's branch
    dll_guids = {g for files in dlls.values() for _, g in files}
    used = set()
    for f in _yaml_files(project):
        data = f.read_bytes()
        for m in REF.finditer(data):
            if m.group(2).decode() in dll_guids:
                used.add((m.group(2).decode(), int(m.group(1))))
    for pkg, files in dlls.items():
        if not (PACKAGES[pkg].get("core") and pkg in srcs and pkg != "com.unity.ugui"):
            continue
        gs = {g for _, g in files}
        want = {fid for g, fid in used if g in gs and (g, fid) not in remap}
        if not want:
            continue
        got = graphics_repo_scripts(pkg, editor, want, package_namespaces(srcs[pkg]), log)
        for g in gs:
            for fid, pg in got.items():
                remap[(g, fid)] = b"{fileID: 11500000, guid: %s, type: 3}" % pg.encode()
        if got:
            log(f"  {pkg}: {len(got)} newer classes found in Unity's Graphics repository")

    # ---- 2. exported copies of package / built-in shaders -> the real ones ----
    shader_remap, dup_shaders = {}, []
    for g, p in by_guid.items():
        if p.suffix.lower() != ".shader" or not p.exists():
            continue
        if "TextMesh Pro" in p.parts:
            continue
        m = SHADER_NAME.search(p.read_bytes()[:4000])
        if not m:
            continue
        name = m.group(1).decode(errors="replace")
        if name in shader_guid and shader_guid[name] != g:
            shader_remap[g] = b"{fileID: 4800000, guid: %s, type: 3}" % shader_guid[name].encode()
            dup_shaders.append(p)
        elif name in BUILTIN_SHADERS:
            shader_remap[g] = b"{fileID: %d, guid: %s, type: 0}" % (BUILTIN_SHADERS[name], BUILTIN_GUID.encode())
            dup_shaders.append(p)
    log(f"  shaders: {len(dup_shaders)} exported copies replaced by the package's or Unity's own")

    # ---- 3. one pass over every YAML asset ----
    scenes = {g for g, p in by_guid.items() if p.suffix.lower() == ".unity"}
    stats = dict(scripts=0, unmapped=0, shaders=0, scene_refs=0, files=0)
    unmapped = set()
    for f in _yaml_files(project):
        data = f.read_bytes()
        if not data.startswith(b"%YAML"):
            continue
        is_scene = f.suffix.lower() == ".unity"
        changed = [False]

        def sub(m):
            fid, guid, typ = int(m.group(1)), m.group(2).decode(), m.group(3)
            if guid in dll_guids:
                new = remap.get((guid, fid))
                if new:
                    stats["scripts"] += 1; changed[0] = True
                    return new
                stats["unmapped"] += 1
                unmapped.add((by_guid[guid].name, fid))
                return m.group(0)
            if guid in shader_remap and fid == 4800000:
                stats["shaders"] += 1; changed[0] = True
                return shader_remap[guid]
            if guid in scenes and not is_scene:
                stats["scene_refs"] += 1; changed[0] = True
                return b"{fileID: 0}"
            return m.group(0)
        new = REF.sub(sub, data)
        if changed[0]:
            stats["files"] += 1
            if not dry_run:
                f.write_bytes(new)
    log(f"  references: {stats['scripts']} components moved to package scripts, {stats['shaders']} materials to real shaders, "
        f"{stats['scene_refs']} scene references cut from assets ({stats['files']} files changed)")
    if unmapped:
        report.append(f"{stats['unmapped']} references to {len(unmapped)} package classes with no match in the package "
                      f"version used (newer classes); they show as Missing Script: " +
                      ", ".join(f"{n}:{fid}" for n, fid in sorted(unmapped)[:20]))

    # ---- 4. remove the DLLs and the duplicate shaders, add the packages ----
    if not dry_run:
        for files in dlls.values():
            for p, _ in files:
                for x in (p, p.with_name(p.name + ".meta")):
                    if x.exists():
                        x.unlink()
        for p in dup_shaders:
            for x in (p, p.with_name(p.name + ".meta")):
                if x.exists():
                    x.unlink()
        mf = project / "Packages" / "manifest.json"
        man = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {"dependencies": {}}
        for k, v in manifest_add.items():
            man["dependencies"].setdefault(k, v)
        mf.parent.mkdir(exist_ok=True)
        mf.write_text(json.dumps(man, indent=2) + "\n", encoding="utf-8")

    # ---- 5. scripts: Netcode's generated members, unsafe code ----
    fixed_cs = 0
    ngo = re.compile(r"\bprotected override (\w+(?:<[^>]*>)?\s+__(?:getTypeName|initializeVariables|initializeRpcs)\s*\()")
    for cs in assets.rglob("*.cs"):
        t = cs.read_text(encoding="utf-8", errors="replace")
        t2 = ngo.sub(r"protected internal override \1", t)
        if t2 != t:
            fixed_cs += 1
            if not dry_run:
                cs.write_text(t2, encoding="utf-8")
    if fixed_cs:
        report.append(f"Netcode generated members: access fixed in {fixed_cs} scripts (CS0507)")
    if not dry_run:
        ps = project / "ProjectSettings" / "ProjectSettings.asset"
        if ps.exists():
            t = ps.read_text(encoding="utf-8", errors="replace")
            ps.write_text(re.sub(r"allowUnsafeCode: 0", "allowUnsafeCode: 1", t), encoding="utf-8")
        rsp = assets / "csc.rsp"
        if not rsp.exists():
            rsp.write_text("-unsafe\n-nowarn:0618,0414,0649,0169\n", encoding="utf-8")

    report[:0] = [f"components moved to package scripts: {stats['scripts']}",
                  f"materials moved to real shaders: {stats['shaders']} ({len(dup_shaders)} duplicate shaders removed)",
                  f"scene references cut from prefabs/assets: {stats['scene_refs']}"]
    if not dry_run:
        (project / "UNITYKIT_FIXES.txt").write_text("Repairs made by UnityKit projectfix\n\n" + "\n".join(f"- {r}" for r in report) + "\n",
                                                     encoding="utf-8")
    for r in report:
        log("  - " + r)
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description="repair a Unity project exported by AssetRipper")
    ap.add_argument("project")
    ap.add_argument("--keep-dll", action="append", default=[], help="package id to leave as DLLs")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    fix(a.project, a.keep_dll, a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
