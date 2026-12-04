/* x64 structured exception handling: what ntdll does for 64-bit games (C++ throw/catch, __try/__except/__finally).

   The language handlers (__CxxFrameHandler4/3, __GSHandlerCheck_*) are the game's own code or in the lifted vcruntime
   DLLs; this file is the system side: .pdata lookup, RtlVirtualUnwind (the unwind codes), the dispatch that
   RaiseException starts, RtlUnwindEx (destructors and __finally blocks of the frames being left, then the catch
   itself through STATUS_UNWIND_CONSOLIDATE) and the resume.

   The guest stack is real (calls push return addresses, prologues save registers), so the unwinder walks it as on
   Windows. Two things differ:
   - native frames: the runtime calls guest code (handlers, the catch callback) with RET_SENTINEL as the return
     address. Each such call records which context the walk continues from past it (the raise point for the
     dispatcher, the catching frame for a catch block), as Windows' dispatcher frames do.
   - resuming: a continuation is in the middle of a lifted function. Every function with a try block takes a host
     setjmp on entry (rt_eh_slot64, from the lifter; keyed by its entry rsp); the resume longjmps there with the
     target registers in the CPU struct and runs the continuation (lifted as an entry point), after which that host
     frame returns for the function. */
#include <setjmp.h>
#include <stdlib.h>
#include "host.h"
#include "sched.h"

void rt_backtrace(CPU* c, const char* tag);
void rt_call(CPU* c, uint64_t t);
void rt_trap(CPU* c, uint64_t pc, const char* what);
GuestFn rt_lookup_fn(uint64_t t);
void rt_exit(int code);

enum { UNW_EHANDLER = 1, UNW_UHANDLER = 2, EH_NONCONTINUABLE = 1, EH_UNWINDING = 2, EH_EXIT_UNWIND = 4,
       EH_TARGET_UNWIND = 0x20 };
#define STATUS_UNWIND 0xC0000027u
#define STATUS_UNWIND_CONSOLIDATE 0x80000029u
#define CTX_SIZE 0x4D0

typedef struct { uint64_t r[16], rip; XMM x[16]; uint32_t mxcsr; } Ctx;

/* ---- per thread state ---- */
enum { SLOT_CHUNK = 256, SLOT_CHUNKS = 128, NFRAMES = 128 };
typedef struct { uint64_t key, fn; jmp_buf host; } Slot;
typedef struct { uint64_t slot; Ctx ctx; } NFrame;
typedef struct {
    Slot* chunk[SLOT_CHUNKS];
    int n, nnf;
    NFrame nf[NFRAMES];
    uint64_t land_rip;
} Eh;

static Eh* me(void)
{
    GThread* t = sched_current();
    if (!t) return NULL;
    if (!t->eh) t->eh = calloc(1, sizeof(Eh));
    return (Eh*)t->eh;
}
static Slot* slot_at(Eh* e, int i) { return &e->chunk[i / SLOT_CHUNK][i % SLOT_CHUNK]; }

static void stack_check(CPU* c, uint64_t sp, uint64_t fn);
static int dbg(void);
static uint64_t last_resume_rip, last_resume_sp;
static struct { uint64_t fn, sp, ret; unsigned n; } ring[256];
static unsigned ring_n;
static void ring_add(uint64_t fn, uint64_t sp, uint64_t ret)
{
    if (ring_n && ring[(ring_n - 1) & 255].fn == fn && ring[(ring_n - 1) & 255].sp == sp) { ring[(ring_n - 1) & 255].n++; return; }
    ring[ring_n & 255].fn = fn; ring[ring_n & 255].sp = sp; ring[ring_n & 255].ret = ret; ring[ring_n & 255].n = 1; ring_n++;
}
static void ring_dump(void)
{
    for (unsigned i = ring_n > 256 ? ring_n - 256 : 0; i < ring_n; i++)
        host_log("[seh]   entry %llx rsp %llx ret %llx x%u", (unsigned long long)ring[i & 255].fn, (unsigned long long)ring[i & 255].sp,
                 (unsigned long long)ring[i & 255].ret, ring[i & 255].n);
}

