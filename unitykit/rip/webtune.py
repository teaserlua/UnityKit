"""Browser performance and settings fixes learned on the GWYF port (Unity 6, URP).

tune_settings   ProjectSettings for a web release: decompression fallback (loads from any static host), no
                stack traces collected for Log/Warning (expensive in IL2CPP web builds; errors keep theirs),
                and a valid WebGL default quality level (exports often point at a level that doesn't exist).
tune_urp        Caps desktop-sized URP settings that crush browsers: 4096/8192 shadow maps, 4 cascades,
                200 m shadow distance, MSAA x4, 8 per-object lights; full-resolution SSAO with a depth-normals
                prepass. Only ever lowers values.
hot_paths       Report of Find*/GetComponentsInChildren/Debug.Log inside Update/LateUpdate/FixedUpdate.
"""
import re

from .context import read_text

URP_CAPS = {
    "m_MainLightShadowmapResolution": 2048,
    "m_AdditionalLightsShadowmapResolution": 2048,
    "m_ShadowCascadeCount": 2,
    "m_ShadowDistance": 80,
    "m_MSAA": 2,
    "m_AdditionalLightsPerObjectLimit": 4,
}
# SSAO feature settings: Downsample on, Depth source (no depth-normals prepass), Low samples and blur
SSAO_SET = {"Downsample": 1, "Source": 0, "Samples": 2, "BlurQuality": 2}


def _set_yaml(t, key, fn):
    """Apply fn(old_value_str) -> new value (or None to keep) to the first '  key: value' line."""
    m = re.search(r"(?m)^(\s*" + re.escape(key) + r": )([^\r\n]*)", t)
    if not m:
        return t, None
    new = fn(m.group(2).strip())
    if new is None or str(new) == m.group(2).strip():
        return t, None
    return t[:m.start(2)] + str(new) + t[m.end(2):], (m.group(2).strip(), new)


def tune_settings(ctx):
    ctx.require_project()
    ps = ctx.project / "ProjectSettings" / "ProjectSettings.asset"
    if not ps.exists():
        # Android/console exports often have no PlayerSettings: Unity writes one on first open, and the
        # RipKit build menu sets the WebGL options through the API at build time.
        ctx.warn("No ProjectSettings.asset (AssetRipper didn't export PlayerSettings) - skipped; "
                 "the RipKit build sets these WebGL options itself. Run this again after Unity has opened the project.")
        return
    t, _ = read_text(ps)
    changes = []
    t, c = _set_yaml(t, "webGLDecompressionFallback", lambda v: 1)
    if c:
        changes.append("decompression fallback on (works on hosts without Content-Encoding headers)")

    def traces(v):
        # LogType order: Error, Assert, Warning, Log, Exception (+1); 00 = None, 01 = ScriptOnly, 02 = Full
        if not re.fullmatch(r"[0-9a-f]{40,}", v):
            return None
        words = [v[i:i + 8] for i in range(0, len(v), 8)]
        for i in (2, 3):
            if i < len(words):
                words[i] = "00000000"
        return "".join(words)
    t, c = _set_yaml(t, "m_StackTraceTypes", traces)
    if c:
        changes.append("no stack traces for Log/Warning")
    if changes:
        ctx.write_text(ps, t, "webtune")
    qs = ctx.project / "ProjectSettings" / "QualitySettings.asset"
    if qs.exists():
        q, _ = read_text(qs)
        levels = len(re.findall(r"(?m)^  - serializedVersion: \d+\r?\n    name: ", q))
        m = re.search(r"(?m)^(\s*WebGL: )(\d+)", q)
        if m and levels and int(m.group(2)) >= levels:
            pick = (levels - 1) // 2
            q = q[:m.start(2)] + str(pick) + q[m.end(2):]
            ctx.write_text(qs, q, "webtune")
            changes.append(f"WebGL default quality {m.group(2)} (doesn't exist, {levels} levels) -> {pick}")
    for c in changes:
        ctx.log("    " + c)
    ctx.ok(f"{len(changes)} web setting(s) changed" if changes else "web settings already fine")
    if changes:
        ctx.log("  Close Unity first, or restart it afterwards - an open editor can write its old settings back")


def tune_urp(ctx):
    ctx.require_project()
    n_assets = n_ssao = 0
    for p in ctx.assets.rglob("*.asset"):
        ctx.check_cancel()
        try:
            t, _ = read_text(p)
        except Exception:
            continue
        done = []
        if "m_RendererDataList:" in t and "m_MainLightShadowmapResolution:" in t:
            for k, cap in URP_CAPS.items():
                def lower(v, cap=cap):
                    try:
                        x = float(v)
                    except ValueError:
                        return None
                    return (int(cap) if float(cap).is_integer() else cap) if x > cap else None
                t, c = _set_yaml(t, k, lower)
                if c:
                    done.append(f"{k[2:]} {c[0]}->{c[1]}")
            if done:
                n_assets += 1
        elif "AOMethod:" in t and "Downsample:" in t:
            for k, v in SSAO_SET.items():
                t, c = _set_yaml(t, k, lambda old, v=v: v)
                if c:
                    done.append(f"{k} {c[0]}->{c[1]}")
            if done:
                n_ssao += 1
        if done:
            ctx.write_text(p, t, "webtune")
            ctx.log(f"    {ctx.rel(p)}: " + ", ".join(done))
    ctx.ok(f"URP: {n_assets} pipeline asset(s) and {n_ssao} SSAO feature(s) lowered for the browser"
           if n_assets or n_ssao else "URP settings already within the web caps (or not a URP project)")


HOT = ["FindObjectOfType", "FindObjectsOfType", "FindObjectsByType", "FindFirstObjectByType", "FindAnyObjectByType",
       "GameObject.Find(", "FindGameObjectWithTag", "FindWithTag", "FindGameObjectsWithTag", "GetComponentsInChildren",
       "Debug.Log("]


def hot_paths(ctx):
    ctx.require_project()
    rows = []
    for cs in ctx.assets.rglob("*.cs"):
        parts = {x.lower() for x in cs.relative_to(ctx.assets).parts}
        if "editor" in parts or "plugins" in parts:
            continue
        try:
            s, _ = read_text(cs)
        except Exception:
            continue
        for m in re.finditer(r"void (Update|LateUpdate|FixedUpdate)\s*\(\)\s*\{", s):
            i, depth = m.end(), 1
            while i < len(s) and depth:
                depth += {"{": 1, "}": -1}.get(s[i], 0)
                i += 1
            body = s[m.end():i]
            for k in HOT:
                n = body.count(k)
                if n:
                    rows.append((ctx.rel(cs).as_posix(), m.group(1), k.rstrip("("), n))
    lines = ["# Per-frame hot spots", "",
             "Each of these runs every frame. Find*/GetComponents* walk the scene; on the host or in the browser that",
             "is often the biggest CPU cost. Throttle them (e.g. every 0.5 s) or cache the result.", "",
             "| script | method | call | count |", "|---|---|---|---|"]
    lines += [f"| {a} | {b} | `{c}` | {d} |" for a, b, c, d in sorted(rows)]
    rep = ctx.note("hot_paths.md", "\n".join(lines) + "\n")
    ctx.ok(f"{len(rows)} per-frame hot spot(s) - report: {ctx.rel(rep)}")
