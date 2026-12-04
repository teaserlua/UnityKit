UnityKit
Ports Unity games you own to the web. It merges two tools into one window and one command line:

UnityWasm: static recompilation (machine code → C → WebAssembly) and the AssetRipper → Unity WebGL rebuild.
RipKit: project fixers for that rebuild: FMOD swap, shaders, compile loop, il2csharp body transplant, log doctor, backups and undo.
No games or builds are included. Use only your own copies, and don't publish what it makes.

Which method fits
Method	Fits	How
Static recompilation	Windows games, IL2CPP or Mono (x64; Mono needs Unity 2018+, whose Mono has an interpreter)	The game's machine code is lifted to C and built with Emscripten, with a runtime that stands in for Windows (Win32, D3D11 → WebGPU, audio, files). Nothing is decompiled.
Unity WebGL rebuild	Mono games: the fast path (Unity's own WebGL player, near-native speed). IL2CPP games and Android APKs only export stub scripts, so they need il2csharp and hand work.	AssetRipper exports a Unity project, Fix project repairs it, Unity builds it for WebGL in batch mode.
Detect (Game page) tells you which one fits each game.

Start
python unitykit.py            the window
python unitykit.py steps      every step, by stage
python unitykit.py --help     every command
Or build the single exe with python build_exe.py (needs pip install pyinstaller). That makes dist\UnityKit.exe: with no arguments it opens the window, and with arguments it is the command line.

The exe carries AssetRipper as one zip, unpacked once into %LOCALAPPDATA%\UnityKit\tools\AssetRipper on first use.

tools/AssetRipper here is your AssetRipper Premium, with your licence key. Keep this UnityKit folder and the UnityKit.exe built from it to yourself. python build_exe.py --public makes an exe without it: that exe downloads the free AssetRipper (GPL-3.0) on first export, or uses the path in Settings.

Requirements:

Python 3.11+ with tkinter (python.org), then pip install -r requirements.txt.
For static recompilation: Emscripten in %USERPROFILE%\emsdk, and Rust (cargo) for the fast lifter.
For the Unity WebGL rebuild: Unity with WebGL Build Support (found through Unity Hub's install path, or installed with unity --install).
AssetRipper and il2csharp are built in (tools/AssetRipper, tools/il2csharp-improved; inside UnityKit.exe too). unitykit tools (Rip / Export > Show built-in tools) shows which copy runs. il2csharp uses iced-x86 and capstone (in requirements.txt, and bundled in the exe), so UnityKit.exe needs no separate Python for it.
Logs > Toolchain check (unitykit doctor) shows what is there.
The window
The Game box takes:

a game folder (<Game>.exe + <Game>_Data) or its .exe;
an Android .apk, .xapk, .apks or .apkm;
a folder of split APKs, or an unpacked APK.
The Project box holds the AssetRipper export. Export fills it in. The line under the boxes says what the game is.

Each button runs the command line in a child process and shows its output in the log. Stop ends the whole process tree: AssetRipper, Unity, Emscripten or the server.

Dry run previews any project step without writing anything.

Settings holds tool paths and is saved in %USERPROFILE%\.unitykit.json. Empty boxes are found automatically.

Game: detect and recon
Step	Command	What it does
Detect	info <game>	Unity version, Mono or IL2CPP, platform, protections, what will hurt on the web (HDRP, FMOD, Addressables, native plugins, networking...), and which method fits.
Unpack APK	apk <file>	Merges the base APK, config splits (lib/<abi>), asset packs and Unity OBBs into builds/<name>_apk and identifies the game.
AOT check	aot <game or DLL folder>	Mono, CLI only: reads the game's DLLs and lists what IL2CPP/WebGL can't do (run-time code generation, threads, sockets...), its native functions, and references nothing provides.
Recon (detailed)	run recon	The same checks on a game or an exported project.
C# method names	symbols <game>	IL2CPP: C# names at their native addresses.
APK input. Mono is assets/bin/Data/Managed/*.dll. IL2CPP is lib/<abi>/libil2cpp.so + assets/bin/Data/Managed/Metadata/global-metadata.dat. The Unity version is read from the data files.

Protected APKs are reported and stop there (exit code 3). UnityKit never removes or works around these:

pairip;
Play licensing (LVL);
packers and shells (Jiagu, Bangcle/SecNeo, Legu, ijiami, NetEase, DexProtector, AppGuard, Tencent ACE);
encrypted IL2CPP metadata.
Play Integrity is only noted: it is a server-side check whose calls simply fail off-device.

Unprotected Android games go on to the AssetRipper path. Static recompilation is for Windows builds only.

Rip / Export
Step	Command	What it does
Show built-in tools	tools	Which AssetRipper and il2csharp run, and whether il2csharp has iced-x86 / capstone.
Export with AssetRipper	run export --game G [--project P] [--scripts dll|decompile]	Headless AssetRipper into builds/<game>_webgl/project (or P). dll keeps the original game DLLs: Mono, the best route to a rebuild. decompile writes C#: IL2CPP, or to edit code. The default is dll for Mono and decompile for IL2CPP.
Run il2csharp	run il2_run	IL2CPP: recovers C# method bodies from x64/ARM64 code + metadata (bundled tools/il2csharp-improved).
Transplant / idioms	run il2_transplant,il2_idioms	Fills AssetRipper's stub methods with the bodies that look safe.
(CLI) export + quick repair	rip <game> <out>	Both in one go.
Fix project: scripts, packages, shaders, middleware/FMOD
Auto port (run auto) runs every step marked (auto) in order. Steps that don't apply are skipped: IL2CPP-only steps on a Mono game, and Unity steps when Unity is missing.

Group	Steps
Quick repair	fixproject <project>: package DLLs → the real Unity packages, package shaders, common crash fixes.
Scripts	Self-calling properties, stub events, Cpp2IL attribute clean-up + WebGL risk report. Compile loop (Unity batch compile → auto-fix → repeat; Aggressive stubs what can't be fixed). Fix from an Editor.log.
Packages	Find exported package copies, swap them for the real packages (scene refs re-pointed).
Shaders	Inventory (package copy / huge / stub / no-webgl / birp-in-urp...), fix in place, remap package copies, replace broken shaders with a working one with the same name, Properties and GUID, and replace the ones Unity reported as failing.
Middleware / FMOD	Swap FMOD: the precompiled Windows-only FMODUnity.dll → the official FMOD for Unity package (same version as the banks) with the html5 lib, components re-pointed. Also: audio pause while loading, Webworks shim fixes, neutralize mobile SDKs (APK exports), placeholders for stripped scripts, backslash save paths.
Euphoria	Runs Euphoria.py's fixers if you set its path in Settings (it is not bundled).
WebGL prep	Trim StreamingAssets, link.xml, WebGL build menu + full-window template, web release settings, lighter URP, hot-spot report, play-mode probe, texture/particle caps.
Safety, from RipKit:

Nothing is deleted. Removed files move to <export>/UpgradeQuarantine/<topic>/.
Every edited file is first backed up to <export>/_unitykit/backup_<topic>/.
Reports go to <export>/_unitykit/.
Build
Group	Step	Command
Static recompile	Static recompile: builds/<game>/web. Options: renderer (webgpu/webgl2), threads (coop/real), compress. More on the CLI: --memory64, --opt, --resolution, --lift-only, --publish (no debug panel or fps, loads everything first)...	build <game>
Emscripten: where it is / install it	emsdk [--install]
Unity WebGL rebuild	One-click rebuild: export (original DLLs) + quick repair + Unity batch build. Stubs for missing native functions are added between tries.	webgl <game> [--install] [--project P]
Build the fixed project (after Fix project); Debug build adds symbols and stack traces	run build_step --project P
Split files over the host limit + sw.js joiner	run split --build-dir B
Installed Unity Editors / install one with WebGL	unity [--install VERSION]
Rebuilding a static build only redoes what changed.

The lift is skipped when the game's binaries (content hashes) and the lifter (Rust sources, Python recompiler) are unchanged since the last lift. The inputs are recorded in builds/<game>/lift_inputs.json. Lift again / --relift forces a lift.
A lift writes a C file only when its text changed. A .o is recompiled only when it is older than its C file or rt.h/sse.h, or the compiler flags changed. The log says N of M game files to recompile before compiling.
Game data is repackaged per file. Unchanged files keep their blocks.
Nothing in UnityKit deletes gen/ or the object folders.
Overrides. Files in builds/<game>/overrides/<path under the game folder> replace the game's own in the web package, for example overrides/MyGame_Data/StreamingAssets/x.bundle. The game folder is never touched. Build > Overrides folder creates and opens the folder.

Serve / Test
Step	Command
Serve and open. It picks the server from the build: static builds get COOP/COEP headers (threads, WebGPU), and Unity WebGL builds get wasm/gzip types and Service-Worker-Allowed. Open it in Chrome or Edge.	serve <build> [--port 8080]
No-install host script (serve.ps1 + .bat) for a Unity WebGL build	run host_ps --build-dir B
Recompress a static build / name a crash address	recompress <build>, addr <build> <hex>
Logs
Step	Command
Log doctor: a saved browser console (DevTools > Console > Save as...) or Unity's Editor.log → the fix for every problem it knows. It covers FMOD missing/unlinked, Webworks, stripped scripts, unsupported shaders, null-function / out-of-bounds crashes and more. With a project it also writes _unitykit/log_doctor.md. Logs over 64 MB are read from the end.	logs <file> [--project P]
Toolchain check	doctor
Self-test: every Unity-free project step on a throw-away project	selftest
Undo
Step	Command
List every topic the project steps backed up or quarantined	run undo_list --project P
Undo a topic. It restores backups, moves quarantined files home and sets added folders aside. What it overwrites is saved to _unitykit/undo_<time>/ first, so an undo can be undone too.	run undo --undo-topic T --project P
Unity WebGL rebuild: known limits
Native functions. Missing ones get stubs that return zero, typed from IL2CPP's C++ or, when that is gone (Unity 2020 and older), from the DLLs' own [DllImport] signatures. Functions that take structs by value, and any reported as "no signature found", need a hand-written stub. C++ symbols are never stubbed.
Named native DLLs ([DllImport("x")]) are never linked by Unity 2020 and older, so they get no stub: the call throws DllNotFoundException. The dlopen shim makes it catchable (the player used to abort).
Assembly-CSharp.dll is renamed to Assembly_CSharp.dll in the exported copy: the Editor reserves the first name and wrote those scripts' scene data without fields.
The two fixes above, and an empty WebGL template setting, are applied by webgl and by the Fix project step web_compat (Build runs it; undo topic webcompat).
EMSDK / EMSCRIPTEN / PYTHONHOME variables are hidden from Unity, which would use that Emscripten instead of its own.
Threads, sockets, run-time code generation can't be fixed automatically. aot finds them before the import.
The Editor must match the game's version for webgl. It is found in Unity Hub, in Settings' editors folder, or as Settings' Unity.exe.
Addressables/AssetBundles built for Windows may not load on WebGL.
Tests: python tests/test_managed.py and python unitykit.py selftest.

Layout
unitykit.py / UnityKit.bat / unitykit_app.pyw   entry points (window with no arguments)
unitykit/          detection, APK input, AssetRipper driver, Unity WebGL rebuild, CLI, window, stage list (stages.py)
unitykit/rip/      project fixers from RipKit 1.4.3 (pipeline.py lists them), C# templates, web-port scripts
engine/uewasm/     the static recompiler and its Win32/D3D11/WebGPU runtime (from UEWASM, AGPL-3.0)
tools/AssetRipper/          AssetRipper (your Premium copy: local only)
tools/il2csharp-improved/   IL2CPP method-body recovery (MIT; with RipKit's ARM64 lifter)
build_exe.py       packages everything as dist/UnityKit.exe
builds/            output (next to UnityKit.exe when packaged)
What changed from the two sources
AssetRipper.
Export uses UnityWasm's headless driver. It sets AssetRipper's settings, knows Premium, and needs no window.
It replaces RipKit's driver, which drove the GUI.
AssetRipper is built into UnityKit: a local copy of your Downloads install.
il2csharp. RipKit's il2csharp-improved (with its ARM64 lifter) is built in and used by both the IL2CPP steps and rip. Inside the exe it runs on the exe's own Python.
Unity Editors. Found through both tools' searches: Unity Hub's install path, editors located by hand, and the Settings path.
RipKit's main-menu credit is removed. That is the "Port by …" step, its settings and the WebGL template line.
Two RipKit fixes:
The log doctor reads only the end of huge logs. A 4 GB Editor.log used to crash it.
A path that doesn't exist now gives a message instead of a traceback.
Project notes folder. It is now _unitykit/ (RipKit used _ripkit/). The internal C# names (RipKitWebPort, [RipKit] log markers) are kept, so the Unity side is unchanged.
Licences and credits
engine/uewasm comes from UEWASM and is AGPL-3.0 (engine/uewasm/LICENSE). UnityKit includes it, so it is distributed under the same licence.
tools/il2csharp-improved is MIT, © 2026 mynamescrax (tools/il2csharp-improved/LICENSE). That licence doesn't cover game data or decompiled output.
unitykit/rip/ is based on RipKit 1.4.3 by Larpman (wasm.rip). RipKit ships without a licence file, so its code is used here for your own use only. Don't redistribute UnityKit with that code unless its author allows it.
Euphoria.py (by @dudeluther1232 and @shxyder) has no licence either. It is not bundled; UnityKit only runs your copy if you point Settings at it.
AssetRipper
