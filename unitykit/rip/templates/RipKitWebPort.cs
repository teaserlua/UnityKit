// RipKit Web Port menu (installed by RipKit). Works from Unity 2019 to Unity 6: every version-specific
// WebGL setting is set through reflection, so a property that doesn't exist in this editor is just skipped.
//
// RipKit > Fix WebGL Settings        WebGL 2 only, Gzip + decompression fallback, exceptions without stack
//                                    traces, no threads, run in background, memory, no hashed file names.
// RipKit > Switch Platform To WebGL
// RipKit > Build WebGL               builds every enabled scene in File > Build Settings.
// RipKit > Optimize > ...            cap texture size for WebGL, cap particle counts.
// RipKit > Open Build Folder
//
// The settings fix also runs when the editor loads and right before every WebGL build.
// Batch mode: -executeMethod RipKitWebPort.BuildFromCommandLine -ripkitOut <folder>
//             -executeMethod RipKitWebPort.OptimizeFromCommandLine
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using UnityEditor;
using UnityEditor.Build;
using UnityEditor.Build.Reporting;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.Rendering;

[InitializeOnLoad]
public class RipKitWebPort : IPreprocessBuildWithReport
{
	[Serializable]
	private class Settings
	{
		public string outDir = "";
		public int memoryInitial = 512;
		public int memoryMax = 2048;
		public int memoryLegacy = 1024;
		public string compression = "Gzip";
		public string exceptions = "FullWithoutStacktrace";
		public int maxTexture = 2048;
		public int particleCap = 1000;
		public bool debugBuild = false;     // test build: embedded debug symbols, exceptions with stack traces
		public string template = "";        // WebGL template in Assets/WebGLTemplates to use ("" = leave as is)
	}

	private const string Menu = "RipKit/";

	static RipKitWebPort()
	{
		EditorApplication.delayCall += () =>
		{
			if (!EditorApplication.isPlayingOrWillChangePlaymode && !Application.isBatchMode)
			{
				ApplySettings(false);
			}
		};
	}

	public int callbackOrder => -1000;

	public void OnPreprocessBuild(BuildReport report)
	{
		if (report.summary.platform == BuildTarget.WebGL)
		{
			ApplySettings(false);
		}
	}

	private static string ProjectRoot => Path.GetDirectoryName(Application.dataPath);

	private static Settings Load()
	{
		string p = Path.Combine(Application.dataPath, "Editor/RipKit/ripkit_settings.json");
		Settings s = new Settings();
		if (File.Exists(p))
		{
			try { JsonUtility.FromJsonOverwrite(File.ReadAllText(p), s); } catch (Exception e) { Debug.LogWarning("[RipKit] settings: " + e.Message); }
		}
		return s;
	}

	private static string BuildFolder
	{
		get
		{
			Settings s = Load();
			if (!string.IsNullOrEmpty(s.outDir)) return s.outDir;
			return Path.Combine(Path.GetDirectoryName(ProjectRoot), PlayerSettings.productName.Replace(" ", "") + "-Port");
		}
	}

	// ------------------------------------------------------------------------------------------- menu
	[MenuItem(Menu + "Fix WebGL Settings", false, 0)]
	private static void FixSettingsMenu()
	{
		string changes = ApplySettings(true);
		EditorUtility.DisplayDialog("RipKit", changes.Length == 0 ? "WebGL settings were already correct." : "Changed:\n" + changes, "OK");
	}

	[MenuItem(Menu + "Switch Platform To WebGL", false, 1)]
	private static void SwitchPlatform()
	{
		EditorUserBuildSettings.SwitchActiveBuildTarget(BuildTargetGroup.WebGL, BuildTarget.WebGL);
	}

	[MenuItem(Menu + "Build WebGL", false, 20)]
	private static void BuildMenu() { Build(false, BuildFolder); }

	[MenuItem(Menu + "Build And Run WebGL", false, 21)]
	private static void BuildAndRunMenu() { Build(true, BuildFolder); }

