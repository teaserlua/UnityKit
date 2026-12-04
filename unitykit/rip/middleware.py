"""Middleware fixes learned on the GWYF port: FMOD, the Webworks Steamworks shim, and stripped scripts.

fmod_swap        An AssetRipper export ships FMOD as a precompiled, Windows-only FMODUnity.dll. It imports the
                 native "fmodstudio" library by name and has none of FMOD's WebGL code (banks over HTTP,
                 "__Internal" imports), so the web build dies at the first FMOD call ("null function").
                 This installs the official FMOD for Unity .unitypackage (same version as the game's banks),
                 quarantines the DLLs and native libs, re-points every scene/prefab reference from the DLL's
                 classes to the package's scripts (Unity's MD4 fileID for DLL scripts), switches on the right
                 html5 library for the project's Unity version, and patches two runtime crashes that ripped
                 FMOD settings cause in the player.
webworks_fix     Compatibility and pacing fixes for the Webworks Steamworks shim: Steamworks.NET's nested
                 Callback<T>.DispatchDelegate (precompiled Mirror transports such as FizzySteamworks need it),
                 a throttle on the per-frame party-beacon poll that flooded the server, fresh HTTP connections
                 in the editor, and the server URL in StreamingAssets/shim.config.txt.
stripped_scripts Editor-only components the shipped game stripped leave "The referenced script (Unknown) on this
                 Behaviour is missing!" (with a stack trace) on every spawn. Missing scripts whose components
                 carry no serialized fields get an empty placeholder with the original GUID.
"""
import io
import re
import tarfile
from pathlib import Path

from .context import StepError, read_text
from .md4 import unity_file_id
from .unityfiles import REF_RE, guid_of, read_guid, rewrite_refs, yaml_assets

# ----------------------------------------------------------------------------------------------- FMOD

FMOD_DLLS = ("FMODUnity.dll", "FMODUnityResonance.dll")
FMOD_NATIVE = re.compile(r"(?i)^(fmod|fmodL|fmodstudio|fmodstudioL|resonanceaudio)\.(dll|so|dylib|bundle)$")
PORT_TAG = "// Port (RipKit):"


def _fmod_dlls(assets):
    """Precompiled FMOD assemblies outside the official Plugins/FMOD folder."""
    out = []
    for name in FMOD_DLLS:
        for p in assets.rglob(name):
            if "Plugins/FMOD/" not in p.as_posix() + "/":
                out.append(p)
    return out


def _fmod_natives(assets):
    out = []
    for p in assets.rglob("*"):
        if p.is_file() and FMOD_NATIVE.match(p.name) and "/Plugins/FMOD/" not in p.as_posix():
            out.append(p)
    return out


def _native_fmod_version(assets):
    """FileVersion of the shipped fmodstudio.dll, e.g. '2.3.8' (FMOD 2.03.08)."""
    for p in assets.rglob("fmodstudio.dll"):
        try:
            data = p.read_bytes()
        except OSError:
            continue
        i = data.find("FileVersion".encode("utf-16le"))
        if i >= 0:
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", data[i:i + 120].decode("utf-16le", "ignore"))
            if m:
                return tuple(int(x) for x in m.groups())
    return None


def _package_version(pkg):
    m = re.search(r"(\d)(\d\d)(\d\d)", Path(pkg).stem)
    return tuple(int(x) for x in m.groups()) if m else None


def find_fmod_package(ctx):
    """An fmodstudio*.unitypackage next to the export, in the project, or in Downloads."""
    s = ctx.settings.get("fmod_package", "")
    if s and Path(s).is_file():
        return Path(s)
    dirs = [ctx.base, ctx.project, ctx.project.parent if ctx.project else None, Path.home() / "Downloads"]
    for d in dirs:
        if d and Path(d).is_dir():
            hits = sorted(Path(d).glob("fmodstudio*.unitypackage"))
            if hits:
                return hits[-1]
    return None