/* function entry (sp: rsp there, pointing at the return address) */
jmp_buf* rt_eh_slot64(CPU* c, uint64_t sp, uint64_t fn)
{
    static jmp_buf spare;
    if (dbg() >= 3) stack_check(c, sp, fn);
    if (dbg()) ring_add(fn, sp, LD64(sp));
    Eh* e = me();
    if (!e) return &spare;
    /* frames at or below this one have returned */
    while (e->n && slot_at(e, e->n - 1)->key <= sp) e->n--;
    if (e->n == SLOT_CHUNK * SLOT_CHUNKS) return &spare;
    if (!e->chunk[e->n / SLOT_CHUNK]) e->chunk[e->n / SLOT_CHUNK] = malloc(sizeof(Slot) * SLOT_CHUNK);
    Slot* s = slot_at(e, e->n++);
    s->key = sp;
    s->fn = fn;
    return &s->host;
}

/* in the target function's host frame, after the longjmp: run the continuation; the function returns next */
void rt_eh_land64(CPU* c)
{
    Eh* e = me();
    uint64_t t = e ? e->land_rip : 0;
    GuestFn f = t ? rt_lookup_fn(t) : NULL;
    if (!f) { rt_trap(c, t, "exception continuation is not a lifted entry point"); return; }
    /* real threads: game code runs without the global lock (system calls take it, and give it up around callbacks into
       game code), so a catch lands with none. An exception thrown inside a system call (_CxxThrowException,
       RaiseException) longjmps past that call's unlock: the thread went on running game code holding the lock, and
       every other core queued behind it (GoreBox's main thread, after each exception) */
    rt_unlock_all();
    rt_gpu_unlock_all();
    f(c);
}

/* ---- contexts ---- */
static void cap(CPU* c, Ctx* x)
{
    memcpy(x->r, c->r, sizeof x->r);
    x->rip = LD64(c->r[4]);
    x->r[4] = c->r[4] + 8;
    memcpy(x->x, c->x, sizeof x->x);
    x->mxcsr = c->mxcsr;
}
static void ctx_regs_put(uint64_t g, const Ctx* x)
{
    for (int i = 0; i < 16; i++) ST64(g + 0x78 + 8ull * i, x->r[i]);
    ST64(g + 0xF8, x->rip);
    ST32(g + 0x34, x->mxcsr);
    ST32(g + 0x118, x->mxcsr);
    for (int i = 0; i < 16; i++) memcpy(G2H(g + 0x1A0 + 16ull * i), &x->x[i], 16);
}
static void ctx_put(uint64_t g, const Ctx* x)
{
    memset(G2H(g), 0, CTX_SIZE);
    ST32(g + 0x30, 0x10001F);   /* CONTEXT_FULL | CONTEXT_FLOATING_POINT | CONTEXT_SEGMENTS (AMD64) */
    ST16(g + 0x38, 0x33);
    ST16(g + 0x3A, 0x2B); ST16(g + 0x3C, 0x2B); ST16(g + 0x3E, 0x53); ST16(g + 0x40, 0x2B); ST16(g + 0x42, 0x2B);
    ST32(g + 0x44, 0x202);
    ST16(g + 0x100, 0x27F);
    ctx_regs_put(g, x);
}
static void ctx_get(uint64_t g, Ctx* x)
{
    for (int i = 0; i < 16; i++) x->r[i] = LD64(g + 0x78 + 8ull * i);
    x->rip = LD64(g + 0xF8);
    x->mxcsr = LD32(g + 0x34);
    for (int i = 0; i < 16; i++) memcpy(&x->x[i], G2H(g + 0x1A0 + 16ull * i), 16);
}

