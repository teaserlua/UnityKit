/* UnityWasm: an interpreter for x86-64 code that wasn't there when the game was recompiled.
 *
 * Static recompilation translates every function that exists in the exe and DLLs. Code a program writes at run time
 * has no translation: Mono (Unity's C# runtime) emits small trampolines even when it interprets the C# itself
 * (interp-to-native call stubs, function-pointer-with-argument stubs, delegate and vtable thunks), and its JIT emits
 * whole methods when it isn't in interpreter mode. rt_call sends calls to such addresses here.
 *
 * The interpreter runs on the same CPU state as the lifted code. A call it executes to an address that has a lifted
 * function or a system call goes through rt_call (so translated code runs at full speed); a call to more dynamic code
 * nests here. The guest stack is the real one: call pushes, ret pops, exactly as the lifted code expects.
 * Flags are computed eagerly; only the instructions such code generators use are implemented, and anything else
 * stops with its address and bytes in the log. */
#include "host.h"
#include "sched.h"

#include <math.h>
#include <setjmp.h>
#include <stdio.h>
#include <string.h>

int rt_static_target(uint64_t t);
extern uint64_t MEM_SIZE;

typedef struct {
    int cf, zf, sf, of, pf;
} DFlags;

typedef struct {
    int is_reg, reg;          /* register operand: its number */
    uint64_t ea;              /* memory operand: address (without the rip part) */
    int riprel;
    int seg;                  /* 0, or 0x64 (fs) / 0x65 (gs) */
} Modrm;

typedef struct DX {
    CPU* c;
    uint64_t ip, start;
    DFlags f;
    int rex, opsz, rep, seg, lock, asz;
    int depth;
    uint64_t expect;          /* the return address pushed when this frame was entered */
    struct DX* parent;        /* the interpreted frame that called this one (NULL: called from translated code) */
    struct DX* below;         /* the frame this thread was in before this one, across translated code too */
    uint64_t n;               /* instructions run in this frame (?dynhot) */
    uint64_t hd;              /* host address of the current instruction minus its guest address */
    void* jf;                 /* the JIT translation this frame runs (jit64.inc), or NULL */
    int once;                 /* 1: run one instruction and return GOON (the JIT's fallback for what it doesn't translate) */
    struct DX** topp;         /* this thread's innermost-frame slot (dtop_of), handed down so calls don't look it up */
} DX;
/* each thread's innermost interpreted frame, for dynx64_chain (which code called which, at a crash) */
static struct { CPU* c; DX* top; } dtops[256];
static DX** dtop_of(CPU* c)
{
    unsigned k = (unsigned)(((uintptr_t)c >> 4) * 2654435761u) & 255;
    for (unsigned j = 0; j < 256; j++, k = (k + 1) & 255) {
        if (dtops[k].c == c) return &dtops[k].top;
        if (!dtops[k].c) { dtops[k].c = c; return &dtops[k].top; }
    }
    return &dtops[0].top;
}

static uint64_t mask_of(int sz) { return sz == 8 ? ~0ull : (1ull << (8 * sz)) - 1; }
static int64_t sext(uint64_t v, int sz) { return sz == 8 ? (int64_t)v : (int64_t)(v << (64 - 8 * sz)) >> (64 - 8 * sz); }
/* instruction bytes come through a host pointer worked out once per instruction (d->hd: host address minus guest
   address, set where each instruction starts), not through an address translation per byte */
static uint8_t fetch8(DX* d) { return *(const uint8_t*)(uintptr_t)(d->ip++ + d->hd); }
static uint32_t fetch32(DX* d) { uint32_t v; memcpy(&v, (const void*)(uintptr_t)(d->ip + d->hd), 4); d->ip += 4; return v; }
static uint64_t fetchn(DX* d, int n)
{
    uint64_t v = 0;
    memcpy(&v, (const void*)(uintptr_t)(d->ip + d->hd), (size_t)n);
    d->ip += n;
    return v;
}

static uint64_t greg(DX* d, int r, int sz)
{
    if (sz == 1 && !d->rex && r >= 4 && r < 8) return (d->c->r[r - 4] >> 8) & 0xFF;
    return d->c->r[r] & mask_of(sz);
}
static void sreg(DX* d, int r, int sz, uint64_t v)
{
    uint64_t* p = &d->c->r[r];
    switch (sz) {
    case 8: *p = v; break;
    case 4: *p = (uint32_t)v; break;
    case 2: *p = (*p & ~0xFFFFull) | (v & 0xFFFF); break;
    default:
        if (!d->rex && r >= 4 && r < 8) { p = &d->c->r[r - 4]; *p = (*p & ~0xFF00ull) | ((v & 0xFF) << 8); }
        else *p = (*p & ~0xFFull) | (v & 0xFF);
    }
}

static uint64_t segbase(DX* d, int seg) { return seg == 0x65 ? d->c->gsbase : 0; }
static uint64_t ldm(DX* d, uint64_t a, int sz, int seg)
{
    a += segbase(d, seg);
    switch (sz) { case 1: return LD8(a); case 2: return LD16(a); case 4: return (uint32_t)LD32(a); default: return LD64(a); }
}
static void stm(DX* d, uint64_t a, int sz, uint64_t v, int seg)
{
    a += segbase(d, seg);
    switch (sz) { case 1: ST8(a, v); break; case 2: ST16(a, v); break; case 4: ST32(a, v); break; default: ST64(a, v); }
}

static void decode_modrm(DX* d, uint8_t mrm, Modrm* m)
{
    int mod = mrm >> 6, rm = (mrm & 7) | ((d->rex & 1) << 3);
    m->seg = d->seg;
    m->riprel = 0;
    if (mod == 3) { m->is_reg = 1; m->reg = rm; return; }
    m->is_reg = 0;
    uint64_t ea = 0;
    if ((mrm & 7) == 4) {
        uint8_t sib = fetch8(d);
        int scale = sib >> 6, idx = ((sib >> 3) & 7) | ((d->rex & 2) << 2), base = (sib & 7) | ((d->rex & 1) << 3);
        if (idx != 4) ea += d->c->r[idx] << scale;
        if ((sib & 7) == 5 && mod == 0) ea += (uint64_t)(int64_t)(int32_t)fetch32(d);
        else ea += d->c->r[base];
    } else if ((mrm & 7) == 5 && mod == 0) {
        m->riprel = 1;
        ea = (uint64_t)(int64_t)(int32_t)fetch32(d);
    } else {
        ea = d->c->r[rm];
    }
    if (mod == 1) ea += (uint64_t)(int64_t)(int8_t)fetch8(d);
    else if (mod == 2) ea += (uint64_t)(int64_t)(int32_t)fetch32(d);
    if (d->asz && !m->riprel) ea = (uint32_t)ea;     /* 0x67: a 32-bit address */
    m->ea = ea;
}
/* rip-relative operands count from the end of the instruction, known only after its immediate */
static uint64_t ea_of(DX* d, Modrm* m, int imm_left) { return m->riprel ? m->ea + d->ip + imm_left : m->ea; }
static uint64_t rd_rm(DX* d, Modrm* m, int sz, int imm_left)
{
    return m->is_reg ? greg(d, m->reg, sz) : ldm(d, ea_of(d, m, imm_left), sz, m->seg);
}
static void wr_rm(DX* d, Modrm* m, int sz, uint64_t v)
{
    if (m->is_reg) sreg(d, m->reg, sz, v);
    else stm(d, ea_of(d, m, 0), sz, v, m->seg);
}

static int parity(uint64_t v) { return !__builtin_parity((unsigned)(v & 0xFF)); }
static void fl_logic(DX* d, uint64_t r, int sz)
{
    r &= mask_of(sz);
    d->f.cf = d->f.of = 0;
    d->f.zf = r == 0;
    d->f.sf = (int)((r >> (8 * sz - 1)) & 1);
    d->f.pf = parity(r);
}
static uint64_t alu(DX* d, int op, uint64_t a, uint64_t b, int sz)
{
    uint64_t m = mask_of(sz), r = 0, sb = 1ull << (8 * sz - 1);
    a &= m; b &= m;
    switch (op) {
    case 0: r = (a + b) & m; d->f.cf = r < a; d->f.of = !!(~(a ^ b) & (a ^ r) & sb); break;                /* add */
    case 1: r = a | b; fl_logic(d, r, sz); return r;                                                          /* or */
    case 2: { uint64_t ci = d->f.cf; r = (a + b + ci) & m; d->f.cf = ci ? r <= a : r < a; d->f.of = !!(~(a ^ b) & (a ^ r) & sb); break; } /* adc */
    case 3: { uint64_t bi = d->f.cf; r = (a - b - bi) & m; d->f.cf = bi ? a <= b : a < b; d->f.of = !!((a ^ b) & (a ^ r) & sb); break; }   /* sbb */
    case 4: r = a & b; fl_logic(d, r, sz); return r;                                                          /* and */
    case 5: case 7: r = (a - b) & m; d->f.cf = a < b; d->f.of = !!((a ^ b) & (a ^ r) & sb); break;           /* sub, cmp */
    case 6: r = a ^ b; fl_logic(d, r, sz); return r;                                                          /* xor */
    }
    d->f.zf = r == 0;
    d->f.sf = !!(r & sb);
    d->f.pf = parity(r);
    return r;
}
static int cond(DX* d, int cc)
{
    int r;
    switch (cc >> 1) {
    case 0: r = d->f.of; break;
    case 1: r = d->f.cf; break;
    case 2: r = d->f.zf; break;
    case 3: r = d->f.cf || d->f.zf; break;
    case 4: r = d->f.sf; break;
    case 5: r = d->f.pf; break;
    case 6: r = d->f.sf != d->f.of; break;
    default: r = d->f.zf || d->f.sf != d->f.of; break;
    }
    return (cc & 1) ? !r : r;
}

static void push64(DX* d, uint64_t v) { d->c->r[4] -= 8; ST64(d->c->r[4], v); }
static uint64_t pop64(DX* d) { uint64_t v = LD64(d->c->r[4]); d->c->r[4] += 8; return v; }

/* how an interpreted frame ended: DONE (returned to the address its caller pushed), or the depth of an outer frame
   that the code returned to directly. Mono's trampolines do that: a specific trampoline calls the generic one, which
   drops that return address and jumps into the method it just compiled, and the method's ret then goes straight back
   to whoever called the specific trampoline. The frames in between are unwound like the guest's stack was */
/* Optional call history for crash diagnostics. The register snapshot is expensive on a hot call path,
   so keep it only when ?dynring=1 is explicitly requested. */
