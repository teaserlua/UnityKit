"""Every UnityKit step, by stage. The window's pages and `unitykit steps` both read this list.

Two kinds of entry:
  cmd   a command of its own:            unitykit <id> ...           (detect, static recompile, serve, ...)
  step  a project step from the RipKit pipeline, run on the game and/or its exported project:
                                         unitykit run <id> --game G --project P
"""
from __future__ import annotations

from dataclasses import dataclass

STATIC_FITS = "Windows games, IL2CPP or Mono (x64; Mono needs Unity 2018+, whose Mono has an interpreter)."
WEBGL_FITS = ("Mono games: the fast path (Unity's own WebGL player, near-native speed). IL2CPP games and APKs only "
              "export stub scripts: worth it with il2csharp and hand work.")
FIX_FITS = "Projects exported by AssetRipper, on the way to a Unity WebGL rebuild."

STAGES = [
    ("game", "Game", "Pick a game folder, its .exe, or an Android .apk / .xapk / split-APK folder. Detect says what it is "
                     "(Unity version, Mono or IL2CPP, protections) and which method fits."),
    ("rip", "Rip / Export", "Export the game as a Unity project with AssetRipper. Needed for the Unity WebGL rebuild "
                            "(not for static recompilation). IL2CPP games can get their method bodies back from il2csharp."),
    ("fix", "Fix project", "Repair the exported project so Unity can build it for WebGL. Every edit is backed up and "
                           "removed files are moved to UpgradeQuarantine, so the Undo page can put them back. " + FIX_FITS),
    ("build", "Build", "Two ways to the web. Static recompilation: " + STATIC_FITS + "  Unity WebGL rebuild: " + WEBGL_FITS),
    ("serve", "Serve / Test", "Host a finished build on localhost and open it in the browser (Chrome or Edge)."),
    ("logs", "Logs", "The log doctor reads a saved browser console (DevTools > Console > Save as...) or Unity's "
                     "Editor.log and names the fix for every problem it knows. No project needed."),
    ("undo", "Undo", "List what the project steps changed and put a topic back. What undo overwrites is saved first, "
                     "so an undo can be undone too."),
]
STAGE_IDS = [s[0] for s in STAGES]


@dataclass
class Entry:
    id: str
    stage: str
    group: str
    title: str
    desc: str
    kind: str = "step"        # "step" (unitykit run <id>) | "cmd" (unitykit <id>)
    auto: bool = False        # part of Auto port (Fix project)
    gui: bool = True          # shown in the window (False: command line only)

    @property
    def usage(self) -> str:
        return f"run {self.id}" if self.kind == "step" else self.id


def _e(*a, **k):
    return Entry(*a, **k)


