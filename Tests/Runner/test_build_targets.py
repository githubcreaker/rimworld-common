"""Evaluate mod and test projects with MSBuild, without a game installation or NuGet restore."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TESTS / "Release"))
import pins
import release

TARGETS = (
    "ModBuild.targets",
    "TestProject.targets",
    "InGame/Harness.targets",
    "Examples.targets",
)


class Pin(unittest.TestCase):
    def test_shared_build_files_are_pinned(self):
        self.assertLessEqual(
            set(TARGETS) | {"CodeQL.targets", "TestDefaults.targets"},
            release.common_hashes().keys(),
        )


@unittest.skipUnless(
    shutil.which("dotnet") or os.environ.get("GITHUB_ACTIONS"), "needs the .NET SDK"
)
class Projects(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.shared = self.root / "other checkout/Tests"
        self.game = self.root / "game DLLs"
        self.game.mkdir()
        for name in ("Assembly-CSharp", "UnityStubs"):
            (self.game / f"{name}.dll").touch()
        for name in (
            *TARGETS,
            "InGame/TestBatch.cs",
            "InGame/TestWorldIdeos.cs",
            "InGame/TestLanguage.cs",
            "InGame/TestLog.cs",
            "InGame/TestLogMark.cs",
            "InGame/TestChecks.cs",
            "Runner/examples.py",
        ):
            destination = self.shared / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(TESTS / name, destination)
        self.project = self.root / "mod tests/Probe.csproj"
        self.project.parent.mkdir()

    def write(self, target="InGame/Harness.targets", properties="", items=""):
        self.project.write_text(
            f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <AssemblyName>LocalTest</AssemblyName>
    <RootNamespace>Local</RootNamespace>
    {properties}
  </PropertyGroup>
  <Import Project="$(RimWorldCommonTests)/{target}" />
  <ItemGroup>{items}</ItemGroup>
</Project>""",
            encoding="utf-8",
        )

    def msbuild(self, *options, failure=None, standalone=False):
        defaults = (
            []
            if standalone
            else [
                f"-p:RimWorldCommonTests={self.shared}",
                f"-p:RimWorldManagedDir={self.game}",
                f"-p:Python={sys.executable}",
            ]
        )
        result = subprocess.run(
            [
                "dotnet",
                "msbuild",
                self.project,
                "-nologo",
                "-nodeReuse:false",
                *defaults,
                *options,
            ],
            cwd=self.project.parent,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        output = result.stdout + result.stderr
        if failure:
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(failure, output)
        else:
            self.assertEqual(result.returncode, 0, output)
        return result.stdout

    def standalone(self, properties="", items=""):
        """A mod checkout with just its three local copies and a project."""
        root = self.root / "a mod"
        for name, source in pins.BUILD_FILES.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(TESTS.parent / source, path)
        self.project = root / "Source/Mod/Probe.csproj"
        self.project.parent.mkdir(parents=True, exist_ok=True)
        self.project.write_text(
            f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <Version>2.3.4</Version>
    <OutputPath>../../Mod/Assemblies/</OutputPath>
    {properties}
  </PropertyGroup>
  <Import Project="../../Tests/ModBuild.targets" />
  <ItemGroup>{items}</ItemGroup>
</Project>"""
        )
        return root

    def inspect_build(self, *options):
        data = json.loads(
            self.msbuild(
                "-getProperty:TargetFramework,Version,TargetPath,ImplicitUsings,LangVersion,DebugType,DebugSymbols,Nullable,Deterministic,IncludeSourceRevisionInInformationalVersion,GenerateDependencyFile,ProduceReferenceAssembly",
                "-getItem:Reference,PackageReference",
                *options,
                standalone=True,
            )
        )
        return data["Properties"], data["Items"]

    def test_direct_mod_build_keeps_package_layout_and_ignores_unrequested_harmony(
        self,
    ):
        root = self.standalone()
        props, items = self.inspect_build(
            "-p:Configuration=Release",
            f"-p:RimWorldManagedDir={self.game}",
            "-p:HarmonyAssembly=missing.dll",
            "-t:CheckRimWorldManagedDir,CheckHarmonyAssembly",
        )
        self.assertEqual(
            Path(props.pop("TargetPath")), root / "Mod/Assemblies/Probe.dll"
        )
        self.assertEqual(
            props,
            {
                "Version": "2.3.4",
                "TargetFramework": "net10.0",
                "LangVersion": "latest",
                "Nullable": "annotations",
                "ImplicitUsings": "disable",
                "Deterministic": "true",
                "IncludeSourceRevisionInInformationalVersion": "false",
                "DebugType": "none",
                "DebugSymbols": "false",
                "GenerateDependencyFile": "false",
                "ProduceReferenceAssembly": "false",
            },
        )
        self.assertFalse(items["PackageReference"])
        self.assertEqual(
            [
                (r["Identity"], Path(r["HintPath"]), r["Private"])
                for r in items["Reference"]
            ],
            [
                (name, self.game / f"{name}.dll", "false")
                for name in ("Assembly-CSharp", "UnityStubs")
            ],
        )
        debug, _ = self.inspect_build("-p:Configuration=Debug")
        self.assertEqual(debug["DebugType"], "none")

    def test_steam_library_harmony_and_symbol_opt_ins_and_overrides(self):
        self.standalone(
            "<RimWorldUseHarmony>true</RimWorldUseHarmony><RimWorldKeepDebugSymbols>true</RimWorldKeepDebugSymbols>",
            '<Reference Include="Waylith" HintPath="$(_RimWorldDir)Waylith.dll" Private="false"/>',
        )
        library = self.root / "other Steam library"
        game = library / "common/RimWorld"
        managed = (
            game / "RimWorld.app/Contents/MacOS" if sys.platform == "darwin" else game
        )
        harmony = (
            library / "workshop/content/294100/2009463077/1.7/Assemblies/0Harmony.dll"
        )
        install = f"-p:RimWorldInstallDir={game}"
        debug, items = self.inspect_build(install, "-p:Configuration=Debug")
        self.assertNotEqual(debug["DebugType"], "none")
        self.assertEqual(
            {r["Identity"]: Path(r["HintPath"]) for r in items["Reference"]},
            {
                "0Harmony": harmony,
                **{
                    name: managed / f"{name}.dll"
                    for name in ("Assembly-CSharp", "UnityStubs", "Waylith")
                },
            },
        )
        self.msbuild(
            install,
            "-t:CheckHarmonyAssembly",
            standalone=True,
            failure="HarmonyAssembly",
        )
        override = self.root / "local/0Harmony.dll"
        override.parent.mkdir()
        override.touch()
        props, items = self.inspect_build(
            install,
            f"-p:RimWorldManagedDir={self.game}/",
            f"-p:HarmonyAssembly={override}",
            "-p:Configuration=Release",
            "-t:CheckRimWorldManagedDir,CheckHarmonyAssembly",
        )
        self.assertEqual(props["DebugType"], "none")
        self.assertFalse(items["PackageReference"])
        for ref in items["Reference"]:
            self.assertEqual(ref["Private"], "false")
            name = ref["Identity"]
            self.assertEqual(
                Path(ref["HintPath"]),
                override if name == "0Harmony" else self.game / f"{name}.dll",
            )

    def test_codeql_can_restore_without_game_or_common_but_build_still_requires_them(
        self,
    ):
        root = self.standalone()
        option = f"-p:RimWorldManagedDir={self.root / 'no game'}"
        for project, target, error in (
            (self.project, "CheckRimWorldManagedDir", "RimWorldManagedDir"),
            (
                root / "Tests/Harness/Harness.csproj",
                "RequireCommonTests",
                "RimWorldCommonTests",
            ),
        ):
            with self.subTest(project=project):
                if project != self.project:
                    project.parent.mkdir()
                    project.write_text("""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup><TestBuildTargets>$(RimWorldCommonTests)/InGame/Harness.targets</TestBuildTargets></PropertyGroup>
  <Import Project="$(TestBuildTargets)" Condition="Exists('$(TestBuildTargets)')" />
</Project>""")
                    self.project = project
                props, items = self.inspect_build(option)
                self.assertEqual(props["TargetFramework"], "net10.0")
                self.assertEqual(
                    [
                        (r["Identity"], r["PrivateAssets"])
                        for r in items["PackageReference"]
                    ],
                    [("Krafs.Rimworld.Ref", "all"), ("Lib.Harmony.Ref", "all")],
                )
                self.msbuild(option, f"-t:{target}", standalone=True, failure=error)

    def evaluated(self, *options):
        data = json.loads(
            self.msbuild(
                "-getProperty:TargetFramework,TargetPath,RootNamespace,Nullable,ImplicitUsings,LangVersion,DebugType,GenerateDependencyFile,ProduceReferenceAssembly,TreatWarningsAsErrors",
                "-getItem:Reference,ProjectReference,Compile,EmbeddedResource",
                *options,
            )
        )
        props, items = data["Properties"], data["Items"]
        self.assertEqual(props["TargetFramework"], "net10.0")
        self.assertEqual(
            Path(props["TargetPath"]), self.project.parent / "bin/LocalTest.dll"
        )
        self.assertEqual(props["RootNamespace"], "Local")
        self.assertEqual(props["LangVersion"], "latest")
        self.assertEqual(props["DebugType"], "none")
        for key in ("Nullable", "ImplicitUsings"):
            self.assertEqual(props[key], "disable")
        for key in ("GenerateDependencyFile", "ProduceReferenceAssembly"):
            self.assertEqual(props[key], "false")
        for ref in items["Reference"]:
            self.assertEqual(ref["Private"], "false")
        return props, items

    def test_harness_links_shared_sources_and_keeps_local_items(self):
        self.write(
            items="""<ProjectReference Include="../Local.csproj" Private="false" />
            <EmbeddedResource Include="coverage.tsv" LogicalName="local.tsv" />"""
        )
        props, items = self.evaluated("-p:Configuration=Release")
        self.assertEqual(props["TreatWarningsAsErrors"], "false")
        self.assertEqual(
            {item["Link"]: Path(item["FullPath"]) for item in items["Compile"]},
            {
                name: self.shared / "InGame" / name
                for name in (
                    "TestWorldIdeos.cs",
                    "TestBatch.cs",
                    "TestLanguage.cs",
                    "TestLog.cs",
                    "TestLogMark.cs",
                    "TestChecks.cs",
                )
            },
        )
        self.assertEqual(
            [item["LogicalName"] for item in items["EmbeddedResource"]], ["local.tsv"]
        )
        self.assertEqual(
            [(item["Identity"], item["Private"]) for item in items["ProjectReference"]],
            [("../Local.csproj", "false")],
        )
        self.assertEqual(
            {ref["Identity"]: Path(ref["HintPath"]) for ref in items["Reference"]},
            {
                name: self.game / f"{name}.dll"
                for name in ("Assembly-CSharp", "UnityStubs")
            },
        )

    def test_plain_loader_links_only_selected_helpers_even_when_harmony_paths_are_supplied(
        self,
    ):
        self.write(
            properties="<HarnessSources>TestLanguage.cs;TestLog.cs;TestChecks.cs</HarnessSources>"
        )
        (self.shared / "InGame/TestBatch.cs").unlink()
        _, items = self.evaluated(
            "-p:HarmonyAssembly=one.dll",
            "-p:HarmonyDll=two.dll",
            f"-p:RimWorldManagedDir={self.game}/",
            "-t:CheckHarnessReferences",
        )
        self.assertEqual(
            [item["Link"] for item in items["Compile"]],
            ["TestLanguage.cs", "TestLog.cs", "TestChecks.cs"],
        )
        self.assertEqual(
            [item["Identity"] for item in items["Reference"]],
            ["Assembly-CSharp", "UnityStubs"],
        )
        self.assertFalse(items["ProjectReference"])
        self.assertFalse(items["EmbeddedResource"])
        (self.shared / "InGame/TestLanguage.cs").unlink()
        self.msbuild(
            "-t:CheckHarnessReferences",
            failure="Missing shared harness source TestLanguage.cs",
        )

    def test_missing_game_reference_names_the_override(self):
        self.write()
        (self.game / "UnityStubs.dll").unlink()
        self.msbuild("-t:CheckRimWorldManagedDir", failure="RimWorldManagedDir")

    def test_examples_use_built_dll_local_support_and_current_markdown(self):
        dll = self.root / "a mod/Library.dll"
        dll.parent.mkdir()
        dll.write_bytes(b"unchanged")
        self.write(
            "Examples.targets",
            f"<ExampleModDll>{dll}</ExampleModDll><ExampleUsings>System,Example</ExampleUsings>",
            '<Example Include="Guide one.md" />',
        )
        (self.project.parent / "Support.cs").touch()
        document = self.project.parent / "Guide one.md"
        block = "```csharp\nclass Sample {}\n```\n"
        document.write_text(block * 2)
        props, items = self.evaluated("-t:CheckExampleReferences,WriteExamples")
        self.assertEqual(props["TreatWarningsAsErrors"], "true")
        self.assertFalse(items["ProjectReference"])
        self.assertEqual(
            [ref["Identity"] for ref in items["Reference"]],
            ["Assembly-CSharp", "UnityStubs", "Library"],
        )
        self.assertEqual(Path(items["Reference"][-1]["HintPath"]), dll)
        sources = [Path(item["FullPath"]) for item in items["Compile"]]
        self.assertIn(self.project.parent / "Support.cs", sources)
        generated = [p for p in sources if p.name.startswith("Example")]
        self.assertEqual(len(generated), 2)
        self.assertIn("using Example;", generated[0].read_text())
        document.write_text(block)
        self.msbuild("-t:WriteExamples")
        self.assertEqual(sum(p.exists() for p in generated), 1)
        self.assertEqual(dll.read_bytes(), b"unchanged")
        dll.unlink()
        self.msbuild("-t:CheckExampleReferences", failure="Build the mod first")
        dll.touch()
        (self.shared / "Runner/examples.py").unlink()
        self.msbuild("-t:CheckExampleReferences", failure="Runner/examples.py")
