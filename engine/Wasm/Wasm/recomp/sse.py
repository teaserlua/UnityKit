import re
from pathlib import Path

import iced_x86 as I

from .lift import IMM, MASK, OK, UT, Unsupported, h

RUNTIME = Path(__file__).resolve().parents[2] / "runtime"
GENERIC = set(re.findall(r"^XFN\((\w+)\)", (RUNTIME / "sse.h").read_text(encoding="utf-8"), re.M))
SSE = {}
SHIFTS = {"PSLLW", "PSLLD", "PSLLQ", "PSRLW", "PSRLD", "PSRLQ", "PSRAW", "PSRAD"}
PACKS = {"PACKSSWB", "PACKUSWB", "PACKSSDW"}
HIGH_UNPACKS = {"PUNPCKHBW", "PUNPCKHWD", "PUNPCKHDQ"}
MMX_GENERIC = {
    "PAND", "PANDN", "POR", "PXOR",
    "PADDB", "PADDW", "PADDD", "PADDQ", "PSUBB", "PSUBW", "PSUBD", "PSUBQ",
    "PADDUSB", "PSUBUSB", "PADDUSW", "PSUBUSW", "PADDSB", "PSUBSB", "PADDSW", "PSUBSW",
    "PMULLW", "PMULHW", "PMULHUW", "PMULUDQ", "PMADDWD",
    "PAVGB", "PAVGW", "PMINUB", "PMAXUB", "PMINSW", "PMAXSW",
    "PCMPEQB", "PCMPEQW", "PCMPEQD", "PCMPGTB", "PCMPGTW", "PCMPGTD",
    "PSLLW", "PSLLD", "PSLLQ", "PSRLW", "PSRLD", "PSRLQ", "PSRAW", "PSRAD",
    "PSADBW", "PUNPCKLBW", "PUNPCKHBW", "PUNPCKLWD", "PUNPCKHWD", "PUNPCKLDQ", "PUNPCKHDQ",
    "PACKSSWB", "PACKUSWB", "PACKSSDW",
    "PABSB", "PABSW", "PABSD", "PSIGNB", "PSIGNW", "PSIGND", "PMADDUBSW", "PMULHRSW",
}


def sse(*names):
    def wrap(fn):
        for n in names:
            SSE[n] = fn
        return fn
    return wrap


def is_x(f, i):
    return f.ins.op_kind(i) == OK.REGISTER and f.reg(f.ins.op_register(i))[0] == "x"


def is_m(f, i):
    return f.ins.op_kind(i) == OK.REGISTER and f.reg(f.ins.op_register(i))[0] == "m"


def is_g(f, i):
    return f.ins.op_kind(i) == OK.REGISTER and f.reg(f.ins.op_register(i))[0] in ("g", "h")


def memsize(f):
    return I.MemorySizeInfo(f.ins.memory_size).size


def store_x(f, i, val, n):
    f.emit(f"XST{f.ms()}({f.addr()}, {val}, {n});")


def mmx_src(f, i):
    if f.ins.op_kind(i) == OK.MEMORY:
        return f"LD{f.ms()}64({f.addr()})"
    if is_m(f, i):
        return f"rt_mmx_read(c, {f.mmx(i)})"
    raise Unsupported("expected MMX register or 64-bit memory source")


@sse("MOVAPS", "MOVUPS", "MOVAPD", "MOVUPD", "MOVDQA", "MOVDQU", "LDDQU", "MOVNTPS", "MOVNTPD", "MOVNTDQ", "MOVNTDQA",
     "VMOVAPS", "VMOVUPS", "VMOVAPD", "VMOVUPD", "VMOVDQA", "VMOVDQU", "VLDDQU", "VMOVNTPS", "VMOVNTDQ")
def mov128(f, ins, m):
    if is_x(f, 0):
        f.emit(f"c->x[{f.xmm(0)}] = {f.xsrc(1, 16)};")
    else:
        store_x(f, 0, f"c->x[{f.xmm(1)}]", 16)


@sse("MOVSS", "VMOVSS")
def movss(f, ins, m):
    _movs(f, ins, 4)


