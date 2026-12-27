#include "host.h"

#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

int is_classic(void);

static int modern;
static uint32_t steam_pipe_handle = 1;
static uint32_t steam_user_handle = 1;
static int steam_dbg = -1;
static uint64_t g_steam_str_player, g_steam_str_country, g_steam_str_english, g_steam_str_empty;

static int steam_ready(void) { return is_classic() || modern; }
static int sdbg(void)
{
    if (steam_dbg < 0) steam_dbg = host_query_flag("steamdebug");
    return steam_dbg;
}
static void sdbg_log(const char* fmt, ...)
{
    if (!sdbg()) return;
    va_list ap;
    va_start(ap, fmt);
    char buf[512];
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    host_log("%s", buf);
}
static uint64_t gstr_cached(uint64_t* slot, const char* s)
{
    if (!*slot) {
        size_t n = strlen(s) + 1;
        *slot = g_calloc(n);
        memcpy(G2H(*slot), s, n);
    }
    return *slot;
}
static const char* steam_gstr(uint64_t p, char* out, size_t cap)
{
    if (!p) { out[0] = 0; return out; }
    size_t i = 0;
    for (; i + 1 < cap; i++) {
        uint8_t ch = LD8(p + i);
        out[i] = (char)ch;
        if (!ch) break;
    }
    out[i] = 0;
    return out;
}

/* steam_api: classic accessors get offline Steam. Modern SteamInternal_* games get a synthetic
   offline Steam context (interfaces/handles) so Steamworks.NET can initialize without a real client.
   RestartAppIfNecessary must say no, or the game quits to relaunch itself through Steam. */
HLE(SteamAPI_RestartAppIfNecessary) { RET(0); }
HLE(SteamAPI_Init) { RET(steam_ready()); }
HLE(SteamAPI_InitSafe) { RET(steam_ready()); }
HLE(SteamAPI_InitFlat) { RET(1); }
HLE(SteamAPI_Shutdown) { modern = 0; RET(0); }
HLE(SteamAPI_RunCallbacks) { RET(0); }

/* Steam's manual-dispatch API is available to games that dynamically resolve
   these exports. There is no Steam client in the browser, so there are never
   callbacks or asynchronous call results to dispatch. A false result means
   the output structures are not populated and must not be consumed. */
HLE(SteamAPI_ManualDispatch_Init) { RET(0); }
HLE(SteamAPI_ManualDispatch_RunFrame) { RET(0); }
HLE(SteamAPI_ManualDispatch_GetNextCallback) { RET(0); }
HLE(SteamAPI_ManualDispatch_FreeLastCallback) { RET(0); }
HLE(SteamAPI_ManualDispatch_GetAPICallResult) { RET(0); }
HLE(SteamAPI_RegisterCallback) { RET(0); }
HLE(SteamAPI_UnregisterCallback) { RET(0); }
HLE(SteamAPI_RegisterCallResult) { RET(0); }
HLE(SteamAPI_UnregisterCallResult) { RET(0); }
HLE(SteamAPI_GetHSteamUser) { RET(steam_ready() ? steam_user_handle : 0); }
HLE(SteamAPI_GetHSteamPipe) { RET(steam_ready() ? steam_pipe_handle : 0); }
/* the pre-SteamAPI names the same DLL still exports by ordinal 1-2 */
HLE(GetHSteamUser) { RET(steam_ready() ? steam_user_handle : 0); }
HLE(GetHSteamPipe) { RET(steam_ready() ? steam_pipe_handle : 0); }
HLE(SteamAPI_IsSteamRunning) { RET(steam_ready()); }
/* ---- offline Steam for the classic accessor API (SteamUser(), SteamFriends()... the UE3 era) ----
   Games built on it expect Steam: they create their interfaces only when SteamAPI_Init succeeds, and some code uses
   them unchecked. So for these games Steam starts, with a user who is logged off: every interface exists, and its
   methods answer as an offline Steam would (no friends, no cloud files, no stats, subscribed to the app and its DLC,
   English). Newer games (SteamInternal_* interfaces, UE4 and later) keep running as if Steam were not there.
   The interfaces' layouts differ between SDK versions, so the methods aren't modelled one by one: every slot returns
   0, and on x86 pops what its call site pushed (rt_call_args, from the lifter). The few slots that have held the
   same method in every SDK version answer properly. ?steamdebug=1 logs each method used. */
