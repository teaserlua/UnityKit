/* UnityWasm additions to the UEWASM runtime: what Unity's player and IL2CPP need beyond what Unreal games use.
 *
 * IL2CPP collects garbage with the Boehm GC. On Windows that GC
 *   - stops every other thread with SuspendThread and reads its registers with GetThreadContext (roots in registers);
 *   - finds static roots by walking the address space with VirtualQuery, scanning committed, writable image pages
 *     (the .data of GameAssembly.dll holds the cached string literals and class pointers of the game's C# code).
 * hle_sync.c implements the first part with the green threads (unity_thread_context); this file gives VirtualQuery
 * the real section layout of every loaded module, read from its PE header in guest memory, instead of one read-only
 * block per module. */
#include "host.h"
#include "sched.h"

#include <stdio.h>
#include <string.h>

const ModuleInfo* rt_module_at(uint64_t a);

/* the section of module m that holds address a: its base, size and page protection (PAGE_*); 0 if a is in the headers
   or a gap between sections, where *base/*size describe that gap */
int unity_section_at(const ModuleInfo* m, uint64_t a, uint64_t* base, uint64_t* size, uint32_t* prot)
{
    uint64_t mb = m->base;
    if (LD16(mb) != 0x5A4D) return 0;
    uint64_t pe = mb + LD32(mb + 0x3C);
    if (LD32(pe) != 0x4550) return 0;
    uint32_t nsec = LD16(pe + 6), opt_size = LD16(pe + 20);
    uint64_t sec = pe + 24 + opt_size;
    uint64_t lo = mb, hi = mb + m->size;
    uint32_t align = LD32(pe + 24 + 32);   /* SectionAlignment */
    if (!align) align = 0x1000;
    for (uint32_t i = 0; i < nsec; i++) {
        uint64_t s = sec + 40ull * i;
        uint32_t vsize = LD32(s + 8), rva = LD32(s + 12), rsize = LD32(s + 16), ch = LD32(s + 36);
        uint64_t sb = mb + rva, se = sb + (((uint64_t)(vsize ? vsize : rsize) + align - 1) & ~(uint64_t)(align - 1));
        if (a >= sb && a < se) {
            int x = (ch & 0x20000000) != 0, w = (ch & 0x80000000) != 0;
            *base = sb;
            *size = se - sb;
            *prot = x ? (w ? 0x40 : 0x20) : (w ? 0x04 : 0x02);
            return 1;
        }
        if (sb <= a && sb > lo) lo = sb;
        if (sb > a && sb < hi) hi = sb;
    }
    /* headers (before the first section) or padding: read-only */
    *base = a < mb + 0x1000 ? mb : lo;
    *size = (a < mb + 0x1000 ? mb + 0x1000 : hi) - *base;
    *prot = 0x02;
    return 1;
}

/* GetWriteWatch: no write tracking here. Failing tells the GC to scan everything (non-incremental collection) */
HLE(GetWriteWatch) { RET(1); }
HLE(ResetWriteWatch) { RET(1); }

/* ---------------------------------------------------------------- waits with a message queue
 * MsgWaitForMultipleObjects(Ex) was a stub answering "timed out" at once: a player loop that sleeps in it until the
 * next frame or input spun without ever letting the other threads run. Now it waits on the handles for at most a
 * frame's time (others run meanwhile), then reports "input may be there" (WAIT_OBJECT_0 + n) so the caller pumps its
 * queue: PeekMessage finds whatever the page queued. A wait that used its whole timeout reports WAIT_TIMEOUT */
uint32_t wait_many(CPU* c, uint32_t n, const uint64_t* hs, int all, uint32_t ms);

static void msg_wait(CPU* c, uint32_t n, uint64_t hs_addr, int all, uint32_t ms)
{
    uint64_t hs[64];
    if (n > 64) n = 64;
    for (uint32_t i = 0; i < n; i++) hs[i] = LDP(hs_addr + (uint64_t)GP * i);
    uint32_t slice = ms < 16 ? ms : 16;
    if (n) {
        uint32_t r = wait_many(c, n, hs, all, slice);
        if (r != 0x102) { RET(r); return; }
    } else if (slice) {
        sched_sleep(c, slice);
    } else {
        sched_yield(c);
    }
    RET(slice == ms ? 0x102 : n);
}
HLE(MsgWaitForMultipleObjects) { msg_wait(c, (uint32_t)A1, A2, (int)A3, (uint32_t)A4); }
HLE(MsgWaitForMultipleObjectsEx) { msg_wait(c, (uint32_t)A1, A2, (int)(ARG(5) & 1), (uint32_t)A3); }

/* ---------------------------------------------------------------- system functions Unity games import
 * (found by linking Among Us: UnityPlayer, IL2CPP's class library, Epic/Xbox SDKs). Each answers the way Windows
 * does when the feature is absent, so callers take their fallback path */
void hle_set_error(uint32_t e);
uint64_t g_alloc(uint64_t n);
void g_free(uint64_t p);