def _movs(f, ins, n):
    if ins.op_count == 3:
        d, a, b = f.xmm(0), f.xmm(1), f.xmm(2)
        f.emit(f"{{ XMM t_ = c->x[{a}]; memcpy(&t_, &c->x[{b}], {n}); c->x[{d}] = t_; }}")
    elif is_x(f, 0) and is_x(f, 1):
        f.emit(f"memcpy(&c->x[{f.xmm(0)}], &c->x[{f.xmm(1)}], {n});")
    elif is_x(f, 0):
        f.emit(f"c->x[{f.xmm(0)}] = XLD{f.ms()}({f.addr()}, {n});")
    else:
        store_x(f, 0, f"c->x[{f.xmm(1)}]", n)


@sse("MOVSD", "VMOVSD")
def movsd(f, ins, m):
    _movs(f, ins, 8)


@sse("MOVD", "MOVQ", "VMOVD", "VMOVQ")
def movdq(f, ins, m):
    n = 4 if m.endswith("MOVD") else 8
    d_m, d_x = is_m(f, 0), is_x(f, 0)
    s_m, s_x = is_m(f, 1), is_x(f, 1)
    s_g = ins.op_kind(1) == OK.REGISTER and not s_m and not s_x
    d_mem, s_mem = ins.op_kind(0) == OK.MEMORY, ins.op_kind(1) == OK.MEMORY

    if d_m:
        if s_x or (n == 8 and s_g) or (n == 4 and s_m) or (not s_mem and not s_g and not s_m):
            raise Unsupported("invalid MOVD/Q source for an MMX destination")
        d = f.mmx(0)
        if s_mem:
            v = f"LD{f.ms()}{n * 8}({f.addr()})"
        elif s_m:
            v = f"rt_mmx_read(c, {f.mmx(1)})"
        else:
            v = f.rd(1, n)
        f.emit(f"rt_mmx_write(c, {d}, ((uint64_t)({v})) & {MASK[n]});")
        return

    if d_x:
        if s_m or (n == 4 and s_x) or (not s_x and not s_mem and not s_g):
            raise Unsupported("invalid MOVD/Q source for an XMM destination")
        d = f.xmm(0)
        if s_x:
            f.emit(f"{{ XMM t_ = {{0}}; t_.q[0] = c->x[{f.xmm(1)}].q[0]; c->x[{d}] = t_; }}")
        else:
            v = f"LD{f.ms()}{n * 8}({f.addr()})" if s_mem else f.rd(1, n)
            f.emit(f"{{ XMM t_ = {{0}}; t_.q[0] = ((uint64_t)({v})) & {MASK[n]}; c->x[{d}] = t_; }}")
        return

    if s_m:
        if not d_mem and n != 4:
            raise Unsupported("MMX-to-GPR uses MOVD; MOVQ writes only an r/m64 destination")
        value = f"rt_mmx_read(c, {f.mmx(1)})"
        v = f"(uint32_t)({value})" if n == 4 else value
    elif s_x:
        x = f.xmm(1)
        v = f"(uint32_t)c->x[{x}].q[0]" if n == 4 else f"c->x[{x}].q[0]"
    else:
        raise Unsupported("MOVD/Q store source must be MMX or XMM")
    if d_mem:
        f.emit(f"ST{f.ms()}{n * 8}({f.addr()}, {v});")
    else:
        f.wr(0, v)

@sse("MOVNTQ")
def movntq(f, ins, m):
    if not is_m(f, 1) or ins.op_kind(0) != OK.MEMORY:
        raise Unsupported("MOVNTQ requires a memory destination and an MMX source")
    f.emit(f"ST{f.ms()}64({f.addr()}, rt_mmx_read(c, {f.mmx(1)}));")


@sse("MOVQ2DQ")
def movq2dq(f, ins, m):
    f.emit(f"{{ XMM t_ = {{0}}; t_.q[0] = rt_mmx_read(c, {f.mmx(1)}); c->x[{f.xmm(0)}] = t_; }}")


