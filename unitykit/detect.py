"""Recognises a Unity game and says how UnityKit can rebuild it.

Windows builds (a folder with <Game>.exe, <Game>_Data/ and UnityPlayer.dll):
  IL2CPP  GameAssembly.dll (the game's C# turned into C++ and compiled) + <Game>_Data/il2cpp_data/Metadata/global-metadata.dat
  Mono    <Game>_Data/Managed/*.dll (.NET bytecode) + MonoBleedingEdge/EmbedRuntime/mono-2.0-bdwgc.dll
IL2CPP games are machine code all the way down, so the static recompilers lift them. Mono games compile their C# at
run time (JIT), which a static recompiler can't follow; but the Mono Unity ships (MonoBleedingEdge, Unity 2018+) has an
interpreter too. UnityKit lifts Mono itself like any DLL and starts it in interpreter-only mode, so the game's C#
(the .dll files in Managed/) runs as bytecode, and the few stubs Mono still writes at run time are interpreted as
x86-64 (runtime/dynx64.c). The old Mono of Unity 2017 and earlier (Mono/mono.dll) has no interpreter.
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

VERSION_RE = re.compile(rb"(20\d\d|[3-6]|6000)\.(\d{1,2})\.(\d{1,3})([abfpx])(\d{1,3})")
ANTICHEAT = ("EasyAntiCheat", "BattlEye", "start_protected_game.exe", "EAC", "nProtect", "XIGNCODE")


@dataclass
class UnityGame:
    platform: str                    # "windows"
    source: Path                     # the game folder
    backend: str                     # "il2cpp", "mono" or "unknown"
    arch: str = ""                   # x64, x86, arm64-v8a, armeabi-v7a
    name: str = ""
    company: str = ""
    unity_version: str = ""
    exe: Path | None = None
    data_dir: Path | None = None
    game_assembly: Path | None = None    # GameAssembly.dll (Windows); member name in the APK for Android
    metadata: Path | str | None = None
    warnings: list = field(default_factory=list)
    anticheat: str = ""
    mono_runtime: Path | str | None = None   # mono-2.0-bdwgc.dll / libmonosgen-2.0.so
    mono_interp: bool = False                # that runtime has Mono's interpreter

    @property
    def supported(self) -> bool:
        if self.anticheat:
            return False
        if self.backend == "mono":
            return self.mono_interp and self.arch == "x64"
        return self.backend == "il2cpp" and self.arch in ("x64", "x86")

    def summary(self) -> list[str]:
        out = [f"game:     {self.name or self.source.name}" + (f" ({self.company})" if self.company else ""),
               f"platform: {self.platform} {self.arch}",
               f"unity:    {self.unity_version or 'unknown version'}",
               f"scripts:  {self.backend.upper() if self.backend != 'unknown' else 'unknown'}"]
        if self.exe:
            out.append(f"exe:      {self.exe.name}")
        if self.metadata:
            out.append(f"metadata: {self.metadata}")
        if self.mono_runtime:
            out.append(f"mono:     {self.mono_runtime}" + (" (has the interpreter)" if self.mono_interp else " (JIT only)"))
        out += [f"warning:  {w}" for w in self.warnings]
        out.append("status:   " + ("can be rebuilt for the web" if self.supported else "not supported (see warnings)"))
        return out


def version_in(data: bytes) -> str:
    """the first Unity version string ("2021.3.5f1") in a file head"""
    m = VERSION_RE.search(data)
    return m.group(0).decode() if m else ""


def _pe_machine(p: Path) -> str:
    try:
        with open(p, "rb") as f:
            h = f.read(0x400)
        pe = struct.unpack_from("<I", h, 0x3C)[0]
        mach = struct.unpack_from("<H", h, pe + 4)[0]
        return {0x8664: "x64", 0x14C: "x86", 0xAA64: "arm64"}.get(mach, hex(mach))
    except (OSError, struct.error):
        return ""


def _read_head(p: Path, n: int = 4096) -> bytes:
    try:
        with open(p, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def _app_info(text: str):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return (lines[0] if lines else "", lines[1] if len(lines) > 1 else "")


def find_windows(path: Path) -> UnityGame | None:
    path = Path(path)
    folder = path.parent if path.is_file() else path
    datas = [d for d in folder.glob("*_Data") if d.is_dir()]
    if not datas:
        return None
    # the exe that goes with the data folder ("Among Us.exe" + "Among Us_Data")
    data, exe = None, None
    for d in datas:
        e = folder / (d.name[:-5] + ".exe")
        if e.exists():
            data, exe = d, e
            break
    if not data:
        return None
    if path.is_file() and path.suffix.lower() == ".exe" and path != exe:
        exe = path
    g = UnityGame("windows", folder, "unknown", exe=exe, data_dir=data)
    player = folder / "UnityPlayer.dll"
    g.arch = _pe_machine(player if player.exists() else exe)
    company, product = _app_info((data / "app.info").read_text(errors="replace")) if (data / "app.info").exists() else ("", "")
    g.company, g.name = company, product or exe.stem
    for f in ("globalgamemanagers", "mainData", "data.unity3d"):
        v = version_in(_read_head(data / f))
        if v:
            g.unity_version = v
            break
    if not g.unity_version and player.exists():
        g.unity_version = version_in(player.read_bytes()[-8 << 20:])
    meta = data / "il2cpp_data" / "Metadata" / "global-metadata.dat"
    if (folder / "GameAssembly.dll").exists() and meta.exists():
        g.backend, g.game_assembly, g.metadata = "il2cpp", folder / "GameAssembly.dll", meta
        head = _read_head(meta, 8)
        if head[:4] != b"\xaf\x1b\xb1\xfa":
            g.warnings.append("global-metadata.dat is encrypted or obfuscated: methods won't have names "
                              "(the build itself still works)")
    elif (data / "Managed" / "Assembly-CSharp.dll").exists() or (folder / "MonoBleedingEdge").is_dir() or (folder / "Mono").is_dir():
        g.backend = "mono"
        rt = folder / "MonoBleedingEdge" / "EmbedRuntime" / "mono-2.0-bdwgc.dll"
        if rt.exists():
            g.mono_runtime = rt
            g.mono_interp = b"mono_ee_interp_init" in rt.read_bytes()
            if not g.mono_interp:
                g.warnings.append("this Mono has no interpreter (built without it): its C# needs the JIT")
        else:
            g.warnings.append("old Mono runtime (Unity 2017 or earlier, Mono/mono.dll): it has no interpreter, "
                              "only a JIT, so its C# can't run here")
        if g.arch == "x86" and g.mono_interp:
            g.warnings.append("32-bit Mono games aren't supported yet (the run-time code interpreter is x86-64 only)")
    if not player.exists():
        g.warnings.append("no UnityPlayer.dll: Unity 2017.1 or older (the player is inside the exe); untested")
    for a in ANTICHEAT:
        if (folder / a).exists():
            g.anticheat = a
            g.warnings.append(f"anti-cheat ({a}) found: protected games can't be recompiled")
            break
    if g.arch not in ("x64", "x86"):
        g.warnings.append(f"unsupported CPU architecture {g.arch or '?'}")
    return g


def detect(path: str | Path) -> UnityGame | None:
    p = Path(path)
    return find_windows(p)