ENTRIES = [
    # ---------------------------------------------------------------- Game
    _e("info", "game", "Detect", "Detect", "What the game is: Unity version, Mono or IL2CPP, platform, protections, "
       "what will hurt on the web, and which method fits. Takes folders, .exe, .apk/.xapk.", "cmd"),
    _e("apk", "game", "Detect", "Unpack APK", "Unpack an .apk / .xapk / .apks / split-APK folder into builds/<name>_apk "
       "(base + config splits + OBB merged) and identify it. Protected APKs (pairip, licence check, packers, encrypted "
       "metadata) are reported and go no further.", "cmd"),
    _e("recon", "game", "Detect", "Recon (detailed)", "Render pipeline, networking, native plugins, Addressables, "
       "StreamingAssets junk; also works on an exported project."),
    _e("symbols", "game", "IL2CPP", "C# method names", "Write C# method names at their native addresses "
       "(IL2CPP, needs readable global-metadata.dat).", "cmd"),
    # ---------------------------------------------------------------- Rip / Export
    _e("tools", "rip", "Built-in tools", "Show built-in tools", "AssetRipper and il2csharp ship inside UnityKit "
       "(tools/); this shows which copy runs and whether il2csharp has what it needs (iced-x86, capstone).", "cmd"),
    _e("export", "rip", "AssetRipper", "Export with AssetRipper", "Headless AssetRipper export into "
       "builds/<game>_webgl/project (or the Project box). Scripts: 'dll' keeps the original game DLLs (Mono, best for "
       "the rebuild); 'decompile' writes C# (IL2CPP, or to edit code)."),
    _e("rip", "rip", "AssetRipper", "Export + quick repair", "Export and run the quick repair in one go "
       "(unitykit rip <game> <out>).", "cmd", gui=False),
    _e("il2_run", "rip", "IL2CPP scripts", "Run il2csharp", "Recover real C# method bodies from the native code + "
       "metadata (x64 and ARM64)."),
    _e("il2_transplant", "rip", "IL2CPP scripts", "Transplant recovered bodies", "Fill AssetRipper's stub methods with "
       "the il2csharp bodies that look safe; unproven ones stay stubs."),
    _e("il2_idioms", "rip", "IL2CPP scripts", "Fix il2csharp idioms", "List_1<T>, ->m_value, mangled names... (also runs "
       "after the transplant)."),
    # ---------------------------------------------------------------- Fix project
    _e("fixproject", "fix", "Quick repair", "Quick repair", "Exported package DLLs -> the real Unity packages, package "
       "shaders, common crash fixes (UnityKit's projectfix). Good first step for Mono exports.", "cmd"),
    _e("prop_recursion", "fix", "Scripts", "Fix self-calling properties", "get { return this.X; } -> { get; set; } "
       "(otherwise a stack overflow).", auto=True),
    _e("event_fix", "fix", "Scripts", "Fix stub events", "Events whose add/remove throw -> field-like events.", auto=True),
    _e("scripts_clean", "fix", "Scripts", "Clean scripts", "Strip Cpp2IL attributes, Debug/Random/Object aliases, UI "
       "Toolkit partials, WebGL risk report.", auto=True),
    _e("compile", "fix", "Scripts", "Compile loop", "Unity batch compile -> auto-fix errors -> repeat (Aggressive: "
       "stub what can't be fixed, listed in _unitykit/stubbed_methods.md).", auto=True),
    _e("fixlog", "fix", "Scripts", "Fix errors from a log", "One fix pass over an existing Editor.log, no Unity run."),
    _e("pkg_plan", "fix", "Packages", "Find package copies", "Exported Unity package code that should be the real package."),
    _e("pkg_apply", "fix", "Packages", "Swap copies for packages", "Re-point scene/prefab refs to the package scripts, "
       "quarantine the copies (open the project in Unity once first)."),
    _e("sh_inventory", "fix", "Shaders", "Shader inventory", "Sort every shader: package copy, huge, stub, no-webgl, "
       "birp-in-urp, decompiled, game.", auto=True),
    _e("sh_fix", "fix", "Shaders", "Fix shaders in place", "QUEUE tag case, duplicate globals, #pragma target 3.5.", auto=True),
    _e("sh_remap", "fix", "Shaders", "Remap package-shader copies", "Materials -> the real package/built-in shader.", auto=True),
    _e("sh_replace", "fix", "Shaders", "Replace broken shaders", "Simple working shader with the same name, Properties "
       "and GUID, so materials keep working.", auto=True),
    _e("sh_from_log", "fix", "Shaders", "Replace shaders that failed in Unity", "From 'Shader error in' lines of the "
       "last Unity log."),
    _e("fmod_swap", "fix", "Middleware / FMOD", "Swap FMOD for the official package", "Precompiled Windows-only "
       "FMODUnity.dll -> FMOD for Unity .unitypackage (same version as the banks), components re-pointed, html5 lib "
       "on, ripped-settings crashes patched.", auto=True),
    _e("audio_pause", "fix", "Middleware / FMOD", "Audio pause while loading", "Suspend FMOD's mixer during scene "
       "loads in the browser (needs FMOD as source)."),
    _e("webworks", "fix", "Middleware / FMOD", "Webworks shim fixes", "DispatchDelegate for precompiled Mirror "
       "transports, beacon-poll throttle, server URL.", auto=True),
    _e("sdk_strip", "fix", "Middleware / FMOD", "Neutralize mobile SDKs", "Ads/analytics/IAP/native wrappers -> "
       "no-ops (mostly for APK exports).", auto=True),
    _e("stripped", "fix", "Middleware / FMOD", "Placeholders for stripped scripts", "Empty scripts with the original "
       "GUID for field-less missing scripts."),
    _e("save_migrate", "fix", "Middleware / FMOD", "Fix backslash save paths", "Move saves written with '\\' paths "
       "into real folders at start-up."),
    _e("eu_tmp", "fix", "Euphoria (needs Euphoria.py)", "WASM TMP shader", "TextMeshPro shader + materials for WebGL.", auto=True),
    _e("eu_shaders", "fix", "Euphoria (needs Euphoria.py)", "Fix broken material shaders", "Euphoria's material fixer."),
    _e("eu_scripts", "fix", "Euphoria (needs Euphoria.py)", "Re-link missing scripts", "Euphoria's script re-linker."),
    _e("eu_tmpscan", "fix", "Euphoria (needs Euphoria.py)", "Scan TMP components", "Euphoria's TextMeshPro scan."),
    _e("eu_guids", "fix", "Euphoria (needs Euphoria.py)", "Regenerate script GUIDs", "DANGEROUS: breaks AssetRipper's "
       "scene links."),
    _e("trim", "fix", "WebGL prep", "Trim StreamingAssets", "Quarantine .exe/.dll/speech models and the shipped "
       "Windows Addressables.", auto=True),
    _e("web_compat", "fix", "WebGL prep", "WebGL compatibility", "Empty WebGL template, the reserved Assembly-CSharp DLL "
       "name, dlopen that aborts the player. Build runs it too.", auto=True),
    _e("linkxml", "fix", "WebGL prep", "Write link.xml", "Keep game assemblies from IL2CPP stripping.", auto=True),
    _e("menu", "fix", "WebGL prep", "Install WebGL build menu", "Editor menu + batch entry points: WebGL settings, "
       "build, texture/particle caps, full-window template.", auto=True),
    _e("web_settings", "fix", "WebGL prep", "Web release settings", "Decompression fallback, no Log/Warning stack "
       "traces, valid WebGL quality level.", auto=True),
    _e("web_urp", "fix", "WebGL prep", "Lighten URP", "Cap shadows, cascades, MSAA, per-object lights (only lowers).", auto=True),
    _e("hot_paths", "fix", "WebGL prep", "Per-frame hot spot report", "Find*/GetComponents*/Debug.Log inside Update."),
    _e("probe", "fix", "WebGL prep", "Install play-mode probe", "Logs cameras/canvases/screen-covering UI (blank screens)."),
    _e("optimize", "fix", "WebGL prep", "Optimize (Unity)", "Cap WebGL texture size and particle counts."),
    # ---------------------------------------------------------------- Build
    _e("build", "build", "Static recompile", "Static recompile", "Lift the game's machine code to C and build "
       "WebAssembly with Emscripten into builds/<game>/web.", "cmd"),
    _e("emsdk", "build", "Static recompile", "Emscripten", "Where Emscripten is, or install it.", "cmd"),
    _e("webgl", "build", "Unity WebGL rebuild", "One-click rebuild", "Export (original DLLs) + quick repair + Unity "
       "batch WebGL build, with stubs for missing native functions.", "cmd"),
    _e("build_step", "build", "Unity WebGL rebuild", "Build the fixed project", "Unity batch WebGL build of the project "
       "in the Project box (after Fix project; installs the build menu first)."),
    _e("split", "build", "Unity WebGL rebuild", "Split big files", "Split files over the host limit + sw.js joiner."),
    _e("unity", "build", "Unity WebGL rebuild", "Unity Editors", "List installed Editors, or install one with WebGL "
       "support (--install VERSION).", "cmd"),
    # ---------------------------------------------------------------- Serve / Test
    _e("serve", "serve", "Serve", "Serve and open", "Static recompile builds get COOP/COEP headers (threads, WebGPU); "
       "Unity WebGL builds the right wasm/gzip types.", "cmd"),
    _e("host_ps", "serve", "Serve", "Add no-install host script", "serve.ps1 + a .bat in a Unity WebGL build: "
       "double-click to host it, no Python."),
    _e("recompress", "serve", "Static recompile builds", "Recompress", "Compress a static build's game files.", "cmd"),
    _e("addr", "serve", "Static recompile builds", "Name a crash address", "Which C# method holds an address from a "
       "crash log.", "cmd"),
    # ---------------------------------------------------------------- Logs
    _e("logs", "logs", "Log doctor", "Log doctor", "Read a saved console or Editor.log; writes _unitykit/log_doctor.md "
       "when a project is set.", "cmd"),
    _e("doctor", "logs", "Toolchain", "Toolchain check", "Python packages, Emscripten, Rust, Unity, AssetRipper.", "cmd"),
    _e("selftest", "logs", "Toolchain", "Self-test", "Runs every Unity-free project step on a throw-away project.", "cmd"),
    # ---------------------------------------------------------------- Undo
    _e("undo_list", "undo", "Undo", "List what can be undone", "Every topic backed up or quarantined."),
    _e("undo", "undo", "Undo", "Undo a topic", "Restore backups, move quarantined files home, set added folders aside."),
]
BY_ID = {e.id: e for e in ENTRIES}
# project-step ids that differ from the RipKit pipeline's (its "build" collides with the static-recompile command)
STEP_ALIAS = {"build_step": "build"}


