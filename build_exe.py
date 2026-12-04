"""Packages UnityKit as one .exe (needs: pip install pyinstaller).
    python build_exe.py  ->  dist/UnityKit.exe

The exe holds the window, the command line and the recompiler: the runtime's C sources and web glue (with the
x86-to-wasm JIT and everything else the browser runtime has), the Rust lifter (built here, so PCs without Rust get it)
monoaot.exe (Mono AOT), the project-fix steps with their templates and web-port scripts, and il2csharp-improved
(MIT). Building a game still needs Emscripten (static recompile) or Unity (WebGL rebuild) on the PC; Logs > Toolchain
check lists what is there.

If tools/AssetRipper holds an AssetRipper, it goes in as one zip, unpacked once into %LOCALAPPDATA%/UnityKit/tools on
first use. Only bundle the free AssetRipper (GPL-3.0) in an exe you share.
    python build_exe.py --public   leaves AssetRipper out (the exe downloads the free AssetRipper on first export)"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENG = HERE / "engine" / "Wasm"
NAME = "UnityKit"


def _has(mod):
    try:
        __import__(mod)
        return True
    except ImportError:
        return False


def main():
    work = HERE / "build"
    work.mkdir(exist_ok=True)
    sep = ";" if sys.platform == "win32" else ":"
    # the runtime: C sources and web glue only (no object files)
    rt = work / "runtime"
    shutil.rmtree(rt, ignore_errors=True)
    shutil.copytree(ENG / "runtime", rt, ignore=shutil.ignore_patterns("*.o", "*.obj", "__pycache__"))
    # the Rust lifter, built here
    rl = ENG / "rustlift"
    lift = rl / "target" / "release" / ("uewlift.exe" if sys.platform == "win32" else "uewlift")
    cargo = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
    subprocess.run([cargo, "build", "--release", "--manifest-path", str(rl / "Cargo.toml")], check=True)
    # Mono's AOT host (unitykit/aot), built once with MSVC
    sys.path.insert(0, str(HERE))
    from unitykit import aot
    monoaot = aot.tool()
    data = [
        (rt, "runtime"),
        (rl / "src", "rustlift/src"), (rl / "Cargo.toml", "rustlift"), (lift, "rustlift/target/release"),
        (ENG / "Wasm" / "recomp" / "stdcall32.json", "Wasm/recomp"),
        (ENG / "Wasm" / "assets", "Wasm/assets"),
        (HERE / "unitykit" / "assets", "unitykit/assets"),
        (monoaot, "unitykit/aot"), (HERE / "unitykit" / "aot" / "monoaot.c", "unitykit/aot"),
        # project steps: C# templates, the WebGL template, the splitter / servers, il2csharp overlay
        (HERE / "unitykit" / "rip" / "templates", "unitykit/rip/templates"),
        (HERE / "unitykit" / "rip" / "webport", "unitykit/rip/webport"),
        (HERE / "unitykit" / "rip" / "il2csharp_overlay", "unitykit/rip/il2csharp_overlay"),
        (HERE / "tools" / "il2csharp-improved", "tools/il2csharp-improved"),
    ]
    public = "--public" in sys.argv
    ar = HERE / "tools" / "AssetRipper"
    if not public and any(ar.glob("AssetRipper*.exe")):
        import zipfile
        az = work / "tools" / "AssetRipper.zip"
        az.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(az, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for f in sorted(ar.iterdir()):
                if f.is_file() and f.suffix.lower() != ".log":
                    z.write(f, f.name)
        data.append((az, "tools"))
        print(f"AssetRipper bundled ({az.stat().st_size / 1048576:.0f} MB zip)" +
              (" - licensed build: do not share this exe" if (ar / "premium-access.key").exists() else ""))
    elif public:
        print("--public: AssetRipper left out")
    # UEW_DIST: another output folder (e.g. while an older UnityKit.exe is still open in dist)
    DIST = Path(os.environ.get("UEW_DIST") or HERE / "dist")
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed", "--name", NAME,
           "--icon", str(HERE / "unitykit" / "assets" / "unitykit.ico"),
           "--paths", str(HERE), "--paths", str(ENG),
           "--collect-submodules", "unitykit", "--collect-submodules", "Wasm",
           "--collect-all", "iced_x86", *(["--collect-all", "capstone"] if _has("capstone") else []), "--hidden-import", "psutil",
           "--exclude-module", "playwright", "--exclude-module", "numpy", "--exclude-module", "greenlet",
           "--exclude-module", "matplotlib", "--exclude-module", "PIL",
           "--hidden-import", "tkinter.filedialog", "--hidden-import", "tkinter.messagebox", "--hidden-import", "tkinter.ttk",
           # what emsdk.py imports, for installing Emscripten with the app's own Python (--run-py)
           *[x for m in ("tarfile", "zipfile", "sysconfig", "urllib.request", "urllib.parse", "ssl", "winreg", "ctypes.wintypes",
                         "copy", "platform", "multiprocessing", "runpy",
                         # il2csharp (IL2CPP method bodies), run with --run-py from the Unity project tab
                         "dataclasses", "bisect", "concurrent.futures", "tempfile", "types", "typing", "math", "struct",
                         "collections", "json", "time") for x in ("--hidden-import", m)],
           "--distpath", str(DIST), "--workpath", str(work / "pyi"), "--specpath", str(work)]
    for src, dst in data:
        cmd += ["--add-data", f"{src}{sep}{dst}"]
    cmd.append(str(HERE / "unitykit_app.pyw"))
    subprocess.run(cmd, check=True)
    exe = DIST / f"{NAME}.exe"
    print(f"built {exe} ({exe.stat().st_size / 1048576:.1f} MB)")


if __name__ == "__main__":
    main()
