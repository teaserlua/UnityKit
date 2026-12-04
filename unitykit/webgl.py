"""Unity WebGL rebuild: turns a Mono Unity game back into a Unity project and builds it with Unity's own WebGL player.

This is how the 60 fps Haste web port was made, and it is much faster in the browser than recompiling the Windows .exe:
the engine is Unity's official WebGL runtime and the game's C# goes through IL2CPP to WebAssembly.

  1. AssetRipper exports the game as a Unity project, keeping the game's own compiled assemblies (Assembly-CSharp.dll
     and friends) as DLL plugins instead of decompiling them, so no decompiler errors have to be fixed.
  2. projectfix swaps Unity's package DLLs for the real packages (URP, uGUI, TextMeshPro...) and fixes the usual
     AssetRipper problems.
  3. The matching Unity Editor (same version as the game, with the WebGL module) is found or installed through Unity Hub.
  4. Unity runs headless (-batchmode) with a small build script; native calls that don't exist on the web (Steam,
     DLSS, ...) get stubs, and the build is retried.

Only Mono games work this way (their *_Data/Managed folder holds the C# assemblies). IL2CPP games have no assemblies
left; use the static recompiler (unitykit build) for those.

    python -m unitykit.webgl <game folder> [-o out] [--unity Unity.exe] [--install] ..."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HUB_SETUP_URLS = ("https://public-cdn.cloud.unity3d.com/hub/prod/UnityHubSetup-x64.exe",
                  "https://public-cdn.cloud.unity3d.com/hub/prod/UnityHubSetup.exe")
RELEASES_API = "https://services.api.unity.com/unity/editor/release/v1/releases?version={v}&limit=1"


def _moved(new: Path, old: Path) -> Path:
    """the cache folder under its UnityKit name; one left by the old name (UnityWasm) is moved over once"""
    if not new.exists() and old.is_dir():
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
        except OSError:
            return old
    return new


TOOLS = _moved(Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "UnityKit" / "webgl",
               Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "UnityWasm")


# ---------------------------------------------------------------------------------------------------- Unity Editor
HUB_PATH_FILE = TOOLS / "unity_hub_path.txt"     # where install_hub put Unity Hub when a folder was chosen


def hub_exe() -> Path | None:
    cands = []
    try:
        cands.append(Path(HUB_PATH_FILE.read_text("utf-8").strip()))
    except OSError:
        pass
    cands += [Path(b) / "Unity Hub" / "Unity Hub.exe"
              for b in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("LOCALAPPDATA", ""))]
    return next((p for p in cands if p.is_file()), None)


def editor_roots() -> list[Path]:
    """folders that hold one folder per installed Unity version"""
    roots = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Unity" / "Hub" / "Editor"]
    try:   # Unity Hub's "install location" setting
        sec = json.loads((Path(os.environ["APPDATA"]) / "UnityHub" / "secondaryInstallPath.json").read_text("utf-8"))
        if sec:
            roots.insert(0, Path(sec))
    except Exception:
        pass
    ed = _settings().get("unity_editors_dir")
    if ed:
        roots.append(Path(ed))
    return [r for r in dict.fromkeys(roots) if r.is_dir()]


def _settings() -> dict:
    try:
        from .rip.context import load_settings
        return load_settings()
    except Exception:
        return {}


def editor_version(exe: Path) -> str:
    """the version of an Editor, from its folder (<version>/Editor/Unity.exe), or "" when the folder has another name"""
    name = Path(exe).parent.parent.name
    return name if re.fullmatch(r"\d+\.\d+\.\d+[abfp]\d+\w*", name) else ""


def installed_editors() -> dict[str, Path]:
    found = {}
    for root in editor_roots():
        for d in root.iterdir():
            exe = d / "Editor" / "Unity.exe"
            if exe.is_file():
                found[d.name] = exe
    try:   # editors the user located by hand in Unity Hub
        data = json.loads((Path(os.environ["APPDATA"]) / "UnityHub" / "editors-v2.json").read_text("utf-8"))
        for e in data.get("data", []):
            loc = e.get("location")
            loc = loc[0] if isinstance(loc, list) and loc else loc
            if loc and Path(loc).is_file() and e.get("version"):
                found.setdefault(e["version"], Path(loc))
    except Exception:
        pass
    exe = _settings().get("unity_exe_override")      # Settings > Unity.exe
    if exe and Path(exe).is_file() and editor_version(exe):
        found.setdefault(editor_version(exe), Path(exe))
    return found


def has_webgl(editor: Path) -> bool:
    return (Path(editor).parent / "Data" / "PlaybackEngines" / "WebGLSupport").is_dir()


def find_editor(version: str, given: str | None = None) -> Path | None:
    if given:
        p = Path(given)
        p = p if p.is_file() else p / "Editor" / "Unity.exe" if (p / "Editor").is_dir() else p / "Unity.exe"
        return p if p.is_file() else None
    if os.environ.get("UEW_UNITY") and Path(os.environ["UEW_UNITY"]).is_file():
        return Path(os.environ["UEW_UNITY"])
    return installed_editors().get(version)


def changeset(version: str) -> str | None:
    """the changeset Unity Hub needs to install a version"""
    try:
        req = urllib.request.Request(RELEASES_API.format(v=version), headers={"User-Agent": "UnityKit"})
        data = json.loads(urllib.request.urlopen(req, timeout=30).read())
        for r in data.get("results", []):
            if r.get("version") == version:
                return r.get("shortRevision")
    except Exception:
        return None
    return None


def _download(url: str, dest: Path, log=print):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "UnityKit"})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, 0
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
            done += len(b)
            if total and done - last > total // 10:
                last = done
                log(f"  downloading {dest.name}: {done * 100 // total}%")
    tmp.replace(dest)
    return dest


def install_hub(log=print, root: Path | None = None) -> Path:
    """Unity Hub, installed when missing (into <root>/Unity Hub when a folder is given)"""
    hub = hub_exe()
    if hub:
        return hub
    for i, url in enumerate(HUB_SETUP_URLS):
        try:
            setup = _download(url, TOOLS / "downloads" / "UnityHubSetup.exe", log)
            break
        except urllib.error.HTTPError:
            if i == len(HUB_SETUP_URLS) - 1:
                raise SystemExit("Unity Hub could not be downloaded; install it from https://unity.com/download")
    log("Installing Unity Hub (Windows will ask for permission)...")
    args = "/S"
    if root:
        target = Path(root) / "Unity Hub"
        args += f" /D={target}"          # NSIS: the folder, last and unquoted
        HUB_PATH_FILE.parent.mkdir(parents=True, exist_ok=True)
        HUB_PATH_FILE.write_text(str(target / "Unity Hub.exe"), "utf-8")
    # the installer needs administrator rights: ShellExecute "runas" shows the UAC prompt
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(setup), args, None, 0)
    if rc <= 32:
        raise SystemExit("Unity Hub installation was cancelled")
    for _ in range(600):
        hub = hub_exe()
        if hub:
            time.sleep(5)
            return hub
        time.sleep(1)
    raise SystemExit("Unity Hub did not finish installing; install it from https://unity.com/download and try again")


def _hub(hub: Path, args: list[str], log=print) -> int:
    cmd = [str(hub), "--", "--headless", *args]
    log("  > Unity Hub " + " ".join(args))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace", creationflags=NOWIN)
    for line in p.stdout:
        line = line.strip()
        if line:
            log("  " + line[:200])
    return p.wait()


def install_editor(version: str, log=print, root: str | Path | None = None) -> Path:
    """installs Unity <version> with the WebGL module (or only the module when the Editor is there);
    with root, Unity Hub goes to <root>/Unity Hub and Editors to <root>/Editor"""
    root = Path(root) if root else None
    hub = install_hub(log, root)
    if root:
        (root / "Editor").mkdir(parents=True, exist_ok=True)
        _hub(hub, ["install-path", "--set", str(root / "Editor")], log)
    ed = find_editor(version)
    if ed and has_webgl(ed):
        return ed
    if ed:
        log(f"Adding the WebGL module to Unity {version}...")
        _hub(hub, ["install-modules", "--version", version, "-m", "webgl"], log)
    else:
        cs = changeset(version)
        log(f"Installing Unity {version} with WebGL support (several GB; this takes a while)...")
        args = ["install", "--version", version, "-m", "webgl"]
        if cs:
            args += ["--changeset", cs]
        _hub(hub, args, log)
    ed = find_editor(version)
    if not ed or not has_webgl(ed):
        raise SystemExit(f"Unity {version} with WebGL support could not be installed. Install it from Unity Hub "
                         f"(Installs > Install Editor > Archive) with the 'WebGL Build Support' module, then try again.")
    return ed


# ---------------------------------------------------------------------------------------------------- project
BUILD_SCRIPT = r'''// Written by UnityKit: builds this project for WebGL from the command line (-executeMethod UnityKitBuild.Build).
using System;
using System.IO;
using System.Linq;
using System.Reflection;
using UnityEditor;
using UnityEngine;

public static class UnityKitBuild
{
    static void Set(Type t, string prop, object value)
    {
        try
        {
            var p = t.GetProperty(prop, BindingFlags.Public | BindingFlags.Static);
            if (p == null || !p.CanWrite) return;
            var v = value;
            if (p.PropertyType.IsEnum) v = Enum.Parse(p.PropertyType, value.ToString());
            else v = Convert.ChangeType(value, p.PropertyType);
            p.SetValue(null, v, null);
        }
        catch (Exception e) { Debug.Log("UnityKit: could not set " + prop + ": " + e.Message); }
    }

    public static void Build()
    {
        string outDir = Environment.GetEnvironmentVariable("UEW_WEBGL_OUT") ?? "WebGLBuild";
        var scenes = EditorBuildSettings.scenes.Where(x => x.enabled && File.Exists(x.path)).Select(x => x.path).ToArray();
        if (scenes.Length == 0)
            scenes = AssetDatabase.FindAssets("t:Scene", new[] { "Assets" }).Select(AssetDatabase.GUIDToAssetPath).OrderBy(p => p).ToArray();
        Debug.Log("UNITYKIT scenes: " + scenes.Length + " (" + string.Join(", ", scenes.Take(5).ToArray()) + (scenes.Length > 5 ? ", ..." : "") + ")");

        var web = typeof(PlayerSettings.WebGL);
        Set(web, "compressionFormat", Environment.GetEnvironmentVariable("UEW_WEBGL_COMPRESSION") ?? "Gzip");
        Set(web, "decompressionFallback", true);     // works on any static host, no Content-Encoding headers needed
        Set(web, "exceptionSupport", "ExplicitlyThrownExceptionsOnly");
        if (string.IsNullOrEmpty(PlayerSettings.WebGL.template) || !PlayerSettings.WebGL.template.Contains(":"))
            Set(web, "template", "APPLICATION:Default");   // AssetRipper exports it empty; Unity 2019 then crashes
        Set(web, "dataCaching", true);
        Set(web, "memorySize", 2048);                // Unity 2019-2021
        Set(web, "maximumMemorySize", 4096);         // Unity 2022+
        Set(web, "memoryGrowthMode", "Geometric");
        Set(web, "nameFilesAsHashes", false);
        Set(web, "showDiagnostics", false);
        Set(typeof(PlayerSettings), "stripEngineCode", false);
        Set(typeof(PlayerSettings), "runInBackground", true);
        try
        {   // the game's assemblies are used through reflection and serialization: strip as little as possible
            var lvl = Enum.GetNames(typeof(ManagedStrippingLevel)).Contains("Minimal") ? "Minimal" : "Low";
            PlayerSettings.SetManagedStrippingLevel(BuildTargetGroup.WebGL, (ManagedStrippingLevel)Enum.Parse(typeof(ManagedStrippingLevel), lvl));
        }
        catch (Exception e) { Debug.Log("UnityKit: stripping level: " + e.Message); }

        var opts = new BuildPlayerOptions { scenes = scenes, locationPathName = outDir, target = BuildTarget.WebGL, options = BuildOptions.None };
        var report = BuildPipeline.BuildPlayer(opts);
        var s = report.summary;
        Debug.Log("UNITYKIT_RESULT " + s.result + " errors=" + s.totalErrors + " warnings=" + s.totalWarnings + " size=" + s.totalSize + " time=" + s.totalTime);
        EditorApplication.Exit(s.result == UnityEditor.Build.Reporting.BuildResult.Succeeded ? 0 : 1);
    }
}
'''

PLUGIN_META = """fileFormatVersion: 2
guid: {guid}
PluginImporter:
  externalObjects: {{}}
  serializedVersion: 2
  iconMap: {{}}
  executionOrder: {{}}
  defineConstraints: []
  isPreloaded: 0
  isOverridable: 0
  isExplicitlyReferenced: 0
  validateReferences: 1
  platformData:
  - first:
      Any:
    second:
      enabled: 0
      settings: {{}}
  - first:
      WebGL: WebGL
    second:
      enabled: 1
      settings: {{}}
  userData:
  assetBundleName:
  assetBundleVariant:
