"""Phase 0 recon: what is this game / project, and what will hurt on WebGL.

Works on a shipped game folder (<Game>_Data next to the exe) and on an exported Unity project.
Answers the questions from the porting guide's recon table:
  Unity version, Mono vs IL2CPP (and the IL2CPP metadata version), render pipeline, networking,
  native plugins, content systems (Addressables / Localization / UI Toolkit) and browser-hostile extras.
"""
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

VERSION_RE = re.compile(rb"((?:20\d\d|6000|5|4)\.\d{1,2}\.\d{1,2}[abfpx]\d{1,3})")

NETWORKING = {
    "Mirror": ["Mirror.dll", "Mirror.Components.dll", "kcp2k.dll", "Telepathy.dll"],
    "Photon": ["Photon3Unity3D.dll", "PhotonUnityNetworking.dll", "Photon.Pun.dll", "Fusion.Runtime.dll"],
    "Netcode for GameObjects": ["Unity.Netcode.Runtime.dll"],
    "Fish-Networking": ["FishNet.Runtime.dll"],
    "UNET (removed from modern Unity)": ["UnityEngine.Networking.dll"],
    "Steamworks.NET": ["com.rlabrecque.steamworks.net.dll", "Steamworks.NET.dll"],
    "Facepunch.Steamworks": ["Facepunch.Steamworks.Win64.dll", "Facepunch.Steamworks.dll"],
    "Epic Online Services": ["EpicOnlineServices.dll"],
}
# strings that show up in IL2CPP metadata when the feature is compiled in
META_MARKERS = {
    "URP": b"UnityEngine.Rendering.Universal",
    "HDRP": b"UnityEngine.Rendering.HighDefinition",
    "Mirror": b"Mirror.NetworkBehaviour",
    "Photon": b"Photon.Pun",
    "Steamworks.NET": b"Steamworks.SteamAPI",
    "Facepunch.Steamworks": b"Steamworks.SteamClient",
    "Netcode for GameObjects": b"Unity.Netcode",
    "Addressables": b"UnityEngine.AddressableAssets",
    "Localization": b"UnityEngine.Localization",
    "UI Toolkit (UIDocument)": b"UIDocument",
    "TextMeshPro": b"TMPro",
    "Input System": b"UnityEngine.InputSystem",
    "FMOD": b"FMODUnity",
    "Wwise": b"AkSoundEngine",
}
BAD_EXTRAS = [
    (re.compile(r"(?i)vosk|whisper|onnx|sherpa|piper|espeak"), "speech/AI model files (native only)"),
    (re.compile(r"(?i)cef|unitywebbrowser|zfbrowser|vuplex"), "embedded web browser (native only)"),
    (re.compile(r"(?i)\.exe$"), ".exe helper in StreamingAssets (useless in a browser, trim it)"),
    (re.compile(r"(?i)\.dll$"), ".dll in StreamingAssets (useless in a browser, trim it)"),
]


@dataclass
class Finding:
    level: str          # "info" | "warn" | "bad"
    text: str


@dataclass
class Recon:
    name: str = "?"
    unity_version: str = "?"
    backend: str = "?"            # "Mono" | "IL2CPP" | "?"
    metadata_version: str = ""
    pipeline: str = "?"           # "Built-in" | "URP" | "HDRP"
    data_dir: Path = None
    managed_dir: Path = None
    game_assembly: Path = None
    metadata_file: Path = None
    features: list = field(default_factory=list)
    native_plugins: list = field(default_factory=list)
    streaming_mb: float = 0.0
    findings: list = field(default_factory=list)
    is_export: bool = False

    def add(self, level, text):
        self.findings.append(Finding(level, text))

    def summary_lines(self):
        out = [
            f"Game:            {self.name}",
            f"Unity version:   {self.unity_version}",
            f"Scripting:       {self.backend}" + (f"  (metadata v{self.metadata_version})" if self.metadata_version else ""),
            f"Render pipeline: {self.pipeline}",
        ]
        if self.features:
            out.append("Uses:            " + ", ".join(sorted(set(self.features))))
        if self.native_plugins:
            out.append("Native plugins:  " + ", ".join(self.native_plugins[:12]) + (" ..." if len(self.native_plugins) > 12 else ""))
        if self.streaming_mb:
            out.append(f"StreamingAssets: {self.streaming_mb:.1f} MB")
        icons = {"info": "•", "warn": "⚠", "bad": "✖"}
        for f in self.findings:
            out.append(f"  {icons.get(f.level, '•')} {f.text}")
        return out


