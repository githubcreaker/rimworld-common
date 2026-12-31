"""Compile the real C# reporters and read their output with the shared runner."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

TESTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(TESTS / sub) for sub in ("Release", "InGame")]
import logs
import release

SOURCES = ("InGame/TestChecks.cs", "InGame/TestLog.cs", "InGame/TestLogMark.cs")


class SharedSource(unittest.TestCase):
    def test_reporting_sources_are_pinned(self):
        self.assertLessEqual(set(SOURCES), release.common_hashes().keys())


@unittest.skipUnless(
    shutil.which("dotnet") or os.environ.get("GITHUB_ACTIONS"), "needs the .NET SDK"
)
class Reporting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name).resolve() / "mod with spaces"
        root.mkdir()
        for source in (*SOURCES, "Runner/TestReportingProgram.cs"):
            shutil.copy(TESTS / source, root)
        (root / "Probe.csproj").write_text(
            """<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>net$(BundledNETCoreAppTargetFrameworkVersion)</TargetFramework>
    <OutputType>Exe</OutputType>
    <TreatWarningsAsErrors>true</TreatWarningsAsErrors>
    <AppendTargetFrameworkToOutputPath>false</AppendTargetFrameworkToOutputPath>
    <OutputPath>bin/</OutputPath>
  </PropertyGroup>
</Project>""",
            encoding="utf-8",
        )
        cls.dll = root / "bin/Probe.dll"
        for command in (["build", "--disable-build-servers"], [str(cls.dll)]):
            result = subprocess.run(
                ["dotnet", *command],
                cwd=root,
                text=True,
                capture_output=True,
                timeout=180,
                check=False,
            )
            if result.returncode:
                raise AssertionError(result.stdout + result.stderr)
        cls.lines = result.stdout.splitlines()

    def inspect(self, name, lines, *, alternate=False):
        run = SimpleNamespace(
            tag="DEMO",
            profile={
                "dll_field": "mod",
                "log_format": "test" if alternate else "checks",
            },
            mods_dir=self.dll.parent.parent,
            folder="bin",
            proj=SimpleNamespace(
                config=SimpleNamespace(
                    package_id="z.last", build=SimpleNamespace(dll="Probe.dll")
                )
            ),
            call=lambda *args: None,
        )
        launch = SimpleNamespace(
            name=name,
            scenario=SimpleNamespace(harness=""),
            dlcs=[],
            mods=["z.last", "a.first"] if name == "main" else [],
        )
        result = logs.inspect(
            run,
            launch,
            "\n".join(lines),
            "pair" if name == "main" else "solo",
            startup_mods=["ludeon.rimworld"],
        )
        self.assertTrue(result.started)
        return result

    def test_default_format_keeps_order_paths_and_batch_ids(self):
        self.assertEqual(
            self.lines[:5],
            [
                f"[DEMO] start scenario=main run=pair expansions=none mods=ludeon.rimworld,z.last,a.first mod={self.dll}",
                "[DEMO] PASS ready",
                "WARNING [DEMO] FAIL broken (reason)",
                "[DEMO] SKIP optional: no DLC",
                "[DEMO] RESULT FAIL scenario=main run=pair checks=2 failed=1 errors=2",
            ],
        )
        result = self.inspect("main", self.lines[:5])
        self.assertEqual(result.checks, 2)
        self.assertEqual(result.skips, ["optional"])
        self.assertEqual(result.problems, [self.lines[4].removeprefix("[DEMO] ")])
        self.assertIn(
            "[DEMO] RESULT PASS scenario=load run=pair.2 checks=1 failed=0 errors=0",
            self.lines,
        )

    def test_failed_checks_error_count_empty_checks_and_early_aborts(self):
        for fields in (
            "scenario=load checks=1 failed=0 errors=3",
            "scenario=load checks=1 failed=0 errors=0 aborted: interrupted",
            # A failed check decides the verdict by itself.
            "scenario=wrong checks=2 failed=1 errors=0",
            "scenario=wrong checks=2 failed=1",
            "scenario=empty checks=0 failed=0 errors=0 no checks ran",
            "checks=0 failed=0 errors=1 aborted: missing save",
            "scenario=remove checks=0 failed=0 aborted: missing colony",
        ):
            self.assertIn("[DEMO] RESULT FAIL " + fields, self.lines)

    def test_marks_count_only_new_repeats_across_stages_and_evictions(self):
        self.assertIn("startup=10 new=0", self.lines)
        self.assertIn("folded=3 entries=1 first=1 next=2", self.lines)
        self.assertIn(
            "[DEMO] RESULT FAIL scenario=repeats checks=1 failed=0 errors=3",
            self.lines,
        )
        self.assertIn("evicted=0", self.lines)
        self.assertIn("replacement=8 missing=(none)", self.lines)
        self.assertIn("new=9 last=tag Kay last warnings=8", self.lines)

    def test_warnings_and_separately_checked_intervals(self):
        self.assertIn("repeated warning=1 errors=0", self.lines)
        self.assertIn("outside=2 inside=3", self.lines)

    def test_unchanged_older_entries_are_neither_new_nor_in_the_sample(self):
        self.assertIn("since=3 stale=(none)", self.lines)
        self.assertIn("2 error(s) beside older entries: first | second", self.lines)

    def test_error_filtering_keeps_counts_and_samples_after_log_is_cleared(self):
        self.assertIn("17 error(s) during run: old | old | other", self.lines)
        self.assertIn("1 error(s) unexpected: other", self.lines)
        self.assertIn("0 error(s) unexpected", self.lines)
        self.assertIn(
            "6 error(s) in sample: error 0 | error 1 | error 2 | error 3 | error 4",
            self.lines,
        )

    def test_plain_loader_has_no_game_error_total_or_batch(self):
        start = self.lines.index(
            "[DEMO] start scenario=remove run=solo mods=ludeon.rimworld mod=none"
        )
        self.assertEqual(
            self.lines[start + 2],
            "[DEMO] RESULT PASS scenario=remove checks=1 failed=0",
        )
        result = self.inspect("remove", self.lines[start : start + 3])
        self.assertEqual(result.problems, [])
        self.assertEqual(result.checks, 1)

    def test_quoted_status_words_do_not_change_counts_or_verdict(self):
        start = "[DEMO] start scenario=quoted run=solo mod=none"
        for totals in (
            "tests=1 failed=0",
            "tests=1 failed=0 skipped=1",
            "tests=2 failed=0 skipped=1",
        ):
            with self.subTest(totals=totals):
                end = self.lines.index(
                    f"[DEMO] RESULT PASS scenario=quoted {totals} : all stages ran"
                )
                lines = self.lines[end - 3 : end + 1]
                self.assertEqual(lines[0], start)
                result = self.inspect("quoted", lines, alternate=True)
                self.assertEqual(result.problems, [])
                self.assertEqual(result.checks, 1)
                self.assertEqual(result.skips, ["optional"])

    def test_failures_aborts_special_totals_and_skipped_launch(self):
        for line in (
            "TEST broken FAIL: mentions PASS: good and SKIP: ignored",
            "RESULT FAIL scenario=check tests=1 failed=1 skipped=0 : all stages ran",
            "RESULT FAIL scenario=abort tests=1 failed=0 : timeout",
            "RESULT PASS scenario=single run=pair ticks=21 errors=0 : done",
            "RESULT SKIP scenario=missing : no expansion",
        ):
            self.assertIn("[DEMO] " + line, self.lines)
