#include "host.h"
#include "sched.h"

#include <stdio.h>
#include <stdlib.h>

typedef struct { uint64_t proc; char name[128]; uint64_t atom; } WClass;
typedef struct { uint64_t hwnd, proc; int w, h, x, y, visible; uint64_t style, exstyle, userdata; unsigned tid; } Wnd;
/* tid: the thread whose queue it is in (the window's creator, or a PostThreadMessage target); 0 = any thread */
typedef struct { uint64_t hwnd, wparam, lparam; uint32_t msg, time; unsigned tid; } Msg;

static WClass classes[64];
static int nclasses;
static Wnd wins[64];
static int nwins;
/* every thread's posted messages in one list, in posting order; each thread takes only its own (as Windows keeps a
   queue per thread: a thread waiting in GetMessage for its thread messages mustn't take the game window's input) */
enum { QMAX = 1024 };
static Msg queue[QMAX];
static int qn;
static uint8_t keys[256];
static int mouse_x, mouse_y, cursor_count;
/* the "desktop" is the canvas, so games default to the render size the page asked for */
static int screen_dim(int i) { int w, h; host_canvas_size(&w, &h); return i ? h : w; }
#define screen_w screen_dim(0)
#define screen_h screen_dim(1)
static int quit_posted;
static uint64_t raw_pending_dx, raw_pending_dy;
static int raw_x, raw_y, raw_buttons;
/* Raw Input: each WM_INPUT's lParam names one event in this ring (Unity 6's Input System reads keys and mouse
   buttons only from here). Keyboard events go out only when the game registered the keyboard (page 1 usage 6) */
#define RAW_MOUSE_DEV 0x60001ull
#define RAW_KBD_DEV 0x60002ull
#define RAW_HANDLE_BASE 0x10000ull
enum { RAWN = 256 };
typedef struct { uint32_t type; int dx, dy; uint16_t bflags, bdata, make, kflags, vkey; uint32_t kmsg; int taken; } RawEv;
static RawEv raw_ring[RAWN];
static uint32_t raw_seq;
static int raw_reg_mouse, raw_reg_kbd;
/* EnableMouseInPointer(TRUE): the mouse also arrives as WM_POINTER* messages. Unity 6's Input System reads mouse
   buttons only from these (flags in HIWORD(wParam), position from GetCursorPos), never from WM_LBUTTONDOWN */
static int mouse_in_pointer;
/* DirectInput reads key states and its own mouse motion (relative, consumed per read) */
static int di_dx, di_dy, di_dz;
int user32_key(int vk) { return keys[vk & 255] & 0x80; }
void user32_di_mouse(int* dx, int* dy, int* dz) { *dx = di_dx; *dy = di_dy; *dz = di_dz; di_dx = di_dy = di_dz = 0; }

#define HWND_BASE 0x20000ull
#define WM_SIZE 0x0005
#define WM_CHAR 0x0102
#define WM_INPUT 0x00FF

static Wnd* wnd(uint64_t h)
{
    for (int i = 0; i < nwins; i++)
        if (wins[i].hwnd == h) return &wins[i];
    return nwins ? &wins[0] : NULL;
}

static Wnd* wnd_exact(uint64_t h)
{
    for (int i = 0; i < nwins; i++)
        if (wins[i].hwnd == h) return &wins[i];
    return NULL;
}

static void post_to(unsigned tid, uint64_t hwnd, uint32_t msg, uint64_t wp, uint64_t lp)
{
    if (qn == QMAX) return;
    queue[qn++] = (Msg){ hwnd, wp, lp, msg, (uint32_t)(host_ticks_ns() / 1000000), tid };
}

/* a window's messages go to the thread that created it */
static int inputlog(void) { static int v = -1; if (v < 0) v = host_query_flag("inputlog"); return v; }
static int is_input_msg(uint32_t m) { return m == 0xFF || (m >= 0x100 && m <= 0x109) || (m >= 0x200 && m <= 0x20E) || m == 6 || m == 7 || m == 8 || m == 0x1C; }
static void post(uint64_t hwnd, uint32_t msg, uint64_t wp, uint64_t lp)
{
    Wnd* w = wnd_exact(hwnd);
    if (inputlog() && is_input_msg(msg) && msg != 0x200 && msg != 0xFF)
        host_log("[input] post %x to %llx (thread %u) wp %llx lp %llx", msg, (unsigned long long)hwnd, w ? w->tid : 0,
                 (unsigned long long)wp, (unsigned long long)lp);
    post_to(w ? w->tid : 0, hwnd, msg, wp, lp);
}

/* the first message for this thread that passes GetMessage/PeekMessage's filters (window: 0 any, -1 thread
   messages only; message range: both 0 = all), or -1 */
static int find_msg(uint64_t hwnd, uint32_t lo, uint32_t hi)
{
    unsigned me = sched_current_id();
    for (int i = 0; i < qn; i++) {
        Msg* m = &queue[i];
        if (m->tid && m->tid != me) continue;
        if ((int64_t)hwnd == -1 || (uint32_t)hwnd == 0xFFFFFFFFu) { if (m->hwnd) continue; }
        else if (hwnd && m->hwnd != hwnd) continue;
        if ((lo || hi) && (m->msg < lo || m->msg > hi)) continue;
        return i;
    }
    return -1;
}

static void take_msg(int i)
{
    memmove(queue + i, queue + i + 1, sizeof queue[0] * (size_t)(qn - i - 1));
    qn--;
}

/* input goes to the window the game last showed or focused (UE makes helper windows first) */
static uint64_t focus_hwnd;
/* for other modules (winmm callbacks): a message to a window, or to the main one */
void user32_post(uint64_t hwnd, uint32_t msg, uint64_t wp, uint64_t lp);
static uint64_t main_hwnd(void) { return focus_hwnd ? focus_hwnd : nwins ? wins[0].hwnd : 0; }

static const uint8_t vk_to_sc[256];

static void raw_post(uint64_t h, RawEv e)
{
    uint32_t id = raw_seq++;
    raw_ring[id % RAWN] = e;
    post(h, WM_INPUT, 0, RAW_HANDLE_BASE + id);
}
static RawEv* raw_find(uint64_t handle)
{
    if (handle < RAW_HANDLE_BASE) return NULL;
    uint32_t id = (uint32_t)(handle - RAW_HANDLE_BASE);
    if (raw_seq - id > RAWN || id >= raw_seq) return NULL;
    return &raw_ring[id % RAWN];
}
static int raw_hdr(void) { return RT_G32 ? 16 : 24; }
static int raw_size(const RawEv* e) { return raw_hdr() + (e->type == 1 ? 16 : (RT_G32 ? 24 : 24)); }
/* writes one RAWINPUT (header and body), returns its size */
static int raw_write(uint64_t p, const RawEv* e, int header_only)
{
    int hs = raw_hdr(), sz = raw_size(e);
    memset(G2H(p), 0, (size_t)(header_only ? hs : sz));
    ST32(p, e->type);
    ST32(p + 4, (uint32_t)sz);
    if (RT_G32) ST32(p + 8, (uint32_t)(e->type == 1 ? RAW_KBD_DEV : RAW_MOUSE_DEV));
    else ST64(p + 8, e->type == 1 ? RAW_KBD_DEV : RAW_MOUSE_DEV);
    if (header_only) return hs;
    uint64_t b = p + (uint64_t)hs;
    if (e->type == 1) {             /* RAWKEYBOARD */
        ST16(b, e->make);
        ST16(b + 2, e->kflags);
        ST16(b + 6, e->vkey);
        ST32(b + 8, e->kmsg);
    } else {                        /* RAWMOUSE: relative motion */
        ST16(b + 4, e->bflags);
        ST16(b + 6, e->bdata);
        ST32(b + 8, (uint32_t)raw_buttons);
        ST32(b + 12, (uint32_t)e->dx);
        ST32(b + 16, (uint32_t)e->dy);
    }
    return sz;
}
static int vk_extended(int vk)
{
    switch (vk) {
    case 0x21: case 0x22: case 0x23: case 0x24: case 0x25: case 0x26: case 0x27: case 0x28:
    case 0x2D: case 0x2E: case 0x5B: case 0x5C: case 0x5D: case 0x6F: case 0x90: case 0xA3: case 0xA5:
        return 1;
    }
    return 0;
}

