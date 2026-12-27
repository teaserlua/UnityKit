/* jit64: x86-64 written at run time (Mono's JIT output) → WebAssembly, included at the end of dynx64.c.
 *
 * dynx64 interprets that code one instruction at a time; in Side Effects it was most of every frame. A function that
 * has been entered JIT_HOT times is decoded whole and translated into a small wasm module of its own (compiled by the
 * page, uew_jit_compile in web/uew_host.js) whose one function is added to the main module's function table.
 *
 * The translation keeps the interpreter's state model, so the two can hand over at any instruction:
 *  - guest registers stay in the CPU struct and flags in the frame's DFlags, both in memory;
 *  - instructions it doesn't translate run through the interpreter, one at a time (jit_h_step);
 *  - calls, returns and indirect jumps go through the interpreter's own do_call / do_ret / dyn_unwind (jit_h_*), so
 *    Mono's trampolines (rets past their caller) and exception unwinding behave exactly as interpreted.
 * The function is a loop over its basic blocks (br_table on the block number); a jump to an address it doesn't hold
 * leaves with JIT_EXIT and the interpreter carries on from there.
 * ?nojit=1 turns it off; ?jitlog=2 logs each translation. */
/* the translations are wasm32 modules (i32 addresses, the main table's i32 indices): memory64 builds interpret instead */
#if defined(__wasm64__) && !defined(DYNX64_NOJIT)
#define DYNX64_NOJIT
#endif
#ifndef DYNX64_NOJIT
#include <stddef.h>
#include <stdlib.h>

int uew_jit_compile(const uint8_t* bytes, int len);      /* web/uew_host.js: table index of the module's function */

#ifndef JIT_HOT
#define JIT_HOT 20                    /* entries before a function is translated */
#endif
#define JIT_MAX_INS 6000

typedef int (*JitEntry)(CPU* c, DX* d, uint32_t mem);
uint64_t jit_stats[3];                /* functions translated, their instructions, how many of those left to the interpreter */
typedef struct JitFn {
    uint64_t start;
    int calls;                        /* entries so far; -1: tried and not translatable */
    JitEntry fn;
    int nblocks;
    uint64_t* blocks;                 /* block start addresses, sorted */
    uint8_t head[16];                 /* the code's first bytes when translated: different now = new code here */
    uint32_t size;                    /* the code's length, when its writer says (Mono's jit info); 0: unknown */
} JitFn;

/* ---- which function: start address → JitFn */
static JitFn** jtab;
static unsigned jcap, jcount;
static JitFn* jit_lookup(uint64_t start, int make)
{
    if (!jtab) { jcap = 1 << 14; jtab = calloc(jcap, sizeof *jtab); }
    unsigned k = (unsigned)((start * 0x9E3779B97F4A7C15ull) >> 40) & (jcap - 1);
    while (jtab[k]) { if (jtab[k]->start == start) return jtab[k]; k = (k + 1) & (jcap - 1); }
    if (!make) return NULL;
    if ((jcount + 1) * 2 >= jcap) {                                    /* grow: rehash into twice the room */
        unsigned ncap = jcap * 2;
        JitFn** nt = calloc(ncap, sizeof *nt);
        for (unsigned i = 0; i < jcap; i++) if (jtab[i]) {
            unsigned q = (unsigned)((jtab[i]->start * 0x9E3779B97F4A7C15ull) >> 40) & (ncap - 1);
            while (nt[q]) q = (q + 1) & (ncap - 1);
            nt[q] = jtab[i];
        }
        free(jtab); jtab = nt; jcap = ncap;
        k = (unsigned)((start * 0x9E3779B97F4A7C15ull) >> 40) & (jcap - 1);
        while (jtab[k]) k = (k + 1) & (jcap - 1);
    }
    JitFn* f = calloc(1, sizeof *f);
    f->start = start;
    jtab[k] = f;
    jcount++;
    return f;
}

/* ---- helpers the translated code calls (through the function table: call_indirect) */
/* where a function's code ends (hle_unity.c, from Mono's JIT events): translations don't read past it */
void dynx64_code_extent(uint64_t start, uint64_t size)
{
    JitFn* f = jit_lookup(start, 1);
    if (f) f->size = (uint32_t)size;
}
static struct { uint64_t start; JitFn* f; } jcache[65536];   /* ~5,500 translations in Side Effects: 4096 slots collided */
/* a call from translated code (d->ip: the return address). A target that is translated already is entered directly,
   with only the frame fields its code uses: the general path (do_call → dyn_run → dyn_run_body) was most of what was
   left of the interpreter's share */
uint64_t jit_cnt[6];                 /* ?hleprof=1: calls entered directly, calls through the interpreter, steps, rets, jumps, entries */
static int jit_h_call(DX* d, uint64_t target)
{
    unsigned ck = (unsigned)((target * 0x9E3779B97F4A7C15ull) >> 48);
    JitFn* f = jcache[ck].start == target ? jcache[ck].f : NULL;
    if (!f || !f->fn || d->depth > 190 || memcmp(G2H(target), f->head, 16)) {
        if (dyn_profile_enabled()) jit_cnt[1]++;
        return do_call(d, target);
    }
    if (dyn_profile_enabled()) jit_cnt[0]++;
    CPU* c = d->c;
    push64(d, d->ip);
    /* only the fields a frame's code and the interpreter read before writing (a whole memset, and a hash lookup of the
       frame chain, were much of a million calls a second) */
    DX d1;
    d1.c = c; d1.ip = d1.start = target; d1.depth = d->depth + 1; d1.parent = d; d1.expect = d->ip; d1.jf = f;
    d1.f = (DFlags){ 0 };
    d1.rex = d1.opsz = d1.rep = d1.seg = d1.lock = d1.asz = 0;
    d1.n = 0; d1.hd = 0; d1.once = 0;
    DX** top = d->topp ? d->topp : dtop_of(c);
    d1.topp = top;
    d1.below = *top; *top = &d1;
    int r = f->fn(c, &d1, (uint32_t)(uintptr_t)MEM);
    if (r == JIT_EXIT) { d1.once = 3; r = dyn_run_body(c, &d1, d1.ip, d1.depth, d); }
    *top = d1.below;
    if (r == DONE) return GOON;
    if (r == d->depth) return DONE;          /* the callee returned past us, to our own caller */
    return r;
}
static int jit_h_block(DX* d);
static int jit_tail(CPU* c, DX* d, uint64_t t);
static int jit_h_ret(DX* d)
{
    if (dyn_profile_enabled()) jit_cnt[3]++;
    uint64_t x = LD64(d->c->r[4]);
    d->c->r[4] += 8;
    int r = do_ret(d, x);
    if (r != GOON) return r;
    /* a ret that is a jump (see the interpreter's): lifted code as a tail call, a block of this function, or another
       function's translation in this frame */
    if (rt_static_target(x)) { TEST_FLAGS_OUT(); rt_call(d->c, x); return DONE; }
    if (jit_h_block(d) >= 0) return GOON;
    r = jit_tail(d->c, d, x);
    return r == JIT_NONE ? JIT_EXIT : r;
}
/* ?hleprof=1: which instructions the translations hand to the interpreter most (their first bytes, prefixes included) */
static struct { uint32_t key; uint32_t n; } step_hist[512];
void jit_step_report(char* out, int cap)
{
    int n = 0;
    out[0] = 0;
    for (int r = 0; r < 12 && n < cap - 40; r++) {
        int best = -1;
        for (int i = 0; i < 512; i++) if (step_hist[i].n && (best < 0 || step_hist[i].n > step_hist[best].n)) best = i;
        if (best < 0) break;
        uint32_t k = step_hist[best].key;
        n += snprintf(out + n, (size_t)(cap - n), " %02x %02x %02x %02x:%u", k & 255, (k >> 8) & 255, (k >> 16) & 255, k >> 24, step_hist[best].n);
        step_hist[best].n = 0;
    }
    memset(step_hist, 0, sizeof step_hist);
}
static int jit_h_step(DX* d)                                                         /* d->ip: the instruction */
{
    if (dyn_profile_enabled()) {
        jit_cnt[2]++;
        uint32_t k = (uint32_t)LD32(d->ip);
        unsigned h = (k * 2654435761u) >> 23;
        for (int j = 0; j < 512; j++, h = (h + 1) & 511) {
            if (step_hist[h].key == k && step_hist[h].n) { step_hist[h].n++; break; }
            if (!step_hist[h].n) { step_hist[h].key = k; step_hist[h].n = 1; break; }
        }
    }
    d->once = 1;
    int r = dyn_run_body(d->c, d, d->ip, d->depth, d->parent);
    d->once = 0;
    return r;
}
static int jit_h_block(DX* d);
static int jit_tail(CPU* c, DX* d, uint64_t t);
static int jit_h_jump(DX* d, uint64_t t)
{
    if (dyn_profile_enabled()) jit_cnt[4]++;
    if (rt_static_target(t)) { TEST_FLAGS_OUT(); rt_call(d->c, t); return DONE; }   /* a tail call into translated code */
    dyn_unwind(d->c, t);
    d->ip = t;
    if (jit_h_block(d) >= 0) return GOON;                                  /* in this function (a switch) */
    int r = jit_tail(d->c, d, t);
    return r == JIT_NONE ? JIT_EXIT : r;                                   /* not translated (yet): the interpreter goes on there */
}
static int jit_h_block(DX* d)                                                         /* block number of d->ip, or -1 */
{
    JitFn* f = d->jf;
    uint64_t a = d->ip;
    int lo = 0, hi = f->nblocks;
    while (lo < hi) { int mid = (lo + hi) / 2; if (f->blocks[mid] < a) lo = mid + 1; else hi = mid; }
    return lo < f->nblocks && f->blocks[lo] == a ? lo : -1;
}
static void jit_h_tick(DX* d, uint64_t at) { rt_loop_budget = 1 << 18; rt_loop_tick(d->c, at); }

/* ---- decoding: lengths and operands of the instructions in a function */
typedef struct {
    uint64_t at, next;
    uint8_t op, map;                  /* map: 0 one byte, 1 0F, 2 0F38, 3 0F3A */
    uint8_t rex, opsz, rep, seg, lock, asz;
    uint8_t has_mrm, mrm, mod, reg, rm;
    int8_t base, index;               /* -1: none */
    uint8_t scale, riprel;
    int64_t disp, imm;
    uint8_t immsz;
    uint8_t kind;                     /* K_* below */
    int32_t block;                    /* the block it starts, or -1 */
    uint8_t live;                     /* flags live after it (bit per flag), for skipping dead flag work */
} JIns;
enum { K_PLAIN, K_JCC, K_JMP, K_JMPI, K_CALL, K_CALLI, K_RET, K_STOP };