HLE(OpenEventA) { hle_set_error(2); RET(0); }
HLE(GetSystemTimes)
{
    /* idle, kernel, user: all the time spent as user time of a busy machine (no idle accounting here) */
    uint64_t t = host_time_100ns();
    if (A1) ST64(A1, 0);
    if (A2) ST64(A2, 0);
    if (A3) ST64(A3, t);
    RET(1);
}
HLE(DeleteVolumeMountPointW) { hle_set_error(5); RET(0); }
HLE(CoGetContextToken) { if (A1) ST64(A1, 0); RET(0x800401F0); }   /* CO_E_NOTINITIALIZED */
HLE(CoIncrementMTAUsage) { if (A1) ST64(A1, 1); RET(0); }
HLE(GetIfEntry) { RET(50); }
HLE(RegCreateKeyTransactedW) { RET(50); }
HLE(CreateTransaction) { hle_set_error(50); RET((uint64_t)-1); }
HLE(CommitTransaction) { hle_set_error(50); RET(0); }
HLE(timeSetEvent) { RET(0); }
HLE(timeKillEvent) { RET(0); }
/* stored credentials: none */
HLE(CredReadW) { hle_set_error(1168); RET(0); }
HLE(CredWriteW) { hle_set_error(50); RET(0); }
HLE(CredDeleteW) { hle_set_error(1168); RET(0); }
HLE(CredFree) { RET(0); }
HLE(CryptMsgGetParam) { hle_set_error(50); RET(0); }
HLE(CertFindChainInStore) { hle_set_error(0x80092004); RET(0); }
/* SSPI (NTLM/Kerberos for HTTP auth): not available */
HLE(AcquireCredentialsHandleA) { RET(0x80090302); }
HLE(InitializeSecurityContextA) { RET(0x80090302); }
HLE(CompleteAuthToken) { RET(0x80090302); }
HLE(DeleteSecurityContext) { RET(0); }
HLE(FreeCredentialsHandle) { RET(0); }
/* app suspend/resume notifications (Xbox GDK): registered, never fired */
HLE(RegisterAppStateChangeNotification) { if (A3) ST64(A3, 1); RET(0); }
HLE(UnregisterAppStateChangeNotification) { RET(0); }
/* WinHTTP WebSockets: not available (the caller sees ERROR_NOT_SUPPORTED) */
HLE(WinHttpWebSocketSend) { RET(50); }
HLE(WinHttpWebSocketReceive) { RET(50); }
HLE(WinHttpWebSocketShutdown) { RET(50); }
HLE(WinHttpWebSocketQueryCloseStatus) { RET(50); }
/* WinRT error info (IL2CPP's COM interop): no restricted error info, nothing originated */
HLE(GetRestrictedErrorInfo) { if (A1) ST64(A1, 0); RET(1); }
HLE(SetRestrictedErrorInfo) { RET(0); }
HLE(RoOriginateLanguageException) { RET(0); }
/* HSTRING buffers, in the layout WindowsCreateString uses (hle_more.c): flags, length, pointer, then the text */
HLE(WindowsPreallocateStringBuffer)
{
    uint32_t n = (uint32_t)A1;
    if (!A2 || !A3) { RET(0x80070057); return; }
    uint64_t h = g_alloc(16 + 2ull * n + 2);
    ST32(h, 0); ST32(h + 4, n); ST64(h + 8, h + 16);
    ST16(h + 16 + 2ull * n, 0);
    ST64(A2, h + 16);
    ST64(A3, h);
    RET(0);
}
HLE(WindowsPromoteStringBuffer) { if (!A2) { RET(0x80004003); return; } ST64(A2, A1); RET(0); }
HLE(WindowsDeleteStringBuffer) { if (A1) g_free(A1); RET(0); }

/* ---------------------------------------------------------------- Mono (Unity's "Mono" scripting backend)
 * Mono turns C# into machine code while the game runs (JIT), and code written at run time has no static translation.
 * Its interpreter runs the same C# without generating methods: mono_jit_set_aot_mode(MONO_AOT_MODE_INTERP_ONLY)
 * selects it, and must come before mono_jit_init_version (checked natively against Unity's mono-2.0-bdwgc.dll:
 * "--interpreter" through mono_jit_parse_options makes it exit instead). Unity finds Mono's functions with
 * GetProcAddress, so the start-up functions are handed out wrapped: the wrapper switches the mode, then calls the
 * real one. The few stubs Mono still writes at run time run in dynx64.c. ?monojit=1 keeps the JIT (all of it
 * interpreted as x86-64 then: much slower, for comparison) */
#include <strings.h>
extern const ModuleInfo rt_modules[];
extern const size_t rt_module_count;
enum { MONO_AOT_MODE_INTERP_ONLY = 8 };

static uint64_t mono_base, real_init_version, real_init, real_set_aot_mode;
static int mono_mode_set;

static void mono_choose_mode(CPU* c)
{
    if (mono_mode_set++) return;
    /* the JIT is what Unity runs on the desktop; the methods it writes run in dynx64.c. Mono's interpreter-only mode
       (?monointerp=1) needs precompiled interpreter wrappers that desktop builds don't have: it fails natively too */
    if (!host_query_flag("monointerp")) { host_log("[unity] Mono: JIT (its code runs in the x86-64 interpreter)"); return; }
    uint64_t a[1] = { MONO_AOT_MODE_INTERP_ONLY };
    if (real_set_aot_mode) {
        rt_invoke(c, real_set_aot_mode, 1, a);
        host_log("[unity] Mono: interpreter mode (C# runs in Mono's interpreter, no JIT)");
    } else {
        host_log("[unity] Mono: no mono_jit_set_aot_mode export; the JIT stays on");
    }
}
static uint64_t export_by_name(uint64_t base, const char* name);
static void mono_gc_roots_install(CPU* c);
static void mono_jit_hook_install(CPU* c);
/* ?monodiag=1: opens mscorlib through Mono's own API before the runtime starts and logs the result of each way in:
   by path (Mono maps the file) and from memory (the file read here). Tells a file problem from a loader problem */
