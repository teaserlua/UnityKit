"""Shader triage and cleanup (phase 4 of the porting guide, automated where it can be).

inventory  - every .shader with its name, size and a bucket:
               package-copy  same name as a shader Unity already ships (remap materials to the real one)
               huge          decompiled monster that chokes the shader compiler (replace)
               stub          truncated / empty SubShader (replace)
               no-webgl      geometry/tessellation stages, which WebGL2 can't run (replace)
               birp-in-urp   built-in pipeline shader inside a URP project (renders pink; replace)
               decompiled    AssetRipper's decompiled HLSL (usually fine; fixed in place)
               game          normal hand-written shader
fixes      - "QUEUE" -> "Queue" style tag-case bugs, duplicate global declarations (gles3 errors),
             #pragma target lowered to 3.5 when nothing needs more
replace    - writes a simple working shader with the SAME name, Properties and .meta GUID, so every
             material keeps working (lit or unlit, opaque/cutout/transparent/additive, BiRP or URP)
"""
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import csharp
from .context import read_text
from .unityfiles import asmdefs, find_package_dirs, guid_of, rewrite_refs  # noqa: F401

SHADER_NAME_RE = re.compile(r'^\s*Shader\s+"([^"]+)"', re.M)
BUILTIN = {  # name -> (fileID, guid, type) of shaders built into the editor
    "Standard": (46, "0000000000000000f000000000000000", 0),
}
TAG_CANON = {k.upper(): k for k in ["Queue", "RenderType", "IgnoreProjector", "LightMode", "PreviewType",
                                    "CanUseSpriteAtlas", "DisableBatching", "ForceNoShadowCasting",
                                    "RenderPipeline", "PassFlags", "RequireOptions"]}
QUEUE_CANON = {k.upper(): k for k in ["Background", "Geometry", "AlphaTest", "Transparent", "Overlay"]}
NEEDS_SM4 = re.compile(r"#pragma\s+(?:geometry|hull|domain)\b|RW(?:Texture|StructuredBuffer|ByteAddressBuffer)|"
                       r"\bStructuredBuffer\b|Interlocked\w+\(|#pragma\s+require\b|AppendStructuredBuffer", re.I)
PROGRAM_RE = re.compile(r"(CGPROGRAM|HLSLPROGRAM|CGINCLUDE|HLSLINCLUDE)(.*?)(ENDCG|ENDHLSL)", re.S)
GLOBAL_DECL = re.compile(
    r"^[ \t]*(?:uniform\s+)?(?:static\s+)?(?:const\s+)?(?:float|half|fixed|int|uint|bool|sampler2D(?:_float|_half)?|"
    r"sampler3D|samplerCUBE|Texture2D(?:Array)?|Texture3D|TextureCube|SamplerState|SamplerComparisonState|"
    r"(?:float|half|fixed|int|uint)[1-4](?:x[1-4])?)\s+(\w+)\s*(?:\[[^\]]*\])?\s*;[ \t]*$", re.M)
PROP_RE = re.compile(r'(?<![\w"])((?:\[[^\]]*\]\s*)*)([A-Za-z_]\w*)\s*\(\s*"([^"]*)"\s*,\s*(\w+)\s*(\([^)]*\))?\s*\)\s*=')


@dataclass
class ShaderInfo:
    path: Path
    name: str
    size: int
    guid: str
    bucket: str = "game"
    notes: list = field(default_factory=list)


def package_shader_index(ctx):
    """{shader name: (fileID, guid, type, source)} for every shader in resolved packages."""
    from .build import find_unity
    exe = None
    try:
        exe = find_unity(ctx)
    except Exception:
        pass
    idx = {}
    for root in find_package_dirs(ctx.project, exe):
        for f in root.rglob("*.shader"):
            g = guid_of(f)
            if not g:
                continue
            try:
                head = f.read_text(encoding="utf-8", errors="replace")[:4000]
            except Exception:
                continue
            m = SHADER_NAME_RE.search(head)
            if m:
                idx.setdefault(m.group(1), (4800000, g, 3, root.name))
        for f in root.rglob("*.shadergraph"):
            g = guid_of(f)
            if g:
                idx.setdefault("Shader Graphs/" + f.stem, (-6465566751694194690, g, 3, root.name))
    return idx