def _read_unitypackage(pkg):
    """{entry: {"pathname": str, "asset": bytes|None, "meta": bytes|None}} without extracting to disk."""
    entries = {}
    with tarfile.open(pkg, "r:gz") as tf:
        for m in tf:
            if not m.isfile():
                continue
            parts = m.name.lstrip("./").split("/")
            if len(parts) != 2 or ".." in parts:
                continue
            key, kind = parts
            if kind not in ("pathname", "asset", "asset.meta"):
                continue
            data = tf.extractfile(m).read()
            e = entries.setdefault(key, {"pathname": None, "asset": None, "meta": None})
            if kind == "pathname":
                e["pathname"] = data.decode("utf-8", "replace").split("\n")[0].strip()
            elif kind == "asset":
                e["asset"] = data
            else:
                e["meta"] = data
    return {k: v for k, v in entries.items() if v["pathname"]}


def _safe_dest(project, pathname):
    p = (project / pathname).resolve()
    if not str(p).startswith(str(project.resolve())) or not pathname.startswith("Assets/"):
        raise StepError(f"unitypackage entry outside Assets: {pathname}")
    return p


def _html5_lib_folder(unity_version):
    """Which of FMOD's html5 builds matches the Unity version (mirrors PlatformWebGL.GetBinaryFiles)."""
    try:
        major = int((unity_version or "0").split(".")[0])
        minor = int((unity_version or "0.0").split(".")[1])
    except ValueError:
        major, minor = 0, 0
    if major >= 6000:
        return "3.1.39"
    if major > 2022 or (major == 2022 and minor >= 3):
        return "3.1.8"
    return "2.0.19"


def _patch(ctx, path, old_rx, new, topic, label):
    """Regex patch that is skipped (not repeated) once the file carries the port tag for it."""
    if not path.exists():
        ctx.warn(f"{label}: {ctx.rel(path)} not found")
        return False
    t, _ = read_text(path)
    if label in t:
        ctx.log(f"    {ctx.rel(path)}: already patched ({label.replace(PORT_TAG, '').strip()})")
        return False
    t2, n = re.subn(old_rx, new, t, count=1)
    if not n:
        ctx.warn(f"{label}: pattern not found in {ctx.rel(path)} (FMOD version changed?) - patch by hand")
        return False
    ctx.write_text(path, t2, topic)
    ctx.log(f"    patched {ctx.rel(path)} ({label.replace(PORT_TAG, '').strip()})")
    return True


def fmod_runtime_patches(ctx, fmod_root):
    """Two crashes a ripped FMODStudioSettings causes in the player (seen on Unity 6 / FMOD 2.03)."""
    src = fmod_root / "src"
    # 1) Resources.LoadAll finds none of the settings' platform sub-assets in the player -> DefaultPlatform is
    #    null and RuntimeManager.Initialize reads through it ("null function" / IsEnumDefined(null)).
    _patch(ctx, src / "Settings.cs",
           r"(\n([ \t]*)return DefaultPlatform;\r?\n[ \t]*\}\r?\n(?:\r?\n)?[ \t]*private Settings\(\))",
           lambda m: ("\n" + m.group(2) + PORT_TAG + " platform fallback - ripped settings load no platforms in the player\n"
                      + m.group(2) + "if (DefaultPlatform == null)\n" + m.group(2) + "{\n"
                      + m.group(2) + "    RuntimeUtils.DebugLogWarning(\"[Port] FMOD: no platforms loaded from FMODStudioSettings (\" + Platforms.Count + \" found); using built-in defaults\");\n"
                      + "#if UNITY_WEBGL\n" + m.group(2) + "    DefaultPlatform = CreateInstance<PlatformWebGL>();\n"
                      + "#else\n" + m.group(2) + "    DefaultPlatform = CreateInstance<PlatformDefault>();\n#endif\n"
                      + m.group(2) + "}\n" + m.group(1)),
           "fmodfix", PORT_TAG + " platform fallback")
    # 2) An empty OutputTypeName arrives as null in IL2CPP and Enum.IsDefined(null) throws.
    _patch(ctx, src / "Platform.cs",
           r"([ \t]*)if \(Enum\.IsDefined\(typeof\(FMOD\.OUTPUTTYPE\), OutputTypeName\)\)",
           lambda m: (m.group(1) + PORT_TAG + " null output type guard\n" + m.group(1)
                      + "if (!string.IsNullOrEmpty(OutputTypeName) && Enum.IsDefined(typeof(FMOD.OUTPUTTYPE), OutputTypeName))"),
           "fmodfix", PORT_TAG + " null output type guard")


