#pragma once
/* x87 for 32-bit guests: logical ST(i) is physical st[(top + i) & 7].
   MMX aliases the same physical eight registers and is tracked separately. */

#define FST_(i) (rt_x87_get(c, (i)))

static inline void fpush(CPU* c, double v)
{
    c->ftop = (c->ftop - 1) & 7;
    unsigned bit = 1u << c->ftop;
    c->st[c->ftop] = v;
    c->x87_valid_mask |= bit;
    c->mmx_alias_mask &= ~bit;
    c->mmx_active = 0;
}
static inline void fpop(CPU* c)
{
    c->x87_valid_mask &= ~(1u << c->ftop);
    c->ftop = (c->ftop + 1) & 7;
    c->mmx_active = 0;
}

static inline double F32B(uint64_t b) { uint32_t u = (uint32_t)b; float f; memcpy(&f, &u, 4); return f; }
static inline double F64B(uint64_t b) { double d; memcpy(&d, &b, 8); return d; }
static inline uint64_t B32F(double v) { float f = (float)v; uint32_t u; memcpy(&u, &f, 4); return u; }
static inline uint64_t B64F(double v) { uint64_t u; memcpy(&u, &v, 8); return u; }

static inline double F80B(uint64_t m, uint64_t se)
{
    int e = (int)(se & 0x7FFF), neg = (int)((se >> 15) & 1);
    double v;
    if (e == 0 && m == 0) v = 0.0;
    else if (e == 0x7FFF) v = (m << 1) ? NAN : INFINITY;
    else v = ldexp((double)m, e - 16383 - 63);
    return neg ? -v : v;
}

static inline void F80S(double v, uint64_t* m, uint16_t* se)
{
    uint16_t s = signbit(v) ? 0x8000 : 0;
    if (v == 0.0) { *m = 0; *se = s; return; }
    if (isinf(v)) { *m = 1ull << 63; *se = s | 0x7FFF; return; }
    if (isnan(v)) { *m = 3ull << 62; *se = s | 0x7FFF; return; }
    int e;
    double f = frexp(fabs(v), &e);
    *m = (uint64_t)ldexp(f, 64);
    *se = s | (uint16_t)(e - 1 + 16383);
}

/* Keep the exact MMX payload beside the lossy double representation used for x87.
   The masks are physical-register masks; ftop only changes logical ST(i) numbering. */
static inline double rt_x87_get(CPU* c, unsigned i)
{
    unsigned k = (c->ftop + i) & 7;
    unsigned bit = 1u << k;
    if (!(c->x87_valid_mask & bit)) {
        c->fsw |= 1u | 0x40u; /* invalid operation + stack fault: empty tag */
        return NAN;
    }
    if (c->mmx_alias_mask & bit) {
        c->fsw |= 1u; /* invalid operation: MMX payload is not an x87 number */
        return NAN;
    }
    return c->st[k];
}

static inline void rt_x87_set(CPU* c, unsigned i, double v)
{
    unsigned k = (c->ftop + i) & 7;
    unsigned bit = 1u << k;
    c->st[k] = v;
    c->x87_valid_mask |= bit;
    c->mmx_alias_mask &= ~bit;
    c->mmx_active = 0;
}

static inline void rt_x87_free(CPU* c, unsigned i)
{
    unsigned k = (c->ftop + i) & 7;
    c->x87_valid_mask &= ~(1u << k);
    c->mmx_active = 0;
}

static inline void rt_x87_xchg(CPU* c, unsigned i)
{
    unsigned a = c->ftop & 7;
    unsigned b = (c->ftop + i) & 7;
    if (a != b) {
        double dv = c->st[a]; c->st[a] = c->st[b]; c->st[b] = dv;
        uint64_t mv = c->mmx_data[a]; c->mmx_data[a] = c->mmx_data[b]; c->mmx_data[b] = mv;
        unsigned abit = (c->x87_valid_mask >> a) & 1u;
        unsigned bbit = (c->x87_valid_mask >> b) & 1u;
        c->x87_valid_mask = (c->x87_valid_mask & ~((1u << a) | (1u << b))) | (abit << b) | (bbit << a);
        abit = (c->mmx_alias_mask >> a) & 1u;
        bbit = (c->mmx_alias_mask >> b) & 1u;
        c->mmx_alias_mask = (c->mmx_alias_mask & ~((1u << a) | (1u << b))) | (abit << b) | (bbit << a);
    }
    c->mmx_active = 0;
}

static inline void rt_x87_inctop(CPU* c)
{
    c->ftop = (c->ftop + 1) & 7;
    c->mmx_active = 0;
}

static inline void rt_x87_dectop(CPU* c)
{
    c->ftop = (c->ftop - 1) & 7;
    c->mmx_active = 0;
}