static const uint8_t* jbytes;         /* host view of the code being decoded */
static uint64_t jbase;
static uint8_t jb(uint64_t a) { return jbytes[a - jbase]; }

static int map0_mrm(uint8_t o)
{
    if (o < 0x40) return (o & 7) < 4;
    switch (o) {
    case 0x63: case 0x69: case 0x6B: case 0x84: case 0x85: case 0x86: case 0x87: case 0x88: case 0x89: case 0x8A:
    case 0x8B: case 0x8C: case 0x8D: case 0x8E: case 0x8F: case 0x80: case 0x81: case 0x82: case 0x83: case 0xC0:
    case 0xC1: case 0xC6: case 0xC7: case 0xD0: case 0xD1: case 0xD2: case 0xD3: case 0xF6: case 0xF7: case 0xFE:
    case 0xFF: return 1;
    }
    return o >= 0xD8 && o <= 0xDF;
}
static int map1_mrm(uint8_t o)
{
    if (o >= 0x80 && o <= 0x8F) return 0;
    if (o >= 0xC8 && o <= 0xCF) return 0;
    switch (o) { case 0x05: case 0x06: case 0x07: case 0x08: case 0x09: case 0x0B: case 0x0E: case 0x30: case 0x31:
                 case 0x32: case 0x33: case 0x34: case 0x35: case 0x37: case 0x77: case 0xA0: case 0xA1: case 0xA2: case 0xA8:
                 case 0xA9: case 0xAA: return 0; }
    return 1;
}

/* one instruction at a; 0 if it can't be decoded (then the translation stops there) */
static int jdecode(uint64_t a, uint64_t limit, JIns* x)
{
    memset(x, 0, sizeof *x);
    x->at = a; x->base = x->index = -1; x->block = -1;
    uint64_t p = a;
    uint8_t o;
    for (int n = 0;; n++) {
        if (p >= limit || n > 14) return 0;
        o = jb(p++);
        if (o == 0x66) x->opsz = 1;
        else if (o == 0xF2 || o == 0xF3) x->rep = o;
        else if (o == 0x64 || o == 0x65) x->seg = o;
        else if (o == 0xF0) x->lock = 1;
        else if (o == 0x67) x->asz = 1;
        else if (o == 0x2E || o == 0x3E || o == 0x26 || o == 0x36) {}
        else break;
    }
    if ((o & 0xF0) == 0x40) { x->rex = o; if (p >= limit) return 0; o = jb(p++); }
    if (o == 0xC4 || o == 0xC5 || o == 0x62) return 0;             /* VEX / EVEX: not handled */
    int imm = 0;
    if (o == 0x0F) {
        o = jb(p++);
        if (o == 0x38) { x->map = 2; o = jb(p++); x->has_mrm = 1; }
        else if (o == 0x3A) { x->map = 3; o = jb(p++); x->has_mrm = 1; imm = 1; }
        else {
            x->map = 1;
            x->has_mrm = (uint8_t)map1_mrm(o);
            if (o >= 0x80 && o <= 0x8F) imm = 4;
            else if (o == 0x70 || o == 0x71 || o == 0x72 || o == 0x73 || o == 0xA4 || o == 0xAC || o == 0xBA || o == 0xC2 ||
                     o == 0xC4 || o == 0xC5 || o == 0xC6) imm = 1;
        }
    } else {
        x->has_mrm = (uint8_t)map0_mrm(o);
        int z = x->opsz ? 2 : 4;
        if (o < 0x40 && (o & 7) == 4) imm = 1;
        else if (o < 0x40 && (o & 7) == 5) imm = z;
        else switch (o) {
        case 0x68: case 0x69: case 0x81: case 0xA9: case 0xC7: case 0xE8: case 0xE9: imm = (o == 0xE8 || o == 0xE9) ? 4 : z; break;
        case 0x6A: case 0x6B: case 0x80: case 0x82: case 0x83: case 0xA8: case 0xC0: case 0xC1: case 0xC6: case 0xCD: case 0xEB:
            imm = 1; break;
        case 0xC2: imm = 2; break;
        default:
            if (o >= 0x70 && o <= 0x7F) imm = 1;
            else if (o >= 0xB0 && o <= 0xB7) imm = 1;
            else if (o >= 0xB8 && o <= 0xBF) imm = (x->rex & 8) ? 8 : z;
            else if (o >= 0xE0 && o <= 0xE3) imm = 1;
            else if (o >= 0xA0 && o <= 0xA3) return 0;             /* moffs */
            else if (o == 0xC8 || o == 0xCA || o == 0x9A || o == 0xEA) return 0;
        }
    }
    x->op = o;
    if (x->has_mrm) {
        if (p >= limit) return 0;
        uint8_t m = jb(p++);
        x->mrm = m; x->mod = m >> 6;
        x->reg = (uint8_t)(((m >> 3) & 7) | ((x->rex & 4) << 1));
        x->rm = (uint8_t)((m & 7) | ((x->rex & 1) << 3));
        if (x->map == 0 && (o == 0xF6 || o == 0xF7) && ((m >> 3) & 7) < 2) imm = o == 0xF6 ? 1 : (x->opsz ? 2 : 4);
        if (x->mod != 3) {
            if ((m & 7) == 4) {
                uint8_t sib = jb(p++);
                x->scale = sib >> 6;
                int idx = ((sib >> 3) & 7) | ((x->rex & 2) << 2), bs = (sib & 7) | ((x->rex & 1) << 3);
                if (idx != 4) x->index = (int8_t)idx;
                if ((sib & 7) == 5 && x->mod == 0) { int32_t d32; memcpy(&d32, jbytes + (p - jbase), 4); p += 4; x->disp = d32; }
                else x->base = (int8_t)bs;
            } else if ((m & 7) == 5 && x->mod == 0) {
                int32_t d32; memcpy(&d32, jbytes + (p - jbase), 4); p += 4; x->disp = d32; x->riprel = 1;
            } else x->base = (int8_t)x->rm;
            if (x->mod == 1) { x->disp = (int8_t)jb(p++); }
            else if (x->mod == 2) { int32_t d32; memcpy(&d32, jbytes + (p - jbase), 4); p += 4; x->disp = d32; }
        }
    }
    if (imm) {
        if (p + (uint64_t)imm > limit) return 0;
        int64_t v = 0;
        if (imm == 1) v = (int8_t)jb(p);
        else if (imm == 2) { int16_t t; memcpy(&t, jbytes + (p - jbase), 2); v = t; }
        else if (imm == 4) { int32_t t; memcpy(&t, jbytes + (p - jbase), 4); v = t; }
        else memcpy(&v, jbytes + (p - jbase), 8);
        x->imm = v; x->immsz = (uint8_t)imm;
        p += (uint64_t)imm;
    }
    if (p > limit) return 0;
    x->next = p;
    if (x->riprel) x->disp += (int64_t)p;                            /* rip-relative: from the end of the instruction */
    /* control flow */
    if (x->map == 0) {
        if (o >= 0x70 && o <= 0x7F) x->kind = K_JCC;
        else if (o == 0xEB || o == 0xE9) x->kind = K_JMP;
        else if (o == 0xE8) x->kind = K_CALL;
        else if (o == 0xC3) x->kind = K_RET;
        else if (o == 0xC2 || o == 0xCC || o == 0xCD || o == 0xCF || (o >= 0xE0 && o <= 0xE3) || o == 0xF4) x->kind = K_STOP;
        else if (o == 0xFF && ((x->mrm >> 3) & 7) == 2) x->kind = K_CALLI;
        else if (o == 0xFF && ((x->mrm >> 3) & 7) == 4) x->kind = K_JMPI;
        else if ((o == 0xFF && (((x->mrm >> 3) & 7) == 3 || ((x->mrm >> 3) & 7) == 5))) x->kind = K_STOP;
    } else if (x->map == 1) {
        if (o >= 0x80 && o <= 0x8F) x->kind = K_JCC;
        else if (o == 0x05 || o == 0x0B || o == 0x07) x->kind = K_STOP;
    }
    return 1;
}
static uint64_t jtarget(const JIns* x) { return x->next + (uint64_t)x->imm; }

/* ---- wasm bytes */
typedef struct { uint8_t* b; int n, cap; } WBuf;
static void wput(WBuf* w, uint8_t v) { if (w->n == w->cap) { w->cap = w->cap ? w->cap * 2 : 4096; w->b = realloc(w->b, (size_t)w->cap); } w->b[w->n++] = v; }
static void wuleb(WBuf* w, uint64_t v) { do { uint8_t b = v & 0x7F; v >>= 7; if (v) b |= 0x80; wput(w, b); } while (v); }
static void wsleb(WBuf* w, int64_t v)
{
    for (;;) {
        uint8_t b = v & 0x7F;
        v >>= 7;
        if ((v == 0 && !(b & 0x40)) || (v == -1 && (b & 0x40))) { wput(w, b); return; }
        wput(w, b | 0x80);
    }
}
static void wbytes(WBuf* w, const void* p, int n) { for (int i = 0; i < n; i++) wput(w, ((const uint8_t*)p)[i]); }

/* locals: 0 c, 1 d, 2 mem (params); 3 pc, 4 ea (i32); 5 a, 6 b, 7 r (i64); 8 t (i32); 9 fa, 10 fb (f32); 11 da, 12 db (f64) */
enum { L_C, L_D, L_MEM, L_PC, L_EA, L_A, L_B, L_R, L_T, L_FA, L_FB, L_DA, L_DB };
#define O_CPU_R ((uint32_t)offsetof(CPU, r))
#define O_GS ((uint32_t)offsetof(CPU, gsbase))
#define O_IP ((uint32_t)offsetof(DX, ip))
#define O_F ((uint32_t)offsetof(DX, f))
#define O_EXPECT ((uint32_t)offsetof(DX, expect))
enum { F_CF = 1, F_ZF = 2, F_SF = 4, F_OF = 8, F_PF = 16, F_ALL = 31 };
static const uint32_t flag_off[5] = { 0, 4, 8, 12, 16 };     /* DFlags: cf zf sf of pf */

/* ld/dt: which guest registers this point of the code holds in its locals (L_REG0 + r), and which of those differ
   from the CPU struct; known at translation time, block by block */