static void win_origin(uint64_t h, int* x, int* y);
/* WM_POINTERUPDATE 0x245 / DOWN 0x246 / UP 0x247 / WHEEL 0x24E for pointer 1 (the mouse): wParam = id | flags << 16
   (INRANGE 0x2, INCONTACT 0x4 while a button is down, FIRSTBUTTON 0x10 .. FIFTHBUTTON 0x100), lParam = screen point */
static void pointer_post(uint64_t h, uint32_t msg, int wheel)
{
    static const uint32_t bit[] = { 0x10, 0x20, 0x40, 0x80, 0x100 };
    uint32_t fl = 0x2;
    for (int i = 0; i < 5; i++) if (raw_buttons & (1 << i)) fl |= bit[i];
    if (raw_buttons) fl |= 0x4;
    uint64_t wp = msg == 0x24E ? 1 | ((uint64_t)(uint16_t)(int16_t)wheel << 16) : 1 | ((uint64_t)fl << 16);
    int ox, oy;
    win_origin(h, &ox, &oy);
    post(h, msg, wp, (uint64_t)(uint16_t)(mouse_x + ox) | ((uint64_t)(uint16_t)(mouse_y + oy) << 16));
}

void user32_event(int type, int a, int b, int d1, int d2)
{
    /* keys from the page carry no scan code: give them their real one. Engines read it from lParam to tell left and
       right Shift/Ctrl/Alt apart (UE: MapVirtualKey(scan, MAPVK_VSC_TO_VK_EX)); with 0 they got VK_LBUTTON, so every
       Shift press was also a left click */
    if ((type == HOST_EV_KEY_DOWN || type == HOST_EV_KEY_UP) && !b) b = vk_to_sc[a & 255];
    uint64_t h = main_hwnd();
    if (!h) return;
    if ((type == HOST_EV_KEY_DOWN || type == HOST_EV_KEY_UP) && raw_reg_kbd) {
        int up = type == HOST_EV_KEY_UP;
        /* Raw Input reports the generic Shift/Ctrl/Alt key with the side in the scan code and E0 flag */
        int vk = a & 255, gvk = vk == 0xA0 || vk == 0xA1 ? 0x10 : vk == 0xA2 || vk == 0xA3 ? 0x11 : vk == 0xA4 || vk == 0xA5 ? 0x12 : vk;
        raw_post(h, (RawEv){ .type = 1, .make = (uint16_t)(b & 0x7F), .kflags = (uint16_t)((up ? 1 : 0) | (vk_extended(vk) ? 2 : 0)),
                             .vkey = (uint16_t)gvk, .kmsg = vk == 0x12 || vk == 0xA4 || vk == 0xA5 ? (up ? 0x105u : 0x104u) : (up ? 0x101u : 0x100u) });
    }
    switch (type) {
    case HOST_EV_KEY_DOWN: keys[a & 255] = 0x80; post(h, a == 0x12 ? 0x104 : 0x100, (uint64_t)a, 1 | ((uint64_t)b << 16)); break;
    case HOST_EV_KEY_UP: keys[a & 255] = 0; post(h, a == 0x12 ? 0x105 : 0x101, (uint64_t)a, 0xC0000001ull | ((uint64_t)b << 16)); break;
    case HOST_EV_CHAR: post(h, WM_CHAR, (uint64_t)a, 1); break;
    case HOST_EV_MOUSE_MOVE:
        mouse_x = a; mouse_y = b;
        post(h, 0x200, (uint64_t)raw_buttons, (uint64_t)(uint16_t)a | ((uint64_t)(uint16_t)b << 16));
        if (mouse_in_pointer) pointer_post(h, 0x245, 0);
        if (d1 || d2) { raw_x += d1; raw_y += d2; di_dx += d1; di_dy += d2; raw_post(h, (RawEv){ .type = 0, .dx = d1, .dy = d2 }); }
        break;
    case HOST_EV_MOUSE_BUTTON: {
        static const uint32_t down[] = { 0x201, 0x204, 0x207, 0x20B, 0x20B }, up[] = { 0x202, 0x205, 0x208, 0x20C, 0x20C };
        static const int vk[] = { 1, 2, 4, 5, 6 };
        int btn = a < 5 ? a : 0;
        keys[vk[btn]] = b ? 0x80 : 0;
        raw_buttons = b ? raw_buttons | (1 << btn) : raw_buttons & ~(1 << btn);
        uint64_t wp = btn >= 3 ? ((uint64_t)(btn - 2) << 16) : 0;
        post(h, b ? down[btn] : up[btn], wp, (uint64_t)(uint16_t)mouse_x | ((uint64_t)(uint16_t)mouse_y << 16));
        /* RI_MOUSE_*_BUTTON_DOWN/UP: left 1/2, right 4/8, middle 0x10/0x20, X1 0x40/0x80, X2 0x100/0x200 */
        static const uint16_t rdown[] = { 0x1, 0x4, 0x10, 0x40, 0x100 };
        if (raw_reg_mouse) raw_post(h, (RawEv){ .type = 0, .bflags = (uint16_t)(b ? rdown[btn] : rdown[btn] << 1) });
        /* first button down: POINTERDOWN; last one up: POINTERUP; a change while others stay down: POINTERUPDATE */
        if (mouse_in_pointer) pointer_post(h, b ? (raw_buttons == (1 << btn) ? 0x246 : 0x245) : (raw_buttons ? 0x245 : 0x247), 0);
        break;
    }
    case HOST_EV_WHEEL:
        if (mouse_in_pointer) pointer_post(h, 0x24E, a * 120);
        if (raw_reg_mouse) raw_post(h, (RawEv){ .type = 0, .bflags = 0x400, .bdata = (uint16_t)(int16_t)(a * 120) });
        di_dz += a * 120; post(h, 0x20A, (uint64_t)(uint16_t)(int16_t)(a * 120) << 16, (uint64_t)(uint16_t)mouse_x | ((uint64_t)(uint16_t)mouse_y << 16)); break;
    case HOST_EV_RESIZE: {
        Wnd* w = wnd(h);
        w->w = a; w->h = b;
        post(h, WM_SIZE, 0, (uint64_t)(uint16_t)a | ((uint64_t)(uint16_t)b << 16));
        break;
    }
    case HOST_EV_FOCUS: post(h, 0x0006, a ? 1 : 0, 0); post(h, a ? 0x0007 : 0x0008, 0, 0); break;
    case HOST_EV_CLOSE: post(h, 0x0010, 0, 0); break;
    }
}

