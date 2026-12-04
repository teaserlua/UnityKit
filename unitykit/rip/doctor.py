"""Log doctor: reads a browser console dump or a Unity Editor.log and names the fix for each known problem.

Every rule here is something that broke a real port (GWYF, Raft, Subnautica, ...). Paste the browser console
into a .txt (right-click in DevTools > Save as...) or point it at Editor.log.
"""
import re
from pathlib import Path

from .context import StepError, read_text

# (id, regex, title, what it means, fix: RipKit step id or plain advice)
RULES = [
    ("shader_compile", r"Shader error in '([^']+)'",
     "Shaders fail to compile in Unity",
     "Decompiled shaders often redeclare globals or use features the target can't compile; Unity shows them pink.",
     "Fix project > Shaders > Replace shaders that failed in Unity (reads this log), then Fix shaders in place."),
    ("broken_game_dll", r"Unloading broken assembly (Assets/[^\s]+\.dll)",
     "Unity unloaded a game DLL whose references don't load",
     "A kept game DLL (dll-mode export) references assemblies by name (UnityEngine.UI, Unity.TextMeshPro, FMODUnity...) "
     "that are now package source or missing; until they compile, nothing that depends on them does.",
     "Undo the package swap or FMOD swap that removed the referenced DLL, or export with Scripts = decompile and run "
     "the Compile loop. Fix project > Compile loop shows the first real compiler errors."),
    ("execute_method_missing", r"executeMethod class '([^']+)' could not be found",
     "Unity never compiled the project's editor scripts",
     "The batch build method lives in Assets/Editor; when script compilation fails (or game DLLs are unloaded as broken) "
     "the class doesn't exist and Unity quits.",
     "Look for 'Unloading broken assembly' / 'error CS' above; run Fix project > Compile loop, fix what it reports, then build again."),
    ("unity_import_timeout", r"Unity timed out",
     "Unity didn't finish in the time allowed",
     "The first import of a big project can take hours (more on a slow disk).",
     "Run the step again: the import continues where it stopped (Library/ is kept). Raise unity_timeout_min in "
     "~/.unitykit.json if needed."),
    ("fmod_dll", r"DllNotFoundException: Unable to load DLL 'fmod(?:studio)?L?'",
     "FMOD's native library is missing in the browser",
     "The project has the Windows-only precompiled FMODUnity.dll.",
     "Fix project > Middleware / FMOD > Swap FMOD for the official package (same FMOD version as the game), then rebuild."),
    ("fmod_init_null", r"IsEnumDefined[\s\S]{0,300}\[FMOD\] Initialization failed|RuntimeManager_GetChannelCountForFormat",
     "FMOD starts with no platform settings",
     "Ripped FMODStudioSettings load no platform sub-assets in the player.",
     "Fix project > Middleware / FMOD > Swap FMOD (re-run it: it applies the platform-fallback patch)."),
    ("fmod_lib_off", r"null function[\s\S]{0,400}RuntimeManager|RuntimeManager[\s\S]{0,200}null function",
     "FMOD's html5 library wasn't linked",
     "libfmodstudio.a is switched off for WebGL, so every FMOD call jumps to nothing.",
     "Fix project > Middleware / FMOD > Swap FMOD (re-run it: it switches on the html5 lib for your Unity version)."),
    ("null_function", r"RuntimeError: null function(?![\s\S]{0,400}RuntimeManager)",
     "Crash: a call into code that isn't in the build",
     "Usually a native library that wasn't linked, or a null object called with exception support off.",
     "Build with debug symbols (Build page: tick 'Debug build') so the console shows function names, then run the doctor again."),
    ("oob", r"memory access out of bounds",
     "Crash: memory access out of bounds",
     "Native code (often FMOD's mixer during loading, or a stripped method) read outside the heap.",
     "If it happens while loading: Fix project > Middleware / FMOD > Audio pause while loading. Otherwise build with debug symbols."),
    ("dispatch", r"DispatchDelegate",
     "A precompiled Mirror transport needs Steamworks.NET's Callback<T>.DispatchDelegate",
     "The Webworks shim's Callback<T> has no nested DispatchDelegate type, so hosting fails.",
     "Fix project > Middleware / FMOD > Webworks shim fixes."),
    ("ww_flood", r"(party beacons failed|An error occurred while sending the request|A task was canceled)",
     "Webworks requests failing in bulk",
     "A per-frame poll flooding the server, or stale keep-alive connections behind Cloudflare.",
     "Fix project > Middleware / FMOD > Webworks shim fixes (throttles the beacon poll, fresh editor connections)."),
    ("missing_script", r"The referenced script \(Unknown\) on this Behaviour is missing",
     "Components whose scripts the shipped game stripped",
     "Every spawn of those objects logs this with a stack trace - a common cause of hitches.",
     "Fix project > Middleware / FMOD > Placeholders for stripped scripts."),
    ("shader_unsupported", r"shader is not supported on this GPU|Shader '([^']+)' is not supported",
     "Shaders that can't run on WebGL",
     "Some are harmless editor/debug shaders (CoreCopy, HDRDebugView, VoxelizeShader).",
     "Fix project > Shader inventory, then Replace broken shaders for game shaders in the list."),
    ("fsr", r"Edge Adaptive Spatial Upsampling.*not supported|PostProcessing render passes will not execute",
     "Post-processing switched off (FSR upscaler shader missing)",
     "A URP asset renders below 100% scale with FSR, whose shader isn't in the web build.",
     "Set Render Scale to 1 (or the upscaling filter to Bilinear) on every URP asset."),
    ("opus", r"Unable to load DLL 'opus'",
     "Voice chat codec missing (Dissonance)",
     "Dissonance's native opus library doesn't exist for the browser; voice chat is off, the game keeps running.",
     "Ignore, or swap Dissonance's codec for a WebGL one if voice matters."),
    ("steam_api", r"Unable to load DLL 'steam_api(?:64)?'|SteamAPI_Init|Steamworks is not initialized",
     "Steam can't run in a browser",
     "Steamworks calls fail; some games quit themselves when Steam is missing.",
     "Use a Steamworks shim (Webworks) or guard the SteamManager start-up."),
    ("gzip_hint", r"configure your web server to add \"Content-Encoding: gzip\"",
     "Server doesn't send gzip headers (harmless)",
     "The build unpacks itself (decompression fallback), so it works, just starts a little slower.",
     "Nothing to fix. For a faster start, host with Content-Encoding headers."),
    ("type_load", r"TypeLoadException: Could not resolve type .*?expected class '([^']+)'",
     "A precompiled DLL needs a type that isn't in the project",
     "Usually a shim (Steamworks, FMOD) missing a nested type or member the DLL was built against.",
     "Add that type to the shim (the doctor shows its name below)."),
    ("compile", r"error CS\d{4}",
     "C# compile errors",
     "The project doesn't compile, so nothing newer reaches the build.",
     "Fix project > Compile loop (or Fix errors from a log)."),
    ("exception", r"(NullReferenceException|MissingReferenceException|IndexOutOfRangeException|ArgumentNullException)",
     "Managed exceptions",
     "Script errors at runtime; the first one listed is usually the cause of the rest.",
     "Look at the first occurrence's stack (the doctor quotes it)."),
]


