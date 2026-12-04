import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

from . import pe as pemod

SYSTEM = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
SYSTEM32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "SysWOW64"
RUNTIME_DLLS = {"ucrtbase.dll", "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_1.dll",
                "msvcp140_2.dll", "msvcp140_atomic_wait.dll", "concrt140.dll", "vccorlib140.dll", "msvcrt.dll"}
# Stateless functions that are faster as host code. Anything that touches CRT state stays recompiled.
PURE = {"memcpy", "memmove", "memset", "memcmp", "memchr", "strlen", "strcmp", "strncmp", "strchr", "strrchr", "strstr",
        "wcslen", "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "sqrt", "exp", "log", "log10", "pow", "fmod",
        "floor", "ceil", "sinf", "cosf", "tanf", "asinf", "acosf", "atanf", "atan2f", "sqrtf", "expf", "logf", "log10f",
        "powf", "fmodf", "floorf", "ceilf", "hypot", "hypotf", "sinh", "cosh", "tanh", "round", "roundf", "trunc", "truncf",
        "log2", "log2f", "exp2", "exp2f", "cbrt", "ldexp", "frexp", "modf", "modff"}
THUNK_BASE = 0x10000
ORDINALS = {"xaudio2_9redist.dll": {1: "XAudio2Create", 2: "CreateAudioReverb", 3: "CreateAudioVolumeMeter", 4: "CreateFX",
                                   5: "X3DAudioCalculate", 6: "X3DAudioInitialize"},
            "ws2_32.dll": {1: "accept", 2: "bind", 3: "closesocket", 4: "connect", 5: "getpeername", 6: "getsockname", 7: "getsockopt",
                           8: "htonl", 9: "htons", 10: "ioctlsocket", 11: "inet_addr", 12: "inet_ntoa", 13: "listen", 14: "ntohl",
                           15: "ntohs", 16: "recv", 17: "recvfrom", 18: "select", 19: "send", 20: "sendto", 21: "setsockopt",
                           22: "shutdown", 23: "socket", 51: "gethostbyaddr", 52: "gethostbyname", 53: "getprotobyname",
                           55: "getservbyname", 57: "gethostname", 111: "WSAGetLastError", 112: "WSASetLastError",
                           115: "WSAStartup", 116: "WSACleanup", 151: "__WSAFDIsSet"},
            "dsound.dll": {1: "DirectSoundCreate", 2: "DirectSoundEnumerateA", 3: "DirectSoundEnumerateW", 6: "DirectSoundCaptureCreate",
                           11: "DirectSoundCreate8", 12: "DirectSoundCaptureCreate8"}}
FIRST_BASE = 0x00400000
# versioned Visual C++ runtimes (msvcr71..msvcr120, msvcp60..msvcp120): recompiled like ucrtbase, the game's own copy first,
# since an import resolved to a copy found later (as a shipped DLL) still has to be initialised before its users
VERSIONED_CRT = re.compile(r"^msvc[rp]\d+\.dll$", re.I)


# shipped DLLs that are served by the runtime instead (XAudio2 2.9, dbghelp) or never used in a browser build (denoisers,
# streaming-service SDKs, browsers, VR)
SKIP_DLLS = re.compile(r"(libcef|chrome_elf|libegl|libglesv2|d3dcompiler|gfsdk_aftermath|winpixeventruntime|dxgi|d3d1\d|"
                       r"steam_api|nvtt|embree|tbb|libsndfile|ue4prereq|crashreport|unrealcefsubprocess|steamvr|openvr|oculus|libovr|"
                       r"xaudio2_\d|openimagedenoise|gfnruntimesdk|dbghelp|nvngx|^sl\.|libxess|libxell|amd_fidelityfx|ffx_|directml|"
                       r"crashpad|msquic|nvlowlatency|reflex|^api-ms-win-|^ext-ms-win-|^xinput[0-9]|^x3daudio|beclient|easyanticheat|gfesdk|"
                       r"^dsetup|^d3dx9_|^steamapiupdater|^cudart|^wxmsw|^dinput8?\.dll$|^xapofx)", re.I)


_sys_ords = {}