static uint64_t call_wndproc(CPU* c, Wnd* w, uint32_t msg, uint64_t wp, uint64_t lp)
{
    if (inputlog() && is_input_msg(msg) && msg != 0x200 && msg != 0xFF)
        host_log("[input] wndproc %llx (%llx) gets %x", (unsigned long long)(w ? w->hwnd : 0), (unsigned long long)(w ? w->proc : 0), msg);
    if (!w || !w->proc) return 0;
    uint64_t a[4] = { w->hwnd, msg, wp, lp };
    return rt_invoke(c, w->proc, 4, a);
}

void hle_CreateWindowExW(CPU*);
static void wcopy_name(uint64_t p, char* out, size_t cap)
{
    if (p < 0x10000) snprintf(out, cap, "#%llu", (unsigned long long)p);
    else wstr_to_utf8(p, out, cap);
}

/* WNDCLASS(EX): the window procedure and class name; 32-bit games use the 4-byte-pointer layout */
static void class_fields(uint64_t p, int ex, uint64_t* proc, uint64_t* name)
{
    if (RT_G32) { *proc = LD32(p + (ex ? 8 : 4)); *name = LD32(p + (ex ? 40 : 36)); }
    else { *proc = LD64(p + 8); *name = LD64(p + 64); }
}
HLE(RegisterClassW)
{
    if (nclasses == 64) { RET(0); return; }
    WClass* k = &classes[nclasses++];
    uint64_t name;
    class_fields(A1, 0, &k->proc, &name);
    wcopy_name(name, k->name, sizeof k->name);
    k->atom = 0xC000 + (uint64_t)nclasses;
    RET(k->atom);
}
HLE(RegisterClassExW)
{
    if (nclasses == 64) { RET(0); return; }
    WClass* k = &classes[nclasses++];
    uint64_t name;
    class_fields(A1, 1, &k->proc, &name);
    wcopy_name(name, k->name, sizeof k->name);
    k->atom = 0xC000 + (uint64_t)nclasses;
    RET(k->atom);
}
static void acopy_name(uint64_t p, char* out, size_t cap)
{
    if (p < 0x10000) { snprintf(out, cap, "#%llu", (unsigned long long)p); return; }
    size_t i = 0;
    for (; i + 1 < cap; i++) { out[i] = (char)LD8(p + i); if (!out[i]) return; }
    out[i] = 0;
}
static void register_class_a(CPU* c)
{
    if (nclasses == 64) { RET(0); return; }
    WClass* k = &classes[nclasses++];
    uint64_t name;
    /* the ANSI entry serves WNDCLASSA and WNDCLASSEXA alike: the Ex form starts with its size */
    class_fields(A1, LD32(A1) == (RT_G32 ? 48u : 80u), &k->proc, &name);
    acopy_name(name, k->name, sizeof k->name);
    k->atom = 0xC000 + (uint64_t)nclasses;
    RET(k->atom);
}
HLE(RegisterClassA) { register_class_a(c); }
HLE(RegisterClassExA) { register_class_a(c); }
STUB(UnregisterClassW, 1)
STUB(UnregisterClassA, 1)
/* the class name and title as wide copies, then the wide version */
HLE(CreateWindowExA)
{
    char cls[128], title[512];
    acopy_name(A2, cls, sizeof cls);
    acopy_name(A3, title, sizeof title);
    uint64_t wc = A2, wt = 0;
    if (A2 >= 0x10000) { wc = g_alloc(2 * strlen(cls) + 2); utf8_to_wstr(cls, wc, strlen(cls) + 1); }
    if (A3) { wt = g_alloc(2 * strlen(title) + 2); utf8_to_wstr(title, wt, strlen(title) + 1); }
    uint64_t oc = A2;
    R(2) = wc;
    R(8) = wt;
    hle_CreateWindowExW(c);
    if (oc >= 0x10000) g_free(wc);
    if (wt) g_free(wt);
}

HLE(CreateWindowExW)
{
    char cls[128];
    wcopy_name(A2, cls, sizeof cls);
    WClass* k = NULL;
    for (int i = 0; i < nclasses; i++)
        if (!strcmp(classes[i].name, cls) || (A2 < 0x10000 && classes[i].atom == A2)) k = &classes[i];
    if (nwins == 64) { RET(0); return; }
    Wnd* w = &wins[nwins];
    memset(w, 0, sizeof *w);
    w->hwnd = HWND_BASE + 0x10ull * (uint64_t)(nwins + 1);
    w->tid = sched_current_id();
    w->proc = k ? k->proc : 0;
    w->style = A4;
    w->exstyle = A1;
    int x = (int)(int32_t)ARG(5), y = (int)(int32_t)ARG(6), cw = (int)(int32_t)ARG(7), ch = (int)(int32_t)ARG(8);
    host_canvas_size(&w->w, &w->h);
    if (cw > 0 && cw != (int)0x80000000 && !w->w) { w->w = cw; w->h = ch; }
    w->x = x == (int)0x80000000 ? 0 : x;
    w->y = y == (int)0x80000000 ? 0 : y;
    nwins++;
    if (inputlog()) host_log("[input] CreateWindowEx class \"%s\" -> %llx (thread %u, style %llx, parent %llx)", cls,
                             (unsigned long long)w->hwnd, w->tid, (unsigned long long)A4, (unsigned long long)ARG(9));
    /* CREATESTRUCTW: params, instance, menu, parent (pointer-sized), cy, cx, y, x, style, name, class, ex style */
    uint64_t cs = g_calloc(80);
    uint32_t q = GP;
    STP(cs, ARG(12));
    STP(cs + q, ARG(11));
    STP(cs + 2 * q, ARG(10));
    STP(cs + 3 * q, ARG(9));
    ST32(cs + 4 * q, (uint32_t)w->h);
    ST32(cs + 4 * q + 4, (uint32_t)w->w);
    ST32(cs + 4 * q + 8, (uint32_t)w->y);
    ST32(cs + 4 * q + 12, (uint32_t)w->x);
    ST32(cs + 4 * q + 16, (uint32_t)A4);
    STP(cs + (RT_G32 ? 36 : 56), A3);
    STP(cs + (RT_G32 ? 40 : 64), A2);
    ST32(cs + (RT_G32 ? 44 : 72), (uint32_t)A1);    uint64_t hwnd = w->hwnd;
    int idx = nwins - 1;
    call_wndproc(c, &wins[idx], 0x0081, 0, cs);
    call_wndproc(c, &wins[idx], 0x0001, 0, cs);
    call_wndproc(c, &wins[idx], WM_SIZE, 0, (uint64_t)(uint16_t)wins[idx].w | ((uint64_t)(uint16_t)wins[idx].h << 16));
    RET(hwnd);
}