typedef struct { WBuf* w; int nblocks; int cur; uint8_t ld[16], dt[16]; } Gen;
typedef struct { uint8_t ld[16], dt[16]; } RegState;
#define L_REG0 13
#define E(v) wput(g->w, (uint8_t)(v))
static void lget(Gen* g, int l) { E(0x20); wuleb(g->w, (uint64_t)l); }
static void lset(Gen* g, int l) { E(0x21); wuleb(g->w, (uint64_t)l); }
static void ltee(Gen* g, int l) { E(0x22); wuleb(g->w, (uint64_t)l); }
static void i32c(Gen* g, int32_t v) { E(0x41); wsleb(g->w, v); }
static void i64c(Gen* g, int64_t v) { E(0x42); wsleb(g->w, v); }
static void mem(Gen* g, uint8_t op, uint32_t align, uint32_t off) { E(op); wuleb(g->w, align); wuleb(g->w, off); }

static int64_t mask_s(int sz) { return sz == 8 ? -1 : (int64_t)((1ull << (8 * sz)) - 1); }

/* guest registers live in locals between the points where the CPU struct must be right (helpers, block edges): read
   from the struct the first time a block uses one, written back only if changed */
static void rload(Gen* g, int r)
{
    if (g->ld[r]) return;
    lget(g, L_C); mem(g, 0x29, 3, O_CPU_R + 8u * (uint32_t)r); lset(g, L_REG0 + r);
    g->ld[r] = 1;
}
static void rflush(Gen* g)
{
    for (int r = 0; r < 16; r++)
        if (g->dt[r]) { lget(g, L_C); lget(g, L_REG0 + r); mem(g, 0x37, 3, O_CPU_R + 8u * (uint32_t)r); g->dt[r] = 0; }
}
static void rforget(Gen* g) { memset(g->ld, 0, 16); memset(g->dt, 0, 16); }
static RegState rsave(Gen* g) { RegState t; memcpy(t.ld, g->ld, 16); memcpy(t.dt, g->dt, 16); return t; }
static void rrestore(Gen* g, RegState t) { memcpy(g->ld, t.ld, 16); memcpy(g->dt, t.dt, 16); }

/* register r (size sz) onto the stack as i64, zero-extended */
static void reg_get(Gen* g, const JIns* x, int r, int sz)
{
    int hb = sz == 1 && !x->rex && r >= 4 && r < 8, rr = hb ? r - 4 : r;
    rload(g, rr);
    lget(g, L_REG0 + rr);
    if (hb) { i64c(g, 8); E(0x88); i64c(g, 0xFF); E(0x83); return; }
    if (sz != 8) { i64c(g, mask_s(sz)); E(0x83); }
}
/* the i64 in local l → register r (size sz); 32-bit writes clear the upper half, 8/16-bit ones keep the rest */
static void reg_set_from(Gen* g, const JIns* x, int r, int sz, int l)
{
    int hb = sz == 1 && !x->rex && r >= 4 && r < 8, rr = hb ? r - 4 : r;
    if (sz == 8) { lget(g, l); lset(g, L_REG0 + rr); }
    else if (sz == 4) { lget(g, l); i64c(g, 0xFFFFFFFFll); E(0x83); lset(g, L_REG0 + rr); }
    else {
        int64_t mk = mask_s(sz) << (hb ? 8 : 0);
        rload(g, rr);
        lget(g, L_REG0 + rr); i64c(g, ~mk); E(0x83);
        lget(g, l); i64c(g, mask_s(sz)); E(0x83); if (hb) { i64c(g, 8); E(0x86); }
        E(0x84);
        lset(g, L_REG0 + rr);
    }
    g->ld[rr] = 1; g->dt[rr] = 1;
}
/* the memory operand's host address → local ea */
static void ea_calc(Gen* g, const JIns* x)
{
    i64c(g, x->disp);
    if (x->base >= 0) { reg_get(g, x, x->base, 8); E(0x7C); }
    if (x->index >= 0) { reg_get(g, x, x->index, 8); if (x->scale) { i64c(g, x->scale); E(0x86); } E(0x7C); }
    if (x->seg == 0x65) { lget(g, L_C); mem(g, 0x29, 3, O_GS); E(0x7C); }
    if (x->asz && !x->riprel) { i64c(g, 0xFFFFFFFFll); E(0x83); }
    /* GX (rt.h): low half + (high half << 20), then the host base */
    ltee(g, L_A); E(0xA7);
    lget(g, L_A); i64c(g, 32); E(0x88); E(0xA7); i32c(g, 20); E(0x74); E(0x6A);
    lget(g, L_MEM); E(0x6A);
    lset(g, L_EA);
}
static void mem_load(Gen* g, int sz)
{
    lget(g, L_EA);
    switch (sz) { case 8: mem(g, 0x29, 0, 0); break; case 4: mem(g, 0x35, 0, 0); break; case 2: mem(g, 0x33, 0, 0); break; default: mem(g, 0x31, 0, 0); }
}
static void mem_store_from(Gen* g, int sz, int l)
{
    lget(g, L_EA); lget(g, l);
    switch (sz) { case 8: mem(g, 0x37, 0, 0); break; case 4: mem(g, 0x3E, 0, 0); break; case 2: mem(g, 0x3D, 0, 0); break; default: mem(g, 0x3C, 0, 0); }
}
/* r/m operand (ea already worked out for memory) */
static void rm_get(Gen* g, const JIns* x, int sz) { if (x->mod == 3) reg_get(g, x, x->rm, sz); else mem_load(g, sz); }
static void rm_set_from(Gen* g, const JIns* x, int sz, int l) { if (x->mod == 3) reg_set_from(g, x, x->rm, sz, l); else mem_store_from(g, sz, l); }

/* flags: the i32 on the stack → flag k */
static void flag_store(Gen* g, int k) { lset(g, L_T); lget(g, L_D); lget(g, L_T); mem(g, 0x36, 2, O_F + flag_off[k]); }
static void flag_set_const(Gen* g, int k, int v) { lget(g, L_D); i32c(g, v); mem(g, 0x36, 2, O_F + flag_off[k]); }
static void flag_get(Gen* g, int k) { lget(g, L_D); mem(g, 0x28, 2, O_F + flag_off[k]); }
/* zf sf pf from r (local L_R, already masked to sz) */
static void flags_zsp(Gen* g, int sz, uint8_t need)
{
    if (need & F_ZF) { lget(g, L_R); E(0x50); flag_store(g, 1); }
    if (need & F_SF) { lget(g, L_R); i64c(g, 8 * sz - 1); E(0x88); E(0xA7); i32c(g, 1); E(0x71); flag_store(g, 2); }
    if (need & F_PF) { lget(g, L_R); i64c(g, 0xFF); E(0x83); E(0x7B); E(0xA7); i32c(g, 1); E(0x71); E(0x45); flag_store(g, 4); }
}
/* condition cc (0..15) → i32 0/1 on the stack */
static void cond_get(Gen* g, int cc)
{
    switch (cc >> 1) {
    case 0: flag_get(g, 3); break;
    case 1: flag_get(g, 0); break;
    case 2: flag_get(g, 1); break;
    case 3: flag_get(g, 0); flag_get(g, 1); E(0x72); break;
    case 4: flag_get(g, 2); break;
    case 5: flag_get(g, 4); break;
    case 6: flag_get(g, 2); flag_get(g, 3); E(0x47); break;
    default: flag_get(g, 1); flag_get(g, 2); flag_get(g, 3); E(0x47); E(0x72); break;
    }
    if (cc & 1) E(0x45);
}

/* types: 0 (i32 i32 i32)->i32 the function; 1 (i32 i64)->i32 call/jump; 2 (i32)->i32 ret/step/block; 3 (i32 i64)->() tick */
static void call_raw(Gen* g, void* fnp, int type)
{
    i32c(g, (int32_t)(uintptr_t)fnp);
    E(0x11); wuleb(g->w, (uint64_t)type); E(0x00);
}
/* a helper sees and may change the CPU struct: registers go back first, and are read again after */
static void call_helper(Gen* g, void* fnp, int type)
{
    rflush(g);
    call_raw(g, fnp, type);
    rforget(g);
}
/* to block b: as a branch out to the loop with pc = b */
static int depth_to_loop(Gen* g) { return g->nblocks - g->cur; }    /* from inside block cur's code */
static void goto_block(Gen* g, int b) { rflush(g); i32c(g, b); lset(g, L_PC); E(0x0C); wuleb(g->w, (uint64_t)depth_to_loop(g)); }
/* leave the translation: d->ip = address (i64 on the stack is not used; the constant is) and JIT_EXIT */
static void exit_at(Gen* g, uint64_t addr) { rflush(g); lget(g, L_D); i64c(g, (int64_t)addr); mem(g, 0x37, 3, O_IP); i32c(g, JIT_EXIT); E(0x0F); }
/* after a helper that may have moved d->ip (status i32 on the stack): GOON → continue at the block holding d->ip, or
   leave for the interpreter; anything else is returned */
static void dispatch_after(Gen* g)
{
    ltee(g, L_T); i32c(g, GOON); E(0x47);
    E(0x04); E(0x40); lget(g, L_T); E(0x0F); E(0x0B);                  /* if (t != GOON) return t */
    lget(g, L_D); call_helper(g, (void*)jit_h_block, 2); ltee(g, L_T);
    i32c(g, 0); E(0x48);
    E(0x04); E(0x40); i32c(g, JIT_EXIT); E(0x0F); E(0x0B);              /* if (t < 0) return JIT_EXIT */
    lget(g, L_T); lset(g, L_PC); E(0x0C); wuleb(g->w, (uint64_t)depth_to_loop(g));
}
static void status_check(Gen* g)                                      /* status i32: GOON → go on, else return it */
{
    ltee(g, L_T); i32c(g, GOON); E(0x47);
    E(0x04); E(0x40); lget(g, L_T); E(0x0F); E(0x0B);
}
static void store_ip(Gen* g, uint64_t a) { lget(g, L_D); i64c(g, (int64_t)a); mem(g, 0x37, 3, O_IP); }
static void step_ins(Gen* g, const JIns* x)                           /* the interpreter runs this one */
{
    store_ip(g, x->at);
    lget(g, L_D); call_helper(g, (void*)jit_h_step, 2);
    if (x->kind == K_PLAIN) status_check(g); else dispatch_after(g);
}