/* ---- .pdata ---- */
static uint64_t fe_lookup(uint64_t pc, uint64_t* base)
{
    const ModuleInfo* m = rt_module_at(pc);
    if (!m) return 0;
    uint64_t b = m->base, pe = b + LD32(b + 0x3C), opt = pe + 24;
    if (LD16(opt) != 0x20B || LD32(opt + 108) < 4) return 0;
    uint32_t rva = LD32(opt + 112 + 24), size = LD32(opt + 112 + 28);
    if (!rva) return 0;
    uint32_t x = (uint32_t)(pc - b), lo = 0, hi = size / 12;
    while (lo < hi) {
        uint32_t mid = (lo + hi) / 2;
        uint64_t e = b + rva + 12ull * mid;
        if (x < LD32(e)) hi = mid;
        else if (x >= LD32(e + 4)) lo = mid + 1;
        else {
            if (LD32(e + 8) & 1) e = b + (LD32(e + 8) & ~1u);
            if (base) *base = b;
            return e;
        }
    }
    return 0;
}

/* RtlVirtualUnwind: x becomes the caller's context; returns the language handler of the given type (0 if none) */
static uint64_t vunwind(int type, uint64_t base, uint64_t pc, uint64_t fe, Ctx* x, uint64_t* hdata, uint64_t* frame)
{
    uint64_t ui = 0, establisher = x->r[4];
    int first = 1, mach = 0, pro0 = 0;
    for (int chain = 0; chain < 32; chain++) {
        ui = base + LD32(fe + 8);
        uint8_t vf = LD8(ui), prolog = LD8(ui + 1), n = LD8(ui + 2), fr = LD8(ui + 3) & 15, fo = LD8(ui + 3) >> 4;
        uint64_t off = pc - (base + LD32(fe));
        int in_prolog = off < prolog;
        if (!in_prolog) off = ~0ull;
        uint64_t frm = x->r[4];
        if (fr) {
            /* the frame register is the frame once the prologue has set it */
            int set = !in_prolog;
            for (int i = 0; i < n && !set; i++) if ((LD8(ui + 4 + 2ull * i + 1) & 15) == 3 && LD8(ui + 4 + 2ull * i) <= off) set = 1;
            if (set) frm = x->r[fr] - 16ull * fo;
        }
        if (first) { establisher = frm; first = 0; pro0 = in_prolog; }
        for (int i = 0; i < n;) {
            uint64_t s = ui + 4 + 2ull * i;
            uint8_t at = LD8(s), op = LD8(s + 1) & 15, info = LD8(s + 1) >> 4;
            int len = op == 1 ? (info ? 3 : 2) : op == 4 || op == 8 || op == 6 ? 2 : op == 5 || op == 9 || op == 7 ? 3 : 1;
            if (at > off || ((vf & 7) == 2 && op == 6)) { i += len; continue; }   /* not run yet (or a v2 epilog entry) */
            switch (op) {
            case 0: x->r[info] = LD64(x->r[4]); x->r[4] += 8; break;
            case 1: x->r[4] += info ? LD32(s + 2) : 8ull * LD16(s + 2); break;
            case 2: x->r[4] += 8ull * info + 8; break;
            case 3: x->r[4] = frm; break;
            case 4: x->r[info] = LD64(frm + 8ull * LD16(s + 2)); break;
            case 5: x->r[info] = LD64(frm + LD32(s + 2)); break;
            case 8: memcpy(&x->x[info], G2H(frm + 16ull * LD16(s + 2)), 16); break;
            case 9: memcpy(&x->x[info], G2H(frm + LD32(s + 2)), 16); break;
            case 10: {
                uint64_t m = x->r[4] + (info ? 8 : 0);
                x->rip = LD64(m);
                x->r[4] = LD64(m + 24);
                mach = 1;
                break;
            }
            default: break;
            }
            i += len;
        }
        if (!((vf >> 3) & 4)) {
            if (!mach) { x->rip = LD64(x->r[4]); x->r[4] += 8; }
            if (frame) *frame = establisher;
            if (!((vf >> 3) & type) || pro0) return 0;   /* no handler, or the function's prologue is still running */
            uint64_t h = ui + 4 + 2ull * ((n + 1) & ~1);
            if (hdata) *hdata = h + 4;
            return base + LD32(h);
        }
        fe = ui + 4 + 2ull * ((n + 1) & ~1);   /* chained: the parent's RUNTIME_FUNCTION */
    }
    if (frame) *frame = establisher;
    return 0;
}

