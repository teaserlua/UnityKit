/* The registry: kept in memory and saved as <save folder>/.registry, so what a game writes there lasts across scene
   loads and page reloads. Unity keeps PlayerPrefs in HKCU\Software\<company>\<product>: with the old write-only stub
   GoreBox forgot every setting it had just made (its warnings came back after each scene load, the name read back empty).
   Keys are paths ("HKCU\Software\F2Games\GoreBox", compared without case); handles are RG_H0 + key index. */
#include "host.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

extern char g_save[1024];

#define RG_H0 0x7E000000u
enum { RG_MAXK = 1024 };
typedef struct { char path[384]; } RgKey;
typedef struct { int key; char name[256]; uint32_t type, len; uint8_t* data; } RgVal;
static RgKey rg_keys[RG_MAXK];
static int rg_nk;
static RgVal* rg_vals;
static int rg_nv, rg_cap;
static int rg_loaded;

static int rg_find(const char* path)
{
    for (int i = 0; i < rg_nk; i++)
        if (!strcasecmp(rg_keys[i].path, path)) return i;
    return -1;
}
static int rg_add(const char* path)
{
    int k = rg_find(path);
    if (k >= 0) return k;
    /* parents first, so a key's subkeys can be listed */
    const char* bs = strrchr(path, '\\');
    if (bs) {
        char parent[384];
        snprintf(parent, sizeof parent, "%.*s", (int)(bs - path), path);
        if (strchr(parent, '\\')) rg_add(parent);
    }
    if (rg_nk >= RG_MAXK) return -1;
    snprintf(rg_keys[rg_nk].path, sizeof rg_keys[0].path, "%s", path);
    return rg_nk++;
}
static int rg_vfind(int k, const char* name)
{
    for (int i = 0; i < rg_nv; i++)
        if (rg_vals[i].key == k && !strcasecmp(rg_vals[i].name, name)) return i;
    return -1;
}
static void rg_vset(int k, const char* name, uint32_t type, const void* data, uint32_t len)
{
    int i = rg_vfind(k, name);
    if (i < 0) {
        if (rg_nv == rg_cap) { rg_cap = rg_cap ? rg_cap * 2 : 64; rg_vals = realloc(rg_vals, sizeof(RgVal) * (size_t)rg_cap); }
        i = rg_nv++;
        rg_vals[i].key = k;
        snprintf(rg_vals[i].name, sizeof rg_vals[i].name, "%s", name);
        rg_vals[i].data = NULL;
    }
    RgVal* v = &rg_vals[i];
    free(v->data);
    v->type = type;
    v->len = len;
    v->data = malloc(len ? len : 1);
    if (len && data) memcpy(v->data, data, len);
    else if (len) memset(v->data, 0, len);
}
static void rg_vdel(int i)
{
    free(rg_vals[i].data);
    memmove(&rg_vals[i], &rg_vals[i + 1], sizeof(RgVal) * (size_t)(rg_nv - i - 1));   /* keeps enumeration order */
    rg_nv--;
}

