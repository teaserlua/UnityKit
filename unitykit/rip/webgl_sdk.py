"""WebGL SDK neutralizer + event-stub repair (learned on BitLife).

sdk_strip:  mobile SDK wrapper classes (ads, analytics, attribution, consent, IAP, native bridges) get
            safe bodies. In an IL2CPP rip the SDK DLLs in Assets/Plugins are signature-only shells, so any
            call into them throws in the browser *and* in the editor; the game's own managers are the only
            callers, so their methods become no-ops / safe defaults, and selected methods get explicit WebGL
            behaviour (rewarded ads complete instantly through WebGLPlatform.CompleteRewarded).
event_fix:  AssetRipper/Cpp2IL `event X { [CompilerGenerated] add { throw ...; } remove { ... } }` ->
            field-like `event X;` (subscribing used to throw).
"""
import re
from pathlib import Path

from . import csharp
from .context import read_text

MARK = "// WebGL: SDK call removed (no native SDK in the browser)"

# file (relative to Assets/Scripts/Assembly-CSharp) -> {"all": stub every method, "keep": names to leave,
#                                                       "body": {name or name/argc: replacement body}}
REWARD = "WebGLPlatform.CompleteRewarded(postPlayScenario, postPlayLog, callback);"
HTTP_FAIL = ("return System.Threading.Tasks.Task.FromResult(new System.Net.Http.HttpResponseMessage("
             "System.Net.HttpStatusCode.ServiceUnavailable));   // offline in the browser")
