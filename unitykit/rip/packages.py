"""Swap exported copies of Unity package code for the real packages (phase 2 of the guide).

AssetRipper exports package assemblies (Unity.TextMeshPro, UnityEngine.UI, Unity.InputSystem, Cinemachine, ...)
either as decompiled scripts in Assets/Scripts/<Assembly>/ or as stripped DLLs in Assets/Plugins/.
Both cause duplicate types and weird breakage once the real package is installed.

plan   lists every exported assembly that matches an installed package's asmdef (no version table needed -
       it reads Library/PackageCache, so open the project in Unity once with the packages added)
apply  rewrites every scene/prefab/asset reference from the exported script to the package script
       (script folder: by namespace+class; DLL: by Unity's MD4 fileID), then quarantines the copy.
"""
import re
from pathlib import Path

from .build import find_unity
from .context import read_text
from .unityfiles import asmdefs, cs_type_index, find_package_dirs, guid_of, rewrite_guids, rewrite_refs, NS_RE
from .md4 import unity_file_id

# assembly -> package id, to suggest what to add to Packages/manifest.json
KNOWN = {
    "Unity.TextMeshPro": "com.unity.textmeshpro (or com.unity.ugui on Unity 6)",
    "UnityEngine.UI": "com.unity.ugui",
    "Unity.InputSystem": "com.unity.inputsystem",
    "Unity.Postprocessing.Runtime": "com.unity.postprocessing",
    "Unity.RenderPipelines.Universal.Runtime": "com.unity.render-pipelines.universal",
    "Unity.RenderPipelines.Core.Runtime": "com.unity.render-pipelines.core",
    "Cinemachine": "com.unity.cinemachine (2.x)",
    "Unity.Cinemachine": "com.unity.cinemachine (3.x)",
    "Unity.Timeline": "com.unity.timeline",
    "Unity.Addressables": "com.unity.addressables",
    "Unity.ResourceManager": "com.unity.addressables",
    "Unity.Localization": "com.unity.localization",
    "Unity.Mathematics": "com.unity.mathematics",
    "Unity.Burst": "com.unity.burst",
    "Unity.Collections": "com.unity.collections",
    "Unity.AI.Navigation": "com.unity.ai.navigation",
    "Unity.Splines": "com.unity.splines",
    "Unity.VisualEffectGraph.Runtime": "com.unity.visualeffectgraph",
    "Newtonsoft.Json": "com.unity.nuget.newtonsoft-json",
    "Unity.ProBuilder": "com.unity.probuilder",
    "Unity.Animation.Rigging": "com.unity.animation.rigging",
    "Unity.2D.Animation.Runtime": "com.unity.2d.animation",
    "Unity.2D.SpriteShape.Runtime": "com.unity.2d.spriteshape",
    "Unity.2D.Tilemap.Extras": "com.unity.2d.tilemap.extras",
}


def _exported(ctx):
    a = ctx.assets
    scripts = {p.name: p for p in (a / "Scripts").iterdir() if p.is_dir()} if (a / "Scripts").is_dir() else {}
    dlls = {p.stem: p for p in (a / "Plugins").rglob("*.dll")} if (a / "Plugins").is_dir() else {}
    return scripts, dlls


def plan(ctx):
    ctx.require_project()
    try:
        exe = find_unity(ctx)
    except Exception:
        exe = None
    installed = {}
    for root in find_package_dirs(ctx.project, exe):
        for name, folder in asmdefs(root).items():
            if "Editor" in name or "Tests" in name:
                continue
            installed.setdefault(name, (root, folder))
    scripts, dlls = _exported(ctx)
    matches = []
    suggest = []
    for asm in sorted(set(scripts) | set(dlls)):
        if asm in installed:
            matches.append((asm, scripts.get(asm), dlls.get(asm), installed[asm]))
        elif asm in KNOWN:
            suggest.append((asm, KNOWN[asm]))
    if matches:
        ctx.log(f"  {len(matches)} exported assembl{'y' if len(matches) == 1 else 'ies'} can be swapped for installed packages:")
        for asm, s, d, (root, folder) in matches:
            ctx.log(f"    {asm:<42} -> {root.name}  ({'scripts' if s else ''}{' + ' if s and d else ''}{'dll' if d else ''})")
    else:
        ctx.log("  Nothing to swap yet.")
    if suggest:
        ctx.log("  Add these packages in Unity (Window > Package Manager), open the project once, then run this again:")
        for asm, pkg in suggest:
            ctx.log(f"    {asm:<42} -> {pkg}")
    if not installed:
        ctx.warn("Library/PackageCache not found - open the project in Unity once so packages resolve")
    return matches


def apply(ctx, matches=None):
    """One pass over the assets for every assembly at once (big projects have thousands of prefabs)."""
    matches = plan(ctx) if matches is None else matches
    guid_map, ref_map, to_move = {}, {}, []
    for asm, sdir, dll, (root, folder) in matches:
        ctx.check_cancel()
        pkg_idx = cs_type_index(folder)
        by_name = {}
        for (ns, cls), g in pkg_idx.items():
            by_name.setdefault(cls, []).append(g)
        if sdir:
            miss = 0
            for (ns, cls), g in cs_type_index(sdir, skip_editor=False).items():
                tgt = pkg_idx.get((ns, cls)) or (by_name[cls][0] if len(by_name.get(cls, [])) == 1 else None)
                if tgt:
                    guid_map[g] = tgt
                else:
                    miss += 1
            ctx.log(f"    {asm}: scripts mapped ({miss} without a package twin)")
            to_move.append((sdir, "package_script_copies"))
        if dll:
            dg = guid_of(dll)
            if dg:
                for (ns, cls), g in pkg_idx.items():
                    ref_map[(unity_file_id(ns, cls), dg)] = (11500000, g, 3)
            to_move.append((dll, "package_dll_copies"))
    ctx.log(f"  Rewriting references ({len(guid_map)} script GUIDs, {len(ref_map)} DLL script IDs) in one pass...")
    f1, r1 = rewrite_guids(ctx, guid_map, "packageswap")
    f2, r2 = rewrite_refs(ctx, ref_map, "packageswap")
    for path, topic in to_move:
        ctx.quarantine(path, topic)
    ctx.ok(f"{r1 + r2} reference(s) in {f1 + f2} file(s) moved to packages; quarantined {len(to_move)} copies")
    return r1 + r2
