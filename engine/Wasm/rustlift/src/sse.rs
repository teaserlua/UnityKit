// SSE/MMX instructions: the Rust form of sse.py (explicit forms, then sse.h's XFN helpers for the rest).
// MMX registers alias the physical x87 register stack; rt_mmx_read/write access that shared state.
use iced_x86::{OpKind, Register};

use crate::func::{is_imm, mask, Func, Unsup, R};

pub type Handler = fn(&mut Func, &str) -> R<()>;

fn un<T>(s: &str) -> R<T> {
    Err(Unsup(s.into()))
}

fn is_x(f: &Func, i: u32) -> bool {
    f.ins.op_kind(i) == OpKind::Register && f.reg(f.ins.op_register(i)).map_or(false, |r| r.0 == 'x')
}

fn is_m(f: &Func, i: u32) -> bool {
    f.ins.op_kind(i) == OpKind::Register && f.reg(f.ins.op_register(i)).map_or(false, |r| r.0 == 'm')
}

fn store_x(f: &mut Func, val: &str, n: u32) -> R<()> {
    let a = f.addr()?;
    f.emit(format!("XST{}({a}, {val}, {n});", f.ms()));
    Ok(())
}

fn mmx_src(f: &Func, i: u32) -> R<String> {
    match f.ins.op_kind(i) {
        OpKind::Memory => Ok(format!("LD{}64({})", f.ms(), f.addr()?)),
        OpKind::Register if is_m(f, i) => Ok(format!("rt_mmx_read(c, {})", f.mmx(i)?)),
        _ => un("expected MMX register or 64-bit memory source"),
    }
}

const SHIFTS: [&str; 8] = ["PSLLW", "PSLLD", "PSLLQ", "PSRLW", "PSRLD", "PSRLQ", "PSRAW", "PSRAD"];
const PACKS: [&str; 3] = ["PACKSSWB", "PACKUSWB", "PACKSSDW"];
const HIGH_UNPACKS: [&str; 3] = ["PUNPCKHBW", "PUNPCKHWD", "PUNPCKHDQ"];
const MMX_GENERIC: &[&str] = &[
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
];

pub fn lookup(f: &Func, m: &str) -> Option<Handler> {
    let e: Option<Handler> = match m {
        "MOVAPS" | "MOVUPS" | "MOVAPD" | "MOVUPD" | "MOVDQA" | "MOVDQU" | "LDDQU" | "MOVNTPS" | "MOVNTPD" | "MOVNTDQ" | "MOVNTDQA"
        | "VMOVAPS" | "VMOVUPS" | "VMOVAPD" | "VMOVUPD" | "VMOVDQA" | "VMOVDQU" | "VLDDQU" | "VMOVNTPS" | "VMOVNTDQ" => Some(mov128),
        "MOVSS" | "VMOVSS" => Some(movss),
        "MOVSD" | "VMOVSD" => Some(movsd),
        "MOVD" | "MOVQ" | "VMOVD" | "VMOVQ" => Some(movdq),
        "MOVNTQ" => Some(movntq),
        "MOVQ2DQ" => Some(movq2dq),
        "MOVDQ2Q" => Some(movdq2q),
        "MASKMOVQ" | "MASKMOVDQU" => Some(maskmov),
        "PSHUFW" => Some(pshufw),
        "PSHUFB" => Some(pshufb),
        "PALIGNR" => Some(palignr),
        "PHADDW" | "PHADDD" | "PHSUBW" | "PHSUBD" => Some(horizontal),
        "PHADDSW" | "PHSUBSW" => Some(horizontal_sat),
        "MOVLPS" | "MOVLPD" | "MOVHPS" | "MOVHPD" => Some(movlh),
        "MOVHLPS" => Some(movhlps),
        "MOVLHPS" => Some(movlhps),
        "MOVMSKPS" | "MOVMSKPD" | "PMOVMSKB" | "VMOVMSKPS" | "VMOVMSKPD" | "VPMOVMSKB" => Some(movmsk),
        "CVTSI2SS" | "CVTSI2SD" | "VCVTSI2SS" | "VCVTSI2SD" => Some(cvtsi2),
        "CVTTSS2SI" | "CVTTSD2SI" | "CVTSS2SI" | "CVTSD2SI" | "VCVTTSS2SI" | "VCVTTSD2SI" | "VCVTSS2SI" | "VCVTSD2SI" => Some(cvt2si),
        "UCOMISS" | "COMISS" | "VUCOMISS" | "VCOMISS" => Some(ucomiss),
        "UCOMISD" | "COMISD" | "VUCOMISD" | "VCOMISD" => Some(ucomisd),
        "PEXTRB" | "PEXTRW" | "PEXTRD" | "PEXTRQ" | "EXTRACTPS" | "VPEXTRB" | "VPEXTRW" | "VPEXTRD" | "VPEXTRQ" | "VEXTRACTPS" => Some(pextr),
        "PINSRB" | "PINSRW" | "PINSRD" | "PINSRQ" => Some(pinsr),
        "PTEST" | "VPTEST" => Some(ptest),
        "PCMPESTRI" | "PCMPISTRI" | "PCMPESTRM" | "PCMPISTRM" | "PCMPESTRI64" | "PCMPISTRI64" | "PCMPESTRM64" | "PCMPISTRM64"
        | "VPCMPESTRI64" | "VPCMPESTRM64" | "VPCMPESTRI" | "VPCMPISTRI" | "VPCMPESTRM" | "VPCMPISTRM" => Some(pcmpstr),
        "CRC32" => Some(crc32),
        "LDMXCSR" | "VLDMXCSR" => Some(ldmxcsr),
        "STMXCSR" | "VSTMXCSR" => Some(stmxcsr),
        "MOVNTI" => Some(movnti),
        "BLENDVPS" | "BLENDVPD" | "PBLENDVB" => Some(blendv),
        "VZEROUPPER" | "VZEROALL" | "EMMS" => Some(vzu),
        _ => None,
    };
    if e.is_some() {
        return e;
    }
    let base = m.strip_prefix('V').unwrap_or(m);
    if f.c.generic.contains(base) || f.c.generic.contains(m) {
        return Some(generic);
    }
    None
}

