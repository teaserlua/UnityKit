// RipKit: editor-only fix for a player-build FMODUnity.dll.
// Its Settings.OnEnable fills the platform list with Resources.LoadAll during the editor's domain reload,
// which can come back empty; a 'hasLoaded' flag then stops it from retrying, DefaultPlatform stays null and
// RuntimeManager.Initialize throws a NullReferenceException. This re-runs that load before the first scene.
#if UNITY_EDITOR
using System;
using System.Collections;
using System.Reflection;
using UnityEngine;

public static class RipKitFmodEditorFix
{
	private const BindingFlags F = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;

	[RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.SubsystemRegistration)]
	private static void Fix()
	{
		Type st = Type.GetType("FMODUnity.Settings, FMODUnity");
		Type pt = Type.GetType("FMODUnity.Platform, FMODUnity");
		if (st == null || pt == null) return;
		object s = st.GetProperty("Instance", BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic).GetValue(null, null);
		if (s == null) { Debug.LogWarning("[RipKit] FMOD: no FMODStudioSettings in Resources"); return; }
		FieldInfo def = st.GetField("DefaultPlatform", F);
		if (def.GetValue(s) as UnityEngine.Object != null) { Debug.Log("[RipKit] FMOD: default platform already set"); return; }

		UnityEngine.Object[] all = Resources.LoadAll("FMODStudioSettings");
		int plats = 0;
		foreach (UnityEngine.Object o in all) if (pt.IsInstanceOfType(o)) plats++;
		Debug.Log("[RipKit] FMOD: Resources.LoadAll(FMODStudioSettings) = " + all.Length + " object(s), " + plats + " platform(s)");
		if (plats == 0)
		{
			// editor asset database sees sub-assets even when the Resources lookup doesn't
			string path = UnityEditor.AssetDatabase.GetAssetPath((UnityEngine.Object)s);
			all = UnityEditor.AssetDatabase.LoadAllAssetsAtPath(path);
			foreach (UnityEngine.Object o in all) if (pt.IsInstanceOfType(o)) plats++;
			Debug.Log("[RipKit] FMOD: AssetDatabase.LoadAllAssetsAtPath(" + path + ") = " + all.Length + " object(s), " + plats + " platform(s)");
		}
		if (plats == 0)
		{
			// last resort: build FMOD's two editor platforms in memory (defaults, nothing is saved)
			System.Collections.Generic.List<UnityEngine.Object> made = new System.Collections.Generic.List<UnityEngine.Object>();
			foreach (string tn in new[] { "FMODUnity.PlatformDefault", "FMODUnity.PlatformPlayInEditor" })
			{
				Type t = Type.GetType(tn + ", FMODUnity");
				if (t == null) continue;
				ScriptableObject so = ScriptableObject.CreateInstance(t);
				so.hideFlags = HideFlags.DontSave;
				FieldInfo id = pt.GetField("identifier", F) ?? t.GetField("identifier", F);
				id?.SetValue(so, tn.EndsWith("PlatformDefault") ? "default" : "playInEditor");
				if (!tn.EndsWith("PlatformDefault")) (pt.GetField("parentIdentifier", F) ?? t.GetField("parentIdentifier", F))?.SetValue(so, "default");
				try { pt.GetMethod("EnsurePropertiesAreValid", F)?.Invoke(so, null); } catch (Exception e) { Debug.LogWarning("[RipKit] FMOD: " + e.InnerException?.Message); }
				made.Add(so);
			}
			all = made.ToArray();
			plats = all.Length;
			Debug.Log("[RipKit] FMOD: created " + plats + " in-memory platform(s)");
		}

		try
		{
			st.GetField("hasLoaded", F)?.SetValue(s, false);
			st.GetMethod("OnEnable", F)?.Invoke(s, null);
		}
		catch (Exception e) { Debug.LogWarning("[RipKit] FMOD: OnEnable retry failed: " + e.InnerException?.Message); }

		if (plats > 0)
		{
			IList list = (IList)st.GetField("Platforms", F).GetValue(s);
			(st.GetField("PlatformForRuntimePlatform", F)?.GetValue(s) as IDictionary)?.Clear();
			list.Clear();
			foreach (UnityEngine.Object o in all)
			{
				if (!pt.IsInstanceOfType(o)) continue;
				list.Add(o);
				if (o.GetType().Name == "PlatformDefault") def.SetValue(s, o);
				if (o.GetType().Name == "PlatformPlayInEditor") st.GetField("PlayInEditorPlatform", F)?.SetValue(s, o);
			}
			MethodInfo link = st.GetMethod("LinkPlatform", F);
			foreach (object p in list)
			{
				try { link?.Invoke(s, new[] { p }); } catch (Exception e) { Debug.LogWarning("[RipKit] FMOD: link " + p + ": " + e.InnerException?.Message); }
			}
		}
		Debug.Log("[RipKit] FMOD: default platform = " + (def.GetValue(s) as UnityEngine.Object));
	}
}
#endif