def _scan_version(path, limit=4096):
    try:
        with open(path, "rb") as f:
            head = f.read(limit)
        m = VERSION_RE.search(head)
        return m.group(1).decode() if m else None
    except Exception:
        return None


def metadata_version(path):
    try:
        with open(path, "rb") as f:
            magic, ver = struct.unpack("<Ii", f.read(8))
        if magic == 0xFAB11BAF:
            return str(ver)
        return "encrypted/obfuscated (bad magic)"
    except Exception:
        return ""


def android_layout(game_dir):
    """An unzipped APK: assets/bin/Data (the _Data equivalent) and lib/<abi>/libil2cpp.so."""
    game_dir = Path(game_dir)
    data = game_dir / "assets" / "bin" / "Data"
    return data if data.is_dir() else None


def android_lib(game_dir):
    """(abi, libil2cpp.so) - prefers x86_64/arm64 order that il2csharp can lift best."""
    for abi in ("x86_64", "arm64-v8a", "x86", "armeabi-v7a"):
        so = Path(game_dir) / "lib" / abi / "libil2cpp.so"
        if so.exists():
            return abi, so
    return None, None


def find_data_dir(game_dir):
    game_dir = Path(game_dir)
    a = android_layout(game_dir)
    if a:
        return a
    cands = [c for c in game_dir.iterdir() if c.is_dir() and c.name.endswith("_Data")]
    # prefer the one that matches an exe
    for c in cands:
        if (game_dir / (c.name[:-5] + ".exe")).exists():
            return c
    return cands[0] if cands else None


def recon_game(game_dir):
    game_dir = Path(game_dir)
    r = Recon()
    data = find_data_dir(game_dir)
    if not data:
        r.add("bad", "No <Game>_Data folder found - is this a Unity game?")
        return r
    r.data_dir = data
    android = data == android_layout(game_dir)
    r.name = game_dir.name if android else data.name[:-5]

    for cand in [data / "globalgamemanagers", data / "data.unity3d", data / "mainData", data / "level0"]:
        if cand.exists():
            v = _scan_version(cand)
            if v:
                r.unity_version = v
                break

    managed = data / "Managed"
    ga = game_dir / "GameAssembly.dll"
    meta = data / "il2cpp_data" / "Metadata" / "global-metadata.dat"
    if android:
        abi, so = android_lib(game_dir)
        meta = data / "Managed" / "Metadata" / "global-metadata.dat"
        ga = so or ga
        r.add("info", f"Android build (unzipped APK); native code: {abi or 'none'}")
        if abi == "arm64-v8a":
            r.add("info", "ARM64 code: il2csharp's ARM64 lifter recovers the bodies it fully understands "
                          "(roughly 65-75% on BitLife); the rest stay stubs. Needs capstone (RipKit installs it)")
        elif abi and abi != "x86_64":
            r.add("warn", f"libil2cpp.so is {abi}: il2csharp lifts x64 and ARM64 code only, so method bodies won't be "
                          "recovered (AssetRipper still gives full type/method stubs)")
    if (ga and ga.exists()) or meta.exists():
        r.backend = "IL2CPP"
        r.game_assembly = ga if ga and ga.exists() else None
        r.metadata_file = meta if meta.exists() else None
        if meta.exists():
            r.metadata_version = metadata_version(meta)
            if not r.metadata_version.isdigit():
                r.add("bad", "global-metadata.dat looks encrypted - il2csharp/AssetRipper may not read it")
        r.add("warn", "IL2CPP: there is no managed code to decompile. AssetRipper gives stub scripts; "
                      "il2csharp-improved can recover bodies, but expect a lot of hand fixing")
    elif (managed / "Assembly-CSharp.dll").exists() or managed.is_dir():
        r.backend = "Mono"
        r.managed_dir = managed
        r.add("info", "Mono: Assembly-CSharp can be decompiled to real source (best case)")
    else:
        r.add("warn", "Could not tell Mono from IL2CPP")

    # features from DLL names (Mono) or metadata strings (IL2CPP)
    dlls = {p.name for p in managed.glob("*.dll")} if managed.is_dir() else set()
    if dlls:
        if "Unity.RenderPipelines.HighDefinition.Runtime.dll" in dlls:
            r.pipeline = "HDRP"
        elif "Unity.RenderPipelines.Universal.Runtime.dll" in dlls:
            r.pipeline = "URP"
        else:
            r.pipeline = "Built-in"
        for feat, names in NETWORKING.items():
            if any(n in dlls for n in names):
                r.features.append(feat)
        for feat, dll in [("Addressables", "Unity.Addressables.dll"), ("Localization", "Unity.Localization.dll"),
                          ("TextMeshPro", "Unity.TextMeshPro.dll"), ("Input System", "Unity.InputSystem.dll"),
                          ("FMOD", "FMODUnity.dll"), ("DOTween", "DOTween.dll"), ("Cinemachine", "Cinemachine.dll")]:
            if dll in dlls:
                r.features.append(feat)
    elif r.metadata_file:
        try:
            blob = r.metadata_file.read_bytes()
            for feat, marker in META_MARKERS.items():
                if marker in blob:
                    if feat in ("URP", "HDRP"):
                        r.pipeline = feat if r.pipeline in ("?", "URP") else r.pipeline
                    else:
                        r.features.append(feat)
            if r.pipeline == "?":
                r.pipeline = "Built-in"
        except Exception:
            pass

    plugdir = data / "Plugins"
    if plugdir.is_dir():
        r.native_plugins = sorted({p.name for p in plugdir.rglob("*.dll")})
    _common_findings(r, data / "StreamingAssets")
    return r