fn mov128(f: &mut Func, _m: &str) -> R<()> {
    if is_x(f, 0) {
        let d = f.xmm(0)?;
        let s = f.xsrc(1, Some(16))?;
        f.emit(format!("c->x[{d}] = {s};"));
    } else {
        let s = format!("c->x[{}]", f.xmm(1)?);
        store_x(f, &s, 16)?;
    }
    Ok(())
}

fn movs(f: &mut Func, n: u32) -> R<()> {
    if f.ins.op_count() == 3 {
        let (d, a, b) = (f.xmm(0)?, f.xmm(1)?, f.xmm(2)?);
        f.emit(format!("{{ XMM t_ = c->x[{a}]; memcpy(&t_, &c->x[{b}], {n}); c->x[{d}] = t_; }}"));
    } else if is_x(f, 0) && is_x(f, 1) {
        let (d, s) = (f.xmm(0)?, f.xmm(1)?);
        f.emit(format!("memcpy(&c->x[{d}], &c->x[{s}], {n});"));
    } else if is_x(f, 0) {
        let d = f.xmm(0)?;
        let a = f.addr()?;
        f.emit(format!("c->x[{d}] = XLD{}({a}, {n});", f.ms()));
    } else {
        let s = format!("c->x[{}]", f.xmm(1)?);
        store_x(f, &s, n)?;
    }
    Ok(())
}

fn movss(f: &mut Func, _m: &str) -> R<()> { movs(f, 4) }
pub fn movsd(f: &mut Func, _m: &str) -> R<()> { movs(f, 8) }