enum { IF_USER, IF_FRIENDS, IF_UTILS, IF_APPS, IF_USERSTATS, IF_REMOTE, IF_MATCHMAKING, IF_MMSERVERS, IF_NETWORKING,
       IF_SCREENSHOTS, IF_HTTP, IF_UGC, IF_CLIENT, IF_INPUT, IF_CONTROLLER, IF_MUSIC, IF_MUSICREMOTE, IF_HTMLSURFACE,
       IF_INVENTORY, IF_VIDEO, IF_PARENTAL, IF_PARTIES, IF_REMOTEPLAY, IF_NETWORKINGUTILS, IF_NETWORKINGMESSAGES,
       IF_NETWORKINGSOCKETS, IF_GAMESERVER, IF_GAMESERVERSTATS, IF_GAMESERVERNETWORKING, IF_TIMELINE,
       IF_COUNT, NSLOTS = 160 };
static const char* const if_names[IF_COUNT] = { "ISteamUser", "ISteamFriends", "ISteamUtils", "ISteamApps", "ISteamUserStats",
    "ISteamRemoteStorage", "ISteamMatchmaking", "ISteamMatchmakingServers", "ISteamNetworking", "ISteamScreenshots",
    "ISteamHTTP", "ISteamUGC", "ISteamClient", "ISteamInput", "ISteamController", "ISteamMusic", "ISteamMusicRemote",
    "ISteamHTMLSurface", "ISteamInventory", "ISteamVideo", "ISteamParentalSettings", "ISteamParties", "ISteamRemotePlay",
    "ISteamNetworkingUtils", "ISteamNetworkingMessages", "ISteamNetworkingSockets", "ISteamGameServer",
    "ISteamGameServerStats", "ISteamNetworking", "ISteamTimeline" };
static uint64_t objs[IF_COUNT];
static int classic = -1;
/* versions hle_steam.c's slot layout is valid for; the interfaces below have
   had these slots at the same index since before the oldest version here */
static int iface_version_ok(const char* iface, int version)
{
    (void)iface;
    (void)version;
    return version == 0 || version <= 32;
}

static int iface_kind_from_name(const char* name)
{
    if (!name) return -1;
    if (!strncmp(name, "STEAMUSERSTATS_INTERFACE_VERSION", 32) || !strncmp(name, "SteamUserStats", 14)) return IF_USERSTATS;
    if (!strncmp(name, "SteamUser", 9)) return IF_USER;
    if (!strncmp(name, "SteamFriends", 12)) return IF_FRIENDS;
    if (!strncmp(name, "SteamMatchmakingServers", 23)) return IF_MMSERVERS;
    if (!strncmp(name, "SteamMatchmaking", 16)) return IF_MATCHMAKING;
    if (!strncmp(name, "SteamNetworkingUtils", 20)) return IF_NETWORKINGUTILS;
    if (!strncmp(name, "SteamNetworkingMessages", 23)) return IF_NETWORKINGMESSAGES;
    if (!strncmp(name, "SteamNetworkingSockets", 22)) return IF_NETWORKINGSOCKETS;
    if (!strncmp(name, "SteamNetworking", 15)) return IF_NETWORKING;
    if (!strncmp(name, "SteamUtils", 10)) return IF_UTILS;
    if (!strncmp(name, "SteamApps", 9)) return IF_APPS;
    if (!strncmp(name, "SteamRemoteStorage", 18)) return IF_REMOTE;
    if (!strncmp(name, "SteamScreenshots", 16)) return IF_SCREENSHOTS;
    if (!strncmp(name, "SteamHTTP", 9)) return IF_HTTP;
    if (!strncmp(name, "SteamUGC", 8)) return IF_UGC;
    if (!strncmp(name, "SteamInput", 10)) return IF_INPUT;
    if (!strncmp(name, "SteamController", 15)) return IF_CONTROLLER;
    if (!strncmp(name, "SteamMusicRemote", 16)) return IF_MUSICREMOTE;
    if (!strncmp(name, "SteamMusic", 10)) return IF_MUSIC;
    if (!strncmp(name, "SteamHTMLSurface", 16)) return IF_HTMLSURFACE;
    if (!strncmp(name, "SteamInventory", 14)) return IF_INVENTORY;
    if (!strncmp(name, "SteamVideo", 10)) return IF_VIDEO;
    if (!strncmp(name, "SteamParentalSettings", 21)) return IF_PARENTAL;
    if (!strncmp(name, "SteamParties", 12)) return IF_PARTIES;
    if (!strncmp(name, "SteamRemotePlay", 15)) return IF_REMOTEPLAY;
    if (!strncmp(name, "SteamGameServerStats", 20)) return IF_GAMESERVERSTATS;
    if (!strncmp(name, "SteamGameServerNetworking", 25)) return IF_GAMESERVERNETWORKING;
    if (!strncmp(name, "SteamGameServer", 15)) return IF_GAMESERVER;
    if (!strncmp(name, "SteamClient", 11)) return IF_CLIENT;
    if (!strncmp(name, "STEAMTIMELINE_INTERFACE_V", 25) || !strncmp(name, "SteamTimeline", 13)) return IF_TIMELINE;
    return -1;
}