def recon_project(project):
    """Recon for an already exported Unity project."""
    project = Path(project)
    r = Recon(is_export=True)
    r.name = project.parent.name if project.name == "ExportedProject" else project.name
    pv = project / "ProjectSettings" / "ProjectVersion.txt"
    if pv.exists():
        m = re.search(r"m_EditorVersion:\s*(\S+)", pv.read_text(errors="replace"))
        if m:
            r.unity_version = m.group(1)
    assets = project / "Assets"
    scripts = assets / "Scripts"
    plugins = assets / "Plugins"
    # AssetRipper's IL2CPP output carries Cpp2IL attributes / empty bodies; Mono output has real code
    acs = scripts / "Assembly-CSharp"
    sample = list(acs.rglob("*.cs"))[:200] if acs.is_dir() else []
    cpp2il = 0
    for f in sample:
        try:
            t = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if "Cpp2ILInjected" in t or "[Address(RVA" in t or "[Token(Token" in t:
            cpp2il += 1
    from . import csharp
    stub = real = 0
    for f in sample[:80]:
        try:
            t = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for o, c, h in csharp.method_bodies(t).values():
            if csharp.is_stub_body(t[o + 1:c]):
                stub += 1
            else:
                real += 1
    if sample:
        mostly_stubs = stub >= 3 and stub > (stub + real) * 0.5
        r.backend = "IL2CPP" if (cpp2il > len(sample) * 0.3 or mostly_stubs) else "Mono"
    elif (plugins / "Assembly-CSharp.dll").exists():
        r.backend = "Mono (scripts kept as DLL)"
    if r.backend == "IL2CPP":
        r.add("warn", "Scripts look like IL2CPP stubs (Cpp2IL attributes or empty bodies) - bodies need il2csharp-improved or rewriting")

    manifest = project / "Packages" / "manifest.json"
    mtxt = manifest.read_text(errors="replace") if manifest.exists() else ""
    names = {p.name for p in plugins.rglob("*.dll")} if plugins.is_dir() else set()
    script_asms = {p.name for p in scripts.iterdir() if p.is_dir()} if scripts.is_dir() else set()
    allnames = names | {n + ".dll" for n in script_asms}
    if "render-pipelines.high-definition" in mtxt or "Unity.RenderPipelines.HighDefinition.Runtime.dll" in allnames:
        r.pipeline = "HDRP"
    elif "render-pipelines.universal" in mtxt or "Unity.RenderPipelines.Universal.Runtime.dll" in allnames:
        r.pipeline = "URP"
    else:
        r.pipeline = "Built-in"
    for feat, dl in NETWORKING.items():
        if any(n in allnames for n in dl):
            r.features.append(feat)
    for feat, dll in [("Addressables", "Unity.Addressables.dll"), ("Localization", "Unity.Localization.dll"),
                      ("TextMeshPro", "Unity.TextMeshPro.dll"), ("Input System", "Unity.InputSystem.dll"),
                      ("FMOD", "FMODUnity.dll")]:
        if dll in allnames:
            r.features.append(feat)
    if (assets / "Webworks").is_dir() or (assets / "StreamingAssets" / "shim.config.txt").exists():
        r.features.append("Webworks")
    r.native_plugins = sorted({p.name for p in (plugins / "x86_64").glob("*.dll")}) if (plugins / "x86_64").is_dir() else []
    _common_findings(r, assets / "StreamingAssets")

    shaders = list(assets.rglob("*.shader"))
    if shaders:
        r.add("info", f"{len(shaders)} shaders in the project (see Fix project > Shaders)")
    return r