/* ---- the walk ---- */
static int dbg(void);
typedef struct { Ctx prev; uint64_t pc, base, fe, handler, hdata, frame; } Frame;

static NFrame* nf_find(Eh* e, uint64_t slot)
{
    for (int i = e ? e->nnf : 0; i-- > 0;) if (e->nf[i].slot == slot) return &e->nf[i];
    return NULL;
}

/* one frame up from cur; 0 at the end of the stack (or a broken one) */
static int next_frame(Eh* e, Ctx* cur, int type, Frame* f)
{
    memset(f, 0, sizeof *f);
    f->prev = *cur;
    f->pc = cur->rip;
    if (cur->rip == RET_SENTINEL) {
        NFrame* n = nf_find(e, cur->r[4] - 8);
        if (!n) return 0;
        *cur = n->ctx;
        return 1;
    }
    f->fe = fe_lookup(f->pc, &f->base);
    if (!f->fe) {
        if (!rt_module_at(f->pc)) return 0;
        cur->rip = LD64(cur->r[4]);   /* a leaf function */
        cur->r[4] += 8;
        f->frame = f->prev.r[4];
        return 1;
    }
    f->handler = vunwind(type, f->base, f->pc, f->fe, cur, &f->hdata, &f->frame);
    if (dbg() == 2) host_log("[seh]     pc %llx rsp %llx fn %llx -> pc %llx rsp %llx frame %llx", (unsigned long long)f->pc,
                            (unsigned long long)f->prev.r[4], (unsigned long long)(f->base + LD32(f->fe)), (unsigned long long)cur->rip,
                            (unsigned long long)cur->r[4], (unsigned long long)f->frame);
    return cur->r[4] > f->prev.r[4];
}

/* calls fn(args) with RET_SENTINEL as its return address; a walk that gets there goes on from *resume */
static uint64_t seh_invoke(CPU* c, uint64_t fn, int n, const uint64_t* a, const Ctx* resume)
{
    static const int regs[4] = { 1, 2, 8, 9 };
    Eh* e = me();
    uint64_t save[16];
    memcpy(save, c->r, sizeof save);
    uint64_t sp = (c->r[4] - 8ull * (n > 4 ? n : 4) - 64) & ~15ull;
    for (int i = 0; i < n; i++) {
        if (i < 4) c->r[regs[i]] = a[i];
        else ST64(sp + 8ull * i, a[i]);
    }
    sp -= 8;
    ST64(sp, RET_SENTINEL);
    c->r[4] = sp;
    if (e) {
        while (e->nnf && e->nf[e->nnf - 1].slot <= sp) e->nnf--;
        if (e->nnf < NFRAMES) { e->nf[e->nnf].slot = sp; e->nf[e->nnf].ctx = *resume; e->nnf++; }
    }
    int lockd = rt_unlock_all();
    rt_call(c, fn);
    rt_relock(lockd);
    if (e && e->nnf && e->nf[e->nnf - 1].slot == sp) e->nnf--;
    uint64_t ret = c->r[0];
    static const int keep[] = { 3, 4, 5, 6, 7, 12, 13, 14, 15 };
    for (int i = 0; i < 9; i++) c->r[keep[i]] = save[keep[i]];
    return ret;
}