STR_NULL = "return System.Threading.Tasks.Task.FromResult<string>(null);"
SPEC = {
    "CandyBusiness/BusinessManager.cs": {"all": False, "body": {
        "StartSDK": "", "LogEvent": "", "StopSDKs": "", "ToggleBannerVisibility": "",
        "AreInAppPurchasesReady": "return false;", "ShowInterstitial": "", "ShowRewardedAD": REWARD}},
    "UIAdManager.cs": {"all": False, "body": {
        "IsRewardedVideoAvailable": "return true;",
        "StartRewardedVideo/1": "if (context == null) { return; }\nthis.RewardedCurrentContext = context;\n"
                                "WebGLPlatform.CompleteRewarded(context.PostPlayScenario, context.PostPlayLog, context.OnSuccess);",
        "StartRewardedVideo/4": "this.RewardedVideoOrigin = origin;\n" + REWARD,
        "RewardedVideoClosedPrematurely": "", "RewardedVideoWatched": "",
        "IsInterstitialAvailable": "return false;", "StartNewLifeAdIfApplicable": "",
        "CheckForPeriodicPostScenarioAd": "", "StartInterstitial": "", "InterstitialWatched": "",
        "StartBanner": "", "StopBanner": "", "TempHideBanner": "", "TempShowBanner": ""}},
    "CandyBusiness/Managers/OfflineAdManager.cs": {"all": True, "keep": ["Awake", "OnEnable", "OnDisable"], "body": {
        "ShowRewarded": REWARD, "ShowInterstitial": ""}},
    "CandyBusiness/Managers/IronSourceManager.cs": {"all": True, "body": {
        "RewardedAdAvailable": "return true;", "InterstitialAdAvailable": "return false;",
        "StartRewardedAd": "callback?.Invoke();"}},
    "CandyBusiness/Managers/FirebaseManager.cs": {"all": True},
    "CandyBusiness/Managers/GameAnalyticsManager.cs": {"all": True},
    "AppsFlyerManager.cs": {"all": True},
    "AppsFlyerMilestoneLogger.cs": {"all": True},
    "AppsFlyerDeferredEventCache.cs": {"all": True},
    "UIAnalyticsManager.cs": {"all": True},
    "EmbraceManager.cs": {"all": True},
    "IronSourceAdQuality.cs": {"all": True},
    "LevelPlaySample.cs": {"all": True},
    "GAAdMobIntegration.cs": {"all": True},
    "CandyBusiness/NativeAds/GoogleImmersiveNativeAdsLoader.cs": {"all": True},
    "CandyBusiness/NativeAds/GoogleImmersiveNativeAdsRuntime.cs": {"all": True},
    "AndroidTTS.cs": {"all": True},
    "AndroidNotificationAdapter.cs": {"all": True},
    # store: no purchases in the browser; ownership stays whatever the save says (nothing is unlocked)
    "IAPManager.cs": {"all": True, "keep": ["Awake"]},
    "GameManager.cs": {"all": False, "body": {
        "InitializeDidomi": "this.DidomiReady = true;   // WebGL: no consent SDK; GDPR choice stays in GameVars",
        "DidomiError": "",
        "DelayedAppTrackingPrompt": "yield break;"}},
    # online backend (AWS / HttpClient - no sockets in the browser): fail fast, callbacks still fire
    "Backend/Aws/AwsApi.cs": {"all": False, "body": {
        "SetAwsKeys": "", "SetAwsLogin": "", "SetTelemetryActive": "", "TrackErrorEvent": "",
        "GetAllPurchases": "callback?.Invoke(new System.Collections.Generic.List<TransactionItemModel>());",
        "PutAllPurchases": "callback?.Invoke(false);", "PutPurchase": "callback?.Invoke(false);",
        "GetFileRequest": HTTP_FAIL, "PutFileRequest": HTTP_FAIL, "PutUserEmail": HTTP_FAIL, "PostUserSlots": HTTP_FAIL,
        "PutAccountDelete": "return System.Threading.Tasks.Task.FromResult(false);",
        "GetAppleToken": STR_NULL, "GetDeviceIdToken": STR_NULL, "GetAppleRefreshToken": STR_NULL,
        "GetGoogleToken": STR_NULL, "GetGoogleRefreshToken": STR_NULL,
        "GetSeasonData": "result?.Invoke((null, false));", "GetNarrativeContent": "result?.Invoke((null, false));",
        "CompleteCommunityGoal": "result?.Invoke(false);", "SaveSeasonPlayerData": "result?.Invoke(false);",
        "PurchaseSeasonProduct": "result?.Invoke(null);"}},
    "Backend/OnlineSaveMono.cs": {"all": False, "body": {
        "EnableAws": "", "EnableDownloadLives": "",
        "RestoreSlot": "result?.Invoke(false, null);", "RestoreData": "result?.Invoke(default, null, null);"}},
    "Backend/AccountServerController.cs": {"all": False, "body": {
        "InitLive": "", "IsActive": "return false;", "AppleLogin": "", "GoogleLogin": "", "GuestLogin": "",
        "IsRemoteSlot": "return false;", "IsRemoteSlotData": "return false;", "IsRemoteSlotAvailable": "return false;",
        "LoadRemoteLife": "", "SaveReceipt": "",
        "RestorePurchasesAndConsume": "callback?.Invoke(0);",
        "RestorePurchases": "callback?.Invoke(new System.Collections.Generic.List<TransactionItemModel>());",
        "SaveAllPurchases": "callback?.Invoke(new System.Collections.Generic.List<Product>());"}},
}
FOLDERS_ALL = ["GameAnalyticsSDK"]      # SDK source folders: stub every method

_RET = re.compile(r"([\w.<>\[\],? ]+?)\s+(\w+)\s*(?:<[^()]*>)?\s*\($")


def _ret_type(header):
    h = header.split("(")[0].strip()
    h = re.sub(r"\b(public|private|protected|internal|static|virtual|override|sealed|async|extern|unsafe|new|abstract)\s+", "", h)
    m = re.match(r"^(.+?)\s+(\w+)(?:<[^()]*>)?$", h)
    return (m.group(1).strip(), m.group(2)) if m else (None, h.split()[-1] if h.split() else "")


def _out_params(header):
    m = re.search(r"\((.*)\)", header, re.S)
    if not m:
        return []
    outs = []
    for p in _split(m.group(1)):
        pm = re.match(r"^\s*out\s+[\w.<>\[\],? ]+\s+(\w+)", p)
        if pm:
            outs.append(pm.group(1))
    return outs


def _split(s):
    parts, d, cur = [], 0, ""
    for ch in s:
        d += ch in "<([{"
        d -= ch in ">)]}"
        if ch == "," and d == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