/* the game imports the accessors from steam_api (rather than only the runtime offering them) */
int is_classic(void)
{
    if (classic < 0) {
        classic = 0;
        for (size_t i = 0; i < rt_thunk_count; i++)
            if (strcmp(rt_thunks[i].dll, "hle") && !strcmp(rt_thunks[i].name, "SteamUser")) classic = 1;
        if (classic) host_log("[steam] offline Steam (app %u, logged off)", rt_steam_appid);
    }
    return classic;
}

static uint64_t gstr(const char* s)
{
    uint64_t p = g_calloc(strlen(s) + 1);
    memcpy(G2H(p), s, strlen(s) + 1);
    return p;
}

/* a method's own arguments (after this): x86 thiscall passes them all on the stack, Win64 after rcx */
static uint64_t sarg(CPU* c, int i)
{
    if (RT_G32) return i == 1 ? A1 : i == 2 ? A2 : i == 3 ? A3 : i == 4 ? A4 : ARG(i);
    return i == 1 ? A2 : i == 2 ? A3 : i == 3 ? A4 : ARG(i + 1);
}

static uint64_t slot_call_value(CPU* c, int k, int n)
{
    /* A vtable slot on x86 is thiscall: the interface is in ecx (HLE32_ECX).
       A flat wrapper (k < 0) is stdcall with the interface as its first stack
       argument (A1), on x86 as on x64. */
    uint64_t self = (RT_G32 && k >= 0) ? HLE32_ECX(c) : A1, r = 0;
    int found = -1;
    for (int i = 0; i < IF_COUNT; i++) if (objs[i] == self) found = i;
    if (found < 0) found = k; /* called through a flat wrapper: this is the interface */
    static uint64_t player, country, english;
    if (!player) { player = gstr("Player"); country = gstr("US"); english = gstr("english"); }
    switch (found) {
    case IF_USER:
        if (n == 0) r = 1;                                  /* GetHSteamUser; BLoggedOn (1) stays false */
        if (n == 2) {                                       /* GetSteamID: a CSteamID through a hidden pointer */
            r = sarg(c, 1);
            if (r) ST64(r, 0x0110000100000001ull);
        }
        break;
    case IF_FRIENDS:
        if (n == 0) r = player;                             /* GetPersonaName */
        break;
    case IF_UTILS:
        if (n == 2) r = 1;                                  /* GetConnectedUniverse: public */
        if (n == 3) r = (uint64_t)time(NULL);               /* GetServerRealTime */
        if (n == 4) r = country;                            /* GetIPCountry */
        if (n == 8) r = 255;                                /* GetCurrentBatteryPower: on AC */
        if (n == 9) r = rt_steam_appid;                     /* GetAppID */
        break;
    case IF_APPS:
        if (n == 0 || n == 6 || n == 7) r = 1;              /* BIsSubscribed, BIsSubscribedApp, BIsDlcInstalled */
        if (n == 4 || n == 5) r = english;                  /* GetCurrentGameLanguage, GetAvailableGameLanguages */
        break;
    }
    static int dbg = -1;
    static uint8_t said[IF_COUNT + 1][NSLOTS];
    if (dbg < 0) dbg = host_query_flag("steamdebug");
    if (dbg && !said[found][n]++)
        host_log("[steam] %s slot %d -> %llx (from %llx)", found < IF_COUNT ? if_names[found] : "unknown interface", n,
                 (unsigned long long)r, (unsigned long long)(RT_G32 ? LD32(HLE32_ESP(c)) : LD64(R(4))));
    return r;
}