def system_ord_name(dll, ordinal, sysdir=SYSTEM):
    """The name Windows' own copy of a DLL exports under an ordinal, for imports by number."""
    key = (dll, str(sysdir))
    if key not in _sys_ords:
        try:
            _sys_ords[key] = pemod.load(sysdir / dll).ord_names if (sysdir / dll).is_file() else {}
        except Exception:
            _sys_ords[key] = {}
    return _sys_ords[key].get(ordinal)


def sxs_dirs(d):
    """side-by-side runtime folders next to an exe (Microsoft.VC90.CRT and the like), which older games ship their CRT in"""
    try:
        return [p for p in Path(d).iterdir() if p.is_dir() and re.match(r"Microsoft\.VC\d+\.\w+$", p.name, re.I)]
    except OSError:
        return []


WINSXS = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "WinSxS"


def sxs_crt(name, bits):
    """Visual C++ 2005/2008 runtime DLLs (msvcr80, msvcp90...) that a game doesn't ship, from Windows' side-by-side
    store, newest version first, as the Windows loader resolves them through the game's manifest"""
    m = re.match(r"msvc[rpm](\d)0\.dll$", name, re.I)
    if not m or not WINSXS.is_dir():
        return None
    arch = "x86" if bits == 32 else "amd64"

    def version(d):
        v = re.search(r"_(\d+)\.(\d+)\.(\d+)\.(\d+)_", d.name)
        return tuple(int(x) for x in v.groups()) if v else (0,)
    for d in sorted(WINSXS.glob(f"{arch}_microsoft.vc{m[1]}0.crt_*"), key=version, reverse=True):
        if (d / name).is_file():
            return d / name
    return None


def game_dlls(exe):
    """DLLs shipped with the game that it may load at runtime (PhysX, codecs, middleware)."""
    exe = Path(exe)
    try:
        bits = pemod.load(exe).bits
    except Exception:
        bits = 64
    root = exe.parent
    for _ in range(4):
        if (root / "Engine").is_dir():
            break
        root = root.parent
    else:
        root = exe.parent
    found = []
    for p in root.rglob("*.dll"):
        # plugin binaries are runtime middleware (FMOD, Wwise...) in shipped games; editor modules are the exception
        if SKIP_DLLS.search(p.name) or "Mods" in p.parts or re.match(r"(UE4|Unreal)Editor", p.name, re.I):
            continue
        # only DLLs the exe could load: 64-bit games often ship 32-bit leftovers (and the reverse), so it goes by the
        # DLL's own bitness rather than its folder name (a 32-bit game keeps everything under Binaries\Win32)
        try:
            m = pemod.load(p)
        except Exception:
            continue
        if m and m.bits == bits and not any(re.match(r"Microsoft\.VC\d+\.", x, re.I) for x in p.parts):
            found.append(p)
    return root, found


def apiset(name):
    n = name.lower()
    if n.startswith("api-ms-win-crt-"):
        return "ucrtbase.dll"
    return n


@dataclass
class Module:
    name: str
    path: Path
    pe: object
    base: int = 0
    deps: list = field(default_factory=list)

    @property
    def is_dll(self):
        return self.path.suffix.lower() == ".dll"