// MOVD/MOVQ have several distinct operand classes: MMX, XMM, GPR and memory.
// Do not infer the source register class from the destination class.
fn movdq(f: &mut Func, m: &str) -> R<()> {
    let n = if m.ends_with("MOVD") { 4 } else { 8 };
    let d_m = is_m(f, 0);
    let d_x = is_x(f, 0);
    let s_m = is_m(f, 1);
    let s_x = is_x(f, 1);
    let s_g = f.ins.op_kind(1) == OpKind::Register && !s_m && !s_x;
    let d_mem = f.ins.op_kind(0) == OpKind::Memory;
    let s_mem = f.ins.op_kind(1) == OpKind::Memory;

    if d_m {
        // MOVD mm, r/m32; MOVQ mm, mm/m64. There is no MMX<->XMM MOVD/Q form.
        if s_x || (n == 8 && s_g) || (n == 4 && s_m) || (!s_mem && !s_g && !s_m) {
            return un("invalid MOVD/Q source for an MMX destination");
        }
        let d = f.mmx(0)?;
        let v = if s_mem {
            format!("LD{}{}({})", f.ms(), n * 8, f.addr()?)
        } else if s_m {
            format!("rt_mmx_read(c, {})", f.mmx(1)?)
        } else {
            f.rd(1, Some(n))?
        };
        f.emit(format!("rt_mmx_write(c, {d}, ((uint64_t)({v})) & {});", mask(n)));
        return Ok(());
    }

    if d_x {
        // MOVD xmm, r/m32; MOVQ xmm, r/m64 or xmm/m64. XMM/MMX transfers
        // have their own MOVQ2DQ and MOVDQ2Q opcodes.
        if s_m || (n == 4 && s_x) || (!s_x && !s_mem && !s_g) {
            return un("invalid MOVD/Q source for an XMM destination");
        }
        let d = f.xmm(0)?;
        if s_x {
            let s = f.xmm(1)?;
            f.emit(format!("{{ XMM t_ = {{0}}; t_.q[0] = c->x[{s}].q[0]; c->x[{d}] = t_; }}"));
        } else {
            let v = if s_mem {
                format!("LD{}{}({})", f.ms(), n * 8, f.addr()?)
            } else {
                f.rd(1, Some(n))?
            };
            f.emit(format!("{{ XMM t_ = {{0}}; t_.q[0] = ((uint64_t)({v})) & {}; c->x[{d}] = t_; }}", mask(n)));
        }
        return Ok(());
    }

    // MOVD r/m32, mm/xmm and MOVQ r/m64, xmm. MMX has no MOVQ-to-GPR form.
    let v = if s_m {
        if !d_mem && n != 4 { return un("MMX-to-GPR uses MOVD; MOVQ writes only an r/m64 destination"); }
        let value = format!("rt_mmx_read(c, {})", f.mmx(1)?);
        if n == 4 { format!("(uint32_t)({value})") } else { value }
    } else if s_x {
        let x = f.xmm(1)?;
        if n == 4 { format!("(uint32_t)c->x[{x}].q[0]") }
        else { format!("c->x[{x}].q[0]") }
    } else {
        return un("MOVD/Q store source must be MMX or XMM");
    };
    if d_mem {
        f.emit(format!("ST{}{}({}, {v});", f.ms(), n * 8, f.addr()?));
    } else {
        f.wr(0, &v)?;
    }
    Ok(())
}
fn movntq(f: &mut Func, _m: &str) -> R<()> {
    if !is_m(f, 1) || f.ins.op_kind(0) != OpKind::Memory {
        return un("MOVNTQ requires a memory destination and an MMX source");
    }
    let s = f.mmx(1)?;
    f.emit(format!("ST{}64({}, rt_mmx_read(c, {s}));", f.ms(), f.addr()?));
    Ok(())
}

fn movq2dq(f: &mut Func, _m: &str) -> R<()> {
    let d = f.xmm(0)?;
    let s = f.mmx(1)?;
    f.emit(format!("{{ XMM t_ = {{0}}; t_.q[0] = rt_mmx_read(c, {s}); c->x[{d}] = t_; }}"));
    Ok(())
}

fn movdq2q(f: &mut Func, _m: &str) -> R<()> {
    let d = f.mmx(0)?;
    let s = f.xmm(1)?;
    f.emit(format!("rt_mmx_write(c, {d}, c->x[{s}].q[0]);"));
    Ok(())
}