static void mono_diag(CPU* c)
{
    char path[600], *dot;
    snprintf(path, sizeof path, "C:\\%s", g_exe_rel);
    for (char* p = path; *p; p++) if (*p == '/') *p = '\\';
    if ((dot = strrchr(path, '.'))) *dot = 0;
    strncat(path, "_Data\\Managed\\mscorlib.dll", sizeof path - strlen(path) - 1);
    uint64_t f_init = export_by_name(mono_base, "mono_images_init"), f_meta = export_by_name(mono_base, "mono_metadata_init");
    uint64_t f_open = export_by_name(mono_base, "mono_image_open"), f_data = export_by_name(mono_base, "mono_image_open_from_data");
    uint64_t f_name = export_by_name(mono_base, "mono_image_get_name");
    if (!f_init || !f_open) return;
    rt_invoke(c, f_meta, 0, NULL);
    rt_invoke(c, f_init, 0, NULL);
    uint64_t gp = g_strdup(path), st = g_calloc(8);
    uint64_t a[4] = { gp, st };
    uint64_t img = rt_invoke(c, f_open, 2, a);
    host_log("[unity] monodiag: mono_image_open(%s) = %llx, status %u%s%s", path, (unsigned long long)img, (unsigned)LD32(st),
             img ? ", name " : "", img ? GSTR(rt_invoke(c, f_name, 1, &img)) : "");
    /* the same bytes through the file API, then from memory */
    uint64_t pa[7] = { 0 };
    uint64_t wp = g_calloc(2 * strlen(path) + 2);
    for (size_t i = 0; path[i]; i++) ST16(wp + 2 * i, (uint8_t)path[i]);
    extern void hle_CreateFileW(CPU*);
    extern uint64_t hle_file_pread(uint64_t h, uint64_t off, uint64_t buf, uint64_t len);
    uint64_t save[16];
    memcpy(save, c->r, sizeof save);
    R(1) = wp; R(2) = 0x80000000; R(8) = 1; R(9) = 0;
    uint64_t sp = R(4) - 0x60;
    ST64(sp + 40, 3); ST64(sp + 48, 0x80); ST64(sp + 56, 0);
    R(4) = sp;
    hle_CreateFileW(c);
    uint64_t h = R(0);
    memcpy(c->r, save, sizeof save);
    uint64_t len = 16 << 20, buf = g_alloc(len);
    uint64_t got = h != (uint64_t)-1 ? hle_file_pread(h, 0, buf, len) : 0;
    host_log("[unity] monodiag: read %llu bytes, starts %02x %02x, PE at %x", (unsigned long long)got, (unsigned)LD8(buf), (unsigned)LD8(buf + 1),
             (unsigned)LD32(buf + 0x3C));
    pa[0] = buf; pa[1] = got; pa[2] = 1; pa[3] = st;
    ST32(st, 99);
    img = rt_invoke(c, f_data, 4, pa);
    host_log("[unity] monodiag: mono_image_open_from_data = %llx, status %u", (unsigned long long)img, (unsigned)LD32(st));
}
static void hook_init_version(CPU* c)
{
    uint64_t a[2] = { A1, A2 };
    mono_choose_mode(c);
    if (host_query_flag("monodiag")) mono_diag(c);
    uint64_t dom = rt_invoke(c, real_init_version, 2, a);
    mono_gc_roots_install(c);
    mono_jit_hook_install(c);
    /* ?nogc=1: no garbage collection at all (diagnosis: tells a GC that misses live objects from other faults) */
    /* Mono's GC under the interpreter frees objects the game still uses (an open problem: registering every native
       page as a root doesn't stop it), so collection is off unless ?gc=1 asks for it; memory then only grows */
    /* the interpreter's frames live where the GC doesn't look (see gc_event): no collection then, unless ?gc=1 */
    uint64_t off = ((host_query_flag("monointerp") && !host_query_flag("gc")) || host_query_flag("nogc")) ? export_by_name(mono_base, "mono_unity_gc_disable") : 0;
    if (off) { rt_invoke(c, off, 0, NULL); host_log("[unity] Mono: garbage collection off (?gc=1 turns it on)"); }
    RET(dom);
}
/* a fatal error inside Mono (an assertion ends in RaiseException): Mono's own dump of the thread's managed stack */
void unity_mono_crash_dump(CPU* c)
{
    static int once;
    if (!mono_base || once++) return;
    uint64_t f = export_by_name(mono_base, "mono_print_thread_dump");
    if (!f) return;
    host_log("[unity] Mono thread dump:");
    uint64_t a[1] = { 0 };
    rt_invoke(c, f, 1, a);
}
/* Mono's name for the method whose code holds ip (logged through its g_print) */
void unity_mono_print_ip(CPU* c, uint64_t ip)
{
    static uint64_t f;
    if (!mono_base) return;
    if (!f) f = export_by_name(mono_base, "mono_print_method_from_ip");
    if (!f) return;
    uint64_t a[1] = { ip };
    rt_invoke(c, f, 1, a);
}
static void hook_init(CPU* c) { uint64_t a[1] = { A1 }; mono_choose_mode(c); RET(rt_invoke(c, real_init, 1, a)); }
/* the game choosing a mode itself: Mono asserts on a second call, so only the first one (ours) reaches it */
static void hook_set_aot_mode(CPU* c)
{
    if (mono_mode_set) { host_log("[unity] Mono: the game asked for AOT mode %u; keeping the interpreter", (unsigned)A1); RET(0); return; }
    mono_mode_set = 1;
    uint64_t a[1] = { A1 };
    RET(rt_invoke(c, real_set_aot_mode, 1, a));
}

/* a module's export by name. Not rt_get_export: it takes any pointer below 0x10000 for an ordinal, as GetProcAddress
   does, and in a wasm32 build the runtime's own string constants sit at such addresses */