static int dbg(void)
{
    static int d = -1;
    if (d < 0) { d = host_query_int("sehdebug"); if (!d) d = host_query_flag("sehdebug"); }
    return d;
}

/* scratch for one dispatch or unwind, below the caller's frame: record 0x100, contexts 2 x 0x500, dispatcher
   context 0x80; the handlers run below it */
static uint64_t area_below(CPU* c) { return (c->r[4] - 0x1400) & ~63ull; }

/* to the frame whose entry rsp is entry, with x's registers, at x->rip */
static void resume_at(CPU* c, const Ctx* x, uint64_t entry)
{
    Eh* e = me();
    int k = e ? e->n : 0;
    while (k-- > 0 && slot_at(e, k)->key != entry) {}
    if (k < 0) {
        host_log("[seh] no resume point for %llx (function entered with rsp %llx)", (unsigned long long)x->rip, (unsigned long long)entry);
        rt_backtrace(c, "seh");
        rt_exit(3);
    }
    if (dbg()) host_log("[seh]   resume at %llx in %llx (rsp %llx)", (unsigned long long)x->rip, (unsigned long long)slot_at(e, k)->fn,
                        (unsigned long long)x->r[4]);
    e->n = k + 1;
    if (dbg()) ring_add(0xEEEE, x->r[4], x->rip);
    last_resume_rip = x->rip; last_resume_sp = x->r[4];
    while (e->nnf && e->nf[e->nnf - 1].slot < x->r[4]) e->nnf--;
    memcpy(c->r, x->r, sizeof c->r);
    memcpy(c->x, x->x, sizeof c->x);
    c->mxcsr = x->mxcsr;
    e->land_rip = x->rip;
    longjmp(slot_at(e, k)->host, 1);
}

/* the entry rsp of the function x is in */
static uint64_t entry_of(const Ctx* x)
{
    Ctx y = *x;
    uint64_t base, fe = fe_lookup(y.rip, &base);
    if (fe) vunwind(0, base, y.rip, fe, &y, NULL, NULL);
    else y.r[4] += 8;
    return y.r[4] - 8;
}

static void dc_put(uint64_t dc, const Frame* f, uint64_t target_ip, uint64_t ctx, uint64_t hist)
{
    memset(G2H(dc), 0, 0x50);
    ST64(dc, f->pc); ST64(dc + 8, f->base); ST64(dc + 0x10, f->fe); ST64(dc + 0x18, f->frame);
    ST64(dc + 0x20, target_ip); ST64(dc + 0x28, ctx); ST64(dc + 0x30, f->handler); ST64(dc + 0x38, f->hdata);
    ST64(dc + 0x40, hist);
}

/* RtlUnwindEx from the context start: every frame up to the one at target_frame runs its unwind handler, then the
   target frame resumes at target_ip (or where the consolidation callback says). Never returns. */