	[MenuItem(Menu + "Optimize/Cap Texture Size For WebGL", false, 40)]
	private static void CapTexturesMenu() { Debug.Log("[RipKit] " + CapTextures(Load().maxTexture) + " texture(s) capped"); }

	[MenuItem(Menu + "Optimize/Cap Particle Counts", false, 41)]
	private static void CapParticlesMenu() { Debug.Log("[RipKit] " + CapParticles(Load().particleCap) + " particle system(s) capped"); }

	[MenuItem(Menu + "Open Build Folder", false, 60)]
	private static void OpenBuildFolder()
	{
		if (Directory.Exists(BuildFolder)) EditorUtility.RevealInFinder(Path.Combine(BuildFolder, "index.html"));
		else EditorUtility.DisplayDialog("RipKit", "No build yet. It will be created at:\n" + BuildFolder, "OK");
	}

	// ------------------------------------------------------------------------------------------- settings
	private static bool SetProp(Type t, string name, object value, List<string> changes)
	{
		PropertyInfo p = t.GetProperty(name, BindingFlags.Public | BindingFlags.Static);
		if (p == null || !p.CanWrite) return false;
		try
		{
			object v = value;
			if (p.PropertyType.IsEnum) v = Enum.Parse(p.PropertyType, value.ToString());
			else v = Convert.ChangeType(value, p.PropertyType);
			object cur = p.GetValue(null, null);
			if (!Equals(cur, v))
			{
				p.SetValue(null, v, null);
				changes.Add(name + " = " + v);
			}
			return true;
		}
		catch (Exception e)
		{
			Debug.LogWarning("[RipKit] couldn't set " + name + ": " + e.Message);
			return false;
		}
	}

	public static string ApplySettings(bool verbose)
	{
		Settings s = Load();
		List<string> changes = new List<string>();
		Type w = typeof(PlayerSettings.WebGL);

		GraphicsDeviceType[] apis = PlayerSettings.GetGraphicsAPIs(BuildTarget.WebGL);
		if (PlayerSettings.GetUseDefaultGraphicsAPIs(BuildTarget.WebGL) || apis.Length != 1 || apis[0] != GraphicsDeviceType.OpenGLES3)
		{
			PlayerSettings.SetUseDefaultGraphicsAPIs(BuildTarget.WebGL, false);
			PlayerSettings.SetGraphicsAPIs(BuildTarget.WebGL, new[] { GraphicsDeviceType.OpenGLES3 });
			changes.Add("Graphics APIs = WebGL 2 only");
		}
		SetProp(w, "compressionFormat", s.compression, changes);
		SetProp(w, "decompressionFallback", true, changes);
		SetProp(w, "exceptionSupport", s.debugBuild ? "FullWithStacktrace" : s.exceptions, changes);
		// debug symbols: Unity 6 has debugSymbolMode (Off/External/Embedded), older editors a debugSymbols bool
		if (w.GetProperty("debugSymbolMode") != null) SetProp(w, "debugSymbolMode", s.debugBuild ? "Embedded" : "Off", changes);
		else SetProp(w, "debugSymbols", s.debugBuild, changes);
		if (!string.IsNullOrEmpty(s.template) && Directory.Exists(Path.Combine(Application.dataPath, "WebGLTemplates", s.template)))
		{
			SetProp(w, "template", "PROJECT:" + s.template, changes);
		}
		else
		{
			// AssetRipper exports it empty; Unity 2019 then fails with an IndexOutOfRangeException
			var tp = w.GetProperty("template");
			var cur = tp == null ? null : tp.GetValue(null, null) as string;
			if (tp != null && (string.IsNullOrEmpty(cur) || !cur.Contains(":") || cur == "PROJECT:RipKit")) SetProp(w, "template", "APPLICATION:Default", changes);
		}
		SetProp(w, "threadsSupport", false, changes);
		SetProp(w, "nameFilesAsHashes", false, changes);
		SetProp(w, "dataCaching", true, changes);
		if (w.GetProperty("maximumMemorySize") != null)
		{
			SetProp(w, "initialMemorySize", s.memoryInitial, changes);
			SetProp(w, "maximumMemorySize", s.memoryMax, changes);
			SetProp(w, "memoryGrowthMode", "Geometric", changes);
		}
		else
		{
			SetProp(w, "memorySize", s.memoryLegacy, changes);
		}
		if (!PlayerSettings.runInBackground)
		{
			PlayerSettings.runInBackground = true;
			changes.Add("runInBackground = true");
		}
		if (verbose || changes.Count > 0)
		{
			Debug.Log("[RipKit] WebGL settings" + (changes.Count == 0 ? " already correct" : ": " + string.Join(", ", changes.ToArray()))
				+ ". Colour space: " + PlayerSettings.colorSpace + " (not changed - switching it reimports every texture)");
		}
		return string.Join("\n", changes.ToArray());
	}