HLE(DestroyWindow) { Wnd* w = wnd(A1); if (w) { call_wndproc(c, w, 0x0002, 0, 0); call_wndproc(c, w, 0x0082, 0, 0); } RET(1); }
HLE(DefWindowProcW)
{
    uint32_t msg = (uint32_t)A2;
    if (msg == 0x0010) { hle_DestroyWindow(c); RET(0); return; }
    if (msg == 0x0081) { RET(1); return; }
    RET(0);
}
HLE(CallWindowProcW) { uint64_t a[4] = { A2, A3, A4, ARG(5) }; RET(rt_invoke(c, A1, 4, a)); }

static int pump(CPU* c, uint64_t hwnd, uint32_t lo, uint32_t hi)
{
    host_poll_events();
    (void)c;
    return find_msg(hwnd, lo, hi);
}

/* MSG: hwnd, message, wParam, lParam (pointer-sized from hwnd on), time, pt */
static void write_msg(uint64_t p, Msg* m)
{
    STP(p, m->hwnd);
    ST32(p + GP, m->msg);
    STP(p + 2 * GP, m->wparam);
    STP(p + 3 * GP, m->lparam);
    ST32(p + 4 * GP, m->time);
    ST32(p + 4 * GP + 4, (uint32_t)mouse_x);
    ST32(p + 4 * GP + 8, (uint32_t)mouse_y);
}

HLE(PeekMessageW)
{
    if (quit_posted == 1) {
        Msg q = { main_hwnd(), 0, 0, 0x12, 0 };
        write_msg(A1, &q);
        if (ARG(5) & 1) quit_posted = 2;
        RET(1);
        return;
    }
    int i = pump(c, A2, (uint32_t)A3, (uint32_t)A4);
    if (i < 0) { RET(0); return; }
    write_msg(A1, &queue[i]);
    if (ARG(5) & 1) take_msg(i);
    RET(1);
}
HLE(PeekMessageA) { hle_PeekMessageW(c); }
HLE(GetMessageW)
{
    uint64_t out = A1, hwnd = A2;
    uint32_t lo = (uint32_t)A3, hi = (uint32_t)A4;
    int i;
    while ((i = pump(c, hwnd, lo, hi)) < 0 && !quit_posted) {
        sched_wait_frame(c);
    }
    if (i < 0) { RET(0); return; }
    write_msg(out, &queue[i]);
    take_msg(i);
    RET(1);
}
HLE(TranslateMessage) { RET(0); }
HLE(DispatchMessageW)
{
    Wnd* w = wnd_exact(LDP(A1));
    RET(w ? call_wndproc(c, w, (uint32_t)LD32(A1 + GP), LDP(A1 + 2 * GP), LDP(A1 + 3 * GP)) : 0);
}
HLE(DispatchMessageA) { hle_DispatchMessageW(c); }
HLE(PostMessageW) { post(A1 ? A1 : main_hwnd(), (uint32_t)A2, A3, A4); sched_notify(); RET(1); }
HLE(SendMessageW) { RET(call_wndproc(c, wnd(A1), (uint32_t)A2, A3, A4)); }
HLE(PostQuitMessage) { quit_posted = 1; RET(0); }
HLE(PostThreadMessageW) { post_to((unsigned)A1, 0, (uint32_t)A2, A3, A4); sched_notify(); RET(1); }
STUB(WaitMessage, 1)
/* MsgWaitForMultipleObjects(Ex): hle_unity.c (UnityWasm) */
STUB(GetQueueStatus, 0)

static void rect(uint64_t p, int l, int t, int r, int b) { ST32(p, (uint32_t)l); ST32(p + 4, (uint32_t)t); ST32(p + 8, (uint32_t)r); ST32(p + 12, (uint32_t)b); }

HLE(GetClientRect) { Wnd* w = wnd(A1); rect(A2, 0, 0, w ? w->w : screen_w, w ? w->h : screen_h); RET(1); }
HLE(GetWindowRect) { Wnd* w = wnd(A1); if (w) rect(A2, w->x, w->y, w->x + w->w, w->y + w->h); else rect(A2, 0, 0, screen_w, screen_h); RET(1); }
STUB(AdjustWindowRectEx, 1)
STUB(AdjustWindowRect, 1)
/* the canvas shows the main window's client area: screen = window origin + canvas position */
static void win_origin(uint64_t h, int* x, int* y) { Wnd* w = wnd(h ? h : main_hwnd()); *x = w ? w->x : 0; *y = w ? w->y : 0; }
HLE(ClientToScreen) { int x, y; win_origin(A1, &x, &y); if (A2) { ST32(A2, LD32(A2) + (uint32_t)x); ST32(A2 + 4, LD32(A2 + 4) + (uint32_t)y); } RET(1); }
HLE(ScreenToClient) { int x, y; win_origin(A1, &x, &y); if (A2) { ST32(A2, LD32(A2) - (uint32_t)x); ST32(A2 + 4, LD32(A2 + 4) - (uint32_t)y); } RET(1); }
HLE(SetWindowPos)
{
    Wnd* w = wnd(A1);
    if (w && !(ARG(7) & 1)) {
        int nw = (int)(int32_t)ARG(5), nh = (int)(int32_t)ARG(6);
        int cw, ch;
        host_canvas_size(&cw, &ch);
        if (nw > 0 && nh > 0 && !cw) { w->w = nw; w->h = nh; }
    }
    if (w && !(ARG(7) & 2)) { w->x = (int)(int32_t)A3; w->y = (int)(int32_t)A4; }
    RET(1);
}
HLE(MoveWindow) { RET(1); }
HLE(GetSystemMetrics)
{
    switch ((int)A1) {
    case 0: case 16: case 78: RET(screen_w); return;
    case 1: case 17: case 79: RET(screen_h); return;
    case 76: case 77: RET(0); return;
    case 80: RET(1); return;
    case 32: case 33: RET(4); return;
    case 4: RET(23); return;
    case 11: case 12: RET(32); return;
    case 43: RET(3); return;
    case 19: RET(1); return;
    default: RET(0); return;
    }
}
HLE(MonitorFromWindow) { RET(0x30001); }
HLE(MonitorFromPoint) { RET(0x30001); }
HLE(MonitorFromRect) { RET(0x30001); }
HLE(GetMonitorInfoW)
{
    uint32_t size = (uint32_t)LD32(A2);
    rect(A2 + 4, 0, 0, screen_w, screen_h);
    rect(A2 + 20, 0, 0, screen_w, screen_h);
    ST32(A2 + 36, 1);
    if (size >= 104) utf8_to_wstr("\\\\.\\DISPLAY1", A2 + 40, 32);
    RET(1);
}
HLE(EnumDisplayMonitors)
{
    uint64_t r = g_calloc(16);
    rect(r, 0, 0, screen_w, screen_h);
    uint64_t a[4] = { 0x30001, A1, r, A4 };
    rt_invoke(c, A3, 4, a);
    RET(1);
}
HLE(EnumDisplayDevicesW)
{
    uint32_t i = (uint32_t)A2;
    if (i > 0) { RET(0); return; }
    uint64_t d = A3;
    uint32_t cb = (uint32_t)LD32(d);
    memset(G2H(d + 4), 0, cb - 4);
    utf8_to_wstr(A1 ? "Web Monitor" : "\\\\.\\DISPLAY1", d + 4, 32);
    utf8_to_wstr(A1 ? "Generic Monitor" : "WebGL Display Adapter", d + 68, 128);
    ST32(d + 324, A1 ? 3 : 5);
    utf8_to_wstr("PCI\\VEN_1234&DEV_5678", d + 328, 128);
    RET(1);
}
HLE(EnumDisplayDevicesA)
{
    if ((uint32_t)A2 > 0) { RET(0); return; }
    uint64_t d = A3;
    uint32_t cb = (uint32_t)LD32(d);
    memset(G2H(d + 4), 0, cb - 4);
    snprintf((char*)G2H(d + 4), 32, "%s", A1 ? "Web Monitor" : "\\\\.\\DISPLAY1");
    snprintf((char*)G2H(d + 36), 128, "WebGL Display Adapter");
    ST32(d + 164, 5);
    RET(1);
}
static const int modes[][2] = { { 0, 0 }, { 1280, 720 }, { 1600, 900 }, { 1920, 1080 }, { 1024, 768 }, { 800, 600 } };
HLE(EnumDisplaySettingsW)
{
    int32_t idx = (int32_t)A2;
    int w = screen_w, h = screen_h;
    if (idx >= 1 && idx < 6) { w = modes[idx][0]; h = modes[idx][1]; }
    else if (idx >= 6) { RET(0); return; }
    uint64_t d = A3;
    uint16_t sz = (uint16_t)LD16(d + 68);
    memset(G2H(d), 0, sz ? sz : 220);
    utf8_to_wstr("WebDisplay", d, 32);
    ST16(d + 68, sz ? sz : 220);
    ST32(d + 72, 0x5C0000);
    ST32(d + 168, 32);
    ST32(d + 172, (uint32_t)w);
    ST32(d + 176, (uint32_t)h);
    ST32(d + 184, 60);
    RET(1);
}
HLE(EnumDisplaySettingsExW) { hle_EnumDisplaySettingsW(c); }
STUB(ChangeDisplaySettingsExW, 0)
STUB(ChangeDisplaySettingsW, 0)