def project_pipeline(ctx):
    forced = ctx.settings.get("shader_pipeline", "Auto")
    if forced in ("Built-in", "URP"):
        return forced
    mf = ctx.project / "Packages" / "manifest.json"
    if mf.exists() and "render-pipelines.universal" in mf.read_text(errors="replace"):
        return "URP"
    if ctx.recon and ctx.recon.pipeline in ("URP", "Built-in"):
        return ctx.recon.pipeline
    return "Built-in"


def classify(ctx, path, pkg_idx, pipeline):
    size = path.stat().st_size
    huge = ctx.settings.get("huge_shader_mb", 4.0) * 1048576
    try:
        if size > huge:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read(200000)
        else:
            text, _ = read_text(path)
    except Exception as e:
        return ShaderInfo(path, "?", size, guid_of(path) or "", "stub", [str(e)])
    m = SHADER_NAME_RE.search(text)
    name = m.group(1) if m else path.stem
    info = ShaderInfo(path, name, size, guid_of(path) or "")
    if name in pkg_idx or (pipeline == "Built-in" and name in BUILTIN):
        info.bucket = "package-copy"
        src = pkg_idx.get(name, (0, 0, 0, "built-in"))[3]
        info.notes.append(f"same name as {src}")
    elif size > huge:
        info.bucket = "huge"
        info.notes.append(f"{size / 1048576:.1f} MB")
    elif not re.search(r"\bPass\b|UsePass|surface\s", text) or len(text) < 200:
        info.bucket = "stub"
    elif re.search(r"#pragma\s+(?:geometry|hull|domain)\b", text):
        info.bucket = "no-webgl"
        info.notes.append("geometry/tessellation stage")
    elif pipeline == "URP" and re.search(r'"LightMode"\s*=\s*"(?:ForwardBase|ForwardAdd|Deferred|PrePassBase)"', text, re.I) \
            and "UniversalPipeline" not in text:
        info.bucket = "birp-in-urp"
    elif pipeline == "URP" and re.search(r"#pragma\s+surface\b", text):
        info.bucket = "birp-in-urp"
        info.notes.append("surface shader")
    elif "fragment_uniform_buffer" in text or "vert_main" in text:
        info.bucket = "decompiled"
    if "Output solid grey color" in text or "return float4(0.5, 0.5, 0.5, 1.0)" in text:
        # AssetRipper's fallback: any keyword combo the build didn't ship renders flat 50% grey.
        # Full-screen effects (VolFx, custom blits) hit this when they toggle keywords at runtime.
        info.notes.append("GREY FALLBACK: renders 50% grey for keyword combos the build didn't include")
    if re.search(r'"QUEUE"|"RENDERTYPE"|"LIGHTMODE"', text):
        info.notes.append("upper-case tags")
    return info


def inventory(ctx, write_report=True):
    ctx.require_project()
    pipeline = project_pipeline(ctx)
    pkg = package_shader_index(ctx)
    if not pkg:
        ctx.warn("No package shaders indexed (open the project in Unity once so Library/PackageCache exists) - "
                 "package-copy detection limited to built-ins")
    infos = []
    for p in sorted(ctx.assets.rglob("*.shader")):
        ctx.check_cancel()
        infos.append(classify(ctx, p, pkg, pipeline))
    from collections import Counter
    c = Counter(i.bucket for i in infos)
    ctx.log(f"  {len(infos)} shader(s), pipeline {pipeline}: " + ", ".join(f"{k} {v}" for k, v in c.most_common()))
    if write_report:
        lines = ["bucket\tsize_kb\tname\tpath\tnotes"]
        for i in infos:
            lines.append(f"{i.bucket}\t{i.size // 1024}\t{i.name}\t{ctx.rel(i.path)}\t{'; '.join(i.notes)}")
        p = ctx.note("shaders.tsv", "\n".join(lines))
        ctx.log(f"  Inventory: {p}")
    return infos, pkg, pipeline