static void slot_call(CPU* c, int n)
{
    RET(slot_call_value(c, -1, n));
}

static void s0(CPU* c) { slot_call(c, 0); }
static void s1(CPU* c) { slot_call(c, 1); }
static void s2(CPU* c) { slot_call(c, 2); }
static void s3(CPU* c) { slot_call(c, 3); }
static void s4(CPU* c) { slot_call(c, 4); }
static void s5(CPU* c) { slot_call(c, 5); }
static void s6(CPU* c) { slot_call(c, 6); }
static void s7(CPU* c) { slot_call(c, 7); }
static void s8(CPU* c) { slot_call(c, 8); }
static void s9(CPU* c) { slot_call(c, 9); }
static void s10(CPU* c) { slot_call(c, 10); }
static void s11(CPU* c) { slot_call(c, 11); }
static void s12(CPU* c) { slot_call(c, 12); }
static void s13(CPU* c) { slot_call(c, 13); }
static void s14(CPU* c) { slot_call(c, 14); }
static void s15(CPU* c) { slot_call(c, 15); }
static void s16(CPU* c) { slot_call(c, 16); }
static void s17(CPU* c) { slot_call(c, 17); }
static void s18(CPU* c) { slot_call(c, 18); }
static void s19(CPU* c) { slot_call(c, 19); }
static void s20(CPU* c) { slot_call(c, 20); }
static void s21(CPU* c) { slot_call(c, 21); }
static void s22(CPU* c) { slot_call(c, 22); }
static void s23(CPU* c) { slot_call(c, 23); }
static void s24(CPU* c) { slot_call(c, 24); }
static void s25(CPU* c) { slot_call(c, 25); }
static void s26(CPU* c) { slot_call(c, 26); }
static void s27(CPU* c) { slot_call(c, 27); }
static void s28(CPU* c) { slot_call(c, 28); }
static void s29(CPU* c) { slot_call(c, 29); }
static void s30(CPU* c) { slot_call(c, 30); }
static void s31(CPU* c) { slot_call(c, 31); }
static void s32(CPU* c) { slot_call(c, 32); }
static void s33(CPU* c) { slot_call(c, 33); }
static void s34(CPU* c) { slot_call(c, 34); }
static void s35(CPU* c) { slot_call(c, 35); }
static void s36(CPU* c) { slot_call(c, 36); }
static void s37(CPU* c) { slot_call(c, 37); }
static void s38(CPU* c) { slot_call(c, 38); }
static void s39(CPU* c) { slot_call(c, 39); }
static void s40(CPU* c) { slot_call(c, 40); }
static void s41(CPU* c) { slot_call(c, 41); }
static void s42(CPU* c) { slot_call(c, 42); }
static void s43(CPU* c) { slot_call(c, 43); }
static void s44(CPU* c) { slot_call(c, 44); }
static void s45(CPU* c) { slot_call(c, 45); }
static void s46(CPU* c) { slot_call(c, 46); }
static void s47(CPU* c) { slot_call(c, 47); }
static void s48(CPU* c) { slot_call(c, 48); }
static void s49(CPU* c) { slot_call(c, 49); }
static void s50(CPU* c) { slot_call(c, 50); }
static void s51(CPU* c) { slot_call(c, 51); }
static void s52(CPU* c) { slot_call(c, 52); }
static void s53(CPU* c) { slot_call(c, 53); }
static void s54(CPU* c) { slot_call(c, 54); }
static void s55(CPU* c) { slot_call(c, 55); }
static void s56(CPU* c) { slot_call(c, 56); }
static void s57(CPU* c) { slot_call(c, 57); }
static void s58(CPU* c) { slot_call(c, 58); }
static void s59(CPU* c) { slot_call(c, 59); }
static void s60(CPU* c) { slot_call(c, 60); }
static void s61(CPU* c) { slot_call(c, 61); }
static void s62(CPU* c) { slot_call(c, 62); }
static void s63(CPU* c) { slot_call(c, 63); }
static void s64(CPU* c) { slot_call(c, 64); }
static void s65(CPU* c) { slot_call(c, 65); }
static void s66(CPU* c) { slot_call(c, 66); }
static void s67(CPU* c) { slot_call(c, 67); }
static void s68(CPU* c) { slot_call(c, 68); }
static void s69(CPU* c) { slot_call(c, 69); }
static void s70(CPU* c) { slot_call(c, 70); }
static void s71(CPU* c) { slot_call(c, 71); }
static void s72(CPU* c) { slot_call(c, 72); }
static void s73(CPU* c) { slot_call(c, 73); }
static void s74(CPU* c) { slot_call(c, 74); }
static void s75(CPU* c) { slot_call(c, 75); }
static void s76(CPU* c) { slot_call(c, 76); }
static void s77(CPU* c) { slot_call(c, 77); }
static void s78(CPU* c) { slot_call(c, 78); }
static void s79(CPU* c) { slot_call(c, 79); }
static void s80(CPU* c) { slot_call(c, 80); }
static void s81(CPU* c) { slot_call(c, 81); }
static void s82(CPU* c) { slot_call(c, 82); }
static void s83(CPU* c) { slot_call(c, 83); }
static void s84(CPU* c) { slot_call(c, 84); }
static void s85(CPU* c) { slot_call(c, 85); }
static void s86(CPU* c) { slot_call(c, 86); }
static void s87(CPU* c) { slot_call(c, 87); }
static void s88(CPU* c) { slot_call(c, 88); }
static void s89(CPU* c) { slot_call(c, 89); }
static void s90(CPU* c) { slot_call(c, 90); }
static void s91(CPU* c) { slot_call(c, 91); }
static void s92(CPU* c) { slot_call(c, 92); }
static void s93(CPU* c) { slot_call(c, 93); }
static void s94(CPU* c) { slot_call(c, 94); }
static void s95(CPU* c) { slot_call(c, 95); }
static void s96(CPU* c) { slot_call(c, 96); }
static void s97(CPU* c) { slot_call(c, 97); }
static void s98(CPU* c) { slot_call(c, 98); }
static void s99(CPU* c) { slot_call(c, 99); }
static void s100(CPU* c) { slot_call(c, 100); }
static void s101(CPU* c) { slot_call(c, 101); }
static void s102(CPU* c) { slot_call(c, 102); }
static void s103(CPU* c) { slot_call(c, 103); }
static void s104(CPU* c) { slot_call(c, 104); }
static void s105(CPU* c) { slot_call(c, 105); }
static void s106(CPU* c) { slot_call(c, 106); }
static void s107(CPU* c) { slot_call(c, 107); }
static void s108(CPU* c) { slot_call(c, 108); }
static void s109(CPU* c) { slot_call(c, 109); }
static void s110(CPU* c) { slot_call(c, 110); }
static void s111(CPU* c) { slot_call(c, 111); }
static void s112(CPU* c) { slot_call(c, 112); }
static void s113(CPU* c) { slot_call(c, 113); }
static void s114(CPU* c) { slot_call(c, 114); }
static void s115(CPU* c) { slot_call(c, 115); }
static void s116(CPU* c) { slot_call(c, 116); }
static void s117(CPU* c) { slot_call(c, 117); }
static void s118(CPU* c) { slot_call(c, 118); }
static void s119(CPU* c) { slot_call(c, 119); }
static void s120(CPU* c) { slot_call(c, 120); }
static void s121(CPU* c) { slot_call(c, 121); }
static void s122(CPU* c) { slot_call(c, 122); }
static void s123(CPU* c) { slot_call(c, 123); }
static void s124(CPU* c) { slot_call(c, 124); }
static void s125(CPU* c) { slot_call(c, 125); }
static void s126(CPU* c) { slot_call(c, 126); }
static void s127(CPU* c) { slot_call(c, 127); }
static const GuestFn slot_fns[NSLOTS] = { s0, s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11, s12, s13, s14, s15, s16, s17, s18, s19, s20, s21, s22, s23, s24, s25, s26, s27, s28, s29, s30, s31, s32, s33, s34, s35, s36, s37, s38, s39, s40, s41, s42, s43, s44, s45, s46, s47, s48, s49, s50, s51, s52, s53, s54, s55, s56, s57, s58, s59, s60, s61, s62, s63, s64, s65, s66, s67, s68, s69, s70, s71, s72, s73, s74, s75, s76, s77, s78, s79, s80, s81, s82, s83, s84, s85, s86, s87, s88, s89, s90, s91, s92, s93, s94, s95, s96, s97, s98, s99, s100, s101, s102, s103, s104, s105, s106, s107, s108, s109, s110, s111, s112, s113, s114, s115, s116, s117, s118, s119, s120, s121, s122, s123, s124, s125, s126, s127 };