fn maskmov(f: &mut Func, m: &str) -> R<()> {
    // MASKMOV has two explicit data operands and an implicit [EDI/RDI] destination.
    // The implicit address is exposed as memory_base, not as an ordinary OpKind operand.
    if f.ins.op_count() != 2 {
        return un("MASKMOV expects two explicit register operands");
    }
    let (base, wrap) = match f.ins.memory_base() {
        Register::EDI => ("(uint32_t)R(7)", "0xFFFFFFFFull"),
        Register::RDI => ("R(7)", "~0ull"),
        _ if f.bits() == 32 => ("(uint32_t)R(7)", "0xFFFFFFFFull"),
        _ => ("R(7)", "~0ull"),
    };
    let segbase = match f.ins.memory_segment() {
        Register::GS => "c->gsbase",
        Register::FS => return un("MASKMOV with FS override is not supported by the runtime CPU model"),
        _ => "0ull", // flat DS/ES/SS in Unity's guest address space
    };
    if m == "MASKMOVQ" {
        let src = f.mmx(0)?;
        let maskreg = f.mmx(1)?;
        f.emit(format!("{{ uint64_t src_ = rt_mmx_read(c, {src}); uint64_t mask_ = rt_mmx_read(c, {maskreg}); uint64_t seg_ = (uint64_t)({segbase}); uint64_t off_ = (uint64_t)({base}); for (unsigned i_ = 0; i_ < 8; ++i_) if (mask_ & (0x80ull << (i_ * 8))) ST8(seg_ + ((off_ + i_) & {wrap}), (uint8_t)(src_ >> (i_ * 8))); }}"));
    } else {
        let src = f.xmm(0)?;
        let maskreg = f.xmm(1)?;
        f.emit(format!("{{ XMM src_ = c->x[{src}], mask_ = c->x[{maskreg}]; uint64_t seg_ = (uint64_t)({segbase}); uint64_t off_ = (uint64_t)({base}); for (unsigned i_ = 0; i_ < 16; ++i_) if (mask_.b[i_] & 0x80u) ST8(seg_ + ((off_ + i_) & {wrap}), src_.b[i_]); }}"));
    }
    Ok(())
}

fn pshufw(f: &mut Func, _m: &str) -> R<()> {
    let d = f.mmx(0)?;
    let src = mmx_src(f, 1)?;
    let imm = f.ins.immediate(2) & 0xFF;
    f.emit(format!("{{ uint64_t src_ = {src}; uint64_t out_ = 0; unsigned imm_ = {imm}; for (unsigned i_ = 0; i_ < 4; ++i_) out_ |= ((src_ >> (16u * ((imm_ >> (2u * i_)) & 3u))) & 0xFFFFull) << (16u * i_); rt_mmx_write(c, {d}, out_); }}"));
    Ok(())
}

fn pshufb(f: &mut Func, m: &str) -> R<()> {
    if !is_m(f, 0) {
        return generic(f, m);
    }
    let d = f.mmx(0)?;
    let controls = mmx_src(f, 1)?;
    f.emit(format!("{{ uint64_t old_ = rt_mmx_read(c, {d}); uint64_t ctl_ = {controls}; uint64_t out_ = 0; for (unsigned i_ = 0; i_ < 8; ++i_) {{ unsigned c_ = (unsigned)(ctl_ >> (i_ * 8)) & 0xFFu; unsigned ix_ = c_ & 7u; uint64_t b_ = (c_ & 0x80u) ? 0 : ((old_ >> (ix_ * 8)) & 0xFFu); out_ |= b_ << (i_ * 8); }} rt_mmx_write(c, {d}, out_); }}"));
    Ok(())
}

fn palignr(f: &mut Func, m: &str) -> R<()> {
    if !is_m(f, 0) {
        return generic(f, m);
    }
    let d = f.mmx(0)?;
    let src = mmx_src(f, 1)?;
    let imm = f.ins.immediate(2) & 0xFF;
    f.emit(format!("{{ uint64_t dst_ = rt_mmx_read(c, {d}); uint64_t src_ = {src}; uint64_t out_ = 0; unsigned n_ = {imm}; for (unsigned i_ = 0; i_ < 8; ++i_) {{ unsigned j_ = n_ + i_; uint64_t b_ = j_ < 8 ? ((src_ >> (j_ * 8)) & 0xFFu) : j_ < 16 ? ((dst_ >> ((j_ - 8) * 8)) & 0xFFu) : 0; out_ |= b_ << (i_ * 8); }} rt_mmx_write(c, {d}, out_); }}"));
    Ok(())
}