	// ------------------------------------------------------------------------------------------- build
	public static bool Build(bool run, string outDir)
	{
		string[] scenes = EditorBuildSettings.scenes.Where(x => x.enabled && File.Exists(Path.Combine(ProjectRoot, x.path))).Select(x => x.path).ToArray();
		if (scenes.Length == 0)
		{
			Debug.LogError("[RipKit] No enabled scenes in File > Build Settings. Add the main menu first (index 0), then the game scenes.");
			return false;
		}
		if (!Application.isBatchMode && !EditorSceneManager.SaveCurrentModifiedScenesIfUserWantsTo()) return false;
		if (EditorUserBuildSettings.activeBuildTarget != BuildTarget.WebGL)
		{
			EditorUserBuildSettings.SwitchActiveBuildTarget(BuildTargetGroup.WebGL, BuildTarget.WebGL);
		}
		ApplySettings(true);
		ExcludeNativePlugins();
		Directory.CreateDirectory(outDir);
		BuildPlayerOptions o = new BuildPlayerOptions
		{
			scenes = scenes,
			locationPathName = outDir,
			target = BuildTarget.WebGL,
			targetGroup = BuildTargetGroup.WebGL,
			options = run ? BuildOptions.AutoRunPlayer : BuildOptions.None
		};
		Debug.Log("[RipKit] Building " + scenes.Length + " scene(s) to " + outDir + (Load().debugBuild ? " (DEBUG build: symbols + stack traces)" : " (release)"));
		BuildReport report = BuildPipeline.BuildPlayer(o);
		BuildSummary sum = report.summary;
		string result = sum.result + " in " + sum.totalTime.ToString(@"hh\:mm\:ss") + ", " + (sum.totalSize / (1024f * 1024f)).ToString("0.0") + " MB, " + sum.totalErrors + " errors";
		if (sum.result == BuildResult.Succeeded)
		{
			Debug.Log("[RipKit] Build Succeeded: " + result + " -> " + outDir);
			if (!run && !Application.isBatchMode) EditorUtility.RevealInFinder(Path.Combine(outDir, "index.html"));
			return true;
		}
		Debug.LogError("[RipKit] Build Failed: " + result);
		return false;
	}

	// Native plugins (steam_api64, voice, speech...) can never load in a browser: keep them out of WebGL builds.
	public static int ExcludeNativePlugins()
	{
		int n = 0;
		foreach (PluginImporter imp in PluginImporter.GetAllImporters())
		{
			if (imp == null || !imp.isNativePlugin || !imp.assetPath.StartsWith("Assets/")) continue;
			string p = imp.assetPath.ToLowerInvariant();
			if (p.EndsWith(".jslib") || p.EndsWith(".jspre") || p.EndsWith(".bc") || p.EndsWith(".a")) continue;
			if (imp.GetCompatibleWithPlatform(BuildTarget.WebGL) || (imp.GetCompatibleWithAnyPlatform() && !imp.GetExcludeFromAnyPlatform(BuildTarget.WebGL)))
			{
				imp.SetCompatibleWithPlatform(BuildTarget.WebGL, false);
				if (imp.GetCompatibleWithAnyPlatform()) imp.SetExcludeFromAnyPlatform(BuildTarget.WebGL, true);
				imp.SaveAndReimport();
				Debug.Log("[RipKit] WebGL off for native plugin " + imp.assetPath);
				n++;
			}
		}
		return n;
	}