def _meta_set_webgl(t, want):
    """Set a PluginImporter's WebGL 'enabled' in either .meta layout (old first/second list or the new map),
    adding the WebGL entry when the package's meta has none."""
    nl = "\r\n" if "\r\n" in t else "\n"
    rx_new = re.compile(r"(\n[ \t]*WebGL:\r?\n[ \t]*enabled: )\d")
    rx_old = re.compile(r"(\n  - first:\r?\n      WebGL: WebGL\r?\n    second:\r?\n      enabled: )\d")
    for rx in (rx_old, rx_new):
        if rx.search(t):
            return rx.sub(lambda m: m.group(1) + str(want), t, count=1)
    if not want or "  userData:" not in t:
        return t
    if re.search(r"platformData:\r?\n  - first:", t):
        add = ["  - first:", "      WebGL: WebGL", "    second:", "      enabled: 1", "      settings: {}"]
    else:
        add = ["    WebGL:", "      enabled: 1", "      settings: {}"]
    i = t.index("  userData:")
    return t[:i] + nl.join(add) + nl + t[i:]


def enable_fmod_webgl_lib(ctx, fmod_root, unity_version):
    """FMOD's build step is meant to switch on the html5 lib; on a ripped project it never ran, so do it here."""
    folder = _html5_lib_folder(unity_version)
    lib_dir = fmod_root / "platforms" / "html5" / "lib"
    changed = 0
    for meta in sorted(lib_dir.glob("*/libfmodstudio*.a.meta")):
        want = 1 if (meta.parent.name == folder and meta.name == "libfmodstudio.a.meta") else 0
        t, _ = read_text(meta)
        t2 = _meta_set_webgl(t, want)
        if t2 != t:
            ctx.write_text(meta, t2, "fmodfix")
            changed += 1
    if not (lib_dir / folder / "libfmodstudio.a").exists():
        ctx.warn(f"FMOD html5 lib folder {folder} not in the package - pick the lib by hand in {ctx.rel(lib_dir)}")
    else:
        ctx.ok(f"WebGL uses {ctx.rel(lib_dir / folder / 'libfmodstudio.a')} (Unity {unity_version}); {changed} import setting(s) changed")