/* the mouse is captured (pointer lock) only while the game both asks for it (ClipCursor) and hides the Windows cursor:
   in menus and settings the game shows its cursor, so the browser's pointer is left free there */
static int clip_wanted, cursor_set = 1, lock_state = -1;
static void update_mouse(void)
{
    int visible = cursor_count >= 0 && cursor_set;
    int lock = clip_wanted && !visible;
    host_show_cursor(visible);
    if (lock != lock_state) {
        lock_state = lock;
        host_lock_pointer(lock);
    }
}
HLE(ShowCursor) { cursor_count += A1 ? 1 : -1; update_mouse(); RET((uint64_t)(int64_t)cursor_count); }
/* SetCursor(NULL) hides the cursor (UE3 does it on WM_SETCURSOR while the game owns the mouse) */
HLE(SetCursor) { int was = cursor_set; cursor_set = A1 != 0; if (was != cursor_set) update_mouse(); RET(was ? 0x50001 : 0); }
STUB(LoadCursorW, 0x50001)
STUB(LoadCursorFromFileW, 0x50002)
STUB(LoadIconW, 0x50003)
STUB(LoadImageW, 0x50004)
STUB(CreateIconIndirect, 0x50005)
STUB(DestroyCursor, 1)
STUB(DestroyIcon, 1)
HLE(GetCursorPos) { int x, y; win_origin(0, &x, &y); ST32(A1, (uint32_t)(mouse_x + x)); ST32(A1 + 4, (uint32_t)(mouse_y + y)); RET(1); }
HLE(SetCursorPos) { int x, y; win_origin(0, &x, &y); mouse_x = (int)A1 - x; mouse_y = (int)A2 - y; RET(1); }
HLE(ClipCursor) { clip_wanted = A1 != 0; update_mouse(); RET(1); }
HLE(GetClipCursor) { rect(A1, 0, 0, screen_w, screen_h); RET(1); }
HLE(GetKeyState) { RET((uint64_t)(int64_t)(int16_t)(keys[A1 & 255] ? 0x8000 : 0)); }
HLE(GetAsyncKeyState) { RET((uint64_t)(int64_t)(int16_t)(keys[A1 & 255] ? 0x8000 : 0)); }
HLE(GetKeyboardState) { memcpy(G2H(A1), keys, 256); RET(1); }
static const uint8_t vk_to_sc[256] = {
    [0x1B] = 0x01, ['1'] = 0x02, ['2'] = 0x03, ['3'] = 0x04, ['4'] = 0x05, ['5'] = 0x06, ['6'] = 0x07, ['7'] = 0x08, ['8'] = 0x09, ['9'] = 0x0A, ['0'] = 0x0B,
    [0x08] = 0x0E, [0x09] = 0x0F, ['Q'] = 0x10, ['W'] = 0x11, ['E'] = 0x12, ['R'] = 0x13, ['T'] = 0x14, ['Y'] = 0x15, ['U'] = 0x16, ['I'] = 0x17, ['O'] = 0x18,
    ['P'] = 0x19, [0x0D] = 0x1C, [0x11] = 0x1D, ['A'] = 0x1E, ['S'] = 0x1F, ['D'] = 0x20, ['F'] = 0x21, ['G'] = 0x22, ['H'] = 0x23, ['J'] = 0x24, ['K'] = 0x25,
    ['L'] = 0x26, [0x10] = 0x2A, ['Z'] = 0x2C, ['X'] = 0x2D, ['C'] = 0x2E, ['V'] = 0x2F, ['B'] = 0x30, ['N'] = 0x31, ['M'] = 0x32, [0x12] = 0x38, [0x20] = 0x39,
    [0x14] = 0x3A, [0x70] = 0x3B, [0x71] = 0x3C, [0x72] = 0x3D, [0x73] = 0x3E, [0x74] = 0x3F, [0x75] = 0x40, [0x76] = 0x41, [0x77] = 0x42, [0x78] = 0x43,
    [0x79] = 0x44, [0x7A] = 0x57, [0x7B] = 0x58, [0x26] = 0x48, [0x25] = 0x4B, [0x27] = 0x4D, [0x28] = 0x50, [0x24] = 0x47, [0x23] = 0x4F, [0x21] = 0x49,
    [0x22] = 0x51, [0x2D] = 0x52, [0x2E] = 0x53, [0xA0] = 0x2A, [0xA1] = 0x36, [0xA2] = 0x1D, [0xA4] = 0x38, [0xC0] = 0x29, [0xBD] = 0x0C, [0xBB] = 0x0D,
    [0xDB] = 0x1A, [0xDD] = 0x1B, [0xBA] = 0x27, [0xDE] = 0x28, [0xBC] = 0x33, [0xBE] = 0x34, [0xBF] = 0x35, [0xDC] = 0x2B,
};
HLE(MapVirtualKeyW)
{
    uint32_t code = (uint32_t)A1, type = (uint32_t)A2;
    if (type == 0 || type == 4) { RET(vk_to_sc[code & 255]); return; }
    if (type == 1 || type == 3) {
        code &= 0xFF;
        if (!code) { RET(0); return; }   /* no scan code: no key (not VK_LBUTTON, the first entry without one) */
        /* MAPVK_VSC_TO_VK_EX tells the left and right modifiers apart */
        if (type == 3) {
            uint32_t ex = code == 0x2A ? 0xA0 : code == 0x36 ? 0xA1 : code == 0x1D ? 0xA2 : code == 0x38 ? 0xA4 : 0;
            if (ex) { RET(ex); return; }
        }
        for (int i = 1; i < 256; i++) if (vk_to_sc[i] == code) { RET(i); return; }
        RET(0);
        return;
    }
    if (type == 2) {
        /* the unshifted character of a key on a US layout; engines build their key names from this (UE: ` = Tilde) */
        static const uint8_t oem[256] = { [0x08] = 8, [0x09] = 9, [0x0D] = 13, [0x1B] = 27, [0x20] = ' ', [0xC0] = '`', [0xBD] = '-', [0xBB] = '=',
            [0xDB] = '[', [0xDD] = ']', [0xDC] = '\\', [0xBA] = ';', [0xDE] = '\'',[0xBC] = ',', [0xBE] = '.', [0xBF] = '/', [0x6A] = '*', [0x6B] = '+',
            [0x6D] = '-', [0x6E] = '.', [0x6F] = '/' };
        uint32_t k = code & 255;
        RET(k >= 'A' && k <= 'Z' ? k : k >= '0' && k <= '9' ? k : k >= 0x60 && k <= 0x69 ? '0' + (k - 0x60) : oem[k]);
        return;
    }
    RET(0);
}
HLE(MapVirtualKeyA) { hle_MapVirtualKeyW(c); }
STUB(GetKeyboardLayout, 0x04090409)
/* GetKeyNameText(lParam, buffer, chars): the key's name from its scan code (bits 16-23) and extended bit (24) */
static const char* key_name(uint32_t lp)
{
    uint32_t sc = (lp >> 16) & 0xFF, ext = (lp >> 24) & 1;
    static const char* base[0x59] = {
        0, "Esc", "1", "2", "3", "4", "5", "6", "7", "8", "9", "0", "-", "=", "Backspace", "Tab", "Q", "W", "E", "R", "T", "Y", "U", "I", "O", "P",
        "[", "]", "Enter", "Ctrl", "A", "S", "D", "F", "G", "H", "J", "K", "L", ";", "'", "`", "Shift", "\\", "Z", "X", "C", "V", "B", "N", "M",
        ",", ".", "/", "Right Shift", "Num *", "Alt", "Space", "Caps Lock", "F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8", "F9", "F10",
        "Pause", "Scroll Lock", "Num 7", "Num 8", "Num 9", "Num -", "Num 4", "Num 5", "Num 6", "Num +", "Num 1", "Num 2", "Num 3", "Num 0",
        "Num Del", "Sys Req", 0, 0, "F11", "F12" };
    if (ext) {
        switch (sc) {
        case 0x1C: return "Num Enter"; case 0x1D: return "Right Ctrl"; case 0x35: return "Num /"; case 0x37: return "Prnt Scrn";
        case 0x38: return "Right Alt"; case 0x45: return "Num Lock"; case 0x47: return "Home"; case 0x48: return "Up"; case 0x49: return "Page Up";
        case 0x4B: return "Left"; case 0x4D: return "Right"; case 0x4F: return "End"; case 0x50: return "Down"; case 0x51: return "Page Down";
        case 0x52: return "Insert"; case 0x53: return "Delete"; case 0x5B: return "Left Windows"; case 0x5C: return "Right Windows"; case 0x5D: return "Application";
        }
    }
    return sc < 0x59 ? base[sc] : 0;
}
HLE(GetKeyNameTextW)
{
    const char* n = key_name((uint32_t)A1);
    int cap = (int)A3;
    if (!n || cap < 1) { RET(0); return; }
    int len = (int)strlen(n);
    if (len > cap - 1) len = cap - 1;
    for (int i = 0; i < len; i++) ST16(A2 + 2 * i, (uint8_t)n[i]);
    ST16(A2 + 2 * len, 0);
    RET(len);
}
HLE(GetKeyNameTextA)
{
    const char* n = key_name((uint32_t)A1);
    int cap = (int)A3;
    if (!n || cap < 1) { RET(0); return; }
    int len = (int)strlen(n);
    if (len > cap - 1) len = cap - 1;
    memcpy(G2H(A2), n, (size_t)len);
    ST8(A2 + len, 0);
    RET(len);
}
/* ToUnicode(vk, scan, key state[256], buffer, chars, flags): the US layout, with Shift and Caps Lock from the key state */
static uint32_t us_char(uint32_t vk, uint64_t ks)
{
    int shift = ks && ((LD8(ks + 0x10) | LD8(ks + 0xA0) | LD8(ks + 0xA1)) & 0x80), caps = ks && (LD8(ks + 0x14) & 1);
    int ctrl = ks && ((LD8(ks + 0x11) | LD8(ks + 0xA2)) & 0x80);
    uint32_t ch = 0;
    static const char punct[][3] = { { 0xBA, ';', ':' }, { 0xBB, '=', '+' }, { 0xBC, ',', '<' }, { 0xBD, '-', '_' }, { 0xBE, '.', '>' }, { 0xBF, '/', '?' },
                                     { 0xC0, '`', '~' }, { 0xDB, '[', '{' }, { 0xDC, 92, '|' }, { 0xDD, ']', '}' }, { 0xDE, 39, '"' } };
    static const char shifted_digits[] = ")!@#$%^&*(";
    if (vk >= 'A' && vk <= 'Z') ch = (shift ^ caps) ? vk : vk + 32;
    else if (vk >= '0' && vk <= '9') ch = shift ? (uint8_t)shifted_digits[vk - '0'] : vk;
    else if (vk >= 0x60 && vk <= 0x69) ch = '0' + (vk - 0x60);
    else if (vk == 0x6A) ch = '*'; else if (vk == 0x6B) ch = '+'; else if (vk == 0x6D) ch = '-'; else if (vk == 0x6E) ch = '.'; else if (vk == 0x6F) ch = '/';
    else if (vk == 0x20 || vk == 0x0D || vk == 0x08 || vk == 0x09 || vk == 0x1B) ch = vk;
    else for (size_t i = 0; i < sizeof punct / sizeof punct[0]; i++) if ((uint8_t)punct[i][0] == vk) ch = (uint8_t)punct[i][shift ? 2 : 1];
    if (ctrl && ch >= 'a' && ch <= 'z') ch -= 96;
    else if (ctrl && ch >= 'A' && ch <= 'Z') ch -= 64;
    return ch;
}
HLE(ToUnicode)
{
    uint64_t buf = A4;
    int cap = (int)ARG(5);
    uint32_t ch = ((uint32_t)A2 & 0x8000) ? 0 : us_char((uint32_t)A1 & 0xFF, A3);   /* nothing on key release */
    if (!ch || cap < 1 || !buf) { RET(0); return; }
    ST16(buf, (uint16_t)ch);
    if (cap > 1) ST16(buf + 2, 0);
    RET(1);
}
/* ToAscii(vk, scan, key state, WORD* out, flags) */
HLE(ToAscii)
{
    uint32_t ch = ((uint32_t)A2 & 0x8000) ? 0 : us_char((uint32_t)A1 & 0xFF, A3);
    if (!ch || !A4) { RET(0); return; }
    ST16(A4, (uint16_t)ch);
    RET(1);
}
HLE(VkKeyScanW) { RET(A1 >= 'a' && A1 <= 'z' ? A1 - 32 : A1); }