static struct { uint64_t at, to, a, b, c8, d9, sp; int depth; } dring[128];
static unsigned dring_n;
static int dynring = -1;
static inline int dynring_enabled(void)
{
#ifdef UEW_THREADS
    int value = __atomic_load_n(&dynring, __ATOMIC_RELAXED);
    if (value < 0) {
        int wanted = host_query_flag("dynring"), expected = -1;
        if (__atomic_compare_exchange_n(&dynring, &expected, wanted, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) value = wanted;
        else value = expected;
    }
    return value;
#else
    if (dynring < 0) dynring = host_query_flag("dynring");
    return dynring;
#endif
}
static inline void dnote(uint64_t at, uint64_t to, CPU* c, int depth)
{
    if (!dynring_enabled()) return;
    unsigned k = dring_n++ & 127;
    dring[k].at = at; dring[k].to = to; dring[k].a = c->r[1]; dring[k].b = c->r[2]; dring[k].c8 = c->r[8]; dring[k].d9 = c->r[9];
    dring[k].sp = c->r[4]; dring[k].depth = depth;
}
void dynx64_dump(void)
{
    if (!dring_n) return;
    host_log("[dyn] last %u events (from -> to, rcx rdx r8 r9, rsp):", dring_n < 128 ? dring_n : 128);
    for (unsigned i = dring_n > 128 ? dring_n - 128 : 0; i < dring_n; i++) {
        unsigned k = i & 127;
        host_log("  d%d %llx -> %llx  %llx %llx %llx %llx  sp %llx", dring[k].depth, (unsigned long long)dring[k].at, (unsigned long long)dring[k].to,
                 (unsigned long long)dring[k].a, (unsigned long long)dring[k].b, (unsigned long long)dring[k].c8, (unsigned long long)dring[k].d9,
                 (unsigned long long)dring[k].sp);
    }
}
/* ?dyncollect=1: every distinct instruction run here, logged once ("[dyncol] bytes"), for the CPU comparison test
   (tests/dynx64_diff.py) */
static void dyn_collect(uint64_t at, int len)
{
    static uint64_t seen[1 << 14];
    static int nseen;
    uint64_t h = 0xcbf29ce484222325ull;
    uint8_t b[15];
    for (int i = 0; i < len; i++) { b[i] = (uint8_t)LD8(at + i); h = (h ^ b[i]) * 0x100000001b3ull; }
    h ^= (uint64_t)len << 56;
    unsigned k = (unsigned)(h >> 50);
    for (unsigned j = 0; j < (1u << 14); j++, k = (k + 1) & ((1u << 14) - 1)) {
        if (seen[k] == h) return;
        if (!seen[k]) { if (nseen > 12000) return; seen[k] = h; nseen++; break; }
    }
    char hex[3 * 15 + 1];
    for (int i = 0; i < len; i++) snprintf(hex + 2 * i, 3, "%02x", b[i]);
    host_log("[dyncol] %s", hex);
}
#ifdef DYNX64_TEST
extern uint64_t dynx64_test_flags;
#define TEST_FLAGS_OUT() do { if (!d->depth) dynx64_test_flags = (uint64_t)d->f.cf | ((uint64_t)d->f.pf << 2) | ((uint64_t)d->f.zf << 6) | ((uint64_t)d->f.sf << 7) | ((uint64_t)d->f.of << 11); } while (0)
#else
#define TEST_FLAGS_OUT() ((void)0)
#endif
#define DONE (-1)
#define GOON (-2)
static int dyn_run(CPU* c, uint64_t ip, int depth, DX* parent);
/* Each entry from translated code (rt_dynx64_exec) is a segment with a host setjmp. Mono throws by restoring a saved
   context: it sets rsp to the catching method's frame and jumps to the handler, never returning. When an indirect jump
   leaves rsp above the current segment's start, the host frames in between (the lifted exception code, the inner
   interpreted frames) are dead: longjmp to the newest segment whose stack holds rsp and carry on there at the target,
   with its frames flattened (a ret that matches no frame is a jump, so they still return correctly) */
typedef struct Seg { jmp_buf jb; uint64_t sp, expect, resume; struct Seg* prev; } Seg;
static struct { CPU* c; Seg* top; } segs[256];
static Seg** seg_top(CPU* c)
{
    unsigned k = (unsigned)(((uintptr_t)c >> 4) * 2654435761u) & 255;
    for (unsigned j = 0; j < 256; j++, k = (k + 1) & 255) {
        if (segs[k].c == c) return &segs[k].top;
        if (!segs[k].c) { segs[k].c = c; return &segs[k].top; }
    }
    return &segs[0].top;
}
static uint64_t resume_expect;
static void dyn_unwind(CPU* c, uint64_t target)
{
    Seg** top = seg_top(c);
    Seg* s = *top;
    if (!s || c->r[4] <= s->sp) return;            /* still inside this segment's stack: an ordinary jump */
    while (s && c->r[4] > s->sp) s = s->prev;
    if (!s) return;
    static int said;
    if (said++ < 8) host_log("[dynx64] unwinding to %llx (rsp %llx)", (unsigned long long)target, (unsigned long long)c->r[4]);
    *top = s;
    s->resume = target;
    longjmp(s->jb, 1);
}
/* a jump backwards (a loop): spends the same budget as translated loops, so a busy loop in generated code (a spin wait)
   still lets the other green threads and the browser frame run */
#define BACKEDGE(d, t, at) do { if ((t) <= (at) && --rt_loop_budget < 0) rt_loop_tick((d)->c, (at)); } while (0)

/* a call from interpreted code: translated targets run natively, dynamic ones nest here. GOON: carry on after the call */
int rt_prof_mode(int m);
static int do_call(DX* d, uint64_t target)
{
    push64(d, d->ip);
    if (rt_static_target(target)) {
        static int tr = -1, n;
        if (tr < 0) tr = host_query_flag("dyntrace");
        if (tr && n++ < 600) host_log("[dyn] %llx calls %llx (rcx %llx rdx %llx r8 %llx r9 %llx)", (unsigned long long)(d->ip - 5),
                                      (unsigned long long)target, (unsigned long long)d->c->r[1], (unsigned long long)d->c->r[2],
                                      (unsigned long long)d->c->r[8], (unsigned long long)d->c->r[9]);
        dnote(d->ip - 5, target, d->c, d->depth);
        /* rt_prof_mode only measures generated-code time for ?hleprof=1. Skip both cross-runtime calls otherwise. */
        int pm = 0;
        int profiling = dyn_profile_enabled();
        if (profiling) pm = rt_prof_mode(0);
        rt_call(d->c, target);
        if (profiling) rt_prof_mode(pm);
        return GOON;
    }
    int r = dyn_run(d->c, target, d->depth + 1, d);
    if (r == DONE) return GOON;
    if (r == d->depth) return DONE;          /* the callee returned past us, to our own caller */
    return r;                                 /* further out */
}
/* a ret that popped x: back to our caller, unwinding to an outer frame, or (x is no frame's return address) a jump */
static int do_ret(DX* d, uint64_t x)
{
    if (x == d->expect) return DONE;
    for (DX* p = d->parent; p; p = p->parent) if (x == p->expect) return p->depth;
    /* translated code that reached here by an indirect jmp (a switch case the lifter missed) has no return address at
       the entry rsp: the ret that pops the frame's own return address leaves rsp above the segment's start, and goes
       back to the translated caller (interpreting on would run the callers here and leave their host frames stale) */
    if (!d->parent) {
        Seg* s = *seg_top(d->c);
        if (s && d->c->r[4] > s->sp) return DONE;
    }
    d->ip = x;
    return GOON;
}

static void trace_bad_target(const char* kind, DX* d, uint64_t at, uint64_t target)
{
    static int hits;

    /* Trace control transfers into the generated-code region containing the failure. */
    if (target < 0x9700000 || target >= 0x9800000 || hits >= 64)
        return;

    hits++;
    host_log(
        "[dyn-target] %s from=%llx to=%llx function=%llx "
        "rsp=%llx rbp=%llx rax=%llx rcx=%llx rdx=%llx rbx=%llx",
        kind,
        (unsigned long long)at,
        (unsigned long long)target,
        (unsigned long long)d->start,
        (unsigned long long)d->c->r[4],
        (unsigned long long)d->c->r[5],
        (unsigned long long)d->c->r[0],
        (unsigned long long)d->c->r[1],
        (unsigned long long)d->c->r[2],
        (unsigned long long)d->c->r[3]
    );
}

static void unsupported(DX* d, uint64_t at, const char* what)
{
    char hex[64] = "";
    for (int i = 0; i < 12; i++) snprintf(hex + 3 * i, sizeof hex - 3 * i, "%02x ", (unsigned)LD8(at + i));
    host_log("[dynx64] %s at %llx (code from %llx): %s", what, (unsigned long long)at, (unsigned long long)d->start, hex);
    {
        char before[3 * 40 + 1] = "";
        for (int i = 0; i < 40; i++) snprintf(before + 3 * i, sizeof before - 3 * i, "%02x ", (unsigned)LD8(at - 40 + i));
        host_log("[dynx64] the 40 bytes before: %s", before);
        for (DX* f = d; f; f = f->parent)
            host_log("[dynx64]   frame d%d from %llx, at %llx, returns to %llx", f->depth, (unsigned long long)f->start,
                     (unsigned long long)f->ip, (unsigned long long)f->expect);
    }
    rt_trap(d->c, at, "unsupported instruction in run-time generated code");
}

/* ---- SSE helpers: scalar float/double and moves, which generated code uses for float arguments and math */
static XMM* xr(DX* d, int r) { return &d->c->x[r]; }
static void rd_xmm_m(DX* d, Modrm* m, XMM* out, int bytes)
{
    if (m->is_reg) { *out = *xr(d, m->reg); return; }
    uint64_t a = ea_of(d, m, 0) + segbase(d, m->seg);
    memset(out, 0, sizeof *out);
    for (int i = 0; i < bytes; i++) out->b[i] = (uint8_t)LD8(a + i);
}
static void wr_xmm_m(DX* d, Modrm* m, const XMM* v, int bytes)
{
    if (m->is_reg) { XMM* t = xr(d, m->reg); memcpy(t->b, v->b, bytes); return; }
    uint64_t a = ea_of(d, m, 0) + segbase(d, m->seg);
    for (int i = 0; i < bytes; i++) ST8(a + i, v->b[i]);
}
static void fl_ucomi(DX* d, double a, double b)
{
    d->f.of = d->f.sf = 0;
    if (isnan(a) || isnan(b)) { d->f.zf = d->f.pf = d->f.cf = 1; return; }
    d->f.pf = 0;
    d->f.zf = a == b;
    d->f.cf = a < b;
}

/* conversions to int32 give 0x80000000 ("integer indefinite") when out of range, like the CPU */
static uint32_t cvt_i32(double s)
{
    double t = trunc(s);
    if (isnan(t) || t > 2147483647.0 || t < -2147483648.0) return 0x80000000u;
    return (uint32_t)(int32_t)t;
}
static double fop_d(uint8_t op, double a, double b)
{
    switch (op) { case 0x51: return sqrt(b); case 0x58: return a + b; case 0x59: return a * b; case 0x5C: return a - b;
                  case 0x5D: return a < b ? a : b; case 0x5E: return a / b; default: return a > b ? a : b; }
}
static float fop_f(uint8_t op, float a, float b)
{
    switch (op) { case 0x51: return sqrtf(b); case 0x58: return a + b; case 0x59: return a * b; case 0x5C: return a - b;
                  case 0x5D: return a < b ? a : b; case 0x5E: return a / b; default: return a > b ? a : b; }
}
static int dx_fcmp(double a, double b, int p)
{
    int un = isnan(a) || isnan(b);
    switch (p) {
    case 0: return !un && a == b;  case 1: return !un && a < b;  case 2: return !un && a <= b;  case 3: return un;
    case 4: return un || a != b;   case 5: return un || !(a < b); case 6: return un || !(a <= b); default: return !un;
    }
}
static int8_t ss8(int v) { return (int8_t)(v < -128 ? -128 : v > 127 ? 127 : v); }
static int16_t ss16(int v) { return (int16_t)(v < -32768 ? -32768 : v > 32767 ? 32767 : v); }
static uint8_t us8(int v) { return (uint8_t)(v < 0 ? 0 : v > 255 ? 255 : v); }
static uint16_t us16(int v) { return (uint16_t)(v < 0 ? 0 : v > 65535 ? 65535 : v); }

/* SSE2 integer operations on xmm registers (66 0F xx; the MMX forms aren't used by code generators) */
static int sse_int(DX* d, uint8_t op, int pre, int reg, Modrm* m, XMM* x)
{
    XMM v, r;
    int p66 = d->opsz;
    if (op == 0x70) {                                         /* pshufd / pshuflw / pshufhw */
        uint8_t imm = fetch8(d);
        rd_xmm_m(d, m, &v, 16);
        r = v;
        if (p66 && !pre) for (int i = 0; i < 4; i++) r.d[i] = v.d[(imm >> (2 * i)) & 3];
        else if (pre == 0xF2) for (int i = 0; i < 4; i++) r.w[i] = v.w[(imm >> (2 * i)) & 3];
        else if (pre == 0xF3) for (int i = 0; i < 4; i++) r.w[4 + i] = v.w[4 + ((imm >> (2 * i)) & 3)];
        else return 0;
        *x = r;
        return 1;
    }
    if (pre || !p66) return 0;
    if (op >= 0x71 && op <= 0x73) {                           /* shifts by an immediate */
        if (!m->is_reg) return 0;
        XMM* t = xr(d, m->reg);
        unsigned n = fetch8(d), sub = reg & 7;
        if (op == 0x73 && (sub == 3 || sub == 7)) {           /* psrldq / pslldq: bytes */
            r = *t; memset(t, 0, 16);
            if (n < 16) { if (sub == 3) memcpy(t->b, r.b + n, 16 - n); else memcpy(t->b + n, r.b, 16 - n); }
            return 1;
        }
        for (int i = 0; i < (op == 0x71 ? 8 : op == 0x72 ? 4 : 2); i++) {
            if (op == 0x71) t->w[i] = sub == 2 ? (n > 15 ? 0 : t->w[i] >> n) : sub == 4 ? (uint16_t)(t->sw[i] >> (n > 15 ? 15 : n)) : sub == 6 ? (n > 15 ? 0 : (uint16_t)(t->w[i] << n)) : t->w[i];
            else if (op == 0x72) t->d[i] = sub == 2 ? (n > 31 ? 0 : t->d[i] >> n) : sub == 4 ? (uint32_t)(t->sd[i] >> (n > 31 ? 31 : n)) : sub == 6 ? (n > 31 ? 0 : t->d[i] << n) : t->d[i];
            else t->q[i] = sub == 2 ? (n > 63 ? 0 : t->q[i] >> n) : sub == 6 ? (n > 63 ? 0 : t->q[i] << n) : t->q[i];
        }
        return (op == 0x73 ? (sub == 2 || sub == 6) : (sub == 2 || sub == 4 || sub == 6)) ? 1 : 0;
    }
    if (op == 0xC4) { unsigned i = fetch8(d) & 7; x->w[i] = (uint16_t)rd_rm(d, m, 2, 0); return 1; }                 /* pinsrw */
    if (op == 0xC5) { unsigned i = fetch8(d) & 7; if (!m->is_reg) return 0; sreg(d, reg, 4, xr(d, m->reg)->w[i]); return 1; }   /* pextrw */
    if (op == 0xD7) {                                                                                                  /* pmovmskb */
        if (!m->is_reg) return 0;
        uint32_t k = 0; XMM* s = xr(d, m->reg);
        for (int i = 0; i < 16; i++) k |= (uint32_t)(s->b[i] >> 7) << i;
        sreg(d, reg, 4, k);
        return 1;
    }
    if (op == 0x6E || op == 0x7E || op == 0xD6) return 0;
    rd_xmm_m(d, m, &v, 16);
    r = *x;
    switch (op) {
    case 0x60: for (int i = 0; i < 8; i++) { r.b[2 * i] = x->b[i]; r.b[2 * i + 1] = v.b[i]; } break;          /* punpckl* */
    case 0x61: for (int i = 0; i < 4; i++) { r.w[2 * i] = x->w[i]; r.w[2 * i + 1] = v.w[i]; } break;
    case 0x62: r.d[0] = x->d[0]; r.d[1] = v.d[0]; r.d[2] = x->d[1]; r.d[3] = v.d[1]; break;
    case 0x6C: r.q[0] = x->q[0]; r.q[1] = v.q[0]; break;
    case 0x68: for (int i = 0; i < 8; i++) { r.b[2 * i] = x->b[8 + i]; r.b[2 * i + 1] = v.b[8 + i]; } break;  /* punpckh* */
    case 0x69: for (int i = 0; i < 4; i++) { r.w[2 * i] = x->w[4 + i]; r.w[2 * i + 1] = v.w[4 + i]; } break;
    case 0x6A: r.d[0] = x->d[2]; r.d[1] = v.d[2]; r.d[2] = x->d[3]; r.d[3] = v.d[3]; break;
    case 0x6D: r.q[0] = x->q[1]; r.q[1] = v.q[1]; break;
    case 0x63: for (int i = 0; i < 8; i++) { r.sb[i] = ss8(x->sw[i]); r.sb[8 + i] = ss8(v.sw[i]); } break;    /* packsswb */
    case 0x67: for (int i = 0; i < 8; i++) { r.b[i] = us8(x->sw[i]); r.b[8 + i] = us8(v.sw[i]); } break;      /* packuswb */
    case 0x6B: for (int i = 0; i < 4; i++) { r.sw[i] = ss16(x->sd[i] < -32768 ? -32768 : x->sd[i] > 32767 ? 32767 : x->sd[i]);
                                             r.sw[4 + i] = ss16(v.sd[i] < -32768 ? -32768 : v.sd[i] > 32767 ? 32767 : v.sd[i]); } break;  /* packssdw */
    case 0x64: for (int i = 0; i < 16; i++) r.b[i] = x->sb[i] > v.sb[i] ? 0xFF : 0; break;                    /* pcmpgt* */
    case 0x65: for (int i = 0; i < 8; i++) r.w[i] = x->sw[i] > v.sw[i] ? 0xFFFF : 0; break;
    case 0x66: for (int i = 0; i < 4; i++) r.d[i] = x->sd[i] > v.sd[i] ? ~0u : 0; break;
    case 0x74: for (int i = 0; i < 16; i++) r.b[i] = x->b[i] == v.b[i] ? 0xFF : 0; break;                     /* pcmpeq* */
    case 0x75: for (int i = 0; i < 8; i++) r.w[i] = x->w[i] == v.w[i] ? 0xFFFF : 0; break;
    case 0x76: for (int i = 0; i < 4; i++) r.d[i] = x->d[i] == v.d[i] ? ~0u : 0; break;
    case 0xD1: case 0xD2: case 0xD3: case 0xE1: case 0xE2: case 0xF1: case 0xF2: case 0xF3: {                  /* shifts by xmm */
        uint64_t n = v.q[0];
        int w = (op & 3) == 1 ? 16 : (op & 3) == 2 ? 32 : 64, right = op < 0xF0, arith = (op & 0xF0) == 0xE0;
        for (int i = 0; i < 128 / w; i++) {
            if (w == 16) r.w[i] = arith ? (uint16_t)(x->sw[i] >> (n > 15 ? 15 : n)) : n > 15 ? 0 : right ? x->w[i] >> n : (uint16_t)(x->w[i] << n);
            else if (w == 32) r.d[i] = arith ? (uint32_t)(x->sd[i] >> (n > 31 ? 31 : n)) : n > 31 ? 0 : right ? x->d[i] >> n : x->d[i] << n;
            else r.q[i] = n > 63 ? 0 : right ? x->q[i] >> n : x->q[i] << n;
        }
        break;
    }
    case 0xFC: for (int i = 0; i < 16; i++) r.b[i] = x->b[i] + v.b[i]; break;                                  /* padd/psub */
    case 0xFD: for (int i = 0; i < 8; i++) r.w[i] = x->w[i] + v.w[i]; break;
    case 0xFE: for (int i = 0; i < 4; i++) r.d[i] = x->d[i] + v.d[i]; break;
    case 0xD4: for (int i = 0; i < 2; i++) r.q[i] = x->q[i] + v.q[i]; break;
    case 0xF8: for (int i = 0; i < 16; i++) r.b[i] = x->b[i] - v.b[i]; break;
    case 0xF9: for (int i = 0; i < 8; i++) r.w[i] = x->w[i] - v.w[i]; break;
    case 0xFA: for (int i = 0; i < 4; i++) r.d[i] = x->d[i] - v.d[i]; break;
    case 0xFB: for (int i = 0; i < 2; i++) r.q[i] = x->q[i] - v.q[i]; break;
    case 0xEC: for (int i = 0; i < 16; i++) r.sb[i] = ss8(x->sb[i] + v.sb[i]); break;                          /* saturating */
    case 0xED: for (int i = 0; i < 8; i++) r.sw[i] = ss16(x->sw[i] + v.sw[i]); break;
    case 0xE8: for (int i = 0; i < 16; i++) r.sb[i] = ss8(x->sb[i] - v.sb[i]); break;
    case 0xE9: for (int i = 0; i < 8; i++) r.sw[i] = ss16(x->sw[i] - v.sw[i]); break;
    case 0xDC: for (int i = 0; i < 16; i++) r.b[i] = us8(x->b[i] + v.b[i]); break;
    case 0xDD: for (int i = 0; i < 8; i++) r.w[i] = us16(x->w[i] + v.w[i]); break;
    case 0xD8: for (int i = 0; i < 16; i++) r.b[i] = us8(x->b[i] - v.b[i]); break;
    case 0xD9: for (int i = 0; i < 8; i++) r.w[i] = us16(x->w[i] - v.w[i]); break;
    case 0xDA: for (int i = 0; i < 16; i++) r.b[i] = x->b[i] < v.b[i] ? x->b[i] : v.b[i]; break;              /* min/max */
    case 0xDE: for (int i = 0; i < 16; i++) r.b[i] = x->b[i] > v.b[i] ? x->b[i] : v.b[i]; break;
    case 0xEA: for (int i = 0; i < 8; i++) r.sw[i] = x->sw[i] < v.sw[i] ? x->sw[i] : v.sw[i]; break;
    case 0xEE: for (int i = 0; i < 8; i++) r.sw[i] = x->sw[i] > v.sw[i] ? x->sw[i] : v.sw[i]; break;
    case 0xE0: for (int i = 0; i < 16; i++) r.b[i] = (uint8_t)((x->b[i] + v.b[i] + 1) >> 1); break;            /* pavg */
    case 0xE3: for (int i = 0; i < 8; i++) r.w[i] = (uint16_t)((x->w[i] + v.w[i] + 1) >> 1); break;
    case 0xD5: for (int i = 0; i < 8; i++) r.w[i] = (uint16_t)(x->sw[i] * v.sw[i]); break;                     /* multiplies */
    case 0xE5: for (int i = 0; i < 8; i++) r.w[i] = (uint16_t)((x->sw[i] * v.sw[i]) >> 16); break;
    case 0xE4: for (int i = 0; i < 8; i++) r.w[i] = (uint16_t)(((uint32_t)x->w[i] * v.w[i]) >> 16); break;
    case 0xF4: for (int i = 0; i < 2; i++) r.q[i] = (uint64_t)x->d[2 * i] * v.d[2 * i]; break;
    case 0xF5: for (int i = 0; i < 4; i++) r.sd[i] = x->sw[2 * i] * v.sw[2 * i] + x->sw[2 * i + 1] * v.sw[2 * i + 1]; break;
    case 0xF6: for (int h = 0; h < 2; h++) { unsigned s = 0; for (int i = 0; i < 8; i++) s += (unsigned)(x->b[8 * h + i] > v.b[8 * h + i] ? x->b[8 * h + i] - v.b[8 * h + i] : v.b[8 * h + i] - x->b[8 * h + i]); r.q[h] = s; } break;
    default: return 0;
    }
    *x = r;
    return 1;
}

/* 0F 38 xx and 0F 3A xx: the SSSE3/SSE4.1 forms (cpuid doesn't offer them, but library code may still have them) */
static int op_0f38(DX* d, uint8_t esc, int sz)
{
    uint8_t op = fetch8(d), mrm = fetch8(d);
    int reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1);
    Modrm m;
    decode_modrm(d, mrm, &m);
    XMM v, r, *x = xr(d, reg);
    if (esc == 0x38 && d->rep == 0xF2 && (op == 0xF0 || op == 0xF1)) {      /* crc32 (CRC-32C) */
        int n = op == 0xF0 ? 1 : (d->rex & 8) ? 8 : d->opsz ? 2 : 4;
        uint64_t src = rd_rm(d, &m, n, 0);
        uint32_t crc = (uint32_t)d->c->r[reg];
        for (int k = 0; k < n; k++) {
            crc ^= (uint8_t)(src >> (8 * k));
            for (int b = 0; b < 8; b++) crc = (crc & 1) ? (crc >> 1) ^ 0x82F63B78u : crc >> 1;
        }
        d->c->r[reg] = crc;
        return 1;
    }
    if (!d->opsz || d->rep) return 0;
    if (esc == 0x38) {
        if ((op >= 0x20 && op <= 0x25) || (op >= 0x30 && op <= 0x35)) {      /* pmovsx / pmovzx */
            int k = op & 7, sx = op < 0x30;
            static const int from[6] = {1, 1, 1, 2, 2, 4}, to[6] = {2, 4, 8, 4, 8, 8};
            int f = from[k], t = to[k], n = 16 / t;
            rd_xmm_m(d, &m, &v, n * f);
            memset(&r, 0, 16);
            for (int i = 0; i < n; i++) {
                uint64_t e = 0; memcpy(&e, v.b + i * f, f);
                if (sx) e = (uint64_t)sext(e, f);
                memcpy(r.b + i * t, &e, t);
            }
            *x = r;
            return 1;
        }
        rd_xmm_m(d, &m, &v, 16);
        r = *x;
        switch (op) {
        case 0x00: for (int i = 0; i < 16; i++) r.b[i] = (v.b[i] & 0x80) ? 0 : x->b[v.b[i] & 15]; break;   /* pshufb */
        case 0x01: for (int i = 0; i < 4; i++) { r.w[i] = x->w[2 * i] + x->w[2 * i + 1]; r.w[4 + i] = v.w[2 * i] + v.w[2 * i + 1]; } break;   /* phaddw */
        case 0x02: for (int i = 0; i < 2; i++) { r.d[i] = x->d[2 * i] + x->d[2 * i + 1]; r.d[2 + i] = v.d[2 * i] + v.d[2 * i + 1]; } break;   /* phaddd */
        case 0x04: for (int i = 0; i < 8; i++) r.sw[i] = ss16(x->b[2 * i] * v.sb[2 * i] + x->b[2 * i + 1] * v.sb[2 * i + 1]); break;          /* pmaddubsw */
        case 0x08: for (int i = 0; i < 16; i++) r.sb[i] = v.sb[i] < 0 ? (int8_t)-x->sb[i] : v.sb[i] ? x->sb[i] : 0; break;                    /* psign */
        case 0x09: for (int i = 0; i < 8; i++) r.sw[i] = v.sw[i] < 0 ? (int16_t)-x->sw[i] : v.sw[i] ? x->sw[i] : 0; break;
        case 0x0A: for (int i = 0; i < 4; i++) r.sd[i] = v.sd[i] < 0 ? (int32_t)(0u - x->d[i]) : v.sd[i] ? x->sd[i] : 0; break;
        case 0x0B: for (int i = 0; i < 8; i++) r.sw[i] = (int16_t)((((int32_t)x->sw[i] * v.sw[i]) + 0x4000) >> 15); break;                  /* pmulhrsw */
        case 0x10: for (int i = 0; i < 16; i++) if (d->c->x[0].b[i] & 0x80) r.b[i] = v.b[i]; break;                                          /* pblendvb */
        case 0x14: for (int i = 0; i < 4; i++) if (d->c->x[0].d[i] >> 31) r.d[i] = v.d[i]; break;                                            /* blendvps */
        case 0x15: for (int i = 0; i < 2; i++) if (d->c->x[0].q[i] >> 63) r.q[i] = v.q[i]; break;                                            /* blendvpd */
        case 0x1C: for (int i = 0; i < 16; i++) r.b[i] = (uint8_t)(v.sb[i] < 0 ? -v.sb[i] : v.sb[i]); break;                                 /* pabs */
        case 0x1D: for (int i = 0; i < 8; i++) r.w[i] = (uint16_t)(v.sw[i] < 0 ? -v.sw[i] : v.sw[i]); break;
        case 0x1E: for (int i = 0; i < 4; i++) r.d[i] = v.sd[i] < 0 ? 0u - v.d[i] : v.d[i]; break;
        case 0x28: for (int i = 0; i < 2; i++) r.sq[i] = (int64_t)x->sd[2 * i] * v.sd[2 * i]; break;                                         /* pmuldq */
        case 0x2B: for (int i = 0; i < 4; i++) { r.w[i] = us16(x->sd[i] < 0 ? 0 : x->sd[i] > 65535 ? 65535 : x->sd[i]);                       /* packusdw */
                                                 r.w[4 + i] = us16(v.sd[i] < 0 ? 0 : v.sd[i] > 65535 ? 65535 : v.sd[i]); } break;
        case 0x29: for (int i = 0; i < 2; i++) r.q[i] = x->q[i] == v.q[i] ? ~0ull : 0; break;               /* pcmpeqq */
        case 0x37: for (int i = 0; i < 2; i++) r.q[i] = x->sq[i] > v.sq[i] ? ~0ull : 0; break;              /* pcmpgtq */
        case 0x38: for (int i = 0; i < 16; i++) r.sb[i] = x->sb[i] < v.sb[i] ? x->sb[i] : v.sb[i]; break;   /* pminsb */
        case 0x39: for (int i = 0; i < 4; i++) r.sd[i] = x->sd[i] < v.sd[i] ? x->sd[i] : v.sd[i]; break;    /* pminsd */
        case 0x3A: for (int i = 0; i < 8; i++) r.w[i] = x->w[i] < v.w[i] ? x->w[i] : v.w[i]; break;         /* pminuw */
        case 0x3B: for (int i = 0; i < 4; i++) r.d[i] = x->d[i] < v.d[i] ? x->d[i] : v.d[i]; break;         /* pminud */
        case 0x3C: for (int i = 0; i < 16; i++) r.sb[i] = x->sb[i] > v.sb[i] ? x->sb[i] : v.sb[i]; break;   /* pmaxsb */
        case 0x3D: for (int i = 0; i < 4; i++) r.sd[i] = x->sd[i] > v.sd[i] ? x->sd[i] : v.sd[i]; break;    /* pmaxsd */
        case 0x3E: for (int i = 0; i < 8; i++) r.w[i] = x->w[i] > v.w[i] ? x->w[i] : v.w[i]; break;         /* pmaxuw */
        case 0x3F: for (int i = 0; i < 4; i++) r.d[i] = x->d[i] > v.d[i] ? x->d[i] : v.d[i]; break;         /* pmaxud */
        case 0x40: for (int i = 0; i < 4; i++) r.d[i] = x->d[i] * v.d[i]; break;                            /* pmulld */
        case 0x17: { int z = !(x->q[0] & v.q[0]) && !(x->q[1] & v.q[1]), cc = !(~x->q[0] & v.q[0]) && !(~x->q[1] & v.q[1]);   /* ptest */
                     d->f.zf = z; d->f.cf = cc; d->f.of = d->f.sf = d->f.pf = 0; return 1; }
        default: return 0;
        }
        *x = r;
        return 1;
    }
    uint8_t imm = fetch8(d);
    switch (op) {
    case 0x20: x->b[imm & 15] = (uint8_t)rd_rm(d, &m, 1, 0); return 1;                                      /* pinsrb */
    case 0x22: if (d->rex & 8) x->q[imm & 1] = rd_rm(d, &m, 8, 0); else x->d[imm & 3] = (uint32_t)rd_rm(d, &m, 4, 0); return 1;   /* pinsrd/q */
    case 0x14: wr_rm(d, &m, m.is_reg ? 4 : 1, x->b[imm & 15]); return 1;                                   /* pextrb */
    case 0x16: if (d->rex & 8) wr_rm(d, &m, 8, x->q[imm & 1]); else wr_rm(d, &m, 4, x->d[imm & 3]); return 1;   /* pextrd/q */
    case 0x0F: {                                                                                              /* palignr */
        rd_xmm_m(d, &m, &v, 16);
        uint8_t t[32]; memcpy(t, v.b, 16); memcpy(t + 16, x->b, 16);
        for (int i = 0; i < 16; i++) x->b[i] = i + imm < 32 ? t[i + imm] : 0;
        return 1;
    }
    case 0x08: case 0x09: {                                                                                   /* roundps/pd */
        rd_xmm_m(d, &m, &v, 16);
        int mode = (imm & 4) ? 0 : imm & 3;
        for (int k = 0; k < (op == 0x09 ? 2 : 4); k++) {
            double s = op == 0x09 ? v.g[k] : v.f[k], o = mode == 0 ? nearbyint(s) : mode == 1 ? floor(s) : mode == 2 ? ceil(s) : trunc(s);
            if (op == 0x09) x->g[k] = o; else x->f[k] = (float)o;
        }
        return 1;
    }
    case 0x40: {                                                                                              /* dpps */
        rd_xmm_m(d, &m, &v, 16);
        float pr[4];
        for (int k = 0; k < 4; k++) pr[k] = (imm & (0x10 << k)) ? x->f[k] * v.f[k] : 0.0f;
        float sum = (pr[0] + pr[1]) + (pr[2] + pr[3]);          /* the CPU's order: pairs, then their sum */
        for (int k = 0; k < 4; k++) x->f[k] = (imm & (1 << k)) ? sum : 0.0f;
        return 1;
    }
    case 0x41: {                                                                                              /* dppd */
        rd_xmm_m(d, &m, &v, 16);
        double sum = 0;
        for (int k = 0; k < 2; k++) if (imm & (0x10 << k)) sum += x->g[k] * v.g[k];
        for (int k = 0; k < 2; k++) x->g[k] = (imm & (1 << k)) ? sum : 0.0;
        return 1;
    }
    case 0x0C: rd_xmm_m(d, &m, &v, 16); for (int k = 0; k < 4; k++) if (imm & (1 << k)) x->d[k] = v.d[k]; return 1;   /* blendps */
    case 0x0D: rd_xmm_m(d, &m, &v, 16); for (int k = 0; k < 2; k++) if (imm & (1 << k)) x->q[k] = v.q[k]; return 1;   /* blendpd */
    case 0x17: wr_rm(d, &m, 4, x->d[imm & 3]); return 1;                                                      /* extractps */
    case 0x21: {                                                                                              /* insertps */
        uint32_t e;
        if (m.is_reg) e = xr(d, m.reg)->d[(imm >> 6) & 3]; else e = (uint32_t)rd_rm(d, &m, 4, 0);
        x->d[(imm >> 4) & 3] = e;
        for (int k = 0; k < 4; k++) if (imm & (1 << k)) x->d[k] = 0;
        return 1;
    }
    case 0x0A: case 0x0B: {                                                                                   /* roundss/sd */
        rd_xmm_m(d, &m, &v, op == 0x0B ? 8 : 4);
        int mode = (imm & 4) ? 0 : imm & 3;
        double s = op == 0x0B ? v.g[0] : v.f[0], o = mode == 0 ? nearbyint(s) : mode == 1 ? floor(s) : mode == 2 ? ceil(s) : trunc(s);
        if (op == 0x0B) x->g[0] = o; else x->f[0] = (float)o;
        return 1;
    }
    }
    (void)sz;
    return 0;
}