static uint64_t export_by_name(uint64_t base, const char* name)
{
    uint64_t pe = base + LD32(base + 0x3C);
    uint64_t dd = pe + 24 + (LD16(pe + 24) == 0x10B ? 96 : 112);
    uint64_t dir = LD32(dd);
    if (!dir) return 0;
    uint64_t e = base + dir, nnames = LD32(e + 24);
    uint64_t afun = base + LD32(e + 28), anames = base + LD32(e + 32), aords = base + LD32(e + 36);
    for (uint64_t i = 0; i < nnames; i++)
        if (!strcmp(GSTR(base + LD32(anames + 4 * i)), name)) return base + LD32(afun + 4 * LD16(aords + 2 * i));
    return 0;
}

static void ignore_memory_callbacks(CPU* c) { host_log("[unity] Mono: keeping its own malloc (?monomalloc=1)"); RET(0); }
uint64_t unity_export_override(const char* module, const char* name)
{
    if (!module || !name) return 0;
    const char* b = module;
    for (const char* p = module; *p; p++) if (*p == '/' || *p == '\\') b = p + 1;
    if (strncasecmp(b, "mono", 4)) return 0;
    if (!mono_base)
        for (size_t i = 0; i < rt_module_count; i++)
            if (!strcasecmp(rt_modules[i].name, b)) { mono_base = rt_modules[i].base; break; }
    if (!mono_base) return 0;
    if (!real_set_aot_mode) real_set_aot_mode = export_by_name(mono_base, "mono_jit_set_aot_mode");
    static uint64_t t_iv, t_i, t_am;
    if (!strcmp(name, "mono_jit_init_version")) {
        if (!real_init_version) real_init_version = export_by_name(mono_base, name);
        return real_init_version ? (t_iv ? t_iv : (t_iv = rt_dyn_thunk(hook_init_version, name))) : 0;
    }
    if (!strcmp(name, "mono_jit_init")) {
        if (!real_init) real_init = export_by_name(mono_base, name);
        return real_init ? (t_i ? t_i : (t_i = rt_dyn_thunk(hook_init, name))) : 0;
    }
    /* ?monomalloc=1: Mono keeps its own malloc instead of Unity's allocator (diagnosis: where Mono's metadata lives) */
    if (!strcmp(name, "mono_unity_install_memory_callbacks") && host_query_flag("monomalloc")) {
        static uint64_t t;
        return t ? t : (t = rt_dyn_thunk(ignore_memory_callbacks, name));
    }
    if (!strcmp(name, "mono_jit_set_aot_mode") && real_set_aot_mode)
        return t_am ? t_am : (t_am = rt_dyn_thunk(hook_set_aot_mode, name));
    return 0;
}

/* ---------------------------------------------------------------- more system functions (found by linking Side
 * Effects, a Unity 6 Mono game: Mono's class library and UnityPlayer) */
HLE(AdjustWindowRectExForDpi) { RET(1); }          /* the client area is the whole window here: no borders to add */
HLE(GetAddrInfoExW) { if (ARG(7)) ST64(ARG(7), 0); RET(11001); }   /* WSAHOST_NOT_FOUND: no name resolution */
HLE(FreeAddrInfoExW) { RET(0); }
HLE(GetAddrInfoExCancel) { RET(0); }
HLE(CoTaskMemRealloc) { RET(g_realloc(A1, A2)); }
HLE(GlobalReAlloc) { RET(g_realloc(A1, A2)); }
HLE(CreateProcessWithLogonW) { hle_set_error(50); RET(0); }
HLE(GetEffectiveRightsFromAclW) { if (A3) ST32(A3, 0x1F01FF); RET(0); }   /* full access */
HLE(CopySid) { uint32_t n = (uint32_t)A1; for (uint32_t i = 0; i < n; i++) ST8(A2 + i, LD8(A3 + i)); RET(1); }
HLE(DuplicateToken) { if (A3) ST64(A3, A1); RET(1); }
HLE(BuildTrusteeWithSidW) { if (A1) { for (int i = 0; i < 32; i++) ST8(A1 + i, 0); ST32(A1 + 12, 0); ST32(A1 + 16, 1); ST64(A1 + 24, A2); } RET(0); }
HLE(LookupAccountSidW) { hle_set_error(1332); RET(0); }
HLE(ImpersonateLoggedOnUser) { RET(1); }
HLE(SetProcessWorkingSetSize) { RET(1); }
HLE(GetProcessWorkingSetSize) { if (A2) ST64(A2, 200ull << 10); if (A3) ST64(A3, 1380ull << 10); RET(1); }
HLE(GetLogicalDriveStringsW)
{
    /* one drive: "C:\" then the final empty string */
    static const uint16_t s[] = { 'C', ':', '\\', 0, 0 };
    if (A1 < 5 || !A2) { RET(4); return; }
    for (int i = 0; i < 5; i++) ST16(A2 + 2 * i, s[i]);
    RET(4);
}
HLE(VerLanguageNameW)
{
    static const char en[] = "English (United States)";
    uint32_t n = (uint32_t)A3, len = sizeof en - 1;
    if (A2 && n) { uint32_t k = len < n - 1 ? len : n - 1; for (uint32_t i = 0; i < k; i++) ST16(A2 + 2 * i, en[i]); ST16(A2 + 2 * k, 0); }
    RET(len);
}
HLE(K32GetModuleInformation)
{
    /* MODULEINFO { lpBaseOfDll, SizeOfImage, EntryPoint } of a loaded module */
    const ModuleInfo* m = rt_module_at(A2 ? A2 : rt_modules[0].base);
    if (!m || !A3) { hle_set_error(6); RET(0); return; }
    ST64(A3, m->base);
    ST32(A3 + 8, (uint32_t)m->size);
    ST64(A3 + 16, m->base + m->entry_rva);
    RET(1);
}
HLE(K32EnumProcesses) { if (A1 && A2 >= 4) ST32(A1, 0x1000); if (A3) ST32(A3, 4); RET(1); }
HLE(WaitForInputIdle) { RET(0); }