/* the ALU ops (0 add 1 or 4 and 5 sub 6 xor 7 cmp): a in L_A, b in L_B → L_R, flags as needed */
static int alu_gen(Gen* g, int op, int sz, uint8_t need)
{
    int64_t mk = mask_s(sz);
    lget(g, L_A); lget(g, L_B);
    switch (op) { case 0: E(0x7C); break; case 1: E(0x84); break; case 4: E(0x83); break; case 5: case 7: E(0x7D); break; case 6: E(0x85); break; default: return 0; }
    if (sz != 8) { i64c(g, mk); E(0x83); }
    lset(g, L_R);
    if (op == 1 || op == 4 || op == 6) {
        if (need & F_CF) flag_set_const(g, 0, 0);
        if (need & F_OF) flag_set_const(g, 3, 0);
    } else {
        if (need & F_CF) { if (op == 0) { lget(g, L_R); lget(g, L_A); E(0x54); } else { lget(g, L_A); lget(g, L_B); E(0x54); } flag_store(g, 0); }
        if (need & F_OF) {
            /* add: ~(a^b) & (a^r); sub: (a^b) & (a^r); sign bit */
            lget(g, L_A); lget(g, L_B); E(0x85);
            if (op == 0) { i64c(g, -1); E(0x85); }
            lget(g, L_A); lget(g, L_R); E(0x85); E(0x83);
            i64c(g, 8 * sz - 1); E(0x88); E(0xA7); i32c(g, 1); E(0x71);
            flag_store(g, 3);
        }
    }
    flags_zsp(g, sz, need);
    return 1;
}

/* ---- SSE: the scalar/packed float work Unity's C# math compiles to (Vector3, Matrix4x4, Mathf) */
#define O_X ((uint32_t)offsetof(CPU, x))
static uint32_t xo(int r, int off) { return O_X + 16u * (uint32_t)r + (uint32_t)off; }
/* bytes at off of the xmm/m operand: register rm, or memory at L_EA */
static void sload(Gen* g, const JIns* x, int off, uint8_t op)
{
    if (x->mod == 3) { lget(g, L_C); mem(g, op, 0, xo(x->rm, off)); }
    else { lget(g, L_EA); mem(g, op, 0, (uint32_t)off); }
}
static void xload(Gen* g, int r, int off, uint8_t op) { lget(g, L_C); mem(g, op, 0, xo(r, off)); }
static void xstore_from(Gen* g, int r, int off, uint8_t op, int l) { lget(g, L_C); lget(g, l); mem(g, op, 0, xo(r, off)); }
/* to the xmm/m operand (register rm or memory at L_EA) */
static void sstore_from(Gen* g, const JIns* x, int off, uint8_t op, int l)
{
    if (x->mod == 3) { lget(g, L_C); lget(g, l); mem(g, op, 0, xo(x->rm, off)); }
    else { lget(g, L_EA); lget(g, l); mem(g, op, 0, (uint32_t)off); }
}
static void xzero(Gen* g, int r, int from)
{
    for (int o = from; o < 16; o += 8) { lget(g, L_C); i64c(g, 0); mem(g, 0x37, 0, xo(r, o)); }
}
/* the x86 float op k (0x51 sqrt 0x58 add 0x59 mul 0x5C sub 0x5D min 0x5E div 0x5F max) on locals a, b (dbl: f64) */
static void fop(Gen* g, uint8_t k, int dbl, int la, int lb)
{
    if (k == 0x51) { lget(g, lb); E(dbl ? 0x9F : 0x91); return; }
    if (k == 0x5D || k == 0x5F) {                                        /* min: a < b ? a : b; max: a > b ? a : b */
        lget(g, la); lget(g, lb); lget(g, la); lget(g, lb);
        E(dbl ? (k == 0x5D ? 0x63 : 0x64) : (k == 0x5D ? 0x5D : 0x5E));
        E(0x1B);
        return;
    }
    lget(g, la); lget(g, lb);
    uint8_t op;
    switch (k) {
    case 0x58: op = dbl ? 0xA0 : 0x92; break;
    case 0x59: op = dbl ? 0xA2 : 0x94; break;
    case 0x5C: op = dbl ? 0xA1 : 0x93; break;
    default: op = dbl ? 0xA3 : 0x95; break;
    }
    E(op);
}
static void f64c(Gen* g, double v) { E(0x44); wbytes(g->w, &v, 8); }
/* the f64 in L_DA → integer with the x86 answer for NaN and out of range (the "integer indefinite") */
static void cvt_to_int(Gen* g, int w64)
{
    lget(g, L_DA); E(0xFC); wuleb(g->w, w64 ? 6 : 2);                    /* i64/i32.trunc_sat_f64_s */
    if (w64) i64c(g, INT64_MIN); else i32c(g, INT32_MIN);
    lget(g, L_DA); f64c(g, w64 ? -9223372036854775808.0 : -2147483648.0); E(0x66);   /* v >= low */
    lget(g, L_DA); f64c(g, w64 ? 9223372036854775808.0 : 2147483648.0); E(0x63);     /* v < high (false for NaN) */
    E(0x71);
    E(0x1B);
    if (!w64) E(0xAD);                                                    /* i64.extend_i32_u */
}
static int gen_sse(Gen* g, const JIns* x)
{
    uint8_t o = x->op;
    int pre = x->rep, p66 = x->opsz;
    int r = x->reg;
    if (x->map != 1) return 0;
    switch (o) {
    case 0x10: case 0x11: case 0x28: case 0x29: case 0x6F: case 0x7F: case 0x6E: case 0x7E: case 0xD6:
    case 0x51: case 0x58: case 0x59: case 0x5C: case 0x5D: case 0x5E: case 0x5F:
    case 0x54: case 0x55: case 0x56: case 0x57: case 0xDB: case 0xDF: case 0xEB: case 0xEF:
    case 0x2A: case 0x2C: case 0x2D: case 0x5A: case 0x2E: case 0x2F: case 0xC6: case 0x14:
    case 0x12: case 0x13: case 0x16: case 0x17: break;
    default: return 0;
    }
    /* forms not handled below are left before any code is emitted */
    if ((o == 0x6F || o == 0x7F) && !p66 && pre != 0xF3) return 0;     /* MMX */
    if ((o == 0x6E || o == 0xD6) && !p66) return 0;
    if (o == 0x7E && !p66 && pre != 0xF3) return 0;
    if ((o >= 0x54 && o <= 0x57) && pre) return 0;
    if ((o == 0xDB || o == 0xDF || o == 0xEB || o == 0xEF) && (!p66 || pre)) return 0;
    if ((o == 0x2A || o == 0x2C || o == 0x2D) && pre != 0xF3 && pre != 0xF2) return 0;
    if (o == 0x5A && pre != 0xF3 && pre != 0xF2) return 0;
    if ((o == 0x2E || o == 0x2F || o == 0xC6 || o == 0x14 || o == 0x12 || o == 0x16 || o == 0x13 || o == 0x17) && pre) return 0;
    if ((o == 0x12 || o == 0x16) && x->mod == 3 && p66) return 0;
    if ((o == 0x13 || o == 0x17) && x->mod == 3) return 0;
    if (x->mod != 3) ea_calc(g, x);
    switch (o) {
    case 0x10: case 0x11: {                                               /* movups/movupd/movss/movsd */
        int n = pre == 0xF3 ? 4 : pre == 0xF2 ? 8 : 16;
        if (o == 0x10) {
            if (n == 16) { sload(g, x, 0, 0x29); lset(g, L_A); sload(g, x, 8, 0x29); lset(g, L_B); xstore_from(g, r, 0, 0x37, L_A); xstore_from(g, r, 8, 0x37, L_B); }
            else {
                sload(g, x, 0, n == 4 ? 0x35 : 0x29); lset(g, L_R);
                if (x->mod != 3) xzero(g, r, 0);
                xstore_from(g, r, 0, n == 4 ? 0x3E : 0x37, L_R);
            }
        } else {
            if (n == 16) { xload(g, r, 0, 0x29); lset(g, L_A); xload(g, r, 8, 0x29); lset(g, L_B); sstore_from(g, x, 0, 0x37, L_A); sstore_from(g, x, 8, 0x37, L_B); }
            else { xload(g, r, 0, n == 4 ? 0x35 : 0x29); lset(g, L_R); sstore_from(g, x, 0, n == 4 ? 0x3E : 0x37, L_R); }
        }
        return 1;
    }
    case 0x28: case 0x29: case 0x6F: case 0x7F:                           /* movaps/movapd/movdqa/movdqu */
        if (o == 0x28 || o == 0x6F) { sload(g, x, 0, 0x29); lset(g, L_A); sload(g, x, 8, 0x29); lset(g, L_B); xstore_from(g, r, 0, 0x37, L_A); xstore_from(g, r, 8, 0x37, L_B); }
        else { xload(g, r, 0, 0x29); lset(g, L_A); xload(g, r, 8, 0x29); lset(g, L_B); sstore_from(g, x, 0, 0x37, L_A); sstore_from(g, x, 8, 0x37, L_B); }
        return 1;
    case 0x6E: {                                                          /* movd/movq xmm, r/m */
        int w = (x->rex & 8) ? 8 : 4;
        rm_get(g, x, w); lset(g, L_R);
        xzero(g, r, 0);
        xstore_from(g, r, 0, 0x37, L_R);
        return 1;
    }
    case 0x7E:
        if (pre == 0xF3) { sload(g, x, 0, 0x29); lset(g, L_R); xzero(g, r, 0); xstore_from(g, r, 0, 0x37, L_R); return 1; }
        xload(g, r, 0, 0x29); lset(g, L_R); rm_set_from(g, x, (x->rex & 8) ? 8 : 4, L_R);
        return 1;
    case 0xD6:
        xload(g, r, 0, 0x29); lset(g, L_R);
        if (x->mod == 3) { xzero(g, x->rm, 0); xstore_from(g, x->rm, 0, 0x37, L_R); } else sstore_from(g, x, 0, 0x37, L_R);
        return 1;
    case 0x51: case 0x58: case 0x59: case 0x5C: case 0x5D: case 0x5E: case 0x5F: {
        if (pre == 0xF3 || pre == 0xF2) {                                 /* scalar */
            int dbl = pre == 0xF2;
            xload(g, r, 0, dbl ? 0x2B : 0x2A); lset(g, dbl ? L_DA : L_FA);
            sload(g, x, 0, dbl ? 0x2B : 0x2A); lset(g, dbl ? L_DB : L_FB);
            fop(g, o, dbl, dbl ? L_DA : L_FA, dbl ? L_DB : L_FB); lset(g, dbl ? L_DA : L_FA);
            xstore_from(g, r, 0, dbl ? 0x39 : 0x38, dbl ? L_DA : L_FA);
            return 1;
        }
        int dbl = p66, lanes = dbl ? 2 : 4, step = dbl ? 8 : 4;           /* packed, lane by lane */
        for (int k = 0; k < lanes; k++) {
            xload(g, r, k * step, dbl ? 0x2B : 0x2A); lset(g, dbl ? L_DA : L_FA);
            sload(g, x, k * step, dbl ? 0x2B : 0x2A); lset(g, dbl ? L_DB : L_FB);
            fop(g, o, dbl, dbl ? L_DA : L_FA, dbl ? L_DB : L_FB); lset(g, dbl ? L_DA : L_FA);
            xstore_from(g, r, k * step, dbl ? 0x39 : 0x38, dbl ? L_DA : L_FA);
        }
        return 1;
    }
    case 0x54: case 0x55: case 0x56: case 0x57: case 0xDB: case 0xDF: case 0xEB: case 0xEF: {   /* and/andn/or/xor */
        int kind = (o == 0x54 || o == 0xDB) ? 0 : (o == 0x55 || o == 0xDF) ? 1 : (o == 0x56 || o == 0xEB) ? 2 : 3;
        for (int k = 0; k < 2; k++) {
            xload(g, r, 8 * k, 0x29); if (kind == 1) { i64c(g, -1); E(0x85); }
            sload(g, x, 8 * k, 0x29);
            E(kind == 2 ? 0x84 : kind == 3 ? 0x85 : 0x83);
            lset(g, L_R); xstore_from(g, r, 8 * k, 0x37, L_R);
        }
        return 1;
    }
    case 0x2A: {                                                          /* cvtsi2ss / cvtsi2sd */
        int w = (x->rex & 8) ? 8 : 4;
        rm_get(g, x, w); if (w == 4) { E(0xA7); E(0xAC); }
        E(pre == 0xF2 ? 0xB9 : 0xB4);                                      /* f64/f32.convert_i64_s */
        if (pre == 0xF2) { lset(g, L_DA); xstore_from(g, r, 0, 0x39, L_DA); }
        else { lset(g, L_FA); xstore_from(g, r, 0, 0x38, L_FA); }
        return 1;
    }
    case 0x2C: case 0x2D: {                                               /* cvt(t)ss/sd2si */
        sload(g, x, 0, pre == 0xF2 ? 0x2B : 0x2A); if (pre == 0xF3) E(0xBB);
        if (o == 0x2D) E(0x9E);                                            /* f64.nearest */
        lset(g, L_DA);
        int w = (x->rex & 8) ? 8 : 4;
        cvt_to_int(g, w == 8);
        lset(g, L_R); reg_set_from(g, x, r, w, L_R);
        return 1;
    }
    case 0x5A:                                                            /* cvtss2sd / cvtsd2ss */
        if (pre == 0xF3) { sload(g, x, 0, 0x2A); E(0xBB); lset(g, L_DA); xstore_from(g, r, 0, 0x39, L_DA); return 1; }
        sload(g, x, 0, 0x2B); E(0xB6); lset(g, L_FA); xstore_from(g, r, 0, 0x38, L_FA);
        return 1;
    case 0x2E: case 0x2F: {                                               /* ucomiss/comiss/ucomisd/comisd */
        int dbl = p66;
        xload(g, r, 0, dbl ? 0x2B : 0x2A); if (!dbl) E(0xBB); lset(g, L_DA);
        sload(g, x, 0, dbl ? 0x2B : 0x2A); if (!dbl) E(0xBB); lset(g, L_DB);
        /* unordered: zf pf cf = 1; else zf = a == b, cf = a < b, pf = 0; of = sf = 0 */
        lget(g, L_DA); lget(g, L_DA); E(0x62); lget(g, L_DB); lget(g, L_DB); E(0x62); E(0x72); lset(g, L_EA);   /* unordered */
        lget(g, L_DA); lget(g, L_DB); E(0x61); lget(g, L_EA); E(0x72); flag_store(g, 1);
        lget(g, L_DA); lget(g, L_DB); E(0x63); lget(g, L_EA); E(0x72); flag_store(g, 0);
        lget(g, L_EA); flag_store(g, 4);
        flag_set_const(g, 3, 0); flag_set_const(g, 2, 0);
        return 1;
    }
    case 0xC6: {                                                          /* shufps / shufpd */
        uint8_t imm = (uint8_t)x->imm;
        if (p66) {
            xload(g, r, 8 * (imm & 1), 0x29); lset(g, L_A);
            sload(g, x, 8 * ((imm >> 1) & 1), 0x29); lset(g, L_B);
            xstore_from(g, r, 0, 0x37, L_A); xstore_from(g, r, 8, 0x37, L_B);
            return 1;
        }
        /* lanes 0,1 from the destination, 2,3 from the source: read all four first */
        xload(g, r, 4 * (imm & 3), 0x35); lset(g, L_A);
        xload(g, r, 4 * ((imm >> 2) & 3), 0x35); i64c(g, 32); E(0x86); lget(g, L_A); E(0x84); lset(g, L_A);
        sload(g, x, 4 * ((imm >> 4) & 3), 0x35); lset(g, L_B);
        sload(g, x, 4 * ((imm >> 6) & 3), 0x35); i64c(g, 32); E(0x86); lget(g, L_B); E(0x84); lset(g, L_B);
        xstore_from(g, r, 0, 0x37, L_A); xstore_from(g, r, 8, 0x37, L_B);
        return 1;
    }
    case 0x14: {                                                          /* unpcklps / unpcklpd */
        if (p66) { sload(g, x, 0, 0x29); lset(g, L_B); xstore_from(g, r, 8, 0x37, L_B); return 1; }
        xload(g, r, 0, 0x35); sload(g, x, 0, 0x35); i64c(g, 32); E(0x86); E(0x84); lset(g, L_A);
        xload(g, r, 4, 0x35); sload(g, x, 4, 0x35); i64c(g, 32); E(0x86); E(0x84); lset(g, L_B);
        xstore_from(g, r, 0, 0x37, L_A); xstore_from(g, r, 8, 0x37, L_B);
        return 1;
    }
    case 0x12: case 0x16:                                                 /* movhlps/movlps (12), movlhps/movhps (16) */
        if (x->mod == 3) { sload(g, x, o == 0x12 ? 8 : 0, 0x29); lset(g, L_R); xstore_from(g, r, o == 0x12 ? 0 : 8, 0x37, L_R); return 1; }
        sload(g, x, 0, 0x29); lset(g, L_R); xstore_from(g, r, o == 0x12 ? 0 : 8, 0x37, L_R);
        return 1;
    case 0x13: case 0x17:                                                 /* movlps/movhps m64, xmm */
        xload(g, r, o == 0x13 ? 0 : 8, 0x29); lset(g, L_R); sstore_from(g, x, 0, 0x37, L_R);
        return 1;
    }
    return 0;
}

