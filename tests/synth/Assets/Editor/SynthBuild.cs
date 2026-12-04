// Creates the test scene and builds the synthetic project for Windows (Mono). Run with -executeMethod SynthBuild.Build.
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

public static class SynthBuild
{
    public static void Build()
    {
        var scene = EditorSceneManager.NewScene(NewSceneSetup.DefaultGameObjects, NewSceneMode.Single);
        var floor = GameObject.CreatePrimitive(PrimitiveType.Plane);
        floor.name = "Floor";
        new GameObject("Synth").AddComponent<Synth>();
        System.IO.Directory.CreateDirectory("Assets/Scenes");
        EditorSceneManager.SaveScene(scene, "Assets/Scenes/Main.unity");
        PlayerSettings.companyName = "UnityKitTests";
        PlayerSettings.productName = "Synth";
        PlayerSettings.SetScriptingBackend(BuildTargetGroup.Standalone, ScriptingImplementation.Mono2x);
        var report = BuildPipeline.BuildPlayer(new[] { "Assets/Scenes/Main.unity" },
            System.Environment.GetEnvironmentVariable("SYNTH_OUT"), BuildTarget.StandaloneWindows64, BuildOptions.None);
        Debug.Log("SYNTH_RESULT " + report.summary.result);
        EditorApplication.Exit(report.summary.result == UnityEditor.Build.Reporting.BuildResult.Succeeded ? 0 : 1);
    }
}