HLE(RegisterRawInputDevices)
{
    /* RAWINPUTDEVICE { u16 usage page, u16 usage, u32 flags, HWND target } */
    for (uint64_t i = 0; i < (uint32_t)A2 && i < 16; i++) {
        uint64_t p = A1 + i * (RT_G32 ? 12 : 16);
        unsigned page = LD16(p), usage = LD16(p + 2), flags = LD32(p + 4);
        host_log("[rawinput] register page %x usage %x flags %x hwnd %llx", page, usage, flags,
                 (unsigned long long)(RT_G32 ? LD32(p + 8) : LD64(p + 8)));
        int on = !(flags & 0x1);    /* RIDEV_REMOVE */
        if (page == 1 && usage == 2) raw_reg_mouse = on;
        if (page == 1 && usage == 6) raw_reg_kbd = on;
    }
    RET(1);
}
/* (hRawInput, command, data, size in/out, header size): RID_INPUT 0x10000003 or RID_HEADER 0x10000005 */
static int rawlog_n;
#define RAWLOG(...) do { if (inputlog() && rawlog_n < 60) { rawlog_n++; host_log(__VA_ARGS__); } } while (0)
HLE(GetRawInputData)
{
    uint64_t data = A3, size_p = A4;
    RAWLOG("[rawinput] GetRawInputData(%llx, %llx, data %llx, size %u)", (unsigned long long)A1, (unsigned long long)A2, (unsigned long long)A3, A4 ? LD32(A4) : 0);
    RawEv* e = raw_find(A1);
    RawEv legacy;
    if (!e) { legacy = (RawEv){ .type = 0, .dx = raw_x, .dy = raw_y }; e = &legacy; }
    int header_only = (uint32_t)A2 == 0x10000005u;
    int sz = header_only ? raw_hdr() : raw_size(e);
    if (!data) { ST32(size_p, (uint32_t)sz); RET(0); return; }
    if (LD32(size_p) < (uint32_t)sz) { ST32(size_p, (uint32_t)sz); RET(0xFFFFFFFFu); return; }
    raw_write(data, e, header_only);
    if (e == &legacy) raw_x = raw_y = 0;
    else if (!header_only) e->taken = 1;
    RET((uint64_t)sz);
}
/* (data, size in/out, header size): the WM_INPUT events still waiting, packed 8-byte aligned; they leave the queue */
HLE(GetRawInputBuffer)
{
    uint64_t data = A1, size_p = A2;
    RAWLOG("[rawinput] GetRawInputBuffer(data %llx, size %u, hdr %u)", (unsigned long long)A1, A2 ? LD32(A2) : 0, (unsigned)A3);
    uint32_t first = raw_seq > RAWN ? raw_seq - RAWN : 0;
    if (!data) {
        uint32_t need = 0;
        for (uint32_t id = first; id < raw_seq; id++)
            if (!raw_ring[id % RAWN].taken) { need = (uint32_t)raw_size(&raw_ring[id % RAWN]); break; }
        ST32(size_p, need);
        RET(0);
        return;
    }
    uint32_t cap = LD32(size_p), off = 0, n = 0;
    for (uint32_t id = first; id < raw_seq; id++) {
        RawEv* e = &raw_ring[id % RAWN];
        if (e->taken) continue;
        uint32_t sz = (uint32_t)raw_size(e);
        if (off + sz > cap) break;
        raw_write(data + off, e, 0);
        e->taken = 1;
        off = (off + sz + 7) & ~7u;
        n++;
        for (int i = 0; i < qn; i++)    /* its WM_INPUT is gone too */
            if (queue[i].msg == WM_INPUT && queue[i].lparam == RAW_HANDLE_BASE + id) { take_msg(i); break; }
    }
    RET(n);
}
/* (devices, count in/out, cbSize): none registered by anyone else; the count is the number written */
HLE(GetRegisteredRawInputDevices) { if (A2) ST32(A2, 0); RET(0); }
/* RAWINPUTDEVICELIST { HANDLE device; DWORD type }: one mouse, one keyboard */
HLE(GetRawInputDeviceList)
{
    uint32_t es = RT_G32 ? 8 : 16;
    RAWLOG("[rawinput] GetRawInputDeviceList(%llx, count %u)", (unsigned long long)A1, A2 ? LD32(A2) : 0);
    if (!A1) { ST32(A2, 2); RET(0); return; }
    if (LD32(A2) < 2) { ST32(A2, 2); RET(0xFFFFFFFFu); return; }
    for (int i = 0; i < 2; i++) {
        uint64_t p = A1 + i * es;
        if (RT_G32) { ST32(p, (uint32_t)(i ? RAW_KBD_DEV : RAW_MOUSE_DEV)); ST32(p + 4, (uint32_t)i); }
        else { ST64(p, i ? RAW_KBD_DEV : RAW_MOUSE_DEV); ST32(p + 8, (uint32_t)i); ST32(p + 12, 0); }
    }
    RET(2);
}
/* (device, command, data, size in/out): RIDI_DEVICENAME 0x20000007 (size in characters), RIDI_DEVICEINFO 0x2000000b */
static void raw_device_info(CPU* c, int wide)
{
    uint64_t dev = A1, data = A3, size_p = A4;
    int kbd = dev == RAW_KBD_DEV;
    RAWLOG("[rawinput] GetRawInputDeviceInfo%c(%llx, %llx, data %llx)", wide ? 'W' : 'A', (unsigned long long)A1, (unsigned long long)A2, (unsigned long long)A3);
    if ((uint32_t)A2 == 0x20000007u) {
        const char* name = kbd ? "\\\\?\\HID#VID_0001&PID_0002#0&0&0#{884b96c3-56ef-11d1-bc8c-00a0c91405dd}"
                               : "\\\\?\\HID#VID_0001&PID_0001#0&0&0#{378de44c-56ef-11d1-bc8c-00a0c91405dd}";
        uint32_t n = (uint32_t)strlen(name) + 1;
        if (!data) { ST32(size_p, n); RET(0); return; }
        if (LD32(size_p) < n) { ST32(size_p, n); RET(0xFFFFFFFFu); return; }
        for (uint32_t i = 0; i < n; i++) { if (wide) ST16(data + 2 * i, (uint8_t)name[i]); else ST8(data + i, (uint8_t)name[i]); }
        RET(n - 1);
        return;
    }
    if ((uint32_t)A2 == 0x2000000bu) {
        uint32_t n = 32;                 /* RID_DEVICE_INFO */
        if (!data) { ST32(size_p, n); RET(0); return; }
        memset(G2H(data), 0, n);
        ST32(data, n);
        ST32(data + 4, kbd ? 1u : 0u);
        if (kbd) { ST32(data + 8, 0x51); ST32(data + 12, 0); ST32(data + 16, 1); ST32(data + 20, 12); ST32(data + 24, 3); ST32(data + 28, 101); }
        else { ST32(data + 8, 1); ST32(data + 12, 5); ST32(data + 16, 60); ST32(data + 20, 1); }
        RET(n);
        return;
    }
    if (data) ST32(size_p, 0);
    RET(0);
}
HLE(GetRawInputDeviceInfoA) { raw_device_info(c, 0); }
HLE(GetRawInputDeviceInfoW) { raw_device_info(c, 1); }