/* one instruction; 0 = not translated here (the caller makes it a step) */
static int gen_ins(Gen* g, const JIns* x, JitFn* f)
{
    (void)f;
    if (x->lock || x->seg == 0x64 || (x->rep && x->map == 0)) return 0;
    int sz = (x->rex & 8) ? 8 : x->opsz ? 2 : 4;
    uint8_t need = x->live;
    uint8_t o = x->op;
    if (x->map == 0) {
        if (o < 0x40 && (o & 7) < 6) {                                  /* add/or/adc/sbb/and/sub/xor/cmp */
            int op = o >> 3, form = o & 7;
            if (op == 2 || op == 3) return 0;                            /* adc, sbb */
            int s = (form & 1) ? sz : 1;
            if (form == 4 || form == 5) {
                s = form == 4 ? 1 : sz;
                reg_get(g, x, 0, s); lset(g, L_A);
                i64c(g, x->imm & mask_s(s)); lset(g, L_B);
                alu_gen(g, op, s, need);
                if (op != 7) reg_set_from(g, x, 0, s, L_R);
                return 1;
            }
            if (x->mod != 3) ea_calc(g, x);
            if (form >= 2) { reg_get(g, x, x->reg, s); lset(g, L_A); rm_get(g, x, s); lset(g, L_B); }
            else { rm_get(g, x, s); lset(g, L_A); reg_get(g, x, x->reg, s); lset(g, L_B); }
            alu_gen(g, op, s, need);
            if (op != 7) { if (form >= 2) reg_set_from(g, x, x->reg, s, L_R); else rm_set_from(g, x, s, L_R); }
            return 1;
        }
        if (o >= 0x50 && o <= 0x57) {                                   /* push r64 */
            int r = (o & 7) | ((x->rex & 1) << 3);
            reg_get(g, x, r, 8); lset(g, L_B);
            reg_get(g, x, 4, 8); i64c(g, 8); E(0x7D); lset(g, L_R); reg_set_from(g, x, 4, 8, L_R);
            lget(g, L_R); ltee(g, L_A); E(0xA7); lget(g, L_A); i64c(g, 32); E(0x88); E(0xA7); i32c(g, 20); E(0x74); E(0x6A);
            lget(g, L_MEM); E(0x6A); lset(g, L_EA);
            mem_store_from(g, 8, L_B);
            return 1;
        }
        if (o >= 0x58 && o <= 0x5F) {                                   /* pop r64 */
            int r = (o & 7) | ((x->rex & 1) << 3);
            reg_get(g, x, 4, 8); ltee(g, L_A); E(0xA7); lget(g, L_A); i64c(g, 32); E(0x88); E(0xA7); i32c(g, 20); E(0x74); E(0x6A);
            lget(g, L_MEM); E(0x6A); lset(g, L_EA);
            mem_load(g, 8); lset(g, L_B);
            lget(g, L_A); i64c(g, 8); E(0x7C); lset(g, L_R); reg_set_from(g, x, 4, 8, L_R);
            reg_set_from(g, x, r, 8, L_B);
            return 1;
        }
        if (o >= 0xB8 && o <= 0xBF) {                                   /* mov r, imm */
            int r = (o & 7) | ((x->rex & 1) << 3);
            i64c(g, x->imm & mask_s(sz)); lset(g, L_R); reg_set_from(g, x, r, sz, L_R);
            return 1;
        }
        if (o >= 0xB0 && o <= 0xB7) {
            int r = (o & 7) | ((x->rex & 1) << 3);
            i64c(g, x->imm & 0xFF); lset(g, L_R); reg_set_from(g, x, r, 1, L_R);
            return 1;
        }
        switch (o) {
        case 0x88: case 0x89: {                                          /* mov r/m, r */
            int s = o == 0x88 ? 1 : sz;
            if (x->mod != 3) ea_calc(g, x);
            reg_get(g, x, x->reg, s); lset(g, L_R); rm_set_from(g, x, s, L_R);
            return 1;
        }
        case 0x8A: case 0x8B: {                                          /* mov r, r/m */
            int s = o == 0x8A ? 1 : sz;
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, s); lset(g, L_R); reg_set_from(g, x, x->reg, s, L_R);
            return 1;
        }
        case 0xC6: case 0xC7: {                                          /* mov r/m, imm */
            if (((x->mrm >> 3) & 7) != 0) return 0;
            int s = o == 0xC6 ? 1 : sz;
            if (x->mod != 3) ea_calc(g, x);
            i64c(g, x->imm & mask_s(s)); lset(g, L_R); rm_set_from(g, x, s, L_R);
            return 1;
        }
        case 0x8D:                                                       /* lea */
            if (x->mod == 3) return 0;
            i64c(g, x->disp);
            if (x->base >= 0) { reg_get(g, x, x->base, 8); E(0x7C); }
            if (x->index >= 0) { reg_get(g, x, x->index, 8); if (x->scale) { i64c(g, x->scale); E(0x86); } E(0x7C); }
            if (x->asz) { i64c(g, 0xFFFFFFFFll); E(0x83); }
            lset(g, L_R); reg_set_from(g, x, x->reg, sz, L_R);
            return 1;
        case 0x63:                                                       /* movsxd */
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, 4); E(0xA7); E(0xAC); lset(g, L_R); reg_set_from(g, x, x->reg, sz, L_R);
            return 1;
        case 0x84: case 0x85: {                                          /* test */
            int s = o == 0x84 ? 1 : sz;
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, s); reg_get(g, x, x->reg, s); E(0x83); lset(g, L_R);
            if (need & F_CF) flag_set_const(g, 0, 0);
            if (need & F_OF) flag_set_const(g, 3, 0);
            flags_zsp(g, s, need);
            return 1;
        }
        case 0xA8: case 0xA9: {
            int s = o == 0xA8 ? 1 : sz;
            reg_get(g, x, 0, s); i64c(g, x->imm & mask_s(s)); E(0x83); lset(g, L_R);
            if (need & F_CF) flag_set_const(g, 0, 0);
            if (need & F_OF) flag_set_const(g, 3, 0);
            flags_zsp(g, s, need);
            return 1;
        }
        case 0x69: case 0x6B: {                                          /* imul r, r/m, imm */
            /* the low bits of the product don't depend on signedness; CF/OF (signed overflow) only when read later */
            int fl = need & (F_CF | F_OF);
            if (fl && sz != 4) return 0;
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, sz);
            if (fl) { E(0xA7); E(0xAC); }                                 /* sign-extend the 32-bit operand */
            i64c(g, x->imm); E(0x7E); lset(g, L_R);                        /* i64.mul */
            if (need & F_CF) { lget(g, L_R); lget(g, L_R); E(0xA7); E(0xAC); E(0x52); flag_store(g, 0); }
            if (need & F_OF) { lget(g, L_R); lget(g, L_R); E(0xA7); E(0xAC); E(0x52); flag_store(g, 3); }
            reg_set_from(g, x, x->reg, sz, L_R);
            return 1;
        }
        case 0xF6: case 0xF7: {
            int sub = (x->mrm >> 3) & 7, s = o == 0xF6 ? 1 : sz;
            if (sub == 0) {                                               /* test r/m, imm */
                if (x->mod != 3) ea_calc(g, x);
                rm_get(g, x, s); i64c(g, x->imm & mask_s(s)); E(0x83); lset(g, L_R);
                if (need & F_CF) flag_set_const(g, 0, 0);
                if (need & F_OF) flag_set_const(g, 3, 0);
                flags_zsp(g, s, need);
                return 1;
            }
            if (o == 0xF7 && (sub == 6 || sub == 7) && sz >= 4) {
                /* div / idiv r/m, as compilers emit them: the high half (rdx/edx) is the sign (cdq/cqo) or zero (xor) of
                   the low one. Anything else (and a zero divisor or the one overflowing quotient, which fault) goes to
                   the interpreter, which raises what x86 does */
                int sg = sub == 7;
                if (x->mod != 3) ea_calc(g, x);
                rm_get(g, x, sz); if (sz == 4 && sg) { E(0xA7); E(0xAC); } lset(g, L_B);
                reg_get(g, x, 0, sz); if (sz == 4 && sg) { E(0xA7); E(0xAC); } lset(g, L_A);
                lget(g, L_B); E(0x50);                                    /* divisor == 0 */
                reg_get(g, x, 2, sz);
                if (sg) { lget(g, L_A); i64c(g, 63); E(0x87); i64c(g, mask_s(sz)); E(0x83); } else i64c(g, 0);
                E(0x52); E(0x72);                                         /* | rdx != the expected high half */
                if (sg) {
                    lget(g, L_B); i64c(g, -1); E(0x51);
                    lget(g, L_A); i64c(g, sz == 8 ? INT64_MIN : (int64_t)INT32_MIN); E(0x51);
                    E(0x71); E(0x72);                                     /* | MIN / -1 */
                }
                E(0x04); E(0x40);
                RegState st = rsave(g);
                step_ins(g, x);
                E(0x05);
                rrestore(g, st);
                lget(g, L_A); lget(g, L_B); E(sg ? 0x7F : 0x80); lset(g, L_R); reg_set_from(g, x, 0, sz, L_R);
                lget(g, L_A); lget(g, L_B); E(sg ? 0x81 : 0x82); lset(g, L_R); reg_set_from(g, x, 2, sz, L_R);
                rflush(g);
                E(0x0B);
                rforget(g);
                return 1;
            }
            return 0;
        }
        case 0x80: case 0x81: case 0x83: {                               /* alu r/m, imm */
            int op = (x->mrm >> 3) & 7;
            if (op == 2 || op == 3) return 0;
            int s = o == 0x80 ? 1 : sz;
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, s); lset(g, L_A);
            i64c(g, x->imm & mask_s(s)); lset(g, L_B);
            alu_gen(g, op, s, need);
            if (op != 7) rm_set_from(g, x, s, L_R);
            return 1;
        }
        case 0xFE: case 0xFF: {                                          /* inc / dec; push r/m */
            int sub = (x->mrm >> 3) & 7, s = o == 0xFE ? 1 : sz;
            if (sub == 6 && o == 0xFF) {
                if (x->mod != 3) ea_calc(g, x);
                rm_get(g, x, 8); lset(g, L_B);
                reg_get(g, x, 4, 8); i64c(g, 8); E(0x7D); lset(g, L_R); reg_set_from(g, x, 4, 8, L_R);
                lget(g, L_R); ltee(g, L_A); E(0xA7); lget(g, L_A); i64c(g, 32); E(0x88); E(0xA7); i32c(g, 20); E(0x74); E(0x6A);
                lget(g, L_MEM); E(0x6A); lset(g, L_EA);
                mem_store_from(g, 8, L_B);
                return 1;
            }
            if (sub > 1) return 0;
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, s); lset(g, L_A);
            lget(g, L_A); i64c(g, 1); E(sub ? 0x7D : 0x7C); if (s != 8) { i64c(g, mask_s(s)); E(0x83); } lset(g, L_R);
            if (need & F_OF) {                                           /* inc: r == sign bit; dec: a == sign bit */
                lget(g, sub ? L_A : L_R); i64c(g, (int64_t)(1ull << (8 * s - 1))); E(0x51); flag_store(g, 3);
            }
            flags_zsp(g, s, need);
            rm_set_from(g, x, s, L_R);
            return 1;
        }
        case 0xC1: case 0xD1: {                                          /* shl / shr / sar by a constant */
            int sub = (x->mrm >> 3) & 7;
            if (sub != 4 && sub != 5 && sub != 7) return 0;
            unsigned cnt = o == 0xD1 ? 1 : (unsigned)(x->imm & (sz == 8 ? 63 : 31));
            if (x->mod != 3) ea_calc(g, x);
            if (!cnt) { if (sz == 4 && x->mod == 3) { rm_get(g, x, 4); lset(g, L_R); rm_set_from(g, x, 4, L_R); } return 1; }
            if (cnt == 1 && (need & F_OF)) return 0;
            int bits = 8 * sz;
            rm_get(g, x, sz); lset(g, L_A);
            if (sub == 7 && sz != 8) { lget(g, L_A); i64c(g, 64 - bits); E(0x86); i64c(g, 64 - bits); E(0x87); lset(g, L_A); }
            lget(g, L_A); i64c(g, cnt); E(sub == 4 ? 0x86 : sub == 5 ? 0x88 : 0x87);
            if (sz != 8) { i64c(g, mask_s(sz)); E(0x83); }
            lset(g, L_R);
            if (need & F_CF) {
                lget(g, L_A);
                if (sub == 4) { i64c(g, bits - (int)cnt); E(0x88); } else { i64c(g, (int)cnt - 1); E(sub == 5 ? 0x88 : 0x87); }
                E(0xA7); i32c(g, 1); E(0x71); flag_store(g, 0);
            }
            flags_zsp(g, sz, need);
            rm_set_from(g, x, sz, L_R);
            return 1;
        }
        case 0x98:
            if (sz == 8) { reg_get(g, x, 0, 4); E(0xA7); E(0xAC); lset(g, L_R); reg_set_from(g, x, 0, 8, L_R); return 1; }
            return 0;
        case 0x99:
            if (sz == 8) { reg_get(g, x, 0, 8); i64c(g, 63); E(0x87); lset(g, L_R); reg_set_from(g, x, 2, 8, L_R); return 1; }
            if (sz == 4) { reg_get(g, x, 0, 4); E(0xA7); i32c(g, 31); E(0x75); E(0xAD); lset(g, L_R); reg_set_from(g, x, 2, 4, L_R); return 1; }
            return 0;
        case 0x90: return x->rep ? 0 : 1;
        }
        return 0;
    }
    if (x->map == 1) {
        if (o == 0x1F) return 1;                                         /* nop r/m */
        if (o >= 0x90 && o <= 0x9F) {                                    /* setcc */
            if (x->mod != 3) ea_calc(g, x);
            cond_get(g, o & 15); E(0xAD); lset(g, L_R); rm_set_from(g, x, 1, L_R);
            return 1;
        }
        if (o >= 0x40 && o <= 0x4F) {                                    /* cmovcc */
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, sz); lset(g, L_B);
            reg_get(g, x, x->reg, sz); lset(g, L_A);
            lget(g, L_B); lget(g, L_A); cond_get(g, o & 15); E(0x1B); lset(g, L_R);
            reg_set_from(g, x, x->reg, sz, L_R);
            return 1;
        }
        if (o == 0xB6 || o == 0xB7 || o == 0xBE || o == 0xBF) {          /* movzx / movsx */
            int s = (o & 1) ? 2 : 1;
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, s);
            if (o >= 0xBE) E(s == 1 ? 0xC2 : 0xC3);
            lset(g, L_R);
            if (sz != 8) { lget(g, L_R); i64c(g, mask_s(sz)); E(0x83); lset(g, L_R); }
            reg_set_from(g, x, x->reg, sz, L_R);
            return 1;
        }
        if (gen_sse(g, x)) return 1;
        if (o == 0xAF && !(need & (F_CF | F_OF))) {                       /* imul r, r/m (flags unused) */
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, sz); if (sz == 4) { E(0xA7); E(0xAC); } else if (sz == 2) E(0xC3);
            reg_get(g, x, x->reg, sz); if (sz == 4) { E(0xA7); E(0xAC); } else if (sz == 2) E(0xC3);
            E(0x7E); lset(g, L_R);
            reg_set_from(g, x, x->reg, sz, L_R);
            return 1;
        }
    }
    return 0;
}