@sse("MOVDQ2Q")
def movdq2q(f, ins, m):
    f.emit(f"rt_mmx_write(c, {f.mmx(0)}, c->x[{f.xmm(1)}].q[0]);")


@sse("MASKMOVQ", "MASKMOVDQU")
def maskmov(f, ins, m):
    # MASKMOV has two explicit data operands and an implicit [EDI/RDI] destination.
    if ins.op_count != 2:
        raise Unsupported("MASKMOV expects two explicit register operands")
    if ins.memory_base == I.Register.EDI:
        base, wrap = "(uint32_t)R(7)", "0xFFFFFFFFull"
    elif ins.memory_base == I.Register.RDI:
        base, wrap = "R(7)", "~0ull"
    else:
        base, wrap = ("(uint32_t)R(7)", "0xFFFFFFFFull") if f.p.bits == 32 else ("R(7)", "~0ull")
    if ins.memory_segment == I.Register.GS:
        segbase = "c->gsbase"
    elif ins.memory_segment == I.Register.FS:
        raise Unsupported("MASKMOV with FS override is not supported by the runtime CPU model")
    else:
        segbase = "0ull"
    if m == "MASKMOVQ":
        src, maskreg = f.mmx(0), f.mmx(1)
        f.emit(f"{{ uint64_t src_ = rt_mmx_read(c, {src}); uint64_t mask_ = rt_mmx_read(c, {maskreg}); uint64_t seg_ = (uint64_t)({segbase}); uint64_t off_ = (uint64_t)({base}); for (unsigned i_ = 0; i_ < 8; ++i_) if (mask_ & (0x80ull << (i_ * 8))) ST8(seg_ + ((off_ + i_) & {wrap}), (uint8_t)(src_ >> (i_ * 8))); }}")
    else:
        src, maskreg = f.xmm(0), f.xmm(1)
        f.emit(f"{{ XMM src_ = c->x[{src}], mask_ = c->x[{maskreg}]; uint64_t seg_ = (uint64_t)({segbase}); uint64_t off_ = (uint64_t)({base}); for (unsigned i_ = 0; i_ < 16; ++i_) if (mask_.b[i_] & 0x80u) ST8(seg_ + ((off_ + i_) & {wrap}), src_.b[i_]); }}")


@sse("PSHUFW")
def pshufw(f, ins, m):
    d, src, imm = f.mmx(0), mmx_src(f, 1), ins.immediate(2) & 0xFF
    f.emit(f"{{ uint64_t src_ = {src}; uint64_t out_ = 0; unsigned imm_ = {imm}; for (unsigned i_ = 0; i_ < 4; ++i_) out_ |= ((src_ >> (16u * ((imm_ >> (2u * i_)) & 3u))) & 0xFFFFull) << (16u * i_); rt_mmx_write(c, {d}, out_); }}")


@sse("PSHUFB")
def pshufb(f, ins, m):
    if not is_m(f, 0):
        return generic(f, ins, m)
    d, controls = f.mmx(0), mmx_src(f, 1)
    f.emit(f"{{ uint64_t old_ = rt_mmx_read(c, {d}); uint64_t ctl_ = {controls}; uint64_t out_ = 0; for (unsigned i_ = 0; i_ < 8; ++i_) {{ unsigned c_ = (unsigned)(ctl_ >> (i_ * 8)) & 0xFFu; unsigned ix_ = c_ & 7u; uint64_t b_ = (c_ & 0x80u) ? 0 : ((old_ >> (ix_ * 8)) & 0xFFu); out_ |= b_ << (i_ * 8); }} rt_mmx_write(c, {d}, out_); }}")


@sse("PALIGNR")
def palignr(f, ins, m):
    if not is_m(f, 0):
        return generic(f, ins, m)
    d, src, imm = f.mmx(0), mmx_src(f, 1), ins.immediate(2) & 0xFF
    f.emit(f"{{ uint64_t dst_ = rt_mmx_read(c, {d}); uint64_t src_ = {src}; uint64_t out_ = 0; unsigned n_ = {imm}; for (unsigned i_ = 0; i_ < 8; ++i_) {{ unsigned j_ = n_ + i_; uint64_t b_ = j_ < 8 ? ((src_ >> (j_ * 8)) & 0xFFu) : j_ < 16 ? ((dst_ >> ((j_ - 8) * 8)) & 0xFFu) : 0; out_ |= b_ << (i_ * 8); }} rt_mmx_write(c, {d}, out_); }}")