def pipeline_id(entry_id: str) -> str:
    return STEP_ALIAS.get(entry_id, entry_id)


def by_stage(stage: str):
    groups: dict[str, list[Entry]] = {}
    for e in ENTRIES:
        if e.stage == stage:
            groups.setdefault(e.group, []).append(e)
    return groups


def methods_for(platform: str, backend: str, protected: bool = False, static_ok: bool = True) -> list[str]:
    """plain-language advice: which method fits this game"""
    b = (backend or "").lower()
    if protected:
        return ["This game is protected. UnityKit doesn't remove or bypass protections, so it stops here."]
    if platform == "android":
        out = ["Static recompilation: no (it is for Windows builds)."]
        if b == "mono":
            out.append("Unity WebGL rebuild: yes - Rip / Export (keep DLLs), Fix project, then Build > Build the fixed "
                       "project. Mono is the fast path.")
        elif b == "il2cpp":
            out.append("Unity WebGL rebuild: possible - Rip / Export (decompile) gives stub scripts; il2csharp recovers "
                       "bodies from ARM64/x64 code. Expect hand work.")
        return out
    if b == "mono":
        return ["Unity WebGL rebuild: recommended - the fast path for Mono (Build > One-click rebuild).",
                "Static recompilation: also works (Unity's Mono runs in interpreter mode; slower)." if static_ok else
                "Static recompilation: no (see the warnings above)."]
    if b == "il2cpp":
        return ["Static recompilation: recommended - IL2CPP code is machine code, which this lifts (Build > Static "
                "recompile).",
                "Unity WebGL rebuild: only with il2csharp and hand work (AssetRipper gives stub scripts)."]
    return ["Couldn't tell Mono from IL2CPP: check the Detect output."]