def fmod_swap(ctx, package=None):
    ctx.require_project()
    a = ctx.assets
    dlls = _fmod_dlls(a)
    fmod_root = a / "Plugins" / "FMOD"
    if not dlls and (fmod_root / "src" / "RuntimeManager.cs").exists():
        ctx.log("  FMOD is already the source package - re-applying the WebGL fixes only")
        from .build import project_unity_version
        enable_fmod_webgl_lib(ctx, fmod_root, project_unity_version(ctx.project))
        fmod_runtime_patches(ctx, fmod_root)
        return
    if not dlls:
        ctx.log("  No precompiled FMODUnity.dll - nothing to swap")
        return
    pkg = Path(package) if package else find_fmod_package(ctx)
    if not pkg or not pkg.is_file():
        native = _native_fmod_version(a)
        ver = "%d.%02d.%02d" % native if native else "the game's version"
        raise StepError(f"Download 'FMOD for Unity' {ver} (.unitypackage, fmod.com > Download, free account) and put it "
                        f"next to the export or in Downloads, or set it in the step options")
    native, pv = _native_fmod_version(a), _package_version(pkg)
    if native and pv and native[:2] != pv[:2]:
        ctx.warn(f"Package {pkg.name} is FMOD {pv}, the game ships {native} - the banks may not load. Use the same version.")
    ctx.log(f"  Package: {pkg}")
    entries = _read_unitypackage(pkg)
    ctx.log(f"  {len(entries)} entries in the package")

    # fileID of every class the DLLs could hold -> the package script that replaces it
    cs_by_fid = {}
    for e in entries.values():
        pn = e["pathname"]
        if not pn.endswith(".cs") or e["asset"] is None or e["meta"] is None:
            continue
        g = re.search(rb"guid:\s*([0-9a-f]{32})", e["meta"])
        if not g:
            continue
        m = re.search(rb"^\s*namespace\s+([\w.]+)", e["asset"], re.M)
        cls = Path(pn).stem
        for ns in {m.group(1).decode() if m else "", "FMODUnity"}:
            cs_by_fid.setdefault(unity_file_id(ns, cls), g.group(1).decode())

    dll_guids = [g for g in (guid_of(d) for d in dlls) if g]
    mapping, unknown = {}, {}
    for p in yaml_assets(a):
        ctx.check_cancel()
        try:
            t, _ = read_text(p)
        except Exception:
            continue
        if not any(g in t for g in dll_guids):
            continue
        for m in REF_RE.finditer(t):
            fid, g = int(m.group(1)), m.group(2)
            if g in dll_guids:
                if fid in cs_by_fid:
                    mapping[(fid, g)] = (11500000, cs_by_fid[fid], 3)
                else:
                    unknown[(fid, g)] = unknown.get((fid, g), 0) + 1
    ctx.log(f"  {len(mapping)} distinct FMOD script reference(s) resolved, {len(unknown)} unresolved")
    for (fid, g), n in sorted(unknown.items()):
        ctx.warn(f"unresolved DLL script fileID {fid} ({n} ref(s)) - left pointing at the old DLL")
    if ctx.dry_run:
        ctx.log("  [dry run] would install the package, quarantine the DLLs and rewrite the references")
        return

    for p in dlls + _fmod_natives(a):
        ctx.quarantine(p, "fmod_dll")
        ctx.log(f"    quarantined {ctx.rel(p)}")
    installed = 0
    for e in entries.values():
        dest = _safe_dest(ctx.project, e["pathname"])
        if e["asset"] is None:
            dest.mkdir(parents=True, exist_ok=True)
        else:
            if dest.exists():
                ctx.backup(dest, "fmodfix")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(e["asset"])
            installed += 1
        if e["meta"] is not None:
            Path(str(dest) + ".meta").write_bytes(e["meta"])
    ctx.ok(f"installed {installed} package file(s) into {ctx.rel(fmod_root)}")
    files, refs = rewrite_refs(ctx, mapping, "fmodfix")
    ctx.ok(f"re-pointed {refs} reference(s) in {files} file(s) from the DLL to the package scripts")

    from .build import project_unity_version
    enable_fmod_webgl_lib(ctx, fmod_root, project_unity_version(ctx.project))
    fmod_runtime_patches(ctx, fmod_root)
    ctx.log("  Next: open Unity (don't save scenes that were open before the swap), let it compile, close any FMOD "
            "setup wizard. 'EventReference path doesn't match' warnings are harmless (events resolve by GUID).")

# ------------------------------------------------------------------------------------------ Webworks


def _find_cs(assets, needle, prefer="Webworks"):
    hits = []
    for p in assets.rglob("*.cs"):
        try:
            t, _ = read_text(p)
        except Exception:
            continue
        if needle in t:
            hits.append(p)
    hits.sort(key=lambda p: (prefer not in p.as_posix(), str(p)))
    return hits


