// RipKit play-mode probe (editor only): logs cameras, canvases and screen-covering UI a few seconds
// after every scene load, so a blank/grey screen can be diagnosed from Editor.log. Safe to delete.
#if UNITY_EDITOR
using System.Collections;
using System.Text;
using UnityEngine;
using UnityEngine.SceneManagement;
using UnityEngine.UI;
using UnityEngine.Rendering;
using UnityEngine.Rendering.Universal;

public class RipKitProbe : MonoBehaviour
{
	[RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.AfterSceneLoad)]
	private static void Boot()
	{
		GameObject go = new GameObject("RipKitProbe");
		go.hideFlags = HideFlags.HideAndDontSave;
		DontDestroyOnLoad(go);
		RipKitProbe p = go.AddComponent<RipKitProbe>();
		SceneManager.sceneLoaded += (s, m) => p.StartCoroutine(p.Dump("loaded " + s.name));
		p.StartCoroutine(p.Dump("start " + SceneManager.GetActiveScene().name));
	}

	private static string PathOf(Transform t)
	{
		string p = t.name;
		while (t.parent != null) { t = t.parent; p = t.name + "/" + p; }
		return p;
	}

	private static float GroupAlpha(Transform t)
	{
		float a = 1f;
		foreach (CanvasGroup g in t.GetComponentsInParent<CanvasGroup>(true)) a *= g.alpha;
		return a;
	}

	private IEnumerator Dump(string why)
	{
		foreach (float wait in new[] { 2f, 6f })
		{
			yield return new WaitForSecondsRealtime(wait);
			StringBuilder sb = new StringBuilder();
			sb.AppendLine("[RipKitProbe] ==== " + why + " +" + wait + "s  active=" + SceneManager.GetActiveScene().name + "  screen=" + Screen.width + "x" + Screen.height + " timeScale=" + Time.timeScale + " frame=" + Time.frameCount);
			for (int i = 0; i < SceneManager.sceneCount; i++) sb.AppendLine("[RipKitProbe] scene " + SceneManager.GetSceneAt(i).name + " roots=" + SceneManager.GetSceneAt(i).rootCount);
			foreach (Camera c in Object.FindObjectsByType<Camera>(FindObjectsInactive.Include, FindObjectsSortMode.None))
			{
				sb.AppendLine("[RipKitProbe] CAM " + PathOf(c.transform) + " active=" + c.gameObject.activeInHierarchy + " enabled=" + c.enabled + " depth=" + c.depth
					+ " target=" + (c.targetTexture ? c.targetTexture.name + " " + c.targetTexture.width + "x" + c.targetTexture.height : "screen")
					+ " cull=" + c.cullingMask + " clear=" + c.clearFlags + " bg=" + c.backgroundColor + " pos=" + c.transform.position + " rect=" + c.rect);
			}
			foreach (Canvas cv in Object.FindObjectsByType<Canvas>(FindObjectsInactive.Include, FindObjectsSortMode.None))
			{
				if (!cv.isRootCanvas) continue;
				sb.AppendLine("[RipKitProbe] CANVAS " + PathOf(cv.transform) + " active=" + cv.gameObject.activeInHierarchy + " enabled=" + cv.enabled + " mode=" + cv.renderMode
					+ " cam=" + (cv.worldCamera ? cv.worldCamera.name : "-") + " order=" + cv.sortingOrder + " layer=" + LayerMask.LayerToName(cv.gameObject.layer)
					+ " scale=" + cv.scaleFactor + " groupAlpha=" + GroupAlpha(cv.transform) + " children=" + cv.transform.childCount);
			}
			int shown = 0;
			foreach (Graphic g in Object.FindObjectsByType<Graphic>(FindObjectsInactive.Exclude, FindObjectsSortMode.None))
			{
				if (!g.enabled || g.canvas == null) continue;
				Rect r = g.rectTransform.rect;
				float cover = (r.width * g.canvas.scaleFactor * r.height * g.canvas.scaleFactor) / Mathf.Max(1f, Screen.width * Screen.height);
				float a = g.color.a * GroupAlpha(g.transform);
				if (cover > 0.6f && a > 0.05f && shown++ < 25)
				{
					string tex = g is RawImage ri ? (ri.texture ? "tex=" + ri.texture.name : "tex=null") : (g is Image im ? (im.sprite ? "sprite=" + im.sprite.name : "sprite=null") : g.GetType().Name);
					sb.AppendLine("[RipKitProbe] COVER " + PathOf(g.transform) + " " + g.GetType().Name + " " + tex + " color=" + g.color + " alpha=" + a + " cover=" + cover.ToString("0.00")
						+ " canvas=" + g.canvas.rootCanvas.name + " mat=" + (g.materialForRendering ? g.materialForRendering.shader.name : "-"));
				}
			}
			foreach (Canvas cv in Object.FindObjectsByType<Canvas>(FindObjectsInactive.Exclude, FindObjectsSortMode.None))
			{
				if (!cv.isRootCanvas || cv.renderMode != RenderMode.ScreenSpaceOverlay) continue;
				foreach (Graphic g in cv.GetComponentsInChildren<Graphic>(false))
				{
					Rect r = g.rectTransform.rect;
					sb.AppendLine("[RipKitProbe]   overlay " + PathOf(g.transform) + " " + g.GetType().Name + " en=" + g.enabled + " color=" + g.color + " alpha=" + (g.color.a * GroupAlpha(g.transform)).ToString("0.00")
						+ " rect=" + r.width.ToString("0") + "x" + r.height.ToString("0") + " mat=" + (g.materialForRendering ? g.materialForRendering.shader.name : "-"));
				}
			}
			Debug.Log(sb.ToString());
			if (wait > 5f) yield return Shots(SceneManager.GetActiveScene().name);
		}
	}

	private static string ShotDir
	{
		get { return System.IO.Path.GetFullPath(System.IO.Path.Combine(Application.dataPath, "../../_unitykit/probe")); }
	}

	private IEnumerator Shot(string name)
	{
		yield return new WaitForEndOfFrame();
		Texture2D tex = ScreenCapture.CaptureScreenshotAsTexture();
		System.IO.Directory.CreateDirectory(ShotDir);
		System.IO.File.WriteAllBytes(System.IO.Path.Combine(ShotDir, name + ".png"), tex.EncodeToPNG());
		Destroy(tex);
	}

	private IEnumerator Shots(string scene)
	{
		yield return Shot(scene + "_0_full");
		int i = 1;
		foreach (Canvas cv in Object.FindObjectsByType<Canvas>(FindObjectsInactive.Exclude, FindObjectsSortMode.None))
		{
			if (!cv.isRootCanvas) continue;
			cv.enabled = false;
			yield return null;
			yield return Shot(scene + "_" + (i++) + "_without_" + cv.name.Replace("/", "_"));
			cv.enabled = true;
		}
		foreach (Camera c in Object.FindObjectsByType<Camera>(FindObjectsInactive.Exclude, FindObjectsSortMode.None))
		{
			if (!c.enabled || c.targetTexture != null) continue;
			c.enabled = false;
			yield return null;
			yield return Shot(scene + "_" + (i++) + "_without_cam_" + c.name);
			c.enabled = true;
		}
		// renderer features one at a time
		UniversalRenderPipelineAsset urp = UniversalRenderPipeline.asset;
		if (urp != null)
		{
			System.Reflection.FieldInfo fl = typeof(UniversalRenderPipelineAsset).GetField("m_RendererDataList", System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic);
			ScriptableRendererData[] datas = fl != null ? fl.GetValue(urp) as ScriptableRendererData[] : null;
			Debug.Log("[RipKitProbe] URP asset " + urp.name + " renderers=" + (datas == null ? 0 : datas.Length) + " hdr=" + urp.supportsHDR + " scale=" + urp.renderScale);
			if (datas != null)
			{
				foreach (ScriptableRendererData d in datas)
				{
					if (d == null) continue;
					foreach (ScriptableRendererFeature f in d.rendererFeatures)
					{
						if (f == null || !f.isActive) continue;
						f.SetActive(false);
						yield return null; yield return null;
						yield return Shot(scene + "_" + (i++) + "_without_feature_" + f.name.Replace(" ", ""));
						f.SetActive(true);
					}
				}
			}
		}
		// volume overrides one at a time
		foreach (Volume v in Object.FindObjectsByType<Volume>(FindObjectsInactive.Exclude, FindObjectsSortMode.None))
		{
			VolumeProfile prof = v.HasInstantiatedProfile() ? v.profile : v.sharedProfile;
			if (prof == null) continue;
			Debug.Log("[RipKitProbe] VOLUME " + PathOf(v.transform) + " global=" + v.isGlobal + " weight=" + v.weight + " profile=" + prof.name + " components=" + prof.components.Count);
			foreach (VolumeComponent c in prof.components)
			{
				Debug.Log("[RipKitProbe]   " + c.GetType().FullName + " active=" + c.active);
				if (!c.active) continue;
				c.active = false;
				yield return null; yield return null;
				yield return Shot(scene + "_" + (i++) + "_without_vol_" + c.GetType().Name);
				c.active = true;
			}
		}
		Debug.Log("[RipKitProbe] screenshots in " + ShotDir);
	}
}
#endif