HLE(EnableMouseInPointer)
{
    mouse_in_pointer = (int)(uint32_t)A1 != 0;
    if (inputlog()) host_log("[input] EnableMouseInPointer(%d)", mouse_in_pointer);
    RET(1);
}
HLE(IsMouseInPointerEnabled) { RET((uint64_t)mouse_in_pointer); }
HLE(GetForegroundWindow) { RET(main_hwnd()); }
HLE(GetActiveWindow) { RET(main_hwnd()); }
HLE(GetFocus) { RET(main_hwnd()); }
HLE(SetFocus) { uint64_t old = main_hwnd(); if (A1) focus_hwnd = A1; RET(old); }
HLE(SetActiveWindow) { uint64_t old = main_hwnd(); if (A1) focus_hwnd = A1; RET(old); }
HLE(SetForegroundWindow) { if (A1) focus_hwnd = A1; RET(1); }
HLE(GetDesktopWindow) { RET(0x10010); }
HLE(GetTopWindow) { RET(main_hwnd()); }
HLE(WindowFromPoint) { RET(main_hwnd()); }
HLE(GetCapture) { RET(0); }
HLE(SetCapture) { RET(0); }
STUB(ReleaseCapture, 1)
HLE(IsWindow) { RET(A1 >= HWND_BASE && A1 < HWND_BASE + 0x10ull * 65); }
STUB(IsWindowVisible, 1)
STUB(IsWindowEnabled, 1)
STUB(EnableWindow, 0)
STUB(IsIconic, 0)
STUB(IsZoomed, 0)
HLE(ShowWindow) { Wnd* w = wnd(A1); if (w) w->visible = A2 != 0; if (A2 && A2 != 7 && A2 != 8 && A2 != 4) focus_hwnd = A1; RET(1); }
STUB(UpdateWindow, 1)
STUB(SetWindowTextW, 1)
STUB(SetWindowTextA, 1)
HLE(GetWindowTextW) { if (A3) ST16(A2, 0); RET(0); }
HLE(GetWindowLongW)
{
    Wnd* w = wnd(A1);
    int32_t idx = (int32_t)A2;
    RET(!w ? 0 : idx == -16 ? w->style : idx == -20 ? w->exstyle : idx == -21 ? w->userdata : idx == -4 ? w->proc : 0);
}
HLE(SetWindowLongW)
{
    Wnd* w = wnd(A1);
    int32_t idx = (int32_t)A2;
    uint64_t old = 0;
    if (w) {
        if (idx == -16) { old = w->style; w->style = A3; }
        else if (idx == -20) { old = w->exstyle; w->exstyle = A3; }
        else if (idx == -21) { old = w->userdata; w->userdata = A3; }
        else if (idx == -4) { old = w->proc; w->proc = A3; }
    }
    RET(old);
}
HLE(GetWindowLongPtrW) { hle_GetWindowLongW(c); }
HLE(SetWindowLongPtrW) { hle_SetWindowLongW(c); }
HLE(GetDC) { RET(0x70001); }
STUB(ReleaseDC, 1)
HLE(BeginPaint) { memset(G2H(A2), 0, 72); ST64(A2, 0x70001); RET(0x70001); }
STUB(EndPaint, 1)
STUB(InvalidateRect, 1)
STUB(ValidateRect, 1)
HLE(GetWindowThreadProcessId) { if (A2) ST32(A2, 0x1000); RET(0x1004); }
STUB(SetWindowRgn, 1)
STUB(SetParent, 0)
STUB(GetParent, 0)
STUB(IsChild, 0)
STUB(EnumWindows, 1)
STUB(GetSystemMenu, 0)
STUB(EnableMenuItem, 0)
STUB(DrawStateW, 1)
STUB(SetLayeredWindowAttributes, 1)
HLE(GetWindowInfo)
{
    Wnd* w = wnd(A1);
    memset(G2H(A2 + 4), 0, 56);
    rect(A2 + 4, 0, 0, w ? w->w : screen_w, w ? w->h : screen_h);
    rect(A2 + 20, 0, 0, w ? w->w : screen_w, w ? w->h : screen_h);
    ST32(A2 + 36, w ? (uint32_t)w->style : 0);
    RET(1);
}
HLE(GetWindowPlacement) { Wnd* w = wnd(A1); memset(G2H(A2 + 4), 0, 40); ST32(A2 + 8, 1); rect(A2 + 28, 0, 0, w ? w->w : screen_w, w ? w->h : screen_h); RET(1); }
STUB(SetWindowPlacement, 1)
STUB(RegisterHotKey, 1)
STUB(UnregisterHotKey, 1)
STUB(DisableProcessWindowsGhosting, 0)
STUB(GetProcessWindowStation, 0x80001)
STUB(SendInput, 0)
STUB(GetTouchInputInfo, 0)
STUB(CloseTouchInputHandle, 1)
STUB(RegisterTouchWindow, 1)
STUB(OpenClipboard, 0)
STUB(CloseClipboard, 1)
STUB(EmptyClipboard, 1)
STUB(GetClipboardData, 0)
STUB(SetClipboardData, 0)
STUB(IsClipboardFormatAvailable, 0)
HLE(SetTimer) { RET(A2 ? A2 : 1); }
STUB(KillTimer, 1)
HLE(MessageBoxW) { char t[1024], m[2048]; wstr_to_utf8(A3, t, sizeof t); wstr_to_utf8(A2, m, sizeof m); host_log("[messagebox] %s: %s", t, m); { void rt_ring_dump(void); rt_ring_dump(); } RET(1); }
HLE(MessageBoxA) { host_log("[messagebox] %s: %s", A3 ? GSTR(A3) : "", A2 ? GSTR(A2) : ""); { void rt_ring_dump(void); rt_ring_dump(); } RET(1); }
STUB(DialogBoxParamW, 1)
STUB(EndDialog, 1)
STUB(GetDlgItem, 0)
STUB(SetDlgItemTextW, 1)
HLE(SystemParametersInfoW)
{
    uint32_t action = (uint32_t)A1;
    if (action == 0x30 && A3) { rect(A3, 0, 0, screen_w, screen_h); RET(1); return; }
    if (A3 && action == 0x68) { ST32(A3, 3); RET(1); return; }
    RET(0);
}
STUB(SetProcessDPIAware, 1)
STUB(SetProcessDpiAwareness, 0)
STUB(SetProcessDpiAwarenessContext, 1)
STUB(GetDpiForWindow, 96)
STUB(IsProcessDPIAware, 1)
STUB(GetDoubleClickTime, 500)
STUB(MessageBeep, 1)
STUB(FlashWindowEx, 1)
STUB(TrackMouseEvent, 1)
STUB(BringWindowToTop, 1)
STUB(RedrawWindow, 1)

void user32_post(uint64_t hwnd, uint32_t msg, uint64_t wp, uint64_t lp) { post(hwnd ? hwnd : main_hwnd(), msg, wp, lp); }