/* ---------------------------------------------------------------- folded regions (see GX in rt.h)
 * Unity 2022+ reserves a 256 MB-aligned stretch of address space for every allocator block. With only 3-4 GB of
 * guest memory those run out after a dozen. Such a reservation gets a "folded" address instead: physical memory at a
 * 1 MB-aligned P, named (P >> 20) << 32, which every load and store maps back to P. A region grows in place, so
 * where it goes decides how far it can grow (unity_fold_reserve). Reserved room nobody used goes back when memory
 * runs out (unity_fold_trim_all, called by g_pages). */
#define FOLD_KEEP (8ull << 20)          /* the least a region is given */
#define FOLD_SLACK (4ull << 20)         /* room a region keeps past what it committed when memory runs out */
#define FOLD_FIRM (64ull << 20)         /* reserved with a new region */
#define FOLD_ROOM (96ull << 20)
#define FOLD_MAX 512
typedef struct { uint64_t v, p, len, cap, vsize, grew; } Fold;   /* len: committed; cap: reserved from p; grew: when it last grew */
static uint64_t fold_tick;
static Fold folds[FOLD_MAX];
static int nfold;
uint64_t g_pages_at(uint64_t a, uint64_t size);
uint64_t g_pages_query(uint64_t a, uint64_t* len);
void g_pages_free(uint64_t a);
void g_pages_trim(uint64_t a, uint64_t keep);

/* ?foldlog=1: every reservation, growing commit and free of a folded region (diagnosis) */
static int foldlog(void) { static int f = -1; if (f < 0) f = host_query_flag("foldlog"); return f; }
static Fold* fold_of(uint64_t a)
{
    for (int i = 0; i < nfold; i++)
        if (a - folds[i].v < folds[i].vsize) return &folds[i];
    return NULL;
}

/* the largest free stretch above 257 MB, in 1 MB steps. Not at 256 MB itself: a region there would fold to a plain
   address (high half 0), so its commits and frees went the ordinary way, unseen by the region (GoreBox: Unity's
   commits past what it had landed on memory already handed out, and its heap blocks were overwritten) */
static void fold_gap(uint64_t* best, uint64_t* best_len)
{
    uint64_t run = 0, start = 0;
    *best = *best_len = 0;
    for (uint64_t a = (1ull << 28) + (1ull << 20); a + (1ull << 20) <= MEM_SIZE; a += 1ull << 20) {
        uint64_t len;
        if (!g_pages_query(a, &len) && !g_pages_query(a + (1ull << 20) - 1, &len)) {
            if (!run) start = a;
            run += 1ull << 20;
            if (run > *best_len) { *best_len = run; *best = start; }
        } else run = 0;
    }
}
/* region f keeps what it committed plus a quarter (at least slack); the rest of its reservation goes back */
static int fold_trim_one(Fold* f, uint64_t slack)
{
    uint64_t extra = f->len / 4 > slack ? f->len / 4 : slack, l0 = 0;
    uint64_t keep = (f->len + extra + 0xFFFF) & ~0xFFFFull;
    if (f->cap <= keep || g_pages_query(f->p, &l0) != f->p || l0 != f->cap) return 0;   /* one piece only */
    g_pages_trim(f->p, keep);
    f->cap = keep;
    return 1;
}
static int fold_trim(uint64_t slack);
/* a reservation of vsize bytes: its folded address, or 0 */
uint64_t unity_fold_reserve(uint64_t vsize)
{
    if (nfold == FOLD_MAX) return 0;
    static uint64_t room;
    if (!room) { int mb = host_query_int("foldroom"); room = mb > 0 ? (uint64_t)mb << 20 : FOLD_ROOM; }
    uint64_t p = 0, want = 0, full = vsize > FOLD_KEEP ? vsize : FOLD_KEEP;
    (void)room;
    /* a region grows in place, so it needs free memory above it: it reserves FOLD_FIRM and grows on into whatever is
       free after that. A new region goes into the largest free stretch: at its start, unless a region ends right
       there, which then keeps the lower half of the stretch to grow into (the new one starts in the middle). Most
       regions stay small; the few Unity fills (to 256 MB) find room. A sure reservation of the whole size for every
       region doesn't fit: games make 15-20 of them */
    uint64_t best = 0, best_len = 0;
    fold_gap(&best, &best_len);
    if (best_len >= FOLD_KEEP) {
        uint64_t below = 0;
        for (int k = 0; k < nfold; k++)
            if (folds[k].p + folds[k].cap <= best && folds[k].p + folds[k].cap + (1ull << 20) > best) {
                /* enough for that region to reach its whole size if the stretch allows, else half of it (a tighter
                   guess at which regions stay small packed them together, and Among Us' then failed to grow) */
                uint64_t need = folds[k].p + folds[k].vsize > best ? ((folds[k].p + folds[k].vsize - best) + 0xFFFFF) & ~0xFFFFFull : 0;
                uint64_t firm = FOLD_FIRM < full ? FOLD_FIRM : full;
                below = need + firm <= best_len ? need : (best_len / 2) & ~0xFFFFFull;
            }
        want = FOLD_FIRM < full ? FOLD_FIRM : full;
        if (below + want > best_len) below = best_len > want ? (best_len - want) & ~0xFFFFFull : 0;
        if (want > best_len) want = best_len & ~0xFFFFFull;
        for (uint64_t a = best + below; !p && a + want <= best + best_len; a += 1ull << 20) p = g_pages_at(a, want);
    }
    if (!p) {                                              /* the old way: the highest stretch of FOLD_KEEP */
        want = FOLD_KEEP;
        for (uint64_t a = (MEM_SIZE - want) & ~0xFFFFFull; a > (1ull << 28) && !p; a -= 1ull << 20) {
            uint64_t len;
            if (g_pages_query(a, &len) || g_pages_query(a + want - 1, &len)) continue;
            p = g_pages_at(a, want);
        }
    }
    if (!p) return 0;
    Fold* f = &folds[nfold++];
    f->p = p;
    /* (b << 32) | 256 MB maps to 256 MB + b MB = p (GX in rt.h). The low half isn't 0, so addresses a little below the
       base (allocator headers, a pointer minus an offset) still fold onto the memory just below p, as they would be
       below the region on Windows; with a zero low half they wrapped to an unrelated place */
    f->v = (((p - (1ull << 28)) >> 20) << 32) | (1ull << 28);
    f->len = 1ull << 20;                                   /* grows with the commits */
    f->cap = want;
    f->vsize = vsize;
    f->grew = ++fold_tick;
    if (foldlog()) host_log("[fold] reserve %llx (phys %llx, vsize %llx, cap %llx) thread %u", (unsigned long long)f->v, (unsigned long long)p,
                            (unsigned long long)vsize, (unsigned long long)want, sched_current_id());
    return f->v;
}