def _common_findings(r, streaming):
    if r.pipeline == "HDRP":
        r.add("bad", "HDRP does not run on WebGL - every material/shader needs moving to URP or Built-in")
    for feat in r.features:
        if feat.startswith("UNET"):
            r.add("warn", "UNET was removed from modern Unity - networking code must be stubbed")
        if feat in ("Mirror", "Photon", "Netcode for GameObjects", "Fish-Networking"):
            r.add("warn", f"{feat}: no sockets in the browser - host locally without a listening transport, or use offline mode")
        if "Steam" in feat:
            r.add("warn", f"{feat}: Steam can't run in a browser - guard SteamManager-style startup or the game may quit itself")
        if feat == "Addressables":
            r.add("warn", "Addressables: quarantine the shipped StreamingAssets/aa and rebuild content for WebGL")
        if feat == "FMOD":
            r.add("warn", "FMOD ships as a precompiled Windows-only FMODUnity.dll - run Fix project > Middleware / FMOD > Swap FMOD with the "
                          "official FMOD for Unity package (same version as the game)")
        if feat == "Wwise":
            r.add("warn", "Wwise: needs the Wwise WebGL plugin/libs, or a switch to Unity audio")
        if feat == "Webworks":
            r.add("info", "Webworks Steamworks shim found - run Fix project > Middleware / FMOD > Webworks shim fixes and set the server URL")
    if r.native_plugins:
        r.add("warn", f"{len(r.native_plugins)} native plugin(s) - each is a feature that can't run on WebGL")
    if streaming.is_dir():
        total = 0
        flagged = {}
        for p in streaming.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
                rel = str(p.relative_to(streaming)).replace("\\", "/")
                for rx, why in BAD_EXTRAS:
                    if rx.search(rel if "model" in why or "browser" in why else p.name):
                        flagged.setdefault(why, []).append(p.name)
        r.streaming_mb = total / 1048576
        for why, names in flagged.items():
            r.add("warn", f"StreamingAssets: {why}: {', '.join(names[:4])}{' ...' if len(names) > 4 else ''}")
        if (streaming / "aa").is_dir() and "Addressables" not in r.features:
            r.features.append("Addressables")
            r.add("warn", "Addressables: quarantine the shipped StreamingAssets/aa and rebuild content for WebGL")
        if r.streaming_mb > 500:
            r.add("warn", f"StreamingAssets is {r.streaming_mb:.0f} MB - trim Windows-only content, it's the biggest size win")


def run(ctx):
    """Recon whatever the context points at (game folder and/or project)."""
    if ctx.game_dir:
        r = recon_game(ctx.game_dir)
        if ctx.project:
            pr = recon_project(ctx.project)
            r.findings += pr.findings
    elif ctx.project:
        r = recon_project(ctx.project)
    else:
        r = Recon()
        r.add("bad", "Nothing selected")
    ctx.recon = r
    for line in r.summary_lines():
        ctx.log(line)
    return r