def default_body(header):
    header = re.sub(r"^\s*(?:\[(?:[^\[\]]|\[[^\]]*\])*\]\s*)+", "", header)   # [AsyncStateMachine(...)] etc.
    mx = re.match(r"^\s*(?:(?:public|private|protected|internal|static|override|virtual|sealed|async)\s+)*"
                  r"([\w.<>\[\], ]+?)\s+[\w.<>]+\.(\w+)\s*\(", header)
    if mx:                                   # explicit interface member: bool IEnumerator.MoveNext()
        rt, name = mx.group(1).strip(), mx.group(2)
    else:
        rt, name = _ret_type(header)
    pre = "".join("%s = default;\n" % o for o in _out_params(header))
    if rt is None or rt == "void":
        return pre
    if rt in ("IEnumerator", "System.Collections.IEnumerator") or rt.startswith("IEnumerable"):
        return pre + "yield break;"
    if rt in ("Task", "System.Threading.Tasks.Task"):
        return pre + "return System.Threading.Tasks.Task.CompletedTask;"
    tm = re.match(r"^(?:System\.Threading\.Tasks\.)?Task<(.+)>$", rt)
    if tm:
        return pre + "return System.Threading.Tasks.Task.FromResult<%s>(default);" % tm.group(1)
    if rt == "bool":
        return pre + "return false;"
    if rt == "string":
        return pre + 'return "";'
    if re.match(r"^(System\.Collections\.Generic\.)?(List|Dictionary|HashSet)<.+>$", rt):
        return pre + "return new %s();" % rt
    if rt.endswith("[]"):
        return pre + "return System.Array.Empty<%s>();" % rt[:-2]
    return pre + "return default;"


def _key_names(key):
    """'androidtts::static Speak/1' -> ('Speak', 'Speak/1')"""
    rest = key.rpartition("::")[2].replace("static ", "")
    name = rest.split("/")[0]
    return name, rest


def strip_text(t, spec):
    mb = csharp.method_bodies(t, qualified=True)
    edits = []
    cls_names = {k.rpartition("::")[0].split(".")[-1].lower() for k in mb}
    for key, (o, cl, h) in mb.items():
        if "(" not in h:
            continue                  # property accessors stay
        name, name_n = _key_names(key)
        body = spec.get("body", {})
        if name_n in body or name in body:
            new = body.get(name_n, body.get(name))
        elif spec.get("all") and name not in spec.get("keep", []) and name.lower() not in cls_names \
                and not h.lstrip().startswith(("operator", "implicit", "explicit")) and " operator " not in h:
            new = default_body(h)
        else:
            continue
        if re.search(r"\bout\s", h) and not re.search(r"\b\w+\s*=", new or ""):
            new = "".join("%s = default;\n" % op for op in _out_params(h)) + (new or "")
        ls = t.rfind("\n", 0, o) + 1
        ind = re.match(r"[ \t]*", t[ls:]).group(0) + "\t"
        lines = [MARK] + [x for x in (new or "").split("\n") if x.strip()]
        edits.append((o, cl, "\n" + "\n".join(ind + x for x in lines) + "\n" + ind[:-1]))
    for o, cl, new in sorted(edits, reverse=True):
        t = t[:o + 1] + new + t[cl:]
    return t, len(edits)


_EVENT = re.compile(r"^([ \t]*)((?:(?:public|private|protected|internal|static|virtual|override|sealed|new)\s+)*)event\s+"
                    r"([\w.<>\[\],? ]+?)\s+(\w+)\s*\r?\n\s*\{", re.M)