fn horizontal(f: &mut Func, m: &str) -> R<()> {
    if !is_m(f, 0) {
        return generic(f, m);
    }
    let d = f.mmx(0)?;
    let src = mmx_src(f, 1)?;
    let is_word = m.ends_with('W');
    let sub = m.starts_with("PHSUB");
    if is_word {
        let op = if sub { "-" } else { "+" };
        f.emit(format!("{{ uint64_t a_ = rt_mmx_read(c, {d}); uint64_t b_ = {src}; uint64_t out_ = 0; for (unsigned j_ = 0; j_ < 2; ++j_) {{ int32_t x_ = (int16_t)(a_ >> (j_ * 32)); int32_t y_ = (int16_t)(a_ >> (j_ * 32 + 16)); int32_t z_ = x_ {op} y_; out_ |= (uint64_t)(uint16_t)z_ << (j_ * 16); x_ = (int16_t)(b_ >> (j_ * 32)); y_ = (int16_t)(b_ >> (j_ * 32 + 16)); z_ = x_ {op} y_; out_ |= (uint64_t)(uint16_t)z_ << ((j_ + 2) * 16); }} rt_mmx_write(c, {d}, out_); }}"));
    } else {
        let op = if sub { "-" } else { "+" };
        f.emit(format!("{{ uint64_t a_ = rt_mmx_read(c, {d}); uint64_t b_ = {src}; uint32_t x_ = (uint32_t)a_; uint32_t y_ = (uint32_t)(a_ >> 32); uint32_t u_ = (uint32_t)b_; uint32_t v_ = (uint32_t)(b_ >> 32); uint64_t out_ = (uint64_t)(uint32_t)(x_ {op} y_) | ((uint64_t)(uint32_t)(u_ {op} v_) << 32); rt_mmx_write(c, {d}, out_); }}"));
    }
    Ok(())
}

fn horizontal_sat(f: &mut Func, m: &str) -> R<()> {
    let sub = m == "PHSUBSW";
    let op = if sub { "-" } else { "+" };
    if is_m(f, 0) {
        let d = f.mmx(0)?;
        let src = mmx_src(f, 1)?;
        f.emit(format!("{{ uint64_t a_ = rt_mmx_read(c, {d}); uint64_t b_ = {src}; uint64_t out_ = 0; for (unsigned j_ = 0; j_ < 2; ++j_) {{ int32_t x_ = (int16_t)(a_ >> (j_ * 32)); int32_t y_ = (int16_t)(a_ >> (j_ * 32 + 16)); int32_t z_ = x_ {op} y_; if (z_ > 32767) z_ = 32767; if (z_ < -32768) z_ = -32768; out_ |= (uint64_t)(uint16_t)z_ << (j_ * 16); x_ = (int16_t)(b_ >> (j_ * 32)); y_ = (int16_t)(b_ >> (j_ * 32 + 16)); z_ = x_ {op} y_; if (z_ > 32767) z_ = 32767; if (z_ < -32768) z_ = -32768; out_ |= (uint64_t)(uint16_t)z_ << ((j_ + 2) * 16); }} rt_mmx_write(c, {d}, out_); }}"));
    } else {
        let d = f.xmm(0)?;
        let src = f.xsrc(1, Some(16))?;
        f.emit(format!("{{ XMM a_ = c->x[{d}]; XMM b_ = {src}; XMM out_ = {{0}}; for (unsigned j_ = 0; j_ < 4; ++j_) {{ int32_t x_ = a_.sw[j_ * 2]; int32_t y_ = a_.sw[j_ * 2 + 1]; int32_t z_ = x_ {op} y_; if (z_ > 32767) z_ = 32767; if (z_ < -32768) z_ = -32768; out_.w[j_] = (uint16_t)z_; x_ = b_.sw[j_ * 2]; y_ = b_.sw[j_ * 2 + 1]; z_ = x_ {op} y_; if (z_ > 32767) z_ = 32767; if (z_ < -32768) z_ = -32768; out_.w[j_ + 4] = (uint16_t)z_; }} c->x[{d}] = out_; }}"));
    }
    Ok(())
}

fn movlh(f: &mut Func, m: &str) -> R<()> {
    let lane = if m.as_bytes()[3] == b'H' { 1 } else { 0 };
    if is_x(f, 0) {
        let d = f.xmm(0)?;
        let a = f.addr()?;
        f.emit(format!("c->x[{d}].q[{lane}] = LD64({a});"));
    } else {
        let a = f.addr()?;
        let s = f.xmm(1)?;
        f.emit(format!("ST64({a}, c->x[{s}].q[{lane}]);"));
    }
    Ok(())
}