@sse("PHADDSW", "PHSUBSW")
def horizontal_sat(f, ins, m):
    op = "-" if m == "PHSUBSW" else "+"
    if is_m(f, 0):
        d, src = f.mmx(0), mmx_src(f, 1)
        f.emit(f"{{ uint64_t a_ = rt_mmx_read(c, {d}); uint64_t b_ = {src}; uint64_t out_ = 0; for (unsigned j_ = 0; j_ < 2; ++j_) {{ int32_t x_ = (int16_t)(a_ >> (j_ * 32)); int32_t y_ = (int16_t)(a_ >> (j_ * 32 + 16)); int32_t z_ = x_ {op} y_; if (z_ > 32767) z_ = 32767; if (z_ < -32768) z_ = -32768; out_ |= (uint64_t)(uint16_t)z_ << (j_ * 16); x_ = (int16_t)(b_ >> (j_ * 32)); y_ = (int16_t)(b_ >> (j_ * 32 + 16)); z_ = x_ {op} y_; if (z_ > 32767) z_ = 32767; if (z_ < -32768) z_ = -32768; out_ |= (uint64_t)(uint16_t)z_ << ((j_ + 2) * 16); }} rt_mmx_write(c, {d}, out_); }}")
    else:
        d, src = f.xmm(0), f.xsrc(1, 16)
        f.emit(f"{{ XMM a_ = c->x[{d}]; XMM b_ = {src}; XMM out_ = {{0}}; for (unsigned j_ = 0; j_ < 4; ++j_) {{ int32_t x_ = a_.sw[j_ * 2]; int32_t y_ = a_.sw[j_ * 2 + 1]; int32_t z_ = x_ {op} y_; if (z_ > 32767) z_ = 32767; if (z_ < -32768) z_ = -32768; out_.w[j_] = (uint16_t)z_; x_ = b_.sw[j_ * 2]; y_ = b_.sw[j_ * 2 + 1]; z_ = x_ {op} y_; if (z_ > 32767) z_ = 32767; if (z_ < -32768) z_ = -32768; out_.w[j_ + 4] = (uint16_t)z_; }} c->x[{d}] = out_; }}")


@sse("PHADDW", "PHADDD", "PHSUBW", "PHSUBD")
def horizontal(f, ins, m):
    if not is_m(f, 0):
        return generic(f, ins, m)
    d, src = f.mmx(0), mmx_src(f, 1)
    sub = m.startswith("PHSUB")
    op = "-" if sub else "+"
    if m.endswith("W"):
        f.emit(f"{{ uint64_t a_ = rt_mmx_read(c, {d}); uint64_t b_ = {src}; uint64_t out_ = 0; for (unsigned j_ = 0; j_ < 2; ++j_) {{ int32_t x_ = (int16_t)(a_ >> (j_ * 32)); int32_t y_ = (int16_t)(a_ >> (j_ * 32 + 16)); int32_t z_ = x_ {op} y_; out_ |= (uint64_t)(uint16_t)z_ << (j_ * 16); x_ = (int16_t)(b_ >> (j_ * 32)); y_ = (int16_t)(b_ >> (j_ * 32 + 16)); z_ = x_ {op} y_; out_ |= (uint64_t)(uint16_t)z_ << ((j_ + 2) * 16); }} rt_mmx_write(c, {d}, out_); }}")
    else:
        f.emit(f"{{ uint64_t a_ = rt_mmx_read(c, {d}); uint64_t b_ = {src}; uint32_t x_ = (uint32_t)a_; uint32_t y_ = (uint32_t)(a_ >> 32); uint32_t u_ = (uint32_t)b_; uint32_t v_ = (uint32_t)(b_ >> 32); uint64_t out_ = (uint64_t)(uint32_t)(x_ {op} y_) | ((uint64_t)(uint32_t)(u_ {op} v_) << 32); rt_mmx_write(c, {d}, out_); }}")


