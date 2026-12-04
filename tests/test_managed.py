"""Compiles a small C# DLL with Windows' own csc and checks managed.py and the WebGL stub writer against it.

    python tests/test_managed.py"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from unitykit import managed, webgl  # noqa: E402

CSC = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
LIB = "public class Dep { public static int X() { return 1; } }"
SRC = r'''
using System; using System.Text; using System.Threading; using System.Reflection.Emit; using System.Runtime.InteropServices;
using System.Linq.Expressions;
public enum Small : byte { A, B }
[StructLayout(LayoutKind.Sequential)] public struct V { public float x, y; }
public delegate void Cb(int x);
public class Api {
  [DllImport("plug")] public static extern float Mix(float a, double b, long c, string s);
  [DllImport("plug", EntryPoint = "real_name")] public static extern void Alias(ref V v, int[] arr, Cb cb, Small e);
  [DllImport("plug")] public static extern IntPtr ByVal(V v, bool b, StringBuilder sb);
  [DllImport("plug", PreserveSig = false)] public static extern int Com(uint a);
  public static int Run() {
    new Thread(delegate() { }).Start();
    Expression<Func<int, int>> e = x => x + 1;
    var dm = new DynamicMethod("d", typeof(int), new Type[0]);
    return Dep.X() + e.Compile()(1) + dm.GetHashCode();
  }
}'''


def csc(folder, out, src, *refs):
    cs = folder / (out + ".cs")
    cs.write_text(src)
    subprocess.run([str(CSC), "/nologo", "/target:library", "/out:" + str(folder / (out + ".dll")), "/r:System.Core.dll",
                    *["/r:" + str(folder / r) for r in refs], str(cs)], check=True, stdout=subprocess.DEVNULL)


@unittest.skipUnless(CSC.is_file(), "needs the .NET Framework's csc")
class Managed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.plug = self.dir / "Assets" / "Plugins"
        self.plug.mkdir(parents=True)
        csc(self.plug, "Dep", LIB)
        csc(self.plug, "Game", SRC, "Dep.dll")

    def tearDown(self):
        self.tmp.cleanup()

    def test_signatures(self):
        p = {x.name: x for x in managed.read(self.plug / "Game.dll").pinvokes}
        self.assertEqual((p["Mix"].ret, p["Mix"].params), ("float", ["float", "double", "int64_t", "void*"]))
        self.assertEqual((p["real_name"].ret, p["real_name"].params), ("void", ["void*", "void*", "void*", "uint8_t"]))
        self.assertEqual(p["ByVal"].params, ["void*", "int32_t", "void*"])
        self.assertTrue(p["ByVal"].by_value_struct)
        self.assertEqual((p["Com"].ret, p["Com"].params), ("int32_t", ["uint32_t", "void*"]))

    def test_risks(self):
        hits = {p for _, p, _ in managed.risks(managed.read(self.plug / "Game.dll"))}
        self.assertEqual(hits, {"System.Reflection.Emit", "System.Threading.Thread::Start",
                                "System.Linq.Expressions.Expression`1::Compile"})
        self.assertEqual(managed.risks(managed.read(self.plug / "Dep.dll")), [])

    def test_missing_reference(self):
        self.assertEqual(managed.missing_refs(managed.scan(self.plug)), {})
        (self.plug / "Dep.dll").unlink()
        self.assertEqual(managed.missing_refs(managed.scan(self.plug)), {"Game": ["Dep"]})

    def test_not_managed_is_skipped(self):
        (self.plug / "native.dll").write_bytes(b"MZ" + b"\0" * 200)
        (self.plug / "cut.dll").write_bytes((self.plug / "Game.dll").read_bytes()[:900])
        self.assertEqual({a.name for a in managed.scan(self.plug)}, {"Dep", "Game"})

    def test_stubs_use_dll_signatures(self):
        webgl.write_stubs(self.dir, {"Mix", "real_name", "Nowhere"}, log=lambda m: None)
        c = (self.dir / "Assets" / "Plugins" / "WebGL" / "UnityKitStubs.c").read_text()
        self.assertIn("float Mix(float a0, double a1, int64_t a2, void* a3) { return 0; }", c)
        self.assertIn("void real_name(void* a0, void* a1, void* a2, uint8_t a3) { }", c)
        self.assertIn("int32_t Nowhere(void)", c)
        n = c.count("Mix(")
        webgl.write_stubs(self.dir, {"Mix"}, log=lambda m: None)       # a second try must not define it twice
        c = (self.dir / "Assets" / "Plugins" / "WebGL" / "UnityKitStubs.c").read_text()
        self.assertEqual(c.count("Mix("), n)


@unittest.skipUnless(CSC.is_file(), "needs the .NET Framework's csc")
class Rename(unittest.TestCase):
    def test_rename(self):
        with tempfile.TemporaryDirectory() as d:
            plug = Path(d) / "Assets" / "Plugins"
            plug.mkdir(parents=True)
            csc(plug, "Assembly-CSharp-firstpass", "public class First { }")
            csc(plug, "Assembly-CSharp", 'public class Dep { public First f; public static string N = "Dep, Assembly-CSharp"; }',
                "Assembly-CSharp-firstpass.dll")
            csc(plug, "User", "public class U { public Dep d; }", "Assembly-CSharp.dll", "Assembly-CSharp-firstpass.dll")
            (plug / "Assembly-CSharp.dll.meta").write_text("guid: 1")
            scene = Path(d) / "Assets" / "a.unity"
            scene.write_text("t: Dep, Assembly-CSharp\nu: X, Assembly-CSharp-Editor\n")
            size = (plug / "Assembly-CSharp.dll").stat().st_size
            self.assertEqual(managed.rename_reserved(d, log=lambda m: None), 3)
            a = {x.name: x for x in managed.scan(plug)}
            self.assertEqual(set(a), {"Assembly_CSharp", "Assembly_CSharp-firstpass", "User"})
            self.assertIn("Assembly_CSharp", a["User"].refs)
            self.assertIn("Assembly_CSharp-firstpass", a["Assembly_CSharp"].refs)
            self.assertEqual((plug / "Assembly_CSharp.dll").stat().st_size, size)
            self.assertIn("Dep, Assembly_CSharp".encode("utf-16-le"), (plug / "Assembly_CSharp.dll").read_bytes())
            self.assertEqual((plug / "Assembly_CSharp.dll.meta").read_text(), "guid: 1")
            self.assertEqual(scene.read_text(), "t: Dep, Assembly_CSharp\nu: X, Assembly-CSharp-Editor\n")
            self.assertEqual(managed.rename_reserved(d, log=lambda m: None), 0)      # nothing left to do


@unittest.skipUnless(CSC.is_file(), "needs the .NET Framework's csc")
class Compat(unittest.TestCase):
    def test_step_dry_run_and_undo(self):
        from unitykit.rip import pipeline
        from unitykit.rip.context import Context
        with tempfile.TemporaryDirectory() as d:
            proj = Path(d) / "x" / "ExportedProject"
            plug = proj / "Assets" / "Plugins"
            plug.mkdir(parents=True)
            (proj / "ProjectSettings").mkdir()
            (proj / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2019.4.36f1\n")
            ps = proj / "ProjectSettings" / "ProjectSettings.asset"
            ps.write_bytes(b"PlayerSettings:\n  webGLTemplate: \n  webGLDataCaching: 1\n")
            csc(plug, "Assembly-CSharp", "public class Dep { }")
            csc(plug, "User", "public class U { public Dep d; }", "Assembly-CSharp.dll")
            for f in plug.glob("*.cs"):
                f.unlink()
            (plug / "Assembly-CSharp.dll.meta").write_text("guid: 1")

            def snap():
                return {p.relative_to(proj).as_posix(): p.read_bytes() for r in ("Assets", "ProjectSettings")
                        for p in (proj / r).rglob("*") if p.is_file()}
            before = snap()

            def run(step, dry=False, **o):
                ctx = Context(settings={}, log=lambda m: None, dry_run=dry)
                ctx.set_target(proj.parent)
                pipeline.run_step(ctx, step, o)
            run("web_compat", dry=True)
            self.assertEqual(snap(), before)
            run("web_compat")
            after = snap()
            self.assertIn("Assets/Plugins/Assembly_CSharp.dll", after)
            self.assertNotIn("Assets/Plugins/Assembly-CSharp.dll", after)
            self.assertEqual(after["Assets/Plugins/Assembly_CSharp.dll.meta"], b"guid: 1")
            self.assertIn("Assets/Plugins/WebGL/UnityKitDlopen.jslib", after)
            self.assertIn(b"webGLTemplate: APPLICATION:Default\n", after["ProjectSettings/ProjectSettings.asset"])
            run("web_compat")
            self.assertEqual(snap(), after)
            run("undo", undo_topic="webcompat")
            self.assertEqual(snap(), before)
            run("web_compat")
            self.assertEqual({k: v for k, v in snap().items() if "Dlopen.jslib.meta" not in k},
                             {k: v for k, v in after.items() if "Dlopen.jslib.meta" not in k})


class Log(unittest.TestCase):
    def test_missing_symbols(self):
        text = ("error: undefined symbol: foo (referenced by x)\nerror: unresolved symbol: bar\n"
                "undefined symbol: Ns::Thing(int)\nundefined symbol: Thing(int)\nundefined symbol: _Z3fooi\n")
        self.assertEqual(webgl.missing_symbols(text), {"foo", "bar"})

    def test_explain(self):
        out = webgl.explain_failure("executeMethod class 'X' could not be found.\nUnloading broken assembly Assets/A.dll, x\n")
        self.assertEqual(len(out), 2)
        self.assertEqual(webgl.explain_failure("all fine"), [])


if __name__ == "__main__":
    unittest.main()