fn movhlps(f: &mut Func, _m: &str) -> R<()> {
    let (d, s) = (f.xmm(0)?, f.xmm(1)?);
    f.emit(format!("c->x[{d}].q[0] = c->x[{s}].q[1];"));
    Ok(())
}

fn movlhps(f: &mut Func, _m: &str) -> R<()> {
    let (d, s) = (f.xmm(0)?, f.xmm(1)?);
    f.emit(format!("c->x[{d}].q[1] = c->x[{s}].q[0];"));
    Ok(())
}

fn movmsk(f: &mut Func, m: &str) -> R<()> {
    if m == "PMOVMSKB" && is_m(f, 1) {
        let s = f.mmx(1)?;
        f.emit("{ XMM mm_ = {0};");
        f.emit(format!("mm_.q[0] = rt_mmx_read(c, {s});"));
        f.wr(0, "(uint32_t)(x_PMOVMSKB(mm_) & 0xFFull)")?;
        f.emit("}");
    } else {
        let name = m.trim_start_matches('V');
        let v = format!("x_{name}(c->x[{}])", f.xmm(1)?);
        f.wr(0, &v)?;
    }
    Ok(())
}

fn cvtsi2(f: &mut Func, m: &str) -> R<()> {
    let src = if f.ins.op_count() == 2 { 1 } else { 2 };
    let n = f.size(src)?;
    let v = format!("(int64_t)(int{}_t){}", n * 8, f.rd(src, None)?);
    let d = f.xmm(0)?;
    if f.ins.op_count() == 3 {
        let s = f.xmm(1)?;
        f.emit(format!("c->x[{d}] = c->x[{s}];"));
    }
    if m.ends_with("SS") {
        f.emit(format!("c->x[{d}].f[0] = (float)({v});"));
    } else {
        f.emit(format!("c->x[{d}].g[0] = (double)({v});"));
    }
    Ok(())
}

fn cvt2si(f: &mut Func, m: &str) -> R<()> {
    let n = f.size(0)?;
    let sd = m.contains("SD2");
    let src = f.xsrc(1, Some(if sd { 8 } else { 4 }))?;
    let lane = if sd { format!("({src}).g[0]") } else { format!("({src}).f[0]") };
    let fname = if m.contains("CVTT") { "CVTT" } else { "CVTR" };
    f.wr(0, &format!("{fname}{}((double){lane})", n * 8))
}

fn ucomiss(f: &mut Func, _m: &str) -> R<()> {
    let d = f.xmm(0)?;
    let s = f.xsrc(1, Some(4))?;
    f.emit(format!("rt_ucomi(&F, c->x[{d}].f[0], ({s}).f[0]);"));
    Ok(())
}

fn ucomisd(f: &mut Func, _m: &str) -> R<()> {
    let d = f.xmm(0)?;
    let s = f.xsrc(1, Some(8))?;
    f.emit(format!("rt_ucomi(&F, c->x[{d}].g[0], ({s}).g[0]);"));
    Ok(())
}

fn pextr(f: &mut Func, m: &str) -> R<()> {
    let n: u64 = match m.as_bytes()[m.len() - 1] { b'B' => 1, b'W' => 2, b'D' => 4, b'Q' => 8, _ => 4 };
    let imm = f.ins.immediate(2);
    if m == "PEXTRW" && is_m(f, 1) {
        let s = f.mmx(1)?;
        let v = format!("(uint32_t)((rt_mmx_read(c, {s}) >> (16u * ({}u & 3u))) & 0xFFFFu)", imm);
        return f.wr(0, &v);
    }
    let lanes = 16 / n;
    let v = format!("XLANE{}(c->x[{}], {})", n * 8, f.xmm(1)?, imm % lanes);
    if f.ins.op_kind(0) == OpKind::Memory {
        let a = f.addr()?;
        f.emit(format!("ST{}{}({a}, {v});", f.ms(), n * 8));
        Ok(())
    } else {
        f.wr(0, &v)
    }
}