static uint64_t obj_by_kind(int k);
static uint64_t iface(int k)
{
    return obj_by_kind(k);
}

static uint64_t obj_by_kind(int k)
{
    if (k < 0 || k >= IF_COUNT) return 0;
    if (!steam_ready()) return 0;
    if (!objs[k]) {
        uint64_t vt = g_calloc((uint64_t)GP * NSLOTS), o = g_calloc(16);
        for (int i = 0; i < NSLOTS; i++) STP(vt + (uint64_t)GP * i, rt_dyn_thunk_n(slot_fns[i], if_names[k], RT_SITE_ARGS));
        STP(o, vt);
        objs[k] = o;
    }
    return objs[k];
}

static uint64_t steam_iface_ptr(const char* name)
{
    int k = iface_kind_from_name(name);
    if (k < 0) {
        sdbg_log("[steam] unresolved interface: %s", name ? name : "(null)");
        return 0;
    }
    uint64_t o = obj_by_kind(k);
    sdbg_log("[steam] interface %s -> %s %llx", name, if_names[k], (unsigned long long)o);
    return o;
}

HLE(SteamInternal_ContextInit) { RET(ARG(1)); }
HLE(SteamInternal_CreateInterface) {
    char name[128]; steam_gstr(A1, name, sizeof name);
    uint64_t o = steam_iface_ptr(name);
    if (o == 0 && name[0]) host_log("[steam] SteamInternal_CreateInterface missing: %s", name);
    RET(o);
}
HLE(SteamInternal_FindOrCreateUserInterface) {
    char name[128]; steam_gstr(A2, name, sizeof name);
    uint64_t o = steam_iface_ptr(name);
    if (o == 0 && name[0]) host_log("[steam] FindOrCreateUserInterface missing: %s", name);
    RET(o);
}
HLE(SteamInternal_FindOrCreateGameServerInterface) {
    char name[128]; steam_gstr(A2, name, sizeof name);
    uint64_t o = steam_iface_ptr(name);
    if (o == 0 && name[0]) host_log("[steam] FindOrCreateGameServerInterface missing: %s", name);
    RET(o);
}
HLE(SteamInternal_GameServer_Init) { RET(0); }
HLE(SteamGameServer_Shutdown) { RET(0); }
HLE(SteamGameServer_RunCallbacks) { RET(0); }
HLE(SteamGameServer_GetHSteamUser) { RET(0); }
HLE(SteamGameServer_GetHSteamPipe) { RET(0); }
/* SDK 1.58+: ESteamAPIInitResult, 1 = failed (Steam isn't running here), with the reason in a 1024-byte buffer */
static void init_failed(CPU* c, uint64_t msg)
{
    static const char why[] = "Steam is not available in the browser";
    if (msg) memcpy(G2H(msg), why, sizeof why);
    RET(1);
}
HLE(SteamInternal_SteamAPI_Init) {
    if (A2) memset(G2H(A2), 0, 1024);
    modern = 1;
    if (!steam_pipe_handle) steam_pipe_handle = 1;
    if (!steam_user_handle) steam_user_handle = 1;
    sdbg_log("[steam] SteamInternal_SteamAPI_Init -> ok (offline modern)");
    RET(0); /* k_ESteamAPIInitResult_OK */
}
HLE(SteamInternal_GameServer_Init_V2) { init_failed(c, ARG(7)); }