# ---------------------------------------------------------------------------------------- in-place fixes
def fix_tags(text):
    def tags(m):
        body = m.group(1)
        body = re.sub(r'"(\w+)"(\s*=\s*)"([^"]*)"',
                      lambda mm: '"%s"%s"%s"' % (
                          TAG_CANON.get(mm.group(1).upper(), mm.group(1)) if mm.group(1).isupper() else mm.group(1),
                          mm.group(2),
                          _queue_val(mm.group(3)) if mm.group(1).upper() == "QUEUE" else mm.group(3)), body)
        return "Tags {" + body + "}"
    return re.sub(r"Tags\s*\{([^}]*)\}", tags, text)


def _queue_val(v):
    m = re.match(r"([A-Za-z]+)(.*)$", v)
    if m and m.group(1).upper() in QUEUE_CANON:
        return QUEUE_CANON[m.group(1).upper()] + m.group(2)
    return v


def dedupe_globals(text):
    """Comment out a second identical top-level declaration inside one program block (gles3 rejects it)."""
    count = [0]

    def fix_block(m):
        body = m.group(2)
        code = csharp.mask(body)
        seen = {}
        depth = 0
        pp = 0
        out_lines = body.split("\n")
        code_lines = code.split("\n")
        for i, (ln, cl) in enumerate(zip(out_lines, code_lines)):
            s = cl.strip()
            if s.startswith("#if") or s.startswith("#el") or s.startswith("#endif"):
                pp += 1
            if depth == 0:
                d = GLOBAL_DECL.match(cl)
                if d:
                    name = d.group(1)
                    if name in seen and seen[name] == pp:
                        out_lines[i] = "// [RipKit] duplicate declaration removed: " + ln.strip()
                        count[0] += 1
                    else:
                        seen[name] = pp
            depth += cl.count("{") - cl.count("}")
        return m.group(1) + "\n".join(out_lines) + m.group(3)
    new = PROGRAM_RE.sub(fix_block, text)
    return new, count[0]


def lower_target(text):
    if NEEDS_SM4.search(text):
        return text, 0
    return re.subn(r"(#pragma\s+target\s+)(?:4\.[0-9]|5\.0|5)\b", r"\g<1>3.5", text)


def fix_in_place(ctx, infos, do_tags=True, do_dedupe=True, do_target=True):
    stats = {"tags": 0, "dedupe": 0, "target": 0}
    huge = ctx.settings.get("huge_shader_mb", 4.0) * 1048576
    for i in infos:
        ctx.check_cancel()
        if i.bucket in ("package-copy",) or i.size > huge:
            continue
        try:
            t, _ = read_text(i.path)
        except Exception:
            continue
        o = t
        if do_tags:
            t2 = fix_tags(t)
            if t2 != t:
                stats["tags"] += 1
                t = t2
        if do_dedupe:
            t, n = dedupe_globals(t)
            if n:
                stats["dedupe"] += 1
        if do_target:
            t, n = lower_target(t)
            if n:
                stats["target"] += 1
        if t != o:
            ctx.write_text(i.path, t, "shaders")
    ctx.ok(f"tag case fixed in {stats['tags']}, duplicate globals in {stats['dedupe']}, target lowered in {stats['target']}")
    return stats


def remap_package_copies(ctx, infos, pkg_idx):
    """Point materials at the real package/built-in shader, then quarantine the exported copy."""
    mapping = {}
    moved = []
    for i in infos:
        if i.bucket != "package-copy" or not i.guid:
            continue
        tgt = pkg_idx.get(i.name) or BUILTIN.get(i.name)
        if not tgt:
            continue
        fid, g, ty = tgt[0], tgt[1], tgt[2]
        mapping[(4800000, i.guid)] = (fid, g, ty)
        moved.append(i)
    if not mapping:
        ctx.log("  No package copies to remap")
        return 0
    files, refs = rewrite_refs(ctx, mapping, "shadermap")
    for i in moved:
        ctx.quarantine(i.path, "package_shader_copies")
    ctx.ok(f"remapped {refs} reference(s) in {files} file(s); quarantined {len(moved)} duplicate shader(s)")
    return len(moved)