fn pinsr(f: &mut Func, m: &str) -> R<()> {
    let n: u64 = match m.as_bytes()[m.len() - 1] { b'B' => 1, b'W' => 2, b'D' => 4, _ => 8 };
    let imm = f.ins.immediate(2);
    if m == "PINSRW" && is_m(f, 0) {
        let d = f.mmx(0)?;
        let v = if f.ins.op_kind(1) == OpKind::Memory { format!("LD{}16({})", f.ms(), f.addr()?) } else { f.rd(1, Some(2))? };
        let shift = (imm & 3) * 16;
        f.emit(format!("{{ uint64_t old_ = rt_mmx_read(c, {d}); uint64_t v_ = (old_ & ~(0xFFFFull << {shift})) | ((((uint64_t)({v})) & 0xFFFFull) << {shift}); rt_mmx_write(c, {d}, v_); }}"));
        return Ok(());
    }
    let lane = imm % (16 / n);
    let v = if f.ins.op_kind(1) == OpKind::Memory { format!("LD{}{}({})", f.ms(), n * 8, f.addr()?) } else { f.rd(1, None)? };
    let d = f.xmm(0)?;
    f.emit(format!("XSETLANE{}(c->x[{d}], {lane}, {v});", n * 8));
    Ok(())
}

fn ptest(f: &mut Func, _m: &str) -> R<()> {
    let d = f.xmm(0)?;
    let s = f.xsrc(1, Some(16))?;
    f.emit(format!("rt_ptest(&F, c->x[{d}], {s});"));
    Ok(())
}

fn pcmpstr(f: &mut Func, m: &str) -> R<()> {
    let expl = if m.contains("ESTR") { 1 } else { 0 };
    let maskm = if m.ends_with('M') { 1 } else { 0 };
    let w = f.ins.op_code().operand_size() == 64;
    let (la, lb) = if w { ("R(0)", "R(2)") } else { ("(int64_t)(int32_t)R(0)", "(int64_t)(int32_t)R(2)") };
    let d = f.xmm(0)?;
    let s = f.xsrc(1, Some(16))?;
    let call = format!("rt_pcmpstr(&F, &c->x[0], c->x[{d}], {s}, {}, {la}, {lb}, {expl}, {maskm})", f.ins.immediate(2) & 0xFF);
    if maskm == 1 {
        f.emit(format!("{call};"));
    } else {
        f.emit(format!("R(1) = {call};"));
    }
    Ok(())
}

fn crc32(f: &mut Func, _m: &str) -> R<()> {
    let n = f.size(1)?;
    let v = format!("rt_crc32({}, {}, {n})", f.rd(0, None)?, f.rd(1, None)?);
    f.wr(0, &v)
}

fn ldmxcsr(f: &mut Func, _m: &str) -> R<()> {
    let a = f.addr()?;
    f.emit(format!("c->mxcsr = (uint32_t)LD32({a});"));
    Ok(())
}

fn stmxcsr(f: &mut Func, _m: &str) -> R<()> {
    let a = f.addr()?;
    f.emit(format!("ST32({a}, c->mxcsr);"));
    Ok(())
}

fn movnti(f: &mut Func, _m: &str) -> R<()> {
    let v = f.rd(1, None)?;
    f.wr(0, &v)
}

fn blendv(f: &mut Func, m: &str) -> R<()> {
    let src = if f.ins.op_kind(1) == OpKind::Memory { format!("XLD{}({}, 16)", f.ms(), f.addr()?) } else { format!("c->x[{}]", f.xmm(1)?) };
    let d = f.xmm(0)?;
    f.emit(format!("x_{m}(&c->x[{d}], {src}, c->x[0]);"));
    Ok(())
}

fn vzu(f: &mut Func, m: &str) -> R<()> {
    if m == "EMMS" {
        f.emit("rt_mmx_emms(c);");
    }
    // YMM upper halves are not represented by CPU::x; VZEROUPPER/VZEROALL remain no-ops here.
    Ok(())
}