/* a commit inside a folded region: makes sure memory backs [a, a + size); 0 if it can't */
int unity_fold_commit(uint64_t a, uint64_t size)
{
    Fold* f = fold_of(a);
    if (!f) return -1;
    uint64_t end = a - f->v + size;
    if (end <= f->len) return 1;
    if (foldlog()) host_log("[fold] commit %llx+%llx in %llx: len %llx -> %llx (cap %llx) thread %u", (unsigned long long)a, (unsigned long long)size,
                            (unsigned long long)f->v, (unsigned long long)f->len, (unsigned long long)end, (unsigned long long)f->cap, sched_current_id());
    if (end > f->vsize) return 0;
    f->grew = ++fold_tick;
    if (end <= f->cap) { f->len = (end + 0xFFFF) & ~0xFFFFull; return 1; }
    uint64_t grow = ((end - f->cap) + 0xFFFF) & ~0xFFFFull;
    if (!g_pages_at(f->p + f->cap, grow)) {
        static int said;
        if (said++ < 8) {
            uint64_t g_mem_used(void);
            host_log("[mem] folded region %llx can't grow past %llu MB (wants %llu MB); %llu MB of guest memory in use",
                     (unsigned long long)f->v, (unsigned long long)(f->len >> 20), (unsigned long long)(end >> 20),
                     (unsigned long long)(g_mem_used() >> 20));
            for (int i = 0; i < nfold; i++)
                host_log("[mem]   region %llx at %llx: %llu MB used, %llu MB reserved", (unsigned long long)folds[i].v,
                         (unsigned long long)folds[i].p, (unsigned long long)(folds[i].len >> 20), (unsigned long long)(folds[i].cap >> 20));
            void g_pages_dump(void);
            if (said == 1) g_pages_dump();
        }
        return 0;
    }
    /* the growth is its own allocation in the page map; it is freed with the region */
    f->cap += grow;
    f->len = f->cap;
    return 1;
}

/* the reserved room past what each region has committed (plus slack) goes back. 1 if any did */
static int fold_trim(uint64_t slack)
{
    int any = 0;
    for (int i = 0; i < nfold; i++) any |= fold_trim_one(&folds[i], slack);
    return any;
}
/* memory is out (g_pages): all of it */
int unity_fold_trim_all(void)
{
    int any = fold_trim(0);
    if (any) { static int said; if (said++ < 4) host_log("[mem] out of memory: gave back the unused room of Unity's folded regions"); }
    return any;
}

/* VirtualFree inside a folded region: release frees everything, decommit zeroes what is backed */
int unity_fold_free(uint64_t a, uint64_t size, uint32_t type)
{
    Fold* f = fold_of(a);
    if (foldlog()) host_log("[fold] free %llx+%llx type %x in %llx thread %u", (unsigned long long)a, (unsigned long long)size, type,
                            (unsigned long long)(f ? f->v : 0), sched_current_id());
    if (!f) return -1;
    if (type & 0x8000) {
        uint64_t q = f->p;
        while (q < f->p + f->cap) { uint64_t len = 0; if (g_pages_query(q, &len) != q || !len) break; g_pages_free(q); q += len; }
        *f = folds[--nfold];
        return 1;
    }
    uint64_t lo = a - f->v, hi = size ? lo + size : f->len;
    if (hi > f->len) hi = f->len;
    if (lo < hi) memset(G2H(a), 0, (size_t)(hi - lo));
    return 1;
}

/* VirtualQuery inside a folded region: one committed read/write block */
int unity_fold_query(uint64_t a, uint64_t* base, uint64_t* size)
{
    Fold* f = fold_of(a);
    if (!f) return 0;
    *base = f->v;
    *size = f->len;
    return 1;
}

/* ---------------------------------------------------------------- user32 functions Unity 6 looks up and calls
 * without checking (it relies on Windows 10's user32 having them) */
void hle_GetSystemMetrics(CPU*);
void hle_SystemParametersInfoW(CPU*);
HLE(GetSystemMetricsForDpi) { hle_GetSystemMetrics(c); }                 /* nIndex, dpi: the 96 dpi answer */
HLE(SystemParametersInfoForDpi) { hle_SystemParametersInfoW(c); }       /* the extra dpi argument is ignored */
HLE(EnableNonClientDpiScaling) { RET(1); }
HLE(GetPointerDevices) { if (A1) ST32(A1, 0); RET(1); }                 /* no pen or touch devices */
HLE(GetPointerPenInfoHistory) { hle_set_error(87); RET(0); }
HLE(GetPointerTouchInfoHistory) { hle_set_error(87); RET(0); }