# ---------------------------------------------------------------------------------------- replacement
def extract_properties(text):
    code = csharp.mask(text)
    m = re.search(r"\bProperties\s*\{", code)
    if not m:
        return "", []
    o = m.end() - 1
    d = 0
    for j in range(o, len(code)):
        if code[j] == "{":
            d += 1
        elif code[j] == "}":
            d -= 1
            if d == 0:
                body = text[o + 1:j]
                body = "\n".join(l for l in body.split("\n") if "unity_Lightmap" not in l)
                props = [(mm.group(2), mm.group(4).lower(), mm.group(1)) for mm in PROP_RE.finditer(body)]
                return body, props
    return "", []


def _first(props, kinds, prefer, avoid=()):
    names = {p[0]: p for p in props if p[1] in kinds}
    for n in prefer:
        if n in names:
            return n
    for n, p in names.items():
        if not any(a in n.lower() for a in avoid):
            return n
    return None


def make_replacement(name, original_text, pipeline):
    body, props = extract_properties(original_text)
    tex = _first(props, ("2d",), ["_MainTex", "_BaseMap", "_BaseColorMap", "_Albedo", "_AlbedoMap", "_MainTexture", "_Diffuse"],
                 avoid=("normal", "bump", "noise", "mask", "detail", "emiss", "occlu", "metal", "spec", "height",
                        "dissolve", "flow", "ramp", "lut", "dither", "lightmap", "parallax"))
    col = _first(props, ("color",), ["_Color", "_BaseColor", "_TintColor", "_MainColor", "_Tint"], avoid=("emiss", "outline", "fog", "spec", "rim"))
    cutoff = next((p[0] for p in props if p[0] in ("_Cutoff", "_AlphaCutoff", "_AlphaClip")), None)
    low = original_text[:200000]
    transparent = bool(re.search(r'"Queue"\s*=\s*"Transparent', low, re.I) or re.search(r"\bBlend\s+(SrcAlpha|One)\s+(OneMinusSrcAlpha|One)\b", low)
                       or re.search(r"(?i)additive|alpha ?blend|transparent|particle|glow|smoke|fire|fade", name))
    additive = bool(re.search(r"\bBlend\s+(?:SrcAlpha|One)\s+One\b", low) or re.search(r"(?i)additive|\badd\b|glow", name))
    unlit = bool(re.search(r"(?i)particle|unlit|^ui/|/ui|sprite|\bfx\b|additive|skybox|blit|hidden/|text|font|vfx|glow|beam|trail|line|billboard", name)) \
        or not re.search(r"LightMode|surface|Lighting|_LightColor0|GetMainLight|UNITY_LIGHTMODEL", low)
    skybox = "skybox" in name.lower()
    cm = re.search(r"\bCull\s+(Off|Back|Front)\b", low, re.I)
    cull = cm.group(1).capitalize() if cm else ("Off" if (transparent or skybox) else "Back")
    if cutoff and not transparent:
        queue, rtype = "AlphaTest", "TransparentCutout"
    elif transparent:
        queue, rtype = "Transparent", "Transparent"
    else:
        queue, rtype = "Geometry", "Opaque"
    if skybox:
        queue, rtype = "Background", "Background"
    blend = ""
    if transparent:
        blend = "Blend SrcAlpha One\n{I}ZWrite Off" if additive else "Blend SrcAlpha OneMinusSrcAlpha\n{I}ZWrite Off"
    if skybox:
        blend = "ZWrite Off"
    header = (f"// [RipKit] Replacement for a decompiled shader that couldn't run on WebGL.\n"
              f"// Same name, properties and GUID as the original, so materials keep working.\n"
              f"// The original is in _unitykit/backup_shaders. Mode: {'unlit' if unlit else 'lit'}, "
              f"{'additive' if additive else 'transparent' if transparent else 'cutout' if cutoff else 'opaque'}, {pipeline}.\n")
    props_block = body.rstrip() if body.strip() else (
        '\n        _MainTex ("Texture", 2D) = "white" {}\n        _Color ("Color", Color) = (1,1,1,1)')
    if not body.strip():
        tex, col = "_MainTex", "_Color"
    if pipeline == "URP":
        return header + _urp(name, props_block, tex, col, cutoff, unlit, queue, rtype, cull, blend, transparent)
    return header + _birp(name, props_block, tex, col, cutoff, unlit, queue, rtype, cull, blend, transparent, additive)