static void rg_file(char* out, size_t cap) { snprintf(out, cap, "%s/.registry", g_save); }
static void rg_save(void)
{
    if (!g_save[0]) return;
    char p[1100];
    rg_file(p, sizeof p);
    FILE* f = fopen(p, "wb");
    if (!f) return;
    fwrite("UEWREG1\n", 1, 8, f);
    for (int k = 0; k < rg_nk; k++) {
        if (!rg_keys[k].path[0]) continue;   /* deleted */
        uint32_t n = (uint32_t)strlen(rg_keys[k].path), none = 0xFFFFFFFFu;
        int any = 0;
        for (int i = 0; i < rg_nv; i++) {
            const RgVal* v = &rg_vals[i];
            if (v->key != k) continue;
            uint32_t m = (uint32_t)strlen(v->name);
            fwrite(&n, 4, 1, f); fwrite(rg_keys[k].path, 1, n, f);
            fwrite(&m, 4, 1, f); fwrite(v->name, 1, m, f);
            fwrite(&v->type, 4, 1, f); fwrite(&v->len, 4, 1, f); fwrite(v->data, 1, v->len, f);
            any = 1;
        }
        if (!any) { fwrite(&n, 4, 1, f); fwrite(rg_keys[k].path, 1, n, f); fwrite(&none, 4, 1, f); }   /* an empty key */
    }
    fclose(f);
}
static void rg_load(void)
{
    if (rg_loaded) return;
    rg_loaded = 1;
    if (!g_save[0]) return;
    char p[1100];
    rg_file(p, sizeof p);
    FILE* f = fopen(p, "rb");
    if (!f) return;
    char magic[8];
    if (fread(magic, 1, 8, f) == 8 && !memcmp(magic, "UEWREG1\n", 8)) {
        uint32_t n, m, type, len;
        char path[384], name[256];
        while (fread(&n, 4, 1, f) == 1 && n < sizeof path && fread(path, 1, n, f) == n) {
            path[n] = 0;
            int k = rg_add(path);
            if (fread(&m, 4, 1, f) != 1) break;
            if (m == 0xFFFFFFFFu) continue;
            if (m >= sizeof name || fread(name, 1, m, f) != m) break;
            name[m] = 0;
            if (fread(&type, 4, 1, f) != 1 || fread(&len, 4, 1, f) != 1 || len > (64u << 20)) break;
            uint8_t* d = malloc(len ? len : 1);
            if (fread(d, 1, len, f) != len) { free(d); break; }
            if (k >= 0) rg_vset(k, name, type, d, len);
            free(d);
        }
        host_log("[registry] %d keys, %d values from %s", rg_nk, rg_nv, p);
    }
    fclose(f);
}

/* the key a handle names: one of the predefined roots (sign-extended on x64, so only the low 32 bits count) or ours */
static int rg_base(uint64_t h, char* out, size_t cap)
{
    rg_load();
    switch ((uint32_t)h) {
    case 0x80000000u: snprintf(out, cap, "HKCR"); return 1;
    case 0x80000001u: snprintf(out, cap, "HKCU"); return 1;
    case 0x80000002u: snprintf(out, cap, "HKLM"); return 1;
    case 0x80000003u: snprintf(out, cap, "HKU"); return 1;
    case 0x80000005u: snprintf(out, cap, "HKCC"); return 1;
    }
    uint32_t i = (uint32_t)h - RG_H0;
    if (i < (uint32_t)rg_nk) { snprintf(out, cap, "%s", rg_keys[i].path); return 1; }
    return 0;
}
static void rg_str(uint64_t s, int wide, char* out, size_t cap)
{
    out[0] = 0;
    if (!s) return;
    if (wide) wstr_to_utf8(s, out, cap);
    else snprintf(out, cap, "%s", (const char*)G2H(s));
}
static int rg_path(uint64_t h, uint64_t sub, int wide, char* out, size_t cap)
{
    if (!rg_base(h, out, cap)) return 0;
    char s[384];
    rg_str(sub, wide, s, sizeof s);
    char* p = s;
    while (*p == '\\') p++;
    size_t n = strlen(p);
    while (n && p[n - 1] == '\\') p[--n] = 0;
    if (*p) { size_t l = strlen(out); snprintf(out + l, cap - l, "\\%s", p); }
    return 1;
}
/* the key behind a handle, made if it's one of the roots */
static int rg_key(uint64_t h)
{
    char path[384];
    if (!rg_path(h, 0, 1, path, sizeof path)) return -1;
    return rg_add(path);
}

static void rg_open(CPU* c, int wide, int create, uint64_t out, uint64_t disp)
{
    char path[384];
    if (!rg_path(A1, A2, wide, path, sizeof path)) { if (out) STP(out, 0); RET(6); return; }
    int k = rg_find(path);
    if (disp) ST32(disp, k < 0 ? 1 : 2);   /* REG_CREATED_NEW_KEY / REG_OPENED_EXISTING_KEY */
    if (k < 0) {
        /* the roots always exist; anything else only once written */
        if (!create && strchr(path, '\\')) { if (out) STP(out, 0); RET(2); return; }
        k = rg_add(path);
        if (k < 0) { if (out) STP(out, 0); RET(14); return; }
        if (create) rg_save();
    }
    if (out) STP(out, RG_H0 + (uint32_t)k);
    RET(0);
}
HLE(RegOpenKeyExW) { rg_open(c, 1, 0, ARG(5), 0); }
HLE(RegOpenKeyExA) { rg_open(c, 0, 0, ARG(5), 0); }
HLE(RegOpenKeyW) { rg_open(c, 1, 0, A3, 0); }
HLE(RegOpenKeyA) { rg_open(c, 0, 0, A3, 0); }
HLE(RegCreateKeyExW) { rg_open(c, 1, 1, ARG(8), ARG(9)); }
HLE(RegCreateKeyExA) { rg_open(c, 0, 1, ARG(8), ARG(9)); }
HLE(RegCreateKeyW) { rg_open(c, 1, 1, A3, 0); }
HLE(RegCreateKeyA) { rg_open(c, 0, 1, A3, 0); }
HLE(RegCloseKey) { RET(0); }
HLE(RegFlushKey) { RET(0); }