def fix_events_text(t):
    out, last, n = [], 0, 0
    for m in _EVENT.finditer(t):
        o = t.index("{", m.end() - 1)
        c = csharp.match_brace(t, o) if hasattr(csharp, "match_brace") else _match(t, o)
        if c < 0:
            continue
        inner = t[o + 1:c]
        if "[CompilerGenerated]" not in inner or not re.search(r"\badd\b", inner):
            continue
        out.append(t[last:m.start()])
        ty, name, ind = m.group(3).strip(), m.group(4), m.group(1)
        backing = next((b for b in ("m_" + name, "_" + name[0].lower() + name[1:], "<" + name + ">k__BackingField")
                        if re.search(r"\b" + re.escape(ty) + r"\s+" + re.escape(b) + r"\s*;", t)), None)
        if backing:
            # keep the game's own backing field: the recovered code raises the event through it
            out.append("%s%sevent %s %s\n%s{\n%s\tadd { %s = (%s)System.Delegate.Combine(%s, value); }\n"
                       "%s\tremove { %s = (%s)System.Delegate.Remove(%s, value); }\n%s}"
                       % (ind, m.group(2), ty, name, ind, ind, backing, ty, backing, ind, backing, ty, backing, ind))
        else:
            out.append("%s%sevent %s %s;" % (ind, m.group(2), ty, name))
        last = c + 1
        n += 1
    out.append(t[last:])
    return "".join(out), n


def _match(t, o):
    d = 0
    for i in range(o, len(t)):
        if t[i] == "{":
            d += 1
        elif t[i] == "}":
            d -= 1
            if d == 0:
                return i
    return -1


def sdk_targets(scripts_root):
    root = Path(scripts_root)
    out = []
    for rel, spec in SPEC.items():
        p = root / rel
        if p.exists():
            out.append((p, spec))
    for folder in FOLDERS_ALL:
        for p in sorted((root / folder).rglob("*.cs")):
            out.append((p, {"all": True}))
    return out


def sdk_strip(ctx):
    ctx.require_project()
    root = ctx.assets / "Scripts" / "Assembly-CSharp"
    helper = root / "WebGL" / "WebGLPlatform.cs"
    if not helper.exists() and not ctx.dry_run:
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text(WEBGL_PLATFORM_CS, encoding="utf-8")
        ctx.ok(f"added {ctx.rel(helper)}")
    nf = nm = 0
    for p, spec in sdk_targets(root):
        t, _ = read_text(p)
        new, n = strip_text(t, spec)
        if n:
            nf += 1
            nm += n
            if not ctx.dry_run:
                ctx.write_text(p, new, "webgl_sdk")
    ctx.ok(f"SDK wrappers neutralized: {nm} method(s) in {nf} file(s)")


def event_fix(ctx):
    ctx.require_project()
    nf = ne = 0
    for p in sorted((ctx.assets / "Scripts").rglob("*.cs")):
        t, _ = read_text(p)
        if "event" not in t:
            continue
        new, n = fix_events_text(t)
        if n:
            nf += 1
            ne += n
            if not ctx.dry_run:
                ctx.write_text(p, new, "webgl_events")
    ctx.ok(f"stub events made field-like: {ne} in {nf} file(s)")


WEBGL_PLATFORM_CS = r'''using System;
using UnityEngine;

/// <summary>
/// Browser replacements for mobile-only services (added by RipKit's WebGL SDK strip).
/// Rewarded ads complete instantly with the same payout the game's own offline-ad path uses
/// (OfflineAdManager.OnAdComplete): post-ad scenario, life-log line, reward timestamp, then the callback.
/// </summary>
public static class WebGLPlatform
{
    public static void CompleteRewarded(Scenario postPlayScenario, string postPlayLog, Action callback)
    {
        try
        {
            GameManager.Inst.GameVars.DateOfLastRewardedVideo = TimeFormatter.SetDateString(DateTime.Now);
        }
        catch (Exception e)
        {
            Debug.LogWarning("[WebGL] rewarded timestamp: " + e.Message);
        }
        try
        {
            if (postPlayScenario != null)
            {
                GameManager.Inst.UIManager.ShowScenario(postPlayScenario);
            }
        }
        catch (Exception e)
        {
            Debug.LogException(e);
        }
        try
        {
            if (!string.IsNullOrEmpty(postPlayLog))
            {
                GameManager.Inst.Life.LifeLog.Log(postPlayLog);
            }
        }
        catch (Exception e)
        {
            Debug.LogException(e);
        }
        try
        {
            callback?.Invoke();
        }
        catch (Exception e)
        {
            Debug.LogException(e);
        }
    }
}
'''