def _birp(name, props, tex, col, cutoff, unlit, queue, rtype, cull, blend, transparent, additive):
    blend = blend.replace("{I}", " " * 8)
    if not unlit:
        opts = "alpha:fade" if transparent else (f"alphatest:{cutoff} addshadow" if cutoff else "fullforwardshadows")
        decl = (f"sampler2D {tex};\n" if tex else "") + (f"        fixed4 {col};\n" if col else "")
        inp = f"float2 uv{tex};" if tex else "float dummy;"
        samp = f"tex2D({tex}, IN.uv{tex})" if tex else "fixed4(1,1,1,1)"
        tint = f" * {col}" if col else ""
        if cutoff and transparent:
            decl += f"        fixed {cutoff};\n"
        return f'''Shader "{name}"
{{
    Properties
    {{{props}
    }}
    SubShader
    {{
        Tags {{ "Queue"="{queue}" "RenderType"="{rtype}" }}
        Cull {cull}
        CGPROGRAM
        #pragma surface surf Lambert {opts}
        #pragma target 3.0
        {decl.strip()}
        struct Input {{ {inp} float4 color : COLOR; }};
        void surf (Input IN, inout SurfaceOutput o)
        {{
            fixed4 c = {samp}{tint};
            o.Albedo = c.rgb;
            o.Alpha = c.a;
        }}
        ENDCG
    }}
    FallBack "{'Legacy Shaders/Transparent/VertexLit' if transparent else 'Legacy Shaders/VertexLit'}"
}}
'''
    decl = (f"sampler2D {tex}; float4 {tex}_ST;\n" if tex else "") + (f"            fixed4 {col};\n" if col else "") + \
           (f"            fixed {cutoff};\n" if cutoff else "")
    uv = f"o.uv = TRANSFORM_TEX(v.uv, {tex});" if tex else "o.uv = v.uv;"
    samp = f"tex2D({tex}, i.uv)" if tex else "fixed4(1,1,1,1)"
    tint = f" * {col}" if col else ""
    clip = f"clip(c.a - {cutoff});" if cutoff else ""
    fog = "UNITY_APPLY_FOG_COLOR(i.fogCoord, c, fixed4(0,0,0,0));" if additive else "UNITY_APPLY_FOG(i.fogCoord, c);"
    return f'''Shader "{name}"
{{
    Properties
    {{{props}
    }}
    SubShader
    {{
        Tags {{ "Queue"="{queue}" "RenderType"="{rtype}" "IgnoreProjector"="True" }}
        Cull {cull}
        {blend}
        Pass
        {{
            CGPROGRAM
            #pragma vertex vert
            #pragma fragment frag
            #pragma multi_compile_fog
            #include "UnityCG.cginc"
            {decl.strip()}
            struct appdata {{ float4 vertex : POSITION; float2 uv : TEXCOORD0; fixed4 color : COLOR; }};
            struct v2f {{ float4 pos : SV_POSITION; float2 uv : TEXCOORD0; fixed4 color : COLOR; UNITY_FOG_COORDS(1) }};
            v2f vert (appdata v)
            {{
                v2f o;
                o.pos = UnityObjectToClipPos(v.vertex);
                {uv}
                o.color = v.color;
                UNITY_TRANSFER_FOG(o, o.pos);
                return o;
            }}
            fixed4 frag (v2f i) : SV_Target
            {{
                fixed4 c = {samp}{tint} * i.color;
                {clip}
                {fog}
                return c;
            }}
            ENDCG
        }}
    }}
}}
'''