static int looks_like_version_ptr(uint64_t p)
{
    if (!p) return 0;
    uint8_t c0 = LD8(p);
    return c0 == 'S' || c0 == 's'; /* Steam..., STEAM... */
}

static uint64_t steam_client_iface_arg(CPU* c, int arg_index_1based)
{
    (void)arg_index_1based;
    /* Most: (self, hSteamUser, hSteamPipe, ver) => ver=sarg(3). Some: (self, hSteamPipe, ver) => ver=sarg(2). */
    uint64_t ver = 0;
    uint64_t a2 = sarg(c, 2);
    uint64_t a3 = sarg(c, 3);
    if (looks_like_version_ptr(a3)) ver = a3;
    else if (looks_like_version_ptr(a2)) ver = a2;
    else if (looks_like_version_ptr(sarg(c, 1))) ver = sarg(c, 1);
    else ver = a3 ? a3 : a2;
    char name[128]; steam_gstr(ver, name, sizeof name);
    uint64_t o = steam_iface_ptr(name[0] ? name : "SteamClient");
    return o;
}

HLE(SteamAPI_ISteamClient_GetISteamUser) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamFriends) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamUtils) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamMatchmaking) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamMatchmakingServers) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamUserStats) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamApps) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamNetworking) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamRemoteStorage) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamScreenshots) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamHTTP) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamUGC) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamMusic) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamMusicRemote) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamHTMLSurface) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamInventory) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamVideo) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamParentalSettings) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamInput) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamParties) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamRemotePlay) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamGenericInterface) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamAppList) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamController) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamGameServer) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamGameServerStats) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamGameSearch) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamContentServer) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamMasterServerUpdater) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamUnifiedMessages) { RET(steam_client_iface_arg(c, 3)); }
HLE(SteamAPI_ISteamClient_GetISteamTV) { RET(steam_client_iface_arg(c, 3)); }