/* flags each instruction reads and writes (for liveness). Anything not known here counts as reading them all: it may
   be left to the interpreter, which keeps the flags it needs in memory itself */
static void flag_use(const JIns* x, uint8_t* rd, uint8_t* wr)
{
    *rd = F_ALL; *wr = 0;
    uint8_t o = x->op;
    if (x->kind != K_PLAIN && x->kind != K_JMP) { if (x->kind == K_JCC) *rd = F_ALL; return; }
    if (x->kind == K_JMP) { *rd = 0; return; }
    if (x->map == 0) {
        if (o < 0x40 && (o & 7) < 6) { int op = o >> 3; *rd = (op == 2 || op == 3) ? F_CF : 0; *wr = F_ALL; return; }
        if ((o >= 0x50 && o <= 0x5F) || (o >= 0x88 && o <= 0x8B) || o == 0x8D || o == 0x63 || (o >= 0xB0 && o <= 0xBF) ||
            o == 0xC6 || o == 0xC7 || o == 0x90 || o == 0x98 || o == 0x99) { *rd = 0; return; }
        switch (o) {
        case 0x84: case 0x85: case 0xA8: case 0xA9: *rd = 0; *wr = F_ALL; return;
        case 0x69: case 0x6B: *rd = 0; *wr = F_ALL; return;                /* imul r, r/m, imm (only CF/OF defined after) */
        case 0xF6: case 0xF7: {                                           /* test/not/neg/mul/imul/div/idiv r/m */
            int sub = (x->mrm >> 3) & 7;
            *rd = 0;
            if (sub != 2) *wr = F_ALL;
            return;
        }
        case 0x80: case 0x81: case 0x83: { int op = (x->mrm >> 3) & 7; *rd = (op == 2 || op == 3) ? F_CF : 0; *wr = F_ALL; return; }
        case 0xFE: case 0xFF: {
            int sub = (x->mrm >> 3) & 7;
            if (sub < 2) { *rd = 0; *wr = F_ZF | F_SF | F_OF | F_PF; }
            else if (sub == 6) *rd = 0;
            return;
        }
        case 0xC1: case 0xD1: {
            int sub = (x->mrm >> 3) & 7;
            unsigned cnt = o == 0xD1 ? 1 : (unsigned)(x->imm & ((x->rex & 8) ? 63 : 31));
            if ((sub == 4 || sub == 5 || sub == 7) && cnt) { *rd = 0; *wr = cnt == 1 ? F_ALL : (F_CF | F_ZF | F_SF | F_PF); }
            return;
        }
        }
        return;
    }
    if (x->map == 1) {
        if (o == 0x1F || o == 0xB6 || o == 0xB7 || o == 0xBE || o == 0xBF) { *rd = 0; return; }
        if (o == 0x2E || o == 0x2F) { *rd = 0; *wr = F_ALL; return; }
        /* the other SSE forms never touch the flags */
        if ((o >= 0x10 && o <= 0x17) || (o >= 0x28 && o <= 0x2D) || (o >= 0x50 && o <= 0x7F) || o == 0xC6 || o == 0xD6 ||
            (o >= 0xD0 && o <= 0xFE)) { *rd = 0; return; }
        if (o == 0xAF) { *rd = 0; *wr = F_ALL; return; }
    }
}

