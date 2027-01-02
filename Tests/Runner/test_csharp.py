"""Exercise both diagnostic commands on the same temporary SDK project."""

import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(TESTS / folder) for folder in ("Release", "InGame")]
import csharp
import release
import warning_report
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
            "warning_report.py",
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


class WarningTracking(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.summary = self.root / "job summary.md"

    def read(self, name, lines, source=""):
        repo = self.root / name
        repo.mkdir()
        (repo / "My file.cs").write_text(source)
        log = self.root / "warnings.txt"
        log.write_text(
            "\n".join(line.replace("$ROOT", str(repo)) for line in lines),
            encoding="utf-8-sig",
        )
        return warning_report.read(log, repo)

    def test_line_moves_worker_numbers_and_temporary_paths_are_not_new(self):
        old = self.read(
            "before",
            [
                "  2:1>$ROOT/My file.cs(1,1): warning CS8603: null [$ROOT/Mod.csproj]",
                "1>$ROOT/Mod.csproj : warning NU1234: missing reference",
            ],
            "return null;",
        )
        new = self.read(
            "after",
            [
                "Mod.csproj : warning NU1234: missing reference",
                "My file.cs(3,5): warning CS8603: null [Mod.csproj]",
            ],
            "// a new line\n\n    return null;",
        )
        self.assertEqual(warning_report.changes(new, old), ([], 0))
        self.assertEqual(len(new), 2)

    def test_replacements_and_duplicates_do_not_cancel_out(self):
        one = "My file.cs(1,1): warning CS8603: null"
        two = "My file.cs(2,1): warning CS8603: null"
        old = self.read("before", [one, two, two], "first\nsecond")
        new = self.read("after", [one, one, two], "first\nthird")
        self.assertEqual(warning_report.changes(new, old), ([new[1], new[2]], 2))
        other = self.read(
            "next", [one.replace("null", "other"), one.replace("My", "Your")]
        )
        self.assertEqual(warning_report.changes(other, new), (other, 3))

    def test_summary_is_bounded_and_markdown_is_literal_but_log_is_complete(self):
        self.summary.write_text("Earlier report\n")
        warnings = self.read(
            "mod",
            [f"### <details> : warning CS0010: {i} " + "x" * 1000 for i in range(51)],
        )
        with redirect_stdout(io.StringIO()) as out:
            warning_report.report(warnings, [], "a" * 40, self.summary)
        summary = self.summary.read_text()
        self.assertTrue(summary.startswith("Earlier report\n## C#"))
        self.assertIn("51 new, 0 existing, 0 resolved", summary)
        self.assertEqual(summary.count("\n    ### <details>"), 50)
        self.assertNotIn("x" * 601, summary)
        self.assertIn(warnings[-1].text, out.getvalue().split("New warnings:\n")[1])

    def test_unavailable_baseline_does_not_label_all_warnings_new(self):
        current = self.read("mod", ["My file.cs(1,1): warning CS8603: null"])
        args = csharp.options(
            "analyze", ["--baseline", "HEAD", "--summary", str(self.summary)]
        )
        base = release.Source(self.root, "a" * 40, False)
        for failure in ("missing", "no project", "build", "interrupted"):
            with (
                self.subTest(failure=failure),
                patch.object(release, "clone", return_value=base) as clone,
                patch.object(release, "read_config") as config,
                patch.object(csharp, "analyze") as analyze,
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()),
            ):
                if failure == "missing":
                    clone.side_effect = release.Failure("missing commit")
                config.return_value.build = failure != "no project"
                stopped = failure == "interrupted"
                analyze.side_effect = [(0, current), (130 if stopped else 1, None)]
                self.summary.write_text("")
                status = csharp.compare(args, None, self.root, self.root, None, None)
                self.assertEqual(status, 130 if stopped else 0)
                if not stopped:
                    self.assertIn("1 warning(s)", out.getvalue())
                    self.assertIn("unknown", self.summary.read_text())
                    self.assertNotIn("new,", self.summary.read_text())

    def test_workflow_uses_the_event_base_and_skips_an_empty_or_zero_sha(self):
        workflow = (TESTS.parent / ".github/workflows/mod.yml").read_text()
        build = workflow.split("  build:\n", 1)[1].split("  checks:\n", 1)[0]
        self.assertIn("fetch-depth: 0", build)
        step = build.split("Review nullable", 1)[1].split("\n      #", 1)[0]
        self.assertIn("continue-on-error: true", step)
        self.assertIn("github.event.pull_request.base.sha || github.event.before", step)
        run = textwrap.dedent(step.split("run: |-\n", 1)[1])
        self.assertTrue(re.search(r"^python3 ", run, re.MULTILINE))
        for sha in ("", "0" * 40, "1" * 40):
            with self.subTest(sha=sha):
                done = subprocess.run(
                    ["bash", "-eu", "-c", run.replace("python3 ", "printf '%s\\n' ")],
                    env=dict(
                        os.environ,
                        RUNNER_TEMP=str(self.root),
                        GITHUB_STEP_SUMMARY=str(self.summary),
                        WARNING_BASE=sha,
                    ),
                    capture_output=True,
                    text=True,
                    check=True,
                )
                args = done.stdout.splitlines()
                parsed = csharp.options("analyze", args[args.index("analyze") + 1 :])
                self.assertEqual(parsed.baseline, sha if sha.startswith("1") else None)
                self.assertEqual(parsed.summary, self.summary)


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

    def command(self, args, code=0, *, summary=None):
        before = git(self.repo, "status", "--porcelain")
        done = subprocess.run(
            [
                sys.executable,
                "-IB",
                TESTS / "run.py",
                "--repo",
                self.repo,
                *args.split(),
                *(["--summary", summary] if summary else []),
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
        summary = self.repo.parent / "summary.md"
        self.assertIn("error CS", self.command("analyze", 1, summary=summary))
        self.assertIn("current analysis build failed", summary.read_text())

    def test_compare_committed_and_working_sources_with_the_same_warning_count(self):
        source = self.repo / "Source/Example.cs"
        first = (
            "namespace RimWorldTests; public static class Example {\n"
            "public static string Existing() => null;\n"
        )
        source.write_text(first + "public static string Old() => null;\n}\n")
        git(self.repo, "commit", "-qam", "Two warnings")
        revision = git(self.repo, "rev-parse", "HEAD")
        source.write_text("\n" + first + "public static string Added() => null;\n}\n")
        summary = self.repo.parent / "job summary.md"
        output = self.command("analyze --baseline HEAD", summary=summary)
        report = summary.read_text()
        self.assertIn("1 new, 1 existing, 1 resolved", output)
        self.assertIn(revision[:12], report)
        self.assertIn("1 new, 1 existing, 1 resolved", report)
        self.assertIn("Source/Example.cs(4,", report)
        self.assertIn("warning CS8603", report)
        self.assertNotIn("Source/Example.cs(3,", report)
        self.assertIn("Source/Example.cs(3,", output)
        self.assertNotIn("rimworld-csharp-", report)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), revision)
        self.assertIn("Added()", source.read_text())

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
        summary = self.repo.parent / "summary.md"
        self.assertIn(
            "Informational C# analysis: 0 warning(s)",
            self.command("analyze", summary=summary),
        )
        self.assertIn("No baseline available", summary.read_text())
