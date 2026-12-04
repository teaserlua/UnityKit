"""Android input: Unity games shipped as .apk, .xapk / .apks / .apkm bundles, or a folder of split APKs.

unpack()  merges the base APK, its config splits (lib/<abi>/...), asset packs and Unity OBBs into one folder with
          the layout of an unzipped APK (assets/bin/Data, lib/<abi>), which recon and AssetRipper both read.
inspect() says what the game is: Unity version, Mono or IL2CPP, CPU ABIs, and whether it is protected.

Protected games are reported and stop there. UnityKit never removes or works around a protection: Google Play's
pairip (code virtualisation + licence check), Play licensing (LVL), commercial packers / shells, or IL2CPP metadata
that is encrypted (no 0xFAB11BAF magic).

    python -m unitykit.apk <file.apk | .xapk | folder> [-o out]
"""
from __future__ import annotations

import json
import re
import struct
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

APK_EXT = (".apk", ".xapk", ".apks", ".apkm")
VERSION_RE = re.compile(rb"((?:20\d\d|6000|5|4)\.\d{1,2}\.\d{1,2}[abfpx]\d{1,3})")
META_MAGIC = b"\xaf\x1b\xb1\xfa"
ABIS = ("arm64-v8a", "armeabi-v7a", "x86_64", "x86")

# native libraries of packers / shells / protectors (lib/<abi>/<name>)
PROTECTOR_LIBS = [
    (re.compile(r"^libpairipcore\.so$"), "Google Play pairip (code virtualisation + licence check)"),
    (re.compile(r"^libjiagu.*\.so$"), "360 Jiagu packer"),
    (re.compile(r"^libDexHelper.*\.so$"), "SecNeo / Bangcle packer"),
    (re.compile(r"^libsecexe.*\.so$|^libsecmain.*\.so$"), "Bangcle packer"),
    (re.compile(r"^libshell[a-z]?.*\.so$|^libtup\.so$"), "Tencent Legu packer"),
    (re.compile(r"^libexec\.so$|^libexecmain\.so$"), "ijiami packer"),
    (re.compile(r"^libnesec\.so$"), "NetEase protector"),
    (re.compile(r"^libtersafe.*\.so$|^libtprt\.so$"), "Tencent anti-cheat (ACE)"),
    (re.compile(r"^libAppGuard.*\.so$|^libcompatible\.so$"), "AppGuard"),
    (re.compile(r"^libdexprotector.*\.so$|^libdpboot\.so$"), "DexProtector"),
]
# strings in classes*.dex
DEX_MARKERS = [
    (b"Lcom/pairip/", "Google Play pairip (code virtualisation + licence check)"),
    (b"Lcom/google/android/vending/licensing/", "Google Play licensing (LVL) check"),
    (b"Lcom/pairip/licensecheck/", "Google Play licence check (pairip)"),
]
# strings that are worth a note but don't stop: server-side checks that simply fail off-device
DEX_NOTES = [
    (b"Lcom/google/android/play/core/integrity/", "uses Play Integrity (server-side attestation): those calls fail on the "
                                                   "web; UnityKit leaves them alone"),
]


@dataclass
class AndroidGame:
    source: Path                     # what was given
    folder: Path                     # the unpacked folder (assets/bin/Data, lib/<abi>)
    name: str = ""
    package: str = ""
    unity_version: str = ""
    backend: str = "unknown"         # "il2cpp" | "mono" | "unknown"
    abis: list = field(default_factory=list)
    metadata: Path | None = None
    native: Path | None = None       # libil2cpp.so (preferred ABI)
    protections: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    @property
    def is_unity(self) -> bool:
        return (self.folder / "assets" / "bin" / "Data").is_dir()

    @property
    def protected(self) -> bool:
        return bool(self.protections)

    def summary(self) -> list[str]:
        out = [f"game:     {self.name}" + (f" ({self.package})" if self.package and self.package != self.name else ""),
               f"platform: android {', '.join(self.abis) or '(no native libs)'}",
               f"unity:    {self.unity_version or ('unknown version' if self.is_unity else 'not a Unity game')}",
               f"scripts:  {self.backend.upper() if self.backend != 'unknown' else 'unknown'}",
               f"unpacked: {self.folder}"]
        if self.metadata:
            out.append(f"metadata: {self.metadata}")
        out += [f"note:     {n}" for n in self.notes]
        out += [f"PROTECTED: {p}" for p in self.protections]
        if self.protected:
            out.append("status:   protected - UnityKit stops here (it doesn't remove or bypass protections)")
        elif not self.is_unity:
            out.append("status:   not a Unity game (no assets/bin/Data)")
        else:
            out.append("status:   can be exported with AssetRipper (Rip / Export), then rebuilt with Unity WebGL"
                       + (" - Mono, the fast path" if self.backend == "mono" else
                          " - IL2CPP: scripts are stubs until il2csharp fills them; expect hand work"))
        return out


