"""IL2CPP global-metadata.dat reader (metadata versions 24 to 29; 31 read best-effort).

Only what UnityKit needs is read: strings, images (assemblies), type definitions and method definitions. With them
every method of the game gets a readable name ("Assembly-CSharp.dll PlayerControl::FixedUpdate"), and the method
pointer tables in GameAssembly.dll / libil2cpp.so (found by registration.py) give the address of each one.

The layout of the header and of each record changed between Unity versions; the variants are described here as
field lists with the version range each field exists in, the way Il2CppDumper documents them.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

SANITY = 0xFAB11BAF


class MetadataError(Exception):
    pass


def _has(ver: float, lo: float | None, hi: float | None) -> bool:
    return (lo is None or ver >= lo) and (hi is None or ver <= hi)


# header: (name, min version, max version); each is an (offset, size) pair of int32 after sanity + version
HEADER = [
    ("stringLiteral", None, None), ("stringLiteralData", None, None), ("string", None, None),
    ("events", None, None), ("properties", None, None), ("methods", None, None),
    ("parameterDefaultValues", None, None), ("fieldDefaultValues", None, None),
    ("fieldAndParameterDefaultValueData", None, None), ("fieldMarshaledSizes", None, None),
    ("parameters", None, None), ("fields", None, None), ("genericParameters", None, None),
    ("genericParameterConstraints", None, None), ("genericContainers", None, None), ("nestedTypes", None, None),
    ("interfaces", None, None), ("vtableMethods", None, None), ("interfaceOffsets", None, None),
    ("typeDefinitions", None, None), ("rgctxEntries", None, 24.1), ("images", None, None), ("assemblies", None, None),
]

# type definition fields: (name, fmt, min, max)
TYPEDEF = [
    ("nameIndex", "I", None, None), ("namespaceIndex", "I", None, None), ("customAttributeIndex", "i", None, 24),
    ("byvalTypeIndex", "i", None, None), ("byrefTypeIndex", "i", None, 24.5), ("declaringTypeIndex", "i", None, None),
    ("parentIndex", "i", None, None), ("elementTypeIndex", "i", None, None), ("rgctxStartIndex", "i", None, 24.1),
    ("rgctxCount", "i", None, 24.1), ("genericContainerIndex", "i", None, None), ("flags", "I", None, None),
    ("fieldStart", "i", None, None), ("methodStart", "i", None, None), ("eventStart", "i", None, None),
    ("propertyStart", "i", None, None), ("nestedTypesStart", "i", None, None), ("interfacesStart", "i", None, None),
    ("vtableStart", "i", None, None), ("interfaceOffsetsStart", "i", None, None),
    ("method_count", "H", None, None), ("property_count", "H", None, None), ("field_count", "H", None, None),
    ("event_count", "H", None, None), ("nested_type_count", "H", None, None), ("vtable_count", "H", None, None),
    ("interfaces_count", "H", None, None), ("interface_offsets_count", "H", None, None),
    ("bitfield", "I", None, None), ("token", "I", None, None),
]

METHODDEF = [
    ("nameIndex", "I", None, None), ("declaringType", "i", None, None), ("returnType", "i", None, None),
    ("returnParameterToken", "I", 31, None), ("parameterStart", "i", None, None),
    ("customAttributeIndex", "i", None, 24), ("genericContainerIndex", "i", None, None),
    ("methodIndex", "i", None, 24.1), ("invokerIndex", "i", None, 24.1), ("delegateWrapperIndex", "i", None, 24.1),
    ("rgctxStartIndex", "i", None, 24.1), ("rgctxCount", "i", None, 24.1), ("token", "I", None, None),
    ("flags", "H", None, None), ("iflags", "H", None, None), ("slot", "H", None, None),
    ("parameterCount", "H", None, None),
]

IMAGEDEF = [
    ("nameIndex", "I", None, None), ("assemblyIndex", "i", None, None), ("typeStart", "i", None, None),
    ("typeCount", "I", None, None), ("exportedTypeStart", "i", 24, None), ("exportedTypeCount", "I", 24, None),
    ("entryPointIndex", "i", None, None), ("token", "I", None, None), ("customAttributeStart", "i", 24.1, None),
    ("customAttributeCount", "I", 24.1, None),
]


def _layout(fields, ver):
    names, fmt = [], "<"
    for n, f, lo, hi in fields:
        if _has(ver, lo, hi):
            names.append(n)
            fmt += f
    return names, struct.Struct(fmt)


@dataclass
class Image:
    name: str
    type_start: int
    type_count: int
    methods: list = field(default_factory=list)   # (token, full name), in metadata order
    indexed: list = field(default_factory=list)   # (methodIndex, full name): metadata 24.1 and older


@dataclass
class Metadata:
    version: float
    images: list
    type_names: list
    method_count: int

    def image(self, name: str):
        return next((i for i in self.images if i.name.lower() == name.lower()), None)


def _records(data, off, size, names, st):
    n = size // st.size
    return [dict(zip(names, st.unpack_from(data, off + i * st.size))) for i in range(n)]


def _fits(data, ver, hdr):
    """the record sizes this version implies divide the sections evenly (picks the 24.x sub-version)"""
    for sec, fields in (("typeDefinitions", TYPEDEF), ("methods", METHODDEF), ("images", IMAGEDEF)):
        off, size = hdr[sec]
        st = _layout(fields, ver)[1]
        if size % st.size or off + size > len(data):
            return False
    return True


def load(path: str | Path) -> Metadata:
    data = Path(path).read_bytes()
    if len(data) < 256:
        raise MetadataError("file too small")
    sanity, ver = struct.unpack_from("<Ii", data, 0)
    if sanity != SANITY:
        raise MetadataError(f"not IL2CPP metadata (magic {sanity:#x}); it may be encrypted by the game")
    if ver < 24 or ver > 31:
        raise MetadataError(f"metadata version {ver} is not supported (24-31 are)")
    # 24 has sub-versions only visible from record sizes; 27/29 too (27.1, 29.1 add fields elsewhere, not here)
    candidates = {24: [24.0, 24.1, 24.2, 24.4, 24.5], 27: [27.0], 29: [29.0], 31: [31.0]}.get(ver, [float(ver)])
    for v in candidates:
        hdr, pos = {}, 8
        for n, lo, hi in HEADER:
            if _has(v, lo, hi):
                hdr[n] = struct.unpack_from("<ii", data, pos)
                pos += 8
        if _fits(data, v, hdr):
            break
    else:
        raise MetadataError(f"metadata version {ver}: record sizes don't match any known layout")
    so, ss = hdr["string"]

    def string(i):
        a = so + i
        b = data.index(b"\0", a, so + ss)
        return data[a:b].decode("utf-8", "replace")

    tdefs = _records(data, *hdr["typeDefinitions"], *_layout(TYPEDEF, v))
    mdefs = _records(data, *hdr["methods"], *_layout(METHODDEF, v))
    idefs = _records(data, *hdr["images"], *_layout(IMAGEDEF, v))

    type_names = []
    for t in tdefs:
        ns, nm = string(t["namespaceIndex"]), string(t["nameIndex"])
        type_names.append(f"{ns}.{nm}" if ns else nm)
    # nested types: prefix the declaring type ("Outer/Inner") from each type's nested-type list
    no, ns_ = hdr["nestedTypes"]
    nested = struct.unpack_from(f"<{ns_ // 4}i", data, no) if ns_ else ()
    for ti, t in enumerate(tdefs):
        for k in range(t["nestedTypesStart"], t["nestedTypesStart"] + t["nested_type_count"]):
            if 0 <= k < len(nested) and 0 <= nested[k] < len(type_names):
                type_names[nested[k]] = f"{type_names[ti]}/{type_names[nested[k]].rsplit('.', 1)[-1]}"
    images = []
    for im in idefs:
        img = Image(string(im["nameIndex"]), im["typeStart"], im["typeCount"])
        for ti in range(im["typeStart"], im["typeStart"] + im["typeCount"]):
            t = tdefs[ti]
            for mi in range(t["methodStart"], t["methodStart"] + t["method_count"]):
                if 0 <= mi < len(mdefs):
                    m = mdefs[mi]
                    full = f"{type_names[ti]}::{string(m['nameIndex'])}"
                    img.methods.append((m["token"], full))
                    if m.get("methodIndex", -1) >= 0:
                        img.indexed.append((m["methodIndex"], full))
        images.append(img)
    return Metadata(v, images, type_names, len(mdefs))