def webworks_fix(ctx, server_url=""):
    ctx.require_project()
    a = ctx.assets
    core = _find_cs(a, "class Callback<T>")
    if not core and not _find_cs(a, "WebworksConfig"):
        ctx.log("  No Webworks/Steamworks shim in this project")
        return

    # 1) Steamworks.NET's nested delegate type, which precompiled assemblies reference by name
    for p in core:
        t, _ = read_text(p)
        if "DispatchDelegate" in t:
            ctx.log(f"    {ctx.rel(p)}: Callback<T>.DispatchDelegate already there")
            continue
        m = re.search(r"class Callback<T>[^{]*\{", t)
        if not m:
            continue
        nxt = re.search(r"\n[ \t]*(?:public|internal)\s+(?:sealed\s+|static\s+)*(?:class|struct)\s", t[m.end():])
        seg = t[m.end():m.end() + (nxt.start() if nxt else len(t) - m.end())]
        if "Action<T> _func;" not in seg:
            ctx.warn(f"{ctx.rel(p)}: Callback<T> doesn't look like the Webworks shim - add DispatchDelegate by hand")
            continue
        seg2 = re.sub(r"([ \t]*)Action<T> _func;",
                      lambda mm: mm.group(1) + "public delegate void DispatchDelegate(T param);   " + PORT_TAG
                      + " Steamworks.NET API (FizzySteamworks etc. need it)\n" + mm.group(1) + "DispatchDelegate _func;", seg, count=1)
        seg2 = re.sub(r"(public static Callback<T> Create(?:GameServer)?\()Action<T>", r"\1DispatchDelegate", seg2)
        ctx.write_text(p, t[:m.end()] + seg2 + t[m.end() + len(seg):], "webworks")
        ctx.ok(f"{ctx.rel(p)}: Callback<T>.DispatchDelegate added")

    # 2) party-beacon poll: one request per frame, never waiting for the last one -> throttle to 1 per 2 s
    for p in _find_cs(a, "\"/Party/Beacons\""):
        t, _ = read_text(p)
        if "_beaconPolling" in t:
            ctx.log(f"    {ctx.rel(p)}: beacon poll already throttled")
            continue
        rx = re.compile(r"([ \t]*)internal static void Poll\(\)\s*\{\s*ApiClient\.Fire\(async \(\) =>\s*\{"
                        r"(?P<body>(?:(?!internal static void Poll).)*?\"/Party/Beacons\".*?)\}, \"party beacons\"\);", re.S)
        m = rx.search(t)
        if not m:
            ctx.warn(f"{ctx.rel(p)}: party-beacon Poll() not in the expected shape - throttle it by hand")
            continue
        i = m.group(1)
        new = (f"{i}{PORT_TAG} throttled - this ran every frame from RunCallbacks and flooded the server\n"
               f"{i}static bool _beaconPolling;\n{i}static float _beaconLastPoll = -100f;\n\n"
               f"{i}internal static void Poll()\n{i}{{\n"
               f"{i}\tif (_beaconPolling || UnityEngine.Time.realtimeSinceStartup - _beaconLastPoll < 2f) return;\n"
               f"{i}\t_beaconLastPoll = UnityEngine.Time.realtimeSinceStartup;\n{i}\t_beaconPolling = true;\n"
               f"{i}\tApiClient.Fire(async () =>\n{i}\t{{\n{i}\ttry\n{i}\t{{"
               f"{m.group('body')}}}\n{i}\tfinally {{ _beaconPolling = false; }}\n{i}\t}}, \"party beacons\");")
        ctx.write_text(p, t[:m.start()] + new + t[m.end():], "webworks")
        ctx.ok(f"{ctx.rel(p)}: party-beacon poll throttled to one request per 2 s")

    # 3) editor HttpClient: stale keep-alive connections behind Cloudflare fail with "error while sending"
    for p in _find_cs(a, "new HttpRequestMessage("):
        if "Webworks" not in p.as_posix():
            continue
        t, _ = read_text(p)
        if "ConnectionClose = true" in t:
            continue
        t2, n = re.subn(r"([ \t]*)(var req = new HttpRequestMessage\([^;]*\);)",
                        lambda mm: mm.group(1) + mm.group(2) + "\n" + mm.group(1) + "req.Headers.ConnectionClose = true;   "
                        + PORT_TAG + " fresh connection per request (stale keep-alive behind proxies)", t, count=1)
        if n:
            ctx.write_text(p, t2, "webworks")
            ctx.ok(f"{ctx.rel(p)}: editor requests use a fresh connection")

    # 4) server URL
    cfg = a / "StreamingAssets" / "shim.config.txt"
    if server_url:
        url = server_url.strip().rstrip("/")
        t = read_text(cfg)[0] if cfg.exists() else "server_url=\nengine_path=Unity/SteamworksNET\nrequest_timeout_ms=8000\n"
        t2 = re.sub(r"(?m)^server_url=.*$", "server_url=" + url, t) if "server_url=" in t else "server_url=" + url + "\n" + t
        if t2 != t:
            ctx.write_text(cfg, t2, "webworks")
            ctx.ok(f"shim.config.txt: server_url={url}")
    elif cfg.exists():
        m = re.search(r"(?m)^server_url=(.*)$", read_text(cfg)[0])
        cur = m.group(1).strip() if m else ""
        ctx.log(f"    shim.config.txt server_url = {cur or '(empty)'}")
        if "localhost" in cur or "127.0.0.1" in cur:
            ctx.warn("server_url points at localhost - friends can't reach it; set the public URL in the step options")