def is_apk_input(path) -> bool:
    p = Path(path)
    if p.is_file():
        return p.suffix.lower() in APK_EXT
    if p.is_dir():
        return (p / "assets" / "bin" / "Data").is_dir() or (p / "AndroidManifest.xml").is_file() or \
            any(c.suffix.lower() == ".apk" for c in p.iterdir() if c.is_file())
    return False


def _safe_extract(z: zipfile.ZipFile, dest: Path, want=lambda n: True) -> int:
    root = dest.resolve()
    n = 0
    for m in z.infolist():
        if m.is_dir() or not want(m.filename):
            continue
        out = (dest / m.filename).resolve()
        if root not in out.parents:
            raise SystemExit(f"{z.filename}: entry {m.filename!r} points outside the folder; not unpacking it")
        if out.exists() and out.stat().st_size == m.file_size:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        with z.open(m) as src, open(out, "wb") as f:
            while True:
                b = src.read(1 << 20)
                if not b:
                    break
                f.write(b)
        n += 1
    return n


def _apk_member(name: str) -> bool:
    """what an APK contributes: Unity data, native libs, the manifest and dex (for the protection scan)"""
    return name.startswith(("assets/", "lib/")) or name == "AndroidManifest.xml" or re.fullmatch(r"classes\d*\.dex", name) is not None


def _merge_apk(apk: Path | zipfile.ZipFile, dest: Path, log) -> int:
    z = apk if isinstance(apk, zipfile.ZipFile) else zipfile.ZipFile(apk)
    # a base APK may already have dex/manifest from another split: only the first one is kept
    n = _safe_extract(z, dest, lambda m: _apk_member(m) and not (
        (m == "AndroidManifest.xml" or m.endswith(".dex")) and (dest / m).exists()))
    log(f"  {Path(z.filename).name}: {n} file(s)")
    return n


def unpack(path, dest=None, log=print) -> Path:
    """Unpack an APK / bundle / split folder into dest (default builds/<name>_apk). Already unpacked: returned as is."""
    from .paths import BUILDS, safe_name
    p = Path(path).resolve()
    if p.is_dir() and (p / "assets" / "bin" / "Data").is_dir():
        return p
    dest = Path(dest) if dest else BUILDS / (safe_name(p.stem) + "_apk")
    stamp = dest / ".unitykit_apk.json"
    sig = {"source": str(p), "size": p.stat().st_size if p.is_file() else 0,
           "mtime": int(p.stat().st_mtime)}
    if stamp.exists():
        try:
            if json.loads(stamp.read_text("utf-8")) == sig:
                log(f"Already unpacked: {dest}")
                return dest
        except (OSError, ValueError):
            pass
    dest.mkdir(parents=True, exist_ok=True)
    log(f"Unpacking {p.name} -> {dest}")
    if p.is_dir():                                   # a folder of split APKs (base.apk + split_config.*.apk)
        apks = sorted(c for c in p.iterdir() if c.suffix.lower() == ".apk")
        apks.sort(key=lambda c: 0 if c.stem in ("base", "base-master") else 1)
        for a in apks:
            _merge_apk(a, dest, log)
        for o in sorted(p.rglob("*.obb")):
            _merge_obb(o, dest, log)
    elif p.suffix.lower() == ".apk":
        _merge_apk(p, dest, log)
    else:                                            # .xapk / .apks / .apkm: a zip of APKs (+ OBBs, manifest.json)
        with zipfile.ZipFile(p) as outer:
            names = outer.namelist()
            if "manifest.json" in names:
                try:
                    (dest / "xapk_manifest.json").write_bytes(outer.read("manifest.json"))
                except KeyError:
                    pass
            inner = [n for n in names if n.lower().endswith(".apk")]
            if not inner and any(n.startswith("assets/") for n in names):
                _merge_apk(outer, dest, log)
            inner.sort(key=lambda n: 0 if Path(n).stem in ("base", "base-master") or Path(n).stem == p.stem else 1)
            tmp = dest / ".splits"
            tmp.mkdir(exist_ok=True)
            for n in inner:
                f = tmp / Path(n).name
                if not f.exists() or f.stat().st_size != outer.getinfo(n).file_size:
                    with outer.open(n) as src, open(f, "wb") as out:
                        while True:
                            b = src.read(1 << 20)
                            if not b:
                                break
                            out.write(b)
                try:
                    _merge_apk(f, dest, log)
                except zipfile.BadZipFile:
                    log(f"  {n}: not a zip (encrypted or damaged bundle) - skipped")
            for n in [n for n in names if n.lower().endswith(".obb")]:
                f = tmp / Path(n).name
                if not f.exists():
                    with outer.open(n) as src, open(f, "wb") as out:
                        while True:
                            b = src.read(1 << 20)
                            if not b:
                                break
                            out.write(b)
                _merge_obb(f, dest, log)
    stamp.write_text(json.dumps(sig), "utf-8")
    return dest


def _merge_obb(obb: Path, dest: Path, log):
    """Unity's split-binary OBB is a zip holding more of assets/bin/Data"""
    try:
        with zipfile.ZipFile(obb) as z:
            n = _safe_extract(z, dest, lambda m: m.startswith("assets/"))
        log(f"  {obb.name}: {n} file(s) (Unity OBB)")
    except zipfile.BadZipFile:
        log(f"  {obb.name}: not a Unity OBB (not a zip) - left out")