@sse("MOVLPS", "MOVLPD", "MOVHPS", "MOVHPD")
def movlh(f, ins, m):
    lane = 1 if "H" in m[3] else 0
    if is_x(f, 0):
        f.emit(f"c->x[{f.xmm(0)}].q[{lane}] = LD64({f.addr()});")
    else:
        f.emit(f"ST64({f.addr()}, c->x[{f.xmm(1)}].q[{lane}]);")


@sse("MOVHLPS")
def movhlps(f, ins, m):
    f.emit(f"c->x[{f.xmm(0)}].q[0] = c->x[{f.xmm(1)}].q[1];")


@sse("MOVLHPS")
def movlhps(f, ins, m):
    f.emit(f"c->x[{f.xmm(0)}].q[1] = c->x[{f.xmm(1)}].q[0];")


@sse("MOVMSKPS", "MOVMSKPD", "PMOVMSKB", "VMOVMSKPS", "VMOVMSKPD", "VPMOVMSKB")
def movmsk(f, ins, m):
    if m == "PMOVMSKB" and is_m(f, 1):
        f.emit("{ XMM mm_ = {0};")
        f.emit(f"mm_.q[0] = rt_mmx_read(c, {f.mmx(1)});")
        f.wr(0, "(uint32_t)(x_PMOVMSKB(mm_) & 0xFFull)")
        f.emit("}")
    else:
        f.wr(0, f"x_{m.lstrip('V')}(c->x[{f.xmm(1)}])")


@sse("CVTSI2SS", "CVTSI2SD", "VCVTSI2SS", "VCVTSI2SD")
def cvtsi2(f, ins, m):
    src = 1 if ins.op_count == 2 else 2
    n = f.size(src)
    v = f"(int64_t)(int{n * 8}_t){f.rd(src)}"
    d = f.xmm(0)
    if ins.op_count == 3:
        f.emit(f"c->x[{d}] = c->x[{f.xmm(1)}];")
    if m.endswith("SS"):
        f.emit(f"c->x[{d}].f[0] = (float)({v});")
    else:
        f.emit(f"c->x[{d}].g[0] = (double)({v});")


@sse("CVTTSS2SI", "CVTTSD2SI", "CVTSS2SI", "CVTSD2SI", "VCVTTSS2SI", "VCVTTSD2SI", "VCVTSS2SI", "VCVTSD2SI")
def cvt2si(f, ins, m):
    n = f.size(0)
    sd = "SD2" in m
    src = f.xsrc(1, 8 if sd else 4)
    lane = f"({src}).g[0]" if sd else f"({src}).f[0]"
    fn = "CVTT" if "CVTT" in m else "CVTR"
    f.wr(0, f"{fn}{n * 8}((double){lane})")


@sse("UCOMISS", "COMISS", "VUCOMISS", "VCOMISS")
def ucomiss(f, ins, m):
    f.emit(f"rt_ucomi(&F, c->x[{f.xmm(0)}].f[0], ({f.xsrc(1, 4)}).f[0]);")


@sse("UCOMISD", "COMISD", "VUCOMISD", "VCOMISD")
def ucomisd(f, ins, m):
    f.emit(f"rt_ucomi(&F, c->x[{f.xmm(0)}].g[0], ({f.xsrc(1, 8)}).g[0]);")


@sse("PEXTRB", "PEXTRW", "PEXTRD", "PEXTRQ", "EXTRACTPS", "VPEXTRB", "VPEXTRW", "VPEXTRD", "VPEXTRQ", "VEXTRACTPS")
def pextr(f, ins, m):
    n = {"B": 1, "W": 2, "D": 4, "Q": 8, "S": 4}[m[-1]]
    imm = ins.immediate(2)
    if m == "PEXTRW" and is_m(f, 1):
        f.wr(0, f"(uint32_t)((rt_mmx_read(c, {f.mmx(1)}) >> (16u * ({imm}u & 3u))) & 0xFFFFu)")
        return
    lanes = 16 // n
    v = f"XLANE{n * 8}(c->x[{f.xmm(1)}], {imm % lanes})"
    if ins.op_kind(0) == OK.MEMORY:
        f.emit(f"ST{f.ms()}{n * 8}({f.addr()}, {v});")
    else:
        f.wr(0, v)