/* copy a value out the way RegQueryValueEx does: size only when there's no buffer, ERROR_MORE_DATA when it's short */
static uint32_t rg_out(const RgVal* v, uint64_t type, uint64_t data, uint64_t cb)
{
    if (type) ST32(type, v->type);
    if (!cb) return data ? 87 : 0;
    uint32_t have = LD32(cb);
    ST32(cb, v->len);
    if (!data) return 0;
    if (have < v->len) return 234;
    if (v->len) memcpy(G2H(data), v->data, v->len);
    return 0;
}
static void rg_query(CPU* c, int wide)
{
    int k = rg_key(A1);
    char name[256];
    rg_str(A2, wide, name, sizeof name);
    int i = k < 0 ? -1 : rg_vfind(k, name);
    if (i < 0) { RET(2); return; }
    RET(rg_out(&rg_vals[i], A4, ARG(5), ARG(6)));
}
HLE(RegQueryValueExW) { rg_query(c, 1); }
HLE(RegQueryValueExA) { rg_query(c, 0); }

static void rg_set(CPU* c, int wide)
{
    int k = rg_key(A1);
    if (k < 0) { RET(6); return; }
    char name[256];
    rg_str(A2, wide, name, sizeof name);
    uint32_t len = (uint32_t)ARG(6);
    rg_vset(k, name, (uint32_t)A4, ARG(5) ? G2H(ARG(5)) : NULL, len);
    rg_save();
    RET(0);
}
HLE(RegSetValueExW) { rg_set(c, 1); }
HLE(RegSetValueExA) { rg_set(c, 0); }
HLE(RegSetKeyValueW)
{
    /* (key, subkey, value name, type, data, size) */
    char path[384];
    if (!rg_path(A1, A2, 1, path, sizeof path)) { RET(6); return; }
    int k = rg_add(path);
    if (k < 0) { RET(14); return; }
    char name[256];
    rg_str(A3, 1, name, sizeof name);
    rg_vset(k, name, (uint32_t)A4, ARG(5) ? G2H(ARG(5)) : NULL, (uint32_t)ARG(6));
    rg_save();
    RET(0);
}

HLE(RegGetValueW)
{
    /* (key, subkey, value name, flags, type, data, size) */
    char path[384], name[256];
    if (!rg_path(A1, A2, 1, path, sizeof path)) { RET(6); return; }
    int k = rg_find(path);
    rg_str(A3, 1, name, sizeof name);
    int i = k < 0 ? -1 : rg_vfind(k, name);
    if (i < 0) { RET(2); return; }
    RET(rg_out(&rg_vals[i], ARG(5), ARG(6), ARG(7)));
}

static void rg_delval(CPU* c, int wide)
{
    int k = rg_key(A1);
    char name[256];
    rg_str(A2, wide, name, sizeof name);
    int i = k < 0 ? -1 : rg_vfind(k, name);
    if (i < 0) { RET(2); return; }
    rg_vdel(i);
    rg_save();
    RET(0);
}
HLE(RegDeleteValueW) { rg_delval(c, 1); }
HLE(RegDeleteValueA) { rg_delval(c, 0); }

