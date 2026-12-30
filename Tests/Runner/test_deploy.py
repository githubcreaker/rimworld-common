"""Check the deploy dispatcher and build boundary without running MSBuild."""

import contextlib
import io
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "Release"))
import bootstrap

MOD = """
[mod]
folder = "Source Mod"
package = "Demo"
package_id = "me.demo"
files = ["About/About.xml", "1.7/Assemblies/Demo.dll"]
"""
BUILD = """
[build]
project = "Code/Demo.csproj"
dll = "1.7/Assemblies/Demo.dll"
command = ["dotnet", "build", "Code/Demo.csproj", "-c", "Release", "-p:Game={rimworld}"]
"""


class Deploy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / "Source Mod"
        self.project = self.root / "Code/Demo.csproj"
        self.about = self.source / "About/About.xml"
        self.settings = self.root / "Tests/Release/release.toml"
        for path in (self.about, self.settings, self.project):
            path.parent.mkdir(parents=True)
        self.about.write_text(
            "<ModMetaData><packageId>me.demo</packageId></ModMetaData>"
        )
        self.settings.write_text(MOD + BUILD)
        self.project.write_text("<Project/>")
        self.install = self.root / "Game"
        self.enterContext(patch.dict(os.environ, RIMWORLD_DIR=str(self.install)))
        self.enterContext(patch.object(sys, "path", sys.path.copy()))
        self.dispatch = runpy.run_path(str(HERE / "run.py"))["main"]
        self.call = self.enterContext(
            patch.object(bootstrap, "run_tool", return_value=0)
        )

    def invoke(self, *args, command="deploy", status=2):
        with (
            contextlib.chdir(self.root),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            result = self.dispatch([command, *args])
        self.assertEqual(result, status, err.getvalue())
        return err.getvalue()

    def test_invalid_project_or_identity_stops_before_build(self):
        self.settings.write_text(MOD)
        self.assertIn("needs a [build]", self.invoke())
        self.settings.write_text(MOD + BUILD)
        self.about.write_text(
            "<ModMetaData><packageId>another.mod</packageId></ModMetaData>"
        )
        self.assertIn("doesn't have package ID me.demo", self.invoke())
        self.about.write_text(
            "<ModMetaData><packageId>me.demo</packageId></ModMetaData>"
        )
        self.project.unlink()
        self.assertIn("missing project", self.invoke())
        self.call.assert_not_called()

    def test_failed_build_cannot_deploy_a_stale_dll(self):
        dll = self.source / "1.7/Assemblies/Demo.dll"
        dll.parent.mkdir(parents=True)
        dll.write_bytes(b"old")
        self.call.return_value = 17
        self.assertIn("Release build failed", self.invoke())
        self.call.assert_called_once_with(
            [
                "dotnet",
                "build",
                "Code/Demo.csproj",
                "-c",
                "Release",
                f"-p:Game={self.install}",
            ]
        )
        self.assertEqual(dll.read_bytes(), b"old")

    def test_link_created_by_build_blocks_mirror_and_rehearsal(self):
        def build(_command):
            (self.source / "link").symlink_to(self.project)
            return 0

        self.call.side_effect = build
        self.assertIn("isn't a plain file", self.invoke())
        self.assertIn("isn't a plain file", self.invoke(command="test-deploy"))
        self.call.assert_called_once()

    def test_mirror_uses_selected_destination_and_returns_msbuild_status(self):
        for args, mods, name in (
            ([], self.install / "RimWorld.app/Mods", "Demo"),
            (
                ["--mods", "My Mods", "--name", "Test copy"],
                self.root / "My Mods",
                "Test copy",
            ),
        ):
            with self.subTest(args=args):
                self.call.reset_mock()
                self.call.side_effect = [0, 9]
                self.invoke(*args, status=9)
                self.assertEqual(self.call.call_count, 2)
                build, mirror = (call.args[0] for call in self.call.call_args_list)
                self.assertEqual(build[:2], ["dotnet", "build"])
                self.assertEqual(mirror[:3], ["dotnet", "msbuild", str(self.project)])
                for arg in (
                    "-t:RimWorldCommonDeploy",
                    "-p:DeployToRimWorld=false",
                    "-p:Configuration=Release",
                    f"-p:CustomAfterMicrosoftCommonTargets={HERE / 'Deploy/RimWorld.targets'}",
                    f"-p:RWSource={self.source}",
                    "-p:RWDll=1.7/Assemblies/Demo.dll",
                    f"-p:RWFolderName={name}",
                    f"-p:RWModsDir={mods}",
                ):
                    self.assertIn(arg, mirror)

    def test_rehearsal_only_runs_the_temporary_copy_suite(self):
        self.call.return_value = 7
        self.invoke(command="test-deploy", status=7)
        self.call.assert_called_once()
        self.assertEqual(
            self.call.call_args.args[0],
            [
                "bash",
                str(HERE / "Deploy/run.sh"),
                "Source Mod",
                "Demo",
                "Code/Demo.csproj",
                "1.7/Assemblies/Demo.dll",
                str(HERE / "Deploy/RimWorld.targets"),
            ],
        )

    def test_direct_rehearsal_runs_both_paths_and_keeps_either_failure(self):
        target = self.root / "Tests/Deploy/RimWorld.targets"
        target.parent.mkdir()
        shutil.copyfile(HERE / "Deploy/RimWorld.targets", target)
        self.project.write_text(
            '<Project><Import Project="../Tests/Deploy/RimWorld.targets" /></Project>'
        )
        for shared, direct in ((0, 0), (7, 0), (0, 8)):
            with self.subTest(shared=shared, direct=direct):
                self.call.reset_mock()
                self.call.side_effect = [shared, direct]
                with patch.dict(
                    os.environ,
                    RIMWORLDMODSDIR="/real",
                    RWModsDir="/real",
                    RimWorldModFolderName="Live",
                ):
                    self.invoke(command="test-deploy", status=shared or direct)
                first, second = (item.args[0] for item in self.call.call_args_list)
                self.assertEqual(first[-1], str(HERE / "Deploy/RimWorld.targets"))
                self.assertEqual(second, [*first, "direct"])
                for item in self.call.call_args_list:
                    env = item.kwargs["env"]
                    self.assertNotIn("RIMWORLDMODSDIR", env)
                    self.assertNotIn("RWModsDir", env)
                    self.assertNotIn("RimWorldModFolderName", env)
                    self.assertEqual(env["PATH"], os.environ["PATH"])

    def test_rehearsal_never_substitutes_a_different_target(self):
        target = self.root / "Tests/Deploy/RimWorld.targets"
        target.parent.mkdir()
        self.project.write_text(
            '<Project><Import Project="../Tests/Deploy/RimWorld.targets" /></Project>'
        )
        self.assertIn("missing or differs", self.invoke(command="test-deploy"))
        target.symlink_to(HERE / "Deploy/RimWorld.targets")
        self.assertIn("regular file", self.invoke(command="test-deploy"))
        target.unlink()
        target.write_text("<Project/>")
        self.assertIn("missing or differs", self.invoke(command="test-deploy"))
        self.project.write_text("<Project/>")
        self.assertIn("must import", self.invoke(command="test-deploy"))
        self.call.assert_not_called()

    def mirror(self, *args):
        """The mirror command a deploy with these options runs, after a build that passes."""
        self.call.reset_mock()
        self.invoke(*args, status=0)
        return self.call.call_args_list[1].args[0]

    def test_characters_msbuild_reads_in_a_property_reach_it_as_text(self):
        mods = self.root / "50%20off, a;b"
        mirror = self.mirror("--mods", str(mods))
        self.assertIn(
            f"-p:RWModsDir={self.root}/50%2520off%2C a%3Bb",
            mirror,
        )
        self.assertIn("-p:RWFolderName=Demo", mirror)

    @unittest.skipUnless(shutil.which("dotnet"), "needs the .NET SDK")
    def test_msbuild_reads_every_property_as_given(self):
        odd = self.root / "50%20off, a;b's (c)"
        self.project.write_text(
            """<Project>
  <Target Name="RimWorldCommonDeploy">
    <Message Importance="high" Text="[$(RWModsDir)] [$(RWFolderName)] [$(Configuration)]" />
  </Target>
</Project>"""
        )
        run = subprocess.run(
            [*self.mirror("--mods", str(odd)), "-verbosity:minimal"],
            check=True,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        self.assertIn(f"[{odd}] [Demo] [Release]", run.stdout)

    def test_a_stop_ends_the_deploy_with_the_signal_s_status(self):
        for status in (129, 130, 143):
            for command in ("deploy", "test-deploy"):
                with self.subTest(status=status, command=command):
                    self.call.reset_mock()
                    self.call.return_value = status
                    # No deploy after a stopped build, and no error message.
                    self.assertEqual(self.invoke(command=command, status=status), "")
                    self.call.assert_called_once()

    def test_errors_name_the_options_the_command_takes(self):
        target = ET.parse(HERE / "Deploy/RimWorld.targets")
        errors = [error.get("Text") or "" for error in target.iter("Error")]
        self.assertGreater(len(errors), 5)
        for text in errors:
            self.assertNotIn("-p:", text)
        self.assertTrue(any("--name" in text for text in errors))
        self.assertTrue(any("--mods" in text for text in errors))
