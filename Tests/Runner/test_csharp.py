"""Exercise both diagnostic commands on the same temporary SDK project."""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(TESTS / folder) for folder in ("Release", "InGame")]
import csharp
import release
from test_release import MINIMAL, git, repository

SETTINGS = (
    MINIMAL.replace(
        '["About/About.xml"]', '["About/About.xml", "1.7/Assemblies/Example.dll"]'
    )
    + """
[build]
project = "Source/Example.csproj"
dll = "1.7/Assemblies/Example.dll"
command = ["dotnet", "build"]
"""
)
PROJECT = b"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net$(BundledNETCoreAppTargetFrameworkVersion)</TargetFramework>
    <Nullable>disable</Nullable>
    <EnableNETAnalyzers>false</EnableNETAnalyzers>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
    <OutputPath>../Example/1.7/Assemblies/</OutputPath>
    <AppendTargetFrameworkToOutputPath>false</AppendTargetFrameworkToOutputPath>
  </PropertyGroup>
  <Target Name="CheckIsolation" BeforeTargets="Build">
    <Error Condition="'$(DeployToRimWorld)' != 'false'" Text="Deployment was not disabled" />
    <WriteLinesToFile File="changed.txt" Lines="must stay in the snapshot" />
  </Target>
</Project>"""
CHECKS = """using System;
namespace RimWorldTests;
internal static class ModProperties
{
    internal static void Register(PropertySuite suite)
    {
        suite.Add("first", c => c.Int("unused", -100, 100));
        suite.Add("sequence", c =>
        {
            int n = c.Int("n", int.MinValue, int.MaxValue);
            var pick = c.Pick("operation", "a", "b", "c");
            Console.WriteLine($"draw {n} {pick}");
            if (Example.Broken(n)) throw new Exception("deliberate failure");
        });
    }
}
"""


class Arguments(unittest.TestCase):
    def test_diagnostics_are_pinned(self):
        names = (
            "csharp.py",
            "Properties.targets",
            "PropertyCases.cs",
            "PropertyProgram.cs",
        )
        self.assertLessEqual(
            {"InGame/" + name for name in names}, release.common_hashes().keys()
        )

    def test_bad_ranges_and_conflicting_modes(self):
        for flags in (
            "--cases 0",
            "--cases 1000001",
            "--case -1",
            "--case 3 --cases 3",
            "--seed -1",
            "--seed 4294967296",
            "--build-only --case 2",
            "--build-only --seed 1",
        ):
            with (
                self.subTest(flags=flags),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                csharp.options("test-properties", flags.split())


@unittest.skipUnless(
    shutil.which("dotnet") or os.environ.get("GITHUB_ACTIONS"), "needs the .NET SDK"
)
class DiagnosticBuild(unittest.TestCase):
    def setUp(self):
        self.repo = (
            Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            / "example mod"
        )
        self.repo.mkdir()
        repository(
            self.repo,
            {
                release.SETTINGS: SETTINGS.encode(),
                "Source/Example.csproj": PROJECT,
                "Source/Example.cs": b"namespace RimWorldTests; public static class Example { public static bool Broken(int n) => false; }",
                "Example/1.7/Assemblies/Example.dll": b"shipping bytes",
                "Tests/Properties/ModProperties.cs": CHECKS.encode(),
            },
        )

    def command(self, args, code=0):
        before = git(self.repo, "status", "--porcelain")
        done = subprocess.run(
            [
                sys.executable,
                "-IB",
                TESTS / "run.py",
                "--repo",
                self.repo,
                *args.split(),
            ],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        output = done.stdout + done.stderr
        self.assertEqual(done.returncode, code, output)
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)
        self.assertEqual(
            (self.repo / "Example/1.7/Assemblies/Example.dll").read_bytes(),
            b"shipping bytes",
        )
        return output

    def test_analysis_reports_both_kinds_of_warning_and_leaves_build_failures_visible(
        self,
    ):
        source = self.repo / "Source/Example.cs"
        source.write_text("public class Example { public string Label() => null; }")
        output = self.command("analyze")
        self.assertIn("Informational C# analysis:", output)
        self.assertIn("warning CS8603:", output)
        self.assertIn("warning CA1822:", output)
        source.write_text("class Example { this is broken }")
        self.assertIn("error CS", self.command("analyze", 1))

    def test_replay_uses_the_same_inputs_in_isolation_and_reports_the_failed_case(self):
        seed = "--seed 4294967295"
        output = self.command(f"test-properties {seed} --cases 5")
        self.assertIn("PASS sequence seed=4294967295 cases=1..5", output)
        draws = [s for s in output.splitlines() if s.startswith("draw ")]
        self.assertEqual(len(set(draws)), 5)
        # Keep published replay commands useful after SDK or generator changes.
        self.assertEqual(draws[3], "draw 481497249 b")
        _, n, pick = draws[3].split()
        # Change the production code after the commit. The failing input must be the fourth one.
        source = self.repo / "Source/Example.cs"
        source.write_text(source.read_text().replace("=> false", f"=> n == {n}"))
        failed = self.command(f"test-properties {seed} --cases 5", 1)
        replay = f"test-properties --property sequence {seed} --case 4"
        self.assertIn("Replay: " + replay, failed)
        self.assertIn("deliberate failure", failed)
        single = self.command(replay, 1)
        for log in (single, failed):
            self.assertIn(f"Inputs: n={n}, operation={pick}", log)
        self.assertNotIn("PASS first", single)
        self.assertEqual(single.count("draw "), 1)
        self.assertNotIn(draws[3], self.command("test-properties --seed 0 --case 4"))

    def test_build_only_never_runs_and_an_unknown_name_cannot_pass(self):
        output = self.command("test-properties --build-only")
        self.assertIn("No cases ran", output)
        self.assertNotIn("draw ", output)
        self.assertIn(
            "No matching properties",
            self.command("test-properties --property missing", 2),
        )

    def test_missing_tests_are_not_a_pass(self):
        (self.repo / "Tests/Properties/ModProperties.cs").unlink()
        self.assertIn("No property tests", self.command("test-properties", 2))

    def test_empty_suite_and_duplicate_names_are_errors(self):
        file = self.repo / "Tests/Properties/ModProperties.cs"
        file.write_text(CHECKS.replace('suite.Add("first"', 'suite.Add("sequence"'))
        self.assertIn("sequence", self.command("test-properties", 2))
        file.write_text(CHECKS.split("suite.Add")[0] + "} }")
        self.assertIn("No matching properties", self.command("test-properties", 2))

    def test_clean_analysis(self):
        self.assertIn(
            "Informational C# analysis: 0 warning(s)", self.command("analyze")
        )