static inline void rt_x87_init(CPU* c)
{
    c->ftop = 0;
    c->fsw = 0;
    c->fcw = 0x27F;
    c->x87_valid_mask = 0;
    c->mmx_active = 0;
    /* Do not clear mmx_alias_mask: FNINIT empties the tags but does not erase
       the physical register payloads. Retaining this hint preserves raw MMX
       bytes if the empty registers are saved before being overwritten. */
}

static inline uint16_t rt_x87_tag_word(CPU* c)
{
    uint16_t tag = 0;
    for (unsigned k = 0; k < 8; ++k) {
        unsigned bit = 1u << k;
        unsigned t;
        if (!(c->x87_valid_mask & bit)) t = 3; /* empty */
        else if (c->mmx_alias_mask & bit) t = 0; /* MMX: valid payload with exponent 0xFFFF */
        else if (c->st[k] == 0.0) t = 1; /* zero */
        else if (isnan(c->st[k]) || isinf(c->st[k]) || fabs(c->st[k]) < 2.2250738585072014e-308) t = 2; /* special */
        else t = 0; /* valid */
        tag |= (uint16_t)(t << (2 * k));
    }
    return tag;
}

static inline void rt_mmx_enter(CPU* c)
{
    if (c->mmx_active) return;
    /* Switching into MMX mode sets TOP to zero and makes all eight tags valid. */
    c->ftop = 0;
    c->fsw &= ~0x3800u;
    for (unsigned k = 0; k < 8; ++k) {
        unsigned bit = 1u << k;
        if (!(c->mmx_alias_mask & bit)) {
            uint64_t significand;
            uint16_t exponent;
            F80S(c->st[k], &significand, &exponent);
            c->mmx_data[k] = significand;
            c->mmx_alias_mask |= bit;
        }
    }
    c->x87_valid_mask = 0xFF;
    c->mmx_active = 1;
}

static inline uint64_t rt_mmx_read(CPU* c, unsigned i)
{
    rt_mmx_enter(c);
    return c->mmx_data[i & 7];
}

static inline void rt_mmx_write(CPU* c, unsigned i, uint64_t v)
{
    unsigned k = i & 7;
    rt_mmx_enter(c);
    c->mmx_data[k] = v;
    c->mmx_alias_mask |= 1u << k;
}

static inline void rt_mmx_emms(CPU* c)
{
    /* EMMS empties all tags; the eight physical data registers remain unchanged. */
    c->ftop = 0;
    c->fsw &= ~0x3800u;
    c->x87_valid_mask = 0;
    c->mmx_active = 0;
}

static inline double frnd(CPU* c, double v)
{
    switch ((c->fcw >> 10) & 3) {
    case 0: return nearbyint(v);
    case 1: return floor(v);
    case 2: return ceil(v);
    default: return trunc(v);
    }
}

/* FIST: out of range (or NaN) gives the integer indefinite */
static inline uint64_t fist(CPU* c, double v, int bits, int trunc_)
{
    double r = trunc_ ? trunc(v) : frnd(c, v);
    if (bits == 16) return (r != r || r >= 32768.0 || r < -32768.0) ? 0x8000 : (uint64_t)(uint16_t)(int16_t)r;
    if (bits == 32) return (r != r || r >= 2147483648.0 || r < -2147483648.0) ? 0x80000000ull : (uint64_t)(uint32_t)(int32_t)r;
    return (r != r || r >= 9223372036854775808.0 || r < -9223372036854775808.0) ? 0x8000000000000000ull : (uint64_t)(int64_t)r;
}

/* C0 (less), C2 (unordered), C3 (equal) */
static inline void fcom(CPU* c, double a, double b)
{
    uint32_t f = c->fsw & ~0x4500u;
    if (a != a || b != b) f |= 0x4500;
    else if (a < b) f |= 0x100;
    else if (a == b) f |= 0x4000;
    c->fsw = f;
}

static inline void fxam(CPU* c)
{
    double v = FST_(0);
    uint32_t f = c->fsw & ~0x4700u;
    if (signbit(v)) f |= 0x200;
    if (v != v) f |= 0x100;
    else if (isinf(v)) f |= 0x500;
    else if (v == 0.0) f |= 0x4000;
    else if (fabs(v) < 2.2250738585072014e-308) f |= 0x4400;
    else f |= 0x400;
    c->fsw = f;
}

static inline uint64_t fstsw(CPU* c) { return (c->fsw & ~0x3800u) | ((c->ftop & 7) << 11); }

void rt_fnstenv(CPU* c, uint64_t a);
void rt_fldenv(CPU* c, uint64_t a);
void rt_fnsave(CPU* c, uint64_t a);
void rt_frstor(CPU* c, uint64_t a);