/* ---------------------------------------------------------------- GC roots for Mono's interpreter
 * Mono's interpreter keeps the C# references of running methods in frames it allocates with g_malloc, which Unity
 * routes to its own allocator: memory in the folded regions above. Unity normally runs Mono's JIT, whose frames are on
 * the thread stacks, so its Boehm GC build never scans those frames, and it freed objects the game still used (random
 * exceptions, a black screen). At the start of every collection the used part of each folded region is registered as
 * a root (a range registered again with a bigger end just grows), so the interpreter's frames are scanned conservatively */
static uint64_t f_register_root;
static int roots_on;
/* pages Mono allocates itself (its GC heap, code): never roots, or every object would look alive */
static uint64_t mono_vallocs[8192];
static int n_mono_vallocs;
void unity_note_mono_valloc(uint64_t base) { if (n_mono_vallocs < 8192) mono_vallocs[n_mono_vallocs++] = base; }
static int is_mono_valloc(uint64_t base)
{
    for (int i = 0; i < n_mono_vallocs; i++) if (mono_vallocs[i] == base) return 1;
    return 0;
}
/* every allocated run registered so far (Mono keeps roots by their start; a bigger size just grows one) */
typedef struct { uint64_t base, len; } Root;
static Root roots[16384];
static int nroots;
typedef struct { CPU* c; uint64_t msg; uint64_t bytes; } RootCtx;
static void root_run(uint64_t base, uint64_t len, void* p)
{
    RootCtx* x = p;
    if (is_mono_valloc(base) || base == 0x7FF00000ull) return;
    x->bytes += len;
    int k = 0;
    while (k < nroots && roots[k].base != base) k++;
    if (k < nroots && roots[k].len >= len) return;
    if (k == nroots) { if (nroots == 16384) return; nroots++; roots[k].base = base; }
    roots[k].len = len;
    uint64_t a[6] = { base, len, 0, 0, 0, x->msg };
    uint64_t ok = rt_invoke(x->c, f_register_root, 6, a);
    static int said;
    if (said++ < 3) host_log("[unity] mono_gc_register_root(%llx, %llx) = %llx", (unsigned long long)base, (unsigned long long)len, (unsigned long long)ok);
}
int g_pages_each(void (*cb)(uint64_t base, uint64_t len, void* ctx), void* ctx);
static void gc_event(CPU* c)
{
    uint32_t ev = (uint32_t)A2;
    if (ev != 0) return;                     /* MONO_GC_EVENT_START */
    static uint64_t msg;
    if (!msg) msg = g_strdup("UnityWasm: interpreter frames and native memory");
    uint64_t save[16];
    memcpy(save, c->r, sizeof save);
    RootCtx x = { c, msg, 0 };
    int runs = g_pages_each(root_run, &x);
    memcpy(c->r, save, sizeof save);
    static int said;
    if (said++ < 6) host_log("[unity] GC: %d memory runs, %llu MB scanned as roots (%d registered)", runs, (unsigned long long)(x.bytes >> 20), nroots);
}
static void mono_gc_roots_install(CPU* c)
{
    if (roots_on++ || !host_query_flag("gcroots")) return;
    uint64_t f_create = export_by_name(mono_base, "mono_profiler_create");
    uint64_t f_set = export_by_name(mono_base, "mono_profiler_set_gc_event_callback");
    f_register_root = export_by_name(mono_base, "mono_gc_register_root");
    if (!f_create || !f_set || !f_register_root) { host_log("[unity] Mono: no profiler API; interpreter frames aren't GC roots"); return; }
    uint64_t prof = g_calloc(64);
    uint64_t h = rt_invoke(c, f_create, 1, &prof);
    uint64_t a[2] = { h, rt_dyn_thunk(gc_event, "unitywasm_gc_event") };
    rt_invoke(c, f_set, 2, a);
    host_log("[unity] Mono: interpreter frames registered as GC roots at each collection");
}

/* ---------------------------------------------------------------- iphlpapi: the machine's network tables, as one with
 * no open ports. Side Effects hosts its offline game as a local session, which first lists the UDP ports in use
 * (IPGlobalProperties.GetActiveUdpListeners); without these it threw EntryPointNotFoundException and never started */
