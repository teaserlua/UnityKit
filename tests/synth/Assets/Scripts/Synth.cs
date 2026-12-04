// Synthetic test game: joints, many rigidbodies, reflection, generics, saving, and native calls that don't exist on the web.
// Every check prints "SYNTH <name> ok|FAIL", so a build can be compared with the Windows one.
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using UnityEngine;

public class Box<T> { public T value; public string Show() { return typeof(T).Name + ":" + value; } }

public class Synth : MonoBehaviour
{
    [DllImport("synthplug")] static extern float SynthMix(float a, double b, long c, string s);
    [DllImport("synthplug", EntryPoint = "synth_alias")] static extern int SynthAlias(int[] a, byte b);

    public int boxes = 60;
    readonly List<Rigidbody> bodies = new List<Rigidbody>();
    float t;
    int frames;
    bool reported;

    static void Check(string name, Func<bool> f)
    {
        try { Debug.Log("SYNTH " + name + " " + (f() ? "ok" : "FAIL")); }
        catch (Exception e) { Debug.Log("SYNTH " + name + " FAIL " + e.GetType().Name + ": " + e.Message); }
    }

    public int Hidden(int x) { return x * 2; }

    void Start()
    {
        for (int i = 0; i < boxes; i++)
        {
            var g = GameObject.CreatePrimitive(PrimitiveType.Cube);
            g.transform.position = new Vector3(i % 6 - 3, 2 + i / 6 * 1.2f, i % 5 - 2);
            g.GetComponent<Renderer>().material.color = Color.HSVToRGB(i / (float)boxes, 0.7f, 0.9f);
            bodies.Add(g.AddComponent<Rigidbody>());
            if (i % 6 != 0) g.AddComponent<HingeJoint>().connectedBody = bodies[i - 1];
        }
        Check("reflection", () => (int)typeof(Synth).GetMethod("Hidden").Invoke(this, new object[] { 21 }) == 42);
        Check("generics", () => new Box<DateTimeKind> { value = DateTimeKind.Utc }.Show() == "DateTimeKind:Utc");
        Check("makegeneric", () => Activator.CreateInstance(typeof(Box<>).MakeGenericType(typeof(int))) != null);
        Check("prefs", () => { PlayerPrefs.SetInt("synth", 7); PlayerPrefs.Save(); return PlayerPrefs.GetInt("synth") == 7; });
        Check("json", () => JsonUtility.FromJson<Vector3>(JsonUtility.ToJson(Vector3.up)) == Vector3.up);
        Check("native", () => SynthMix(1, 2, 3, "x") == 0 && SynthAlias(new int[2], 1) == 0);
    }

    void Update()
    {
        t += Time.unscaledDeltaTime;
        frames++;
        if (t < 5 || reported) return;
        reported = true;
        Check("physics", () => bodies[0].position.y < 2 && !float.IsNaN(bodies[0].position.y));
        Debug.Log("SYNTH fps " + (frames / t).ToString("0.0"));
    }
}
