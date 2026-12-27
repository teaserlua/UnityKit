# UnityKit

**Port Unity games you own to the web.** UnityKit combines two tools in one window and one command-line interface:

- **UnityWasm** — static recompilation (machine code → C → WebAssembly) and the AssetRipper → Unity WebGL rebuild.
- **RipKit** — project fixes for the WebGL rebuild, including FMOD replacement, shader fixes, compile automation, `il2csharp` body transplantation, log diagnosis, backups, and undo.

> **Important:** UnityKit does not include games or game builds. Use only your own copies, and do not publish the output it creates.

## Contents

- [Choose a porting method](#choose-a-porting-method)
- [Getting started](#getting-started)
- [The UnityKit window](#the-unitykit-window)
- [Game detection and reconnaissance](#game-detection-and-reconnaissance)
- [Rip and export](#rip-and-export)
- [Fix the exported project](#fix-the-exported-project)
- [Build](#build)
- [Serve and test](#serve-and-test)
- [Logs and diagnostics](#logs-and-diagnostics)
- [Undo project changes](#undo-project-changes)
- [Unity WebGL rebuild: known limits](#unity-webgl-rebuild-known-limits)
- [Project layout](#project-layout)
- [What changed from the two source projects](#what-changed-from-the-two-source-projects)
- [Licences and credits](#licences-and-credits)

## Choose a porting method

| Method | Best fit | How it works |
|---|---|---|
| **Static recompilation** | Windows games that use IL2CPP or Mono (x64). Mono games require Unity 2018 or later, whose Mono runtime includes an interpreter. | The game's machine code is lifted to C and compiled to WebAssembly with Emscripten. A compatibility runtime provides Windows-like services for Win32, D3D11 → WebGPU, audio, and files. Nothing is decompiled. |
| **Unity WebGL rebuild** | Mono games are the fastest path because they use Unity's own WebGL player and can run at near-native speed. IL2CPP games and Android APKs export stub scripts, so they require `il2csharp` and manual work. | AssetRipper exports a Unity project, UnityKit repairs it, and Unity builds it for WebGL in batch mode. |

Use **Detect** on the Game page to see which method fits a game.

## Getting started

### Launch UnityKit

Run these commands from the UnityKit folder:

```powershell
python unitykit.py           # Open the window
python unitykit.py steps     # List every step, grouped by stage
python unitykit.py --help    # Show all commands
```

### Build the standalone executable

Install PyInstaller and run the build script:

```powershell
pip install pyinstaller
python build_exe.py
```

This creates `dist\UnityKit.exe`. With no arguments, the executable opens the window. With arguments, it runs the command-line interface.

The executable stores AssetRipper in a ZIP and extracts it on first use to:

```text
%LOCALAPPDATA%\UnityKit\tools\AssetRipper
```

### AssetRipper and private builds

The `tools/AssetRipper` directory in this repository contains your **AssetRipper Premium** copy and licence key. Keep the UnityKit folder and any `UnityKit.exe` built from it private.

To build an executable without the Premium copy, use:

```powershell
python build_exe.py --public
```

That executable downloads the free AssetRipper release (GPL-3.0) the first time it exports a project, or uses the AssetRipper path configured in Settings.

### Requirements

- **Python:** Python 3.11 or later, with `tkinter` (available from [python.org](https://www.python.org/)). Install the project dependencies:
  ```powershell
  pip install -r requirements.txt
  ```
- **Static recompilation:** Emscripten in `%USERPROFILE%\emsdk`, plus Rust (`cargo`) for the fast lifter.
- **Unity WebGL rebuild:** Unity with WebGL Build Support. UnityKit searches Unity Hub's install path; you can also install an editor with `unity --install`.

AssetRipper and `il2csharp` are included in `tools/AssetRipper` and `tools/il2csharp-improved`. They are also included in `UnityKit.exe`.

The built-in tools screen (**Rip / Export → Show built-in tools**) shows which copies are being used. `il2csharp` uses `iced-x86` and Capstone, which are listed in `requirements.txt` and bundled in the executable. Therefore, `UnityKit.exe` does not need a separate Python installation to run `il2csharp`.

Use **Logs → Toolchain check** or run `python unitykit.py doctor` to see which requirements are available.

## The UnityKit window

### Game and Project fields

The **Game** field accepts:

- A game folder containing `<Game>.exe` and `<Game>_Data`, or the game's `.exe` directly.
- An Android `.apk`, `.xapk`, `.apks`, or `.apkm` file.
- A folder containing split APKs, or an unpacked APK.

The **Project** field holds the AssetRipper export. Export fills this field in automatically. The line below the fields describes the detected game.

### Running and stopping steps

Each button starts its command in a child process and displays the output in the log. **Stop** ends the entire process tree, including AssetRipper, Unity, Emscripten, or the local server.

A **Dry run** previews a project step without writing any changes.

### Settings

Settings stores tool paths in:

```text
%USERPROFILE%\.unitykit.json
```

Empty path fields are detected automatically.

## Game detection and reconnaissance

| Step | Command | What it does |
|---|---|---|
| **Detect** | `info <game>` | Reports the Unity version, scripting backend (Mono or IL2CPP), platform, protections, potential web-porting issues (HDRP, FMOD, Addressables, native plugins, networking, and more), and the recommended porting method. |
| **Unpack APK** | `apk <file>` | Merges the base APK, configuration splits (`lib/<abi>`), asset packs, and Unity OBBs into `builds/<name>_apk`, then identifies the game. |
| **AOT check** | `aot <game or DLL folder>` | Mono games only; CLI only. Reads the game's DLLs and lists features that IL2CPP/WebGL cannot support (such as run-time code generation, threads, and sockets), native functions, and unresolved references. |
| **Detailed reconnaissance** | `run recon` | Runs the same checks on a game or an exported project. |
| **C# method names** | `symbols <game>` | For IL2CPP games, lists C# method names at their native addresses. |

### Android APK layout

For APK input:

- **Mono:** assemblies are in `assets/bin/Data/Managed/*.dll`.
- **IL2CPP:** the native library is in `lib/<abi>/libil2cpp.so`, and metadata is in `assets/bin/Data/Managed/Metadata/global-metadata.dat`.

UnityKit reads the Unity version from the game's data files.

### Protected APKs

Protected APKs are reported and processing stops with exit code `3`. UnityKit does not remove or work around these protections:

- `pairip`
- Play licensing (LVL)
- Packers and shells, including Jiagu, Bangcle/SecNeo, Legu, ijiami, NetEase, DexProtector, AppGuard, and Tencent ACE
- Encrypted IL2CPP metadata

Play Integrity is only noted. It is a server-side check, so its calls simply fail off-device.

Unprotected Android games continue through the AssetRipper path. **Static recompilation is for Windows builds only.**

## Rip and export

| Step | Command | What it does |
|---|---|---|
| **Show built-in tools** | `tools` | Shows which AssetRipper and `il2csharp` copies run, and whether `il2csharp` has `iced-x86` and Capstone available. |
| **Export with AssetRipper** | `run export --game G [--project P] [--scripts dll\|decompile]` | Runs AssetRipper without its GUI and exports to `builds/<game>_webgl/project` (or the path specified by `P`). `dll` keeps the original game DLLs; this is the recommended rebuild route for Mono. `decompile` writes C# and is intended for IL2CPP or code editing. The default is `dll` for Mono and `decompile` for IL2CPP. |
| **Run il2csharp** | `run il2_run` | For IL2CPP, recovers C# method bodies from x64/ARM64 code and metadata using the bundled `tools/il2csharp-improved`. |
| **Transplant method bodies / idioms** | `run il2_transplant,il2_idioms` | Fills AssetRipper stub methods with recovered method bodies that appear safe to use. |
| **Export and quick repair (CLI)** | `rip <game> <out>` | Runs export and quick repair in one operation. |

## Fix the exported project

### Automatic port

`run auto` runs every step marked **auto**, in order. Steps that do not apply are skipped—for example, IL2CPP-only steps on a Mono game, or Unity-dependent steps when Unity is not installed.

### Repair stages

| Group | What it does |
|---|---|
| **Quick repair** | `fixproject <project>` replaces package DLLs with the real Unity packages, repairs package shaders, and applies common crash fixes. |
| **Scripts** | Fixes self-calling properties and stub events, cleans up Cpp2IL attributes, and creates a WebGL risk report. The compile loop runs Unity in batch mode, applies automatic fixes, and repeats. Aggressive mode stubs code that cannot be fixed. You can also apply fixes from an `Editor.log`. |
| **Packages** | Finds exported copies of packages and replaces them with the real packages, re-pointing scene references as needed. |
| **Shaders** | Inventories package copies, oversized shaders, stubs, shaders without WebGL support, and built-in-render-pipeline-to-URP issues. It can fix shaders in place, remap package copies, replace broken shaders with working shaders that have the same name, Properties, and GUID, and replace shaders Unity reported as failing. |
| **Middleware / FMOD** | Replaces the precompiled Windows-only `FMODUnity.dll` with the official FMOD for Unity package matching the banks' version, including the HTML5 library, and re-points components. Also handles audio pausing while loading, Webworks shim fixes, neutralizing mobile SDKs in APK exports, placeholders for stripped scripts, and backslash save paths. |
| **Euphoria** | Runs the fixers in `Euphoria.py` when its path is configured in Settings. Euphoria is not bundled. |
| **WebGL preparation** | Trims StreamingAssets; adds `link.xml`; adds the WebGL build menu and full-window template; adjusts web release settings; uses lighter URP settings; and creates a hot-spot report and play-mode probe. It also applies texture and particle caps. |

### Project-change safety

RipKit's project steps are designed to preserve the original files:

- Nothing is deleted. Removed files are moved to `<export>/UpgradeQuarantine/<topic>/`.
- Every edited file is backed up first to `<export>/_unitykit/backup_<topic>/`.
- Reports are written to `<export>/_unitykit/`.

## Build

| Group / step | Command | What it does |
|---|---|---|
| **Static recompilation** | `build <game>` | Builds to `builds/<game>/web`. Options include the renderer (`webgpu` or `webgl2`), threading mode (`coop` or `real`), and compression. Additional CLI options include `--memory64`, `--opt`, `--resolution`, `--lift-only`, and `--publish`. Publish mode omits the debug panel and FPS display and loads everything first. |
| **Find or install Emscripten** | `emsdk [--install]` | Locates Emscripten or installs it. |
| **Unity WebGL rebuild** | `webgl <game> [--install] [--project P]` | Runs a one-click rebuild: exports the original DLLs, applies quick repair, and builds with Unity in batch mode. Stubs for missing native functions are added between build attempts. |
| **Build an already-fixed project** | `build_step --project P` | Builds the project after **Fix project**. A Debug build includes symbols and stack traces. |
| **Split oversized files** | `split --build-dir B` | Splits files that exceed the host's file-size limit and creates the `sw.js` joiner. |
| **Find or install a Unity Editor** | `unity [--install VERSION]` | Lists installed Unity Editors or installs one with WebGL support. |

### Incremental static builds

Rebuilding a static build only repeats work when its inputs have changed:

1. **The lift is skipped** when the game's binaries (content hashes) and the lifter (Rust sources and Python recompiler) are unchanged since the previous lift. Inputs are recorded in `builds/<game>/lift_inputs.json`. Use **Lift again** or `--relift` to force a new lift.
2. **C files are written only when their text changes.** An object file (`.o`) is recompiled only when it is older than its C file or `rt.h` / `sse.h`, or when the compiler flags have changed. Before compiling, the log reports how many game files need recompilation (`N of M`).
3. **Game data is repackaged per file.** Unchanged files keep their existing blocks.
4. UnityKit does not delete `gen/` or the object folders.

### Build overrides

Files in `builds/<game>/overrides/<path under the game folder>` replace the corresponding game files in the web package. For example:

```text
builds/<game>/overrides/MyGame_Data/StreamingAssets/x.bundle
```

The original game folder is never modified. Use **Build → Overrides folder** to create and open the overrides folder.

## Serve and test

| Step | Command | What it does |
|---|---|---|
| **Serve and open** | `serve <build> [--port 8080]` | Selects a server based on the build type. Static builds receive COOP/COEP headers for threads and WebGPU. Unity WebGL builds receive the required WASM/GZIP MIME types and `Service-Worker-Allowed`. Open the page in Chrome or Edge. |
| **Create a no-install host script** | `run host_ps --build-dir B` | Creates `serve.ps1` and a `.bat` file for hosting a Unity WebGL build. |
| **Recompress / identify a crash address** | `recompress <build>` / `addr <build> <hex>` | Recompresses a static build or names a crash address. |

## Logs and diagnostics

| Step | Command | What it does |
|---|---|---|
| **Log doctor** | `logs <file> [--project P]` | Reads a saved browser console log (DevTools → Console → Save as…) or Unity's `Editor.log`, then reports fixes for recognized problems. It covers missing or unlinked FMOD, Webworks, stripped scripts, unsupported shaders, null-function crashes, out-of-bounds crashes, and more. When a project is specified, it also writes `_unitykit/log_doctor.md`. Logs larger than 64 MB are read from the end. |
| **Toolchain check** | `doctor` | Checks the installed tools and toolchain. |
| **Self-test** | `selftest` | Runs every Unity-free project step against a temporary project. |

## Undo project changes

| Step | Command | What it does |
|---|---|---|
| **List undo topics** | `run undo_list --project P` | Lists every topic for which project steps created backups or quarantined files. |
| **Undo a topic** | `run undo --undo-topic T --project P` | Restores backups, moves quarantined files back, and sets added folders aside. Before overwriting anything, the undo operation saves the current version to `_unitykit/undo_<time>/`, so the undo itself can also be undone. |

## Unity WebGL rebuild: known limits

- **Native functions:** Missing native functions receive stubs that return zero. Their signatures are inferred from IL2CPP C++, or—when that information is unavailable, as with Unity 2020 and earlier—from the DLLs' own `[DllImport]` signatures. Functions that take structs by value, and functions reported as `no signature found`, require hand-written stubs. C++ symbols are never stubbed.
- **Named native DLLs:** Unity 2020 and earlier do not link named native DLLs such as `[DllImport("x")]`. These calls receive no stub and throw `DllNotFoundException`. The `dlopen` shim makes the exception catchable; previously, the player aborted.
- **Assembly-CSharp:** The exported copy of `Assembly-CSharp.dll` is renamed to `Assembly_CSharp.dll`. The Editor reserves the original name and had written the scripts' scene data without fields.
- **Compatibility fixes:** The two fixes above, along with an empty WebGL template setting, are applied by `webgl` and by the **Fix project** step `web_compat`. The Build operation runs this step; its undo topic is `webcompat`.
- **Unity environment:** `EMSDK`, `EMSCRIPTEN`, and `PYTHONHOME` environment variables are hidden from Unity. Otherwise, Unity could use the Emscripten environment instead of its own.
- **Unsupported features:** Threads, sockets, and run-time code generation cannot be fixed automatically. The `aot` check detects these before import.
- **Editor version:** The Unity Editor version must match the game's version for a WebGL rebuild. UnityKit searches Unity Hub, the Settings editor folder, and the configured `Unity.exe` path.
- **Addressables and AssetBundles:** Bundles built for Windows may not load in WebGL.

### Tests

```powershell
python tests/test_managed.py
python unitykit.py selftest
```

## Project layout

```text
unitykit.py / UnityKit.bat / unitykit_app.pyw
    Entry points. Running without arguments opens the window.

unitykit/
    Detection, APK input, AssetRipper driver, Unity WebGL rebuild,
    CLI, window, and stage list (stages.py).

unitykit/rip/
    Project fixers from RipKit 1.4.3 (pipeline.py lists them),
    C# templates, and web-port scripts.

engine/uewasm/
    Static recompiler and its Win32/D3D11/WebGPU runtime (from UEWASM, AGPL-3.0).

tools/AssetRipper/
    AssetRipper (your Premium copy; local use only).

tools/il2csharp-improved/
    IL2CPP method-body recovery (MIT; includes RipKit's ARM64 lifter).

build_exe.py
    Packages everything as dist/UnityKit.exe.

builds/
    Build output (next to UnityKit.exe when packaged).
```

## What changed from the two source projects

### AssetRipper

- Export uses UnityWasm's headless driver. It configures AssetRipper, supports Premium, and does not require the GUI.
- This replaces RipKit's driver, which controlled the GUI.
- AssetRipper is built into UnityKit as a local copy of the installation from your Downloads folder.

### il2csharp

RipKit's `il2csharp-improved`, including its ARM64 lifter, is built in and used by both the IL2CPP steps and `rip`. Inside the executable, it runs on the executable's own Python environment.

### Unity Editors

Unity Editor discovery combines both tools' search methods: Unity Hub's install path, manually located editors, and the path configured in Settings.

### RipKit changes

- RipKit's main-menu credit was removed. This includes the **Port by …** step, its settings, and the WebGL template line.
- Two fixes were made to RipKit:
  - The log doctor reads only the end of very large logs. Previously, a 4 GB `Editor.log` could crash it.
  - A nonexistent path now produces an error message instead of a traceback.
- The project notes folder is now `_unitykit/` (RipKit used `_ripkit/`). Internal C# names such as `RipKitWebPort` and `[RipKit]` log markers remain unchanged, so the Unity side is unaffected.

## Licences and credits

- **UEWASM:** `engine/uewasm` comes from UEWASM and is licensed under AGPL-3.0 (`engine/uewasm/LICENSE`). UnityKit includes it, so UnityKit is distributed under the same licence.
- **il2csharp-improved:** `tools/il2csharp-improved` is MIT-licensed, © 2026 mynamescrax (`tools/il2csharp-improved/LICENSE`). This licence does not cover game data or decompiled output.
- **RipKit:** `unitykit/rip/` is based on RipKit 1.4.3 by Larpman ([wasm.rip](https://wasm.rip)). RipKit is distributed without a licence file, so its code is used here for your own use only. Do not redistribute UnityKit with that code unless its author permits it.
- **Euphoria.py:** By @dudeluther1232 and @shxyder. It has no licence and is not bundled. UnityKit only runs your copy when you point Settings to it.