def _version(data_dir: Path) -> str:
    for name in ("globalgamemanagers", "data.unity3d", "mainData", "unity default resources", "level0"):
        f = data_dir / name
        if f.is_file():
            with open(f, "rb") as h:
                m = VERSION_RE.search(h.read(8192))
            if m:
                return m.group(1).decode()
    # split data (globalgamemanagers.split0 ...) or only bundles
    for f in sorted(data_dir.glob("*.split0"))[:4] + sorted(data_dir.glob("*"))[:40]:
        if f.is_file():
            try:
                with open(f, "rb") as h:
                    m = VERSION_RE.search(h.read(8192))
                if m:
                    return m.group(1).decode()
            except OSError:
                pass
    return ""


def _manifest_package(folder: Path) -> str:
    j = folder / "xapk_manifest.json"
    if j.exists():
        try:
            d = json.loads(j.read_text("utf-8", errors="replace"))
            return d.get("package_name") or ""
        except ValueError:
            pass
    return ""


def _xapk_name(folder: Path) -> str:
    j = folder / "xapk_manifest.json"
    try:
        return json.loads(j.read_text("utf-8", errors="replace")).get("name") or ""
    except (OSError, ValueError):
        return ""


def scan_protection(folder: Path) -> list[str]:
    found = []
    lib = folder / "lib"
    if lib.is_dir():
        for so in lib.rglob("*.so"):
            for rx, what in PROTECTOR_LIBS:
                if rx.match(so.name) and what not in found:
                    found.append(what)
    for dex in sorted(folder.glob("classes*.dex")):
        try:
            blob = dex.read_bytes()
        except OSError:
            continue
        for marker, what in DEX_MARKERS:
            if marker in blob and what not in found:
                found.append(what)
    meta = folder / "assets" / "bin" / "Data" / "Managed" / "Metadata" / "global-metadata.dat"
    if meta.is_file():
        with open(meta, "rb") as f:
            if f.read(4) != META_MAGIC:
                found.append("IL2CPP global-metadata.dat is encrypted or obfuscated (no 0xFAB11BAF magic)")
    return found


def inspect(path, dest=None, log=print) -> AndroidGame:
    src = Path(path).resolve()
    folder = unpack(src, dest, log)
    g = AndroidGame(src, folder)
    g.package = _manifest_package(folder)
    g.name = _xapk_name(folder) or g.package or re.sub(r"[_-]\d+(?:[._-]\d+)+(?:[_-].*)?$", "", src.stem) or src.stem
    data = folder / "assets" / "bin" / "Data"
    lib = folder / "lib"
    g.abis = [a for a in ABIS if (lib / a).is_dir()]
    if data.is_dir():
        g.unity_version = _version(data)
        meta = data / "Managed" / "Metadata" / "global-metadata.dat"
        il2 = [lib / a / "libil2cpp.so" for a in g.abis if (lib / a / "libil2cpp.so").is_file()]
        if il2 or meta.is_file():
            g.backend = "il2cpp"
            g.metadata = meta if meta.is_file() else None
            g.native = il2[0] if il2 else None
            if not il2:
                g.notes.append("global-metadata.dat but no libil2cpp.so: the ABI split with the native code is missing")
            if not meta.is_file():
                g.notes.append("libil2cpp.so but no global-metadata.dat (moved or renamed: often a sign of protection)")
        elif (data / "Managed").is_dir() and any((data / "Managed").glob("*.dll")):
            g.backend = "mono"
            if not (data / "Managed" / "Assembly-CSharp.dll").is_file():
                g.notes.append("Mono, but no Assembly-CSharp.dll")
        if "armeabi-v7a" in g.abis and len(g.abis) == 1 and g.backend == "il2cpp":
            g.notes.append("32-bit ARM only: il2csharp can't lift ARMv7, so script bodies stay stubs")
    else:
        if (folder / "assets").is_dir() and any((folder / "assets").glob("*.pak")) or any(lib.rglob("libUE4.so")):
            g.notes.append("Unreal Engine game, not Unity")
        elif any(lib.rglob("libunity.so")):
            g.notes.append("libunity.so but no assets/bin/Data: the asset pack / OBB with the game data is missing")
    g.protections = scan_protection(folder)
    for dex in sorted(folder.glob("classes*.dex")):
        try:
            blob = dex.read_bytes()
        except OSError:
            continue
        for marker, what in DEX_NOTES:
            if marker in blob and what not in g.notes:
                g.notes.append(what)
    return g


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="unpack and identify a Unity Android game")
    ap.add_argument("apk")
    ap.add_argument("-o", "--out")
    a = ap.parse_args(argv)
    g = inspect(a.apk, a.out)
    print("\n".join(g.summary()))
    return 3 if g.protected else (0 if g.is_unity else 2)


if __name__ == "__main__":
    raise SystemExit(main())