	private static string Arg(string name)
	{
		string[] a = Environment.GetCommandLineArgs();
		for (int i = 0; i < a.Length - 1; i++) if (a[i] == name) return a[i + 1];
		return null;
	}

	public static void BuildFromCommandLine()
	{
		bool ok = false;
		try { ok = Build(false, Arg("-ripkitOut") ?? BuildFolder); }
		catch (Exception e) { Debug.LogError("[RipKit] Build Failed: " + e); }
		EditorApplication.Exit(ok ? 0 : 1);
	}

	public static void OptimizeFromCommandLine()
	{
		Settings s = Load();
		try
		{
			Debug.Log("[RipKit] " + CapTextures(s.maxTexture) + " texture(s) capped to " + s.maxTexture + " for WebGL");
			Debug.Log("[RipKit] " + CapParticles(s.particleCap) + " particle system(s) capped to " + s.particleCap);
			EditorApplication.Exit(0);
		}
		catch (Exception e)
		{
			Debug.LogError("[RipKit] Optimize failed: " + e);
			EditorApplication.Exit(1);
		}
	}

	// ------------------------------------------------------------------------------------------- optimize
	public static int CapTextures(int max)
	{
		int n = 0;
		string[] guids = AssetDatabase.FindAssets("t:Texture", new[] { "Assets" });
		AssetDatabase.StartAssetEditing();
		try
		{
			foreach (string g in guids)
			{
				string path = AssetDatabase.GUIDToAssetPath(g);
				TextureImporter imp = AssetImporter.GetAtPath(path) as TextureImporter;
				if (imp == null) continue;
				TextureImporterPlatformSettings ps = imp.GetPlatformTextureSettings("WebGL");
				int want = Mathf.Min(imp.maxTextureSize, max);
				if (ps.overridden && ps.maxTextureSize <= want) continue;
				ps.overridden = true;
				ps.maxTextureSize = want;
				if (string.IsNullOrEmpty(ps.name)) ps.name = "WebGL";
				imp.SetPlatformTextureSettings(ps);
				imp.SaveAndReimport();
				n++;
			}
		}
		finally
		{
			AssetDatabase.StopAssetEditing();
		}
		return n;
	}

	private static int CapIn(GameObject root, int cap)
	{
		int n = 0;
		foreach (ParticleSystem ps in root.GetComponentsInChildren<ParticleSystem>(true))
		{
			ParticleSystem.MainModule m = ps.main;
			if (m.maxParticles > cap)
			{
				m.maxParticles = cap;
				n++;
			}
		}
		return n;
	}

	public static int CapParticles(int cap)
	{
		int n = 0;
		foreach (string g in AssetDatabase.FindAssets("t:Prefab", new[] { "Assets" }))
		{
			string path = AssetDatabase.GUIDToAssetPath(g);
			GameObject root = null;
			try
			{
				root = PrefabUtility.LoadPrefabContents(path);
				int c = CapIn(root, cap);
				if (c > 0)
				{
					PrefabUtility.SaveAsPrefabAsset(root, path);
					n += c;
				}
			}
			catch (Exception e) { Debug.LogWarning("[RipKit] " + path + ": " + e.Message); }
			finally { if (root != null) PrefabUtility.UnloadPrefabContents(root); }
		}
		foreach (EditorBuildSettingsScene sc in EditorBuildSettings.scenes)
		{
			if (!sc.enabled || !File.Exists(Path.Combine(ProjectRoot, sc.path))) continue;
			var scene = EditorSceneManager.OpenScene(sc.path, OpenSceneMode.Single);
			int c = 0;
			foreach (GameObject go in scene.GetRootGameObjects()) c += CapIn(go, cap);
			if (c > 0)
			{
				EditorSceneManager.MarkSceneDirty(scene);
				EditorSceneManager.SaveScene(scene);
				n += c;
			}
		}
		return n;
	}
}
