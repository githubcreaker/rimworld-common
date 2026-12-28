"""Tests of patches.py on a small game, Harmony stand-in and mod compiled for them.

The mod is built against one version of the game and checked against another,
as after an update.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "patches.py"
PROJECT = """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net$(BundledNETCoreAppTargetFrameworkVersion)</TargetFramework>
    <AssemblyName>{name}</AssemblyName>
    <Deterministic>true</Deterministic>
    <OutputPath>../out/{folder}/</OutputPath>
    <AppendTargetFrameworkToOutputPath>false</AppendTargetFrameworkToOutputPath>
    <Optimize>true</Optimize>
    <NoWarn>CS0169;CS0649</NoWarn>
  </PropertyGroup>
  <ItemGroup>{references}</ItemGroup>
</Project>
"""
HARMONY = """
using System;
using System.Reflection;
namespace HarmonyLib
{
    public enum MethodType { Normal, Getter, Setter, Constructor, StaticConstructor, Enumerator }
    public enum ArgumentType { Normal, Ref, Out, Pointer }
    [AttributeUsage(AttributeTargets.All, AllowMultiple = true)]
    public class HarmonyPatch : Attribute
    {
        public HarmonyPatch() { }
        public HarmonyPatch(Type declaringType) { }
        public HarmonyPatch(string methodName) { }
        public HarmonyPatch(Type declaringType, string methodName) { }
        public HarmonyPatch(Type declaringType, string methodName, MethodType methodType) { }
        public HarmonyPatch(Type declaringType, MethodType methodType, params Type[] argumentTypes) { }
        public HarmonyPatch(Type declaringType, string methodName, Type[] argumentTypes) { }
        public HarmonyPatch(Type declaringType, string methodName, Type[] argumentTypes, ArgumentType[] argumentVariations) { }
        public HarmonyPatch(string typeName, string methodName) { }
    }
    public class HarmonyPostfix : Attribute { }
    public class HarmonyMethod { public HarmonyMethod(Type methodType, string methodName, Type[] argumentTypes = null) { } }
    public class Harmony { public void Patch(MethodBase original, HarmonyMethod prefix = null, HarmonyMethod postfix = null) { } }
    public static class AccessTools
    {
        public static MethodInfo Method(Type type, string name, Type[] parameters = null, Type[] generics = null) => null;
        public static MethodInfo DeclaredMethod(Type type, string name, Type[] parameters = null, Type[] generics = null) => null;
        public static FieldInfo Field(Type type, string name) => null;
        public static MethodInfo PropertySetter(Type type, string name) => null;
        public static Type TypeByName(string name) => null;
    }
}
"""
GAME = """
using System.Collections.Generic;
namespace Verse
{
    public class Thing
    {
        private int health;
        protected virtual void Tick() { }
        private bool Hurt(float amount, Thing by) => true;
        private void Split(int count) { }
        private void Split(ref int count) { }
        public string Label { get => null; private set { } }
        public static void Clear(List<Thing> things) { }
    }
    public class Pawn : Thing
    {
        public Pawn(int age) { }
        protected override void Tick() { }
        private void Eat(Thing food) { }
    }
}
"""
MOD = """
using System;
using System.Collections.Generic;
using System.Reflection;
using HarmonyLib;
using Verse;
namespace Demo
{
    [HarmonyPatch(typeof(Thing), "Hurt")]
    static class HurtPatch
    {
        static void Prefix(Thing __instance, ref float amount, int ___health, out int __state) { __state = 0; }
        static void Postfix(ref bool __result, Thing __1, int __state) { }
        static void Helper(int unrelated) { }
    }
    [HarmonyPatch(typeof(Thing), "Split", new[] { typeof(int) }, new[] { ArgumentType.Ref })]
    static class SplitPatch { static void Prefix(int count) { } }
    [HarmonyPatch(typeof(Thing), "Label", MethodType.Getter)]
    static class LabelPatch { static string Postfix(string text) => text; }
    [HarmonyPatch(typeof(Pawn), MethodType.Constructor, typeof(int))]
    static class NewPatch { static void Postfix(Pawn __instance, int age) { } }
    [HarmonyPatch(typeof(Pawn))]
    static class EatPatch
    {
        [HarmonyPatch("Eat"), HarmonyPostfix]
        static void AfterEating(Thing food) { }
    }
    [HarmonyPatch]
    static class ChosenPatch
    {
        static IEnumerable<MethodBase> TargetMethods()
        {
            yield return AccessTools.DeclaredMethod(typeof(Pawn), "Tick");
            yield return AccessTools.Method(typeof(Thing), "Split", new[] { typeof(int).MakeByRefType() });
        }
        static void Postfix(Thing __instance) { }
    }
    [HarmonyPatch("OtherMod.Things", "Run")]
    static class OtherPatch { static void Prefix() { } }
    static class ByHand
    {
        static readonly FieldInfo Health = typeof(Thing).GetField("health", BindingFlags.NonPublic | BindingFlags.Instance);
        static readonly MethodInfo SetLabel = AccessTools.PropertySetter(typeof(Pawn), "Label");
        static readonly MethodInfo Other = AccessTools.TypeByName("OtherMod.Things")?.GetMethod("Stop");
        static void Apply(Harmony harmony) => harmony.Patch(
            typeof(Thing).GetMethod("Clear", new[] { typeof(List<Thing>) }), new HarmonyMethod(typeof(ByHand), "Before"));
        static void Before(List<Thing> things) { }
    }
}
"""
# What each update changes in the game, and what the check should say.
UPDATES = {
    "method renamed": (
        "bool Hurt(",
        "bool Harm(",
        "HurtPatch: patches Verse.Thing.Hurt, which",
    ),
    "parameter renamed": (
        "float amount",
        "float damage",
        "no parameter amount of Verse.Thing.Hurt",
    ),
    "parameter retyped": (
        "float amount",
        "double amount",
        "amount is a System.Single, but the",
    ),
    "parameters reordered": (
        "float amount, Thing by",
        "Thing by, float amount",
        "__1 is a Verse.Thing",
    ),
    "result retyped": (
        "bool Hurt(float amount, Thing by) => true;",
        "int Hurt(float amount, Thing by) => 1;",
        "__result is a System.Boolean",
    ),
    "result removed": (
        "bool Hurt(float amount, Thing by) => true;",
        "void Hurt(float amount, Thing by) { }",
        "no result of Verse.Thing.Hurt",
    ),
    "made static": (
        "private bool Hurt",
        "private static bool Hurt",
        "no instance of Verse.Thing.Hurt",
    ),
    "field renamed": ("int health", "int hitPoints", "no field Verse.Thing.health"),
    "field made public": (
        "private int health",
        "public int health",
        "GetField finds no Verse.Thing.health",
    ),
    "overload added": (
        "private void Eat(",
        "private void Eat() { } private void Eat(",
        "Pawn.Eat, which has 2 overloads",
    ),
    "overload removed": (
        "private void Split(ref int count) { }",
        "",
        "Method finds no Verse.Thing.Split(System.Int32&)",
    ),
    "override removed": (
        "protected override void Tick() { }",
        "",
        "DeclaredMethod finds no Verse.Pawn.Tick",
    ),
    "property renamed": ("string Label", "string Name", "patches Verse.Thing.Label"),
    "setter removed": (" private set { }", "", "Verse.Pawn.Label has no setter"),
    "constructor changed": (
        "Pawn(int age)",
        "Pawn(long age)",
        "Constructor(System.Int32), which",
    ),
    "generic argument changed": (
        "List<Thing> things",
        "List<Pawn> things",
        "GetMethod finds no Verse.Thing.Clear",
    ),
    "hand patch parameter renamed": (
        "List<Thing> things",
        "List<Thing> all",
        "ByHand.Before: there is no parameter things",
    ),
    "nothing the mod uses": ("public class Thing", "public abstract class Thing", None),
}


@unittest.skipUnless(
    shutil.which("dotnet") or os.environ.get("GITHUB_ACTIONS"), "needs the .NET SDK"
)
class Patches(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name).resolve()
        games = {"game": GAME}
        for index, (old, new, _) in enumerate(UPDATES.values()):
            if GAME.count(old) != 1:
                raise AssertionError(f"{old!r} should be in the game once")
            games[f"game{index}"] = GAME.replace(old, new)
        cls.build("0Harmony", "harmony", HARMONY)
        cls.build("Assembly-CSharp", "game", GAME)
        cls.build("Demo", "mod", MOD, "harmony/0Harmony", "game/Assembly-CSharp")
        # One project can hold every later version, which only their folders tell apart.
        names = [name for name in games if name != "game"]
        for name in names:
            cls.write("Assembly-CSharp", name, games[name])
        tasks = "".join(f'<P Include="{name}/{name}.csproj" />' for name in names)
        (cls.root / "all.proj").write_text(
            f"<Project><ItemGroup>{tasks}</ItemGroup><Target Name='All'>"
            "<MSBuild Projects='@(P)' Targets='Restore' BuildInParallel='true' Properties='R=1' />"
            "<MSBuild Projects='@(P)' Targets='Build' BuildInParallel='true' />"
            "</Target></Project>",
            encoding="utf-8",
        )
        cls.dotnet("msbuild", "all.proj", "-m:4", "-nr:false")

    @classmethod
    def write(cls, name, folder, source, *references):
        (cls.root / folder).mkdir()
        items = "".join(
            f'<Reference Include="{Path(r).name}"><HintPath>../out/{r}.dll</HintPath><Private>false</Private></Reference>'
            for r in references
        )
        (cls.root / folder / f"{folder}.csproj").write_text(
            PROJECT.format(name=name, folder=folder, references=items), encoding="utf-8"
        )
        (cls.root / folder / "Code.cs").write_text(source, encoding="utf-8")

    @classmethod
    def build(cls, name, folder, source, *references):
        cls.write(name, folder, source, *references)
        cls.dotnet("build", folder, "--disable-build-servers", "-m:1")

    @classmethod
    def dotnet(cls, *args):
        done = subprocess.run(
            ["dotnet", *args, "-nologo"],
            cwd=cls.root,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if done.returncode:
            raise AssertionError(done.stdout + done.stderr)

    def check(self, *arguments):
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *map(str, arguments)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(done.stderr, "", done.stdout)
        return done.returncode, done.stdout

    def on(self, game):
        out = self.root / "out"
        harmony = out / "harmony/0Harmony.dll"
        return self.check(
            "--game", out / game, "--harmony", harmony, out / "mod/Demo.dll"
        )

    def test_a_mod_passes_on_the_game_it_was_built_for(self):
        code, output = self.on("game")
        self.assertEqual(code, 0, output)
        self.assertNotIn("::error::", output)
        self.assertIn("9 patch method target(s) and 5 lookup(s) checked", output)
        self.assertIn("Not checked: Demo.OtherPatch: patches OtherMod.Things", output)
        self.assertIn("Not checked: Demo.ByHand..cctor: GetMethod of ?.Stop", output)
        self.assertIn("2 not checked, 0 problem(s)", output)

    def test_each_change_to_the_game_is_found(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(self.on, (f"game{i}" for i in range(len(UPDATES)))))
        for (change, (*_, expected)), (code, output) in zip(
            UPDATES.items(), results, strict=True
        ):
            with self.subTest(change):
                if expected is None:
                    self.assertEqual(code, 0, output)
                else:
                    self.assertEqual(code, 1, output)
                    errors = [e for e in output.splitlines() if "::error::" in e]
                    self.assertTrue(any(expected in e for e in errors), output)

    def test_a_missing_file_fails(self):
        code, output = self.check(
            "--game", self.root, "--harmony", self.root / "none", self.root / "no.dll"
        )
        self.assertEqual(code, 2)
        self.assertIn("::error::Not found", output)


if __name__ == "__main__":
    unittest.main()