def _urp(name, props, tex, col, cutoff, unlit, queue, rtype, cull, blend, transparent):
    blend = blend.replace("{I}", " " * 12)
    cb = [f"float4 {tex}_ST;"] if tex else []
    if col:
        cb.append(f"half4 {col};")
    if cutoff:
        cb.append(f"half {cutoff};")
    texdecl = f"TEXTURE2D({tex}); SAMPLER(sampler{tex});" if tex else ""
    samp = f"SAMPLE_TEXTURE2D({tex}, sampler{tex}, i.uv)" if tex else "half4(1,1,1,1)"
    uv = f"TRANSFORM_TEX(v.uv, {tex})" if tex else "v.uv"
    tint = f" * {col}" if col else ""
    clip = f"clip(c.a - {cutoff});" if cutoff else ""
    if unlit:
        light = "c *= i.color;"
    else:
        light = ("Light l = GetMainLight(TransformWorldToShadowCoord(i.positionWS));\n"
                 "                half3 n = normalize(i.normalWS);\n"
                 "                c.rgb *= l.color * saturate(dot(n, l.direction)) * l.shadowAttenuation + SampleSH(n);")
    shadow = '\n        UsePass "Universal Render Pipeline/Lit/ShadowCaster"' if (not unlit and not transparent) else ""
    return f'''Shader "{name}"
{{
    Properties
    {{{props}
    }}
    SubShader
    {{
        Tags {{ "RenderPipeline"="UniversalPipeline" "Queue"="{queue}" "RenderType"="{rtype}" }}
        Pass
        {{
            Name "Forward"
            Tags {{ "LightMode"="UniversalForward" }}
            Cull {cull}
            {blend}
            HLSLPROGRAM
            #pragma vertex vert
            #pragma fragment frag
            #pragma multi_compile_fog
            #pragma multi_compile _ _MAIN_LIGHT_SHADOWS _MAIN_LIGHT_SHADOWS_CASCADE
            #include "Packages/com.unity.render-pipelines.universal/ShaderLibrary/Core.hlsl"
            #include "Packages/com.unity.render-pipelines.universal/ShaderLibrary/Lighting.hlsl"
            {texdecl}
            CBUFFER_START(UnityPerMaterial)
            {' '.join(cb)}
            CBUFFER_END
            struct Attributes {{ float4 positionOS : POSITION; float3 normalOS : NORMAL; float2 uv : TEXCOORD0; half4 color : COLOR; }};
            struct Varyings {{ float4 positionCS : SV_POSITION; float2 uv : TEXCOORD0; half4 color : COLOR; float3 normalWS : TEXCOORD1; float3 positionWS : TEXCOORD2; float fog : TEXCOORD3; }};
            Varyings vert (Attributes v)
            {{
                Varyings o;
                VertexPositionInputs p = GetVertexPositionInputs(v.positionOS.xyz);
                o.positionCS = p.positionCS;
                o.positionWS = p.positionWS;
                o.normalWS = TransformObjectToWorldNormal(v.normalOS);
                o.uv = {uv};
                o.color = v.color;
                o.fog = ComputeFogFactor(p.positionCS.z);
                return o;
            }}
            half4 frag (Varyings i) : SV_Target
            {{
                half4 c = {samp}{tint};
                {clip}
                {light}
                c.rgb = MixFog(c.rgb, i.fog);
                return c;
            }}
            ENDHLSL
        }}{shadow}
    }}
}}
'''


def replace_shaders(ctx, infos, pipeline, buckets=("huge", "stub", "no-webgl", "birp-in-urp"), names=None):
    n = 0
    for i in infos:
        ctx.check_cancel()
        if names is not None:
            if i.name not in names:
                continue
        elif i.bucket not in buckets:
            continue
        if i.bucket == "package-copy":
            continue
        try:
            with open(i.path, "r", encoding="utf-8", errors="replace") as f:
                original = f.read(400000)
        except Exception as e:
            ctx.warn(f"{i.path.name}: {e}")
            continue
        new = make_replacement(i.name, original, pipeline)
        ctx.write_text(i.path, new, "shaders")
        n += 1
        ctx.log(f"    replaced [{i.bucket}] {i.name}")
    ctx.ok(f"replaced {n} shader(s) (originals backed up in _unitykit/backup_shaders)")
    return n


def failed_shader_names(log_text):
    return sorted(set(re.findall(r"Shader error in '([^']+)'", log_text)))
