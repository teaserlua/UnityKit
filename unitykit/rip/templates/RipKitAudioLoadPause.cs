// RipKit (from the Raft port): FMOD stays silent while the game loads in the browser.
//
// In WebGL, FMOD mixes on the page's thread from a Web Audio callback. Heavy loading (scene loads, additive
// scene streams) is where it broke: "memory access out of bounds" / "null function" inside FMOD's mix
// function, then Unity's heap fell over. While anything loads, FMOD's mixer is suspended; it is resumed once
// nothing has loaded for QuietSeconds. Loading is seen as: a scene load in the last QuietSeconds, or a frame
// longer than HitchSeconds (big synchronous loads). FMOD is NOT torn down and restarted: its web library keeps
// a "reset the driver on the next click" handler that then touches the freed system and crashes.
// Installed by RipKit only when the FMOD source package is in the project (Middleware > Swap FMOD).
using UnityEngine;
using UnityEngine.SceneManagement;

public class RipKitAudioLoadPause : MonoBehaviour
{
	private const float QuietSeconds = 3f;
	private const float HitchSeconds = 0.5f;

	private bool paused;
	private float lastActivity = -1000f;

	[RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
	private static void Install()
	{
#if UNITY_WEBGL && !UNITY_EDITOR
		GameObject go = new GameObject("RipKitAudioLoadPause");
		DontDestroyOnLoad(go);
		go.hideFlags = HideFlags.HideInHierarchy;
		go.AddComponent<RipKitAudioLoadPause>();
#endif
	}

	private void OnEnable() { SceneManager.sceneLoaded += OnSceneLoaded; }

	private void OnDisable() { SceneManager.sceneLoaded -= OnSceneLoaded; }

	private void OnSceneLoaded(Scene scene, LoadSceneMode mode)
	{
		// the first scene at start-up loads before there is any sound to protect
		if (Time.realtimeSinceStartup > 5f) Activity();
	}

	private void Activity()
	{
		lastActivity = Time.realtimeSinceStartup;
		if (!paused) SetPaused(true);
	}

	private void Update()
	{
		if (Time.unscaledDeltaTime > HitchSeconds && Time.realtimeSinceStartup > 5f) Activity();
		if (paused && Time.realtimeSinceStartup - lastActivity >= QuietSeconds) SetPaused(false);
	}

	private void SetPaused(bool on)
	{
		paused = on;
		try
		{
			if (!FMODUnity.RuntimeManager.IsInitialized) return;
			FMOD.RESULT r = on ? FMODUnity.RuntimeManager.CoreSystem.mixerSuspend() : FMODUnity.RuntimeManager.CoreSystem.mixerResume();
			Debug.Log("[RipKit] audio " + (on ? "off while loading" : "back on") + " (" + r + ")");
		}
		catch (System.Exception e)
		{
			Debug.LogWarning("[RipKit] audio pause: " + e.Message);
		}
	}
}
