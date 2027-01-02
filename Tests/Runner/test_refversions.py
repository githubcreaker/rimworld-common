"""Tests of refversions.py, each run as the shared workflow runs it."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "refversions.py"
VERSIONS = {"RIMREF_VERSION": "1.7.5041", "HARMONY_VERSION": "3.0.0-rc.11"}
RIMREF = '<PackageReference Include="Krafs.Rimworld.Ref" Version="1.7.5041" />'
HARMONY = '<PackageReference Include="Lib.Harmony.Ref" Version="3.0.0-rc.11" />'


class ReferenceVersions(unittest.TestCase):
    def check(
        self, items, code, *expected, shared=RIMREF + HARMONY, project="<Project>"
    ):
        """Run the check on a file with these items, or on no file if None."""
        with tempfile.TemporaryDirectory() as folder:
            if items is not None:
                Path(folder, "Directory.Build.targets").write_text(
                    f"{project}<ItemGroup>{items}</ItemGroup></Project>",
                    encoding="utf-8",
                )
            script = Path(folder, "Runner", "refversions.py")
            script.parent.mkdir()
            shutil.copyfile(SCRIPT, script)
            Path(folder, "CodeQL.targets").write_text(f"<Project>{shared}</Project>")
            output = Path(folder, "github-env")
            output.write_text("OTHER=value\n")
            result = subprocess.run(
                [sys.executable, "-I", script, "--github-env", output],
                cwd=folder,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            exported = output.read_text().splitlines()
            self.assertEqual(exported[0], "OTHER=value")
            self.assertEqual(
                exported[1:],
                [f"{k}={v}" for k, v in VERSIONS.items()] if not code else [],
            )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        for text in expected:
            self.assertIn(text, result.stdout)
        return result.stdout

    def test_matching_versions_pass(self):
        out = self.check(
            RIMREF + HARMONY,
            0,
            "krafs.rimworld.ref 1.7.5041: matches",
            "lib.harmony.ref 3.0.0-rc.11: matches",
        )
        self.assertNotIn("::", out)

    def test_each_package_is_compared(self):
        old = "::error file=Directory.Build.targets::"
        out = self.check(
            RIMREF.replace("5041", "5031") + HARMONY,
            1,
            old + "krafs.rimworld.ref is 1.7.5031 here, but RIMREF_VERSION",
        )
        self.assertNotIn("lib.harmony.ref", out)
        out = self.check(
            RIMREF + HARMONY.replace("rc.11", "rc.13"),
            1,
            old + "lib.harmony.ref is 3.0.0-rc.13 here, but HARMONY_VERSION",
        )
        self.assertNotIn("krafs.rimworld.ref", out)

    def test_every_reference_to_a_package_is_compared(self):
        self.check(RIMREF + RIMREF.replace("5041", "5031"), 1, "1.7.5031")

    def test_a_missing_version_fails(self):
        self.check(
            '<PackageReference Include="Lib.Harmony.Ref" />', 1, "missing its version"
        )

    def test_other_ways_to_write_a_reference(self):
        self.check(RIMREF.replace("Krafs.Rimworld.Ref", "krafs.rimworld.REF"), 0)
        nested = '<PackageReference Include="Lib.Harmony.Ref"><Version>{}</Version></PackageReference>'
        self.check(nested.format("3.0.0-rc.11"), 0, "lib.harmony.ref 3.0.0-rc.11: m")
        self.check(nested.format("2.4.2"), 1, "lib.harmony.ref is 2.4.2")
        old = '<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003">'
        self.check(RIMREF.replace("5041", "5031"), 1, "1.7.5031", project=old)

    def test_a_package_the_mod_leaves_out_is_allowed(self):
        self.check(RIMREF, 0, "lib.harmony.ref 3.0.0-rc.11: isn't referenced")
        self.check("<!-- none -->", 0, "krafs.rimworld.ref 1.7.5041: isn't referenced")

    def test_no_file_is_a_notice(self):
        self.check(None, 0, "::notice::No Directory.Build.targets")

    def test_invalid_xml_fails(self):
        self.check("<PackageReference>", 1, "This isn't valid XML")

    def test_incomplete_or_unsafe_shared_versions_stop_the_workflow(self):
        for shared in (
            RIMREF,
            HARMONY,
            RIMREF + RIMREF + HARMONY,
            RIMREF + HARMONY.replace("3.0.0-rc.11", ""),
            RIMREF.replace("5041", "5041&#10;OTHER=malicious") + HARMONY,
            HARMONY + "<bad>",
        ):
            with self.subTest(shared):
                self.check(None, 2, "::error::CodeQL.targets", shared=shared)

    def test_workflow_exports_versions_from_the_pinned_source(self):
        root = SCRIPT.parents[2]
        workflow = (root / ".github/workflows/mod.yml").read_text()
        export = 'refversions.py --github-env "$GITHUB_ENV"'
        self.assertIn(export, workflow)
        for name in VERSIONS:
            self.assertNotIn(f"{name}:", workflow)
            self.assertLess(workflow.index(export), workflow.index(f'"${name}"'))
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder, "github-env")
            subprocess.run(
                [sys.executable, "-I", SCRIPT, "--github-env", output],
                cwd=folder,
                capture_output=True,
                check=True,
                timeout=60,
            )
            self.assertEqual(
                {line.split("=")[0] for line in output.read_text().splitlines()},
                set(VERSIONS),
            )


if __name__ == "__main__":
    unittest.main()