/* ---- x87: Mono's JIT uses it for some math (sin, cos, sqrt, tan, atan, remainder...), setjmp saves its control word.
   The registers hold doubles (not 80-bit), which is what that code computes in. One stack per thread */
typedef struct { CPU* c; double st[8]; int top; uint16_t cw, sw; } X87;
static X87 x87s[256];
static X87* x87_of(CPU* c)
{
    unsigned k = (unsigned)(((uintptr_t)c >> 4) * 2654435761u) & 255;
    for (unsigned j = 0; j < 256; j++, k = (k + 1) & 255) {
        if (x87s[k].c == c) return &x87s[k];
        if (!x87s[k].c) { x87s[k].c = c; x87s[k].cw = 0x27F; return &x87s[k]; }
    }
    return &x87s[0];
}
#define FST(i) (x->st[(x->top + (i)) & 7])
static void x87_push(X87* x, double v) { x->top = (x->top - 1) & 7; x->st[x->top] = v; }
static double x87_pop(X87* x) { double v = x->st[x->top]; x->top = (x->top + 1) & 7; return v; }
static uint16_t x87_sw(X87* x) { return (uint16_t)((x->sw & ~0x3800) | ((x->top & 7) << 11)); }
static void x87_cmp(X87* x, double a, double b)          /* C3 C2 C0, like fcom */
{
    x->sw &= ~0x4500;
    if (isnan(a) || isnan(b)) x->sw |= 0x4500; else if (a < b) x->sw |= 0x100; else if (a == b) x->sw |= 0x4000;
}
static void x87_comi(DX* d, double a, double b)          /* fcomi / fucomi: into ZF PF CF */
{
    d->f.of = d->f.sf = 0;
    if (isnan(a) || isnan(b)) d->f.zf = d->f.pf = d->f.cf = 1;
    else { d->f.pf = 0; d->f.zf = a == b; d->f.cf = a < b; }
}
static double x87_round(X87* x, double v)
{
    switch ((x->cw >> 10) & 3) { case 0: return nearbyint(v); case 1: return floor(v); case 2: return ceil(v); default: return trunc(v); }
}
static double x87_arith(int sub, double a, double b)      /* D8 sub-opcodes: st0 = st0 op src */
{
    switch (sub) { case 0: return a + b; case 1: return a * b; case 4: return a - b; case 5: return b - a; case 6: return a / b; default: return b / a; }
}
static double ld80(uint64_t a)
{
    uint64_t mant = LD64(a);
    uint16_t se = (uint16_t)LD16(a + 8);
    int e = se & 0x7FFF, sgn = se >> 15;
    double v;
    if (!e && !mant) v = 0;
    else if (e == 0x7FFF) v = (mant << 1) ? NAN : INFINITY;
    else v = ldexp((double)mant, e - 16383 - 63);
    return sgn ? -v : v;
}
static void st80(uint64_t a, double v)
{
    uint64_t mant = 0;
    int e = 0, sgn = signbit(v) ? 1 : 0;
    if (sgn) v = -v;
    if (isnan(v)) { e = 0x7FFF; mant = 0xC000000000000000ull; }
    else if (isinf(v)) { e = 0x7FFF; mant = 0x8000000000000000ull; }
    else if (v != 0) { int ex; double f = frexp(v, &ex); mant = (uint64_t)ldexp(f, 64); e = ex - 1 + 16383; }
    ST64(a, mant);
    ST16(a + 8, (uint64_t)(e | (sgn << 15)));
}
static int64_t x87_int(double v, int bits)                /* out-of-range conversions give the "integer indefinite" */
{
    double lim = ldexp(1.0, bits - 1);
    if (isnan(v) || v >= lim || v < -lim) return bits == 64 ? INT64_MIN : bits == 32 ? INT32_MIN : INT16_MIN;
    return (int64_t)v;
}
static int x87_op(DX* d, uint8_t op)
{
    X87* x = x87_of(d->c);
    uint8_t mrm = fetch8(d);
    int sub = (mrm >> 3) & 7, i = mrm & 7;
    Modrm m;
    if (mrm < 0xC0) {
        decode_modrm(d, mrm, &m);
        uint64_t a = ea_of(d, &m, 0) + segbase(d, m.seg);
        switch (op) {
        case 0xD8: case 0xDC: case 0xDA: case 0xDE: {    /* arithmetic/compare with m32fp, m64fp, m32int, m16int */
            double v;
            if (op == 0xD8) { uint32_t u = (uint32_t)LD32(a); float f; memcpy(&f, &u, 4); v = f; }
            else if (op == 0xDC) { uint64_t r = LD64(a); memcpy(&v, &r, 8); }
            else if (op == 0xDA) v = (int32_t)LD32(a);
            else v = (int16_t)LD16(a);
            if (sub == 2 || sub == 3) { x87_cmp(x, FST(0), v); if (sub == 3) x87_pop(x); return 1; }
            FST(0) = x87_arith(sub, FST(0), v);
            return 1;
        }
        case 0xD9:
            if (sub == 0) { uint32_t u = (uint32_t)LD32(a); float f; memcpy(&f, &u, 4); x87_push(x, f); return 1; }
            if (sub == 2 || sub == 3) { float f = (float)FST(0); uint32_t u; memcpy(&u, &f, 4); ST32(a, u); if (sub == 3) x87_pop(x); return 1; }
            if (sub == 4) return 1;                                   /* fldenv: nothing kept */
            if (sub == 5) { x->cw = (uint16_t)LD16(a); return 1; }
            if (sub == 6) { for (int k = 0; k < 28; k++) ST8(a + k, 0); ST16(a, x->cw); ST16(a + 4, x87_sw(x)); ST16(a + 8, 0xFFFF); return 1; }   /* fnstenv */
            if (sub == 7) { ST16(a, x->cw); return 1; }
            return 0;
        case 0xDD:
            if (sub == 0) { uint64_t r = LD64(a); double v; memcpy(&v, &r, 8); x87_push(x, v); return 1; }
            if (sub == 1) { ST64(a, (uint64_t)x87_int(trunc(FST(0)), 64)); x87_pop(x); return 1; }   /* fisttp m64 */
            if (sub == 2 || sub == 3) { double v = FST(0); uint64_t r; memcpy(&r, &v, 8); ST64(a, r); if (sub == 3) x87_pop(x); return 1; }
            if (sub == 7) { ST16(a, x87_sw(x)); return 1; }
            return 0;
        case 0xDB:
            if (sub == 0) { x87_push(x, (int32_t)LD32(a)); return 1; }
            if (sub == 1) { ST32(a, (uint64_t)x87_int(trunc(FST(0)), 32)); x87_pop(x); return 1; }
            if (sub == 2 || sub == 3) { ST32(a, (uint64_t)x87_int(x87_round(x, FST(0)), 32)); if (sub == 3) x87_pop(x); return 1; }
            if (sub == 5) { x87_push(x, ld80(a)); return 1; }
            if (sub == 7) { st80(a, FST(0)); x87_pop(x); return 1; }
            return 0;
        case 0xDF:
            if (sub == 0) { x87_push(x, (int16_t)LD16(a)); return 1; }
            if (sub == 1) { ST16(a, (uint64_t)x87_int(trunc(FST(0)), 16)); x87_pop(x); return 1; }
            if (sub == 2 || sub == 3) { ST16(a, (uint64_t)x87_int(x87_round(x, FST(0)), 16)); if (sub == 3) x87_pop(x); return 1; }
            if (sub == 5) { x87_push(x, (double)(int64_t)LD64(a)); return 1; }
            if (sub == 7) { ST64(a, (uint64_t)x87_int(x87_round(x, FST(0)), 64)); x87_pop(x); return 1; }
            return 0;
        }
        return 0;
    }
    switch (op) {
    case 0xD8:                                                    /* st0 = st0 op st(i); fcom/fcomp */
        if (sub == 2 || sub == 3) { x87_cmp(x, FST(0), FST(i)); if (sub == 3) x87_pop(x); return 1; }
        FST(0) = x87_arith(sub, FST(0), FST(i));
        return 1;
    case 0xDC: case 0xDE: {                                       /* st(i) = st(i) op st0 (sub/div reversed in these forms) */
        if (op == 0xDE && mrm == 0xD9) { x87_cmp(x, FST(0), FST(1)); x87_pop(x); x87_pop(x); return 1; }   /* fcompp */
        if (sub == 2 || sub == 3) { x87_cmp(x, FST(0), FST(i)); if (sub == 3 || op == 0xDE) x87_pop(x); return 1; }
        double a = FST(i), b = FST(0), r;
        switch (sub) { case 0: r = a + b; break; case 1: r = a * b; break; case 4: r = b - a; break; case 5: r = a - b; break; case 6: r = b / a; break; default: r = a / b; }
        FST(i) = r;
        if (op == 0xDE) x87_pop(x);
        return 1;
    }
    case 0xD9:
        if (sub == 0) { double v = FST(i); x87_push(x, v); return 1; }               /* fld st(i) */
        if (sub == 1) { double t = FST(0); FST(0) = FST(i); FST(i) = t; return 1; }  /* fxch */
        switch (mrm) {
        case 0xD0: return 1;                                                         /* fnop */
        case 0xE0: FST(0) = -FST(0); return 1;
        case 0xE1: FST(0) = fabs(FST(0)); return 1;
        case 0xE4: x87_cmp(x, FST(0), 0.0); return 1;
        case 0xE5: {                                                                 /* fxam */
            double v = FST(0);
            x->sw &= ~0x4700;
            if (signbit(v)) x->sw |= 0x200;
            if (isnan(v)) x->sw |= 0x100; else if (isinf(v)) x->sw |= 0x500; else if (v == 0) x->sw |= 0x4000; else x->sw |= 0x400;
            return 1;
        }
        case 0xE8: x87_push(x, 1.0); return 1;
        case 0xE9: x87_push(x, 3.321928094887362347870); return 1;
        case 0xEA: x87_push(x, 1.442695040888963407360); return 1;
        case 0xEB: x87_push(x, 3.141592653589793238463); return 1;
        case 0xEC: x87_push(x, 0.301029995663981195214); return 1;
        case 0xED: x87_push(x, 0.693147180559945309417); return 1;
        case 0xEE: x87_push(x, 0.0); return 1;
        case 0xF0: FST(0) = exp2(FST(0)) - 1; return 1;
        case 0xF1: { double v = FST(0); x87_pop(x); FST(0) = FST(0) * log2(v); return 1; }        /* fyl2x */
        case 0xF2: FST(0) = tan(FST(0)); x->sw &= ~0x400; x87_push(x, 1.0); return 1;             /* fptan */
        case 0xF3: { double v = FST(0); x87_pop(x); FST(0) = atan2(FST(0), v); return 1; }        /* fpatan */
        case 0xF4: { int e; double f = frexp(FST(0), &e); FST(0) = e - 1; x87_push(x, f * 2); return 1; }   /* fxtract */
        case 0xF5: case 0xF8: {                                                                   /* fprem1 / fprem */
            double a = FST(0), b = FST(1), q = mrm == 0xF8 ? trunc(a / b) : nearbyint(a / b);
            FST(0) = mrm == 0xF8 ? fmod(a, b) : remainder(a, b);
            uint64_t qi = isnan(q) || isinf(q) ? 0 : (uint64_t)fmod(fabs(q), 8.0);
            x->sw &= ~0x4700;                                    /* done in one go: C2 clear; C0 C3 C1 = quotient bits 2 1 0 */
            if (qi & 4) x->sw |= 0x100;
            if (qi & 2) x->sw |= 0x4000;
            if (qi & 1) x->sw |= 0x200;
            return 1;
        }
        case 0xF6: x->top = (x->top - 1) & 7; return 1;
        case 0xF7: x->top = (x->top + 1) & 7; return 1;
        case 0xF9: { double v = FST(0); x87_pop(x); FST(0) = FST(0) * log2(v + 1); return 1; }    /* fyl2xp1 */
        case 0xFA: FST(0) = sqrt(FST(0)); return 1;
        case 0xFB: { double v = FST(0); FST(0) = sin(v); x->sw &= ~0x400; x87_push(x, cos(v)); return 1; }   /* fsincos */
        case 0xFC: FST(0) = x87_round(x, FST(0)); return 1;
        case 0xFD: FST(0) = ldexp(FST(0), (int)trunc(FST(1))); return 1;
        case 0xFE: FST(0) = sin(FST(0)); x->sw &= ~0x400; return 1;
        case 0xFF: FST(0) = cos(FST(0)); x->sw &= ~0x400; return 1;
        }
        return 0;
    case 0xDD:
        if (sub == 0) return 1;                                                      /* ffree */
        if (sub == 2) { FST(i) = FST(0); return 1; }                                 /* fst st(i) */
        if (sub == 3) { FST(i) = FST(0); x87_pop(x); return 1; }                     /* fstp st(i) */
        if (sub == 4 || sub == 5) { x87_cmp(x, FST(0), FST(i)); if (sub == 5) x87_pop(x); return 1; }   /* fucom(p) */
        return 0;
    case 0xDA:
        if (mrm == 0xE9) { x87_cmp(x, FST(0), FST(1)); x87_pop(x); x87_pop(x); return 1; }   /* fucompp */
        if (sub < 4) {                                                               /* fcmovb / e / be / u */
            int c = sub == 0 ? d->f.cf : sub == 1 ? d->f.zf : sub == 2 ? (d->f.cf || d->f.zf) : d->f.pf;
            if (c) FST(0) = FST(i);
            return 1;
        }
        return 0;
    case 0xDB:
        if (mrm == 0xE2) { x->sw &= 0x3800; return 1; }                              /* fnclex */
        if (mrm == 0xE3) { x->top = 0; x->sw = 0; x->cw = 0x37F; return 1; }         /* fninit */
        if (sub < 4) {                                                               /* fcmovnb / ne / nbe / nu */
            int c = sub == 0 ? !d->f.cf : sub == 1 ? !d->f.zf : sub == 2 ? !(d->f.cf || d->f.zf) : !d->f.pf;
            if (c) FST(0) = FST(i);
            return 1;
        }
        if (sub == 5 || sub == 6) { x87_comi(d, FST(0), FST(i)); return 1; }        /* fucomi / fcomi */
        return 0;
    case 0xDF:
        if (mrm == 0xE0) { sreg(d, 0, 2, x87_sw(x)); return 1; }                     /* fnstsw ax */
        if (sub == 0) { x87_pop(x); return 1; }                                      /* ffreep */
        if (sub == 5 || sub == 6) { x87_comi(d, FST(0), FST(i)); x87_pop(x); return 1; }   /* fucomip / fcomip */
        return 0;
    }
    return 0;
}
#undef FST