HLE(SteamAPI_ISteamInput_Init) { sdbg_log("[steam] SteamInput.Init(ex=%llx)", (unsigned long long)A1); RET(1); }
HLE(SteamAPI_ISteamInput_Shutdown) { sdbg_log("[steam] SteamInput.Shutdown"); RET(0); }
HLE(SteamAPI_ISteamInput_RunFrame) { RET(0); }
HLE(SteamAPI_ISteamInput_GetConnectedControllers) { if (A2) memset(G2H(A2), 0, 8 * 16); RET(0); }
HLE(SteamAPI_ISteamInput_GetActionSetHandle) { RET(0); }
HLE(SteamAPI_ISteamInput_GetDigitalActionHandle) { RET(0); }
HLE(SteamAPI_ISteamInput_GetAnalogActionHandle) { RET(0); }
HLE(SteamAPI_ISteamInput_GetDigitalActionData) { if (A3) memset(G2H(A3), 0, 16); RET(0); }
HLE(SteamAPI_ISteamInput_GetAnalogActionData) { if (A3) memset(G2H(A3), 0, 32); RET(0); }
HLE(SteamAPI_ISteamInput_GetCurrentActionSet) { RET(0); }
HLE(SteamAPI_ISteamInput_ActivateActionSet) { RET(0); }
HLE(SteamAPI_ISteamInput_StopAnalogActionMomentum) { RET(0); }