// The XFN helpers operate on 128-bit XMM values. MMX uses the same lane operations
// over the low 64 bits, with special packing/high-unpack layout handled explicitly here.
fn generic_mmx(f: &mut Func, name: &str) -> R<()> {
    if !MMX_GENERIC.contains(&name) || !f.c.generic.contains(name) {
        return un("unsupported MMX helper");
    }
    let d = f.mmx(0)?;
    let last = f.ins.op_count() - 1;
    let imm = is_imm(f.ins.op_kind(last));
    let nops = f.ins.op_count() - if imm { 1 } else { 0 };
    if imm && SHIFTS.contains(&name) && nops == 1 {
        let value = f.ins.immediate(last) & 0xFF;
        f.emit(format!("{{ XMM mm_d_ = {{0}}; mm_d_.q[0] = rt_mmx_read(c, {d}); x_{name}(&mm_d_, immx({value})); rt_mmx_write(c, {d}, mm_d_.q[0]); }}"));
        return Ok(());
    }
    if imm || nops != 2 {
        return un("unsupported MMX operand form");
    }
    let src = mmx_src(f, 1)?;
    let transform_high = HIGH_UNPACKS.contains(&name);
    let combine_pack = PACKS.contains(&name);
    let prep = if transform_high {
        "mm_d_.q[1] = mm_d_.q[0] >> 32; mm_d_.q[0] = 0; mm_s_.q[1] = mm_s_.q[0] >> 32; mm_s_.q[0] = 0;"
    } else {
        ""
    };
    let result = if combine_pack {
        "((mm_d_.q[0] & 0xFFFFFFFFull) | ((mm_d_.q[1] & 0xFFFFFFFFull) << 32))"
    } else {
        "mm_d_.q[0]"
    };
    f.emit(format!("{{ XMM mm_d_ = {{0}}, mm_s_ = {{0}}; mm_d_.q[0] = rt_mmx_read(c, {d}); mm_s_.q[0] = {src}; {prep} x_{name}(&mm_d_, mm_s_); rt_mmx_write(c, {d}, {result}); }}"));
    Ok(())
}

fn generic(f: &mut Func, m: &str) -> R<()> {
    let name: &str = if m.starts_with('V') && f.c.generic.contains(&m[1..]) { &m[1..] } else { m };
    if is_m(f, 0) {
        return generic_mmx(f, name);
    }
    if !f.c.generic.contains(name) {
        return un("no helper");
    }
    if !is_x(f, 0) {
        return un("non-xmm dst");
    }
    let ins = f.ins;
    let last = ins.op_count() - 1;
    let imm = is_imm(ins.op_kind(last));
    let nops = ins.op_count() - if imm { 1 } else { 0 };
    let immarg = if imm { format!(", {}", ins.immediate(last) & 0xFF) } else { String::new() };
    let src_i = nops.wrapping_sub(1);
    let sk = if nops >= 1 { ins.op_kind(src_i) } else { OpKind::Register };
    let src = if nops >= 1 && sk == OpKind::Memory {
        format!("XLD{}({}, {})", f.ms(), f.addr()?, ins.memory_size().size())
    } else if nops >= 1 && sk == OpKind::Register && is_x(f, src_i) {
        format!("c->x[{}]", f.xmm(src_i)?)
    } else if (nops >= 1 && is_imm(sk)) || nops == 1 {
        "c->x[0]".to_string()
    } else {
        return un("src");
    };
    let d = f.xmm(0)?;
    if imm && SHIFTS.contains(&name) {
        let srcx = if nops == 2 { format!("c->x[{}]", f.xmm(1)?) } else { format!("c->x[{d}]") };
        f.emit(format!("{{ XMM t_ = {srcx}; x_{name}(&t_, immx({})); c->x[{d}] = t_; }}", ins.immediate(last) & 0xFF));
        return Ok(());
    }
    if name == "PSLLDQ" || name == "PSRLDQ" {
        let srcx = if nops == 2 { format!("c->x[{}]", f.xmm(1)?) } else { format!("c->x[{d}]") };
        f.emit(format!("x_{name}(&c->x[{d}], {srcx}{immarg});"));
        return Ok(());
    }
    if m.starts_with('V') && nops == 3 {
        let a = f.xmm(1)?;
        f.emit(format!("{{ XMM t_ = c->x[{a}]; x_{name}(&t_, {src}{immarg}); c->x[{d}] = t_; }}"));
    } else if m.starts_with('V') && nops == 4 {
        let a = f.xmm(1)?;
        let b = f.xmm(3)?;
        f.emit(format!("{{ XMM t_ = c->x[{a}]; XMM s_ = {src}; x_{name}(&t_, s_, c->x[{b}]); c->x[{d}] = t_; }}"));
    } else if nops == 1 {
        f.emit(format!("x_{name}(&c->x[{d}], c->x[{d}]{immarg});"));
    } else {
        f.emit(format!("x_{name}(&c->x[{d}], {src}{immarg});"));
    }
    Ok(())
}
