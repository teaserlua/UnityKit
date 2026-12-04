// RipKit: press Play from any open scene and the game starts at build scene 0 (its real boot scene),
// so splash/setup scenes create their DontDestroyOnLoad managers like in the shipped game.
// Toggle: RipKit > Play From Boot Scene.
using System.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;

[InitializeOnLoad]
public static class RipKitPlayFromBoot
{
	private const string Key = "RipKit.PlayFromBoot";
	private const string MenuPath = "RipKit/Play From Boot Scene";

	static RipKitPlayFromBoot()
	{
		EditorApplication.delayCall += Apply;
	}

	private static bool Enabled
	{
		get { return EditorPrefs.GetBool(Key, true); }
		set { EditorPrefs.SetBool(Key, value); }
	}

	private static void Apply()
	{
		if (!Enabled)
		{
			EditorSceneManager.playModeStartScene = null;
			return;
		}
		EditorBuildSettingsScene first = EditorBuildSettings.scenes.FirstOrDefault(s => s.enabled);
		EditorSceneManager.playModeStartScene = first == null ? null : AssetDatabase.LoadAssetAtPath<SceneAsset>(first.path);
	}

	[MenuItem(MenuPath, false, 100)]
	private static void Toggle()
	{
		Enabled = !Enabled;
		Apply();
	}

	[MenuItem(MenuPath, true)]
	private static bool ToggleValidate()
	{
		Menu.SetChecked(MenuPath, Enabled);
		return true;
	}
}
