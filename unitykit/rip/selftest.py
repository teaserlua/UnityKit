"""RipKit self-test and tidy-up.

selftest   imports every module, builds a small throw-away Unity project in a temp folder, and runs every step
           that doesn't need Unity or a game install against it, for real. A step that stops with a clear
           RipKit message (e.g. "needs the FMOD package") counts as fine; a Python crash counts as a failure.
tidy       moves leftovers out of the RipKit folder (stale copies, __pycache__) into RipKit/_quarantine/<time>.
"""
import importlib
import pkgutil
import shutil
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = Path(__file__).resolve().parent
NEEDS_OUTSIDE = {"export", "il2_run", "compile", "optimize", "build", "serve", "split", "undo"}

SAMPLE = {
    "ProjectSettings/ProjectVersion.txt": "m_EditorVersion: 6000.4.3f1\n",
    "ProjectSettings/ProjectSettings.asset": "%YAML 1.1\nPlayerSettings:\n  m_StackTraceTypes: 010000000100000001000000010000000100000001000000\n"
                                             "  webGLDecompressionFallback: 0\n",
    "ProjectSettings/QualitySettings.asset": "%YAML 1.1\nQualitySettings:\n  m_QualitySettings:\n  - serializedVersion: 5\n    name: Low\n"
                                             "  - serializedVersion: 5\n    name: High\n  m_PerPlatformDefaultQuality:\n    WebGL: 5\n",
    "Assets/Scripts/Assembly-CSharp/Spawner.cs": "using UnityEngine;\npublic class Spawner : MonoBehaviour {\n"
                                                 "  void Update() { var all = FindObjectsByType<Transform>(FindObjectsSortMode.None); }\n"
                                                 "  string Save(string n) { return Application.persistentDataPath + \"\\\\\" + n; }\n}\n",
    "Assets/Scenes/Main.unity": "%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n--- !u!114 &1\nMonoBehaviour:\n  m_ObjectHideFlags: 0\n"
                                "  m_GameObject: {fileID: 0}\n  m_Enabled: 1\n  m_Script: {fileID: 11500000, guid: 0123456789abcdef0123456789abcdef, type: 3}\n"
                                "  m_Name: \n  m_EditorClassIdentifier: \n",
    "Assets/MonoBehaviour/URP.asset": "%YAML 1.1\n--- !u!114 &1\nMonoBehaviour:\n  m_RendererDataList:\n  - {fileID: 0}\n"
                                      "  m_MSAA: 4\n  m_MainLightShadowmapResolution: 4096\n  m_ShadowDistance: 150\n",
    "Assets/StreamingAssets/game.exe": "MZ",
}
LOG = ("DllNotFoundException: Unable to load DLL 'fmodstudio'. Tried the load the following dynamic libraries:\n"
       "RuntimeError: null function\n    at foo (x:1)\n"
       "The referenced script (Unknown) on this Behaviour is missing!\n")


def selftest(log=print):
    from .context import Context, StepError
    from . import pipeline
    fails = []
    # 1) every module imports (the GUI needs tkinter, which may be missing on a headless machine)
    for m in pkgutil.iter_modules([str(PKG)]):
        if m.name in ("launch",):
            continue
        try:
            importlib.import_module("unitykit.rip." + m.name)
        except ModuleNotFoundError as e:
            if m.name == "gui" and "tkinter" in str(e):
                log("  ⚠  gui: tkinter isn't installed in this Python (the app window needs python.org's Python)")
            else:
                fails.append(f"import {m.name}: {e}")
        except Exception as e:
            fails.append(f"import {m.name}: {type(e).__name__}: {e}")
    log("  modules: all import" if not fails else f"  modules: {len(fails)} problem(s)")

    # 2) every step that runs without Unity / a game, on a throw-away project
    tmp = Path(tempfile.mkdtemp(prefix="unitykit_selftest_"))
    try:
        proj = tmp / "Sample Export" / "ExportedProject"
        for rel, text in SAMPLE.items():
            p = proj / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        (proj / "Library" / "PackageCache").mkdir(parents=True)
        (tmp / "console.txt").write_text(LOG, encoding="utf-8")
        build = tmp / "Sample Export" / "Sample-Port"
        build.mkdir(parents=True)
        (build / "index.html").write_text("<html></html>", encoding="utf-8")
        lines = []
        ctx = Context(settings=dict(pipeline_settings()), log=lambda m: lines.append(m))
        ctx.set_target(proj.parent)
        opts = {"log_path": str(tmp / "console.txt"), "build_dir": str(build)}
        ok = skipped = 0
        for sid in pipeline.ORDER:
            st = pipeline.BY_ID.get(sid)
            if not st or sid in NEEDS_OUTSIDE or st.needs == "game" or st.backend:
                continue
            try:
                pipeline.run_step(ctx, sid, opts)
                ok += 1
            except StepError as e:
                skipped += 1
                lines.append(f"  (stopped with a message: {e})")
            except Exception as e:
                fails.append(f"step {sid}: {type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
        # spot checks that the steps really did their job
        ps = (proj / "ProjectSettings" / "ProjectSettings.asset").read_text()
        checks = [
            ("web settings", "webGLDecompressionFallback: 1" in ps),
            ("quality index", "WebGL: 0" in (proj / "ProjectSettings" / "QualitySettings.asset").read_text()),
            ("URP caps", "m_MSAA: 2" in (proj / "Assets" / "MonoBehaviour" / "URP.asset").read_text()),
            ("StreamingAssets trim", not (proj / "Assets" / "StreamingAssets" / "game.exe").exists()),
            ("hot spot report", (ctx.notes / "hot_paths.md").exists()),
            ("missing script placeholder", any((proj / "Assets" / "RipKit" / "Stripped").glob("*.cs"))),
            ("log doctor", (ctx.notes / "log_doctor.md").exists()),
            ("host script", (build / "serve.ps1").exists()),
            ("WebGL template", (proj / "Assets" / "WebGLTemplates" / "RipKit" / "index.html").exists()),
        ]
        # undo: putting the web-settings topic back must restore the original file
        try:
            pipeline.run_step(ctx, "undo", {"undo_topic": "webtune"})
            back = (proj / "ProjectSettings" / "ProjectSettings.asset").read_text()
            checks.append(("undo", back == SAMPLE["ProjectSettings/ProjectSettings.asset"]))
        except Exception as e:
            fails.append(f"step undo: {type(e).__name__}: {e}")
        for name, good in checks:
            if not good:
                fails.append(f"check failed: {name}")
        log(f"  steps: {ok} ran, {skipped} stopped with a RipKit message, {len(fails)} problem(s)")
        log(f"  checks: {sum(1 for _, g in checks if g)}/{len(checks)} passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for f in fails:
        log("  ✖ " + f)
    log("  ✓  self-test passed" if not fails else f"  ✖  self-test: {len(fails)} problem(s)")
    return not fails


def pipeline_settings():
    from .context import DEFAULT_SETTINGS
    s = dict(DEFAULT_SETTINGS)
    s["assetripper_exe"] = s["il2csharp_dir"] = s["euphoria_py"] = ""
    return s