/* 0F xx with prefixes already read; returns 0 if not handled */
static int op_0f(DX* d, uint64_t at, uint8_t op, int sz)
{
    CPU* c = d->c;
    Modrm m;
    int pre = d->rep;            /* 0, 0xF3 or 0xF2 */
    int p66 = d->opsz;
    if (op >= 0x80 && op <= 0x8F) { int32_t rel = (int32_t)fetch32(d); if (cond(d, op & 15)) { d->ip += (int64_t)rel; BACKEDGE(d, d->ip, at); } return 1; }
    if (op >= 0x90 && op <= 0x9F) { decode_modrm(d, fetch8(d), &m); wr_rm(d, &m, 1, cond(d, op & 15)); return 1; }
    if (op >= 0x40 && op <= 0x4F) {
        uint8_t mrm = fetch8(d); int reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1);
        decode_modrm(d, mrm, &m);
        uint64_t v = rd_rm(d, &m, sz, 0);
        if (cond(d, op & 15)) sreg(d, reg, sz, v); else if (sz == 4) sreg(d, reg, 4, greg(d, reg, 4));
        return 1;
    }
    uint8_t mrm;
    int reg;
    switch (op) {
    case 0x05: case 0x0B: return 0;
    case 0x1F: case 0x18: case 0x0D: mrm = fetch8(d); decode_modrm(d, mrm, &m); return 1;      /* nop r/m, prefetch */
    case 0xA2: {                                                                                 /* cpuid: an SSE2-era CPU */
        uint32_t leaf = (uint32_t)c->r[0];
        c->r[0] = c->r[1] = c->r[2] = c->r[3] = 0;
        if (leaf == 0) { c->r[0] = 1; c->r[3] = 0x756E6547; c->r[2] = 0x49656E69; c->r[1] = 0x6C65746E; }   /* GenuineIntel */
        else if (leaf == 1) { c->r[0] = 0x000306A9; c->r[1] = 0x00000001; c->r[2] = 0x078BFBFF; }          /* SSE3; SSE2 in edx */
        return 1;
    }
    case 0xB6: case 0xB7: case 0xBE: case 0xBF: {                                                /* movzx, movsx */
        mrm = fetch8(d); reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1); decode_modrm(d, mrm, &m);
        int ss = (op & 1) ? 2 : 1;
        uint64_t v = rd_rm(d, &m, ss, 0);
        sreg(d, reg, sz, op >= 0xBE ? (uint64_t)sext(v, ss) : v);
        return 1;
    }
    case 0xAF: {                                                                                 /* imul r, r/m */
        mrm = fetch8(d); reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1); decode_modrm(d, mrm, &m);
        int64_t a = sext(greg(d, reg, sz), sz), b = sext(rd_rm(d, &m, sz, 0), sz);
        __int128 full = (__int128)a * b;
        int64_t r = sext((uint64_t)(int64_t)full, sz);
        d->f.cf = d->f.of = (__int128)r != full;
        sreg(d, reg, sz, (uint64_t)r);
        return 1;
    }
    case 0xB0: case 0xB1: {                                                                      /* cmpxchg */
        int s = op == 0xB0 ? 1 : sz;
        mrm = fetch8(d); reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1); decode_modrm(d, mrm, &m);
        uint64_t cur = rd_rm(d, &m, s, 0), acc = greg(d, 0, s);
        alu(d, 7, acc, cur, s);
        if (d->f.zf) wr_rm(d, &m, s, greg(d, reg, s)); else sreg(d, 0, s, cur);
        return 1;
    }
    case 0xC0: case 0xC1: {                                                                      /* xadd */
        int s = op == 0xC0 ? 1 : sz;
        mrm = fetch8(d); reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1); decode_modrm(d, mrm, &m);
        uint64_t a = rd_rm(d, &m, s, 0), b = greg(d, reg, s);
        uint64_t r = alu(d, 0, a, b, s);
        sreg(d, reg, s, a);
        wr_rm(d, &m, s, r);
        return 1;
    }
    case 0xA3: case 0xAB: case 0xB3: case 0xBB: case 0xBA: {                                    /* bt, bts, btr, btc */
        mrm = fetch8(d); reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1); decode_modrm(d, mrm, &m);
        int kind = op == 0xBA ? (mrm >> 3) & 7 : op == 0xA3 ? 4 : op == 0xAB ? 5 : op == 0xB3 ? 6 : 7;
        if (kind < 4) return 0;
        uint64_t bit;
        if (op == 0xBA) bit = fetch8(d) & (8 * sz - 1);
        else {
            /* with a register bit offset, a memory operand is a bit string: the offset can reach past the operand */
            int64_t b = sext(greg(d, reg, sz), sz);
            if (!m.is_reg) m.ea += (uint64_t)((b >> (sz == 8 ? 6 : sz == 4 ? 5 : 4)) * sz);
            bit = (uint64_t)b & (8 * sz - 1);
        }
        uint64_t v = rd_rm(d, &m, sz, 0);
        d->f.cf = (int)((v >> bit) & 1);
        if (kind == 4) return 1;
        if (kind == 5) v |= 1ull << bit; else if (kind == 6) v &= ~(1ull << bit); else v ^= 1ull << bit;
        wr_rm(d, &m, sz, v);
        return 1;
    }
    case 0x38: case 0x3A: return op_0f38(d, op, sz);
    case 0xB8: {                                                                                 /* popcnt (F3) */
        if (pre != 0xF3) return 0;
        mrm = fetch8(d); reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1); decode_modrm(d, mrm, &m);
        uint64_t v = rd_rm(d, &m, sz, 0);
        d->f.cf = d->f.of = d->f.sf = d->f.pf = 0; d->f.zf = v == 0;
        sreg(d, reg, sz, (uint64_t)__builtin_popcountll(v));
        return 1;
    }
    case 0xC8: case 0xC9: case 0xCA: case 0xCB: case 0xCC: case 0xCD: case 0xCE: case 0xCF: {     /* bswap */
        int r = (op - 0xC8) | ((d->rex & 1) << 3);
        uint64_t v = c->r[r];
        sreg(d, r, sz, sz == 8 ? __builtin_bswap64(v) : __builtin_bswap32((uint32_t)v));
        return 1;
    }
    case 0xBC: case 0xBD: {                                                                      /* bsf/bsr, tzcnt/lzcnt (F3) */
        mrm = fetch8(d); reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1); decode_modrm(d, mrm, &m);
        uint64_t v = rd_rm(d, &m, sz, 0);
        if (pre == 0xF3) {
            int bits = 8 * sz;
            uint64_t r = !v ? (uint64_t)bits : op == 0xBC ? (uint64_t)__builtin_ctzll(v) : (uint64_t)(__builtin_clzll(v) - (64 - bits));
            d->f.cf = v == 0; d->f.zf = r == 0;
            sreg(d, reg, sz, r);
            return 1;
        }
        d->f.zf = v == 0;
        if (v) sreg(d, reg, sz, op == 0xBC ? (uint64_t)__builtin_ctzll(v) : (uint64_t)(63 - __builtin_clzll(v)));
        return 1;
    }
    case 0xAE: {                                                                                 /* fences, ldmxcsr/stmxcsr */
        mrm = fetch8(d);
        if (mrm >= 0xE8) return 1;
        decode_modrm(d, mrm, &m);
        int sub = (mrm >> 3) & 7;
        if (sub == 2) { c->mxcsr = (uint32_t)rd_rm(d, &m, 4, 0); return 1; }
        if (sub == 3) { wr_rm(d, &m, 4, c->mxcsr); return 1; }
        return 0;
    }
    }
    /* SSE */
    mrm = fetch8(d);
    reg = ((mrm >> 3) & 7) | ((d->rex & 4) << 1);
    decode_modrm(d, mrm, &m);
    XMM v, *x = xr(d, reg);
    int dbl = pre == 0xF2 || (p66 && !pre);
    switch (op) {
    case 0x10: case 0x11: {                       /* movups/movupd/movss/movsd */
        int bytes = pre == 0xF3 ? 4 : pre == 0xF2 ? 8 : 16;
        if (op == 0x10) {
            rd_xmm_m(d, &m, &v, 16);
            if (bytes == 16) *x = v;
            else if (m.is_reg) memcpy(x->b, v.b, bytes);
            else { memset(x, 0, sizeof *x); memcpy(x->b, v.b, bytes); }
        } else wr_xmm_m(d, &m, x, bytes);
        return 1;
    }
    case 0x28: case 0x29: case 0x6F: case 0x7F:   /* movaps/movapd/movdqa/movdqu */
        if (op == 0x28 || op == 0x6F) { rd_xmm_m(d, &m, &v, 16); *x = v; } else wr_xmm_m(d, &m, x, 16);
        return 1;
    case 0x12: case 0x13: case 0x16: case 0x17: { /* movlps/movlpd/movhps/movhpd */
        int hi = op >= 0x16;
        if (op == 0x12 && pre == 0xF2) { rd_xmm_m(d, &m, &v, 8); x->q[0] = x->q[1] = v.q[0]; return 1; }               /* movddup */
        if ((op == 0x12 || op == 0x16) && pre == 0xF3) {                                                                /* movsldup/movshdup */
            rd_xmm_m(d, &m, &v, 16); int o = op == 0x16;
            x->d[0] = x->d[1] = v.d[o]; x->d[2] = x->d[3] = v.d[2 + o]; return 1;
        }
        if (op == 0x12 && m.is_reg) { x->q[0] = xr(d, m.reg)->q[1]; return 1; }                                       /* movhlps */
        if (op & 1) { XMM t = *x; if (hi) memcpy(t.b, x->b + 8, 8); wr_xmm_m(d, &m, &t, 8); }
        else { rd_xmm_m(d, &m, &v, 8); memcpy(x->b + (hi ? 8 : 0), v.b, 8); }
        return 1;
    }
    case 0x6E: {                                  /* movd/movq xmm, r/m */
        uint64_t s = rd_rm(d, &m, (d->rex & 8) ? 8 : 4, 0);
        memset(x, 0, sizeof *x); x->q[0] = s;
        return 1;
    }
    case 0x7E:
        if (pre == 0xF3) { rd_xmm_m(d, &m, &v, 8); memset(x, 0, sizeof *x); x->q[0] = v.q[0]; return 1; }   /* movq xmm, xmm/m64 */
        wr_rm(d, &m, (d->rex & 8) ? 8 : 4, x->q[0]);                                                    /* movd/movq r/m, xmm */
        return 1;
    case 0xD6: { XMM t = *x; if (m.is_reg) { memset(xr(d, m.reg), 0, 16); xr(d, m.reg)->q[0] = t.q[0]; } else wr_xmm_m(d, &m, &t, 8); return 1; }
    case 0x2A: {                                  /* cvtsi2ss/sd */
        int64_t s = sext(rd_rm(d, &m, (d->rex & 8) ? 8 : 4, 0), (d->rex & 8) ? 8 : 4);
        if (pre == 0xF2) x->g[0] = (double)s; else x->f[0] = (float)s;
        return 1;
    }
    case 0x2C: case 0x2D: {                       /* cvt(t)ss/sd2si */
        rd_xmm_m(d, &m, &v, 8);
        double s = pre == 0xF2 ? v.g[0] : v.f[0];
        if (op == 0x2D) s = nearbyint(s);
        int w = (d->rex & 8) ? 8 : 4;
        uint64_t r = (isnan(s) || s >= (w == 8 ? 9.2233720368547758e18 : 2147483648.0) || s < (w == 8 ? -9.2233720368547758e18 : -2147483648.0))
                         ? (w == 8 ? 0x8000000000000000ull : 0x80000000ull) : (uint64_t)(int64_t)s;
        sreg(d, reg, w, r);
        return 1;
    }
    case 0x2E: case 0x2F:                         /* ucomiss/sd, comiss/sd */
        rd_xmm_m(d, &m, &v, 8);
        if (p66) fl_ucomi(d, x->g[0], v.g[0]); else fl_ucomi(d, x->f[0], v.f[0]);
        return 1;
    case 0x5A:                                    /* cvtss2sd / cvtsd2ss / cvtps2pd / cvtpd2ps */
        if (pre == 0xF3) { rd_xmm_m(d, &m, &v, 4); x->g[0] = v.f[0]; }
        else if (pre == 0xF2) { rd_xmm_m(d, &m, &v, 8); x->f[0] = (float)v.g[0]; }
        else if (p66) { rd_xmm_m(d, &m, &v, 16); x->f[0] = (float)v.g[0]; x->f[1] = (float)v.g[1]; x->q[1] = 0; }
        else { rd_xmm_m(d, &m, &v, 8); x->g[0] = v.f[0]; x->g[1] = v.f[1]; }
        return 1;
    case 0x5B:                                    /* cvtdq2ps / cvtps2dq / cvttps2dq */
        rd_xmm_m(d, &m, &v, 16);
        for (int i = 0; i < 4; i++) {
            if (!p66 && !pre) x->f[i] = (float)v.sd[i];
            else x->d[i] = cvt_i32(p66 ? nearbyint(v.f[i]) : v.f[i]);
        }
        return 1;
    case 0xE6:                                    /* cvtdq2pd / cvtpd2dq / cvttpd2dq */
        if (pre == 0xF3) { rd_xmm_m(d, &m, &v, 8); x->g[0] = v.sd[0]; x->g[1] = v.sd[1]; return 1; }
        if (!pre && !p66) return 0;
        rd_xmm_m(d, &m, &v, 16);
        x->d[0] = cvt_i32(pre == 0xF2 ? nearbyint(v.g[0]) : v.g[0]);
        x->d[1] = cvt_i32(pre == 0xF2 ? nearbyint(v.g[1]) : v.g[1]);
        x->q[1] = 0;
        return 1;
    case 0x51: case 0x58: case 0x59: case 0x5C: case 0x5D: case 0x5E: case 0x5F: {
        if (!pre) {                               /* packed */
            rd_xmm_m(d, &m, &v, 16);
            if (p66) for (int i = 0; i < 2; i++) x->g[i] = fop_d(op, x->g[i], v.g[i]);
            else for (int i = 0; i < 4; i++) x->f[i] = fop_f(op, x->f[i], v.f[i]);
            return 1;
        }
        rd_xmm_m(d, &m, &v, pre == 0xF2 ? 8 : 4);
        if (pre == 0xF2) x->g[0] = fop_d(op, x->g[0], v.g[0]);
        else x->f[0] = fop_f(op, x->f[0], v.f[0]);
        return 1;
    }
    case 0x54: case 0x55: case 0x56: case 0x57: case 0xEF: case 0xDB: case 0xEB: case 0xDF: {   /* and/andn/or/xor (ps/pd), pxor/pand/por/pandn */
        rd_xmm_m(d, &m, &v, 16);
        for (int i = 0; i < 2; i++) {
            uint64_t a = x->q[i], b = v.q[i];
            x->q[i] = (op == 0x54 || op == 0xDB) ? a & b : (op == 0x55 || op == 0xDF) ? ~a & b : (op == 0x56 || op == 0xEB) ? a | b : a ^ b;
        }
        return 1;
    }
    case 0x15: {                                  /* unpckhps/unpckhpd */
        rd_xmm_m(d, &m, &v, 16);
        XMM r;
        if (p66) { r.q[0] = x->q[1]; r.q[1] = v.q[1]; }
        else { r.d[0] = x->d[2]; r.d[1] = v.d[2]; r.d[2] = x->d[3]; r.d[3] = v.d[3]; }
        *x = r;
        return 1;
    }
    case 0x2B: case 0xE7: if (m.is_reg) return 0; wr_xmm_m(d, &m, x, 16); return 1;   /* movntps/pd, movntdq */
    case 0x50: {                                  /* movmskps/pd */
        if (!m.is_reg) return 0;
        XMM* s = xr(d, m.reg);
        sreg(d, reg, 4, p66 ? (s->q[0] >> 63) | ((s->q[1] >> 63) << 1)
                            : (s->d[0] >> 31) | ((s->d[1] >> 31) << 1) | ((s->d[2] >> 31) << 2) | ((s->d[3] >> 31) << 3));
        return 1;
    }
    case 0xC2: {                                  /* cmpps/pd/ss/sd */
        uint8_t imm = fetch8(d) & 7;
        int n = pre == 0xF3 ? 1 : pre == 0xF2 ? 1 : p66 ? 2 : 4, dbl2 = pre == 0xF2 || (p66 && !pre);
        rd_xmm_m(d, &m, &v, pre == 0xF3 ? 4 : pre == 0xF2 ? 8 : 16);
        if (dbl2) for (int i = 0; i < n; i++) x->q[i] = dx_fcmp(x->g[i], v.g[i], imm) ? ~0ull : 0;
        else for (int i = 0; i < n; i++) x->d[i] = dx_fcmp(x->f[i], v.f[i], imm) ? ~0u : 0;
        return 1;
    }
    case 0xC6: {                                  /* shufps/shufpd */
        uint8_t imm = fetch8(d);
        rd_xmm_m(d, &m, &v, 16);
        XMM r;
        if (p66) { r.q[0] = x->q[imm & 1]; r.q[1] = v.q[(imm >> 1) & 1]; }
        else { r.d[0] = x->d[imm & 3]; r.d[1] = x->d[(imm >> 2) & 3]; r.d[2] = v.d[(imm >> 4) & 3]; r.d[3] = v.d[(imm >> 6) & 3]; }
        *x = r;
        return 1;
    }
    case 0x14: { rd_xmm_m(d, &m, &v, 16); if (p66) x->q[1] = v.q[0]; else { XMM r; r.d[0] = x->d[0]; r.d[1] = v.d[0]; r.d[2] = x->d[1]; r.d[3] = v.d[1]; *x = r; } return 1; }
    }
    (void)dbl;
    if (p66 || op == 0x70) return sse_int(d, op, pre, reg, &m, x);
    return 0;
}

