"""Evaluate the test projects with MSBuild, without a game installation or NuGet restore."""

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
import release

TARGETS = ("TestProject.targets", "InGame/Harness.targets", "Examples.targets")


class Pin(unittest.TestCase):
    def test_shared_build_files_are_pinned(self):
        self.assertLessEqual(set(TARGETS), release.common_hashes().keys())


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

    def msbuild(self, *options, failure=None):
        result = subprocess.run(
            [
                "dotnet",
                "msbuild",
                self.project,
                "-nologo",
                "-nodeReuse:false",
                f"-p:RimWorldCommonTests={self.shared}",
                f"-p:RimWorldManagedDir={self.game}",
                f"-p:Python={sys.executable}",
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
        self.msbuild("-t:CheckTestReferences", failure="RimWorldManagedDir")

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
