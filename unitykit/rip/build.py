"""Find the right Unity editor, run it in batch mode, then split and serve the WebGL build."""
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from .context import StepError

HERE = Path(__file__).resolve().parent
LOG_GREP = re.compile(r"error CS\d+|Shader error in|Failed to load|Exception|DllNotFoundException|"
                      r"Compilation failed|Build (?:succeeded|Failed|completed)|\[RipKit\]|Scripts have compiler errors|"
                      r"Aborting batchmode|another Unity instance", re.I)
NOT_ERRORS = re.compile(r"UIRenderDevice:EvaluateChain|CoreBusinessMetrics|Tests\.dll not valid|"
                        r"Reduced additional punctual light", re.I)


def project_unity_version(project):
    pv = Path(project) / "ProjectSettings" / "ProjectVersion.txt"
    if pv.exists():
        m = re.search(r"m_EditorVersion:\s*(\S+)", pv.read_text(errors="replace"))
        if m:
            return m.group(1)
    return None


def editor_dirs(settings):
    dirs = []
    if settings.get("unity_editors_dir"):
        dirs.append(Path(settings["unity_editors_dir"]))
    # Unity Hub's "secondary install path"
    appdata = os.environ.get("APPDATA")
    if appdata:
        f = Path(appdata) / "UnityHub" / "secondaryInstallPath.json"
        try:
            p = json.loads(f.read_text())
            if p:
                dirs.append(Path(p))
        except Exception:
            pass
    return [d for d in dirs if d.is_dir()]


def installed_editors(settings):
    """{version: Unity.exe path}"""
    out = {}
    try:
        from .. import webgl as _uk
        out.update({v: Path(p) for v, p in _uk.installed_editors().items()})
    except Exception:
        pass
    for d in editor_dirs(settings):
        for v in d.iterdir():
            exe = v / "Editor" / ("Unity.exe" if os.name == "nt" else "Unity")
            if exe.exists():
                out[v.name] = exe
    return out


def _vkey(v):
    """'6000.4.10f1' -> (6000, 4, 10, rank of f/p/b/a, 1) for ordering."""
    m = re.match(r"(\d+)\.(\d+)\.(\d+)([abfp]?)(\d*)", v or "")
    if not m:
        return (0, 0, 0, 0, 0)
    rank = {"a": 0, "b": 1, "f": 2, "p": 3, "": 2}[m.group(4)]
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), rank, int(m.group(5) or 0))


def closest_editor(version, editors):
    """Closest installed editor: same year.minor first (nearest patch), then same year (nearest minor), then the
    nearest year. On a tie the newer one wins - upgrading a project is safer than downgrading it."""
    want = _vkey(version)
    cands = [v for v in editors if _vkey(v)[0]]
    if not cands:
        return None

    def score(v):
        k = _vkey(v)
        tier = 0 if k[:2] == want[:2] else (1 if k[0] == want[0] else 2)
        if tier == 0:
            dist = abs(k[2] - want[2]) * 10 + abs(k[3] - want[3])
        elif tier == 1:
            dist = abs(k[1] - want[1])
        else:
            dist = abs(k[0] - want[0])
        return (tier, dist, k < want)          # False (newer) sorts before True (older)
    return min(cands, key=score)


def find_unity(ctx, version=None):
    s = ctx.settings
    if s.get("unity_exe_override") and Path(s["unity_exe_override"]).exists():
        return Path(s["unity_exe_override"])
    version = version or (project_unity_version(ctx.project) if ctx.project else None)
    eds = installed_editors(s)
    if version and version in eds:
        return eds[version]
    if version and eds:
        pick = closest_editor(version, eds)
        if pick:
            way = "upgrading" if _vkey(pick) > _vkey(version) else "downgrading"
            ctx.warn(f"Unity {version} isn't installed; using the closest one, {pick} ({way})"
                     + ("" if pick.split(".")[:2] == version.split(".")[:2] else
                        " - a different Unity line: expect API changes and a long reimport"))
            return eds[pick]
    if eds:
        raise StepError(f"Unity {version or '?'} isn't installed. Installed: {', '.join(sorted(eds))}. "
                        "Install it from Unity Hub (with WebGL Build Support) or set the editor path in Settings.")
    raise StepError("No Unity editor found. Set the Unity Hub editors folder (or Unity.exe) in Settings.")


def run_unity(ctx, extra_args, log_name, timeout_min=240, nographics=True):
    """Run Unity in batch mode on the project and stream the interesting log lines. Returns (code, log_path)."""
    exe = find_unity(ctx)
    log_path = ctx.notes / log_name
    ctx.notes.mkdir(parents=True, exist_ok=True)
    if (ctx.project / "Temp" / "UnityLockfile").exists():
        ctx.warn("Temp/UnityLockfile exists - if the editor has this project open, close it first")
    args = [str(exe), "-batchmode"] + (["-nographics"] if nographics else []) + ["-accept-apiupdate", "-projectPath", str(ctx.project),
            "-logFile", str(log_path)] + list(extra_args)
    ctx.log("  $ " + " ".join(f'"{a}"' if " " in a else a for a in args))
    if ctx.dry_run:
        ctx.log("  (dry run - Unity not started)")
        return 0, log_path
    if log_path.exists():
        try:
            log_path.unlink()
        except OSError:
            pass
    from ..webgl import unity_env
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=unity_env(),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    pos = 0
    start = time.time()
    seen = set()
    while True:
        ret = proc.poll()
        if log_path.exists():
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
                for line in chunk.splitlines():
                    if LOG_GREP.search(line) and not NOT_ERRORS.search(line):
                        key = line.strip()[:300]
                        if key not in seen:
                            seen.add(key)
                            if len(seen) < 400:
                                ctx.log("    " + key)
            except OSError:
                pass
        if ret is not None:
            break
        if ctx.cancel_flag:
            proc.kill()
            raise StepError("cancelled (Unity killed)")
        if time.time() - start > int(ctx.settings.get("unity_timeout_min") or timeout_min) * 60:
            proc.kill()
            raise StepError(f"Unity timed out after {int(ctx.settings.get('unity_timeout_min') or timeout_min)} min. A "
                            "first import can take hours: run it again and it continues where it stopped (Library/ "
                            "is kept), or raise unity_timeout_min in ~/.unitykit.json")
        time.sleep(1.0)
    mins = (time.time() - start) / 60
    ctx.log(f"  Unity exited with code {proc.returncode} after {mins:.1f} min. Log: {log_path}")
    return proc.returncode, log_path