static int dyn_run_body(CPU* c, DX* d, uint64_t ip, int depth, DX* parent);
/* Profiling data is diagnostic-only. Avoid updating counters on every dynamic-code frame when profiling is off. */
static int dyn_profile = -1;
static inline int dyn_profile_enabled(void)
{
#ifdef UEW_THREADS
    int value = __atomic_load_n(&dyn_profile, __ATOMIC_RELAXED);
    if (value < 0) {
        int wanted = host_query_flag("hleprof"), expected = -1;
        if (__atomic_compare_exchange_n(&dyn_profile, &expected, wanted, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) value = wanted;
        else value = expected;
    }
    return value;
#else
    if (dyn_profile < 0) dyn_profile = host_query_flag("hleprof");
    return dyn_profile;
#endif
}
/* ?dynhot=1: instructions run per generated function, so the hot C# methods can be found (uew_dynhot() prints the
   top ones by name, through Mono, the next time generated code is entered) */
uint64_t dyn_interp_n;                /* instructions the interpreter ran (?hleprof=1 reports them) */
static int hot_on = -1, hot_want;
static struct { uint64_t start, n; } hot[8192];
static void hot_add(uint64_t start, uint64_t n)
{
    unsigned k = (unsigned)((start * 0x9E3779B97F4A7C15ull) >> 51);
    for (int j = 0; j < 8192; j++, k = (k + 1) & 8191) {
        if (hot[k].start == start) { hot[k].n += n; return; }
        if (!hot[k].start) { hot[k].start = start; hot[k].n = n; return; }
    }
}
void uew_dynhot(void) { hot_want = 1; }
static void hot_dump(CPU* c)
{
    void unity_mono_print_ip(CPU* c, uint64_t ip);
    uint64_t total = 0;
    for (int i = 0; i < 8192; i++) total += hot[i].n;
    host_log("[dynhot] %llu instructions in generated code; the busiest functions:", (unsigned long long)total);
    for (int t = 0; t < 40; t++) {
        int best = -1;
        for (int i = 0; i < 8192; i++) if (hot[i].start && (best < 0 || hot[i].n > hot[best].n)) best = i;
        if (best < 0 || !hot[best].n) break;
        host_log("[dynhot] %5.2f%% %llx", 100.0 * (double)hot[best].n / (double)(total ? total : 1), (unsigned long long)hot[best].start);
        unity_mono_print_ip(c, hot[best].start);
        hot[best].n = 0;
    }
    memset(hot, 0, sizeof hot);
}
/* generated functions that are run natively instead (registered by name from Mono's JIT events, hle_unity.c):
   1 = memset(dest, value, count), 2 = memmove(dest, src, count); arguments in rcx, rdx, r8 */
static struct { uint64_t start; int kind; } natives[64];
void dynx64_native_register(uint64_t start, int kind)
{
    for (int i = 0; i < 64; i++) if (!natives[i].start || natives[i].start == start) { natives[i].start = start; natives[i].kind = kind; return; }
}
static int native_kind(uint64_t ip)
{
    for (int i = 0; i < 64 && natives[i].start; i++) if (natives[i].start == ip) return natives[i].kind;
    return 0;
}
static void run_native(CPU* c, int kind)
{
    uint64_t dst = c->r[1], n = (uint32_t)c->r[8];
    if ((int32_t)c->r[8] > 0) {
        if (kind == 1) memset(G2H(dst), (int)(c->r[2] & 0xFF), (size_t)n);
        else memmove(G2H(dst), G2H(c->r[2]), (size_t)n);
    }
    c->r[4] += 8;                                  /* the ret */
}
static int dyn_run(CPU* c, uint64_t ip, int depth, DX* parent)
{
    { int k = native_kind(ip); if (k) { run_native(c, k); return DONE; } }
    if (hot_on < 0) hot_on = host_query_flag("dynhot");
    if (hot_want && !depth) { hot_want = 0; CPU save = *c; hot_dump(c); *c = save; }
    DX d0 = {0};
    DX** top = dtop_of(c);
    d0.topp = top;
    d0.below = *top;
    *top = &d0;
    int r = dyn_run_body(c, &d0, ip, depth, parent);
    *top = d0.below;
    if (hot_on) hot_add(ip, d0.n);
    if (dyn_profile_enabled()) dyn_interp_n += d0.n;
    return r;
}
/* the interpreted call chain of the thread running on c: each frame's function and where it is now */
void dynx64_chain(CPU* c)
{
    DX* d = *dtop_of(c);
    if (!d) return;
    host_log("[dyn] interpreted call chain (innermost first: function @ current instruction):");
    for (int n = 0; d && n < 80; d = d->below, n++)
        host_log("  %llx @ %llx%s", (unsigned long long)d->start, (unsigned long long)d->ip, d->parent ? "" : "   (entered from translated code)");
}
static int jit_enter(CPU* c, DX* d);
static int jit_tail(CPU* c, DX* d, uint64_t t);
#define JIT_EXIT (-3)                 /* the translation stopped: interpret on from d->ip */
#define JIT_NONE (-4)                 /* no translation for this function (yet) */
static int dyn_run_body(CPU* c, DX* d, uint64_t ip, int depth, DX* parent)
{
    static int col = -1, diag = -1;
    uint64_t prev_at = 0;
    if (d->once == 1) goto stepping;
    if (d->once == 3) { d->once = 0; goto stepping; }   /* carry on interpreting a frame set up elsewhere (jit64) */
    d->c = c;
    d->ip = d->start = ip;
    d->depth = depth;
    d->parent = parent;
#ifdef DYNX64_TEST
    /* the CPU comparison test (tests/dynx64_diff.py) hands flags in and reads them back: EFLAGS bit layout */
    extern uint64_t dynx64_test_flags;
    if (!depth) { uint64_t f = dynx64_test_flags; d->f.cf = f & 1; d->f.pf = (f >> 2) & 1; d->f.zf = (f >> 6) & 1; d->f.sf = (f >> 7) & 1; d->f.of = (f >> 11) & 1; }
#endif
    d->expect = LD64(c->r[4]);
    if (resume_expect) { d->expect = resume_expect; resume_expect = 0; }
    dnote(d->expect, ip, c, depth);
    {
        /* ?dyndump=<hex address>: the code bytes there, the first time it runs (diagnosis) */
        static uint64_t want = ~0ull;
        if (want == ~0ull) want = (uint64_t)host_query_hex("dyndump");
        if (want && ip == want) {
            char hex[3 * 64 + 1];
            for (int row = 0; row < 8; row++) {
                for (int i = 0; i < 64; i++) snprintf(hex + 3 * i, 4, "%02x ", (unsigned)LD8(ip + 64 * row + i));
                host_log("[dyndump] %llx: %s", (unsigned long long)(ip + 64 * row), hex);
            }
            {   /* and the caller's code just before the return address it pushed */
                uint64_t r = d->expect - 32;
                for (int i = 0; i < 48; i++) snprintf(hex + 3 * i, 4, "%02x ", (unsigned)LD8(r + i));
                host_log("[dyndump] caller %llx..%llx: %s", (unsigned long long)r, (unsigned long long)d->expect + 16, hex);
            }
            want = 0;
        }
    }
    {
        /* ?dyntrace=1: every entry into generated code, with the stack pointer and the return address (diagnosis) */
        static int tr = -1, n;
        if (tr < 0) tr = host_query_flag("dyntrace");
        if (tr && n++ < 400) host_log("[dyn] enter %llx depth %d rsp %llx (mod16 %u) ret %llx", (unsigned long long)ip, depth,
                                      (unsigned long long)c->r[4], (unsigned)(c->r[4] & 15), (unsigned long long)LD64(c->r[4]));
    }
    if (depth > 200) { host_log("[dynx64] call depth over 200 at %llx", (unsigned long long)ip); rt_trap(c, ip, "dynamic code recursion"); return DONE; }
    {
        int r = jit_enter(c, d);
        if (r != JIT_NONE && r != JIT_EXIT) return r;
    }
stepping:
    if (col < 0) col = host_query_flag("dyncollect");
    if (diag < 0) diag = host_query_hex("dynbrk") != 0;
    for (;;) {
        if (d->once) { if (d->once == 2) return GOON; d->once = 2; }
        uint64_t at = d->ip;
        d->hd = (uint64_t)(uintptr_t)G2H(at) - at;
        d->n++;
        /* ?dynbrk=<hex>: registers and the 64 bytes at rcx each time that instruction runs (diagnosis, 40 times) */
        if (diag) {
            static uint64_t brk = ~0ull; static int hits;
            if (brk == ~0ull) brk = (uint64_t)host_query_hex("dynbrk");
            /* ?dynbrkq=<reg number + 1>: only when that register isn't a canonical pointer; ?dynbrkm=<reg number + 1>: dump at it */
            static int q = -2, mr = -2;
            if (q == -2) { q = (int)host_query_hex("dynbrkq") - 1; mr = (int)host_query_hex("dynbrkm") - 1; if (mr < 0) mr = 1; }   /* 1-based: 1 = rax */
            int cond_ok = q < 0 || ((c->r[q & 15] >> 47) != 0 && (c->r[q & 15] >> 47) != 0x1FFFF);
            if (brk && at == brk && hits < 40 && cond_ok && (!host_query_flag("dynbrkz") || (c->r[1] >= 0x10000 && !LD64(c->r[1])))) {
                hits++;
                char hex[3 * 64 + 1] = "";
                uint64_t ma = c->r[mr & 15];
                if (ma >= 0x10000) for (int i = 0; i < 64; i++) snprintf(hex + 2 * i, 3, "%02x", (unsigned)LD8(ma + i));
                host_log("[dynbrk] %llx rcx %llx rdx %llx rbx %llx rbp %llx rsi %llx rdi %llx r12 %llx rsp %llx mem: %s", (unsigned long long)at,
                         (unsigned long long)c->r[1], (unsigned long long)c->r[2], (unsigned long long)c->r[3], (unsigned long long)c->r[5],
                         (unsigned long long)c->r[6], (unsigned long long)c->r[7], (unsigned long long)c->r[12], (unsigned long long)c->r[4], hex);
            }
        }
        if (col) { if (prev_at && at > prev_at && at - prev_at <= 15) dyn_collect(prev_at, (int)(at - prev_at)); prev_at = at; }
        if (d->ip >= MEM_SIZE) { rt_trap(c, at, "dynamic code outside memory"); return DONE; }
        d->rex = d->opsz = d->rep = d->seg = d->lock = d->asz = 0;
        uint8_t op;
        for (;;) {
            op = fetch8(d);
            if (op == 0x66) d->opsz = 1;
            else if (op == 0xF2 || op == 0xF3) d->rep = op;
            else if (op == 0x64 || op == 0x65) d->seg = op;
            else if (op == 0xF0) d->lock = 1;
            else if (op == 0x67) d->asz = 1;
            else if (op == 0x2E || op == 0x3E || op == 0x26 || op == 0x36) {}
            else break;
        }
        if ((op & 0xF0) == 0x40) { d->rex = op; op = fetch8(d); }
        int sz = (d->rex & 8) ? 8 : d->opsz ? 2 : 4;
        int rexr = (d->rex & 4) << 1, rexb = (d->rex & 1) << 3;
        Modrm m;
        uint8_t mrm;
        int reg;
        /* add/or/adc/sbb/and/sub/xor/cmp in their six classic forms */
        if (op < 0x40 && (op & 7) < 6) {
            int alu_op = op >> 3, form = op & 7;
            if (form == 4 || form == 5) {
                int s = form == 4 ? 1 : sz;
                uint64_t imm = (uint64_t)sext(fetchn(d, s == 8 ? 4 : s), s == 8 ? 4 : s);
                uint64_t r = alu(d, alu_op, greg(d, 0, s), imm, s);
                if (alu_op != 7) sreg(d, 0, s, r);
                continue;
            }
            int s = (form & 1) ? sz : 1;
            mrm = fetch8(d); reg = ((mrm >> 3) & 7) | rexr; decode_modrm(d, mrm, &m);
            uint64_t a = rd_rm(d, &m, s, 0), b = greg(d, reg, s);
            if (form >= 2) { uint64_t r = alu(d, alu_op, b, a, s); if (alu_op != 7) sreg(d, reg, s, r); }
            else { uint64_t r = alu(d, alu_op, a, b, s); if (alu_op != 7) wr_rm(d, &m, s, r); }
            continue;
        }
        if (op >= 0x50 && op <= 0x57) { push64(d, c->r[(op & 7) | rexb]); continue; }
        if (op >= 0x58 && op <= 0x5F) { c->r[(op & 7) | rexb] = pop64(d); continue; }
        if (op >= 0x70 && op <= 0x7F) { int8_t rel = (int8_t)fetch8(d); if (cond(d, op & 15)) { d->ip += rel; BACKEDGE(d, d->ip, at); } continue; }
        if (op >= 0xB0 && op <= 0xB7) { sreg(d, (op & 7) | rexb, 1, fetch8(d)); continue; }
        if (op >= 0xB8 && op <= 0xBF) { int r = (op & 7) | rexb; sreg(d, r, sz, fetchn(d, sz)); continue; }
        if (op >= 0x91 && op <= 0x97) { int r = (op & 7) | rexb; uint64_t t = greg(d, r, sz); sreg(d, r, sz, greg(d, 0, sz)); sreg(d, 0, sz, t); continue; }
        switch (op) {
        case 0x0F: {
            uint8_t op2 = fetch8(d);
            if (!op_0f(d, at, op2, sz)) { unsupported(d, at, "instruction"); return DONE; }
            continue;
        }
        case 0x63: mrm = fetch8(d); reg = ((mrm >> 3) & 7) | rexr; decode_modrm(d, mrm, &m);
            sreg(d, reg, sz, (uint64_t)sext(rd_rm(d, &m, 4, 0), 4)); continue;
        case 0x68: push64(d, (uint64_t)(int64_t)(int32_t)fetch32(d)); continue;
        case 0x6A: push64(d, (uint64_t)(int64_t)(int8_t)fetch8(d)); continue;
        case 0x69: case 0x6B: {
            mrm = fetch8(d); reg = ((mrm >> 3) & 7) | rexr; decode_modrm(d, mrm, &m);
            int isz = op == 0x6B ? 1 : (sz == 2 ? 2 : 4);
            int64_t a = sext(rd_rm(d, &m, sz, isz), sz);
            int64_t b = sext(fetchn(d, isz), isz);
            __int128 full = (__int128)a * b;
            int64_t r = sext((uint64_t)(int64_t)full, sz);
            d->f.cf = d->f.of = (__int128)r != full;
            sreg(d, reg, sz, (uint64_t)r);
            continue;
        }
        case 0x80: case 0x81: case 0x83: {
            int s = op == 0x80 ? 1 : sz, isz = op == 0x81 ? (s == 2 ? 2 : 4) : 1;
            mrm = fetch8(d); decode_modrm(d, mrm, &m);
            uint64_t a = rd_rm(d, &m, s, isz);
            uint64_t imm = (uint64_t)sext(fetchn(d, isz), isz);
            int sub = (mrm >> 3) & 7;
            uint64_t r = alu(d, sub, a, imm, s);
            if (sub != 7) wr_rm(d, &m, s, r);
            continue;
        }
        case 0x84: case 0x85: {
            int s = op == 0x84 ? 1 : sz;
            mrm = fetch8(d); reg = ((mrm >> 3) & 7) | rexr; decode_modrm(d, mrm, &m);
            fl_logic(d, rd_rm(d, &m, s, 0) & greg(d, reg, s), s);
            continue;
        }
        case 0x86: case 0x87: {
            int s = op == 0x86 ? 1 : sz;
            mrm = fetch8(d); reg = ((mrm >> 3) & 7) | rexr; decode_modrm(d, mrm, &m);
            uint64_t a = rd_rm(d, &m, s, 0), b = greg(d, reg, s);
            wr_rm(d, &m, s, b); sreg(d, reg, s, a);
            continue;
        }
        case 0x88: case 0x89: {
            int s = op == 0x88 ? 1 : sz;
            mrm = fetch8(d); reg = ((mrm >> 3) & 7) | rexr; decode_modrm(d, mrm, &m);
            wr_rm(d, &m, s, greg(d, reg, s));
            continue;
        }
        case 0x8A: case 0x8B: {
            int s = op == 0x8A ? 1 : sz;
            mrm = fetch8(d); reg = ((mrm >> 3) & 7) | rexr; decode_modrm(d, mrm, &m);
            sreg(d, reg, s, rd_rm(d, &m, s, 0));
            continue;
        }
        case 0x8D: mrm = fetch8(d); reg = ((mrm >> 3) & 7) | rexr; decode_modrm(d, mrm, &m);
            sreg(d, reg, sz, ea_of(d, &m, 0)); continue;
        case 0x8F: mrm = fetch8(d); decode_modrm(d, mrm, &m); { uint64_t v = pop64(d); wr_rm(d, &m, 8, v); } continue;
        case 0x90: continue;
        case 0x98: if (sz == 8) c->r[0] = (uint64_t)(int64_t)(int32_t)c->r[0]; else if (sz == 4) c->r[0] = (uint32_t)(int32_t)(int16_t)c->r[0];
            else sreg(d, 0, 2, (uint64_t)(int16_t)(int8_t)c->r[0]); continue;
        case 0x99: if (sz == 8) c->r[2] = (int64_t)c->r[0] < 0 ? ~0ull : 0; else if (sz == 4) c->r[2] = (int32_t)c->r[0] < 0 ? 0xFFFFFFFFull : 0;
            else sreg(d, 2, 2, (int16_t)c->r[0] < 0 ? 0xFFFF : 0); continue;
        case 0x9C: push64(d, 0x202 | d->f.cf | (d->f.pf << 2) | (d->f.zf << 6) | (d->f.sf << 7) | ((uint64_t)d->f.of << 11)); continue;
        case 0x9D: { uint64_t v = pop64(d); d->f.cf = v & 1; d->f.pf = (v >> 2) & 1; d->f.zf = (v >> 6) & 1; d->f.sf = (v >> 7) & 1; d->f.of = (v >> 11) & 1; } continue;
        case 0xA8: case 0xA9: { int s = op == 0xA8 ? 1 : sz; uint64_t imm = (uint64_t)sext(fetchn(d, s == 8 ? 4 : s), s == 8 ? 4 : s); fl_logic(d, greg(d, 0, s) & imm, s); } continue;
        case 0xA4: case 0xA5: case 0xAA: case 0xAB: {             /* movs / stos, with rep */
            int s = (op & 1) ? sz : 1;
            int64_t step = c->df ? -s : s;
            uint64_t n = d->rep ? c->r[1] : 1;
            for (uint64_t i = 0; i < n; i++) {
                if (op <= 0xA5) { stm(d, c->r[7], s, ldm(d, c->r[6], s, 0), 0); c->r[6] += step; }
                else stm(d, c->r[7], s, greg(d, 0, s), 0);
                c->r[7] += step;
            }
            if (d->rep) c->r[1] = 0;
            continue;
        }
        case 0xC0: case 0xC1: case 0xD0: case 0xD1: case 0xD2: case 0xD3: {   /* shifts and rotates */
            int s = (op & 1) ? sz : 1;
            mrm = fetch8(d); decode_modrm(d, mrm, &m);
            int imm_n = (op == 0xC0 || op == 0xC1) ? 1 : 0;
            uint64_t v = rd_rm(d, &m, s, imm_n);
            unsigned cnt = op <= 0xC1 ? fetch8(d) : op <= 0xD1 ? 1 : (unsigned)(c->r[1] & 0xFF);
            cnt &= s == 8 ? 63 : 31;
            /* a 32-bit shift by 0 still writes its register: the upper half becomes 0, as for every 32-bit result */
            if (!cnt) { if (s == 4 && m.is_reg) sreg(d, m.reg, 4, v); continue; }
            int bits = 8 * s, sub = (mrm >> 3) & 7;
            uint64_t mk = mask_of(s), r;
            switch (sub) {
            case 0: r = ((v << (cnt % bits)) | (v >> ((bits - cnt % bits) % bits))) & mk; d->f.cf = r & 1; break;          /* rol */
            case 1: r = ((v >> (cnt % bits)) | (v << ((bits - cnt % bits) % bits))) & mk; d->f.cf = (r >> (bits - 1)) & 1; break; /* ror */
            case 4: case 6: r = (v << cnt) & mk; d->f.cf = (int)((v >> (bits - cnt)) & 1); d->f.zf = r == 0; d->f.sf = (r >> (bits - 1)) & 1; d->f.pf = parity(r); break;
            case 5: r = v >> cnt; d->f.cf = (int)((v >> (cnt - 1)) & 1); d->f.zf = r == 0; d->f.sf = 0; d->f.pf = parity(r); break;
            case 7: r = (uint64_t)(sext(v, s) >> cnt) & mk; d->f.cf = (int)((sext(v, s) >> (cnt - 1)) & 1); d->f.zf = r == 0; d->f.sf = (r >> (bits - 1)) & 1; d->f.pf = parity(r); break;
            default: {                                                   /* rcl / rcr */
                unsigned n = s == 1 ? cnt % 9 : s == 2 ? cnt % 17 : cnt;
                if (!n) { if (s == 4 && m.is_reg) sreg(d, m.reg, 4, v); continue; }
                int cf = d->f.cf, of0 = (int)((v >> (bits - 1)) & 1) ^ cf;
                r = v;
                for (unsigned i = 0; i < n; i++) {
                    int out = sub == 2 ? (int)((r >> (bits - 1)) & 1) : (int)(r & 1);
                    r = sub == 2 ? ((r << 1) | (uint64_t)cf) & mk : (r >> 1) | ((uint64_t)cf << (bits - 1));
                    cf = out;
                }
                d->f.cf = cf;
                if (n == 1) d->f.of = sub == 2 ? (int)((r >> (bits - 1)) & 1) ^ cf : of0;
                wr_rm(d, &m, s, r);
                continue;
            }
            }
            /* OF is defined for 1-bit shifts and rotates */
            if (cnt == 1) {
                int msb = (int)((r >> (bits - 1)) & 1);
                if (sub == 4 || sub == 6 || sub == 0) d->f.of = msb ^ d->f.cf;
                else if (sub == 5) d->f.of = (int)((v >> (bits - 1)) & 1);
                else if (sub == 7) d->f.of = 0;
                else if (sub == 1) d->f.of = msb ^ (int)((r >> (bits - 2)) & 1);
            }
            wr_rm(d, &m, s, r);
            continue;
        }
        case 0xC2: case 0xC3: {
            uint64_t extra = op == 0xC2 ? fetchn(d, 2) : 0;
            uint64_t x = LD64(c->r[4]);
            trace_bad_target("return", d, at, x);
            c->r[4] += 8 + extra;
#ifdef DYNX64_TEST
            if (!depth) { extern uint64_t dynx64_test_flags; dynx64_test_flags = (uint64_t)d->f.cf | ((uint64_t)d->f.pf << 2) | ((uint64_t)d->f.zf << 6) | ((uint64_t)d->f.sf << 7) | ((uint64_t)d->f.of << 11); }
#endif
            int r = do_ret(d, x);
            if (r != GOON) return r;
            /* a ret that is a jump (push target; ret: Mono's trampolines): into lifted code as a tail call, or into
               another function's translation in this frame, as an indirect jmp does */
            if (rt_static_target(x)) { TEST_FLAGS_OUT(); rt_call(c, x); return DONE; }
            if (!d->once) { r = jit_tail(c, d, x); if (r != JIT_NONE && r != JIT_EXIT) return r; }
            continue;
        }
        case 0xC6: case 0xC7: {
            int s = op == 0xC6 ? 1 : sz, isz = s == 8 ? 4 : s;
            mrm = fetch8(d); decode_modrm(d, mrm, &m);
            uint64_t addr = m.is_reg ? 0 : ea_of(d, &m, isz);   /* rip-relative: the immediate follows */
            uint64_t imm = (uint64_t)sext(fetchn(d, isz), isz);
            if (m.is_reg) sreg(d, m.reg, s, imm); else stm(d, addr, s, imm, m.seg);
            continue;
        }
        case 0xC9: c->r[4] = c->r[5]; c->r[5] = pop64(d); continue;   /* leave */
        case 0xCC: host_log("[dynx64] int3 at %llx", (unsigned long long)at); rt_trap(c, at, "breakpoint in dynamic code"); return DONE;
        case 0xE8: { int32_t rel = (int32_t)fetch32(d); int r = do_call(d, d->ip + (int64_t)rel); if (r != GOON) return r; continue; }
        case 0xE9: case 0xEB: {
            int64_t rel = op == 0xE9 ? (int32_t)fetch32(d) : (int8_t)fetch8(d);
            uint64_t t = d->ip + rel;
            trace_bad_target("relative-jump", d, at, t);
            if (rt_static_target(t)) { TEST_FLAGS_OUT(); rt_call(c, t); return DONE; }   /* a tail call into translated code */
            d->ip = t;
            BACKEDGE(d, t, at);
            continue;
        }
        case 0xF6: case 0xF7: {
            int s = op == 0xF6 ? 1 : sz;
            mrm = fetch8(d); decode_modrm(d, mrm, &m);
            int sub = (mrm >> 3) & 7;
            int isz = (sub < 2) ? (s == 8 ? 4 : s) : 0;
            uint64_t v = rd_rm(d, &m, s, isz);
            if (sub < 2) { fl_logic(d, v & (uint64_t)sext(fetchn(d, isz), isz), s); continue; }
            if (sub == 2) { wr_rm(d, &m, s, ~v); continue; }
            if (sub == 3) { wr_rm(d, &m, s, alu(d, 5, 0, v, s)); d->f.cf = v != 0; continue; }
            if (s == 1) {                                                   /* 8-bit forms: ax = al * v, al/ah = ax / v */
                uint8_t al = (uint8_t)c->r[0], b = (uint8_t)v;
                uint16_t ax = (uint16_t)c->r[0];
                if (sub == 4) { uint16_t r = (uint16_t)(al * b); sreg(d, 0, 2, r); d->f.cf = d->f.of = (r >> 8) != 0; continue; }
                if (sub == 5) { int r = (int8_t)al * (int8_t)b; sreg(d, 0, 2, (uint16_t)r); d->f.cf = d->f.of = r != (int8_t)r; continue; }
                if (!b) { rt_trap(c, at, "division by zero in dynamic code"); return DONE; }
                if (sub == 6) { c->r[0] = (c->r[0] & ~0xFFFFull) | (uint8_t)(ax / b) | ((uint64_t)(uint8_t)(ax % b) << 8); continue; }
                int16_t sa = (int16_t)ax; int8_t sb = (int8_t)b;
                c->r[0] = (c->r[0] & ~0xFFFFull) | (uint8_t)(sa / sb) | ((uint64_t)(uint8_t)(sa % sb) << 8);
                continue;
            }
            uint64_t mk = mask_of(s);
            uint64_t a = greg(d, 0, s), hi = greg(d, 2, s);
            if (sub == 4 || sub == 5) {
                __int128 full = sub == 4 ? (__int128)((unsigned __int128)a * (unsigned __int128)(v & mk))
                                         : (__int128)sext(a, s) * sext(v, s);
                unsigned __int128 u = (unsigned __int128)full;
                uint64_t lo = s == 8 ? (uint64_t)u : (uint64_t)u & mk, h = s == 8 ? (uint64_t)(u >> 64) : (uint64_t)(u >> (8 * s)) & mk;
                sreg(d, 0, s, lo); sreg(d, 2, s, h);
                d->f.cf = d->f.of = sub == 4 ? h != 0 : (__int128)sext(lo, s) != full;
                continue;
            }
            if (!(v & mk)) { rt_trap(c, at, "division by zero in dynamic code"); return DONE; }
            if (sub == 6) {
                unsigned __int128 num = s == 8 ? ((unsigned __int128)hi << 64) | a : ((unsigned __int128)hi << (8 * s)) | a;
                sreg(d, 0, s, (uint64_t)(num / (v & mk))); sreg(d, 2, s, (uint64_t)(num % (v & mk)));
            } else {
                __int128 num = s == 8 ? (__int128)(((unsigned __int128)hi << 64) | a) : (__int128)sext(((hi << (8 * s)) | a), 2 * s);
                int64_t dv = sext(v, s);
                sreg(d, 0, s, (uint64_t)(int64_t)(num / dv)); sreg(d, 2, s, (uint64_t)(int64_t)(num % dv));
            }
            continue;
        }
        case 0x9B: continue;                                                 /* fwait */
        case 0xD8: case 0xD9: case 0xDA: case 0xDB: case 0xDC: case 0xDD: case 0xDE: case 0xDF:   /* x87 */
            if (!x87_op(d, op)) { unsupported(d, at, "x87 instruction"); return DONE; }
            continue;
        case 0xF5: d->f.cf ^= 1; continue;                                   /* cmc */
        case 0xF8: d->f.cf = 0; continue;                                    /* clc */
        case 0xF9: d->f.cf = 1; continue;                                    /* stc */
        case 0x9F: c->r[0] = (c->r[0] & ~0xFF00ull) | ((uint64_t)(0x02 | d->f.cf | (d->f.pf << 2) | (d->f.zf << 6) | (d->f.sf << 7)) << 8); continue;  /* lahf (ah) */
        case 0x9E: { uint64_t ah = (c->r[0] >> 8) & 0xFF; d->f.cf = ah & 1; d->f.pf = (ah >> 2) & 1; d->f.zf = (ah >> 6) & 1; d->f.sf = (ah >> 7) & 1; } continue;  /* sahf */
        case 0xFC: c->df = 0; continue;
        case 0xFD: c->df = 1; continue;
        case 0xFE: case 0xFF: {
            int s = op == 0xFE ? 1 : sz;
            mrm = fetch8(d); decode_modrm(d, mrm, &m);
            int sub = (mrm >> 3) & 7;
            if (sub == 0 || sub == 1) {
                int cf = d->f.cf;
                uint64_t r = alu(d, sub == 0 ? 0 : 5, rd_rm(d, &m, s, 0), 1, s);
                d->f.cf = cf;
                wr_rm(d, &m, s, r);
                continue;
            }
            uint64_t t = rd_rm(d, &m, 8, 0);
            if (sub == 2)
                trace_bad_target("indirect-call", d, at, t);
            if (sub == 4)
                trace_bad_target("indirect-jump", d, at, t);
            if (sub == 2) { int r = do_call(d, t); if (r != GOON) return r; continue; }
            if (sub == 4) {
                if (rt_static_target(t)) { TEST_FLAGS_OUT(); rt_call(c, t); return DONE; }
                dyn_unwind(c, t);          /* a jump to a frame further up the stack (Mono's restore_context) */
                d->ip = t;
                /* a jump into another function (Mono's trampolines end so): its translation, in this frame */
                if (!d->once) { int r = jit_tail(c, d, t); if (r != JIT_NONE && r != JIT_EXIT) return r; }
                continue;
            }
            if (sub == 6) { push64(d, t); continue; }
            unsupported(d, at, "instruction");
            return DONE;
        }
        }
        unsupported(d, at, "instruction");
        return DONE;
    }
}

/* rt_call's way in: t has no translation; it is run here if it is in memory at all */
int rt_dynx64_exec(CPU* c, uint64_t t)
{
    if (t < 0x10000 || t >= MEM_SIZE) return 0;
    static int said;
    if (said < 8) { said++; host_log("[dynx64] running generated code at %llx", (unsigned long long)t); }
    Seg s;
    Seg** top = seg_top(c);
    DX** dt = dtop_of(c);
    DX* volatile below = *dt;
    s.sp = c->r[4];
    s.expect = LD64(c->r[4]);
    s.prev = *top;
    *top = &s;
    volatile uint64_t ip = t;
    if (setjmp(s.jb)) {
        *dt = below;                       /* the frames that were inside this segment are gone */
        ip = s.resume;
        resume_expect = s.expect;
    }
    dyn_run(c, ip, 0, NULL);
    *top = s.prev;
    return 1;
}

#include "jit64.inc"