static void empty_table(CPU* c, uint64_t table, uint64_t size_p)
{
    if (!size_p) { RET(87); return; }                       /* ERROR_INVALID_PARAMETER */
    if (!table || LD32(size_p) < 8) { ST32(size_p, 8); RET(122); return; }   /* ERROR_INSUFFICIENT_BUFFER */
    ST32(table, 0);                                         /* dwNumEntries */
    RET(0);
}
HLE(GetUdpTable) { empty_table(c, A1, A2); }
HLE(GetTcpTable) { empty_table(c, A1, A2); }
HLE(GetUdp6Table) { empty_table(c, A1, A2); }
HLE(GetTcp6Table) { empty_table(c, A1, A2); }
HLE(GetTcpTable2) { empty_table(c, A1, A2); }
HLE(GetExtendedUdpTable) { empty_table(c, A1, A2); }
HLE(GetExtendedTcpTable) { empty_table(c, A1, A2); }
HLE(GetIpNetTable) { empty_table(c, A1, A2); }
HLE(GetIpForwardTable) { empty_table(c, A1, A2); }
HLE(GetIpAddrTable) { empty_table(c, A1, A2); }
HLE(GetIfTable) { empty_table(c, A1, A2); }
/* FIXED_INFO: host name "localhost", no domain, no DNS servers */
HLE(GetNetworkParams)
{
    const uint32_t need = 600;
    if (!A2) { RET(87); return; }
    if (!A1 || LD32(A2) < need) { ST32(A2, need); RET(111); return; }   /* ERROR_BUFFER_OVERFLOW */
    memset(G2H(A1), 0, need);
    memcpy(G2H(A1), "localhost", 10);
    ST32(A1 + 584, 0); ST32(A1 + 588, 0); ST32(A1 + 592, 1);         /* routing, proxy off; DNS on */
    RET(0);
}
/* protocol statistics: all zero */
HLE(GetUdpStatistics) { if (A1) memset(G2H(A1), 0, 20); RET(0); }
HLE(GetUdpStatisticsEx) { if (A1) memset(G2H(A1), 0, 20); RET(0); }
HLE(GetTcpStatistics) { if (A1) memset(G2H(A1), 0, 60); RET(0); }
HLE(GetTcpStatisticsEx) { if (A1) memset(G2H(A1), 0, 60); RET(0); }
HLE(GetIpStatistics) { if (A1) memset(G2H(A1), 0, 92); RET(0); }
HLE(GetIpStatisticsEx) { if (A1) memset(G2H(A1), 0, 92); RET(0); }
HLE(GetIcmpStatistics) { if (A1) memset(G2H(A1), 0, 208); RET(0); }
HLE(GetIcmpStatisticsEx) { if (A1) memset(G2H(A1), 0, 1040); RET(0); }
HLE(NotifyAddrChange) { RET(997); }                          /* ERROR_IO_PENDING: it never changes */
HLE(NotifyIpInterfaceChange) { if (ARG(5)) STP(ARG(5), 0x1234); RET(0); }
HLE(CancelMibChangeNotify2) { RET(0); }

/* ---------------------------------------------------------------- methods the JIT compiles, by name
 * Mono reports each method it compiles (the profiler's jit_done event). A few small helpers run very often and only
 * move bytes (String.memset, Buffer.Memcpy: ~17% of Side Effects' interpreted instructions); their generated code is
 * handed to dynx64 as "run this natively" (dynx64_native_register), so a call is one memset/memmove instead of
 * thousands of interpreted instructions. ?jitlog=1 logs every compiled method with its address. */
void dynx64_native_register(uint64_t start, int kind);
static uint64_t f_jit_start, f_jit_size, f_meth_class, f_class_name, f_class_ns, f_meth_name;
void dynx64_code_extent(uint64_t start, uint64_t size);
static void jit_done(CPU* c)
{
    uint64_t method = A2, jinfo = A3;
    uint64_t save[16];
    memcpy(save, c->r, sizeof save);
    uint64_t a[1] = { jinfo };
    uint64_t start = rt_invoke(c, f_jit_start, 1, a);
    uint64_t size = f_jit_size ? (uint32_t)rt_invoke(c, f_jit_size, 1, a) : 0;
    a[0] = method;
    uint64_t klass = rt_invoke(c, f_meth_class, 1, a);
    uint64_t mname = rt_invoke(c, f_meth_name, 1, a);
    a[0] = klass;
    uint64_t cname = klass ? rt_invoke(c, f_class_name, 1, a) : 0;
    uint64_t cns = klass ? rt_invoke(c, f_class_ns, 1, a) : 0;
    memcpy(c->r, save, sizeof save);
    if (start && size) dynx64_code_extent(start, size);
    const char* m = mname ? GSTR(mname) : "";
    const char* k = cname ? GSTR(cname) : "";
    const char* ns = cns ? GSTR(cns) : "";
    static int log = -1;
    if (log < 0) log = host_query_flag("jitlog");
    if (log) host_log("[jit] %llx %s.%s:%s", (unsigned long long)start, ns, k, m);
    if (strcmp(ns, "System")) return;
    int kind = 0;
    if (!strcmp(k, "String") && !strcmp(m, "memset")) kind = 1;
    else if ((!strcmp(k, "Buffer") && (!strcmp(m, "Memcpy") || !strcmp(m, "InternalMemcpy"))) ||
             (!strcmp(k, "String") && !strcmp(m, "memcpy"))) kind = 2;
    if (kind) { dynx64_native_register(start, kind); host_log("[unity] %s.%s runs natively (%llx)", k, m, (unsigned long long)start); }
}
static void mono_jit_hook_install(CPU* c)
{
    static int done;
    if (done++) return;
    uint64_t f_create = export_by_name(mono_base, "mono_profiler_create");
    uint64_t f_set = export_by_name(mono_base, "mono_profiler_set_jit_done_callback");
    f_jit_start = export_by_name(mono_base, "mono_jit_info_get_code_start");
    f_jit_size = export_by_name(mono_base, "mono_jit_info_get_code_size");
    f_meth_class = export_by_name(mono_base, "mono_method_get_class");
    f_class_name = export_by_name(mono_base, "mono_class_get_name");
    f_class_ns = export_by_name(mono_base, "mono_class_get_namespace");
    f_meth_name = export_by_name(mono_base, "mono_method_get_name");
    if (!f_create || !f_set || !f_jit_start || !f_meth_class || !f_class_name || !f_class_ns || !f_meth_name) return;
    uint64_t prof = g_calloc(64);
    uint64_t h = rt_invoke(c, f_create, 1, &prof);
    uint64_t a[2] = { h, rt_dyn_thunk(jit_done, "unitywasm_jit_done") };
    rt_invoke(c, f_set, 2, a);
}