/* ---- translating one function */
static int cmp_u64(const void* a, const void* b) { uint64_t x = *(const uint64_t*)a, y = *(const uint64_t*)b; return x < y ? -1 : x > y; }
static int cmp_ins(const void* a, const void* b) { uint64_t x = ((const JIns*)a)->at, y = ((const JIns*)b)->at; return x < y ? -1 : x > y; }

static JitEntry jit_translate(JitFn* f)
{
    static int log = -1;
    if (log < 0) log = (int)host_query_hex("jitlog");
    uint64_t start = f->start, limit = start + (f->size ? f->size : 0x800);
    if (limit > MEM_SIZE) limit = MEM_SIZE;
    jbase = start; jbytes = G2H(start);
    /* decode everything reachable inside the window */
    JIns* ins = malloc(sizeof(JIns) * JIT_MAX_INS);
    int n = 0;
    uint64_t* work = malloc(sizeof(uint64_t) * (JIT_MAX_INS + 16));
    uint64_t* leaders = malloc(sizeof(uint64_t) * (JIT_MAX_INS * 2 + 16));
    int nw = 0, nl = 0;
    work[nw++] = start; leaders[nl++] = start;
    /* a small open-addressing set of decoded addresses */
    unsigned scap = 16384; uint64_t* seen = calloc(scap, 8);
    #define SEEN_ADD(a) ({ unsigned _k = (unsigned)(((a) * 0x9E3779B97F4A7C15ull) >> 50) & (scap - 1); int _new = 1; \
        while (seen[_k]) { if (seen[_k] == (a)) { _new = 0; break; } _k = (_k + 1) & (scap - 1); } if (_new) seen[_k] = (a); _new; })
    int ok = 1;
    while (nw && ok) {
        uint64_t a = work[--nw];
        for (;;) {
            if (!SEEN_ADD(a)) break;
            if (n >= JIT_MAX_INS) { ok = 0; break; }
            JIns* x = &ins[n];
            if (!jdecode(a, limit, x)) { x->at = a; x->next = a; x->kind = K_STOP; x->op = 0; x->map = 9; n++; break; }
            n++;
            if (x->kind == K_JCC || x->kind == K_JMP) {
                uint64_t t = jtarget(x);
                if (t >= start && t < limit && nw < JIT_MAX_INS) { work[nw++] = t; leaders[nl++] = t; }
                if (x->kind == K_JMP) break;
                leaders[nl++] = x->next;
            }
            if (x->kind == K_RET || x->kind == K_JMPI || x->kind == K_STOP) break;
            a = x->next;
        }
    }
    free(seen); free(work);
    if (!ok || !n) {
#ifdef DYNX64_TEST
        fprintf(stderr, "[jit] %llx: nothing to translate (ok %d, n %d)\n", (unsigned long long)start, ok, n);
#endif
        free(ins); free(leaders); return NULL;
    }
    qsort(ins, (size_t)n, sizeof *ins, cmp_ins);
    qsort(leaders, (size_t)nl, sizeof *leaders, cmp_u64);
    int nb = 0;
    for (int i = 0; i < nl; i++) if (!i || leaders[i] != leaders[i - 1]) leaders[nb++] = leaders[i];
    /* blocks: every leader that is an instruction start; an instruction after a gap (not the previous one's end) too */
    int nblk = 0;
    for (int i = 0, j = 0; i < n; i++) {
        while (j < nb && leaders[j] < ins[i].at) j++;
        int lead = (j < nb && leaders[j] == ins[i].at) || i == 0 || ins[i - 1].next != ins[i].at ||
                   ins[i - 1].kind == K_JMP || ins[i - 1].kind == K_RET || ins[i - 1].kind == K_JMPI || ins[i - 1].kind == K_STOP;
        ins[i].block = lead ? nblk++ : -1;
    }
    free(leaders);
    f->nblocks = nblk;
    f->blocks = malloc(sizeof(uint64_t) * (size_t)(nblk ? nblk : 1));
    for (int i = 0; i < n; i++) if (ins[i].block >= 0) f->blocks[ins[i].block] = ins[i].at;
    /* flag liveness, backwards within each block; everything is live at a block's end */
    {
        uint8_t live = F_ALL;
        for (int i = n - 1; i >= 0; i--) {
            if (i == n - 1 || ins[i + 1].block >= 0) live = F_ALL;
            ins[i].live = live;
            uint8_t rd, wr;
            flag_use(&ins[i], &rd, &wr);
            if (ins[i].map == 9) rd = F_ALL;
            live = (uint8_t)((live & ~wr) | rd);
        }
    }
    /* code */
    WBuf w = { 0 };
    Gen gg = { &w, nblk, 0 }, *g = &gg;
    int untranslated = 0;
    /* locals: 2 i32 (pc, ea), 3 i64 (a, b, r), 1 i32 (t) */
    wuleb(&w, 6); wuleb(&w, 2); wput(&w, 0x7F); wuleb(&w, 3); wput(&w, 0x7E); wuleb(&w, 1); wput(&w, 0x7F);
    wuleb(&w, 2); wput(&w, 0x7D); wuleb(&w, 2); wput(&w, 0x7C); wuleb(&w, 16); wput(&w, 0x7E);
    /* pc = block of start (0, since start is the lowest decoded address? not always: find it) */
    int start_blk = 0;
    for (int i = 0; i < n; i++) if (ins[i].at == start) { start_blk = ins[i].block; break; }
    i32c(g, start_blk); lset(g, L_PC);
    E(0x03); E(0x40);                                                    /* loop $L */
    E(0x02); E(0x40);                                                    /* block $exit */
    for (int b = nblk - 1; b >= 0; b--) { E(0x02); E(0x40); }            /* block $X_{n-1} .. $X_0 */
    lget(g, L_PC);
    E(0x0E); wuleb(&w, (uint64_t)nblk);
    for (int b = 0; b < nblk; b++) wuleb(&w, (uint64_t)b);
    wuleb(&w, (uint64_t)nblk);                                           /* default: $exit */
    int bcur = -1;
    for (int i = 0; i < n; i++) {
        JIns* x = &ins[i];
        if (x->block >= 0) {
            /* the previous block falls through into this one when it ends without a jump; otherwise it already left */
            rflush(g);                                                   /* falling through: the struct must be right */
            E(0x0B);                                                     /* end of $X_{block}: code of block follows */
            rforget(g);
            bcur = x->block;
            g->cur = bcur;
        }
        if (x->map == 9) { exit_at(g, x->at); continue; }                /* not decodable: the interpreter takes it */
        /* fell into an address that starts another block without an explicit edge: handled by block order */
        switch (x->kind) {
        case K_JCC: {
            uint64_t t = jtarget(x);
            int tb = -1;
            for (int k = 0; k < n; k++) if (ins[k].at == t && ins[k].block >= 0) { tb = ins[k].block; break; }
            int cc = x->map == 1 ? x->op & 15 : x->op & 15;
            cond_get(g, cc);
            E(0x04); E(0x40);
            RegState keep = rsave(g);
            rflush(g);
            if (t <= x->at) {                                            /* a loop: spend the budget */
                i32c(g, (int32_t)(uintptr_t)&rt_loop_budget); i32c(g, (int32_t)(uintptr_t)&rt_loop_budget); mem(g, 0x28, 2, 0);
                i32c(g, 1); E(0x6B); ltee(g, L_T); mem(g, 0x36, 2, 0);
                lget(g, L_T); i32c(g, 0); E(0x48);
                E(0x04); E(0x40); lget(g, L_D); i64c(g, (int64_t)x->at); call_raw(g, (void*)jit_h_tick, 3); E(0x0B);
            }
            if (tb >= 0) { g->cur = bcur; i32c(g, tb); lset(g, L_PC); E(0x0C); wuleb(&w, (uint64_t)(depth_to_loop(g) + 1)); }
            else exit_at(g, t);
            rrestore(g, keep);
            E(0x0B);
            /* not taken: falls through to the next instruction; if that isn't the next block, go there */
            if (i + 1 < n && ins[i + 1].at != x->next) {
                int fb = -1;
                for (int k = 0; k < n; k++) if (ins[k].at == x->next && ins[k].block >= 0) { fb = ins[k].block; break; }
                if (fb >= 0) goto_block(g, fb); else exit_at(g, x->next);
            } else if (i + 1 >= n) exit_at(g, x->next);
            break;
        }
        case K_JMP: {
            uint64_t t = jtarget(x);
            int tb = -1;
            for (int k = 0; k < n; k++) if (ins[k].at == t && ins[k].block >= 0) { tb = ins[k].block; break; }
            if (tb >= 0) {
                if (t <= x->at) {
                    rflush(g);                                           /* (a thread switch may look at the registers) */
                    i32c(g, (int32_t)(uintptr_t)&rt_loop_budget); i32c(g, (int32_t)(uintptr_t)&rt_loop_budget); mem(g, 0x28, 2, 0);
                    i32c(g, 1); E(0x6B); ltee(g, L_T); mem(g, 0x36, 2, 0);
                    lget(g, L_T); i32c(g, 0); E(0x48);
                    E(0x04); E(0x40); lget(g, L_D); i64c(g, (int64_t)x->at); call_raw(g, (void*)jit_h_tick, 3); E(0x0B);
                }
                goto_block(g, tb);
            } else { lget(g, L_D); i64c(g, (int64_t)t); call_helper(g, (void*)jit_h_jump, 1); dispatch_after(g); }
            break;
        }
        case K_CALL:
            store_ip(g, x->next);
            /* the target is read from the code each time: Mono rewrites call sites once a trampoline has resolved */
            lget(g, L_D);
            i64c(g, (int64_t)x->next);
            lget(g, L_MEM); i32c(g, (int32_t)GX(x->next - 4)); E(0x6A); mem(g, 0x34, 0, 0);    /* i64.load32_s */
            E(0x7C);
            call_helper(g, (void*)jit_h_call, 1);
            status_check(g);
            if (i + 1 >= n || ins[i + 1].at != x->next) exit_at(g, x->next);
            break;
        case K_CALLI:
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, 8); lset(g, L_B);
            store_ip(g, x->next);
            lget(g, L_D); lget(g, L_B); call_helper(g, (void*)jit_h_call, 1);
            status_check(g);
            if (i + 1 >= n || ins[i + 1].at != x->next) exit_at(g, x->next);
            break;
        case K_JMPI:
            if (x->mod != 3) ea_calc(g, x);
            rm_get(g, x, 8); lset(g, L_B);
            lget(g, L_D); lget(g, L_B); call_helper(g, (void*)jit_h_jump, 1);
            dispatch_after(g);
            break;
        case K_RET:
            if (x->op == 0xC3 && !x->rep) {
                /* the usual return, to the caller that entered this frame: decided here, without leaving the wasm
                   (a million returns a second in Side Effects each went out to jit_h_ret and back) */
                rload(g, 4);
                lget(g, L_REG0 + 4); ltee(g, L_A); E(0xA7);
                lget(g, L_A); i64c(g, 32); E(0x88); E(0xA7); i32c(g, 20); E(0x74); E(0x6A);
                lget(g, L_MEM); E(0x6A);
                mem(g, 0x29, 0, 0);                                           /* i64 [rsp] */
                lget(g, L_D); mem(g, 0x29, 3, O_EXPECT);
                E(0x51);                                                      /* i64.eq */
                E(0x04); E(0x40);                                             /* if */
                {
                    RegState st = rsave(g);
                    lget(g, L_REG0 + 4); i64c(g, 8); E(0x7C); lset(g, L_REG0 + 4); g->dt[4] = 1;
                    rflush(g);
                    i32c(g, DONE); E(0x0F);                                   /* return DONE */
                    rrestore(g, st);
                }
                E(0x0B);                                                      /* end */
                lget(g, L_D); call_helper(g, (void*)jit_h_ret, 2); dispatch_after(g);
            }
            else step_ins(g, x);
            break;
        case K_STOP:
            step_ins(g, x);
            break;
        default:
            if (!gen_ins(g, x, f)) { step_ins(g, x); untranslated++; }
            if (i + 1 < n && ins[i + 1].at != x->next) {                 /* the next decoded one isn't this one's successor */
                int fb = -1;
                for (int k = 0; k < n; k++) if (ins[k].at == x->next && ins[k].block >= 0) { fb = ins[k].block; break; }
                if (fb >= 0) goto_block(g, fb); else exit_at(g, x->next);
            } else if (i + 1 >= n) exit_at(g, x->next);
        }
    }
    E(0x0B);                                                             /* end $exit */
    rforget(g);                                                          /* reached only by br_table's default */
    exit_at(g, f->start);                                                /* (unreachable in practice) */
    E(0x0B);                                                             /* end loop */
    i32c(g, JIT_EXIT); E(0x0B);                                          /* function end */
    /* the module */
    WBuf m = { 0 };
    static const uint8_t head[] = { 0x00, 0x61, 0x73, 0x6D, 0x01, 0x00, 0x00, 0x00 };
    wbytes(&m, head, 8);
    /* types */
    static const uint8_t types[] = { 0x04,
        0x60, 0x03, 0x7F, 0x7F, 0x7F, 0x01, 0x7F,
        0x60, 0x02, 0x7F, 0x7E, 0x01, 0x7F,
        0x60, 0x01, 0x7F, 0x01, 0x7F,
        0x60, 0x02, 0x7F, 0x7E, 0x00 };
    wput(&m, 0x01); wuleb(&m, sizeof types); wbytes(&m, types, sizeof types);
    /* imports: env.memory (memory, min 0), env.table (funcref table, min 0) */
    static const uint8_t imps[] = { 0x02,
        0x03, 'e', 'n', 'v', 0x06, 'm', 'e', 'm', 'o', 'r', 'y', 0x02, 0x00, 0x00,
        0x03, 'e', 'n', 'v', 0x05, 't', 'a', 'b', 'l', 'e', 0x01, 0x70, 0x00, 0x00 };
    wput(&m, 0x02); wuleb(&m, sizeof imps); wbytes(&m, imps, sizeof imps);
    wput(&m, 0x03); wuleb(&m, 2); wuleb(&m, 1); wuleb(&m, 0);            /* one function of type 0 */
    static const uint8_t exps[] = { 0x01, 0x01, 'f', 0x00, 0x00 };
    wput(&m, 0x07); wuleb(&m, sizeof exps); wbytes(&m, exps, sizeof exps);
    /* code */
    WBuf body = { 0 };
    wuleb(&body, 1); wuleb(&body, (uint64_t)w.n); wbytes(&body, w.b, w.n);
    wput(&m, 0x0A); wuleb(&m, (uint64_t)body.n); wbytes(&m, body.b, body.n);
    free(body.b); free(w.b);
    int idx = uew_jit_compile(m.b, m.n);
    if (log) host_log("[jit] %llx: %d instructions in %d blocks, %d left to the interpreter, %d bytes of wasm -> %s",
                      (unsigned long long)start, n, nblk, untranslated, m.n, idx ? "ok" : "failed");
    free(m.b); free(ins);
    if (idx && dyn_profile_enabled()) { jit_stats[0]++; jit_stats[1] += (uint64_t)n; jit_stats[2] += (uint64_t)untranslated; }
    return idx ? (JitEntry)(uintptr_t)idx : NULL;
}