def diagnose_text(text):
    found = []
    for rid, rx, title, why, fix in RULES:
        ms = list(re.finditer(rx, text))
        if not ms:
            continue
        m = ms[0]
        start = text.rfind("\n", 0, max(0, m.start() - 1)) + 1
        snippet = text[start:m.end() + 300].strip().splitlines()[:4]
        found.append({"id": rid, "title": title, "why": why, "fix": fix, "count": len(ms),
                      "detail": m.group(1) if m.groups() and m.group(1) else "", "snippet": snippet})
    # specific beats generic: drop the generic null-function rule when an FMOD one matched
    ids = {f["id"] for f in found}
    if ids & {"fmod_lib_off", "fmod_init_null", "fmod_dll"}:
        found = [f for f in found if f["id"] != "null_function"]
    return found


TAIL_BYTES = 64 << 20


def run(ctx, log_path):
    p = Path(log_path) if log_path else None
    if not p or not p.is_file():
        raise StepError("Pick a log: a saved browser console (.txt) or Unity's Editor.log")
    size = p.stat().st_size
    if size > TAIL_BYTES:
        # Editor.log is appended to for weeks and can be gigabytes: the last part holds the latest session
        with open(p, "rb") as f:
            f.seek(size - TAIL_BYTES)
            text = f.read().decode("utf-8", errors="replace")
        ctx.log(f"  {p.name} is {size / 1048576:.0f} MB: reading its last {TAIL_BYTES >> 20} MB (the latest runs)")
    else:
        text, _ = read_text(p)
    found = diagnose_text(text)
    if not found:
        ctx.ok(f"No known problems in {p.name}")
        return []
    ctx.log(f"  {len(found)} known problem(s) in {p.name}:")
    lines = [f"# Log doctor: {p.name}", ""]
    for f in found:
        ctx.log(f"  • {f['title']}" + (f" ({f['count']}x)" if f["count"] > 1 else "") + (f": {f['detail']}" if f["detail"] else ""))
        ctx.log(f"      why: {f['why']}")
        ctx.log(f"      fix: {f['fix']}")
        lines += [f"## {f['title']} ({f['count']}x)", f"- why: {f['why']}", f"- fix: {f['fix']}"]
        if f["detail"]:
            lines.append(f"- detail: `{f['detail']}`")
        lines += ["", "```", *f["snippet"], "```", ""]
    try:
        rep = ctx.note("log_doctor.md", "\n".join(lines))
        ctx.log(f"  report: {ctx.rel(rep)}")
    except StepError:
        pass
    return found