class Linker:
    def __init__(self, exe, search=(), hle_names=(), recompile_system=True, extra=()):
        self.exe = Path(exe)
        self.search = [self.exe.parent, *sxs_dirs(self.exe.parent), *map(Path, search)]
        from . import stdcall
        stdcall.SEARCH[:] = [str(d) for d in self.search]
        self.hle = set(hle_names)
        self.recompile_system = recompile_system
        self.modules = {}
        self.order = []
        self.thunks = []
        self.thunk_index = {}
        self.missing = []
        self.bits = pemod.load(self.exe).bits
        self.sysdir = SYSTEM if self.bits == 64 else SYSTEM32
        root = self.add(self.exe)
        for e in extra:
            self.add(Path(e))
        self.assign_bases()
        self.init_order = self.dependency_order(root)

    def find(self, dll):
        n = apiset(dll)
        # left to the runtime: API-set forwarders a game ships, and DLLs the browser can't use
        if SKIP_DLLS.search(n):
            return None
        if VERSIONED_CRT.match(n):
            for d in self.search:
                if (d / n).is_file() and self.bits_of(d / n) == self.bits:
                    return d / n
            if (self.sysdir / n).is_file():
                return self.sysdir / n
            return sxs_crt(n, self.bits)
        if n not in RUNTIME_DLLS and (self.sysdir / n).is_file():
            return None
        for d in self.search:
            p = d / n
            if p.is_file() and self.bits_of(p) == self.bits:
                return p
        if self.recompile_system and n in RUNTIME_DLLS and (self.sysdir / n).is_file():
            return self.sysdir / n
        return sxs_crt(n, self.bits)

    def bits_of(self, p):
        try:
            return pemod.load(p).bits
        except Exception:
            return 0

    def add(self, path):
        key = path.name.lower()
        if key in self.modules:
            return self.modules[key]
        m = Module(key, path, pemod.load(path))
        self.modules[key] = m
        self.order.append(m)
        for dll in dict.fromkeys(apiset(i.dll) for i in m.pe.imports):
            p = self.find(dll)
            if p:
                m.deps.append(self.add(p).name)
        return m

    def assign_bases(self):
        base = FIRST_BASE
        exe = self.order[0].pe
        # an image without relocations has to sit at its own base
        if not exe.relocs and exe.image_base >= FIRST_BASE and exe.image_base < 0x40000000:
            base = exe.image_base
        for m in self.order:
            m.base = base
            base = (base + m.pe.image_size + 0xFFFF) & ~0xFFFF
        self.end = base

    def dependency_order(self, root):
        """DllMain order: every module after the modules it imports from. Dependencies are taken from the final module
        set, since a DLL can join it after its users were added (a CRT the game ships, found as one of its DLLs)"""
        for m in self.order:
            for dll in dict.fromkeys(apiset(i.dll) for i in m.pe.imports):
                if dll in self.modules and dll != m.name and dll not in m.deps:
                    m.deps.append(dll)
        seen, out = set(), []

        def visit(m):
            if m.name in seen:
                return
            seen.add(m.name)
            for d in m.deps:
                visit(self.modules[d])
            out.append(m)

        # the exe last: it isn't a DLL (no DllMain), and its own entry runs after every DLL is initialised
        for m in self.order:
            if m is not root:
                visit(m)
        visit(root)
        return out

    def thunk(self, name, dll):
        if name not in self.thunk_index:
            self.thunk_index[name] = len(self.thunks)
            self.thunks.append((name, dll))
            if name not in self.hle:
                self.missing.append(f"{dll}!{name}")
        elif dll and not self.thunks[self.thunk_index[name]][1]:
            # every runtime function gets a thunk up front with no DLL; the first import of it names the DLL, which decides
            # its 32-bit calling convention (XAPOFX's CreateFX is cdecl, XAudio 2.9's stdcall)
            self.thunks[self.thunk_index[name]] = (name, dll)
        return THUNK_BASE + 8 * self.thunk_index[name]

    def resolve(self, dll, name, depth=0):
        n = apiset(dll)
        if name.startswith("#") and n not in self.modules:
            name = ORDINALS[n].get(int(name[1:]), name) if n in ORDINALS else name
            if name.startswith("#"):
                name = system_ord_name(n, int(name[1:]), self.sysdir) or name
        if name in PURE and name in self.hle:
            return self.thunk(name, n)
        m = self.modules.get(n)
        if m is None or depth > 8:
            return self.thunk(name, n)
        if name.startswith("#"):
            t = m.pe.exports_ord.get(int(name[1:]))
        else:
            t = m.pe.exports.get(name)
        if t is None:
            return self.thunk(name, n)
        if isinstance(t, str):
            fdll, fname = t.split(".", 1)
            return self.resolve(fdll + ".dll", fname, depth + 1)
        return m.base + t

    def images(self):
        """Relocated module images with every import slot already pointing at its target."""
        for name in sorted(self.hle):
            self.thunk(name, "")
        out = []
        for m in self.order:
            img = bytearray(m.pe.image(m.base))
            for imp in m.pe.imports:
                struct.pack_into("<Q" if m.pe.bits == 64 else "<I", img, imp.iat_rva, self.resolve(imp.dll, imp.name))
            out.append((m, bytes(img)))
        return out