/* The generated file (tools/generate_steam_exports.py) calls these for versioned
   accessors and flat wrappers; hle_steam.c owns the interface objects and the
   method slots, so both stay in one place. */
static uint64_t slot_call_ret(CPU* c, int k, int n);

/* Slot tables for the flat wrappers: method name -> vtable index, for the slots
   hle_steam.c implements. The generated flat wrappers use the same numbers, so
   a game using the export and one using the vtable cannot disagree. */
static const struct { const char* iface; const char* method; int slot; } steam_slots[] = {
    {"ISteamUser", "GetHSteamUser", 0},
    {"ISteamUser", "GetSteamID", 2},
    {"ISteamFriends", "GetPersonaName", 0},
    {"ISteamUtils", "GetConnectedUniverse", 2},
    {"ISteamUtils", "GetServerRealTime", 3},
    {"ISteamUtils", "GetIPCountry", 4},
    {"ISteamUtils", "GetCurrentBatteryPower", 8},
    {"ISteamUtils", "GetAppID", 9},
    {"ISteamApps", "BIsSubscribed", 0},
    {"ISteamApps", "BIsSubscribedApp", 6},
    {"ISteamApps", "BIsDlcInstalled", 7},
    {"ISteamApps", "GetCurrentGameLanguage", 4},
    {"ISteamApps", "GetAvailableGameLanguages", 5},
};

static int steam_method_slot(const char* iface, const char* method, int* slot)
{
    for (size_t i = 0; i < sizeof steam_slots / sizeof *steam_slots; i++)
        if (!strcmp(steam_slots[i].iface, iface) && !strcmp(steam_slots[i].method, method)) {
            *slot = steam_slots[i].slot;
            return 1;
        }
    return 0;
}

/* The vtable of an emulated interface, or 0 when this build does not emulate it.
   The interface's version (from the accessor's name) must match the layout
   hle_steam.c was written for, or the object is refused. */
uint64_t steam_iface(const char* iname, int version)
{
    int k = -1;
    for (int i = 0; i < IF_COUNT; i++)
        if (!strcmp(if_names[i], iname)) k = i;
    if (k < 0) return 0;
    if (version > 0 && !iface_version_ok(iname, version)) return 0;
    return iface(k);
}

/* Flat wrapper for one ISteam... method: dispatch the same slot the interface
   vtable would call, so a game using the flat exports and one using the vtable
   cannot disagree. */
uint64_t steam_iface_method(const char* iface, const char* method, CPU* c)
{
    int n = -1;
    if (!steam_method_slot(iface, method, &n)) return 0;
    /* The generated wrapper passes the real arguments in A1..A4/ARG(n); slot_call
       only reads what its implementation needs, so it ignores extra ones. */
    return slot_call_ret(c, -1, n);
}

/* slot_call returns through RET(); this variant returns the value so a generated
   wrapper can pass it on (x86 guests see it in eax either way). */
static uint64_t slot_call_ret(CPU* c, int k, int n)
{
    uint64_t r = slot_call_value(c, k, n);
    RET(r);
    return r;
}

HLE(SteamUser) { RET(iface(IF_USER)); }
HLE(SteamFriends) { RET(iface(IF_FRIENDS)); }
HLE(SteamUtils) { RET(iface(IF_UTILS)); }
HLE(SteamMatchmaking) { RET(iface(IF_MATCHMAKING)); }
HLE(SteamMatchmakingServers) { RET(iface(IF_MMSERVERS)); }
HLE(SteamUserStats) { RET(iface(IF_USERSTATS)); }
HLE(SteamApps) { RET(iface(IF_APPS)); }
HLE(SteamNetworking) { RET(iface(IF_NETWORKING)); }
HLE(SteamRemoteStorage) { RET(iface(IF_REMOTE)); }
HLE(SteamScreenshots) { RET(iface(IF_SCREENSHOTS)); }
HLE(SteamHTTP) { RET(iface(IF_HTTP)); }
HLE(SteamUGC) { RET(iface(IF_UGC)); }
/* no game server runs */
HLE(SteamGameServer) { RET(0); }