static int jit_enter(CPU* c, DX* d)
{
#ifdef DYNX64_TEST
    static int said; if (!said++) fprintf(stderr, "[jit] enter %llx\n", (unsigned long long)d->start);
#endif
    static int on = -1;
#ifdef UEW_THREADS
    on = 0;                           /* the translations bake in the address of a per-thread budget: coop builds only */
#endif
    if (on < 0) on = !host_query_flag("nojit");
    if (!on) return JIT_NONE;
    unsigned ck = (unsigned)((d->start * 0x9E3779B97F4A7C15ull) >> 48);
    JitFn* f = jcache[ck].start == d->start ? jcache[ck].f : NULL;
    if (!f) { f = jit_lookup(d->start, 1); if (f) { jcache[ck].start = d->start; jcache[ck].f = f; } }
    if (!f || f->calls < 0) return JIT_NONE;
    if (f->fn && memcmp(G2H(f->start), f->head, 16)) {                /* other code at this address now */
        f->fn = NULL; f->calls = 0; free(f->blocks); f->blocks = NULL;
    }
    if (!f->fn) {
        if (++f->calls < JIT_HOT) return JIT_NONE;
        memcpy(f->head, G2H(f->start), 16);
        f->fn = jit_translate(f);
        if (!f->fn) { f->calls = -1; return JIT_NONE; }
    }
    d->jf = f;
    if (dyn_profile_enabled()) jit_cnt[5]++;
    return f->fn(c, d, (uint32_t)(uintptr_t)MEM);
}
/* an indirect jump out of the function being run: Mono's trampolines (IMT, delegate invoke...) end with jmp to the
   method. The frame keeps its return address, so it simply goes on in the target's translation, counted as an entry
   (a target only ever jumped to becomes hot too). Before, the method ran interpreted in the trampoline's frame: in
   Side Effects that was most of what was still interpreted */
static int jit_tail(CPU* c, DX* d, uint64_t t)
{
    static int nest;
    if (nest > 48) return JIT_NONE;                       /* chains of tail jumps nest host frames: let the interpreter go on */
    d->start = t;
    d->ip = t;
    nest++;
    int r = jit_enter(c, d);
    nest--;
    return r;
}
#else
static int jit_enter(CPU* c, DX* d) { (void)c; (void)d; return JIT_NONE; }
static int jit_tail(CPU* c, DX* d, uint64_t t) { (void)c; (void)d; (void)t; return JIT_NONE; }
void dynx64_code_extent(uint64_t start, uint64_t size) { (void)start; (void)size; }
#endif