static void unwind_to(CPU* c, Ctx start, uint64_t target_frame, uint64_t target_ip, uint64_t rec, uint64_t retval, uint64_t hist)
{
    Eh* e = me();
    uint64_t area = area_below(c), lrec = area, octx = area + 0x100, uctx = area + 0x600, dc = area + 0xB00;
    if (!rec) {
        memset(G2H(lrec), 0, 0x98);
        ST32(lrec, STATUS_UNWIND);
        ST64(lrec + 0x10, start.rip);
        rec = lrec;
    }
    uint32_t flags = (uint32_t)LD32(rec + 4) | EH_UNWINDING | (target_frame ? 0 : EH_EXIT_UNWIND);
    if (dbg()) host_log("[seh] unwind to frame %llx ip %llx (code %x)", (unsigned long long)target_frame, (unsigned long long)target_ip,
                        (unsigned)LD32(rec));
    Ctx cur = start;
    Frame f;
    int found = 0;
    uint64_t save_sp = c->r[4];
    for (int depth = 0; depth < 100000 && next_frame(e, &cur, UNW_UHANDLER, &f); depth++) {
        int target = f.fe && f.frame == target_frame;
        if (target) flags |= EH_TARGET_UNWIND;
        if (f.handler) {
            ST32(rec + 4, flags);
            ctx_put(octx, &f.prev);
            ctx_put(uctx, &cur);
            dc_put(dc, &f, target_ip, uctx, hist);
            uint64_t a[4] = { rec, f.frame, octx, dc };
            c->r[4] = area;
            uint64_t d = seh_invoke(c, f.handler, 4, a, &f.prev);
            c->r[4] = save_sp;
            if (dbg()) host_log("[seh]   unwind frame %llx handler %llx -> %u", (unsigned long long)f.frame, (unsigned long long)f.handler, (unsigned)d);
        }
        if (target) { found = 1; break; }
        if (target_frame && f.fe && f.frame > target_frame) break;
    }
    if (!found) {
        host_log("[seh] unwind target frame %llx not on the stack", (unsigned long long)target_frame);
        rt_backtrace(c, "seh");
        rt_exit(3);
    }
    Ctx t = f.prev;
    uint64_t entry = cur.r[4] - 8;
    t.r[0] = retval;
    ST32(rec + 4, flags);
    if ((uint32_t)LD32(rec) == STATUS_UNWIND_CONSOLIDATE && LD32(rec + 0x18) >= 1) {
        /* a C++ catch: the callback (__CxxCallCatchBlock) runs the catch block on this deep stack, where the thrown
           object still lives, and returns where the function goes on */
        uint64_t a[1] = { rec };
        c->r[4] = area;
        t.rip = seh_invoke(c, LD64(rec + 0x20), 1, a, &t);
        c->r[4] = save_sp;
    } else t.rip = target_ip;
    resume_at(c, &t, entry);
}

/* sehdebug=3: at each try-function entry, the stack above must unwind to the thread's base (a shifted rsp from a bad
   resume shows up here first) */
static void stack_check(CPU* c, uint64_t sp, uint64_t fn)
{
    static int reported;
    if (reported >= 3) return;
    Eh* e = me();
    Ctx cur;
    memcpy(cur.r, c->r, sizeof cur.r);
    cur.rip = LD64(sp);
    cur.r[4] = sp + 8;
    Frame f;
    int n = 0;
    while (n < 400 && next_frame(e, &cur, 0, &f)) n++;
    if (cur.rip == RET_SENTINEL || n >= 400) return;
    reported++;
    ring_dump();
    host_log("[seh] stack check: entering %llx (rsp %llx), the walk ends after %d frames at pc %llx rsp %llx (last resume %llx rsp %llx)",
             (unsigned long long)fn, (unsigned long long)sp, n, (unsigned long long)cur.rip, (unsigned long long)cur.r[4],
             (unsigned long long)last_resume_rip, (unsigned long long)last_resume_sp);
    cur.rip = LD64(sp); cur.r[4] = sp + 8;
    for (int i = 0; i < n + 1 && next_frame(e, &cur, 0, &f); i++)
        host_log("[seh]     pc %llx rsp %llx -> pc %llx rsp %llx", (unsigned long long)f.pc, (unsigned long long)f.prev.r[4],
                 (unsigned long long)cur.rip, (unsigned long long)cur.r[4]);
}