# ---------------------------------------------------------------------------------- stripped scripts

STD_KEYS = {"m_ObjectHideFlags", "m_CorrespondingSourceObject", "m_PrefabInstance", "m_PrefabAsset", "m_GameObject",
            "m_Enabled", "m_EditorHideFlags", "m_Script", "m_Name", "m_EditorClassIdentifier"}
SCRIPT_REF = re.compile(r"m_Script: \{fileID: 11500000, guid: ([0-9a-f]{32}), type: 3\}")


def _known_guids(ctx):
    roots = [ctx.assets, ctx.project / "Packages", ctx.project / "Library" / "PackageCache"]
    known = set()
    for r in roots:
        if r.is_dir():
            for meta in r.rglob("*.meta"):
                g = read_guid(meta)
                if g:
                    known.add(g)
    return known


def stripped_scripts(ctx, create=True):
    """Find scripts that are referenced but don't exist; give the field-less ones an empty placeholder."""
    ctx.require_project()
    if create and not (ctx.project / "Library" / "PackageCache").is_dir():
        ctx.warn("Library/PackageCache is missing (project never opened in Unity) - package scripts would look missing "
                 "too, so this run only writes the report. Open the project once, then run again.")
        create = False
    known = _known_guids(ctx)
    refs, fields, where = {}, {}, {}
    for p in yaml_assets(ctx.assets):
        ctx.check_cancel()
        try:
            t, _ = read_text(p)
        except Exception:
            continue
        if "m_Script:" not in t:
            continue
        for doc in t.split("\n--- ")[1:]:
            if not doc.startswith("!u!114 "):
                continue
            m = SCRIPT_REF.search(doc)
            if not m or m.group(1) in known:
                continue
            g = m.group(1)
            refs[g] = refs.get(g, 0) + 1
            where.setdefault(g, set()).add(ctx.rel(p).as_posix())
            keys = set(re.findall(r"(?m)^  (\w+):", doc)) - STD_KEYS
            fields.setdefault(g, set()).update(keys)
    if not refs:
        ctx.ok("No missing scripts referenced")
        return
    lines = ["# Missing scripts (referenced, no script with that GUID)", "",
             "| GUID | refs | serialized fields | example |", "|---|---|---|---|"]
    made = 0
    for g, n in sorted(refs.items(), key=lambda kv: -kv[1]):
        f = sorted(fields.get(g, ()))
        lines.append(f"| `{g}` | {n} | {', '.join(f[:6]) + (' ...' if len(f) > 6 else '') or '-'} | {sorted(where[g])[0]} |")
        if create and not f:
            name = "RipKitStripped_" + g[:8]
            cs = ctx.assets / "RipKit" / "Stripped" / (name + ".cs")
            if cs.exists():
                continue
            src = ("// [RipKit] Placeholder for a component the shipped game stripped (" + str(n) + " reference(s), no\n"
                   "// serialized fields). Without it every Instantiate/Spawn of those objects logs \"The referenced script\n"
                   "// (Unknown) on this Behaviour is missing!\" with a stack trace. Uses the original script GUID.\n"
                   "using UnityEngine;\n\n[AddComponentMenu(\"\")]\npublic class " + name + " : MonoBehaviour\n{\n}\n")
            if ctx.write_text(cs, src, "stripped"):
                Path(str(cs) + ".meta").write_text(
                    "fileFormatVersion: 2\nguid: " + g + "\nMonoImporter:\n  externalObjects: {}\n  serializedVersion: 2\n"
                    "  defaultReferences: []\n  executionOrder: 0\n  icon: {instanceID: 0}\n  userData: \n"
                    "  assetBundleName: \n  assetBundleVariant: \n", encoding="utf-8")
                made += 1
    rep = ctx.note("missing_scripts.md", "\n".join(lines) + "\n")
    ctx.log(f"  {len(refs)} missing script(s), {sum(refs.values())} reference(s) - report: {ctx.rel(rep)}")
    ctx.ok(f"{made} placeholder(s) created for field-less missing scripts" if create else "report only")