def compile_project(ctx):
    """Open the project headless so it imports and compiles, then quit."""
    return run_unity(ctx, ["-quit"], "unity_compile.log")


def build_webgl(ctx, out_dir=None):
    out = Path(out_dir).resolve() if out_dir else ctx.base / (ctx.recon.name.replace(" ", "") + "-Port" if ctx.recon else "WebGL-Port")
    if not (ctx.assets / "Editor" / "RipKit" / "RipKitWebPort.cs").exists() and not ctx.dry_run:
        raise StepError("RipKitWebPort.cs isn't in the project yet - run 'Install WebGL build menu' first")
    code, log = run_unity(ctx, ["-quit", "-buildTarget", "WebGL", "-executeMethod", "RipKitWebPort.BuildFromCommandLine",
                                "-ripkitOut", str(out)], "unity_build.log", nographics=False)
    if ctx.dry_run:
        return out
    txt = log.read_text(errors="replace") if log.exists() else ""
    if "[RipKit] Build Succeeded" in txt:
        ctx.ok(f"Build succeeded -> {out}")
        return out
    if "executeMethod class" in txt and "could not be found" in txt:
        broken = sorted(set(re.findall(r"Unloading broken assembly (\S+)", txt)))
        ctx.warn("Unity never compiled the project's editor scripts, so the build method doesn't exist"
                 + (f"; it unloaded these game DLLs as broken: {', '.join(broken)}" if broken else ""))
        ctx.warn("run Logs > Log doctor on the Unity log, or Fix project > Compile loop, for the cause")
    errs = sorted(set(re.findall(r"^.*error CS\d+.*$", txt, re.M)))[:20]
    for e in errs:
        ctx.warn(e.strip())
    raise StepError(f"Build failed (exit {code}). See {log}")


def _py(ctx):
    """runs a helper script: the Python in Settings, this Python, or UnityKit.exe's own (--run-py)"""
    py = ctx.settings.get("python_exe")
    if py:
        return [py]
    return [sys.executable, "--run-py"] if getattr(sys, "frozen", False) else [sys.executable]


def split_build(ctx, build_dir):
    build_dir = Path(build_dir)
    if not (build_dir / "index.html").exists():
        raise StepError(f"No index.html in {build_dir}")
    originals = build_dir.parent / (build_dir.name + "-unsplit-originals")
    args = [*_py(ctx), str(HERE / "webport" / "webport_split.py"), str(build_dir), str(HERE / "webport"), str(originals)]
    ctx.log("  $ " + " ".join(args))
    if ctx.dry_run:
        return
    env = dict(os.environ, WEBPORT_PART_MB=str(ctx.settings.get("split_mb", 19)))
    p = subprocess.run(args, capture_output=True, text=True, env=env,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for line in (p.stdout + p.stderr).splitlines():
        ctx.log("    " + line)
    if p.returncode != 0:
        raise StepError("splitter failed")
    if not (build_dir / "split-files.json").exists():
        raise StepError("split-files.json is missing after splitting")
    ctx.ok("Split done (originals kept in %s)" % originals.name)


_server = {"proc": None}


def serve(ctx, build_dir, open_browser=True):
    build_dir = Path(build_dir)
    stop_serving()
    port = int(ctx.settings.get("serve_port", 3000))
    args = [*_py(ctx), str(HERE / "webport" / "serve_local.py"), str(build_dir), str(port)]
    ctx.log("  $ " + " ".join(args))
    _server["proc"] = subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    url = f"http://localhost:{port}/"
    ctx.ok(f"Serving {build_dir.name} at {url}  (open DevTools > Console to see Unity's log)")
    if open_browser:
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    return url


def write_host_script(ctx, build_dir):
    """serve.ps1 + a .bat next to index.html: hosts the build with PowerShell alone (no Python)."""
    build_dir = Path(build_dir)
    if not (build_dir / "index.html").exists():
        raise StepError(f"No index.html in {build_dir}")
    port = int(ctx.settings.get("serve_port", 3000))
    ps = (HERE / "webport" / "serve.ps1").read_text(encoding="utf-8").replace("__PORT__", str(port))
    bat = '@echo off\r\npowershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0serve.ps1"\r\n'
    if ctx.dry_run:
        ctx.log(f"  [dry run] would write serve.ps1 and 'Host on localhost {port}.bat' into {build_dir}")
        return
    (build_dir / "serve.ps1").write_text(ps, encoding="utf-8")
    (build_dir / f"Host on localhost {port}.bat").write_bytes(bat.encode("ascii"))
    ctx.ok(f"Double-click 'Host on localhost {port}.bat' in {build_dir.name} to play at http://localhost:{port}/")


def stop_serving():
    p = _server.get("proc")
    if p and p.poll() is None:
        p.terminate()
    _server["proc"] = None