/* RtlDispatchException: 1 if a handler said to continue execution */
static int dispatch(CPU* c, uint64_t rec, const Ctx* raise)
{
    Eh* e = me();
    uint64_t area = area_below(c), octx = area + 0x100, uctx = area + 0x600, dc = area + 0xB00;
    ctx_put(octx, raise);
    Ctx cur = *raise;
    Frame f;
    uint64_t save_sp = c->r[4];
    for (int depth = 0; depth < 100000 && next_frame(e, &cur, UNW_EHANDLER, &f); depth++) {
        if (!f.handler) continue;
        ctx_put(uctx, &cur);
        dc_put(dc, &f, 0, uctx, 0);
        uint64_t a[4] = { rec, f.frame, octx, dc };
        c->r[4] = area;
        uint64_t d = seh_invoke(c, f.handler, 4, a, raise);
        c->r[4] = save_sp;
        if (dbg()) host_log("[seh]   frame %llx (pc %llx) handler %llx -> %u", (unsigned long long)f.frame, (unsigned long long)f.pc,
                            (unsigned long long)f.handler, (unsigned)d);
        if ((uint32_t)d == 0) {
            if (LD32(rec + 4) & EH_NONCONTINUABLE) { host_log("[seh] a handler continued a noncontinuable exception"); return 0; }
            return 1;
        }
    }
    if (dbg()) ring_dump();
    if (dbg()) host_log("[seh]   no handler: the walk ends at pc %llx rsp %llx (after pc %llx)", (unsigned long long)cur.rip,
                        (unsigned long long)cur.r[4], (unsigned long long)f.pc);
    if (dbg()) {
        /* what the stack holds above the frame the walk stopped in: return addresses show the frames it missed */
        uint64_t sp = f.prev.r[4] - 0x140;
        for (int i = 0; i < 160; i++) {
            uint64_t v = LD64(sp + 8ull * i);
            const ModuleInfo* m = rt_module_at(v);
            if (i < 64 || m || v == RET_SENTINEL) host_log("[seh]     [%llx] = %llx%s", (unsigned long long)(sp + 8ull * i), (unsigned long long)v,
                                               fe_lookup(v, NULL) ? "" : " (no .pdata)");
        }
    }
    return 0;
}

/* RaiseException for 64-bit games (c: at the call, R(4) at the return address); 1 if execution continues */
int rt_seh_raise64(CPU* c, uint32_t code, uint32_t flags, uint32_t n, uint64_t args)
{
    Ctx t;
    cap(c, &t);
    uint64_t save_sp = c->r[4];
    /* the record sits above the dispatch's scratch, which a catch's unwind keeps using */
    c->r[4] = (c->r[4] - 0x100) & ~63ull;
    uint64_t rec = c->r[4];
    memset(G2H(rec), 0, 0x98);
    ST32(rec, code);
    ST32(rec + 4, flags & EH_NONCONTINUABLE);
    ST64(rec + 0x10, t.rip);
    if (n > 15) n = 15;
    ST32(rec + 0x18, n);
    for (uint32_t i = 0; i < n && args; i++) ST64(rec + 0x20 + 8ull * i, LD64(args + 8ull * i));
    if (dbg()) host_log("[seh] raise %08x at %llx (rsp %llx, thread %u)", code, (unsigned long long)t.rip, (unsigned long long)t.r[4],
                        sched_current_id());
    if (dbg()) ring_add(0xAAAA, t.r[4], t.rip);
    int r = dispatch(c, rec, &t);
    c->r[4] = save_sp;
    return r;
}

