// RipKit (from the Raft port): moves saves written with backslash paths to where the game now looks.
//
// Games built for Windows often build save paths with '\'. In the browser that is an ordinary character, so
// "<data>\Saves\Slot1\save.dat" becomes ONE file with that whole name, sitting next to the data folder, and the
// game can't list it again. Once the game's code uses Path.Combine or '/', this runs at start-up (before any
// scene) and copies every such file (and every file inside such a folder) to the real nested path. Originals are
// kept, and a file that already exists at the new path is never overwritten.
using System;
using System.IO;
using System.Runtime.InteropServices;
using UnityEngine;

public static class RipKitSaveMigrate
{
#if UNITY_WEBGL && !UNITY_EDITOR
	[DllImport("__Internal")]
	private static extern void RipKitSave_Sync();
#else
	private static void RipKitSave_Sync() { }
#endif

	[RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.BeforeSceneLoad)]
	private static void Migrate()
	{
#if UNITY_WEBGL && !UNITY_EDITOR
		try
		{
			string data = Application.persistentDataPath.TrimEnd('/');
			string parent = Path.GetDirectoryName(data);
			string prefix = Path.GetFileName(data) + "\\";
			if (string.IsNullOrEmpty(parent) || !Directory.Exists(parent)) return;
			int copied = 0, skipped = 0;
			// entries named "<data>\..." beside the data folder, and entries with '\' inside it
			foreach (string root in new[] { parent, data })
			{
				if (!Directory.Exists(root)) continue;
				foreach (string entry in Directory.GetFileSystemEntries(root))
				{
					string name = Path.GetFileName(entry);
					if (root == parent ? !name.StartsWith(prefix, StringComparison.Ordinal) : name.IndexOf('\\') < 0) continue;
					if (Directory.Exists(entry))
					{
						foreach (string file in Directory.GetFiles(entry, "*", SearchOption.AllDirectories)) Copy(file, ref copied, ref skipped);
					}
					else Copy(entry, ref copied, ref skipped);
				}
			}
			if (copied > 0) RipKitSave_Sync();
			if (copied > 0 || skipped > 0) Debug.Log("[RipKit] save: moved " + copied + " old-style save file(s) (" + skipped + " already there)");
		}
		catch (Exception e)
		{
			Debug.LogWarning("[RipKit] save: could not migrate old save paths: " + e.Message);
		}
#endif
	}

	private static void Copy(string source, ref int copied, ref int skipped)
	{
		string target = source.Replace('\\', '/');
		while (target.Contains("//")) target = target.Replace("//", "/");
		if (target == source) return;
		if (File.Exists(target)) { skipped++; return; }
		string folder = Path.GetDirectoryName(target);
		if (!string.IsNullOrEmpty(folder)) Directory.CreateDirectory(folder);
		File.Copy(source, target);
		copied++;
	}
}