"""


NO_DLOPEN = """// Written by UnityKit: there are no native DLLs on the web. Emscripten's own dlopen aborts the whole player;
// returning 0 makes a [DllImport] call throw DllNotFoundException, as on a PC without the DLL.
mergeInto(LibraryManager.library, {
  dlopen: function (name, flags) { return 0; },
  dlsym: function (handle, name) { return 0; },
  dlclose: function (handle) { return 0; },
  dlerror: function () { return 0; }
});
"""


OLD_EMSCRIPTEN = re.compile(r"20(1[789]|20)\.")


def write_dlopen(project: Path, version: str, log=print) -> bool:
    """Unity 2020 and older (the old Emscripten) only"""
    if not OLD_EMSCRIPTEN.match(version or ""):
        return False
    dst = project / "Assets" / "Plugins" / "WebGL" / "UnityKitDlopen.jslib"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(NO_DLOPEN, encoding="utf-8", newline="\n")
    _write_meta(dst, PLUGIN_META)
    log("  native DLL calls will throw DllNotFoundException instead of stopping the player")
    return True


def _write_meta(path: Path, text: str):
    meta = path.with_name(path.name + ".meta")
    if not meta.exists():
        meta.write_text(text.format(guid=uuid.uuid4().hex), encoding="utf-8", newline="\n")


def prepare(project: Path, game_data: Path | None, log=print):
    """adds the build script, and the game files Unity needs beside the project"""
    old = project / "Assets" / "Editor" / "UnityWasm"
    if old.is_dir():
        shutil.rmtree(old, ignore_errors=True)
        old.with_name("UnityWasm.meta").unlink(missing_ok=True)
    ed = project / "Assets" / "Editor" / "UnityKit"
    ed.mkdir(parents=True, exist_ok=True)
    (ed / "UnityKitBuild.cs").write_text(BUILD_SCRIPT, encoding="utf-8", newline="\n")
    if game_data:
        sa_src, sa_dst = game_data / "StreamingAssets", project / "Assets" / "StreamingAssets"
        if sa_src.is_dir() and not sa_dst.exists():
            log("  copying StreamingAssets")
            shutil.copytree(sa_src, sa_dst)
        aa = sa_dst / "aa"
        if aa.is_dir():
            log("  note: the game uses Addressables; its bundles were built for Windows and may not load on WebGL")
        native = [p.name for p in (game_data / "Plugins").rglob("*.dll")] if (game_data / "Plugins").is_dir() else []
        if native:
            log(f"  native plugins that can't run on the web (calls to them get stubs): {', '.join(sorted(set(native))[:12])}")
        vids = [p for p in sa_dst.rglob("*") if p.suffix.lower() in (".mp4", ".mov", ".avi", ".wmv")] if sa_dst.is_dir() else []
        if vids and shutil.which("ffmpeg"):
            for v in vids:   # browsers can't always play the game's videos; WebM always works
                w = v.with_suffix(".webm")
                if not w.exists():
                    log(f"  converting {v.name} to WebM")
                    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(v), "-c:v", "libvpx-vp9", "-b:v", "0",
                                    "-crf", "34", "-c:a", "libopus", str(w)], creationflags=NOWIN)
        elif vids:
            log(f"  note: {len(vids)} videos in StreamingAssets; install ffmpeg to convert them to WebM if they don't play")


# ---------------------------------------------------------------------------------------------------- stubs
C_TYPES = {"void", "int8_t", "uint8_t", "int16_t", "uint16_t", "int32_t", "uint32_t", "int64_t", "uint64_t", "float",
           "double", "intptr_t", "uintptr_t", "bool", "char"}


def _ctype(t: str) -> str:
    t = re.sub(r"\b(const|volatile|struct|IL2CPP_EXPORT)\b", "", t).strip()
    if "*" in t or "&" in t:
        return "void*"
    t = t.strip()
    if t in C_TYPES:
        return t
    if t in ("Il2CppChar",):
        return "uint16_t"
    return "void*"      # structs passed by value travel as a pointer in the wasm C ABI


def write_stubs(project: Path, names: set[str], log=print) -> int:
    """C stubs (return zero) for native functions the game declares with [DllImport] that don't exist on the web,
    with the parameter types IL2CPP declared for them"""
    decls = {}
    for out in (project / "Library" / "Bee" / "artifacts" / "WebGL" / "il2cppOutput" / "cpp",      # Unity 2021+
                project / "Temp" / "StagingArea" / "Data" / "il2cppOutput"):                       # older, if still there
        if not out.is_dir():
            continue
        pat = re.compile(r'(?:IL2CPP_EXTERN_C|extern\s+"C")\s+([^;(){}]*?)\s*(?:DEFAULT_CALL|STDCALL|CDECL)?\s+(\w+)\s*\(([^;{}]*?)\)\s*;')
        for f in out.glob("*.cpp"):
            text = f.read_text(encoding="utf-8", errors="replace")
            if not any(n in text for n in names):
                continue
            for ret, name, params in pat.findall(text):
                if name in names and name not in decls:
                    decls[name] = (ret, params)
    if names - set(decls):      # no generated C++ left to read: the [DllImport] signatures in the game's own DLLs
        from . import managed
        for a in managed.scan(project / "Assets"):
            for p in a.pinvokes:
                if p.name in names and p.name not in decls:
                    decls[p.name] = (p.ret, ", ".join(p.params))
                    if p.by_value_struct:
                        log(f"  note: {p.name} passes a struct by value; check its stub by hand")
    unknown = sorted(names - set(decls))
    if unknown:
        log(f"  note: no signature found for {', '.join(unknown[:8])}; calling those stubs may trap")
    dst = project / "Assets" / "Plugins" / "WebGL" / "UnityKitStubs.c"
    old = dst.with_name("UnityWasmStubs.c")
    if old.exists() and not dst.exists():
        old.rename(dst)
        old.with_name(old.name + ".meta").unlink(missing_ok=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    old = dst.read_text(encoding="utf-8") if dst.exists() else "#include <stdint.h>\n#include <stdbool.h>\n#include <string.h>\n"
    have = set(re.findall(r"^\S.*?\b(\w+)\(", old, re.M))
    lines, n = [old.rstrip("\n")], 0
    for name in sorted(names - have):
        ret, params = decls.get(name, ("int32_t", "void"))
        ret = _ctype(re.sub(r"\b(DEFAULT_CALL|STDCALL|CDECL)\b", "", ret))
        ps = [p.strip() for p in params.split(",") if p.strip() and p.strip() != "void"]
        types = [re.sub(r"\s*\b\w+$", "", p) if re.search(r"[\w*&]\s+\w+$", p) else p for p in ps]   # drop the name
        args = ", ".join(f"{_ctype(t)} a{i}" for i, t in enumerate(types)) or "void"
        body = "" if ret == "void" else " return 0;"
        lines.append(f"{ret} {name}({args}) {{{body} }}")
        n += 1
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    _write_meta(dst, PLUGIN_META)
    log(f"  wrote {n} stubs for native functions that don't exist on the web -> {dst.relative_to(project)}")
    return n


# ---------------------------------------------------------------------------------------------------- Unity run
INTERESTING = re.compile(r"(error CS\d+|undefined symbol|UNITYKIT|Build (?:completed|Finished|Failed)|"
                         r"\[\s*\d+/\s*\d+\s*\d*s?\]|Exception|license|Licens|Compiling|Importing|Aborting|Error building)", re.I)


def unity_env(**extra) -> dict:
    """the environment for Unity: without variables that make it use another Emscripten or Python than its own"""
    drop = ("EMSDK", "EMSCRIPTEN", "EM_", "EMCC", "PYTHONHOME", "PYTHONPATH")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(drop)}
    env.update(extra)
    return env


NOISE = re.compile(r"^(Start importing|Done importing|RefreshInfo|\[Licensing|\[Performance\])")


def run_unity(editor: Path, project: Path, out: Path, log=print, compression="Gzip") -> tuple[int, str]:
    logfile = project / "Logs" / "unitykit-build.log"
    logfile.parent.mkdir(parents=True, exist_ok=True)
    if logfile.exists():
        logfile.unlink()
    env = unity_env(UEW_WEBGL_OUT=str(out), UEW_WEBGL_COMPRESSION=compression)
    cmd = [str(editor), "-batchmode", "-quit", "-accept-apiupdate", "-projectPath", str(project), "-buildTarget", "WebGL",
           "-executeMethod", "UnityKitBuild.Build", "-logFile", str(logfile)]
    log("  > " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    p = subprocess.Popen(cmd, env=env, creationflags=NOWIN)
    pos, seen = 0, set()
    t0 = time.time()
    last_note = t0

    def tail():
        nonlocal pos
        if not logfile.exists():
            return
        with open(logfile, "r", encoding="utf-8", errors="replace") as f:
            f.seek(pos)
            chunk = f.read()
            pos = f.tell()
        for line in chunk.splitlines():
            s = line.strip()
            if s and INTERESTING.search(s) and not NOISE.match(s) and s not in seen:
                seen.add(s)
                log("  unity: " + s[:240])

    while p.poll() is None:
        time.sleep(1)
        tail()
        if time.time() - last_note > 60:
            last_note = time.time()
            log(f"  Unity is working... {int(time.time() - t0) // 60} min")
    tail()
    text = logfile.read_text(encoding="utf-8", errors="replace") if logfile.exists() else ""
    return p.returncode, text


def missing_symbols(text: str) -> set[str]:
    """C functions the linker didn't find; C++ names are left out, a C stub can't stand in for them"""
    found = set()
    for name, rest in re.findall(r"(?:undefined|unresolved) symbol: ([A-Za-z_]\w*)(::|\(|)", text):
        if not rest and not name.startswith("_Z"):
            found.add(name)
    return found


def explain_failure(text: str) -> list[str]:
    out = []
    broken = sorted(set(re.findall(r"Unloading broken assembly (\S+)", text)))
    if "executeMethod class" in text and "could not be found" in text:
        out.append("Unity never compiled the project's editor scripts, so the build method doesn't exist")
    if broken:
        out.append("assemblies Unity unloaded as broken: " + ", ".join(broken))
    return out


def license_problem(text: str) -> bool:
    return bool(re.search(r"No valid Unity Editor license|License is not active|LICENSE SYSTEM.*(fail|error)|"
                          r"com\.unity\.editor\.headless|Unity has not been activated", text, re.I))


# ---------------------------------------------------------------------------------------------------- the whole job
def build(game, out=None, unity=None, version=None, install=False, assetripper=None, project=None, skip_rip=False,
          compression="Gzip", tries=3, log=print):
    from .detect import detect
    g = detect(game)
    if not g:
        raise SystemExit(f"{game}: not a Unity game (expected a folder with <Game>.exe and <Game>_Data)")
    # the status line and the interpreter warning are about static recompilation; Unity recompiles the C# itself
    log("\n".join(l for l in g.summary() if not l.startswith("status:") and "interpreter" not in l))
    if g.backend != "mono":
        raise SystemExit("The Unity WebGL rebuild needs a Mono game (one with <Game>_Data/Managed/Assembly-CSharp.dll). "
                         "This one is IL2CPP: its C# was compiled to machine code, so use 'Static recompilation' instead.")
    version = version or g.unity_version
    if not version:
        raise SystemExit("could not read the game's Unity version; pass --unity-version")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", g.name or g.source.name).strip("_") or "game"
    out = Path(out or Path.cwd() / "builds" / f"{name}_webgl").resolve()
    proj_root = Path(project).resolve() if project else out / "project"
    web = out / "web"

    # 1. the Unity Editor
    editor = find_editor(version, unity)
    if not editor or not has_webgl(editor):
        if not install:
            have = ", ".join(sorted(installed_editors())) or "none"
            raise SystemExit(f"Unity {version} with WebGL Build Support is needed (installed: {have}). "
                             f"Tick 'Install Unity automatically' (or pass --install), or install it from Unity Hub.")
        editor = install_editor(version, log)
    log(f"Unity Editor: {editor}")

    # 2. the project
    proj = proj_root / "ExportedProject" if (proj_root / "ExportedProject").is_dir() else proj_root
    if not skip_rip and not (proj / "Assets").is_dir():
        from .ripper import rip
        log("Exporting the game as a Unity project (game code kept as the original DLLs)...")
        proj = rip(g.source, proj_root, assetripper, fix=True, bodies=False,
                   settings={"ScriptExportMode": "DllExportWithoutRenaming", "ShaderExportMode": "Decompile"}, log=log)
    elif (proj / "Assets").is_dir():
        log(f"Using the project already in {proj}")
    if not (proj / "Assets").is_dir():
        raise SystemExit(f"no Unity project in {proj_root}")
    prepare(proj, g.data_dir, log)
    write_dlopen(proj, version, log)
    from .managed import rename_reserved
    rename_reserved(proj, log)

    # 3. build, adding stubs for missing native functions between tries
    web.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, tries + 1):
        log(f"Building for WebGL with Unity {version} (try {attempt}/{tries}); the first import of a big game can take an hour...")
        t0 = time.time()
        code, text = run_unity(editor, proj, web, log, compression)
        if "UNITYKIT_RESULT Succeeded" in text and (web / "index.html").exists():
            log(f"  built in {(time.time() - t0) / 60:.1f} min")
            break
        if license_problem(text):
            raise SystemExit("Unity needs a license to build: open Unity Hub, sign in, and add a free Personal license "
                             "(Preferences > Licenses > Add). Then press Build again.")
        missing = missing_symbols(text)
        if missing and attempt < tries:
            log(f"  {len(missing)} native functions are missing on the web: {', '.join(sorted(missing)[:10])}"
                + (" ..." if len(missing) > 10 else ""))
            write_stubs(proj, missing, log)
            continue
        errs = [l.strip() for l in text.splitlines() if re.search(r"error CS\d+|^Error|Exception:|Build Failed|Aborting", l)]
        for e in explain_failure(text) + list(dict.fromkeys(errs))[:25]:
            log("  " + e[:300])
        raise SystemExit(f"the Unity build failed (exit code {code}); the full log is {proj / 'Logs' / 'unitykit-build.log'}")
    else:
        raise SystemExit("the Unity build failed after adding stubs; see the log above")
    log(f"\ndone: {web}")
    return web


def main(argv=None):
    ap = argparse.ArgumentParser(description="rebuild a Mono Unity game with Unity's WebGL player")
    ap.add_argument("game", help="game folder or its .exe")
    ap.add_argument("-o", "--output", help="output folder (default builds/<game>_webgl)")
    ap.add_argument("--unity", help="Unity.exe to use (default: the installed Editor with the game's version)")
    ap.add_argument("--unity-version", help="Unity version to build with (default: the game's)")
    ap.add_argument("--install", action="store_true", help="install Unity Hub / the Editor / WebGL support when missing")
    ap.add_argument("--assetripper", help="AssetRipper folder or .exe")
    ap.add_argument("--project", help="Unity project folder (reused when it already exists)")
    ap.add_argument("--compression", choices=["Gzip", "Brotli", "Disabled"], default="Gzip")
    a = ap.parse_args(argv)
    build(a.game, a.output, a.unity, a.unity_version, a.install, a.assetripper, a.project, compression=a.compression)


if __name__ == "__main__":
    sys.exit(main())