/* ---- the system calls ---- */
HLE(RtlCaptureContext)
{
    if (RT_G32) { RET(0); return; }
    Ctx x;
    cap(c, &x);
    ctx_put(A1, &x);
}
HLE(RtlLookupFunctionEntry)
{
    uint64_t base = 0, fe = fe_lookup(A1, &base);
    if (A2) ST64(A2, fe ? base : 0);
    RET(fe);
}
HLE(RtlVirtualUnwind)
{
    uint64_t ctx = ARG(5), hd = ARG(6), fr = ARG(7);
    Ctx x;
    ctx_get(ctx, &x);
    uint64_t h = 0, frame = 0;
    uint64_t r = vunwind((int)A1, A2, A3, A4, &x, &h, &frame);
    ctx_regs_put(ctx, &x);
    if (hd) ST64(hd, r ? h : 0);
    if (fr) ST64(fr, frame);
    RET(r);
}
HLE(RtlUnwindEx)
{
    Ctx x;
    cap(c, &x);
    unwind_to(c, x, A1, A2, A3, A4, ARG(6));
}
void rt_sj_jump(CPU* c, uint64_t jb, uint64_t val);
/* RtlUnwind for 64-bit games (hle_process.c has the 32-bit one) */
void rt_seh_unwind64(CPU* c)
{
    /* longjmp through the CRT: STATUS_LONGJUMP with the jump buffer as the first parameter */
    if (A3 && (uint32_t)LD32(A3) == 0x80000026u) rt_sj_jump(c, LD64(A3 + 32), A4);
    Ctx x;
    cap(c, &x);
    unwind_to(c, x, A1, A2, A3, A4, 0);
}
HLE(RtlRestoreContext)
{
    Ctx x;
    ctx_get(A1, &x);
    if (A2 && (uint32_t)LD32(A2) == STATUS_UNWIND_CONSOLIDATE) {
        uint64_t a[1] = { A2 };
        uint64_t save_sp = c->r[4];
        c->r[4] = area_below(c);
        x.rip = seh_invoke(c, LD64(A2 + 0x20), 1, a, &x);
        c->r[4] = save_sp;
    }
    resume_at(c, &x, entry_of(&x));
}

/* __C_specific_handler (for modules that import it from the system): scope table
   { count; { begin, end, handler (filter, __finally block or 1), target (0 for __finally) } } */
HLE(__C_specific_handler)
{
    uint64_t rec = A1, frame = A2, ctx = A3, dc = A4;
    uint64_t pc = LD64(dc), base = LD64(dc + 8), tbl = LD64(dc + 0x38);
    uint32_t cnt = LD32(tbl), flags = LD32(rec + 4);
    Ctx resume;
    cap(c, &resume);
    for (uint32_t i = LD32(dc + 0x48); i < cnt; i++) {
        uint64_t s = tbl + 4 + 16ull * i;
        uint64_t b = base + LD32(s), en = base + LD32(s + 4), h = LD32(s + 8), tg = LD32(s + 12);
        if (pc < b || pc >= en) continue;
        if (flags & (EH_UNWINDING | EH_EXIT_UNWIND)) {
            if (tg) {
                if ((flags & EH_TARGET_UNWIND) && LD64(dc + 0x20) == base + tg) break;
                continue;
            }
            ST32(dc + 0x48, i + 1);
            uint64_t a[2] = { 1, frame };
            seh_invoke(c, base + h, 2, a, &resume);
            continue;
        }
        if (!tg) continue;
        if (h != 1) {
            uint64_t ptrs = (c->r[4] - 0x40) & ~15ull;
            ST64(ptrs, rec);
            ST64(ptrs + 8, ctx);
            uint64_t save_sp = c->r[4];
            c->r[4] = ptrs;
            uint64_t a[2] = { ptrs, frame };
            int32_t v = (int32_t)seh_invoke(c, base + h, 2, a, &resume);
            c->r[4] = save_sp;
            if (v < 0) { RET(0); return; }   /* EXCEPTION_CONTINUE_EXECUTION */
            if (v == 0) continue;            /* EXCEPTION_CONTINUE_SEARCH */
        }
        unwind_to(c, resume, frame, base + tg, rec, LD32(rec), LD64(dc + 0x40));
    }
    RET(1);
}

/* UEW_RSPCHECK builds: a call came back with rsp not where it was before the call */
void rt_rsp_bad(CPU* c, uint64_t site, uint64_t want)
{
    static int n;
    if (n++ >= 20) return;
    host_log("[rsp] call returning to %llx came back with rsp %llx, expected %llx (%+lld)", (unsigned long long)site,
             (unsigned long long)c->r[4], (unsigned long long)want, (long long)(c->r[4] - want));
    if (n <= 3) rt_backtrace(c, "rsp");
}