@sse("PINSRB", "PINSRW", "PINSRD", "PINSRQ")
def pinsr(f, ins, m):
    n = {"B": 1, "W": 2, "D": 4, "Q": 8}[m[-1]]
    imm = ins.immediate(2)
    if m == "PINSRW" and is_m(f, 0):
        d = f.mmx(0)
        v = f"LD{f.ms()}16({f.addr()})" if ins.op_kind(1) == OK.MEMORY else f.rd(1, 2)
        shift = (imm & 3) * 16
        f.emit(f"{{ uint64_t old_ = rt_mmx_read(c, {d}); uint64_t v_ = (old_ & ~(0xFFFFull << {shift})) | ((((uint64_t)({v})) & 0xFFFFull) << {shift}); rt_mmx_write(c, {d}, v_); }}")
        return
    lane = imm % (16 // n)
    v = f"LD{f.ms()}{n * 8}({f.addr()})" if ins.op_kind(1) == OK.MEMORY else f.rd(1)
    f.emit(f"XSETLANE{n * 8}(c->x[{f.xmm(0)}], {lane}, {v});")


@sse("PTEST", "VPTEST")
def ptest(f, ins, m):
    f.emit(f"rt_ptest(&F, c->x[{f.xmm(0)}], {f.xsrc(1, 16)});")


@sse("PCMPESTRI", "PCMPISTRI", "PCMPESTRM", "PCMPISTRM", "PCMPESTRI64", "PCMPISTRI64", "PCMPESTRM64", "PCMPISTRM64", "VPCMPESTRI64", "VPCMPESTRM64", "VPCMPESTRI", "VPCMPISTRI", "VPCMPESTRM", "VPCMPISTRM")
def pcmpstr(f, ins, m):
    expl = int("ESTR" in m)
    mask = int(m.endswith("M"))
    w = ins.op_code().operand_size == 64
    la, lb = ("R(0)", "R(2)") if w else ("(int64_t)(int32_t)R(0)", "(int64_t)(int32_t)R(2)")
    call = f"rt_pcmpstr(&F, &c->x[0], c->x[{f.xmm(0)}], {f.xsrc(1, 16)}, {ins.immediate(2) & 0xFF}, {la}, {lb}, {expl}, {mask})"
    if mask:
        f.emit(f"{call};")
    else:
        f.emit(f"R(1) = {call};")


@sse("CRC32")
def crc32(f, ins, m):
    n = f.size(1)
    f.wr(0, f"rt_crc32({f.rd(0)}, {f.rd(1)}, {n})")


@sse("LDMXCSR", "VLDMXCSR")
def ldmxcsr(f, ins, m):
    f.emit(f"c->mxcsr = (uint32_t)LD32({f.addr()});")


@sse("STMXCSR", "VSTMXCSR")
def stmxcsr(f, ins, m):
    f.emit(f"ST32({f.addr()}, c->mxcsr);")


@sse("MOVNTI")
def movnti(f, ins, m):
    f.wr(0, f.rd(1))


@sse("BLENDVPS", "BLENDVPD", "PBLENDVB")
def blendv(f, ins, m):
    src = f"XLD{f.ms()}({f.addr()}, 16)" if ins.op_kind(1) == OK.MEMORY else f"c->x[{f.xmm(1)}]"
    f.emit(f"x_{m}(&c->x[{f.xmm(0)}], {src}, c->x[0]);")


@sse("VZEROUPPER", "VZEROALL", "EMMS")
def vzu(f, ins, m):
    if m == "EMMS":
        f.emit("rt_mmx_emms(c);")


def generic_mmx(f, ins, name):
    if name not in MMX_GENERIC or name not in GENERIC:
        raise Unsupported("unsupported MMX helper")
    d = f.mmx(0)
    last = ins.op_count - 1
    imm = ins.op_kind(last) in IMM
    nops = ins.op_count - (1 if imm else 0)
    if imm and name in SHIFTS and nops == 1:
        value = ins.immediate(last) & 0xFF
        f.emit(f"{{ XMM mm_d_ = {{0}}; mm_d_.q[0] = rt_mmx_read(c, {d}); x_{name}(&mm_d_, immx({value})); rt_mmx_write(c, {d}, mm_d_.q[0]); }}")
        return
    if imm or nops != 2:
        raise Unsupported("unsupported MMX operand form")
    src = mmx_src(f, 1)
    prep = ""
    if name in HIGH_UNPACKS:
        prep = "mm_d_.q[1] = mm_d_.q[0] >> 32; mm_d_.q[0] = 0; mm_s_.q[1] = mm_s_.q[0] >> 32; mm_s_.q[0] = 0;"
    result = "((mm_d_.q[0] & 0xFFFFFFFFull) | ((mm_d_.q[1] & 0xFFFFFFFFull) << 32))" if name in PACKS else "mm_d_.q[0]"
    f.emit(f"{{ XMM mm_d_ = {{0}}, mm_s_ = {{0}}; mm_d_.q[0] = rt_mmx_read(c, {d}); mm_s_.q[0] = {src}; {prep} x_{name}(&mm_d_, mm_s_); rt_mmx_write(c, {d}, {result}); }}")


def generic(f, ins, m):
    name = m[1:] if m.startswith("V") and m[1:] in GENERIC else m
    if is_m(f, 0):
        return generic_mmx(f, ins, name)
    if name not in GENERIC:
        raise Unsupported("no helper")
    if not is_x(f, 0):
        raise Unsupported("non-xmm dst")
    imm = ins.op_kind(ins.op_count - 1) in IMM
    nops = ins.op_count - (1 if imm else 0)
    immarg = f", {ins.immediate(ins.op_count - 1) & 0xFF}" if imm else ""
    src_i = nops - 1
    if ins.op_kind(src_i) == OK.MEMORY:
        src = f"XLD{f.ms()}({f.addr()}, {memsize(f)})"
    elif ins.op_kind(src_i) == OK.REGISTER and is_x(f, src_i):
        src = f"c->x[{f.xmm(src_i)}]"
    elif ins.op_kind(src_i) in IMM or nops == 1:
        src = "c->x[0]"
    else:
        raise Unsupported("src")
    d = f.xmm(0)
    if imm and name in SHIFTS:
        srcx = f"c->x[{f.xmm(1)}]" if nops == 2 else f"c->x[{d}]"
        f.emit(f"{{ XMM t_ = {srcx}; x_{name}(&t_, immx({ins.immediate(ins.op_count - 1) & 0xFF})); c->x[{d}] = t_; }}")
        return
    if name in ("PSLLDQ", "PSRLDQ"):
        srcx = f"c->x[{f.xmm(1)}]" if nops == 2 else f"c->x[{d}]"
        f.emit(f"x_{name}(&c->x[{d}], {srcx}{immarg});")
        return
    if m.startswith("V") and nops == 3:
        f.emit(f"{{ XMM t_ = c->x[{f.xmm(1)}]; x_{name}(&t_, {src}{immarg}); c->x[{d}] = t_; }}")
    elif m.startswith("V") and nops == 4:
        f.emit(f"{{ XMM t_ = c->x[{f.xmm(1)}]; XMM s_ = {src}; x_{name}(&t_, s_, c->x[{f.xmm(3)}]); c->x[{d}] = t_; }}")
    else:
        if nops == 1:
            f.emit(f"x_{name}(&c->x[{d}], c->x[{d}]{immarg});")
        else:
            f.emit(f"x_{name}(&c->x[{d}], {src}{immarg});")


class _Fallback(dict):
    def get(self, k, default=None):
        v = super().get(k)
        if v is not None:
            return v
        base = k[1:] if k.startswith("V") else k
        if base in GENERIC or k in GENERIC:
            return generic
        return default


SSE = _Fallback(SSE)