/* drop a key's values and those of every key under it (the key slots stay, so handles keep their meaning) */
static void rg_deltree(const char* path, int self)
{
    size_t n = strlen(path);
    for (int k = 0; k < rg_nk; k++) {
        const char* p = rg_keys[k].path;
        int under = !strncasecmp(p, path, n) && (p[n] == '\\' || (self && !p[n]));
        if (!under) continue;
        for (int i = rg_nv - 1; i >= 0; i--) if (rg_vals[i].key == k) rg_vdel(i);
        rg_keys[k].path[0] = 0;   /* no longer found or listed */
    }
}
static void rg_delkey(CPU* c, int wide, int self)
{
    char path[384];
    if (!rg_path(A1, A2, wide, path, sizeof path) || !strchr(path, '\\')) { RET(self ? 2 : 0); return; }
    if (self && rg_find(path) < 0) { RET(2); return; }
    rg_deltree(path, self);
    rg_save();
    RET(0);
}
HLE(RegDeleteKeyW) { rg_delkey(c, 1, 1); }
HLE(RegDeleteKeyExW) { rg_delkey(c, 1, 1); }
HLE(RegDeleteKeyExA) { rg_delkey(c, 0, 1); }
HLE(RegDeleteTreeW) { rg_delkey(c, 1, 0); if (A2) rg_delkey(c, 1, 1); }

/* the i-th direct subkey of key k */
static int rg_child(int k, uint32_t idx)
{
    const char* base = rg_keys[k].path;
    size_t n = strlen(base);
    for (int j = 0; j < rg_nk; j++) {
        const char* p = rg_keys[j].path;
        if (!p[0] || strncasecmp(p, base, n) || p[n] != '\\' || strchr(p + n + 1, '\\')) continue;
        if (!idx--) return j;
    }
    return -1;
}
HLE(RegEnumKeyExW)
{
    /* (key, index, name, name chars in/out, reserved, class, class chars, last write) */
    int k = rg_key(A1);
    int j = k < 0 ? -1 : rg_child(k, (uint32_t)A2);
    if (j < 0) { RET(259); return; }
    const char* leaf = strrchr(rg_keys[j].path, '\\') + 1;
    uint32_t cap = A4 ? LD32(A4) : 0, need = (uint32_t)strlen(leaf);
    if (cap <= need) { RET(234); return; }
    ST32(A4, (uint32_t)utf8_to_wstr(leaf, A3, cap));
    if (ARG(7)) ST32(ARG(7), 0);
    if (ARG(8)) ST64(ARG(8), host_time_100ns());
    RET(0);
}
HLE(RegEnumKeyExA) { RET(259); }
HLE(RegEnumValueW)
{
    /* (key, index, name, name chars in/out, reserved, type, data, data size in/out) */
    int k = rg_key(A1);
    uint32_t idx = (uint32_t)A2;
    const RgVal* v = NULL;
    for (int i = 0; k >= 0 && i < rg_nv && !v; i++)
        if (rg_vals[i].key == k && !idx--) v = &rg_vals[i];
    if (!v) { RET(259); return; }
    uint32_t cap = A4 ? LD32(A4) : 0;
    if (cap <= strlen(v->name)) { RET(234); return; }
    ST32(A4, (uint32_t)utf8_to_wstr(v->name, A3, cap));
    RET(rg_out(v, ARG(6), ARG(7), ARG(8)));
}

HLE(RegQueryInfoKeyW)
{
    /* (key, class, class chars, reserved, subkeys, max subkey len, max class len, values, max value name, max value data,
       security, last write) */
    int k = rg_key(A1);
    uint32_t nsub = 0, maxsub = 0, nval = 0, maxname = 0, maxdata = 0;
    if (k >= 0) {
        for (int j; (j = rg_child(k, nsub)) >= 0; nsub++) {
            uint32_t l = (uint32_t)strlen(strrchr(rg_keys[j].path, '\\') + 1);
            if (l > maxsub) maxsub = l;
        }
        for (int i = 0; i < rg_nv; i++) {
            if (rg_vals[i].key != k) continue;
            nval++;
            uint32_t l = (uint32_t)strlen(rg_vals[i].name);
            if (l > maxname) maxname = l;
            if (rg_vals[i].len > maxdata) maxdata = rg_vals[i].len;
        }
    }
    if (A3) ST32(A3, 0);
    uint64_t outs[] = { ARG(5), ARG(6), ARG(7), ARG(8), ARG(9), ARG(10), ARG(11) };
    uint32_t vals[] = { nsub, maxsub, 0, nval, maxname, maxdata, 0 };
    for (int i = 0; i < 7; i++) if (outs[i]) ST32(outs[i], vals[i]);
    if (ARG(12)) ST64(ARG(12), host_time_100ns());
    RET(0);
}
HLE(RegQueryInfoKeyA) { hle_RegQueryInfoKeyW(c); }
