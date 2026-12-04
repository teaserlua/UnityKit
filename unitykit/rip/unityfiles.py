"""Helpers for Unity's on-disk formats: .meta GUIDs, YAML asset references, C# type indexes."""
import re
from pathlib import Path

from .context import read_text
from .md4 import unity_file_id

GUID_RE = re.compile(r"^guid:\s*([0-9a-f]{32})", re.M)
REF_RE = re.compile(r"\{fileID:\s*(-?\d+),\s*guid:\s*([0-9a-f]{32}),\s*type:\s*(\d+)\}")
NS_RE = re.compile(r"^\s*namespace\s+([\w.]+)", re.M)

YAML_EXTS = {
    ".unity", ".prefab", ".asset", ".mat", ".controller", ".overrideController", ".anim", ".playable",
    ".mixer", ".lighting", ".spriteatlas", ".signal", ".physicMaterial", ".physicsMaterial2D", ".mask",
    ".guiskin", ".fontsettings", ".renderTexture", ".cubemap", ".flare", ".terrainlayer", ".brush",
    ".preset", ".giparams", ".shadervariants",
}


def read_guid(meta_path):
    try:
        m = GUID_RE.search(Path(meta_path).read_text(encoding="utf-8", errors="replace"))
        return m.group(1) if m else None
    except Exception:
        return None


def guid_of(asset_path):
    return read_guid(str(asset_path) + ".meta")


def is_yaml(path):
    try:
        with open(path, "rb") as f:
            return f.read(5) == b"%YAML"
    except Exception:
        return False


def yaml_assets(assets_dir):
    """Every text-serialized asset under Assets (the files that can hold references)."""
    for p in Path(assets_dir).rglob("*"):
        if p.suffix in YAML_EXTS and p.is_file() and is_yaml(p):
            yield p


def rewrite_guids(ctx, mapping, topic, extra_files=()):
    """Replace every reference to an old GUID with a new one across all YAML assets.
    mapping: {old_guid: new_guid}. Returns (files_changed, refs_changed)."""
    if not mapping:
        return 0, 0
    rx = re.compile(r"guid:\s*(" + "|".join(re.escape(g) for g in mapping) + r")\b")
    files = refs = 0
    for p in list(yaml_assets(ctx.assets)) + [Path(f) for f in extra_files]:
        ctx.check_cancel()
        try:
            t, _ = read_text(p)
        except Exception:
            continue
        n = [0]

        def sub(m):
            n[0] += 1
            return "guid: " + mapping[m.group(1)]
        t2 = rx.sub(sub, t)
        if n[0]:
            ctx.write_text(p, t2, topic)
            files += 1
            refs += n[0]
    return files, refs


def rewrite_refs(ctx, mapping, topic):
    """Replace exact {fileID, guid} pairs. mapping: {(fileID:int, guid): (newFileID:int, newGuid, newType:int)}."""
    if not mapping:
        return 0, 0
    guids = {g for (_, g) in mapping}
    files = refs = 0
    for p in yaml_assets(ctx.assets):
        ctx.check_cancel()
        try:
            t, _ = read_text(p)
        except Exception:
            continue
        if not any(g in t for g in guids):
            continue
        n = [0]

        def sub(m):
            key = (int(m.group(1)), m.group(2))
            if key in mapping:
                n[0] += 1
                fid, g, ty = mapping[key]
                return "{fileID: %d, guid: %s, type: %d}" % (fid, g, ty)
            return m.group(0)
        t2 = REF_RE.sub(sub, t)
        if n[0]:
            ctx.write_text(p, t2, topic)
            files += 1
            refs += n[0]
    return files, refs


def cs_type_index(root, skip_editor=True):
    """{(namespace, ClassName): guid} for every .cs under root (Unity ties a script asset to its file name)."""
    idx = {}
    root = Path(root)
    for cs in root.rglob("*.cs"):
        parts = {x.lower() for x in cs.relative_to(root).parts}
        if skip_editor and ("editor" in parts or "tests" in parts):
            continue
        g = guid_of(cs)
        if not g:
            continue
        try:
            t, _ = read_text(cs)
        except Exception:
            continue
        m = NS_RE.search(t)
        idx[(m.group(1) if m else "", cs.stem)] = g
    return idx


def dll_script_file_id(namespace, name):
    """fileID Unity uses for a MonoScript that lives inside a DLL."""
    return unity_file_id(namespace, name)


def find_package_dirs(project, unity_exe=None):
    """Package roots Unity resolved for this project: Library/PackageCache, embedded Packages/, built-ins."""
    project = Path(project)
    roots = []
    for base in [project / "Library" / "PackageCache", project / "Packages"]:
        if base.is_dir():
            roots += [p for p in base.iterdir() if p.is_dir()]
    if unity_exe:
        bi = Path(unity_exe).parent / "Data" / "Resources" / "PackageManager" / "BuiltInPackages"
        if bi.is_dir():
            roots += [p for p in bi.iterdir() if p.is_dir()]
    return roots


def asmdefs(package_root):
    """{assembly name: asmdef folder} inside a package."""
    import json
    out = {}
    for a in Path(package_root).rglob("*.asmdef"):
        try:
            name = json.loads(read_text(a)[0]).get("name")
        except Exception:
            m = re.search(r'"name"\s*:\s*"([^"]+)"', read_text(a)[0])
            name = m.group(1) if m else None
        if name:
            out[name] = a.parent
    return out
