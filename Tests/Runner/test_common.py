"""The shared command and runner work with a fourth, made-up mod, without a game, Steam or .NET."""

import contextlib
import dataclasses
import errno
import fcntl
import importlib.util
import io
import json
import os
import py_compile
import re
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path, PureWindowsPath
from unittest.mock import MagicMock, Mock, patch

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE / sub) for sub in ("Release", "InGame", "Runner")]
import logs
import pinned
import plan
import recovery
import release
import runner
import saves
import session
import smoke
import validate
import workshop
from test_release import (
    ABOUT,
    DECLARATIONS,
    MINIMAL,
    PNG,
    SharedRelease,
    common_checkout,
    evaluated_properties,
    git,
    repository,
)

SETTINGS = """
[mod]
folder = "Mod"
package = "Demo"
package_id = "me.demo"
files = ["1.7/Assemblies/Demo.dll", "About/About.xml"]
[build]
project = "Source/Demo.csproj"
dll = "1.7/Assemblies/Demo.dll"
command = ["dotnet","build"]
[tests]
runner = ["{python}", "-I", "{common}/run.py", "game"]
runner_mods = ["demo.harness", "someone.addon"]
scenarios = ["save", "load"]
without_mod = ["load"]
[tests.configs]
core = []
all = ["Biotech"]
[[tests.groups]]
name = "demo"
configs = ["core","all"]
"""

PROFILE = """
prefix = "DE"
mod_folder = "DETest_Demo"
dll_field = "demo"
settings = "DemoSettings"
[local]
DETest_Harness = "Harness"
[workshop]
"someone.addon" = "111"
[defaults]
mods = ["$extras", "$mod", "demo.harness"]
[scenario.load]
parent = "save"
mods = ["$extras", "demo.harness"]
need_pass = true
quick = false
"""
INFO = "2026-12-01 12:34:56.000  INFO [Verse] "
ERROR = "2026-12-01 12:34:56.000 ERROR [Verse] "
WARN = "2026-12-01 12:34:56.000  WARN [Verse] "
MISSING = "Object with load ID Thing_Human4415 is referenced (xml node name: otherPawn) but is not deep-saved."


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def make_mod(folder, pid):
    write(
        folder / "About/About.xml",
        f"<ModMetaData><packageId>{pid}</packageId></ModMetaData>",
    )


class Fingerprint(unittest.TestCase):
    def test_pin_covers_the_vale_wrapper_and_comment_parser(self):
        hashes = release.common_hashes()
        self.assertIn("Release/prose.py", hashes)
        self.assertIn("Release/csharp_comments.py", hashes)

    def test_pin_covers_shared_harness_source(self):
        self.assertIn("InGame/TestWorldIdeos.cs", release.common_hashes())

    def test_cache_location_respects_platform_and_overrides(self):
        home = Path("/home/test")
        for platform, env, expected in (
            (
                "darwin",
                {"XDG_CACHE_HOME": "/xdg"},
                home / "Library/Caches/rimworld-common",
            ),
            ("linux", {}, home / ".cache/rimworld-common"),
            ("linux", {"XDG_CACHE_HOME": "/xdg"}, Path("/xdg/rimworld-common")),
            ("darwin", {"RIMWORLD_COMMON_CACHE": "/override"}, Path("/override")),
        ):
            with (
                self.subTest(platform=platform, env=env),
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "platform", platform),
                patch.object(Path, "home", return_value=home),
            ):
                self.assertEqual(pinned.cache_root(), expected)

    def test_names_use_git_separators_even_on_windows(self):
        module = Mock()
        module.name = "runner.py"
        module.suffix = ".py"
        module.relative_to.return_value = PureWindowsPath("InGame", "runner.py")
        module.read_bytes.return_value = b"example"
        with patch.object(Path, "iterdir", side_effect=[[], [], [module], []]):
            self.assertEqual(list(release.common_hashes()), ["InGame/runner.py"])


class External(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "repo with spaces"
        self.root.mkdir()
        self.out = self.root.parent / "output"
        self.cache = self.root.parent / "shared cache"
        self.clones = self.root.parent / "clones"
        self.common = self.root.parent / "rimworld-common"
        self.revision = common_checkout(self.common)
        self.tool = self.common / "Tests/run.py"
        self.pin = subprocess.check_output(
            [sys.executable, "-I", self.tool, "fingerprint"]
        )
        self.assertTrue(self.pin.startswith(f"# commit {self.revision}\n".encode()))

    def cli(self, *args):
        self.clones.mkdir(exist_ok=True)
        return subprocess.run(
            [
                sys.executable,
                "-I",
                str(self.tool),
                "--repo",
                str(self.root),
                "release",
                *args,
            ],
            cwd=self.root.parent,
            env=dict(
                os.environ,
                RIMWORLD_DIR=str(self.root / "no-game"),
                RIMWORLD_COMMON_CACHE=str(self.cache),
                TMPDIR=str(self.clones),
            ),
            capture_output=True,
            text=True,
            check=False,
        )

    def prepare(self, pin, extra_settings="", *, current_release=False):
        if current_release:
            # Opt in only for tests using one pin. The game runner can be a
            # stand-in, so .coveragerc maps only the verified Release subtree.
            tools = self.common / "Tests"
            self.assertEqual(pin, release.fingerprint(tools).encode())

            def release_hashes(folder):
                return {
                    name: digest
                    for name, digest in release.common_hashes(folder).items()
                    if name.startswith("Release/")
                }

            self.assertEqual(release_hashes(tools), release_hashes(HERE))
            self.clones = self.root.parent / "current-release-modules"
        settings = (
            MINIMAL.replace(
                '["About/About.xml"]', '["About/About.xml", "About/Preview.png"]'
            )
            + DECLARATIONS
            + extra_settings
        )
        files = {
            release.SETTINGS: settings.encode(),
            "Example/About/About.xml": ABOUT.format(version="1.0.0").encode(),
            "Example/About/Preview.png": PNG,
            "CHANGELOG.md": b"# Changelog\n\n## 1.0.0\n\n- First.\n",
        }
        if pin:
            files[release.LOCK] = pin
        repository(self.root, files)

    def test_external_tool_commit_and_verify(self):
        self.prepare(self.pin)
        (self.root / release.SETTINGS).write_text("broken")
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn(f"Using pinned rimworld-common {self.revision}", done.stdout)
        self.assertFalse(self.cache.exists())
        self.assertNotEqual(self.cli("check", "--worktree").returncode, 0)
        report = self.out / release.REPORT
        git(self.root, "tag", "-a", "-m", "Test release", "v1.0.0")
        self.assertEqual(self.cli("verify", "--report", str(report)).returncode, 0)
        data = json.loads(report.read_text())
        self.assertEqual(data["common_commit"], self.revision)
        report.write_text(json.dumps(dict(data, common_commit="1" * 40)))
        self.assertEqual(self.cli("verify", "--report", str(report)).returncode, 1)
        data["tool_sha256"].pop("InGame/logs.py")
        report.write_text(json.dumps(data))
        self.assertEqual(self.cli("verify", "--report", str(report)).returncode, 1)

    def test_verify_rejects_malformed_version_even_when_committed_metadata_agrees(self):
        self.prepare(self.pin)
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        path = self.out / release.REPORT
        report = json.loads(path.read_text())
        write(self.root / "Example/About/About.xml", ABOUT.format(version="1.0"))
        git(self.root, "commit", "-am", "Incomplete mod version")
        git(self.root, "tag", "-a", "-m", "Test", "v1.0")
        report.update(
            commit=git(self.root, "rev-parse", "HEAD"), tag="v1.0", version="1.0"
        )
        path.write_text(json.dumps(report))
        done = self.cli("verify", "--report", str(path))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(
            "cannot verify report version '1.0' against modVersion 1.0", done.stdout
        )

    def test_verify_rejects_a_consistently_relabeled_download(self):
        self.prepare(self.pin)
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        path = self.out / release.REPORT
        report = json.loads(path.read_text())
        package = report["package"]
        old, new = package["zip"], "Example-1.0.1.zip"
        (self.out / old).rename(self.out / new)
        (self.out / f"{old}.sha256").unlink()
        (self.out / f"{new}.sha256").write_text(f"{package['zip_sha256']}  {new}\n")
        package["zip"] = new
        report.update(version="1.0.1", tag="v1.0.1")
        path.write_text(json.dumps(report))
        git(self.root, "tag", "-a", "-m", "Wrong version", "v1.0.1")
        # Even the working tree agrees. Only the committed metadata says 1.0.0.
        write(self.root / "Example/About/About.xml", ABOUT.format(version="1.0.1"))
        done = self.cli("verify", "--report", str(path))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("About/About.xml", done.stdout)
        self.assertIn("modVersion 1.0.0", done.stdout)
        self.assertIn("1.0.1", done.stdout)
        self.assertNotIn("PASSED:", done.stdout)
        self.assertNotIn("Traceback", done.stderr)

    def test_verify_requires_the_committed_manual_checks_and_game_reminder(self):
        checks = ["Review the preview.", "Review the changelog."]
        self.prepare(self.pin, f"\n[release]\nmanual_checks = {json.dumps(checks)}\n")
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        git(self.root, "tag", "-a", "-m", "Test release", "v1.0.0")
        path = self.out / release.REPORT
        report = json.loads(path.read_text())
        expected = report.pop("manual_checks")
        self.assertEqual(expected[:-1], checks)
        self.assertIn("load the download in RimWorld", expected[-1])
        # Later edits to the mod's instructions have no bearing on the tag.
        write(self.root / release.SETTINGS, "broken")
        done = self.cli("verify", "--report", str(path))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        for check in expected:
            self.assertIn(check, done.stdout)
        for changed in (
            None,
            [],
            checks,
            expected[1:],
            [*reversed(checks), expected[-1]],
            ["Unrelated instruction.", *expected[1:]],
            [*expected, "Extra."],
        ):
            with self.subTest(checks=changed):
                data = (
                    report if changed is None else dict(report, manual_checks=changed)
                )
                path.write_text(json.dumps(data))
                done = self.cli("verify", "--report", str(path))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("manual checks", done.stdout)
                self.assertNotIn("PASSED:", done.stdout)
                self.assertNotIn("Traceback", done.stderr)

    def test_snapshot_verification_diagnoses_the_ineligible_source(self):
        self.prepare(self.pin, current_release=True)
        done = self.cli("qualify", "--worktree", "--out", str(self.out))
        self.assertEqual(done.returncode, 1, done.stdout)
        done = self.cli("verify", "--report", str(self.out / release.REPORT))
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn("working-tree snapshot", done.stdout)
        self.assertNotIn("fatal:", done.stdout + done.stderr)

    def test_qualification_with_workshop_inputs_and_rejection_reasons(self):
        self.prepare(
            self.pin,
            """
[tests]
runner = ["{python}", "Tests/probe.py", "{common}"]
scenarios = ["main"]
[tests.configs]
core = []
[[tests.groups]]
name = "baseline"
configs = ["core"]
[[tests.groups]]
name = "compat"
configs = ["core"]
mods = [{workshop_id="111", package_id="extra.mod", name="Extra"}]
""",
            current_release=True,
        )
        write(
            self.root / "Tests/probe.py",
            r"""
import os, sys
from pathlib import Path

work = Path(sys.argv[sys.argv.index("--work") + 1])
results = work / "results"
results.mkdir()
mods = "ludeon.rimworld,someone.example"
mode = os.environ["PROBE_MODE"]
if "--with-mod" in sys.argv:
    mods += ",extra.mod"
    folder = Path(sys.argv[sys.argv.index("--with-mod") + 1])
    if mode == "workshop":
        (folder / "updated").touch()
    if mode == "game":
        version = Path(os.environ["RIMWORLD_DIR"]) / "RimWorld.app/Version.txt"
        version.parent.mkdir(parents=True)
        version.write_text("1.7.9999")
    if mode == "tools":
        # Only the temporary qualification clone should see this file.
        (Path(sys.argv[1]) / "InGame/probe.py").touch()
(results / "outcomes.tsv").write_text(
    "config\tscenario\toutcome\tchecks\tearly_errors\tmods\tskipped\tproblems\n"
    f"core\tmain\tPASSED\t1\t0\t{mods}\t\t\n"
)
sys.exit(int(mode == "failed"))
""",
        )
        git(self.root, "add", "Tests/probe.py")
        git(self.root, "commit", "-m", "Exercise Workshop group")
        git(self.root, "tag", "-a", "-m", "Test", "v1.0.0")
        items = self.root.parent / "workshop"
        make_mod(items / "111", "extra.mod")
        for mode, message in (
            ("success", ""),
            ("partial", "groups didn't run"),
            ("failed", "runner exited with 1"),
            ("workshop", "changed on disk"),
            ("game", "Harmony or the tools changed"),
            ("tools", "shared tools changed"),
        ):
            with self.subTest(mode=mode), patch.dict(os.environ, PROBE_MODE=mode):
                out = self.out / mode
                more = ["--only", "baseline"] if mode == "partial" else []
                done = self.cli(
                    "qualify", "--workshop", str(items), "--out", str(out), *more
                )
                self.assertEqual(
                    done.returncode, int(bool(message)), done.stdout + done.stderr
                )
                path = out / release.REPORT
                data = json.loads(path.read_text())
                self.assertIn(message, str(data["not_eligible_because"]))
                self.assertFalse((self.common / "Tests/InGame/probe.py").exists())
                if mode in ("success", "failed"):
                    if mode == "failed":
                        path.write_text(json.dumps(dict(data, eligible="false")))
                    result = self.cli("verify", "--report", str(path))
                    self.assertEqual(
                        result.returncode, int(bool(message)), result.stdout
                    )

    def test_verify_workshop_update_requires_committed_id_in_staging(self):
        self.prepare(self.pin)
        settings = self.root / release.SETTINGS
        write(
            settings,
            settings.read_text().replace("[mod]", '[mod]\nworkshop_id = "111"'),
        )
        write(self.root / "Example" / release.WORKSHOP_ID, "111\n")
        git(self.root, "add", "Example/" + release.WORKSHOP_ID)
        git(self.root, "commit", "-am", "Record first publication")
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stdout)
        git(self.root, "tag", "-a", "-m", "Update", "v1.0.0")
        staging = self.out / "upload"
        shutil.copytree(self.out / "extracted/Example", staging)
        for item, expected in ((None, 1), ("222", 1), ("111", 0)):
            with self.subTest(item=item):
                if item:
                    write(staging / release.WORKSHOP_ID, item + "\n")
                done = self.cli(
                    "verify",
                    "--report",
                    str(self.out / release.REPORT),
                    "--staging",
                    str(staging),
                )
                self.assertEqual(done.returncode, expected, done.stdout + done.stderr)

    def test_missing_pin_cannot_publish(self):
        self.prepare(None)
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        report = json.loads((self.out / release.REPORT).read_text())
        self.assertEqual(report["config"], release.SETTINGS)
        self.assertEqual(report["common_commit"], self.revision)
        self.assertEqual(report["tool_sha256"], release.common_hashes())
        self.assertFalse(report["eligible"])
        self.assertEqual(
            report["not_eligible_because"],
            [f"the commit has no {release.LOCK} pin for rimworld-common"],
        )

    def test_worktree_pin_selection_matches_the_files_in_a_snapshot(self):
        self.prepare(None)
        args = Mock(command="check", worktree=True)
        self.assertIsNone(pinned.selected_pin(self.root, args))
        pin = self.root / release.LOCK
        pin.write_bytes(self.pin)
        self.assertEqual(pinned.selected_pin(self.root, args), self.pin)
        write(self.root / ".gitignore", release.LOCK + "\n")
        self.assertIsNone(pinned.selected_pin(self.root, args))
        git(self.root, "add", "--force", release.LOCK)
        self.assertEqual(pinned.selected_pin(self.root, args), self.pin)

    def test_wrong_pin_stops_check(self):
        self.prepare(b"stale")
        (self.root / release.LOCK).write_bytes(self.pin)
        done = self.cli("check")
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("differs from the shared tools", done.stdout)
        self.assertEqual(self.cli("check", "--worktree").returncode, 0)

    def test_pinned_commit_even_if_the_current_tools_have_identical_hashes(self):
        self.prepare(self.pin)
        git(self.common, "commit", "--allow-empty", "-m", "Another revision")
        current = git(self.common, "rev-parse", "HEAD")
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        cached = self.cache / self.revision
        self.assertEqual(git(cached, "rev-parse", "HEAD"), self.revision)
        self.assertEqual(git(self.common, "rev-parse", "HEAD"), current)
        report = self.out / release.REPORT
        self.assertEqual(json.loads(report.read_text())["common_commit"], self.revision)
        git(self.root, "tag", "-a", "-m", "Test release", "v1.0.0")
        write(self.root / release.LOCK, "bogus")
        git(self.root, "commit", "-am", "Different mod revision")
        identity = cached.stat().st_ino
        for args in (
            ("verify", "--report", str(report)),
            ("check", "--commit", "v1.0.0"),
        ):
            done = self.cli(*args)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn(self.revision, done.stdout)
            self.assertEqual(cached.stat().st_ino, identity)
        self.assertNotEqual(self.cli("check").returncode, 0)

    def test_published_pin_from_before_the_launcher(self):
        if (
            not release.common_revision()
            or git(HERE.parent, "rev-parse", "--is-shallow-repository") == "true"
        ):
            self.skipTest("Needs rimworld-common history, available in CI")
        pin = (HERE / "Runner/fixtures/bd3d46b.sha256").read_bytes()
        revision = pin.splitlines()[0].split()[-1].decode()
        self.prepare(pin)
        self.cache.mkdir()
        release.clone(HERE.parent, revision, self.cache / revision)
        done = self.cli("check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(revision, done.stdout)

    def test_child_gets_one_resolved_commit_and_keeps_other_options(self):
        base = ["qualify", "--out", "dir with spaces", "--only=one", "--only", "two"]
        for source in ([], ["--commit", "main"], ["--commit=main"], ["--com", "main"]):
            with self.subTest(source=source):
                args = Mock(command="qualify", worktree=False, commit=self.revision)
                self.assertEqual(
                    pinned.child_argv(args, base + source),
                    base + ["--commit", self.revision],
                )

    def test_nested_isolated_runner_leaves_cached_checkout_untouched(self):
        # Exercise the real qualify -> python -I run.py game invocation.
        write(
            self.common / "Tests/InGame/runner.py",
            r"""
from pathlib import Path
import release

def main(args):
    results = Path(args[args.index("--work") + 1]) / "results"
    results.mkdir()
    row = "core\tmain\tPASSED\t1\t0\tludeon.rimworld,someone.example\t\t\n"
    (results / "outcomes.tsv").write_text(release.OUTCOMES_HEADER + "\n" + row)
    header = "\t".join((*release.MOD_FIELDS, "status"))
    (results / "mods.tsv").write_text(
        f"{header}\nludeon.rimworld\tsteam 294100\t1.7\t\t\t{'c' * 64}\t\n"
    )
    (results / "processes.json").write_text('[{"config":"core","scenarios":["main"]}]')
    return 0
""",
        )
        git(self.common, "commit", "-am", "Use a stand-in game")
        revision = git(self.common, "rev-parse", "HEAD")
        pin = subprocess.check_output([sys.executable, "-I", self.tool, "fingerprint"])
        self.prepare(
            pin,
            """
[tests]
runner = ["{python}", "-I", "{common}/run.py", "game"]
scenarios = ["main"]
[tests.configs]
core = []
[[tests.groups]]
name = "demo"
configs = ["core"]
""",
            current_release=True,
        )
        git(self.common, "commit", "--allow-empty", "-m", "Next revision")
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("=== Tests: demo", done.stdout)
        cached = self.cache / revision
        self.assertTrue(cached.is_dir())
        self.assertFalse(list(cached.rglob("__pycache__")))
        git(self.root, "tag", "-a", "-m", "Test release", "v1.0.0")
        report = self.out / release.REPORT
        self.assertEqual(self.cli("verify", "--report", str(report)).returncode, 0)
        data = json.loads(report.read_text())
        self.assertEqual(data["manual_checks"], [])
        report.write_text(
            json.dumps({k: v for k, v in data.items() if k != "manual_checks"})
        )
        done = self.cli("verify", "--report", str(report))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("manual checks", done.stdout)
        entry = data["tests"]["demo"]
        self.assertEqual(entry["process_mode"], "batch")
        self.assertEqual(entry["processes"], 1)
        self.assertEqual(entry["shared"], [])
        for bad, reason in (
            ({}, "doesn't cover exactly the configured test groups"),
            ({"demo": dict(entry, exit=1)}, "demo: missing or unsuccessful group"),
            (
                {"demo": dict(entry, problems=["failure"])},
                "demo: missing or unsuccessful group",
            ),
            ({"demo": dict(entry, runs=[])}, "demo: archived results disagree"),
            ({"demo": dict(entry, processes=9)}, "demo: archived processes disagree"),
            (
                {"demo": dict(entry, processes=True)},
                "demo: archived processes disagree",
            ),
            (
                {"demo": dict(entry, shared=["main"])},
                "demo: archived processes disagree",
            ),
        ):
            with self.subTest(groups=bad):
                report.write_text(json.dumps(dict(data, tests=bad)))
                done = self.cli("verify", "--report", str(report))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(reason, done.stdout, done.stdout + done.stderr)
                self.assertNotIn("Traceback", done.stderr)
        report.write_text(json.dumps(data))
        results = self.out / "tests/demo/results"
        (results / "outcomes.tsv").write_text(release.OUTCOMES_HEADER + "\n")
        done = self.cli("verify", "--report", str(report))
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("no result for core main", done.stdout)

    def test_bytecode_from_an_older_cached_run_is_never_imported(self):
        self.prepare(self.pin)
        git(self.common, "commit", "--allow-empty", "-m", "Next revision")
        self.assertEqual(self.cli("check").returncode, 0)
        module = self.cache / self.revision / "Tests/Release/release.py"
        bytecode = importlib.util.cache_from_source(str(module))
        old = self.root.parent / "old.py"
        write(old, 'raise SystemExit("loaded stale bytecode")')
        py_compile.compile(
            str(old),
            cfile=bytecode,
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
        )
        done = self.cli("check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(Path(bytecode).is_file())

    def test_dirty_development_checkout_is_preserved_and_cannot_be_pinned(self):
        self.prepare(self.pin)
        self.tool.write_text(self.tool.read_text() + "\n# changed\n")
        done = self.cli("check", "--worktree")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(self.revision, done.stdout)
        self.assertTrue(self.tool.read_text().endswith("# changed\n"))
        done = subprocess.run(
            [sys.executable, "-I", self.tool, "fingerprint"],
            check=False,
            capture_output=True,
        )
        self.assertEqual(done.returncode, 2)
        self.assertFalse(done.stdout)

    def test_pin_is_taken_from_selected_source_and_checked_in_full(self):
        self.prepare(self.pin)
        old = git(self.root, "rev-parse", "HEAD")
        write(self.common / "Tests/Release/README.md", "A documentation-only change")
        git(self.common, "add", "Tests/Release/README.md")
        git(self.common, "commit", "-m", "New common")
        current = subprocess.check_output(
            [sys.executable, "-I", self.tool, "fingerprint"]
        )
        (self.root / release.LOCK).write_bytes(current)
        git(self.root, "commit", "-am", "New mod")
        (self.root / release.LOCK).write_bytes(self.pin + b"unexpected\n")
        self.assertEqual(self.cli("check").returncode, 0)
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.cli("check", "--worktree").returncode, 1)
        self.assertFalse((self.cache / self.revision).exists())
        self.assertEqual(self.cli("check", "--commit", old).returncode, 0)
        self.assertEqual(self.cli("check", "--worktree").returncode, 1)

    def pin_changed_tools(self, name, old, new):
        """Commit a change to one shared tool and pin that revision in the mod."""
        path = self.common / "Tests/Release" / name
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))
        git(self.common, "commit", "-am", "Change a tool")
        pin = subprocess.check_output([sys.executable, "-I", self.tool, "fingerprint"])
        (self.root / release.LOCK).write_bytes(pin)
        git(self.root, "commit", "-am", "Update the pin")
        git(self.common, "commit", "--allow-empty", "-m", "Next revision")
        return pin.split()[2].decode()

    def test_several_reports_use_the_tools_the_tag_pins(self):
        # The first report's tools are from before verify took several.
        self.prepare(self.pin)
        reports = [self.out / name for name in ("one", "two")]
        done = self.cli("qualify", "--out", str(reports[0]))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        newer = self.pin_changed_tools(
            "release.py", "by {len(reports)} report(s)", "by the newer tools"
        )
        done = self.cli("qualify", "--out", str(reports[1]))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        git(self.root, "tag", "-a", "-m", "Test release", "v1.0.0")
        args = [a for out in reports for a in ("--report", str(out / release.REPORT))]
        done = self.cli("verify", *args)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"Using pinned rimworld-common {newer}", done.stdout)
        self.assertIn("by the newer tools", done.stdout)
        # One report alone still gets the tools of its own commit.
        done = self.cli("verify", *args[:2])
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(f"Using pinned rimworld-common {self.revision}", done.stdout)
        self.assertIn("the tag v1.0.0 points to", done.stdout)
        # With a file of causes even one report is judged for the tag.
        causes = self.root.parent / "causes.toml"
        causes.write_text("")
        done = self.cli("verify", *args[:2], "--explained", str(causes))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("by the newer tools", done.stdout)
        git(self.root, "tag", "-d", "v1.0.0")
        done = self.cli("verify", *args)
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("there is no tag v1.0.0", done.stdout)

    def test_several_reports_need_tools_that_take_them(self):
        self.prepare(self.pin)
        done = self.cli("qualify", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        older = self.pin_changed_tools("release.py", '"--explained"', '"--older"')
        git(self.root, "tag", "-a", "-m", "Test release", "v1.0.0")
        report = str(self.out / release.REPORT)
        done = self.cli("verify", "--report", report, "--report", report)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(f"revision {older}: it can't verify several reports", done.stdout)
        self.assertNotIn("PASSED:", done.stdout)

    def test_verify_rejects_invalid_commit_before_selecting_tools(self):
        self.prepare(self.pin)
        report = self.root.parent / "report.json"
        report.write_text("{")
        done = self.cli("verify", "--report", str(report))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("isn't a report qualify wrote", done.stdout)
        for commit in (None, 123, "HEAD", self.revision[:12], "g" * 40):
            with self.subTest(commit=commit):
                report.write_text(json.dumps({"commit": commit}))
                done = self.cli("verify", "--report", str(report))
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn("does not name a full mod commit", done.stdout)
        self.assertFalse(self.cache.exists())

    def test_matching_revision_cannot_hide_an_incorrect_worktree_pin(self):
        self.prepare(self.pin)
        pin = self.root / release.LOCK
        header, first, rest = self.pin.split(b"\n", 2)
        pin.write_bytes(header + b"\n" + b"0" * 64 + first[64:] + b"\n" + rest)
        done = self.cli("check", "--worktree")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(f"differs from the shared tools at {self.revision}", done.stdout)
        self.assertFalse(self.cache.exists())
        # The committed pin still matches. A directory must not disable pinning.
        self.assertEqual(self.cli("check").returncode, 0)
        pin.unlink()
        pin.mkdir()
        done = self.cli("check", "--worktree")
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("must be a regular file", done.stdout)
        self.assertTrue(pin.is_dir())

    def test_linked_pin_is_rejected_in_worktree_and_commit(self):
        self.prepare(self.pin)
        pin = self.root / release.LOCK
        target = pin.rename(pin.with_name("other.sha256"))
        pin.symlink_to(target.name)
        git(self.root, "add", release.LOCK, str(target))
        git(self.root, "commit", "-m", "Replace the pin with a link")
        for args, reason in (
            (["--worktree"], "Refusing a linked"),
            ([], "must be a regular file at"),
        ):
            with self.subTest(args=args):
                done = self.cli("check", *args)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn(reason, done.stdout)
                self.assertIn(release.LOCK, done.stdout)
        self.assertEqual(target.read_bytes(), self.pin)

    def test_cache_refuses_redirects_and_untracked_modules(self):
        self.prepare(self.pin)
        git(self.common, "commit", "--allow-empty", "-m", "Next revision")
        self.assertEqual(self.cli("check").returncode, 0)
        cached = self.cache / self.revision
        original = cached.rename(self.cache / "original")
        cached.symlink_to(original, target_is_directory=True)
        done = self.cli("check")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("Invalid cached checkout", done.stdout)
        self.assertTrue(cached.is_symlink())
        cached.unlink()
        original.rename(cached)
        extra = cached / "Tests/Release/untracked.py"
        write(extra, "# local change")
        done = self.cli("check")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("Unexpected files under", done.stdout)
        self.assertEqual(extra.read_text(), "# local change")
        extra.unlink()
        self.assertEqual(self.cli("check").returncode, 0)

    def cache_race(self, winner):
        # Publish a competing checkout at exactly the point our rename would run.
        target = self.cache / self.revision
        rename = Path.rename

        def collide(staged, destination):
            self.assertEqual(destination, target)
            self.assertTrue((staged / "Tests/run.py").is_file())
            if winner is None:
                raise PermissionError("cannot publish checkout")
            rename(winner, destination)
            raise FileExistsError("published concurrently")

        with (
            patch.object(pinned, "cache_root", return_value=self.cache),
            patch.object(release, "COMMON", self.common / "Tests"),
            patch.object(Path, "rename", collide),
        ):
            return pinned.checkout(self.revision, self.pin)

    def test_cache_uses_the_winning_checkout_only_after_validation(self):
        winner = self.root.parent / "winner"
        release.clone(self.common, self.revision, winner)
        identity = winner.stat().st_ino
        result = self.cache_race(winner)
        self.assertEqual(result, self.cache / self.revision)
        self.assertEqual(result.stat().st_ino, identity)
        self.assertEqual(list(self.cache.iterdir()), [result])

    def test_cache_rejects_a_modified_winner_without_replacing_it(self):
        winner = self.root.parent / "winner"
        release.clone(self.common, self.revision, winner)
        write(winner / "Tests/run.py", "modified")
        with self.assertRaisesRegex(release.Failure, "uncommitted changes"):
            self.cache_race(winner)
        self.assertEqual(
            (self.cache / self.revision / "Tests/run.py").read_text(), "modified"
        )

    def test_cache_propagates_rename_failure_without_a_winner(self):
        with self.assertRaisesRegex(PermissionError, "cannot publish checkout"):
            self.cache_race(None)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_cached_code_is_verified_before_it_can_execute(self):
        self.prepare(self.pin)
        git(self.common, "commit", "--allow-empty", "-m", "Another revision")
        self.assertEqual(self.cli("check").returncode, 0)
        cached = self.cache / self.revision
        tool = cached / "Tests/run.py"
        write(tool, 'raise SystemExit("executed altered code")')
        bad = self.cli("check")
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertNotIn("executed altered code", bad.stderr)
        self.assertIn("uncommitted changes", bad.stdout)
        self.assertIn("altered code", tool.read_text())

    def test_unavailable_commit_never_falls_back_to_local_tools(self):
        missing = "f" * 40
        self.prepare(self.pin.replace(self.revision.encode(), missing.encode()))
        git(self.common, "remote", "add", "origin", str(self.root.parent / "missing"))
        done = self.cli("check")
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn(missing, done.stdout)
        self.assertFalse((self.cache / missing).exists())

    def test_missing_local_revision_is_fetched_only_into_cache(self):
        remote = self.root.parent / "remote"
        git(self.common, "clone", "--quiet", str(self.common), str(remote))
        git(remote, "commit", "--allow-empty", "-m", "Remote revision")
        revision = git(remote, "rev-parse", "HEAD")
        git(self.common, "remote", "add", "origin", str(remote))
        self.prepare(self.pin.replace(self.revision.encode(), revision.encode()))
        done = self.cli("check")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(git(self.cache / revision, "rev-parse", "HEAD"), revision)
        self.assertEqual(git(self.common, "rev-list", "--all"), self.revision)


def paired_profile(controls="", *, alt=False, hooks=None):
    """The demo profile with save and load declared as a pair and a one-second exit grace."""
    profile = PROFILE.partition("[scenario.load]")[0].replace(
        'settings = "DemoSettings"', "exit_grace = 1"
    )
    if alt:
        profile = 'log_format = "test"\n' + profile
    if hooks:
        profile = 'hooks = "hooks.py"\n' + profile
    return profile + (
        '[scenario.load]\nparent = "save"\nquick = false\n[[batch]]\nscenarios = ["save", "load"]\n'
        + controls
    )


class RunnerFixture(unittest.TestCase):
    repo_path = "repo"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / self.repo_path
        self.work = self.root / "work"
        self.install = self.root / "RimWorld"
        self.mods = self.install / "RimWorld.app/Mods"
        self.logs = self.root / "Logs"
        self.mods.mkdir(parents=True)
        write(self.install / "RimWorld.app/Contents/MacOS/RimWorld", "")
        (self.install / "RimWorld.app/Data/Core").mkdir(parents=True)
        write(self.logs / "Player.log", "old log")
        self.enterContext(
            patch.dict(
                os.environ,
                RIMWORLD_DIR=str(self.install),
                LOG_DIR=str(self.logs),
                WORKSHOP_DIR=str(self.root / "workshop"),
                DE_TEST_DIR=str(self.work),
            )
        )
        os.environ.pop("DE_TESTED_MODS", None)
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.profile = self.repo / "Tests/InGame/runner.toml"
        write(self.repo / release.SETTINGS, SETTINGS)
        write(self.profile, PROFILE)
        make_mod(self.repo / "Tests/InGame/Harness", "demo.harness")
        make_mod(self.repo / "Mod", "me.demo")
        write(self.repo / "Mod/1.7/Assemblies/Demo.dll", "mod")
        self.runplan = self.prepare("--config", "core")
        self.launch = self.runplan.launches[0]
        self.text = (
            INFO
            + "Command line arguments: -detestrun=abc\n"
            + INFO
            + f"[DETEST] start scenario=save run=abc mods=ludeon.rimworld,me.demo,demo.harness demo={self.mods}/DETest_Demo/1.7/Assemblies/Demo.dll\r\n"
            + INFO
            + "[DETEST] SKIP a dependency: not loaded\n"
            + INFO
            + "[DETEST] RESULT PASS scenario=save checks=3\n"
        )

    def prepare(self, *args):
        return plan.Run(workshop.project(self.repo), list(args))


class LauncherInterrupts(RunnerFixture):
    """Signal a real launcher only after its child has entered the critical section."""

    # The coverage reporter maps launchers in this directory to bootstrap.py.
    repo_path = "bootstrap fixtures/repo"

    def interrupt(self, repo, sig, *args):
        ready = self.root / "ready"
        log = self.root / "launcher.log"
        with log.open("w") as output:
            process = subprocess.Popen(
                [sys.executable, "-IB", "Tests/run.py", *args],
                cwd=repo,
                env=dict(
                    os.environ,
                    GIT_ALLOW_PROTOCOL="file",
                    RIMWORLD_COMMON_CACHE=str(self.root / "cache"),
                    PROBE=str(self.root),
                ),
                start_new_session=True,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 30
                while (
                    not ready.exists()
                    and process.poll() is None
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.02)
                self.assertTrue(ready.exists(), log.read_text())
                if sig == signal.SIGINT:
                    os.killpg(
                        process.pid, sig
                    )  # Terminal Ctrl-C reaches the foreground group.
                else:
                    process.send_signal(
                        sig
                    )  # A supervisor addresses just the launcher.
                status = process.wait(timeout=15)
                self.assertTrue((self.root / "restored").exists(), log.read_text())
                self.assertEqual(status, 128 + sig, log.read_text())
                self.assertNotIn("Traceback", log.read_text())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                if not (self.root / "restored").exists():
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)

    def install_launcher(self, common):
        shutil.copy2(HERE / "Release/bootstrap.py", self.repo / "Tests/run.py")
        write(self.repo / release.LOCK, release.fingerprint(common / "Tests"))

    def interrupt_game(self, sig):
        common = self.repo.parent / "rimworld-common"
        common_checkout(common)
        self.install_launcher(common)
        write(
            self.repo / release.SETTINGS,
            SETTINGS.replace('["dotnet","build"]', '["{python}", "-c", "pass"]'),
        )
        write(self.profile, 'hooks = "hooks.py"\n' + PROFILE)
        write(
            self.profile.parent / "hooks.py",
            """
from types import SimpleNamespace
import session, workshop
session.sys = SimpleNamespace(platform="darwin")
workshop.game_running = lambda: False
""",
        )
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        write(original / "notes", "original")
        game = self.runplan.place.managed / "RimWorld"
        write(
            game,
            """#!/usr/bin/env python3
import os, signal, time
from pathlib import Path
root = Path(os.environ["PROBE"])
signal.signal(signal.SIGTERM, signal.default_int_handler)
(root / "Logs/Player.log").write_text("test log")
try:
    (root / "ready").touch()
    time.sleep(12)
except KeyboardInterrupt:
    time.sleep(1)
    (root / "restored").touch()
""",
        )
        game.chmod(0o755)
        write(self.runplan.place.app / "Version.txt", "1.7.9999")
        self.interrupt(self.repo, sig, "game", "--config", "core", "save")
        self.assertEqual((original / "notes").read_text(), "original")
        self.assertEqual(
            {p.name for p in self.mods.iterdir() if p.is_dir()}, {"Installed"}
        )
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")
        self.assertFalse(recovery.location(self.runplan).exists())

    def test_ctrl_c_waits_for_the_game_and_restores_mods_and_log(self):
        self.interrupt_game(signal.SIGINT)

    def test_termination_to_launcher_alone_stops_the_game_and_restores_files(self):
        self.interrupt_game(signal.SIGTERM)

    def test_ctrl_c_waits_for_workshop_rollback(self):
        common = self.repo.parent / "rimworld-common"
        common_checkout(common)
        # Stand in for Steam, retaining the command's real interruption handler.
        with (common / "Tests/Release/workshop.py").open("a") as tool:
            tool.write("""
def command_subscribe(args):
    root = Path(os.environ["PROBE"])
    try:
        (root / "ready").touch()
        time.sleep(12)
    finally:
        time.sleep(0.6)
        if Path(__file__).is_file():
            (root / "restored").touch()
""")
        git(common, "commit", "-am", "Simulate slow Workshop rollback")
        self.install_launcher(common)
        self.interrupt(self.repo, signal.SIGINT, "workshop", "subscribe", "444")

    def interrupt_qualification(self, sig):
        tests = """
[tests]
runner = ["{python}", "Tests/probe.py", "{common}"]
scenarios = ["main"]
[tests.configs]
core = []
[[tests.groups]]
name = "first"
configs = ["core"]
[[tests.groups]]
name = "second"
configs = ["core"]
"""
        probe = b"""
import os, signal, sys, time
from pathlib import Path
root = Path(os.environ["PROBE"])
signal.signal(signal.SIGTERM, signal.default_int_handler)
try:
    (root / "ready").touch()
    time.sleep(12)
except KeyboardInterrupt:
    time.sleep(0.6)
    if Path(sys.argv[1], "run.py").is_file():
        (root / "restored").touch()
    print("cleanup complete")
"""
        fixture = SharedRelease(self.root, MINIMAL + tests, {"Tests/probe.py": probe})
        with patch.dict(os.environ, TMPDIR=str(fixture.clones)):
            self.interrupt(
                fixture.repo, sig, "release", "qualify", "--out", fixture.out
            )
        self.assertIn(
            "Stopped during test group first.", (self.root / "launcher.log").read_text()
        )
        self.assertIn(
            "cleanup complete", (fixture.out / "tests/first/run.txt").read_text()
        )
        self.assertFalse((fixture.out / "tests/second").exists())
        report = json.loads((fixture.out / release.REPORT).read_text())
        self.assertFalse(report["eligible"])
        self.assertEqual(
            report["problems"],
            [
                "first: stopped before its tests ended",
                "the run was stopped before it ended",
            ],
        )

    def test_a_launcher_stopped_while_it_clones_removes_the_clone(self):
        fixture = SharedRelease(self.root, MINIMAL, {})
        clones, ready = self.root / "clones", self.root / "ready"
        clones.mkdir()
        # Git is slow only for the launcher's temporary clone.
        slow = self.root / "bin/git"
        write(
            slow,
            "#!/bin/sh\n"
            'case "$*" in *clone*"$TMPDIR"*) mkdir -p "$TMPDIR/partial"; touch "$PROBE/ready"; exec sleep 12;; esac\n'
            f'exec "{shutil.which("git")}" "$@"\n',
        )
        slow.chmod(0o755)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                ready.unlink(missing_ok=True)
                process = subprocess.Popen(
                    [sys.executable, "-IB", "Tests/run.py", "xml"],
                    cwd=fixture.repo,
                    env=dict(
                        os.environ,
                        PATH=f"{slow.parent}:{os.environ['PATH']}",
                        PROBE=str(self.root),
                        TMPDIR=str(clones),
                        GIT_ALLOW_PROTOCOL="file",
                        RIMWORLD_COMMON_CACHE=str(fixture.cache),
                    ),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                deadline = time.monotonic() + 30
                while (
                    not ready.exists()
                    and process.poll() is None
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.02)
                process.send_signal(sig)
                output, _ = process.communicate(timeout=15)
                self.assertTrue(ready.exists(), output)
                self.assertEqual(process.returncode, 128 + sig, output)
                self.assertNotIn("Traceback", output)
                (clones / "partial").rmdir()
                self.assertEqual(list(clones.iterdir()), [])

    def test_a_stopped_check_removes_its_clones(self):
        # Python can kill the linter before it cleans up. Only the check's own
        # folders count here.
        lint = """
import os, time
from pathlib import Path
root = Path(os.environ["PROBE"])
(root / "restored").touch()
(root / "ready").touch()
time.sleep(12)
"""
        fixture = SharedRelease(
            self.root,
            MINIMAL + '\n[release]\nlint = [["{python}", "Tests/probe.py"]]\n',
            {"Tests/probe.py": lint.encode()},
        )
        clones = self.root / "clones"
        clones.mkdir()
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with (
                self.subTest(sig=sig),
                patch.dict(os.environ, TMPDIR=str(clones)),
            ):
                for name in ("ready", "restored"):
                    (self.root / name).unlink(missing_ok=True)
                self.interrupt(fixture.repo, sig, "release", "check")
                self.assertEqual(list(clones.iterdir()), [])

    def test_ctrl_c_during_qualification_waits_for_the_current_group(self):
        self.interrupt_qualification(signal.SIGINT)

    def test_termination_during_qualification_waits_for_the_current_group(self):
        self.interrupt_qualification(signal.SIGTERM)


class Rehearsal(RunnerFixture):
    """Run the actual stand-in command, including the child that checks and builds the snapshot."""

    def setUp(self):
        super().setUp()
        write(self.runplan.place.managed / "Assembly-CSharp.dll", "reference")
        # Supply the project's version and rebuild the fixture's three-byte DLL.
        dotnet = self.root / "dotnet"
        properties = json.dumps({"Properties": evaluated_properties("1.0.0")})
        write(
            dotnet,
            f"""#!/usr/bin/env python3
import sys
from pathlib import Path
if sys.argv[1] == "msbuild":
    print({properties!r})
elif sys.argv[1] == "build":
    Path("Mod/1.7/Assemblies/Demo.dll").write_text("mod")
""",
        )
        dotnet.chmod(0o755)
        self.enterContext(
            patch.dict(
                os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]
            )
        )
        write(self.profile, 'hooks = "hooks.py"\n' + PROFILE)
        write(
            self.profile.parent / "hooks.py",
            """from types import SimpleNamespace
import session, workshop
session.sys = SimpleNamespace(platform="darwin")
workshop.game_running = lambda: False
""",
        )
        for folder, pid in (
            ("Mod", "me.demo"),
            ("Tests/InGame/Harness", "demo.harness"),
        ):
            write(
                self.repo / folder / "About/About.xml",
                ABOUT.format(version="1.0.0").replace("someone.Example", pid),
            )
        self.log = self.repo / "CHANGELOG.md"
        self.current = "## 1.0.0\nFirst.\n"
        self.draft = "## Unreleased\nFix.\n"
        repository(
            self.repo,
            {
                release.SETTINGS: (SETTINGS + DECLARATIONS).encode(),
                "Source/Demo.csproj": b"<Project><PropertyGroup><Version>1.0.0</Version></PropertyGroup></Project>",
                "CHANGELOG.md": self.current.encode(),
            },
        )

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-I", HERE / "run.py", "--repo", self.repo, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )

    def test_draft_between_releases_only_passes_the_rehearsal(self):
        git(self.repo, "tag", "-a", "-m", "First release", "v1.0.0")
        git(self.repo, "commit", "--allow-empty", "-m", "Later work")
        write(self.log, self.draft + self.current)
        result = self.cli("test-runner", "--all")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASSED 1 group(s) with a stand-in", result.stdout)
        self.assertIn("NOT ELIGIBLE to publish", result.stdout)
        self.assertEqual(self.log.read_text(), self.draft + self.current)
        for args in (
            ("check",),
            ("qualify", "--out", str(self.root / "candidate"), "--no-game"),
        ):
            with self.subTest(command=args[0]):
                result = self.cli("release", *args, "--worktree")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("'Unreleased' isn't a version", result.stdout)
                self.assertIn("the tag v1.0.0", result.stdout)

    def test_draft_alone_only_before_the_first_release(self):
        write(self.log, self.draft)
        result = self.cli("test-runner")
        self.assertEqual(result.returncode, 0, result.stdout)
        git(self.repo, "tag", "-a", "-m", "First release", "v1.0.0")
        result = self.cli("test-runner", "--group", "demo")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("CHANGELOG.md has no section for version 1.0.0", result.stdout)
        self.assertNotIn("=== Build", result.stdout)

    def test_rehearsal_checks_the_original_tag(self):
        git(self.repo, "tag", "v1.0.0")
        write(self.log, self.draft + self.current)
        result = self.cli("test-runner")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("the tag v1.0.0 is a lightweight one", result.stdout)
        self.assertNotIn("=== Build", result.stdout)

    def test_rehearsal_cannot_qualify_a_commit(self):
        out = self.root / "candidate"
        with (
            contextlib.chdir(self.repo),
            contextlib.redirect_stdout(io.StringIO()) as log,
        ):
            status = release.main(
                ["qualify", "--commit", "HEAD", "--out", str(out)],
                rehearsal_root=self.repo,
            )
        self.assertEqual(status, 2)
        self.assertIn("A rehearsal needs a working tree snapshot", log.getvalue())
        self.assertFalse(out.exists())

    def test_rehearsal_rejects_bad_drafts_and_numbered_history(self):
        for text, error in (
            ("## Unreleased\n\n" + self.current, "Unreleased section is empty"),
            (self.draft * 2 + self.current, "'Unreleased' isn't a version"),
            (self.current + self.draft, "'Unreleased' isn't a version"),
            (self.draft + "## 0.9.0\nFirst.\n", "not this version, 1.0.0"),
        ):
            with self.subTest(changelog=text):
                write(self.log, text)
                result = self.cli("test-runner", "--group", "demo")
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn(error, result.stdout)
                self.assertNotIn("=== Build", result.stdout)


class Smoke(RunnerFixture):
    """Run the smoke command against a disposable snapshot with controlled qualification results."""

    def setUp(self):
        super().setUp()
        git(self.repo, "init", "--quiet")
        write(self.runplan.place.managed / "Assembly-CSharp.dll", "reference")
        write(
            self.repo / release.SETTINGS,
            SETTINGS + '[[tests.groups]]\nname = "second"\nconfigs = ["all"]\n',
        )
        self.report: dict | None = {
            "snapshot": True,
            "eligible": False,
            "problems": [],
            "tests": {
                name: {
                    "exit": 0,
                    "process_mode": "batch",
                    "processes": count,
                    "shared": [],
                }
                for name, count in (("demo", 4), ("second", 2))
            },
        }
        self.output = {
            "demo": "PASS smoke\nSummary",
            "second": "TEST smoke PASS: ok\nSummary",
        }
        self.status = 1  # Qualification always refuses to publish a snapshot.
        self.pairs = {}  # Each group's process.json files, as (config, group, scenarios).
        # What the run leaves in Mods and in the logs.
        self.left = [".srl-ingame-tests.lock"]
        self.enterContext(contextlib.chdir(self.repo))
        self.call = self.enterContext(patch.object(smoke.bootstrap, "run_tool"))
        self.call.side_effect = self.qualify

    def qualify(self, command, *, cwd, env):
        self.assertIn(str(self.repo), command)
        self.assertNotIn("--only", command)
        self.assertNotEqual(cwd, self.repo)
        self.assertEqual(
            (cwd / "Tests/InGame/runner.toml").read_text(), self.profile.read_text()
        )
        self.assertFalse((cwd / release.LOCK).exists())
        self.assertEqual(
            (cwd / release.SETTINGS).read_bytes(),
            (self.repo / release.SETTINGS).read_bytes(),
        )
        self.assertEqual(
            workshop.project(cwd).tests.runner,
            ("{python}", "-I", "{common}/run.py", "game"),
        )
        for folder in (
            Path(env["RIMWORLD_DIR"]) / "RimWorld.app/Mods",
            Path(env["LOG_DIR"]),
        ):
            for name in self.left:
                (folder / name).touch()
        out = Path(command[command.index("--out") + 1])
        if self.report is not None:
            write(out / release.REPORT, json.dumps(self.report))
        for group, text in self.output.items():
            write(out / "tests" / group / "run.txt", text)
        for group, pairs in self.pairs.items():
            for i, (config, name, scenarios) in enumerate(pairs):
                index = {
                    "config": config,
                    "group": name,
                    "phases": [{"scenario": s} for s in scenarios],
                }
                write(
                    out / f"tests/{group}/results/batch-{i}/process.json",
                    json.dumps(index),
                )
        return self.status

    def test_smoke_tells_the_stand_in_where_the_language_changes(self):
        switch = '[scenario.save]\nswitch_language = "German (Deutsch)"\n'
        write(self.profile, "check_language = true\n" + PROFILE + switch)
        self.assertEqual(smoke.main(["--all"]), 0)
        self.assertEqual(
            json.loads(self.call.call_args.kwargs["env"]["FAKE_LANGUAGES"]),
            {"core-save": "German (Deutsch)", "all-save": "German (Deutsch)"},
        )

    def test_smoke_checks_each_group_s_shared_processes(self):
        german = "German (Deutsch)"
        profile = paired_profile('standalone = ["demo/core"]').replace(
            "quick = false", f'quick = false\nswitch_language = "{german}"'
        )
        write(self.profile, "check_language = true\n" + profile)
        settings = self.repo / release.SETTINGS
        write(
            settings,
            settings.read_text().replace('without_mod = ["load"]', "without_mod = []"),
        )
        both = ["save", "load"]
        right = {"demo": [("all", "demo", both)], "second": [("all", "second", both)]}
        self.pairs = right
        assert self.report is not None
        for entry in self.report["tests"].values():
            entry["processes"] -= 1
            entry["shared"] = [{"config": "all", "scenarios": both}]
        self.assertEqual(smoke.main(["--all"]), 0)
        # The second scenario of a pair has the first one's run ID, with .2 after it.
        self.assertEqual(
            json.loads(self.call.call_args.kwargs["env"]["FAKE_LANGUAGES"]),
            dict.fromkeys(
                ("core-load", "all-load", "core-save.2", "all-save.2"), german
            ),
        )
        for change in (
            {"shared": []},
            {"processes": 4},
            {"process_mode": "standalone"},
        ):
            with (
                self.subTest(report=change),
                patch.dict(self.report["tests"]["demo"], change),
                self.assertRaisesRegex(
                    release.Failure, "Fake-game qualification failed"
                ),
            ):
                smoke.main(["--all"])
        for pairs, message in (
            ({**right, "second": []}, "Wrong scenario pairs for second"),
            (
                {**right, "demo": [*right["demo"], ("core", "demo", both)]},
                "Wrong scenario pairs for demo",
            ),
            (
                {**right, "demo": [("all", "demo", ["load", "save"])]},
                "Wrong scenario pairs for demo",
            ),
            ({**right, "second": [("all", "demo", both)]}, "Wrong group in"),
        ):
            with (
                self.subTest(pairs=pairs),
                self.assertRaisesRegex(release.Failure, message),
            ):
                self.pairs = pairs
                smoke.main(["--all"])

    def test_smoke_uses_the_snapshot_runner_without_rewriting_it(self):
        path = self.repo / release.SETTINGS
        text = path.read_text().replace("runner = [", "  runner = [")
        write(path, text)
        write(self.repo / release.LOCK, "original pin")
        self.assertEqual(smoke.main(["--all"]), 0)
        self.assertEqual(path.read_text(), text)
        self.assertEqual((self.repo / release.LOCK).read_text(), "original pin")

    def test_dispatcher_rejects_a_missing_runner_before_qualification(self):
        path = self.repo / release.SETTINGS
        write(path, path.read_text().replace("{common}/run.py", "{common}/missing.py"))
        with patch.object(sys, "path", sys.path.copy()):
            dispatch = runpy.run_path(str(HERE / "run.py"))["main"]
            for args in (["validate"], ["test-runner", "--all"]):
                with (
                    self.subTest(args=args),
                    contextlib.redirect_stderr(io.StringIO()) as err,
                ):
                    self.assertEqual(dispatch(args), 2)
                    self.assertIn("Expected tests.runner", err.getvalue())
        self.call.assert_not_called()

    def test_interrupted_smoke_preserves_the_stop_status(self):
        self.status = 128 + signal.SIGHUP
        self.assertEqual(smoke.main(["--all"]), self.status)

    def test_smoke_needs_evidence_for_every_requested_group(self):
        self.assertEqual(smoke.main(["--all"]), 0)
        for text in ("PASS smoke", "Summary", "TEST smoke FAIL: bad\nSummary"):
            with (
                self.subTest(text=text),
                self.assertRaisesRegex(
                    release.Failure, "Missing check details .*second/run.txt"
                ),
            ):
                self.output["second"] = text
                smoke.main(["--all"])
        del self.output["second"]
        with self.assertRaisesRegex(
            release.Failure, "Missing archived group output .*second/run.txt"
        ):
            smoke.main(["--all"])

    def test_smoke_gives_the_reason_the_tests_could_not_run(self):
        why = "RimWorld is running. Quit it before testing"
        failed = "demo: core save FAILED: broken"
        exited = "second: the test runner exited with 2, as it couldn't run the tests"
        missing = "second: missing mods.tsv in results"
        assert self.report is not None
        self.report["tests"] = {
            "demo": {"exit": 1, "problems": [failed]},
            "second": {"exit": 2, "problems": [exited, missing]},
        }
        self.report["problems"] = [failed, exited, missing]
        for output, causes in (
            (f"FAILED: an earlier line\nFAILED: {why}\n", [f"second: {why}", failed]),
            ("Running all save\n", [failed, exited, missing]),
            (None, [failed, exited, missing]),
        ):
            with (
                self.subTest(output=output),
                self.assertRaises(release.Failure) as raised,
            ):
                self.output = {} if output is None else {"second": output}
                smoke.main(["--all"])
            self.assertEqual(
                str(raised.exception),
                "Fake-game qualification failed: " + "\n  ".join(causes),
            )

    def test_smoke_gives_the_problems_that_stop_qualification_before_the_tests(self):
        assert self.report is not None
        problem = "CHANGELOG.md's Unreleased section is empty"
        self.report["problems"] = [problem]
        self.output, self.left = {}, []
        for tests in ({}, None, "missing"):
            with (
                self.subTest(tests=tests),
                self.assertRaises(release.Failure) as raised,
            ):
                self.report["tests"] = tests
                if tests == "missing":
                    del self.report["tests"]
                smoke.main(["--all"])
            self.assertEqual(
                str(raised.exception), f"Fake-game qualification failed: {problem}"
            )

    def test_smoke_checks_what_the_run_left_behind(self):
        lock = ".srl-ingame-tests.lock"
        assert self.report is not None
        for left, problems, message in (
            ([lock, "extra"], [], "Mods was not restored"),
            ([lock, "extra"], ["failed build"], "Mods was not restored"),
            (["extra"], ["failed build"], "Mods was not restored"),
            ([], [], "The runner left no lock file at .*/Mods/"),
        ):
            with (
                self.subTest(left=left, problems=problems),
                self.assertRaisesRegex(release.Failure, message),
            ):
                self.left, self.report["problems"] = left, problems
                smoke.main(["--all"])

    def test_smoke_requires_a_successful_but_ineligible_snapshot(self):
        valid = self.report
        assert valid is not None
        for status, changes in (
            (0, {}),
            (2, {}),
            (1, {"snapshot": False}),
            (1, {"eligible": True}),
            (1, {"problems": ["failed build"]}),
            (1, {"tests": {"demo": {"exit": 0}}}),
            (1, {"tests": {"demo": {"exit": 0}, "second": {"exit": 1}}}),
        ):
            with (
                self.subTest(status=status, changes=changes),
                self.assertRaisesRegex(
                    release.Failure, "Fake-game qualification failed"
                ),
            ):
                self.status = status
                self.report = {**valid, **changes}
                smoke.main(["--all"])
        self.report = None
        with self.assertRaisesRegex(release.Failure, "Missing qualification report"):
            smoke.main(["--all"])


class Runner(RunnerFixture):
    def test_validate_rejects_incomplete_standard_expansion_profiles(self):
        for core, missing in (("[]", "all"), ('["Royalty"]', "core")):
            with self.subTest(key=missing):
                settings = SETTINGS.replace(
                    "[tests]", "[tests]\nstandard_configs = true"
                ).replace("core = []", "core = " + core)
                write(self.repo / release.SETTINGS, settings)
                done = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        HERE / "run.py",
                        "--repo",
                        self.repo,
                        "validate",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
                self.assertIn(f"tests.configs.{missing} must be", done.stderr)

    def test_xml_command_enforces_publication_details(self):
        settings = (
            SETTINGS + '\n[mod.metadata]\nname = "Example"\ngithub = "owner/project"\n'
        )
        write(self.repo / release.SETTINGS, settings)
        write(
            self.repo / "Source/Demo.csproj",
            "<Project><PropertyGroup><Version>1.0.0</Version></PropertyGroup></Project>",
        )
        for folder in ("Mod", "Tests/InGame/Harness"):
            write(self.repo / folder / "About/About.xml", ABOUT.format(version="1.0.0"))
        done = subprocess.run(
            [sys.executable, "-I", HERE / "run.py", "--repo", self.repo, "xml"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("Source: https://github.com/owner/project", done.stdout)
        self.assertNotIn("Tests/InGame/Harness", done.stdout)

    def test_xml_command_compares_the_configured_project_version(self):
        for folder, pid in (
            ("Mod", "me.demo"),
            ("Tests/InGame/Harness", "demo.harness"),
        ):
            write(
                self.repo / folder / "About/About.xml",
                ABOUT.format(version="1.0.0").replace("someone.Example", pid),
            )
        for version, status in (("1.0.0", 0), ("1.0.1", 1)):
            with self.subTest(version=version):
                write(
                    self.repo / "Source/Demo.csproj",
                    f"<Project><PropertyGroup><Version>{version}</Version></PropertyGroup></Project>",
                )
                done = subprocess.run(
                    [sys.executable, "-I", HERE / "run.py", "--repo", self.repo, "xml"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(done.returncode, status, done.stdout + done.stderr)
                if status:
                    self.assertIn("the version differs", done.stdout)
                    self.assertIn("Source/Demo.csproj <Version>: 1.0.1", done.stdout)

    def test_documented_profile_works_with_release_example(self):
        def example(path, heading=""):
            text = (HERE / path).read_text().partition(heading or "# ")[2]
            return text.split("```toml\n", 1)[1].split("```", 1)[0]

        settings = example("Release/RELEASE.md", "\n## The settings\n")
        write(self.repo / release.SETTINGS, settings)
        write(self.profile, example("InGame/README.md"))
        make_mod(self.repo / "Tests/InGame/Harness", "someone.mymodtests")
        make_mod(self.repo / "My Mod", "someone.MyMod")
        run = self.prepare("--plan", "--config", "core", "load")
        self.assertEqual(run.names, ["main", "load"])
        self.assertEqual(
            run.launches[-1].mods,
            ["brrainz.harmony", "someone.MyMod", "someone.mymodtests"],
        )

    def test_plans_and_prerequisites(self):
        run = self.prepare("--config", "all", "load")
        self.assertEqual(run.names, ["save", "load"])
        self.assertEqual(
            logs.active(run.launches[1]),
            ["ludeon.rimworld", "ludeon.rimworld.biotech", "demo.harness"],
        )
        self.assertNotIn("-quicktest", run.launches[1].args)
        self.assertEqual(run.proj.group_items(), {"111"})
        self.assertEqual(
            workshop.entries_of(run.proj, [], run.place),
            [("someone.addon", self.root / "workshop/111")],
        )
        self.assertEqual(
            run.proj.tested_path, self.repo / "Tests/InGame/tested-mods.tsv"
        )

    def test_plan_prints_parent_first_without_touching_the_install(self):
        run = self.prepare("--plan", "--config", "all", "load")
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            patch.object(session, "locked") as lock,
            patch.object(session, "build") as build,
            patch.object(runner, "play") as play,
        ):
            self.assertEqual(runner.execute(run), 0)
        self.assertEqual(
            output.getvalue().splitlines(),
            [
                "all save -> save | DLCs: Biotech | me.demo, demo.harness",
                "all load -> load | DLCs: Biotech | demo.harness",
            ],
        )
        lock.assert_not_called()
        build.assert_not_called()
        play.assert_not_called()
        self.assertFalse(self.work.exists())
        self.assertEqual(list(self.mods.iterdir()), [])
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")

    def test_plan_rejects_unknown_settings_and_invalid_extra_package_ids(self):
        write(self.profile, "typo = true\n" + PROFILE)
        with self.assertRaisesRegex(
            release.Failure, "Unknown setting .*runner.toml: typo"
        ):
            self.prepare()
        write(self.profile, PROFILE)
        make_mod(self.root / "extra", "bad id")
        with self.assertRaisesRegex(release.Failure, "invalid packageId 'bad id'"):
            self.prepare("--with-mod", str(self.root / "extra"))
        self.assertFalse(self.work.exists())

    def test_bad_inputs_fail_before_staging(self):
        for bad in (
            PROFILE.replace("quick =", "quik ="),
            PROFILE.replace("save", "load"),
            PROFILE.replace("$mod", "unknown.mod"),
            PROFILE.replace("DETest_Demo", "../outside"),
            PROFILE.replace("111", "0"),
            PROFILE.replace('Harness"', '../Harness"'),
        ):
            with self.subTest(profile=bad), self.assertRaises(release.Failure):
                self.profile.write_text(bad)
                self.prepare()
        self.assertFalse(self.work.exists())

    def test_reject_duplicate_mod(self):
        make_mod(self.root / "other", "DEMO.HARNESS")
        with self.assertRaises(release.Failure):
            self.prepare("--with-mod", str(self.root / "other"))

    def test_validate_checks_the_build_import_and_each_local_copy(self):
        project = self.repo / "Source/Demo.csproj"
        write(
            project, '<Project><Import Project="../Tests/ModBuild.targets"/></Project>'
        )
        copies = {
            "Tests/ModBuild.targets": "ModBuild.targets",
            "Directory.Build.targets": "CodeQL.targets",
            "Tests/Directory.Build.props": "TestDefaults.targets",
        }
        for name, source in copies.items():
            write(self.repo / name, (HERE / source).read_text())
        with contextlib.chdir(self.repo):
            self.assertEqual(validate.main([]), 0)
            for name in copies:
                path = self.repo / name
                old = path.read_bytes()
                path.write_text("<Project/>")
                with self.assertRaisesRegex(release.Failure, f"{name}.*differs"):
                    validate.main([])
                path.unlink()
                with self.assertRaisesRegex(release.Failure, f"{name}.*missing"):
                    validate.main([])
                path.write_bytes(old)
            project.write_text(
                '<Project><Import Project="ModBuild.targets"/></Project>'
            )
            with self.assertRaisesRegex(release.Failure, "must import Tests/ModBuild"):
                validate.main([])

    def test_validate_detects_drift_in_the_offline_deployment_target(self):
        project = self.repo / "Source/Demo.csproj"
        target = self.repo / "Tests/Deploy/RimWorld.targets"
        write(
            project,
            '<Project><Import Project="../Tests/Deploy/RimWorld.targets"/></Project>',
        )
        write(target, (HERE / "Deploy/RimWorld.targets").read_text())
        with contextlib.chdir(self.repo):
            self.assertEqual(validate.main([]), 0)
            target.write_text("<Project/>")
            with self.assertRaisesRegex(release.Failure, "RimWorld.targets.*differs"):
                validate.main([])
            target.unlink()
            with self.assertRaisesRegex(release.Failure, "RimWorld.targets.*missing"):
                validate.main([])

    def test_validate_only_group_with_only_item(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        settings = self.repo / release.SETTINGS
        text = (
            SETTINGS
            + 'mods = [{ workshop_id = "1", package_id = "demo.extra", name = "Extra" }]\n'
        )
        write(settings, text)
        with contextlib.chdir(self.repo):
            self.assertEqual(validate.main([]), 0)
            with self.assertRaisesRegex(release.Failure, "last test group"):
                workshop.remove_from_settings(workshop.project(self.repo), "1")
        self.assertEqual(settings.read_text(), text)

    def test_validate_reports_a_skip_for_a_mod_no_launch_loads(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        settings = self.repo / release.SETTINGS
        extra = '[[tests.groups]]\nname = "extra"\nconfigs = ["core"]\nmods = [\n    { workshop_id = "1", package_id = "demo.extra", name = "Extra" },\n]\n'
        skips = '[tests.skips]\n"the extra checks" = { mods = ["Demo.Extra"] }\n'
        text = SETTINGS.replace("[[tests.groups]]", skips + "[[tests.groups]]") + extra
        write(settings, text)
        with contextlib.chdir(self.repo):
            self.assertEqual(validate.main([]), 0)
            # The rule can stay when the only group with its mod goes.
            _, edited, _, removed = workshop.remove_from_settings(
                workshop.project(self.repo), "1"
            )
            self.assertEqual(removed, ["extra"])
            self.assertEqual(len(release.skip_problems(edited)), 1)
            write(settings, text.replace("Demo.Extra", "Demo.Xtra"))
            with self.assertRaisesRegex(
                release.Failure, "names demo.xtra, which no launch loads"
            ):
                validate.main([])

    def test_validate_requires_shipped_files_originals_and_the_mod_project(self):
        settings = SETTINGS.replace(
            '"About/About.xml"]',
            '"About/About.xml", "LICENSE.txt"]\n[mod.copies]\n"LICENSE.txt" = "LICENSE"',
        )
        write(self.repo / release.SETTINGS, settings)
        paths = ("Mod/LICENSE.txt", "LICENSE", "Source/Demo.csproj")
        for path in paths:
            write(self.repo / path, "<Project/>")
        with contextlib.chdir(self.repo):
            self.assertEqual(validate.main([]), 0)
            for path in paths:
                with self.subTest(missing=path):
                    (self.repo / path).unlink()
                    with self.assertRaises(release.Failure) as caught:
                        validate.main([])
                    self.assertEqual(str(caught.exception), f"Missing file {path}")
                    write(self.repo / path, "<Project/>")

    def test_validate_reports_launches_that_would_share_a_log_file(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        text = (
            SETTINGS.replace('["save", "load"]', '["save", "dlc-save"]')
            .replace('without_mod = ["load"]', "without_mod = []")
            .replace("core = []", "core = []\ndefault = []\ncore-dlc = []")
        )
        write(self.profile, PROFILE.partition("[scenario.load]")[0])
        with contextlib.chdir(self.repo):
            write(self.repo / release.SETTINGS, text)
            self.assertEqual(validate.main([]), 0)
            write(
                self.repo / release.SETTINGS,
                text.replace('["core","all"]', '["core","core-dlc"]'),
            )
            with self.assertRaisesRegex(
                release.Failure,
                "core dlc-save and core-dlc save would share the log file core-dlc-save.log",
            ):
                validate.main([])

    def test_validate_detects_a_group_edit_that_keeps_the_item(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        settings = self.repo / release.SETTINGS
        text = SETTINGS.replace('name = "demo"', 'name = "example-probe"') + (
            'mods = [{ workshop_id = "222", package_id = "demo.extra", name = "Extra" }]\n'
        )
        write(settings, text)
        remove = workshop.remove_from_settings

        def ineffective_edit(proj, item, group):
            if item == "222":
                return proj.text, proj.config, [], []
            return remove(proj, item, group)

        with contextlib.chdir(self.repo):
            self.assertEqual(validate.main([]), 0)
            with (
                patch.object(
                    workshop, "remove_from_settings", side_effect=ineffective_edit
                ),
                self.assertRaisesRegex(
                    release.Failure, "Could not remove Extra from example-probe"
                ),
            ):
                validate.main([])
        self.assertEqual(settings.read_text(), text)

    def test_validate_requires_the_expansion_in_every_group_configuration(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        write(self.profile, PROFILE + 'needs = ["Biotech"]\n')
        with contextlib.chdir(self.repo):
            with self.assertRaisesRegex(
                release.Failure, "demo core cannot run load, missing DLCs .*Biotech"
            ):
                validate.main([])
            write(
                self.repo / release.SETTINGS,
                SETTINGS.replace('["core","all"]', '["all"]'),
            )
            self.assertEqual(validate.main([]), 0)

    def test_validate_checks_shipped_images_against_the_release_checklist(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        icon, preview = "About/ModIcon.png", "About/Preview.png"
        settings = self.repo / release.SETTINGS
        for image in (icon, preview):
            (self.repo / "Mod" / image).write_bytes(PNG)
        text = SETTINGS.replace(
            '"About/About.xml"]', f'"About/About.xml", "{icon}", "{preview}"]'
        )
        with contextlib.chdir(self.repo):
            checks = [f"Review {icon} in Options", f"Review {preview} on Steam"]
            for missing in (None, icon, preview):
                with self.subTest(missing=missing):
                    keep = [c for c in checks if not missing or missing not in c]
                    write(
                        settings,
                        text + f"[release]\nmanual_checks = {json.dumps(keep)}\n",
                    )
                    if missing:
                        with self.assertRaisesRegex(
                            release.Failure, f"manual_checks.*{missing}"
                        ):
                            validate.main([])
                    else:
                        self.assertEqual(validate.main([]), 0)
            write(settings, SETTINGS)
            with self.assertRaisesRegex(release.Failure, "ModIcon.png.*mod.files"):
                validate.main([])

    def test_validate_checks_the_selected_icon_bytes(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        icon = self.repo / "Mod/About/ModIcon.png"
        original = self.repo / "Assets/Icons/Green.png"
        original.parent.mkdir(parents=True)
        original.write_bytes(PNG)
        icon.write_bytes(PNG)
        settings = SETTINGS.replace(
            '"About/About.xml"]', '"About/About.xml", "About/ModIcon.png"]'
        )
        write(
            self.repo / release.SETTINGS,
            settings
            + '[mod.copies]\n"About/ModIcon.png" = "Assets/Icons/Green.png"\n'
            + '[release]\nmanual_checks = ["Review About/ModIcon.png"]\n',
        )
        with contextlib.chdir(self.repo):
            self.assertEqual(validate.main([]), 0)
            icon.write_bytes(PNG[:-1] + b"X")
            with self.assertRaisesRegex(
                release.Failure, "ModIcon.png.*Assets/Icons/Green.png"
            ):
                validate.main([])

    def test_validate_requires_a_sorted_tested_list_with_sources_and_digests(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        path = self.runplan.proj.tested_path
        game = (workshop.GAME_ID, workshop.GAME_SOURCE, "", "", "", "a" * 64)
        first = ("alpha.mod", "steam 111", "", "", "", "b" * 64)
        second = ("Alpha.Mod", "steam 222", "", "", "", "c" * 64)
        last = ("Someone.Addon", "workshop 111", "", "", "", "d" * 64)
        sorted_list = "should start with the game and be sorted"
        invalid = "Missing source or invalid digest for alpha.mod"
        with contextlib.chdir(self.repo):
            write(path, workshop.tested_text([game, first, second, last]))
            self.assertEqual(validate.main([]), 0)
            for rows, reason in (
                ([], sorted_list),
                ([first], sorted_list),
                ([(game[0], "steam 999", *game[2:]), last], "steam 294100"),
                ([game, last, first], sorted_list),
                ([game, second, first], sorted_list),
                ([game, (first[0], "", *first[2:])], invalid),
                ([game, (*first[:-1], "g" * 64)], invalid),
                ([game, (*first[:-1], "a" * 63)], invalid),
            ):
                with (
                    self.subTest(rows=rows),
                    self.assertRaisesRegex(release.Failure, reason),
                ):
                    write(path, workshop.tested_text(rows))
                    validate.main([])
            write(path, "wrong header\n")
            with self.assertRaisesRegex(
                release.Failure, "doesn't start with the header"
            ):
                validate.main([])

    def test_validate_matches_workshop_ids_for_base_group_and_scenario_mods(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        settings = SETTINGS.replace(
            "[tests.configs]",
            'tested_mods = "records.tsv"\n'
            'base_mods = [{workshop_id="222", package_id="base.mod", name="Base"}]\n'
            "[tests.configs]",
        )
        write(
            self.repo / release.SETTINGS,
            settings
            + 'mods = [{workshop_id="333", package_id="group.mod", name="Extra"}]\n',
        )
        write(self.profile, PROFILE.replace('"$mod",', '"$mod", "base.mod",'))
        path = self.repo / "records.tsv"
        game = (workshop.GAME_ID, workshop.GAME_SOURCE, "", "", "", "a" * 64)
        items = [
            ("Base.Mod", "workshop 222"),
            ("group.mod", "workshop 333"),
            ("someone.addon", "workshop 111"),
        ]

        def record(pairs):
            rows = [(pid, source, "", "", "", "b" * 64) for pid, source in pairs]
            write(
                path,
                workshop.tested_text([game, *sorted(rows, key=workshop.order_key)]),
            )

        with contextlib.chdir(self.repo):
            # A separately tested port can share a package ID with a configured mod.
            record([*items, ("group.mod", "workshop 123")])
            self.assertEqual(validate.main([]), 0)
            for pid, source in items:
                rest = [item for item in items if item != (pid, source)]
                for change in ([], [(pid, "workshop 999")], [("wrong.mod", source)]):
                    with self.subTest(pid=pid, change=change):
                        record(rest + change)
                        with self.assertRaisesRegex(
                            release.Failure, f"records.tsv.*{pid.lower()}.*{source}"
                        ):
                            validate.main([])

    def test_validate_checks_the_entire_dispatcher_command(self):
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        path = self.repo / release.SETTINGS
        self.enterContext(contextlib.chdir(self.repo))
        for command in (
            ["bash", "Tests/InGame/run.sh"],
            ["{python}", "-I", "{common}/run.pyy", "game"],
            ["python", "-I", "{common}/run.py", "game"],
            ["{python}", "{common}/run.py", "game"],
            ["{python}", "-I", "{common}/run.py", "xml"],
            ["{python}", "-I", "{common}/run.py", "game", "--plan"],
        ):
            with self.subTest(command=command):
                write(
                    path,
                    SETTINGS.replace(
                        '["{python}", "-I", "{common}/run.py", "game"]',
                        json.dumps(command),
                    ),
                )
                with self.assertRaisesRegex(release.Failure, "tests.runner"):
                    validate.main([])
        write(path, SETTINGS)
        with (
            patch.object(release, "COMMON", self.root / "missing"),
            self.assertRaisesRegex(release.Failure, "run.py"),
        ):
            validate.main([])
        self.assertEqual(validate.main([]), 0)

    def test_missing_profile_never_uses_a_package_named_example(self):
        common = self.root / "common/Tests"
        write(common.parent / "Examples/Demo/runner.toml", PROFILE)
        self.profile.unlink()
        with patch.object(release, "COMMON", common):
            with self.assertRaisesRegex(release.Failure, "missing .*runner.toml"):
                self.prepare()
            # Custom release runners can still use Workshop without a profile.
            write(
                self.repo / release.SETTINGS,
                SETTINGS.replace("{common}/run.py", "custom.py"),
            )
            self.assertEqual(workshop.project(self.repo).profile, {})

    def test_dependencies_are_checked_in_every_launch_with_extras(self):
        folder = self.root / "workshop/222"
        make_mod(folder, "demo.extra")
        steam = Mock()
        steam.subscribe.return_value = False, folder

        def add(pid, alternatives=()):
            entry = "<packageId>demo.extra</packageId>"
            others = "".join(f"<li>{other}</li>" for other in alternatives)
            write(
                folder / "About/About.xml",
                (
                    f"<ModMetaData>{entry}<modDependencies><li><packageId>{pid}</packageId>"
                    f"<displayName>Library</displayName><downloadUrl>https://example.com</downloadUrl>"
                    f"<alternativePackageIds>{others}</alternativePackageIds></li></modDependencies></ModMetaData>"
                ),
            )
            planner = workshop.Planner(
                workshop.project(self.repo),
                steam,
                self.runplan.place,
                [],
                ["all"],
                (1, 7),
            )
            planner.add("222")
            return [m.package_id for m in planner.planned]

        # An item declared in [workshop] is active in save only. The mod
        # under test is also absent during load.
        write(
            self.profile,
            PROFILE.replace('["$extras", "$mod"', '["$workshop", "$extras", "$mod"'),
        )
        for dependency in ("someone.addon", "me.demo"):
            with (
                self.subTest(pid=dependency),
                self.assertRaisesRegex(release.Failure, "all/load"),
            ):
                add(dependency)
        self.assertEqual(add("demo.harness"), ["demo.extra"])
        self.assertEqual(add("someone.addon", ["demo.harness"]), ["demo.extra"])
        # A prepare hook can supply an otherwise absent dependency when extras are present.
        write(self.profile, 'hooks = "hooks.py"\n' + self.profile.read_text())
        write(
            self.profile.with_name("hooks.py"),
            'def prepare(run):\n    if run.extras:\n        run.scenarios["load"].mods.insert(0, "someone.addon")\n',
        )
        self.assertEqual(add("someone.addon"), ["demo.extra"])
        self.assertEqual(
            {call.args for call in steam.subscribe.call_args_list}, {("222",)}
        )

    def test_transitive_dependency_is_checked_with_the_complete_group(self):
        write(self.profile, 'hooks = "hooks.py"\n' + PROFILE)
        write(
            self.profile.with_name("hooks.py"),
            'def prepare(run):\n    if "demo.top" in run.extras:\n'
            "        for scenario in run.scenarios.values():\n"
            '            scenario.mods.insert(0, "someone.addon")\n',
        )
        folders = {}
        for item, pid, dependency in (
            ("222", "demo.top", "demo.lib"),
            ("333", "demo.lib", "someone.addon"),
        ):
            folders[item] = self.root / "workshop" / item
            write(
                folders[item] / "About/About.xml",
                f"<ModMetaData><packageId>{pid}</packageId><modDependencies><li>"
                f"<packageId>{dependency}</packageId><displayName>Library</displayName>"
                "<downloadUrl>https://example.com</downloadUrl></li></modDependencies></ModMetaData>",
            )
        steam = Mock()
        steam.subscribe.side_effect = lambda item: (False, folders[item])
        planner = workshop.Planner(
            workshop.project(self.repo), steam, self.runplan.place, [], ["core"], (1, 7)
        )
        planner.add("222")
        self.assertEqual([m.workshop_id for m in planner.planned], ["333", "222"])

    def test_workshop_fallback_only_for_an_uncovered_launch(self):
        place = self.runplan.place
        top = place.workshop / "222"
        make_mod(place.workshop / "111", "someone.addon")
        make_mod(place.workshop / "333", "demo.library")
        write(
            top / "About/About.xml",
            "<ModMetaData><packageId>demo.extra</packageId><modDependencies><li>"
            "<packageId>someone.addon</packageId><displayName>Library</displayName>"
            "<steamWorkshopUrl>steam://url/CommunityFilePage/111</steamWorkshopUrl>"
            "<alternativePackageIds><li>demo.library</li></alternativePackageIds>"
            "</li></modDependencies></ModMetaData>",
        )
        for count, expected in ((1, ["333", "222"]), (2, ["222"])):
            with self.subTest(covered_scenarios=count):
                write(
                    self.profile,
                    PROFILE.replace('"$extras"', '"$workshop", "$extras"', count),
                )
                steam = Mock()
                steam.subscribe.side_effect = lambda item: (
                    False,
                    place.workshop / item,
                )
                planner = workshop.Planner(
                    workshop.project(self.repo), steam, place, [], ["all"], (1, 7)
                )
                planner.add("222")
                self.assertEqual([m.workshop_id for m in planner.planned], expected)
                self.assertEqual(
                    [call.args[0] for call in steam.subscribe.call_args_list],
                    expected[::-1],
                )

    def test_removal_reports_broken_siblings_and_known_dependents_together(self):
        place = self.runplan.place
        write(place.app / "Version.txt", "1.7.9999")
        write(
            place.workshop / "222/About/About.xml",
            "<ModMetaData><packageId>demo.extra</packageId><modDependencies><li>"
            "<packageId>demo.lib</packageId><displayName>Library</displayName>"
            "<downloadUrl>https://example.com</downloadUrl></li></modDependencies></ModMetaData>",
        )
        write(place.workshop / "444/About/About.xml", "<broken")
        make_mod(place.workshop / "555", "demo.renamed")
        mod = release.Mod
        group = release.Group(
            "demo",
            ("all",),
            (
                mod("333", "demo.lib", "Library"),
                mod("222", "demo.extra", "Extra"),
                mod("444", "demo.broken", "Malformed"),
                mod("555", "demo.old", "Renamed"),
                mod("666", "demo.gone", "Missing"),
            ),
        )
        needs, unknown = workshop.dependents(self.runplan.proj, "333", [group], place)
        self.assertEqual(needs, ["Extra in group demo"])
        self.assertEqual(
            [message.split()[0] for message in unknown],
            ["Malformed", "Renamed", "Missing"],
        )

    def test_removing_a_dependency_requires_an_alternative_in_every_launch(self):
        place = self.runplan.place
        write(place.app / "Version.txt", "1.7.9999")
        write(
            place.workshop / "222/About/About.xml",
            "<ModMetaData><packageId>demo.extra</packageId><modDependencies><li>"
            "<packageId>demo.lib</packageId><displayName>Library</displayName>"
            "<alternativePackageIds><li>someone.addon</li></alternativePackageIds>"
            "<downloadUrl>https://example.com</downloadUrl></li></modDependencies></ModMetaData>",
        )
        group = release.Group(
            "demo",
            ("all",),
            (
                release.Mod("333", "demo.lib", "Library"),
                release.Mod("222", "demo.extra", "Extra"),
            ),
        )
        for count, expected in ((1, ["Extra in group demo"]), (2, [])):
            write(
                self.profile,
                PROFILE.replace('"$extras"', '"$workshop", "$extras"', count),
            )
            needs, unknown = workshop.dependents(
                workshop.project(self.repo), "333", [group], place
            )
            self.assertEqual((needs, unknown), (expected, []))

    def test_harness_links_source_from_the_running_checkout(self):
        run = self.prepare()
        for referenced in (False, True):
            self.assertIn(
                f"-p:RimWorldCommonTests={HERE}",
                session.harness_properties(run, referenced),
            )

    def test_managed_directory_ends_in_one_separator(self):
        for path in ("{managed}", "{managed}/", "{managed}//", "{rimworld}/custom"):
            with self.subTest(path=path):
                write(
                    self.repo / release.SETTINGS,
                    SETTINGS.replace(
                        '"dotnet","build"',
                        f'"dotnet","build","-p:RimWorldManagedDir={path}"',
                    ),
                )
                run = self.prepare()
                expected = (
                    run.place.managed
                    if path.startswith("{managed}")
                    else self.install / "custom"
                )
                args = session.harness_properties(run, True)
                self.assertEqual(
                    [
                        arg
                        for arg in args
                        if arg.lower().startswith("-p:rimworldmanageddir=")
                    ],
                    [f"-p:RimWorldManagedDir={expected}/"],
                )

    def test_reference_build_uses_configured_game_paths(self):
        write(self.profile, 'shared_properties = ["EngineVersion"]\n' + PROFILE)
        write(
            self.repo / release.SETTINGS,
            SETTINGS.replace(
                '"dotnet","build"',
                '"dotnet","build","-p:GameDir={rimworld}","--property:EngineVersion=10",'
                '"-p:DeployToRimWorld=true","-p:OutputPath={managed}/bad","-p:Private=mod"',
            ),
        )
        project = self.repo / "Tests/InGame/Harness/Demo.csproj"
        write(
            project,
            r'<Project><ItemGroup><ProjectReference Update="x"/><ProjectReference Include="..\..\..\Source\Demo.csproj"/></ItemGroup></Project>',
        )
        run = self.prepare()
        with patch.object(session.subprocess, "call", return_value=0) as build:
            session.build(run)
        build.assert_called_once()
        args = build.call_args.args[0]
        self.assertIn(f"-p:GameDir={self.install}", args)
        self.assertIn("-p:EngineVersion=10", args)
        self.assertNotIn("-p:Private=mod", args)
        self.assertIn("-p:DeployToRimWorld=false", args)
        self.assertNotIn("-p:DeployToRimWorld=true", args)
        self.assertFalse(any("OutputPath=" in arg for arg in args))
        package = self.root / "package"
        shutil.copytree(self.repo / "Mod", package)
        write(package / run.proj.config.build.dll, "different")
        inventory = self.root / "inventory"
        write(inventory, release.folder_inventory(package))
        run = self.prepare("--package", str(package), "--inventory", str(inventory))
        with (
            patch.object(session.subprocess, "call", return_value=0),
            self.assertRaisesRegex(release.Failure, "DLL built here"),
        ):
            session.build(run)

    def test_a_harness_project_that_isn_t_xml_is_named(self):
        project = self.repo / "Tests/InGame/Harness/Demo.csproj"
        for text in (
            "<Project>",
            '<?xml version="1.0" encoding="nonsense"?><Project/>',
        ):
            write(project, text)
            with (
                self.subTest(text=text),
                patch.object(session.subprocess, "call", return_value=0),
                self.assertRaisesRegex(
                    release.Failure, r"Demo\.csproj isn't valid XML"
                ),
            ):
                session.build(self.prepare())

    def test_installed_dlcs_and_mod_flag_are_independent(self):
        (self.runplan.place.app / "Data/Biotech").mkdir()
        write(self.profile, "installed_dlcs = true\n" + PROFILE)
        run = self.prepare()
        self.assertEqual(run.launches[0].dlcs, ("Biotech",))
        self.assertFalse(runner.use_mod_flag(run, run.launches[0]))
        write(self.profile, "use_mod_flag = true\n" + self.profile.read_text())
        for args, expected in (
            ([], True),
            (["--config", "all"], True),
            (["--config", "core"], False),
            (["--without-dlc", "Biotech"], False),
        ):
            run = self.prepare(*args)
            self.assertEqual(runner.use_mod_flag(run, run.launches[0]), expected)
        (run.place.app / "Data/AnotherExpansion").mkdir()
        run = self.prepare("--config", "all")
        self.assertFalse(runner.use_mod_flag(run, run.launches[0]))

    def test_extra_order_and_settings(self):
        make_mod(self.root / "extra", "Some.Extra")
        run = self.prepare("--with-mod", str(self.root / "extra"))
        run.savedata.mkdir(parents=True)
        runner.configure(run, run.launches[1], {"save": b"saved settings"})
        xml = ET.parse(run.savedata / "Config/ModsConfig.xml")
        self.assertEqual(
            [v.text for v in xml.findall("activeMods/li")],
            ["ludeon.rimworld", "some.extra", "demo.harness"],
        )
        self.assertEqual(run.settings.read_bytes(), b"saved settings")
        runner.configure(run, run.launches[0], {})
        self.assertFalse(run.settings.exists())

    def inspect(self, text):
        return logs.inspect(self.runplan, self.launch, text, "abc")

    def test_evidence(self):
        result = self.inspect(ERROR + "engine\n" + self.text)
        self.assertEqual(
            (result.problems, result.early, result.checks, result.skips),
            ([], 1, 3, ["a dependency"]),
        )
        self.assertFalse(
            self.inspect(
                self.text.replace("Command line arguments", "unknown")
            ).problems
        )

    def test_profile_can_extend_options_and_handle_errors_including_startup(self):
        write(self.profile, 'hooks = "hooks.py"\n' + PROFILE)
        write(
            self.profile.with_name("hooks.py"),
            """
def options(parser):
    parser.add_argument("--fixture")

def errors(launch, text, records):
    return [f"{launch.name}: {records.early} early, {len(records)} total",
            records[-1][1][0]]
""",
        )
        run = self.prepare("--config", "core", "--fixture", "demo")
        self.assertEqual(run.args.fixture, "demo")
        text = ERROR + "startup\n" + self.text + ERROR + "after result\n"
        result = logs.inspect(run, run.launches[0], text, "abc")
        self.assertEqual(result.problems, ["save: 1 early, 2 total", "after result"])

    def test_languages_need_the_full_name_the_game_uses(self):
        for language, message in {
            "German": "Use the full name of its folder, 'German (Deutsch)'",
            "german (deutsch)": "Use the full name of its folder, 'German (Deutsch)'",
            "Deutsch": "Use the full name of its folder in the game",
            "": "Use the full name of its folder in the game",
        }.items():
            write(self.profile, PROFILE + f'[scenario.save]\nlanguage = "{language}"\n')
            with (
                self.subTest(language),
                self.assertRaisesRegex(
                    release.Failure,
                    re.escape(
                        f"Unknown language {language!r} in save.language. {message}"
                    ),
                ),
            ):
                self.prepare()
        checked = "check_language = true\n" + PROFILE
        switch = '[scenario.save]\nswitch_language = "{}"\n'
        write(self.profile, checked + switch.format("German"))
        with self.assertRaisesRegex(release.Failure, "in save.switch_language"):
            self.prepare()
        write(self.profile, PROFILE + switch.format("German (Deutsch)"))
        with self.assertRaisesRegex(release.Failure, "needs check_language = true"):
            self.prepare()
        write(self.profile, checked + switch.format("German (Deutsch)"))
        self.assertEqual(
            self.prepare().scenarios["save"].switch_language, "German (Deutsch)"
        )

    def test_custom_language_requires_metadata_in_a_mod_the_scenario_loads(self):
        save = '[scenario.save]\nlanguage = "Klingon"\n'
        write(self.profile, PROFILE + save)
        folder = self.repo / "Mod/1.7/Languages/Klingon"
        write(folder / "Keyed/Text.xml", "<LanguageData/>")
        with self.assertRaisesRegex(release.Failure, "Unknown language 'Klingon'"):
            self.prepare()
        write(folder / "LanguageInfo.xml", "<LanguageInfo/>")
        self.assertEqual(self.prepare().scenarios["save"].language, "Klingon")
        # Only the first scenario loads Mod.
        write(self.profile, PROFILE + 'language = "Klingon"\n')
        with self.assertRaisesRegex(release.Failure, "in load.language"):
            self.prepare()
        write(self.profile, PROFILE + save)
        write(
            self.repo / "Mod/LoadFolders.xml",
            "<loadFolders><v1.7><li>/</li></v1.7></loadFolders>",
        )
        with self.assertRaisesRegex(release.Failure, "in save.language"):
            self.prepare()
        write(self.repo / "Mod/Languages/Klingon/LanguageInfo.xml", "<LanguageInfo/>")
        self.assertEqual(self.prepare().scenarios["save"].language, "Klingon")

    def test_language_from_an_overlay_or_an_extra_mod(self):
        profile = "check_language = true\n" + PROFILE + 'switch_language = "Klingon"\n'
        write(self.profile, profile)
        extra = self.root / "Other"
        make_mod(extra, "other.language")
        write(extra / "Languages/Klingon/LanguageInfo.xml", "<LanguageInfo/>")
        run = self.prepare("--with-mod", str(extra))
        self.assertEqual(run.scenarios["load"].switch_language, "Klingon")
        with self.assertRaisesRegex(release.Failure, "in load.switch_language"):
            self.prepare()
        write(
            self.profile, profile + '[overlays]\n"DETest_Harness/Languages" = "Texts"\n'
        )
        write(self.profile.parent / "Texts/Klingon/LanguageInfo.xml", "<LanguageInfo/>")
        self.assertEqual(self.prepare().scenarios["load"].switch_language, "Klingon")
        # A mod translating a built-in language by its short name can't add it as a new language.
        write(self.profile.parent / "Texts/German/LanguageInfo.xml", "<LanguageInfo/>")
        write(self.profile, self.profile.read_text().replace("Klingon", "German"))
        with self.assertRaisesRegex(release.Failure, "German \\(Deutsch\\)"):
            self.prepare()

    def test_the_language_that_ran(self):
        def line(language, run_id="abc"):
            return INFO + f"[DETEST] LANGUAGE active={language} run={run_id}\n"

        german = "German (Deutsch)"
        self.assertEqual(self.inspect(self.text + line(german)).problems, [])
        self.runplan.profile["check_language"] = True
        scenario = self.launch.scenario
        missing = "no LANGUAGE line to show it ran in English"
        self.assertEqual(self.inspect(self.text).problems, [missing])
        # A line from another launch, or half written, says nothing about this one.
        for other in (
            line("English", "def"),
            line("English", "abcd"),
            line("English")[:-5],
        ):
            self.assertEqual(self.inspect(self.text + other).problems, [missing])
        self.assertEqual(self.inspect(self.text + line("English")).problems, [])
        windows = line("English").replace("\n", "\r\n")
        self.assertEqual(self.inspect(self.text + windows).problems, [])
        scenario.language = german
        for text, problems in (
            (line("English"), [f"the game ran in English, not {german}"]),
            (line(german), []),
        ):
            self.assertEqual(self.inspect(self.text + text).problems, problems)
        # The harness starts in one language and changes to another.
        scenario.language, scenario.switch_language = "English", german
        self.assertEqual(
            self.inspect(self.text + line("English") + line(german)).problems, []
        )
        self.assertEqual(
            self.inspect(self.text + line("English")).problems,
            [f"the game ran in English, not {german}"],
        )
        # A scenario that failed first needs no second problem for the missing line.
        failed = self.text.replace("RESULT PASS", "RESULT FAIL")
        self.assertEqual(len(self.inspect(failed).problems), 1)
        # Nor does one the harness skipped, which may not have changed the language yet.
        self.runplan.profile["log_format"] = "test"
        skipped = self.text.replace(
            "RESULT PASS scenario=save checks=3", "RESULT SKIP scenario=save : no DLC"
        )
        mods = f"{INFO}Initializing new game with mods:\n  - ludeon.rimworld\n  - me.demo\n  - demo.harness\n{INFO}Done\n"
        result = self.inspect(mods + skipped + line("English"))
        self.assertEqual((result.problems, result.skip), ([], "no DLC"))

    def test_the_game_s_warning_about_its_own_translation_is_no_problem(self):
        warning = (
            INFO.replace("INFO", "WARN")
            + "Translation data for language German has 36 errors. Generate translation report for more info.\n"
        )
        self.assertEqual(self.inspect(self.text + warning).problems, [])

    def test_bad_evidence(self):
        for text in (
            "",
            self.text.replace("abc", "def"),
            self.text.replace("checks=3", "checks=0"),
            self.text.replace("PASS", "FAIL"),
            self.text.replace("PASS", "UNKNOWN"),
            self.text.replace("checks=3", "checks=3 failed=1 errors=0"),
            self.text.replace("checks=3", "checks=3 failed=0 errors=2"),
            self.text + INFO + "[DETEST] FAIL check with PASS: in its detail\n",
            self.text.replace("scenario=save checks", "scenario=load checks"),
            self.text.replace("me.demo,demo.harness", "demo.harness,me.demo"),
            self.text.replace("demo.harness", "no.mod"),
            self.text.replace("DETest_Demo", "other"),
            self.text.replace(str(self.mods), os.path.relpath(self.mods)),
            self.text + ERROR + "late",
            self.text.split("RESULT")[0],
            ERROR + "error\n" + self.text.replace("Command line arguments", "unknown"),
        ):
            with self.subTest(log=text):
                self.assertTrue(self.inspect(text).problems)

    def test_alternate_log(self):
        self.runplan.profile["log_format"] = "test"
        listing = " with mods:\n  - ludeon.rimworld\n  - Me.Demo\n  - demo.harness (incompatible version)\n"
        text = listing + INFO + "[DETEST] TEST one PASS: ok\n" + self.text
        self.assertEqual(self.inspect(text).checks, 1)
        self.assertFalse(self.inspect(text).problems)
        self.assertEqual(logs.game_mods(text + listing), logs.active(self.launch))
        self.assertFalse(logs.game_mods(listing))
        self.assertFalse(logs.game_mods(listing + "  - pending"))
        self.assertEqual(logs.game_mods(listing + "\n"), logs.active(self.launch))

    def test_only_opted_in_workshop_duplicates_are_ignored(self):
        workshop_dir = self.runplan.place.workshop
        error = (
            ERROR + "Tried loading mod with the same packageId multiple times: demo\n"
        )
        first = f"{workshop_dir}/111\n"
        second = f"{workshop_dir}/222\n"
        self.assertEqual(self.inspect(error + first + second + self.text).early, 1)
        self.runplan.profile["ignore_workshop_duplicates"] = True
        self.assertEqual(self.inspect(error + first + second + self.text).early, 0)
        for paths in (
            first,
            first + f"{self.mods}/Demo\n",
            f"{workshop_dir}-old/111\n" + second,
        ):
            with self.subTest(paths=paths):
                self.assertEqual(self.inspect(error + paths + self.text).early, 1)
        self.assertEqual(
            self.inspect(ERROR + "other\n" + first + second + self.text).early, 1
        )

    def test_alternate_result_skip_retains_the_reason_and_checks_the_scenario(self):
        self.runplan.profile["log_format"] = "test"
        listing = " with mods:\n  - ludeon.rimworld\n  - me.demo\n  - demo.harness\n"
        prefix = listing + self.text.split("RESULT")[0] + "RESULT SKIP scenario="
        for suffix, expected in (
            (" : fixture unavailable", "fixture unavailable"),
            ("", "skipped by harness"),
        ):
            result = self.inspect(prefix + "save" + suffix + "\n")
            self.assertEqual(
                (result.skip, result.problems, result.checks), (expected, [], 0)
            )
        wrong = self.inspect(prefix + "another : unavailable\n")
        self.assertFalse(wrong.skip)
        self.assertIn("wrong RESULT", wrong.problems[0])

    def test_independent_harness_builds_after_a_successful_mod_build_only(self):
        project = self.runplan.assets / "Harness/Harness.csproj"
        write(project, "<Project/>")
        write(
            self.repo / release.SETTINGS,
            SETTINGS.replace(
                '"dotnet","build"', '"dotnet","build","-warnaserror","-p:Private=mod"'
            ),
        )
        run = self.prepare("--config", "core")
        with patch.object(subprocess, "call", side_effect=[1, 0, 0]) as build:
            with self.assertRaisesRegex(release.Failure, "Mod build failed"):
                session.build(run)
            build.assert_called_once_with(
                ["dotnet", "build", "-p:Private=mod"], cwd=self.repo
            )
            session.build(run)
        self.assertEqual(build.call_count, 3)
        self.assertEqual(build.call_args_list[0], build.call_args_list[1])
        harness = build.call_args_list[2].args[0]
        self.assertEqual(harness[:3], ["dotnet", "build", str(project)])
        self.assertIn("-p:DeployToRimWorld=false", harness)
        self.assertIn(f"-p:RimWorldManagedDir={run.place.managed}/", harness)
        self.assertNotIn("-p:Private=mod", harness)

    def test_staged_harness_gets_only_built_assemblies_assets_and_overlays(self):
        harness = self.runplan.assets / "Harness"
        write(
            harness / "One.csproj",
            "<Project><PropertyGroup><AssemblyName>Custom</AssemblyName></PropertyGroup></Project>",
        )
        write(harness / "Two.csproj", "<Project/>")
        for name in ("Custom", "Two", "Other"):
            write(harness / f"bin/{name}.dll", name)
        write(harness / "Defs/Original.xml", "defs")
        write(harness / "Languages/English/keys.xml", "old")
        write(self.runplan.assets / "Translated/keys.xml", "new")
        write(
            self.profile,
            PROFILE
            + '\n[overlays]\n"DETest_Harness/Languages/English" = "Translated"\n',
        )
        run = self.prepare("--config", "core")
        with session.staged(run):
            staged = self.mods / "DETest_Harness"
            self.assertEqual(
                release.folder_files(staged),
                {
                    "About/About.xml": (harness / "About/About.xml").read_bytes(),
                    "Assemblies/Custom.dll": b"Custom",
                    "Assemblies/Two.dll": b"Two",
                    "Defs/Original.xml": b"defs",
                    "Languages/English/keys.xml": b"new",
                },
            )
        self.assertEqual((harness / "Languages/English/keys.xml").read_text(), "old")
        self.assertEqual(list(self.mods.iterdir()), [])

    def test_overlay_cannot_target_an_installed_mod(self):
        for target in ("Installed", "DETest_Harness/../Installed"):
            write(self.profile, PROFILE + f'\n[overlays]\n"{target}" = "Harness"\n')
            with (
                self.subTest(target=target),
                self.assertRaisesRegex(release.Failure, "Invalid overlay"),
            ):
                self.prepare()
        self.assertFalse(self.work.exists())

    def test_override_dll_only_replaces_the_staged_copy(self):
        replacement = self.root / "replacement.dll"
        with self.assertRaisesRegex(release.Failure, "No DLL"):
            self.prepare("--dll", str(replacement))
        replacement.write_bytes(b"replacement")
        run = self.prepare("--dll", str(replacement))
        dll = "1.7/Assemblies/Demo.dll"
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        write(original / dll, "installed")
        with session.staged(run):
            self.assertFalse(original.exists())
            self.assertEqual(
                (self.mods / run.folder / dll).read_bytes(), b"replacement"
            )
        self.assertEqual((original / dll).read_bytes(), b"installed")
        self.assertEqual((self.repo / "Mod" / dll).read_bytes(), b"mod")

    def test_missing_harness_assembly_restores_partly_staged_install(self):
        installed = self.mods / "Installed"
        make_mod(installed, "me.demo")
        write(installed / "notes", "keep")
        write(self.logs / "Player-prev.log", "previous")
        project = self.runplan.assets / "Harness/Missing.csproj"
        write(project, "<Project/>")
        with (
            self.assertRaisesRegex(release.Failure, "bin/Missing.dll"),
            session.staged(self.runplan),
        ):
            self.fail("ran with a missing assembly")
        self.assertEqual(list(self.mods.iterdir()), [installed])
        self.assertEqual((installed / "notes").read_text(), "keep")
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")
        self.assertEqual((self.logs / "Player-prev.log").read_text(), "previous")
        self.assertFalse(recovery.location(self.runplan).exists())
        write(project.parent / "bin/Missing.dll", "fixed")
        with session.staged(self.runplan):
            self.assertTrue(
                (self.mods / "DETest_Harness/Assemblies/Missing.dll").is_file()
            )

    def test_extra_mod_inside_install_is_restored(self):
        self.work.mkdir()
        original = self.mods / "Installed"
        make_mod(original, "extra.installed")
        write(original / release.WORKSHOP_ID, "12345")
        run = self.prepare("--with-mod", str(original))
        run.digests = {"extra.installed": workshop.folder_sum(original)}
        run.changed = set()
        with session.staged(run):
            copy = self.mods / "DETest_Extra1"
            self.assertFalse(original.exists())
            self.assertEqual(plan.package_id(copy), "extra.installed")
            self.assertFalse((copy / release.WORKSHOP_ID).exists())
            self.assertFalse(run.changed)
        self.assertEqual((original / release.WORKSHOP_ID).read_text(), "12345")
        self.assertFalse(copy.exists())

    def test_locks_exclude_other_mods(self):
        with (
            patch.object(session.sys, "platform", "darwin"),
            patch.object(workshop, "game_running", return_value=False),
            session.locked(self.runplan),
            self.assertRaises(release.Failure),
            session.locked(self.runplan),
        ):
            self.fail("lock not held")
        self.assertFalse(list(self.root.rglob(".rimworld-common-lock")))

    def test_legacy_runner_locks_in_both_start_orders(self):
        self.enterContext(patch.object(session.sys, "platform", "darwin"))
        self.enterContext(patch.object(workshop, "game_running", return_value=False))
        self.work.mkdir()
        guards = [
            folder / name
            for folder in (self.install, self.logs, self.work)
            for name in (".mlrtest-lock", ".owtest-lock")
        ]
        files = [
            folder / ".srl-ingame-tests.lock"
            for folder in (self.mods, self.logs, self.work)
        ]
        for guard in guards:
            guard.mkdir()
            with (
                self.assertRaisesRegex(release.Failure, "original runner"),
                session.locked(self.runplan),
            ):
                self.fail("legacy runner already active")
            guard.rmdir()
        for path in files:
            with path.open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (
                    self.assertRaisesRegex(release.Failure, "Another run"),
                    session.locked(self.runplan),
                ):
                    self.fail("SRL already active")
        with session.locked(self.runplan):
            self.assertFalse(any(p.is_dir() for p in self.mods.iterdir()))
            for guard in guards:
                with self.assertRaises(FileExistsError):
                    guard.mkdir()
            for path in files:
                with path.open("a") as handle, self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertFalse(any(p.exists() for p in guards))
        self.assertTrue(all(p.is_file() for p in files))
        write(guards[0], "unrelated")
        with self.assertRaises(release.Failure), session.locked(self.runplan):
            self.fail("unrecognized lock file")
        self.assertEqual(guards[0].read_text(), "unrelated")

    def test_legacy_guard_never_removes_a_replacement_lock(self):
        guard = self.install / ".owtest-lock"
        with session.legacy_guard(guard):
            replacement = self.install / "replacement"
            replacement.write_bytes(guard.read_bytes())
            identity = replacement.stat().st_ino
            replacement.replace(guard)
        self.assertTrue(guard.is_file(), "cleanup removed the replacement lock")
        self.assertEqual(guard.stat().st_ino, identity)

    def test_work_folder_without_hard_links_locks_and_archives(self):
        run = self.runplan
        with (
            patch.object(session.sys, "platform", "darwin"),
            patch.object(workshop, "game_running", return_value=False),
            patch.object(
                session.os, "link", side_effect=OSError(errno.EPERM, "No hard links")
            ),
            session.locked(run),
        ):
            for name in (".mlrtest-lock", ".owtest-lock"):
                with self.assertRaises(FileExistsError):
                    (run.work / name).mkdir()
            session.prepare_results(run)
            for text in ("first", "second"):
                write(self.launch.log, text)
                session.prepare_results(run)
        self.assertFalse(list(self.root.rglob(".*test-lock")))
        (archive,) = (run.work / "history").iterdir()
        with zipfile.ZipFile(archive) as saved:
            self.assertEqual(saved.read(self.launch.log.name), b"first")

    def test_legacy_guard_without_hard_links_does_not_replace_a_competing_lock(self):
        guard = self.install / ".owtest-lock"

        def race(source, target):
            guard.write_bytes(b"other")
            raise OSError(errno.EPERM, "No hard links")

        with (
            patch.object(session.os, "link", side_effect=race),
            self.assertRaisesRegex(release.Failure, "Another runner"),
            session.legacy_guard(guard),
        ):
            self.fail("replaced a concurrent guard")
        self.assertEqual(guard.read_bytes(), b"other")

    def test_a_full_disk_leaves_no_guard_that_blocks_the_next_run(self):
        guard = self.install / ".owtest-lock"
        full = OSError(errno.ENOSPC, "No space left on device")
        real = Path.open

        def opened(path, mode="r", *args, **kwargs):
            stream = real(path, mode, *args, **kwargs)
            if mode != "xb":
                return stream
            stream.close()  # The empty file exists before the write fails.
            broken = MagicMock()
            broken.__enter__.return_value = broken
            broken.__exit__.return_value = False
            broken.write.side_effect = full
            return broken

        with (
            patch.object(session.os, "link", side_effect=full),
            patch.object(Path, "open", opened),
            self.assertRaises(OSError) as caught,
            session.legacy_guard(guard),
        ):
            self.fail("entered without a guard")
        self.assertIs(caught.exception, full)
        self.assertFalse(guard.exists())
        guard.touch()  # Left by an earlier version or a power failure.
        with session.legacy_guard(guard):
            self.assertTrue(guard.is_file())
        self.assertFalse(guard.exists())

    def test_pending_legacy_run_blocks_staging_and_releases_the_guards(self):
        pending = self.mods / ".srl-ingame-tests.pending"
        pending.mkdir()
        with (
            patch.object(session.sys, "platform", "darwin"),
            patch.object(workshop, "game_running", return_value=False),
        ):
            with (
                self.assertRaisesRegex(release.Failure, "original runner"),
                session.locked(self.runplan),
            ):
                self.fail("ignored a pending recovery")
            self.assertTrue(pending.is_dir())
            self.assertFalse(list(self.root.rglob(".*test-lock")))
            pending.rmdir()
            with session.locked(self.runplan):
                self.assertTrue((self.install / ".owtest-lock").is_file())

    @unittest.skipUnless(shutil.which("dotnet"), "needs the .NET SDK")
    def test_deploy_cannot_replace_a_staged_copy_or_block_restoration(self):
        self.enterContext(patch.object(session.sys, "platform", "darwin"))
        self.enterContext(patch.object(workshop, "game_running", return_value=False))
        project = self.repo / "Source/Demo.csproj"
        write(
            project,
            """<Project>
  <PropertyGroup>
    <RWSource>../Mod</RWSource>
    <RWDll>1.7/Assemblies/Demo.dll</RWDll>
    <TargetPath>$(RWSource)/$(RWDll)</TargetPath>
  </PropertyGroup>
  <Import Project="../Tests/Deploy/RimWorld.targets" />
</Project>""",
        )
        write(
            self.repo / "Tests/Deploy/RimWorld.targets",
            (HERE / "Deploy/RimWorld.targets").read_text(),
        )

        def deploy(name):
            return subprocess.run(
                [
                    "dotnet",
                    "msbuild",
                    str(project),
                    "-nologo",
                    "-nodeReuse:false",
                    "-t:DeployToRimWorld",
                    "-p:DeployToRimWorld=true",
                    "-p:Configuration=Release",
                    f"-p:RimWorldInstallDir={self.install}",
                    f"-p:RimWorldModsDir={self.mods}",
                    f"-p:RimWorldModFolderName={name}",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=90,
            )

        original = self.mods / "Demo"
        make_mod(original, "me.demo")
        write(original / "original", "mine")
        staged = self.mods / self.runplan.folder
        with session.locked(self.runplan), session.staged(self.runplan):
            write(staged / "test-only", "keep")
            for name in (original.name, staged.name):
                with self.subTest(name=name):
                    result = deploy(name)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Cannot lock", result.stdout + result.stderr)
                    self.assertFalse(original.exists())
                    self.assertEqual((staged / "test-only").read_text(), "keep")
        self.assertEqual((original / "original").read_text(), "mine")
        self.assertFalse(recovery.location(self.runplan).exists())
        # The runner leaves a persistent lock file. Once it exits, deployment works again.
        result = deploy(original.name)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((original / "1.7/Assemblies/Demo.dll").read_text(), "mod")

    def test_interrupted_stage_restores_links_and_logs(self):
        self.work.mkdir()
        original = self.mods / "Existing"
        make_mod(original, "me.demo")
        linked = self.mods / "Linked"
        linked.symlink_to(original.name)
        make_mod(self.mods / "Other", "other.mod")
        with self.assertRaises(KeyboardInterrupt), session.staged(self.runplan):
            self.assertFalse(linked.is_symlink())
            self.assertTrue((self.mods / "Other").is_dir())
            (self.logs / "Player.log").write_text("new")
            (self.logs / "Player-prev.log").write_text("more")
            raise KeyboardInterrupt()
        self.assertTrue(linked.is_symlink())
        self.assertEqual(os.readlink(linked), original.name)
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")
        self.assertFalse((self.logs / "Player-prev.log").exists())
        self.assertEqual(
            {p.name for p in self.mods.iterdir()}, {"Other", "Linked", "Existing"}
        )
        self.assertFalse(list(self.work.iterdir()))

    def test_an_installed_copy_of_the_harness_moves_aside_for_the_run(self):
        self.work.mkdir()
        debug = self.mods / "MyDebugHarness"
        make_mod(debug, "Demo.Harness")
        write(debug / "Assemblies/old.dll", "stale")
        with session.staged(self.runplan):
            self.assertFalse(debug.exists())
            self.assertEqual(
                sorted(p.name for p in self.mods.iterdir()),
                ["DETest_Demo", "DETest_Harness"],
            )
        self.assertEqual((debug / "Assemblies/old.dll").read_text(), "stale")
        self.assertEqual([p.name for p in self.mods.iterdir()], [debug.name])

    def test_restore_conflict_preserves_both(self):
        self.work.mkdir()
        original = self.mods / "Existing"
        make_mod(original, "me.demo")
        with self.assertRaises(release.Failure), session.staged(self.runplan):
            write(original / "new", "new files")
        self.assertTrue(
            (
                recovery.location(self.runplan) / "parked-mods/Existing/About/About.xml"
            ).is_file()
        )
        self.assertEqual((original / "new").read_text(), "new files")
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")

    def test_unowned_work_and_test_mod_are_preserved(self):
        write(self.runplan.savedata / "keep", "save")
        with self.assertRaises(release.Failure):
            session.reset_owned(self.runplan.savedata, "DETEST")
        self.assertTrue((self.runplan.savedata / "keep").exists())
        make_mod(self.mods / "DETest_Demo", "unrelated.mod")
        with self.assertRaises(release.Failure), session.staged(self.runplan):
            self.fail("overwrote an unrelated mod")

    def test_changed_during_run(self):
        row = ("some.mod", "workshop 9", "1", "", "", "sum")
        path = self.root / "mods.tsv"
        runner.write_list(path, [(row, "as tested")], {"some.mod"})
        rows = workshop.read_rows(path, workshop.LIST_HEADER)
        self.assertEqual(workshop.record(None, rows, {"some.mod"})[0], [])

    def test_check_mods_includes_all_groups_and_scenario_dependencies_without_launching(
        self,
    ):
        write(
            self.repo / release.SETTINGS,
            SETTINGS
            + """
mods = [{workshop_id = "222", package_id = "first.mod", name = "First"}]
[[tests.groups]]
name = "second"
configs = ["core"]
mods = [{workshop_id = "333", package_id = "second.mod", name = "Second"}]
""",
        )
        write(self.profile, PROFILE.replace('"$mod",', '"$mod", "someone.addon",'))
        run = self.prepare("--check-mods")
        expected = [
            ("first.mod", "222"),
            ("second.mod", "333"),
            ("someone.addon", "111"),
        ]
        entries = [(pid, run.place.workshop / item) for pid, item in expected]
        self.assertEqual(runner.entries(run), entries)
        for pid, folder in entries:
            make_mod(folder, pid)
        write(run.place.managed / "Assembly-CSharp.dll", "game")
        rows = [workshop.game_line(run.place)[0]]
        rows.extend(workshop.mod_line(run.place, pid, path)[0] for pid, path in entries)
        original = workshop.tested_text(rows)
        write(run.proj.tested_path, original)
        with (
            patch.object(session, "locked") as lock,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(runner.execute(run), 0, output.getvalue())
            write(run.place.workshop / "333/changed", "update")
            self.assertEqual(runner.execute(run), 1)
            self.assertIn(
                "differ from the versions last tested: second.mod", output.getvalue()
            )
            lock.assert_not_called()
        self.assertFalse(self.work.exists())
        self.assertEqual(run.proj.tested_path.read_text(), original)

    def test_check_mods_falls_back_to_recorded_workshop_items_only(self):
        write(self.profile, PROFILE.replace('[workshop]\n"someone.addon" = "111"', ""))
        run = self.prepare("--check-mods")
        rows = [
            (workshop.GAME_ID, workshop.GAME_SOURCE, "1.7", "", "", "game"),
            ("demo.local", "folder /local", "", "", "", "folder"),
            ("demo.remote", "workshop 456", "", "", "", "remote"),
        ]
        write(run.proj.tested_path, workshop.tested_text(rows))
        self.assertEqual(
            runner.entries(run), [("demo.remote", run.place.workshop / "456")]
        )
        self.assertEqual(runner.entries(self.prepare("--check-mods", "save")), [])
        write(run.proj.tested_path, workshop.tested_text(rows).replace("456", "../456"))
        with self.assertRaisesRegex(release.Failure, "Invalid Workshop ID"):
            runner.execute(run)
        self.assertFalse(self.work.exists())

    def execute_fixture(self, run, play):
        with (
            patch.object(workshop, "game_running", return_value=False),
            patch.object(session.sys, "platform", "darwin"),
            patch.object(subprocess, "call", return_value=0),
            patch.object(runner, "play", side_effect=play),
        ):
            return runner.execute(run)

    def test_an_inventory_that_isn_t_utf8_is_named(self):
        run = self.runplan
        run.args.package = self.repo / "Mod"
        run.args.inventory = self.root / "inventory"
        run.args.inventory.write_bytes(b"M\xfcller")
        with self.assertRaisesRegex(
            release.Failure, "inventory: invalid UTF-8 at byte 1"
        ):
            session.build(run)

    def test_game_update_blocks_a_package_and_preserves_the_tested_game_version(self):
        dll = self.runplan.place.managed / "Assembly-CSharp.dll"
        tested = self.runplan.proj.tested_path
        inventory = self.root / "inventory"
        write(inventory, release.folder_inventory(self.repo / "Mod"))
        old = workshop.tested_text(
            [(workshop.GAME_ID, workshop.GAME_SOURCE, "1.6", "", "", "old")]
        )
        write(tested, old)

        def update(run, launch):
            dll.write_bytes(b"updated game")
            return logs.Result(True, 1, 0, logs.active(launch), [], [])

        for packaged in (False, True):
            with self.subTest(packaged=packaged):
                write(dll, "before")
                args = (
                    ["--package", str(self.repo / "Mod"), "--inventory", str(inventory)]
                    if packaged
                    else ["--record-mods"]
                )
                run = self.prepare("--config", "core", *args)
                self.assertEqual(self.execute_fixture(run, update), int(packaged))
                self.assertEqual(run.changed, {workshop.GAME_ID})
                self.assertIn(
                    "changed during the run", (run.results / "mods.tsv").read_text()
                )
                self.assertEqual(tested.read_text(), old)

    def test_record_mods_updates_only_loaded_versions_at_the_selected_path(self):
        original = self.runplan.proj.tested_path
        write(original, "leave this file alone")
        selected = self.root / "record.tsv"
        write(self.runplan.place.managed / "Assembly-CSharp.dll", "game")
        extra = self.runplan.place.workshop / "222"
        make_mod(extra, "extra.mod")
        untouched = ("another.mod", "workshop 333", "", "", "", "untouched")
        write(
            selected,
            workshop.tested_text(
                [untouched, ("extra.mod", "workshop 222", "", "", "", "old")]
            ),
        )
        with patch.dict(os.environ, DE_TESTED_MODS=str(selected)):
            run = self.prepare(
                "--config", "core", "--record-mods", "--with-mod", str(extra)
            )
        self.assertEqual(run.proj.tested_path, selected)
        self.assertEqual(
            self.execute_fixture(
                run,
                lambda _, launch: logs.Result(True, 1, 0, logs.active(launch), [], []),
            ),
            0,
        )
        expected = [
            workshop.game_line(run.place)[0],
            untouched,
            workshop.mod_line(run.place, "extra.mod", extra)[0],
        ]
        self.assertEqual(selected.read_text(), workshop.tested_text(expected))
        self.assertEqual(original.read_text(), "leave this file alone")

    def test_record_mods_keeps_previous_record_when_second_launch_fails_or_skips(self):
        path = self.runplan.proj.tested_path
        original = workshop.tested_text(
            [("old.mod", "workshop 456", "", "", "", "old")]
        )
        write(path, original)
        write(self.runplan.place.managed / "Assembly-CSharp.dll", "game")
        for skip in (False, True):
            with self.subTest(skip=skip):
                run = self.prepare("--config", "core", "--record-mods")
                second = logs.Result(
                    True,
                    0,
                    0,
                    logs.active(run.launches[1]),
                    [],
                    [] if skip else ["failed"],
                    "unavailable" if skip else "",
                )
                self.assertEqual(
                    self.execute_fixture(run, [self.inspect(self.text), second]), 1
                )
                self.assertEqual(path.read_text(), original)

    def test_missing_scenario_item_skips_only_its_launch_and_restores_the_local_copy(
        self,
    ):
        write(
            self.profile,
            PROFILE.replace(
                'mods = ["$extras", "demo.harness"]',
                'mods = ["$extras", "someone.addon", "demo.harness"]',
            ),
        )
        local = self.mods / "Local"
        make_mod(local, "someone.addon")
        write(local / "notes", "local version")
        inventory = self.root / "inventory"
        write(inventory, release.folder_inventory(self.repo / "Mod"))

        def play(run, launch):
            self.assertEqual(launch.name, "save")
            self.assertFalse(local.exists())
            return logs.Result(True, 1, 0, logs.active(launch), [], [])

        for packaged in (False, True):
            with self.subTest(packaged=packaged):
                args = (
                    ["--package", str(self.repo / "Mod"), "--inventory", str(inventory)]
                    if packaged
                    else []
                )
                run = self.prepare("--config", "core", *args)
                self.assertEqual(self.execute_fixture(run, play), int(packaged))
                rows = workshop.read_rows(
                    run.results / "outcomes.tsv", release.OUTCOMES_HEADER
                )
                self.assertEqual([row[2] for row in rows], ["PASSED", "SKIPPED"])
                self.assertEqual(rows[1][-1], "needs someone.addon")
                self.assertEqual((local / "notes").read_text(), "local version")

    def test_missing_base_mod_stops_before_staging(self):
        write(
            self.repo / release.SETTINGS,
            SETTINGS.replace(
                "[tests.configs]",
                'base_mods = [{workshop_id="222", package_id="base.mod", name="Required"}]\n[tests.configs]',
            ),
        )
        write(self.profile, PROFILE.replace('"$mod",', '"$mod", "base.mod",'))
        run = self.prepare("--config", "core")
        with (
            patch.object(session, "locked") as lock,
            self.assertRaisesRegex(
                release.Failure, "Missing required base mod Required"
            ),
        ):
            runner.execute(run)
        lock.assert_not_called()
        self.assertFalse(self.work.exists())

    def test_changed_scenario_dependency_blocks_only_packaged_runs(self):
        write(self.profile, PROFILE.replace('"$mod",', '"$mod", "someone.addon",'))
        mod = self.root / "workshop/111"
        make_mod(mod, "someone.addon")
        inventory = self.root / "inventory"
        write(inventory, release.folder_inventory(self.repo / "Mod"))
        for packaged, during in ((False, False), (True, False), (True, True)):
            with self.subTest(package=packaged, during=during):
                args = (
                    ["--package", str(self.repo / "Mod"), "--inventory", str(inventory)]
                    if packaged
                    else []
                )
                run = self.prepare("--config", "core", *args)
                write(mod / "file", "original")

                def change(*args):
                    write(mod / "file", "changed")
                    return 0

                with (
                    patch.object(workshop, "game_running", return_value=False),
                    patch.object(session.sys, "platform", "darwin"),
                    patch.object(
                        session, "build", side_effect=None if during else change
                    ),
                    patch.object(
                        runner,
                        "run_launches",
                        side_effect=change if during else None,
                        return_value=0,
                    ),
                ):
                    self.assertEqual(runner.execute(run), int(packaged))
                self.assertEqual(run.changed, {"someone.addon"})
                self.assertIn(
                    "changed during the run", (run.results / "mods.tsv").read_text()
                )

    def test_final_package_copy_is_checked_after_last_launch(self):
        run = self.runplan
        run.launches = [self.launch]
        run.inventory = release.folder_inventory(self.repo / "Mod")
        run.results.mkdir(parents=True)

        def change(*args):
            write(self.mods / run.folder / "extra", "modified")
            return self.inspect(self.text)

        with session.staged(run), patch.object(runner, "play", side_effect=change):
            self.assertEqual(runner.run_launches(run, io.StringIO()), 1)

    def test_missing_dlc_fails_even_after_a_passing_configuration(self):
        run = self.prepare("--config", "core", "--config", "all", "save")
        run.args.package = self.repo / "Mod"
        run.results.mkdir(parents=True)
        table = io.StringIO()
        with patch.object(runner, "play", return_value=self.inspect(self.text)) as play:
            self.assertEqual(runner.run_launches(run, table), 1)
            play.assert_called_once_with(run, run.launches[0])
        self.assertIn("core\tsave\tPASSED", table.getvalue())
        self.assertIn("all\t*\tNOT RUN", table.getvalue())
        self.assertIn("not installed: Biotech", table.getvalue())

    def test_skipped_launch_after_a_pass_fails_only_for_a_package(self):
        self.runplan.results.mkdir(parents=True)
        for packaged in (False, True):
            for source in ("prerequisite", "harness"):
                with self.subTest(packaged=packaged, source=source):
                    run = self.prepare("--config", "core")
                    if packaged:
                        run.args.package = self.repo / "Mod"
                    results = [self.inspect(self.text)]
                    if source == "prerequisite":
                        run.launches[1].scenario.needs = ["Biotech"]
                    else:
                        results.append(
                            logs.Result(
                                True,
                                0,
                                0,
                                logs.active(run.launches[1]),
                                [],
                                [],
                                skip="unavailable",
                            )
                        )
                    table = io.StringIO()
                    with patch.object(runner, "play", side_effect=results) as play:
                        self.assertEqual(runner.run_launches(run, table), int(packaged))
                    self.assertEqual(play.call_count, len(results))
                    self.assertIn("core\tsave\tPASSED", table.getvalue())
                    self.assertIn("core\tload\tSKIPPED", table.getvalue())

    def test_launch_diagnostics_include_screenshots_early_errors_and_failed_parent(
        self,
    ):
        run = self.runplan
        run.results.mkdir(parents=True)
        save, load = run.launches
        load.scenario.need_pass = False
        screenshot = save.out / "save.png"

        def play(run, launch):
            if launch is save:
                screenshot.write_bytes(b"image")
                return logs.Result(True, 3, 2, logs.active(launch), [], ["save failed"])
            return logs.Result(True, 1, 0, logs.active(launch), [], ["load failed"])

        table = io.StringIO()
        with (
            patch.object(runner, "play", side_effect=play),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(runner.run_launches(run, table), 1)
        console = output.getvalue()
        self.assertIn(
            "Engine logged 2 early error(s). These block release qualification.",
            console,
        )
        self.assertEqual(console.count(f"Screenshot: {screenshot}"), 1)
        _, heading, summary = console.partition("\nSummary\n")
        self.assertTrue(heading, console)
        reason = "load failed; it builds on save, which failed"
        self.assertIn("FAILED core: save", summary)
        self.assertIn("FAILED core: load", summary)
        self.assertIn(reason, summary)
        rows = [line.split("\t") for line in table.getvalue().splitlines()]
        self.assertEqual(rows[0][:5], ["core", "save", "FAILED", "3", "2"])
        self.assertEqual(rows[1][-1], reason)

    def test_skipped_parent_also_skips_its_child(self):
        run = self.runplan
        run.results.mkdir(parents=True)
        run.args.package = self.repo / "Mod"
        run.launches[0].scenario.needs = ["Biotech"]
        table = io.StringIO()
        with patch.object(runner, "play") as play:
            self.assertEqual(runner.run_launches(run, table), 1)
            play.assert_not_called()
        self.assertIn("core\tsave\tSKIPPED", table.getvalue())
        self.assertIn("core\tload\tSKIPPED", table.getvalue())
        self.assertIn("needs save to pass", table.getvalue())

    def test_package_tamper_stops_next_launch(self):
        run = self.runplan
        run.results.mkdir(parents=True)
        run.inventory = release.folder_inventory(self.repo / "Mod")

        def alter(*args):
            (self.mods / run.folder / "extra").touch()
            return self.inspect(self.text)

        with (
            session.staged(run),
            patch.object(runner, "play", side_effect=alter) as play,
        ):
            table = io.StringIO()
            self.assertEqual(runner.run_launches(run, table), 1)
            self.assertEqual(play.call_count, 1)
            self.assertIn("package copy changed", table.getvalue())

    def settings_seen(self, run):
        """Only core writes settings, so stale snapshots show up in the next configuration."""
        run.results.mkdir(parents=True, exist_ok=True)
        observed = []

        def play(run, launch):
            observed.append(
                (
                    launch.config,
                    launch.name,
                    run.settings.read_text() if run.settings.exists() else None,
                )
            )
            if launch.config == "core":
                run.settings.write_text(launch.name)
            return logs.Result(True, 1, 0, logs.active(launch), [], [])

        with patch.object(runner, "play", side_effect=play):
            self.assertEqual(runner.run_launches(run, io.StringIO()), 0)
        return observed

    def test_launches_inherit_the_named_parent_and_reset_between_configurations(self):
        write(
            self.repo / release.SETTINGS,
            SETTINGS.replace(
                'scenarios = ["save", "load"]',
                'scenarios = ["save", "load", "sibling"]',
            ),
        )
        write(self.profile, PROFILE + '\n[scenario.sibling]\nparent = "save"\n')
        (self.runplan.place.app / "Data/Biotech").mkdir()
        self.assertEqual(
            self.settings_seen(self.prepare()),
            [
                ("core", "save", None),
                ("core", "load", "save"),
                ("core", "sibling", "save"),
                ("all", "save", None),
                ("all", "load", None),
                ("all", "sibling", None),
            ],
        )

    def test_launch_settings_precedence_is_explicit_then_fixture_then_parent(self):
        write(self.profile, PROFILE + 'settings = "load.xml"\n')
        write(self.profile.parent / "load.xml", "<fixture/>")
        explicit = self.root / self.runplan.settings.name
        explicit.write_text("<chosen/>")
        for args, expected in (
            ([], [None, "<fixture/>"]),
            (["--mod-config", str(explicit)], ["<chosen/>", "<chosen/>"]),
        ):
            with self.subTest(args=args):
                run = self.prepare("--config", "core", *args)
                self.assertEqual(
                    [text for _, _, text in self.settings_seen(run)], expected
                )
        self.assertEqual(explicit.read_text(), "<chosen/>")
        self.assertEqual((self.profile.parent / "load.xml").read_text(), "<fixture/>")

    def test_scenario_fixture_needs_a_class_and_an_existing_file(self):
        write(self.profile, PROFILE + 'settings = "missing.xml"\n')
        with self.assertRaisesRegex(release.Failure, "Missing file or folder"):
            self.prepare()
        profile = PROFILE.replace('settings = "DemoSettings"', "")
        write(self.profile, profile + 'settings = "load.xml"\n')
        write(self.profile.parent / "load.xml", "<fixture/>")
        with self.assertRaisesRegex(release.Failure, "Invalid settings in load"):
            self.prepare()
        write(self.profile, profile)
        run = self.prepare("--config", "core")
        run.savedata.mkdir(parents=True)
        runner.configure(run, run.launches[1], {"save": b"parent"})
        self.assertEqual(list((run.savedata / "Config").glob("Mod_*.xml")), [])

    def test_explicit_settings_override_inherited_settings(self):
        own = self.root / self.runplan.settings.name
        write(own, "<chosen/>")
        run = self.prepare("--mod-config", str(own))
        run.savedata.mkdir(parents=True)
        for launch in run.launches:
            runner.configure(run, launch, {"save": b"parent"})
            self.assertEqual(run.settings.read_text(), "<chosen/>")

    def test_scenario_lists_are_independent(self):
        self.profile.write_text(
            PROFILE.replace('mods = ["$extras", "demo.harness"]', "").replace(
                "[defaults]", '[defaults]\nargs = ["abc"]'
            )
        )
        path = self.repo / release.SETTINGS
        path.write_text(SETTINGS.replace('without_mod = ["load"]', ""))
        run = self.prepare()
        run.scenarios["load"].mods.insert(0, "extra.mod")
        run.scenarios["load"].args.append("another")
        self.assertEqual(
            run.scenarios["save"].mods, ["$extras", "$mod", "demo.harness"]
        )
        self.assertEqual(run.profile["defaults"]["args"], ["abc"])

    def test_abort_text_and_duplicate_results(self):
        abort = self.text.replace(
            "PASS scenario=save checks=3", "FAIL checks=0 aborted: no colony saved"
        )
        self.assertIn("aborted: no colony saved", str(self.inspect(abort).problems))
        self.assertIn("ambiguous", str(self.inspect(self.text * 2).problems))

    def test_standalone_result_belongs_to_one_earlier_start(self):
        before, result = self.text.split(INFO + "[DETEST] RESULT ")
        start = next(line for line in before.splitlines() if "start scenario" in line)
        end = INFO + "[DETEST] RESULT " + result
        for bad in (end + before, start + "\n" + self.text, self.text + start):
            with self.subTest(bad=bad):
                self.assertIn(
                    "duplicate or out-of-order start", self.inspect(bad).problems[0]
                )
        for fields in ("run=other", "run=abc run=abc"):
            bad = self.text.replace("checks=3", fields + " checks=3")
            self.assertIn("wrong result ID", self.inspect(bad).problems[0])
        good = self.text.replace(
            "checks=3", "run=abc checks=3 : run=other scenario=other"
        )
        self.assertFalse(self.inspect(good).problems)

    def test_result_identity_and_checks_cannot_come_from_the_reason(self):
        for fields in (
            "scenario=other checks=3 : expected scenario=save",
            "scenario=save scenario=other checks=3",
            "checks=3 : scenario=save",
            "scenario=save : checks=3",
        ):
            with self.subTest(fields=fields):
                bad = self.text.replace("scenario=save checks=3", fields)
                self.assertTrue(self.inspect(bad).problems)

    def test_abort_before_start_does_not_time_out_during_exit_grace(self):
        run = self.runplan
        run.start_timeout = 1
        run.results.mkdir(parents=True)
        log = (
            f"{INFO}Command line arguments: -detestrun=core-save-{os.getpid()}-abc\n"
            f"{INFO}[DETEST] RESULT FAIL checks=0 aborted: no save\n"
        )
        with (
            patch.object(runner.subprocess, "Popen") as process,
            patch.object(runner, "stop"),
            patch.object(runner, "wait_game", side_effect=[False, False, True]),
            patch.object(runner.secrets, "token_hex", return_value="abc"),
            patch.object(runner, "player_log", return_value=log),
            patch.object(runner.time, "monotonic", side_effect=[0, 0.1, 1.1]),
        ):
            process.return_value.returncode = 0
            result = runner.play(run, self.launch)
        self.assertIn("aborted: no save", str(result.problems))
        self.assertNotIn("within 1 s", str(result.problems))

    def test_extended_exit_grace_still_respects_overall_timeout(self):
        write(self.profile, "exit_grace = 45\n" + PROFILE)
        run = self.prepare("--config", "core")
        run.timeout = 20
        run.results.mkdir(parents=True)
        log = self.text.replace("run=abc", f"run=core-save-{os.getpid()}-abc")
        with (
            patch.object(runner.subprocess, "Popen"),
            patch.object(runner, "stop"),
            patch.object(runner, "wait_game", return_value=False),
            patch.object(runner.secrets, "token_hex", return_value="abc"),
            patch.object(runner, "player_log", return_value=log),
            patch.object(runner.time, "monotonic", side_effect=[0, 0.1, 16, 20]),
        ):
            result = runner.play(run, run.launches[0])
        self.assertEqual(result.problems, ["the game was stopped after 20s"])

    def test_alternate_first_status_and_mod_membership(self):
        self.runplan.profile.update(log_format="test", check_mod_order=False)
        listing = " with mods:\n  - ludeon.rimworld\n  - demo.harness\n  - Me.Demo\n"
        text = (
            listing
            + INFO
            + "[DETEST] TEST one FAIL: expected PASS: abc SKIP: b\n"
            + self.text
        )
        result = self.inspect(text)
        self.assertEqual((result.checks, result.skips), (0, []))
        self.assertIn("failed check: one", result.problems)
        passed = text.replace("one FAIL:", "one PASS:")
        self.assertFalse(self.inspect(passed).problems)
        self.assertTrue(self.inspect(passed.replace("Me.Demo", "wrong.mod")).problems)

    def test_alternate_log_reports_every_check_it_cannot_read(self):
        self.runplan.profile.update(log_format="test", check_mod_order=False)
        listing = " with mods:\n  - ludeon.rimworld\n  - demo.harness\n  - me.demo\n"
        text = listing + INFO + "[DETEST] TEST one PASS: ok\n" + self.text
        self.assertFalse(self.inspect(text).problems)
        for line, problem in (
            ("TEST b FAIL: broken", "failed check: b"),
            ("TEST b FAIL:", "failed check: b"),
            ("TEST b FAIL", "unreadable check: TEST b FAIL"),
            ("TEST b FAILED: broken", "unreadable check: TEST b FAILED: broken"),
            ("TEST b fail: broken", "unreadable check: TEST b fail: broken"),
            ("TEST FAIL: broken", "unreadable check: TEST FAIL: broken"),
            ("TEST: b", "unreadable check: TEST: b"),
            ("TEST", "unreadable check: TEST"),
            ("TESTING b", ""),
        ):
            with self.subTest(line=line):
                result = self.inspect(text + INFO + f"[DETEST] {line}\r\n")
                self.assertEqual(result.problems, [problem] if problem else [])
                self.assertEqual(result.checks, 1)

    def test_alternate_log_checks_the_totals_of_a_pass(self):
        self.runplan.profile.update(log_format="test", check_mod_order=False)
        listing = " with mods:\n  - ludeon.rimworld\n  - demo.harness\n  - me.demo\n"
        text = listing + INFO + "[DETEST] TEST one PASS: ok\n" + self.text
        for totals, problems in (
            ("tests=1 failed=0 errors=0", []),
            ("tests=1 failed=1 errors=0", ["RESULT PASS with failed=1"]),
            ("tests=1 failed=0 errors=2", ["RESULT PASS with errors=2"]),
            # Free text after the totals isn't one of them.
            ("tests=1 failed=0 : allowed errors=2", []),
        ):
            with self.subTest(totals=totals):
                result = self.inspect(text.replace("checks=3", totals))
                self.assertEqual(result.problems, problems)

    def test_alternate_summary_cannot_hide_missing_or_extra_records(self):
        self.runplan.profile["log_format"] = "test"
        listing = " with mods:\n  - ludeon.rimworld\n  - me.demo\n  - demo.harness\n"
        check = INFO + "[DETEST] TEST ready PASS: ok\n"
        skip = INFO + "[DETEST] TEST optional SKIP: no DLC\n"
        text = listing + self.text.replace(
            INFO + "[DETEST] SKIP a dependency: not loaded\n", check + skip
        )
        for fields in (
            "tests=1",
            "tests=1 skipped=1",
            "tests=2 skipped=1",
            "ticks=31 : skipped=9 tests=9 scenario=other",
        ):
            result = self.inspect(text.replace("checks=3", fields))
            self.assertEqual((result.problems, result.skips), ([], ["optional"]))
        for fields, records, problem in (
            ("tests=2 skipped=1", check, "skipped=1"),
            ("tests=1 skipped=1", check, "skipped=1"),
            ("tests=1 skipped=0", check + skip, "skipped=0"),
            ("tests=2", check, "tests=2"),
            ("tests=0 skipped=0", check, "tests=0"),
            ("tests=1", check * 2, "tests=1"),
            ("tests=bad", check, "tests=bad"),
            ("tests=1 tests=1", check, "tests="),
            ("skipped=1 skipped=1", check + skip, "skipped="),
        ):
            with self.subTest(fields=fields, records=records):
                bad = text.replace(check + skip, records).replace("checks=3", fields)
                self.assertIn(problem, self.inspect(bad).problems[0])
        for status in ("PASS", "SKIP"):
            bad = text.replace(
                "PASS scenario=save checks=3",
                f"{status} scenario=other : expected scenario=save",
            )
            self.assertIn("wrong RESULT", self.inspect(bad).problems[0])

    def test_launches_never_share_a_log_file(self):
        settings = (
            SETTINGS.replace('["save", "load"]', '["save", "dlc-save"]')
            .replace('without_mod = ["load"]', "without_mod = []")
            .replace('all = ["Biotech"]', 'Core-DLC = ["Biotech"]')
            .replace('["core","all"]', '["core","Core-DLC"]')
        )
        write(self.repo / release.SETTINGS, settings)
        profile = PROFILE.partition("[scenario.load]")[0]
        both = ("--config", "core", "--config", "Core-DLC")
        for layout in ("flat", "player"):
            write(self.profile, f'layout = "{layout}"\n' + profile)
            with self.assertRaisesRegex(
                release.Failure,
                "core dlc-save and Core-DLC save would share the log file .*save.log",
            ):
                self.prepare(*both)
            # Each alone is fine, as is a folder for each configuration.
            self.assertEqual(len(self.prepare("--config", "core").launches), 2)
            self.assertEqual(len(self.prepare(*both, "save").launches), 2)
        write(self.profile, 'layout = "per-config"\n' + profile)
        self.assertEqual(len({x.log for x in self.prepare(*both).launches}), 4)

    def test_missing_reference_messages_only_come_from_game_diagnostics(self):
        text = "\r\n".join(
            (
                INFO + "[DETEST] PASS ignored " + MISSING,
                WARN
                + "A hidden ritual precept was missing, adding: Funeral (no corpse)",
                WARN
                + "Could not resolve reference to Thing with loadID Thing_42. Resolving reference by using thingIDNumber instead (back-compat).",
                WARN.replace("Verse", "Other") + MISSING,
                "    " + MISSING,
            )
        )
        self.assertEqual(list(logs.missing_references(text)), [])
        text = "\r\n".join(
            (
                WARN + MISSING,
                INFO + "Loading game from file Test colony with mods:",
                WARN
                + "Could not resolve reference to object with loadID Thing_Human4415 of type Verse.Pawn.",
                WARN + 'Pawn Paulo has relation "Lover" with null pawn after loading.',
                INFO + "Loading game from file Second with mods:",
                ERROR
                + "Could not resolve reference to object with loadID Faction_1 of type RimWorld.Faction.",
                WARN
                + "Trying to save reference to a discarded thing Fred with saveDestroyedThings=true.",
            )
        )
        self.assertEqual(
            list(logs.missing_references(text)),
            [
                (None, "Thing_Human4415"),
                ("Test colony", "Thing_Human4415"),
                ("Test colony", None),
                ("Second", "Faction_1"),
                (None, None),
            ],
        )

    def test_broken_save_survives_config_reset_load_and_result_rotation(self):
        write(self.profile, 'layout = "per-config"\n' + PROFILE)
        (self.install / "RimWorld.app/Data/Biotech").mkdir()
        self.runplan = run = self.prepare("--config", "core", "--config", "all")
        self.launch = run.launches[0]
        output = self.launch_game("missing-reference", expected=0)
        self.assertEqual(output.count("Preserved test save"), 4)
        for phase in run.launches:
            folder = phase.log.with_suffix(".saves")
            (path,) = folder.glob("*.rws")
            self.assertEqual(path.name, "Test colony.rws")
            self.assertIn(str(path), output)
            saved = path.read_bytes()
            self.assertIn(b"</otherPawn>\r\n", saved)
            self.assertEqual(b"biotech" in saved, phase.config == "all")
            self.assertIn(b"me.demo", saved)
        core = run.results / "core/player-save.saves/Test colony.rws"
        original = core.read_bytes()
        self.assertEqual(
            original,
            (run.results / "core/player-load.saves/Test colony.rws").read_bytes(),
        )
        self.assertNotEqual(
            original, (run.savedata / "Saves/Test colony.rws").read_bytes()
        )
        self.runplan = self.prepare("--config", "core")
        self.launch = self.runplan.launches[0]
        self.launch_game("", expected=0)
        (previous,) = run.work.glob("previous-*")
        self.assertFalse(core.exists())
        self.assertEqual(
            (previous / core.relative_to(run.results)).read_bytes(), original
        )
        self.assertTrue(
            (run.results / "all/player-save.saves/Test colony.rws").is_file()
        )
        self.launch_game("", expected=0)
        with zipfile.ZipFile(session.history_path(previous)) as archive:
            self.assertEqual(
                archive.read("core/player-save.saves/Test colony.rws"), original
            )

    def test_only_the_batch_phase_with_the_warning_gets_a_save(self):
        run = self.paired("--config", "core")
        output = self.launch_game("missing-reference", expected=0)
        self.assertEqual(output.count("Preserved test save"), 1)
        first, second = run.launches
        self.assertTrue((first.log.with_suffix(".saves") / "Test colony.rws").is_file())
        self.assertFalse(second.log.with_suffix(".saves").exists())

    def test_preserve_reports_a_failed_copy_without_leaving_a_partial_save(self):
        run = self.runplan
        run.results.mkdir(parents=True)
        path = run.savedata / "Saves/test.rws"
        write(path, "intact")

        def disk_full(source, target):
            target.write_bytes(b"par")
            raise OSError(errno.ENOSPC, "disk full")

        with (
            patch.object(shutil, "copyfile", side_effect=disk_full),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            saves.preserve(run, self.launch, WARN + MISSING, {})
        self.assertIn("Could not preserve", out.getvalue())
        self.assertIn("disk full", out.getvalue())
        self.assertEqual(path.read_text(), "intact")
        self.assertFalse(list(run.results.rglob("*.rws")))

    def test_preserve_prefers_changed_saves_and_keeps_ambiguous_candidates(self):
        run = self.runplan
        run.results.mkdir(parents=True)
        folder = run.savedata / "Saves"
        write(folder / "old.rws", "<otherPawn>Thing_Human4415</otherPawn>")
        write(folder / "changed.rws", "before")
        before = saves.snapshot(run.savedata)
        write(folder / "changed.rws", "after")
        write(folder / "new.RWS", "unreadable XML")
        write(folder / "ignore.txt", "not a colony")
        saves.preserve(run, self.launch, WARN + MISSING, before)
        copies = self.launch.log.with_suffix(".saves")
        self.assertEqual(
            {
                p.name: p.read_text()
                for p in copies.iterdir()
                if not p.name.startswith(".")
            },
            {"changed.rws": "after", "new.RWS": "unreadable XML"},
        )

    def test_preserve_never_follows_links_or_load_names_outside_the_run(self):
        run = self.runplan
        run.results.mkdir(parents=True)
        folder = run.savedata / "Saves"
        outside = self.root / "outside"
        write(outside / "personal.rws", "private")
        session.reset_owned(run.savedata, run.tag)
        folder.symlink_to(outside)
        copies = self.launch.log.with_suffix(".saves")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            saves.preserve(run, self.launch, WARN + MISSING, {})
            folder.unlink()
            folder.mkdir()
            (folder / "link.rws").symlink_to(outside / "personal.rws")
            saves.preserve(run, self.launch, WARN + MISSING, {})
            write(folder / "other.rws", "unrelated")
            saves.preserve(
                run,
                self.launch,
                INFO
                + f"Loading game from file {outside}/personal with mods:\n"
                + WARN
                + 'Pawn Paulo has relation "Lover" with null pawn after loading.',
                {},
            )
            self.assertFalse(copies.exists())
            copies.symlink_to(outside)
            saves.preserve(run, self.launch, WARN + MISSING, {})
            with self.assertRaisesRegex(release.Failure, "Unrecognized test saves"):
                session.prepare_results(run)
        self.assertIn("no regular test save", out.getvalue())
        self.assertIn("Could not find", out.getvalue())
        self.assertIn("Could not create", out.getvalue())
        self.assertEqual(list(outside.iterdir()), [outside / "personal.rws"])

    def test_an_interrupted_launch_keeps_its_log_and_affected_save(self):
        run = self.runplan
        run.results.mkdir(parents=True)

        def started(*_args, **_kwargs):
            write(self.logs / "Player.log", WARN + MISSING)
            write(run.savedata / "Saves/broken.rws", "original bytes")
            return Mock()

        with (
            patch.object(runner.subprocess, "Popen", side_effect=started),
            patch.object(runner, "stop"),
            patch.object(runner, "wait_game", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            runner.play(run, self.launch)
        self.assertEqual(self.launch.log.read_text(), WARN + MISSING)
        self.assertEqual(
            (self.launch.log.with_suffix(".saves") / "broken.rws").read_text(),
            "original bytes",
        )

    def test_a_game_opened_during_the_build_stops_the_run_before_staging(self):
        make_mod(self.mods / "Installed", "me.demo")
        opened = []
        with (
            patch.object(session.sys, "platform", "darwin"),
            patch.object(workshop, "game_running", side_effect=lambda: bool(opened)),
            patch.object(session, "build", side_effect=opened.append),
            self.assertRaisesRegex(release.Failure, "RimWorld is running. Quit it"),
        ):
            runner.execute(self.runplan)
        self.assertTrue(opened)
        self.assertEqual(
            [p.name for p in self.mods.iterdir() if p.is_dir()], ["Installed"]
        )
        self.assertFalse(recovery.location(self.runplan).exists())
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")

    def test_legacy_work_and_other_results_survive(self):
        with patch.dict(os.environ, TMPDIR=str(self.root), DE_TEST_DIR=""):
            self.assertEqual(self.prepare().work, self.root / "demo-ingame-tests")
        run = self.runplan
        write(run.savedata / ".de-ingame-tests-savedata", "")
        keep = [
            "all-load.log",
            "all-coverage.tsv",
            "all/settings-window.png",
            "all/player-main.log",
        ]
        for name in keep:
            write(run.results / name, "keep")
        write(self.launch.log, "old")
        session.prepare_results(run)
        session.reset_owned(run.savedata, run.tag)
        self.assertFalse(self.launch.log.exists())
        self.profile.write_text('layout = "per-config"\n' + PROFILE)
        write(run.results / "core/settings-window.png", "old")
        session.prepare_results(self.prepare("--config", "core"))
        self.assertFalse((run.results / "core/settings-window.png").exists())
        for name in keep:
            self.assertEqual((run.results / name).read_text(), "keep")

    def test_save_data_stays_recognized_when_emptying_it_is_interrupted(self):
        run = self.runplan
        run.work.mkdir()
        outside = self.root / "outside"
        write(outside / "keep", "keep")
        for name in ("rmtree", "unlink"):
            session.reset_owned(run.savedata, run.tag)
            for i in range(3):
                write(run.savedata / f"Folder{i}/save.rws", "old")
                write(run.savedata / f"file{i}", "old")
            (run.savedata / "link").symlink_to(outside)
            owner = shutil if name == "rmtree" else Path
            real, calls = getattr(owner, name), []

            def stopped(path, *args, real=real, calls=calls, **kwargs):
                real(path, *args, **kwargs)
                calls.append(path)
                if len(calls) == 2:
                    raise KeyboardInterrupt

            with (
                self.subTest(stopped_in=name),
                patch.object(owner, name, stopped),
                self.assertRaises(KeyboardInterrupt),
            ):
                session.reset_owned(run.savedata, run.tag)
            self.assertTrue(session.owned(run.savedata, run.tag))
            session.prepare_results(run)
            session.reset_owned(run.savedata, run.tag)
            self.assertEqual(
                {p.name for p in run.savedata.iterdir()},
                {p.name for p in session.markers_for(run.savedata, run.tag)},
            )
        self.assertEqual((outside / "keep").read_text(), "keep")

    def test_unknown_results_are_preserved(self):
        write(self.launch.log, "personal")
        with self.assertRaises(release.Failure):
            session.prepare_results(self.runplan)
        self.assertEqual(self.launch.log.read_text(), "personal")

    def test_stand_in_error_rules_use_active_mods_even_with_a_harness_alias(self):
        run = self.runplan
        run.profile["log_format"] = "test"
        run.results.mkdir(parents=True)
        run.savedata.mkdir()
        shutil.copy2(HERE / "Runner/fake_game.py", run.place.managed / "RimWorld")
        shutil.copytree(self.repo / "Mod", self.mods / run.folder)
        make_mod(self.mods / "Harness", "demo.harness")
        make_mod(self.mods / "Extra", "someone.addon")
        rule = {
            "requires": ["Someone.Addon"],
            "excludes": ["Ludeon.RimWorld.Biotech"],
            "message": "Fixture patch failed",
        }
        with patch.dict(
            os.environ,
            FAKE_TAG=run.tag,
            FAKE_PACKAGE="me.demo",
            FAKE_DLL=run.proj.config.build.dll,
            FAKE_FIELD="demo",
            FAKE_FORMAT="test",
            FAKE_MODE="",
            FAKE_ERRORS="{}",
            FAKE_ERROR_RULES=json.dumps([rule]),
        ):
            for name, dlcs, expected in (
                ("extra", (), True),
                ("extra", ("Biotech",), False),
                ("combined", ("Royalty",), True),
                ("combined", ("Royalty", "Biotech"), False),
                ("save", ("Royalty",), False),
            ):
                with self.subTest(scenario=name, dlcs=dlcs):
                    launch = self.launch
                    launch.name, launch.dlcs = name, dlcs
                    launch.scenario.harness = "save" if name == "combined" else ""
                    launch.mods = ["me.demo", "demo.harness"]
                    if name != "save":
                        launch.mods.append("someone.addon")
                    runner.configure(run, launch, {})
                    result = runner.play(run, launch)
                    self.assertEqual(
                        result.problems,
                        ["1 error record(s) in the log"] if expected else [],
                    )
                    self.assertEqual(
                        rule["message"] in launch.log.read_text(), expected
                    )

    def paired(self, *args, controls="", alt=False, groups="", hooks=None):
        write(
            self.repo / release.SETTINGS,
            SETTINGS.replace('without_mod = ["load"]', "without_mod = []") + groups,
        )
        write(self.profile, paired_profile(controls, alt=alt, hooks=hooks))
        if hooks:
            write(self.profile.with_name("hooks.py"), hooks)
        self.runplan = self.prepare(*args)
        self.launch = self.runplan.launches[0]
        return self.runplan

    def test_batch_planning_controls_and_selection(self):
        controls = 'standalone = ["demo/core"]'
        for flags, expected in (
            ([], [1, 1, 2]),
            (["--batch"], [1, 1, 2]),
            (["--standalone"], [1, 1, 1, 1]),
            (["--release-group", "demo"], [1, 1, 2]),
            (["--release-group", "demo", "--standalone"], [1, 1, 1, 1]),
            (["--window"], [1, 1, 1, 1]),
            (["--headless"], [1, 1, 1, 1]),
            (["--batch", "--config", "all", "load"], [2]),
            (["--batch", "--config", "all", "save"], [1]),
        ):
            with self.subTest(flags=flags):
                run = self.paired("--plan-json", *flags, controls=controls)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(runner.execute(run), 0)
                data = json.loads(out.getvalue())
                self.assertEqual(data["processes"], len(expected))
                self.assertEqual([len(x["scenarios"]) for x in data["plan"]], expected)
                self.assertEqual(data["scenarios"], sum(expected))
        self.assertFalse(self.work.exists())
        with self.assertRaisesRegex(release.Failure, "controls"):
            self.paired(controls='standalone = ["unknown/all"]')

    def test_batch_incompatible_inputs_split(self):
        for attr, value in (
            ("language", "German (Deutsch)"),
            ("args", ["-flag"]),
            ("settings", "custom.xml"),
            ("needs", ["Royalty"]),
            ("need_pass", True),
            ("draw", True),
        ):
            run = self.paired("--batch", "--config", "all")
            setattr(run.launches[1].scenario, attr, value)
            self.assertEqual(len(list(run.processes())), 2)
        # Only the second may change the language. After the first, it would start in the new one.
        for changing, processes in ((0, 2), (1, 1)):
            run = self.paired("--batch", "--config", "all")
            run.launches[changing].scenario.switch_language = "German (Deutsch)"
            self.assertEqual(len(list(run.processes())), processes)
        run = self.paired("--batch", "--config", "all")
        run.launches[1].mods.reverse()
        self.assertEqual(len(list(run.processes())), 2)

    def test_standalone_starts_each_scenario_in_a_declared_pair(self):
        run = self.paired("--standalone", "--config", "core")
        self.launch_game("", expected=0)
        self.assertFalse(list(run.results.glob("batch-*")))
        for phase in run.launches:
            text = phase.log.read_text()
            self.assertIn("Command line arguments:", text)
            self.assertIn(f"RESULT PASS scenario={phase.name}", text)

    def test_default_batch_slow_second_phase_and_raw_evidence(self):
        run = self.paired("--config", "core")
        run.exit_grace = 3  # The fake game pauses 1.5 s before NEXT.
        self.launch_game("slow", expected=0)
        results = (run.results / "outcomes.tsv").read_text().splitlines()
        self.assertEqual(len(results), 3)
        self.assertTrue(all("\tPASSED\t1\t0\t" in r for r in results[1:]))
        (folder,) = run.results.glob("batch-*")
        self.assertEqual(
            json.loads((run.results / "processes.json").read_text()),
            [{"config": "core", "scenarios": ["save", "load"]}],
        )
        self.assertEqual(
            (folder / "Player.log").read_bytes(),
            b"".join(p.log.read_bytes() for p in run.launches),
        )
        self.assertEqual(
            (folder / "stdout.txt").read_bytes(),
            b"".join(p.stdout.read_bytes() for p in run.launches),
        )
        self.assertEqual(
            [
                p["scenario"]
                for p in json.loads((folder / "process.json").read_text())["phases"]
            ],
            ["save", "load"],
        )
        for phase in run.launches:
            self.assertEqual(phase.log.read_text().count("RESULT PASS"), 1)

    def test_batch_test_lines_share_startup_mod_list(self):
        run = self.paired("--batch", "--config", "core", alt=True)
        self.launch_game("", expected=0)
        for phase in run.launches:
            self.assertEqual(phase.log.read_text().count("] TEST "), 1)
        rows = (run.results / "outcomes.tsv").read_text().splitlines()
        self.assertEqual(rows[1].split("\t")[5], rows[2].split("\t")[5])
        self.assertIn("demo.harness", rows[2])

    def test_batch_failures_keep_both_outcomes(self):
        for mode, problem in (
            ("partial", "status 3"),
            ("between", "error record"),
            ("bad-exit", "status 7"),
            ("transition", "did not start"),
        ):
            with self.subTest(mode=mode):
                run = self.paired("--batch", "--config", "core")
                output = self.launch_game(mode)
                self.assertIn(problem, output)
                rows = (run.results / "outcomes.tsv").read_text().splitlines()
                self.assertEqual(len(rows), 3)
                self.assertTrue(any("\tFAILED\t" in row for row in rows))
                if mode == "transition":
                    self.assertEqual(
                        run.starts, [{"config": "core", "scenarios": ["save"]}]
                    )
                if mode == "partial":
                    # The process ended in save, so load runs again on its own.
                    self.assertIn("\tFAILED\t", rows[1])
                    self.assertIn("status 3", rows[1])
                    self.assertIn("\tPASSED\t", rows[2])
                    self.assertIn("Running load in a separate process", output)

    def test_batch_each_phase_validates_its_own_evidence(self):
        run = self.paired("--batch", "--config", "core")
        run.results.mkdir(parents=True)
        pair = runner.batch.Batch(run, *run.launches, "abc")
        one = self.text.replace("checks=3", "run=abc checks=3")
        two = one.replace("save", "load").replace("abc", "abc.2")
        text = one + INFO + pair.boundary + "\n" + two + INFO + pair.end + "\n"
        self.assertFalse(any(r.problems for r in pair.inspect(text, "", 0, 1)))
        for bad in (
            text + ERROR + "shutdown",
            text.replace("run=abc.2 checks", "run=wrong checks"),
            text.replace(pair.end, pair.end + "bad"),
            text + two,
            text.replace(pair.boundary, ""),
            text.replace("load run=abc.2 mods=", "load run=oops mods="),
            text.replace(two, two.replace("me.demo", "wrong.mod")),
            text.replace(two, two.replace("Demo.dll", "other.dll")),
            text.replace(two, two.replace("checks=3", "checks=0")),
            text.replace(two, two.replace("PASS", "SKIP")),
            text.replace(two, two.replace("run=abc.2 mods=", "run=abc.2 mods=no.mod,")),
            text.replace(
                two,
                two.replace(
                    "start scenario", "start scenario=load run=abc.2 start scenario"
                ),
            ),
        ):
            with self.subTest(bad=bad):
                self.assertTrue(any(r.problems for r in pair.inspect(bad, "", 0, 1)))

    def pair_evidence(self, **kwargs):
        """A pair's run with the log lines of a clean shared process, in parts."""
        run = self.paired("--batch", "--config", "core", **kwargs)
        run.results.mkdir(parents=True)
        pair = runner.batch.Batch(run, *run.launches, "abc")
        one = self.text.replace("checks=3", "run=abc checks=3")
        two = one.replace("save", "load").replace("abc", "abc.2")
        return run, pair, one, two

    def test_batch_log_checks_name_each_problem(self):
        _, pair, one, two = self.pair_evidence()
        step = INFO + pair.boundary + "\n"
        end = INFO + pair.end + "\n"
        start, result = (
            # Keep each line's own ending: the start line ends in \r\n.
            next(line for line in two.splitlines(keepends=True) if marker in line)
            for marker in ("start scenario", "RESULT")
        )
        before = two.partition(result)[0]
        for bad, problem in (
            (one + step + two + step + end, "missing or invalid phase transition"),
            (one + step + two + end + end, "missing or invalid BATCH END"),
            (one + step + before + end + result, "missing or invalid BATCH END"),
            (
                one + step + before + start + result + end,
                "duplicate or out-of-order start",
            ),
            (
                one + step + before.replace(start, "") + result + start + end,
                "duplicate or out-of-order start",
            ),
            (
                one + step + two.replace("run=abc.2 checks", "run=abc checks") + end,
                "missing or wrong result ID for load",
            ),
        ):
            with self.subTest(problem=problem, bad=bad):
                first, second = pair.inspect(bad, "", 0, 1)
                self.assertEqual(first.problems, [])
                self.assertIn(problem, "; ".join(second.problems))
        first, _ = pair.inspect(
            one.replace("run=abc checks", "checks") + step + two + end, "", 0, 1
        )
        self.assertIn("missing or wrong result ID for save", first.problems)

    def test_batch_process_failures_and_timings_go_to_the_right_scenario(self):
        _, pair, one, two = self.pair_evidence()
        step = INFO + pair.boundary + "\n"
        text = one + step + two + INFO + pair.end + "\n"
        failed = one.replace("RESULT PASS", "RESULT FAIL")
        self.assertEqual(pair.watch(one, 1), "")
        self.assertEqual(pair.watch(one + step, 4), "")
        first, second = pair.inspect(text, "", 0, 10)
        self.assertEqual((first.seconds, second.seconds), (4, 6))
        index = json.loads((pair.folder / "process.json").read_text())
        self.assertEqual(index["transition_seconds_from_start"], 4)
        self.assertEqual([p["seconds"] for p in index["phases"]], [4, 6])
        for bad, reason, code, problem, both in (
            (text, "stopped", 0, "stopped", False),
            (text, "", 7, "the game exited with status 7", False),
            (
                failed + step + two + INFO + pair.end + "\n",
                "stopped",
                0,
                "stopped",
                True,
            ),
        ):
            with self.subTest(problem=problem, both=both):
                first, second = pair.inspect(bad, reason, code, 1)
                self.assertEqual(problem in first.problems, both)
                self.assertIn(problem, second.problems)

    def test_batch_without_a_transition_leaves_the_second_scenario_to_its_own_process(
        self,
    ):
        _, pair, one, _ = self.pair_evidence()
        end = INFO + pair.end.replace("abc.2", "abc") + "\n"
        failed = one.replace("RESULT PASS", "RESULT FAIL")
        for text, reason, code, problems in (
            (failed + end, "", 0, None),
            (one, "stopped", 0, None),
            (one, "", 3, None),
            (
                one + end,
                "",
                0,
                ["the game ended the process after save without starting load"],
            ),
        ):
            with self.subTest(text=text, reason=reason, code=code):
                first, second = pair.inspect(text, reason, code, 1)
                if problems is None:
                    self.assertIsNone(second)
                    self.assertTrue(first.problems)
                    index = json.loads((pair.folder / "process.json").read_text())
                    self.assertEqual(
                        index["phases"][1]["problems"],
                        ["not run in this process, as save failed"],
                    )
                    self.assertIsNone(index["phases"][1]["run"])
                    self.assertIsNone(index["phases"][1]["log"])
                    self.assertIsNone(index["phases"][1]["stdout"])
                else:
                    self.assertEqual(first.problems, [])
                    self.assertEqual(second.problems, problems)
                if reason or code:
                    self.assertIn(reason or f"status {code}", "; ".join(first.problems))

    def test_batch_settings_check_guards_what_the_second_scenario_starts_with(self):
        run, _, one, two = self.pair_evidence()
        boundary = runner.batch.Batch(run, *run.launches, "abc").boundary
        run.settings = self.root / "settings.xml"
        problem = "save changed the settings that load starts with"
        for before, during_save, during_load, watched, expected in (
            ("original", "original", "changed", True, False),
            ("original", "changed", "changed", True, True),
            ("original", "changed", "original", True, True),
            (None, "created", "created", True, True),
            ("original", None, None, True, True),
            ("original", "changed", "changed", False, True),
            ("original", "changed", "original", False, True),
            ("original", "original", "changed", False, False),
            ("original", "original", "original", False, False),
            # An empty file is not the same input as no file.
            (None, "", "", False, True),
            ("", None, None, False, True),
            ("", "", "changed", False, False),
        ):
            with self.subTest(
                before=before, save=during_save, load=during_load, watched=watched
            ):
                run.settings.unlink(missing_ok=True)
                if before is not None:
                    write(run.settings, before)
                pair = runner.batch.Batch(run, *run.launches, "abc")
                run.settings.unlink(missing_ok=True)
                if during_save is not None:
                    write(run.settings, during_save)
                digest = runner.batch.settings_digest(run.settings)
                text = (
                    one
                    + INFO
                    + boundary
                    + "\n"
                    + INFO
                    + f"[DETEST] SETTINGS run=abc.2 sha256={digest}\n"
                    + two
                )
                if watched:
                    pair.watch(one, 1)
                    pair.watch(text, 2)
                run.settings.unlink(missing_ok=True)
                if during_load is not None:
                    write(run.settings, during_load)
                first, second = pair.inspect(text + INFO + pair.end + "\n", "", 0, 3)
                self.assertEqual(first.problems, [])
                self.assertNotIn(
                    "missing or invalid settings snapshot at NEXT", second.problems
                )
                self.assertEqual(problem in second.problems, expected)
        run.settings = None
        pair = runner.batch.Batch(run, *run.launches, "abc")
        self.assertNotIn(
            problem, pair.inspect(text + INFO + pair.end + "\n", "", 0, 1)[1].problems
        )

    def test_batch_requires_one_valid_settings_snapshot_at_handover(self):
        run, _, one, two = self.pair_evidence()
        run.settings = self.root / "missing.xml"
        pair = runner.batch.Batch(run, *run.launches, "abc")
        line = INFO + "[DETEST] SETTINGS run=abc.2 sha256=absent\n"
        prefix = one + INFO + pair.boundary + "\n"
        for body in (
            "",
            line * 2,
            line.replace("abc.2", "abc"),
            line.replace("absent", "unreadable"),
            two + line,
        ):
            with self.subTest(body=body):
                _, second = pair.inspect(
                    prefix + body + two + INFO + pair.end + "\n", "", 0, 1
                )
                self.assertIn(
                    "missing or invalid settings snapshot at NEXT", second.problems
                )
        # A valid snapshot doesn't excuse a second one outside the handover.
        stray = one + line + INFO + pair.boundary + "\n" + line + two
        _, second = pair.inspect(stray + INFO + pair.end + "\n", "", 0, 1)
        self.assertIn("missing or invalid settings snapshot at NEXT", second.problems)
        _, second = pair.inspect(prefix + line + two + INFO + pair.end + "\n", "", 0, 1)
        self.assertNotIn(
            "missing or invalid settings snapshot at NEXT", second.problems
        )

    def test_batch_settings_changed_and_restored_between_polls(self):
        for mode, status in (("write-settings", 0), ("restore-settings", 1)):
            with self.subTest(mode=mode):
                run = self.paired("--config", "core")
                run.settings = run.savedata / "Config/Mod_Demo_Settings.xml"
                run.launches[1].scenario.parent = ""
                output = self.launch_game(mode, expected=status)
                self.assertEqual(len(run.starts), 1)
                self.assertIn("PASSED core: save", output)
                self.assertEqual(
                    "save changed the settings that load starts with" in output,
                    bool(status),
                )

    def test_batch_watchdog_times_each_scenario_separately(self):
        run, pair, one, two = self.pair_evidence()
        run.timeout, run.start_timeout, run.exit_grace = 100, 20, 5
        step = INFO + pair.boundary + "\n"
        head = one.partition(INFO + "[DETEST] RESULT")[0]
        load = two.partition(INFO + "[DETEST] RESULT")[0]
        # Only a RESULT from this launch starts the grace period for the transition.
        stale = INFO + "[DETEST] RESULT PASS scenario=save checks=1\n"
        self.assertEqual(pair.watch(stale, 1), "")
        self.assertEqual(pair.watch(stale, 7), "")
        pair = runner.batch.Batch(run, *run.launches, "abc")
        self.assertEqual(pair.watch(head, 50), "")
        self.assertEqual(pair.watch(one, 60), "")
        self.assertEqual(pair.watch(one, 64.9), "")
        self.assertEqual(
            pair.watch(one, 65),
            "the game neither started load nor exited within 5 s after RESULT",
        )
        # Each scenario gets the full timeout and start deadline from the transition.
        pair = runner.batch.Batch(run, *run.launches, "abc")
        self.assertEqual(pair.watch(one, 60), "")
        self.assertEqual(pair.watch(one + step, 62), "")
        self.assertEqual(pair.watch(one + step, 81.9), "")
        self.assertEqual(pair.watch(one + step, 82), "load did not start within 20s")
        pair = runner.batch.Batch(run, *run.launches, "abc")
        pair.watch(one + step + load, 62)
        self.assertEqual(pair.watch(one + step + load, 161), "")
        self.assertEqual(
            pair.watch(one + step + load, 162), "load timed out after 100s"
        )
        # Then the second RESULT, and BATCH END, each start a grace period of their own.
        pair = runner.batch.Batch(run, *run.launches, "abc")
        pair.watch(one + step, 62)
        self.assertEqual(pair.watch(one + step + two, 70), "")
        self.assertEqual(
            pair.watch(one + step + two, 75),
            "the game did not exit within 5 s after RESULT",
        )
        pair = runner.batch.Batch(run, *run.launches, "abc")
        pair.watch(one + step, 62)
        done = one + step + two + INFO + pair.end + "\n"
        self.assertEqual(pair.watch(done, 70), "")
        self.assertEqual(pair.watch(done, 74.9), "")
        self.assertEqual(pair.watch(done, 75), "the game did not exit after BATCH END")

    def test_batch_failures_in_the_shared_process(self):
        for mode, rows, problem in (
            ("first-fail", ("FAILED", "PASSED"), "RESULT FAIL"),
            (
                "stall",
                ("FAILED", "PASSED"),
                "neither started load nor exited within 1 s after RESULT",
            ),
            ("stall-end", ("PASSED", "FAILED"), "did not exit within 1 s after RESULT"),
            ("no-exit", ("PASSED", "FAILED"), "did not exit after BATCH END"),
        ):
            with self.subTest(mode=mode):
                run = self.paired("--config", "core")
                calls = []
                for hook in ("before", "after"):
                    run.hooks[hook] = lambda run, launch, hook=hook, calls=calls: (
                        calls.append((hook, launch.name))
                    )
                output = self.launch_game(mode)
                again = mode in ("first-fail", "stall")
                self.assertEqual(
                    calls,
                    [
                        ("before", "save"),
                        ("before", "load"),
                        ("after", "save"),
                        *([("before", "load")] if again else []),
                        ("after", "load"),
                    ],
                )
                table = (run.results / "outcomes.tsv").read_text().splitlines()[1:]
                self.assertEqual(
                    [row.split("\t")[2] for row in table], list(rows), output
                )
                self.assertIn(problem, output)
                self.assertEqual(
                    "Running load in a separate process, as save failed" in output,
                    again,
                )
                if again:
                    (folder,) = run.results.glob("batch-*")
                    partner = json.loads((folder / "process.json").read_text())[
                        "phases"
                    ][1]
                    self.assertIsNone(partner["log"])
                    self.assertIsNone(partner["stdout"])
                    self.assertEqual(
                        [start["scenarios"] for start in run.starts],
                        [["save"], ["load"]],
                    )
                    log = run.launches[1].log.read_text()
                    self.assertIn("Command line arguments:", log)
                    self.assertNotIn("detestnext", log)
                    self.assertRegex(output, r"PASSED core: load in \d+\.\d\d s")
        # The early stop on a wrong mod list applies before a shared process starts its harness.
        self.paired("--config", "core")
        output = self.launch_game("wrong-mods", expected=2)
        self.assertIn("stopped early, as the game loaded", output)
        self.assertIn(
            "NOT RUN core: load (the harness didn't start in the first launch)", output
        )
        self.assertNotIn("Running load in a separate process", output)
        self.assertEqual(len(self.runplan.starts), 1)

    def test_batch_limit_covers_hook_splits_and_failed_handovers(self):
        for mode in ("first-fail", "split"):
            for limit in (1, 2):
                with self.subTest(mode=mode, limit=limit):
                    run = self.paired("--config", "core", "--limit", str(limit))
                    if mode == "split":
                        run.hooks["before"] = lambda run, phase: phase.args.append(
                            "-probe=1"
                        )
                    output = self.launch_game(
                        mode, expected=int(limit == 1 or mode == "first-fail")
                    )
                    starts = json.loads((run.results / "processes.json").read_text())
                    self.assertEqual(
                        [s["scenarios"] for s in starts], [["save"], ["load"]][:limit]
                    )
                    table = (run.results / "outcomes.tsv").read_text().splitlines()
                    self.assertEqual(len(table), 3)
                    self.assertEqual(
                        table[2].split("\t")[2], "NOT RUN" if limit == 1 else "PASSED"
                    )
                    if limit == 1:
                        self.assertIn("--limit 1", output)
                    # Only a failed handover, not a hook split, is a fallback.
                    self.assertEqual(
                        "Running load in a separate process, as save failed" in output,
                        mode == "first-fail" and limit == 2,
                    )

    def test_batch_limit_stops_later_planned_processes(self):
        (self.install / "RimWorld.app/Data/Biotech").mkdir()
        run = self.paired("--limit", "2")
        run.hooks["before"] = lambda run, phase: phase.args.append("-probe=1")
        output = self.launch_game("split", expected=1)
        starts = json.loads((run.results / "processes.json").read_text())
        self.assertEqual(
            starts,
            [
                {"config": "core", "scenarios": ["save"]},
                {"config": "core", "scenarios": ["load"]},
            ],
        )
        rows = [
            line.split("\t")[:3]
            for line in (run.results / "outcomes.tsv").read_text().splitlines()[1:]
        ]
        self.assertEqual(
            rows,
            [
                ["core", "save", "PASSED"],
                ["core", "load", "PASSED"],
                ["all", "save", "NOT RUN"],
                ["all", "load", "NOT RUN"],
            ],
        )
        self.assertIn(
            "NOT RUN all: save (game start limit reached (--limit 2))", output
        )

    def test_limit_marks_scenarios_that_need_an_unrun_parent_not_run(self):
        run = self.runplan  # load needs save to pass.
        run.args.limit = 0
        run.work.mkdir()
        table = io.StringIO()
        self.assertEqual(runner.launch_sequence(run, table, []), 1)
        self.assertEqual(
            [line.split("\t")[1:3] for line in table.getvalue().splitlines()],
            [["save", "NOT RUN"], ["load", "NOT RUN"]],
        )
        self.assertIn("needs save, which did not run", table.getvalue())
        self.assertEqual(run.starts, [])

    def test_batch_limit_stops_oversized_plan_before_staging(self):
        with self.assertRaisesRegex(release.Failure, "nonnegative"):
            self.paired("--limit", "-1")
        run = self.paired("--config", "core", "--limit", "0")
        with (
            self.assertRaisesRegex(release.Failure, "Plan needs 1 game starts"),
            patch.object(session, "locked") as lock,
        ):
            runner.execute(run)
        lock.assert_not_called()
        # A configuration without its expansions never starts, so it doesn't count.
        run = self.paired("--limit", "1")
        output = self.launch_game("", expected=1)
        self.assertIn("NOT RUN all: * (not installed: Biotech)", output)
        self.assertEqual(len(run.starts), 1)
        (self.install / "RimWorld.app/Data/Biotech").mkdir()
        run = self.paired("--limit", "1")
        with self.assertRaisesRegex(release.Failure, "Plan needs 2 game starts"):
            runner.execute(run)

    def test_plan_keeps_missing_configurations_but_counts_only_runnable_starts(self):
        for installed in (False, True):
            if installed:
                (self.install / "RimWorld.app/Data/Biotech").mkdir()
            for flags, count in (([], 1), (["--standalone"], 2)):
                with self.subTest(installed=installed, flags=flags):
                    run = self.paired("--plan-json", *flags)
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(runner.execute(run), 0)
                    data = json.loads(out.getvalue())
                    self.assertEqual(data["processes"], 2 * count)
                    self.assertEqual(
                        data["runnable_processes"], count * (2 if installed else 1)
                    )
                    self.assertEqual(
                        [g["missing_dlcs"] for g in data["plan"]],
                        [[]] * count + ([[]] if installed else [["Biotech"]]) * count,
                    )
        self.assertFalse(self.work.exists())

    def test_batch_hooks_run_for_each_scenario_and_changes_split_the_pair(self):
        def changes(name):
            def change(launch):
                if launch.name == name:
                    launch.args.append(f"-probe{name}=1")

            return change

        def measure(launch):
            if launch.name == "load":
                launch.measure = True

        for change, shared in (
            (lambda launch: None, True),
            (changes("load"), False),
            (changes("save"), False),
            (measure, False),
        ):
            with self.subTest(change=change):
                shutil.rmtree(self.work, ignore_errors=True)
                calls = []
                run = self.paired("--config", "core")

                def before(run, launch, change=change, calls=calls):
                    calls.append(("before", launch.name))
                    change(launch)

                run.hooks["before"] = before
                run.hooks["after"] = lambda run, launch, calls=calls: calls.append(
                    ("after", launch.name)
                )
                output = self.launch_game("", expected=0)
                self.assertEqual(
                    calls,
                    [
                        ("before", "save"),
                        ("before", "load"),
                        ("after", "save"),
                        *([] if shared else [("before", "load")]),
                        ("after", "load"),
                    ],
                )
                self.assertEqual(bool(list(run.results.glob("batch-*"))), shared)
                self.assertEqual(
                    "A hook changed the launch options of save or load, so each runs in a separate process"
                    in output,
                    not shared,
                )
                for phase in run.launches:
                    line = (
                        phase.log.read_text()
                        .partition("Command line arguments:")[2]
                        .partition("\n")[0]
                    )
                    for arg in phase.args:
                        self.assertEqual(line.split().count(arg), 1)

    def test_batch_scenarios_find_the_files_their_own_hooks_write(self):
        fixture = self.root / "fixture.rws"

        def write_save(names, text="{}"):
            def before(run, launch):
                if launch.name in names:
                    write(run.savedata / "Saves/a.rws", text.format(launch.name))

            return before

        def link(run, launch):
            path = run.savedata / "Saves/a.rws"
            path.parent.mkdir(exist_ok=True)
            path.unlink(missing_ok=True)
            if launch.name == "save":
                path.symlink_to(fixture)
            else:
                path.write_text("a copy")

        def delete(run, launch):
            # The runner's own file, which the game can do without.
            if launch.name == "load":
                (run.savedata / "Config/Prefs.xml").unlink()

        for before, shared in (
            (write_save(()), True),
            (write_save(("save", "load"), "the same"), True),
            (write_save(("save", "load")), False),
            (write_save(("save",)), False),
            (write_save(("load",)), False),
            (link, False),
            (delete, False),
        ):
            found = []
            for flags in (["--standalone"], []):
                shutil.rmtree(self.work, ignore_errors=True)
                write(fixture, "linked")
                run = self.paired("--config", "core", *flags)
                run.hooks["before"] = before
                output = self.launch_game("", expected=0)
                found.append(
                    [
                        re.findall(r"found (.*)", start.log.read_text())
                        for start in run.launches
                    ]
                )
                self.assertEqual(fixture.read_text(), "linked")
            with self.subTest(found=found[0], shared=shared):
                self.assertEqual(len(run.starts), 1 if shared else 2)
                self.assertEqual(
                    "A hook changed the save data of save or load, so each runs in a separate process"
                    in output,
                    not shared,
                )
                if not shared:
                    self.assertEqual(found[1], found[0])

    def test_batch_hook_files_are_never_restored_through_a_link(self):
        run = self.paired("--config", "core")
        fixture = self.root / "fixture.rws"
        write(fixture, "fixture")
        save = run.savedata / "Saves/a.rws"
        write(save, "original")
        found = []

        def before(run, launch):
            found.append(save.read_text())
            if launch.name == "save":
                save.unlink()
                save.symlink_to(fixture)

        run.hooks["before"] = before
        self.assertEqual(runner.prepare_pair(run, run.launches), "save data")
        self.assertEqual(found, ["original", "original"])
        self.assertEqual(save.readlink(), fixture)
        self.assertEqual(fixture.read_text(), "fixture")

    def test_batch_skipped_first_scenario_leaves_the_second_its_own_process(self):
        run = self.paired("--config", "core", alt=True)
        output = self.launch_game("first-skip", expected=0)
        self.assertEqual(
            [start["scenarios"] for start in run.starts], [["save"], ["load"]]
        )
        rows = (run.results / "outcomes.tsv").read_text().splitlines()[1:]
        self.assertEqual(
            [row.split("\t")[1:3] for row in rows],
            [["save", "SKIPPED"], ["load", "PASSED"]],
        )
        self.assertIn("Running load in a separate process, as save was skipped", output)
        (folder,) = run.results.glob("batch-*")
        phases = json.loads((folder / "process.json").read_text())["phases"]
        self.assertEqual(
            phases[1]["problems"],
            ["not run in this process, as save was skipped"],
        )

    def test_batch_mod_and_launch_options_turn_off_sharing(self):
        hooks = (
            "from pathlib import Path\n"
            "def options(parser):\n"
            "    parser.add_argument('--shots', type=Path)\n"
            "    parser.add_argument('--grouped', action='store_true')\n"
            "    parser.add_argument('--level', type=int, default=3)\n"
            "    parser.add_argument('--typed', type=int, default='3')\n"
            "    import argparse\n"
            "    parser.add_argument('--optional', type=int, default=argparse.SUPPRESS)\n"
        )
        write(self.root / "Mod_Demo_Settings.xml", "<SettingsBlock/>")
        write(self.root / "other.dll", "dll")
        make_mod(self.root / "other", "someone.other")
        (self.install / "RimWorld.app/Data/Biotech").mkdir()
        for flags, reason in (
            ([], ""),
            (["--level", "3"], ""),
            (["--typed", "3"], ""),
            (["--typed", "4"], "custom launch options"),
            (["--optional", "4"], "custom launch options"),
            (["--shots", "x"], "custom launch options"),
            (["--grouped"], "custom launch options"),
            (["--level", "4"], "custom launch options"),
            (
                ["--mod-config", str(self.root / "Mod_Demo_Settings.xml")],
                "custom launch options",
            ),
            (["--without-dlc", "Biotech"], "custom launch options"),
            (["--dll", str(self.root / "other.dll")], "custom launch options"),
            (["--with-mod", str(self.root / "other")], "custom mod list"),
        ):
            with self.subTest(flags=flags):
                run = self.paired(*flags, hooks=hooks)
                processes = list(run.processes())
                self.assertEqual({why for _, why in processes} - {""}, {reason} - {""})
                self.assertEqual(
                    len(processes) < len(run.launches),
                    not reason,
                )

    def test_batch_group_comes_from_the_release_group(self):
        second = '[[tests.groups]]\nname = "second"\nconfigs = ["core"]\n'
        controls = 'standalone = ["second/core"]'
        for flags, pairs in (
            (["--config", "core"], 0),
            (["--config", "core", "--release-group", "demo"], 1),
            (["--config", "core", "--release-group", "second"], 0),
        ):
            with self.subTest(flags=flags):
                run = self.paired(*flags, controls=controls, groups=second)
                self.assertEqual(
                    sum(len(phases) == 2 for phases, _ in run.processes()), pairs
                )

    def test_batch_pairs_need_one_configuration_dlcs_and_parents(self):
        run = self.paired("--config", "all")
        save, load = run.launches
        self.assertEqual(run.split_reason(save, load, "demo"), "")
        self.assertEqual(
            run.split_reason(save, run.launch("core", "load"), "demo"),
            "successor not selected next",
        )
        self.assertEqual(
            run.split_reason(save, dataclasses.replace(load, dlcs=()), "demo"),
            "different inputs or dependencies",
        )
        different = "different inputs or dependencies"
        settings = self.root / "settings.xml"
        for profile_settings, first, second, other, expected in (
            # Without settings, the second may build on the first or share its parent.
            (None, "", "save", None, ""),
            (None, "x", "x", None, ""),
            (None, "", "x", None, different),
            # With settings, nothing may build on the first, and both share a parent.
            (settings, "", "", None, ""),
            (settings, "", "save", None, different),
            (settings, "", "", "save", different),
            (settings, "", "x", None, different),
        ):
            with self.subTest(
                settings=profile_settings, first=first, second=second, other=other
            ):
                run = self.paired("--config", "all")
                run.settings = profile_settings
                save, load = run.launches
                save.scenario.parent, load.scenario.parent = first, second
                if other:
                    run.scenarios["other"] = dataclasses.replace(
                        load.scenario, parent=other
                    )
                self.assertEqual(run.split_reason(save, load, "demo"), expected)

    def test_batch_and_screenshot_declarations_are_checked(self):
        for controls, message in (
            ('[[batch]]\nscenarios = ["save", "load"]\n', "Invalid batch scenarios"),
            ('[[batch]]\nscenarios = ["load", "load"]\n', "Invalid batch scenarios"),
            ('[[batch]]\nscenarios = ["load"]\n', "Invalid batch scenarios"),
            ('[[batch]]\nscenarios = ["load", "other"]\n', "Invalid batch scenarios"),
        ):
            with (
                self.subTest(controls=controls),
                self.assertRaisesRegex(release.Failure, message),
            ):
                self.paired(controls=controls)
        for table in (
            'other = ["shot.png"]',
            'save = "shot.png"',
            'save = ["shot.jpg"]',
            'save = ["../shot.png"]',
            "save = [1]",
        ):
            with (
                self.subTest(table=table),
                self.assertRaisesRegex(release.Failure, "Invalid screenshot list"),
            ):
                write(self.profile, paired_profile() + "[screenshots]\n" + table + "\n")
                self.prepare()
        write(self.profile, paired_profile() + '[screenshots]\nsave = ["shot-1.png"]\n')
        self.assertEqual(self.prepare().screenshots, {"save": ["shot-1.png"]})

    def test_validate_counts_shared_processes(self):
        self.paired(controls='standalone = ["demo/core"]')
        write(self.repo / "Source/Demo.csproj", "<Project/>")
        with (
            contextlib.chdir(self.repo),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(validate.main([]), 0)
        self.assertIn(
            "Release plan: 4 results in 3 processes (saved 1)", out.getvalue()
        )
        self.assertIn("1 release groups, 3 launches", out.getvalue())

    def test_retry_keeps_earlier_screenshots_and_archives_overwrites(self):
        write(
            self.profile,
            'layout = "per-config"\n'
            + PROFILE
            + '\n[screenshots]\nsave=["settings-window.png"]\nload=["settings-window-load.png"]\n',
        )
        run = self.prepare("--config", "core", "save")
        run.work.mkdir()
        session.prepare_results(run)
        folder = run.results / "core"
        for name in (
            "settings-window.png",
            "settings-window-load.png",
            "player-save.log",
            "stdout-save.txt",
            "player-load.log",
            "stdout-load.txt",
        ):
            write(folder / name, "original")
        write(run.results / "outcomes.tsv", "table")
        session.prepare_results(run)
        (archive,) = run.work.glob("previous-*")
        self.assertEqual((archive / "outcomes.tsv").read_text(), "table")
        for name in ("settings-window.png", "player-save.log", "stdout-save.txt"):
            self.assertFalse((folder / name).exists())
            self.assertEqual((archive / "core" / name).read_text(), "original")
        for name in ("settings-window-load.png", "player-load.log", "stdout-load.txt"):
            self.assertEqual((folder / name).read_text(), "original")

    def test_batch_retries_rotate_unpacked_evidence_without_losing_bytes(self):
        run = self.paired("--config", "core")
        self.launch_game("", expected=0)
        (first,) = run.results.glob("batch-*")
        # Include a pre-marker batch and a second run with the new layout.
        session.marker_for(first, run.tag).unlink()
        original = {
            p.relative_to(run.results).as_posix(): p.read_bytes()
            for p in run.results.rglob("*")
            if p.is_file() and not p.name.startswith(".")
        }
        self.launch_game("", expected=0)
        (second,) = run.results.glob("batch-*")
        # Each run lists only its own starts.
        self.assertEqual(
            json.loads((run.results / "processes.json").read_text()),
            [{"config": "core", "scenarios": ["save", "load"]}],
        )
        (previous,) = run.work.glob("previous-*")
        self.assertEqual(
            (previous / first.name / "Player.log").read_bytes(),
            original[f"{first.name}/Player.log"],
        )
        self.launch_game("", expected=0)
        (latest,) = run.work.glob("previous-*")
        self.assertTrue((latest / second.name / "process.json").is_file())
        self.assertEqual(len(list(run.results.glob("batch-*"))), 1)
        (archive,) = (run.work / "history").glob("*.zip")
        with zipfile.ZipFile(archive) as saved:
            self.assertIsNone(saved.testzip())
            for name, data in original.items():
                self.assertEqual(saved.read(name), data)
        self.launch_game("", expected=0)
        self.assertEqual(len(list(run.work.glob("previous-*"))), 1)
        self.assertEqual(len(list((run.work / "history").glob("*.zip"))), 2)

    def test_partial_batch_retry_preserves_both_streams_for_both_scenarios(self):
        run = self.paired("--config", "core")
        self.launch_game("", expected=0)
        (index,) = run.results.glob("batch-*/process.json")
        phases = json.loads(index.read_text())["phases"]
        files = {
            phase[key]: (run.results / phase[key]).read_bytes()
            for phase in phases
            for key in ("log", "stdout")
        }
        retry = self.paired("--config", "core", "save")
        self.launch_game("", expected=0)
        (previous,) = retry.work.glob("previous-*")
        self.assertTrue((previous / index.relative_to(run.results)).is_file())
        for name, data in files.items():
            self.assertEqual((previous / name).read_bytes(), data)
        for key in ("log", "stdout"):
            name = phases[1][key]
            self.assertEqual((retry.results / name).read_bytes(), files[name])
            (retry.results / name).write_bytes(b"later change")
        self.launch_game("", expected=0)
        with zipfile.ZipFile(
            retry.work / "history" / (previous.name + ".zip")
        ) as archive:
            self.assertEqual(
                json.loads(archive.read(index.relative_to(run.results).as_posix()))[
                    "phases"
                ],
                phases,
            )
            for name, data in files.items():
                self.assertEqual(archive.read(name), data)

    def test_partial_batch_retry_refuses_index_paths_outside_results(self):
        run = self.paired("--config", "core")
        self.launch_game("", expected=0)
        (index,) = run.results.glob("batch-*/process.json")
        original = index.read_text()
        write(self.root / "external/other.log", "outside")
        # The parent check sees only the last folder, so the two-part limit
        # is what keeps a deeper path from passing through a linked folder.
        write(self.root / "external/sub/other.log", "outside")
        (run.results / "linked").symlink_to(self.root / "external")
        for key, path in (
            # Check the raw path before `Path` drops the leading dot.
            ("log", "./other.log"),
            ("log", "name with space.log"),
            ("log", "../other.log"),
            ("log", "../../external/other.log"),
            ("log", str(self.root / "external/other.log")),
            ("log", "linked/other.log"),
            ("log", "linked/sub/other.log"),
            # Paths inside results that name another kind of file.
            ("log", "outcomes.tsv"),
            ("log", "stdout-core-load.txt"),
            ("stdout", "core-load.log"),
            ("stdout", "mods.tsv"),
        ):
            with (
                self.subTest(key=key, path=path),
                self.assertRaisesRegex(
                    release.Failure, f"Unsafe {key} path|Linked results folder"
                ),
            ):
                data = json.loads(original)
                data["phases"][1][key] = path
                index.write_text(json.dumps(data))
                session.prepare_results(run)
        self.assertFalse(list(run.work.glob("previous-*")))
        self.assertTrue(index.is_file())
        for name in ("other.log", "sub/other.log"):
            self.assertEqual((self.root / "external" / name).read_text(), "outside")

    def test_previous_results_compress_only_owned_evidence_after_verification(self):
        run = self.runplan
        run.work.mkdir()
        session.prepare_results(run)
        other = run.work / "previous-12345678"
        write(other / "notes", "private")
        write(run.results / "batch-12345678/notes", "private")
        old = run.work / "previous-abcdefgh"
        write(old / "mods.tsv", workshop.LIST_HEADER + "\n")
        write(old / "outcomes.tsv", release.OUTCOMES_HEADER + "\n")
        shot = old / "core/shot.png"
        shot.parent.mkdir()
        shot.write_bytes(b"\x89PNG\r\n\x00\xff")
        write(self.launch.log, "current")
        (run.work / "history").symlink_to(other)
        with self.assertRaisesRegex(release.Failure, "Linked history"):
            session.prepare_results(run)
        (run.work / "history").unlink()
        (old / "link").symlink_to(other)
        with self.assertRaisesRegex(release.Failure, "Unsafe previous"):
            session.prepare_results(run)
        (old / "link").unlink()
        with (
            patch.object(zipfile.ZipFile, "testzip", return_value="bad"),
            self.assertRaisesRegex(release.Failure, "verify archive"),
        ):
            session.prepare_results(run)
        self.assertEqual(list((run.work / "history").iterdir()), [])
        self.assertEqual(self.launch.log.read_text(), "current")
        # A folder shaped like an old one, but with other first lines, isn't ours.
        foreign = run.work / "previous-badheads"
        write(foreign / "mods.tsv", "package\n")
        write(foreign / "outcomes.tsv", release.OUTCOMES_HEADER + "\n")
        data = shot.read_bytes()
        session.prepare_results(run)
        self.assertFalse(old.exists())
        with zipfile.ZipFile(run.work / "history/previous-abcdefgh.zip") as archive:
            self.assertEqual(archive.read("core/shot.png"), data)
        self.assertEqual((other / "notes").read_text(), "private")
        self.assertEqual((run.results / "batch-12345678/notes").read_text(), "private")
        self.assertEqual((foreign / "mods.tsv").read_text(), "package\n")

    def test_previous_results_without_tables_are_still_archived(self):
        run = self.runplan
        run.work.mkdir()
        session.prepare_results(run)
        write(self.launch.log, "first")
        session.prepare_results(run)
        (first,) = run.work.glob("previous-*")
        self.assertFalse((first / "outcomes.tsv").exists())
        write(self.launch.log, "second")
        session.prepare_results(run)
        self.assertFalse(first.exists())
        with zipfile.ZipFile(run.work / "history" / f"{first.name}.zip") as archive:
            name = self.launch.log.relative_to(run.results).as_posix()
            self.assertEqual(archive.read(name), b"first")

    def test_partial_legacy_removal_recovers_via_the_archived_headers(self):
        run = self.runplan
        run.work.mkdir()
        session.prepare_results(run)
        for number, missing in enumerate(
            (("outcomes.tsv",), ("mods.tsv",), ("outcomes.tsv", "mods.tsv"))
        ):
            old = run.work / f"previous-{number:08d}"
            write(old / "mods.tsv", workshop.LIST_HEADER + "\r\n")
            write(old / "outcomes.tsv", release.OUTCOMES_HEADER + "\n")
            write(old / "core/log", "evidence")
            with (
                patch.object(
                    session, "remove_previous", side_effect=OSError("stopped")
                ),
                self.assertRaises(OSError),
            ):
                session.compress_previous(old)
            archive = run.work / "history" / (old.name + ".zip")
            original = archive.read_bytes()
            for name in missing:
                (old / name).unlink()
            write(self.launch.log, "current")
            write(old / "core/log", "different")
            with self.assertRaisesRegex(release.Failure, "doesn't match"):
                session.prepare_results(run)
            self.assertEqual((old / "core/log").read_text(), "different")
            write(old / "core/log", "evidence")
            session.prepare_results(run)
            self.assertFalse(old.exists())
            self.assertEqual(archive.read_bytes(), original)

    def test_previous_folders_are_all_checked_before_any_rotation(self):
        run = self.runplan
        run.work.mkdir()
        session.prepare_results(run)
        write(self.launch.log, "current")
        first = run.work / "previous-aaaaaaaa"
        last = run.work / "previous-zzzzzzzz"
        for folder in (first, last):
            write(folder / "log", "original")
            session.marker_for(folder, run.tag).touch()
        with (
            patch.object(session, "remove_previous", side_effect=OSError("stopped")),
            self.assertRaises(OSError),
        ):
            session.compress_previous(last)
        write(last / "log", "changed")

        def snapshot():
            return {
                path: path.read_bytes()
                for path in run.work.rglob("*")
                if path.is_file()
            }

        before = snapshot()
        with self.assertRaisesRegex(
            release.Failure, "previous-zzzzzzzz.zip.*doesn't match"
        ):
            session.prepare_results(run)
        self.assertEqual(snapshot(), before)
        self.assertEqual(set(run.work.glob("previous-*")), {first, last})

    def test_previous_folder_without_its_marker_recovers_via_the_archive(self):
        run = self.runplan
        run.work.mkdir()
        session.prepare_results(run)
        old = run.work / "previous-abcdefgh"
        archive = session.history_path(old)
        for leave in ("files", "an empty folder"):
            with self.subTest(leave=leave):
                write(old / "core/log", "evidence")
                session.marker_for(old, run.tag).touch()
                with (
                    patch.object(
                        session, "remove_previous", side_effect=OSError("stopped")
                    ),
                    self.assertRaises(OSError),
                ):
                    session.compress_previous(old)
                original = archive.read_bytes()
                # Without tables, only the archived marker says whose it is.
                session.marker_for(old, run.tag).unlink()
                if leave == "an empty folder":
                    shutil.rmtree(old / "core")
                write(self.launch.log, "current")
                session.prepare_results(run)
                self.assertFalse(old.exists())
                self.assertEqual(archive.read_bytes(), original)
                archive.unlink()

    def test_archive_with_other_tables_does_not_claim_a_folder(self):
        run = self.runplan
        run.work.mkdir()
        session.prepare_results(run)
        old = run.work / "previous-badarchv"
        write(old / "outcomes.tsv", release.OUTCOMES_HEADER + "\n")
        write(old / "notes", "private")
        archive = session.history_path(old)
        archive.parent.mkdir()
        with zipfile.ZipFile(archive, "w") as saved:
            saved.writestr("mods.tsv", "package\n")
            saved.writestr("outcomes.tsv", release.OUTCOMES_HEADER + "\n")
            saved.writestr("notes", "private")
        original = archive.read_bytes()
        write(self.launch.log, "current")
        session.prepare_results(run)
        self.assertEqual((old / "notes").read_text(), "private")
        self.assertEqual(archive.read_bytes(), original)

    def test_archive_verification_errors_stop_before_any_removal(self):
        folder = self.root / "previous-abcdefgh"
        write(folder / "player.log", "original")
        for error in (zlib.error("bad stream"), EOFError("short")):
            with (
                self.subTest(error=type(error).__name__),
                patch.object(zipfile.ZipFile, "testzip", side_effect=error),
                self.assertRaisesRegex(
                    release.Failure,
                    r"Could not verify archive .*previous-abcdefgh\.zip of",
                ),
            ):
                session.compress_previous(folder)
            self.assertEqual((folder / "player.log").read_text(), "original")
            self.assertEqual(list((self.root / "history").iterdir()), [])

    def test_failed_rotation_leaves_the_results_folder_unclaimed(self):
        run = self.runplan
        run.work.mkdir()
        # A legacy runner's results folder, accepted through owned save data.
        session.reset_owned(run.savedata, run.tag)
        write(run.results / "outcomes.tsv", "legacy rows")
        old = run.work / "previous-zzzzzzzz"
        write(old / "log", "original")
        session.marker_for(old, run.tag).touch()
        with (
            patch.object(session, "remove_previous", side_effect=OSError("stopped")),
            self.assertRaises(OSError),
        ):
            session.compress_previous(old)
        write(old / "log", "changed")
        before = {p: p.read_bytes() for p in run.work.rglob("*") if p.is_file()}
        with self.assertRaisesRegex(release.Failure, "doesn't match"):
            session.prepare_results(run)
        self.assertEqual(
            {p: p.read_bytes() for p in run.work.rglob("*") if p.is_file()}, before
        )
        marker = session.marker_for(run.results, run.tag)
        self.assertFalse(marker.exists())
        write(old / "log", "original")
        session.prepare_results(run)
        self.assertTrue(marker.is_file())

    def test_damaged_deflate_stream_preserves_loose_files_and_names_both_paths(self):
        folder = self.root / "previous-abcdefgh"
        write(folder / "player.log", "original" * 100)
        archive = self.root / "history/previous-abcdefgh.zip"
        archive.parent.mkdir()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as saved:
            saved.write(folder / "player.log", "player.log")
        # The first entry has an ASCII name and no extra fields. Set its
        # DEFLATE block type to the reserved value 3.
        data = bytearray(archive.read_bytes())
        data[30 + len("player.log")] |= 6
        archive.write_bytes(data)
        with zipfile.ZipFile(archive) as saved, self.assertRaises(zlib.error):
            saved.testzip()
        with self.assertRaises(release.Failure) as caught:
            session.compress_previous(folder)
        self.assertIn(str(archive), str(caught.exception))
        self.assertIn(f"match {folder}", str(caught.exception))
        self.assertEqual(archive.read_bytes(), data)
        self.assertEqual((folder / "player.log").read_text(), "original" * 100)

    def test_archiving_finishes_after_an_interrupted_removal(self):
        work = self.root / "archive"
        old = work / "previous-abcdefgh"
        write(old / "outcomes.tsv", "rows")
        session.marker_for(old, "DETEST").touch()
        write(old / "core/player-save.log", "log")
        copy = self.root / "copy"
        shutil.copytree(old, copy)
        session.compress_previous(old)
        archive = work / "history/previous-abcdefgh.zip"
        saved = archive.read_bytes()
        # The archive was published, then the run stopped: whole or in part.
        for remove in ((), ("outcomes.tsv",), ("outcomes.tsv", "core/player-save.log")):
            with self.subTest(removed=remove):
                shutil.copytree(copy, old)
                for name in remove:
                    (old / name).unlink()
                session.compress_previous(old)
                self.assertFalse(old.exists())
                self.assertEqual(archive.read_bytes(), saved)
        shutil.copytree(copy, old)
        # A matching archive elsewhere doesn't keep the evidence in this folder.
        elsewhere = self.root / "elsewhere.zip"
        elsewhere.write_bytes(saved)
        archive.unlink()
        archive.symlink_to(elsewhere)
        with self.assertRaisesRegex(release.Failure, "already exists"):
            session.compress_previous(old)
        archive.unlink()
        archive.write_bytes(saved)
        # Nor does one that lacks a folder or holds other bytes.
        (old / "extra").mkdir()
        with self.assertRaisesRegex(
            release.Failure, "already exists and doesn't match"
        ):
            session.compress_previous(old)
        (old / "extra").rmdir()
        # Check both length differences and changed bytes at the same length.
        for text in ("log and more", "lo", "LOG", "changed"):
            write(old / "core/player-save.log", text)
            with self.assertRaisesRegex(
                release.Failure, "already exists and doesn't match"
            ):
                session.compress_previous(old)
            self.assertEqual((old / "core/player-save.log").read_text(), text)
        archive.unlink()
        # Without hard links, the archive is renamed into place instead.
        with patch.object(
            session.os, "link", side_effect=OSError(errno.EPERM, "Not permitted")
        ):
            session.compress_previous(old)
        self.assertFalse(old.exists())
        self.assertEqual(
            sorted(p.name for p in archive.parent.iterdir()), [archive.name]
        )
        with zipfile.ZipFile(archive) as saved:
            self.assertEqual(saved.read("core/player-save.log"), b"changed")

    def test_batch_folders_move_only_with_the_logs_they_link_to(self):
        run = self.runplan
        run.work.mkdir()
        session.prepare_results(run)

        def batch(name, logs):
            folder = run.results / name
            folder.mkdir()
            session.marker_for(folder, run.tag).touch()
            if logs is not None:
                phases = [{"scenario": "x", "log": log} for log in logs]
                write(folder / "process.json", json.dumps({"phases": phases}))
            return folder

        log = self.launch.log.relative_to(run.results).as_posix()
        mine = batch("batch-mine0000", [log, None])
        partner = batch("batch-partner0", ["all/other.log", log])
        other = batch("batch-other000", ["all/save.log", "all/load.log"])
        unknown = batch("batch-unknown0", None)
        session.prepare_results(run)
        (previous,) = run.work.glob("previous-*")
        for folder in (mine, partner, unknown):
            self.assertTrue((previous / folder.name).is_dir(), folder.name)
            self.assertFalse(folder.exists())
        self.assertTrue((other / "process.json").is_file())

    def launch_game(self, mode, *, measure=False, expected=1):
        run = self.runplan
        write(run.place.app / "Version.txt", "1.7.9999")
        shutil.copy2(HERE / "Runner/fake_game.py", run.place.managed / "RimWorld")
        self.launch.measure = measure
        run.timeout = 1 if mode == "hang" else 10
        run.start_timeout = 1 if mode in ("no-start", "transition") else 9
        output = io.StringIO()
        with (
            patch.dict(
                os.environ,
                FAKE_TAG=run.tag,
                FAKE_DLL=run.proj.config.build.dll,
                FAKE_PACKAGE="me.demo",
                FAKE_FIELD="demo",
                FAKE_FORMAT=run.profile.get("log_format", "checks"),
                FAKE_ERRORS="{}",
                FAKE_MODE=mode,
            ),
            patch.object(workshop, "game_running", return_value=False),
            patch.object(session.sys, "platform", "darwin"),
            patch.object(session, "build"),
            contextlib.redirect_stdout(output),
        ):
            began = time.monotonic()
            if expected in (2, 130):
                # The CLI maps a setup failure to exit 2. Run it through the real dispatcher.
                dispatch = runpy.run_path(str(HERE / "run.py"))["main"]
                with (
                    patch.object(runner, "Run", return_value=self.runplan),
                    contextlib.chdir(self.repo),
                    contextlib.redirect_stderr(output),
                ):
                    status = dispatch(["game"])
            else:
                status = runner.execute(self.runplan)
            self.assertEqual(status, expected, output.getvalue())
            self.assertLess(time.monotonic() - began, 7, output.getvalue())
        self.assertEqual(
            list(self.mods.iterdir()), [self.mods / ".srl-ingame-tests.lock"]
        )
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")
        self.assertFalse(recovery.location(self.runplan).exists())
        return output.getvalue()

    def test_real_process_reports_the_language_it_ran_in(self):
        profile = (
            'check_language = true\n[scenario.save]\nlanguage = "German (Deutsch)"\n'
        )
        write(self.profile, PROFILE.replace("[local]", profile + "[local]"))
        switched = json.dumps({"core-save": "French (Français)"})
        for mode, languages, expected in (
            ("", "{}", 0),
            ("wrong-language", "{}", 1),
            ("", switched, 1),
        ):
            with (
                self.subTest(mode=mode, languages=languages),
                patch.dict(os.environ, FAKE_LANGUAGES=languages),
            ):
                self.runplan = self.prepare("--config", "core", "save")
                self.launch = self.runplan.launches[0]
                output = self.launch_game(mode, expected=expected)
                ran = "French (Français)" if languages == switched else "English"
                self.assertEqual(
                    f"the game ran in {ran}, not German (Deutsch)" in output,
                    bool(expected),
                )

    def test_second_scenario_of_a_pair_changes_the_language(self):
        for languages, expected in (({"core-save.2": "German (Deutsch)"}, 0), ({}, 1)):
            with (
                self.subTest(languages=languages),
                patch.dict(os.environ, FAKE_LANGUAGES=json.dumps(languages)),
            ):
                run = self.paired("--config", "core")
                run.profile["check_language"] = True
                run.launches[1].scenario.switch_language = "German (Deutsch)"
                output = self.launch_game("", expected=expected)
                self.assertEqual(len(run.starts), 1)
                self.assertIn("PASSED core: save", output)
                self.assertEqual(
                    "the game ran in English, not German (Deutsch)" in output,
                    bool(expected),
                )

    def test_real_process_overall_timeout_and_peak_memory(self):
        output = self.launch_game("hang", measure=True)
        self.assertIn("stopped after 1s", output)
        self.assertRegex(
            self.launch.stdout.read_text(), r"[1-9][0-9]*  maximum resident set size"
        )

    def test_real_process_start_timeout(self):
        output = self.launch_game("no-start", expected=2)
        self.assertIn("didn't start within 1 s", output)
        self.assertFalse(self.runplan.launches[1].log.exists())

    def test_real_process_wrong_mods(self):
        self.assertIn(
            "without demo.harness", self.launch_game("wrong-mods", expected=2)
        )

    def test_real_process_exit_deadline(self):
        write(self.profile, "exit_grace = 1\n" + PROFILE)
        self.runplan = self.prepare("--config", "core")
        self.launch = self.runplan.launches[0]
        self.assertIn("within 1 s after RESULT", self.launch_game("no-exit"))

    def test_exit_grace_default_and_hook_override(self):
        self.assertEqual(self.runplan.exit_grace, 15)
        for bad in ("0", "-1", "1.5", "true", '"20"'):
            with (
                self.subTest(value=bad),
                self.assertRaisesRegex(release.Failure, "exit_grace"),
            ):
                write(self.profile, f"exit_grace = {bad}\n" + PROFILE)
                self.prepare()
        write(self.profile, 'hooks = "hooks.py"\n' + PROFILE)
        write(
            self.profile.with_name("hooks.py"),
            "def prepare(run):\n    run.exit_grace = 45\n",
        )
        self.assertEqual(self.prepare().exit_grace, 45)

    def test_real_process_archived_checks_and_summary(self):
        output = self.launch_game("checks")
        for text in (
            "PASS loaded the fixture",
            "FAIL check-the-save",
            "SKIP optional",
            "NOTE coverage",
            "coverage: 9 defs",
            "Summary",
        ):
            self.assertIn(text, output)
        self.assertRegex(output, r"FAILED core: save in [\d.]+ s")

    def test_real_process_pass(self):
        self.assertIn("PASSED core: load", self.launch_game("", expected=0))

    def test_real_process_receives_mod_order_headless_and_rendering_options(self):
        (self.runplan.place.app / "Data/Biotech").mkdir()
        write(self.profile, "use_mod_flag = true\n" + PROFILE + "draw = true\n")
        extra = self.root / "extra"
        make_mod(extra, "some.extra")
        self.runplan = self.prepare(
            "--headless", "--config", "all", "--with-mod", str(extra)
        )
        self.launch, load = self.runplan.launches
        with (
            patch.dict(os.environ, WAYLITH_BACKEND="inherited"),
            patch.object(runner.subprocess, "Popen", wraps=subprocess.Popen) as start,
        ):
            self.launch_game("", expected=0)
        save_cmd = self.launch.log.read_text().splitlines()[0].split()
        load_cmd = load.log.read_text().splitlines()[0].split()
        self.assertIn("-Headless", save_cmd)
        self.assertIn("-mod=some.extra,me.demo,demo.harness", save_cmd)
        self.assertNotIn("-Headless", load_cmd)
        self.assertIn("-mod=some.extra,demo.harness", load_cmd)
        self.assertEqual(
            [
                call.kwargs["env"].get("WAYLITH_BACKEND")
                for call in start.call_args_list
            ],
            [None, "offscreen"],
        )

    def test_window_and_dlc_exclusion_reach_the_game_process(self):
        # Excluding an absent expansion leaves the installed set unchanged.
        # The explicit exclusion must still suppress -mod=.
        write(self.profile, "use_mod_flag = true\n" + PROFILE)
        self.runplan = self.prepare("--window", "--without-dlc", "Biotech", "save")
        self.launch = self.runplan.launches[0]
        with (
            patch.dict(os.environ, WAYLITH_BACKEND="inherited"),
            patch.object(runner.subprocess, "Popen", wraps=subprocess.Popen) as start,
        ):
            self.launch_game("", expected=0)
        command = self.launch.log.read_text().splitlines()[0]
        self.assertNotIn("-mod=", command)
        self.assertNotIn("-Headless", command)
        self.assertNotIn("WAYLITH_BACKEND", start.call_args.kwargs["env"])

    def test_nonzero_exit_after_passing_result(self):
        self.assertIn("the game exited with status 7", self.launch_game("bad-exit"))

    def test_interrupt_reaps_the_stand_in_and_restores_the_install(self):
        wait = runner.wait_game
        children = []

        def interrupt_once(process, timeout, measure):
            if not children:
                children.append(process)
                raise KeyboardInterrupt
            return wait(process, timeout, measure)

        with patch.object(runner, "wait_game", side_effect=interrupt_once):
            self.launch_game("hang", expected=130)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)

    def interrupt_child(self, phase):
        # The child exits without unwinding either context manager.
        program = """
import os, sys
from pathlib import Path
phase = sys.argv.pop()
sys.path[:0] = sys.argv[1:]
import plan, recovery, session, workshop
run = plan.Run(workshop.project(Path.cwd()), ["--config", "core"])
session.sys.platform = "darwin"
workshop.game_running = lambda: False
root = recovery.location(run)
rename = Path.rename
def interrupt(source, target):
    if phase == "prepare" and target == root:
        os._exit(73)
    result = rename(source, target)
    if phase == "restored" and source == root:
        os._exit(73)
    return result
Path.rename = interrupt
with session.locked(run), session.staged(run):
    (run.logs / "Player.log").write_text("substitute")
    (run.logs / "Player-prev.log").unlink(missing_ok=True)
    if phase == "active":
        os._exit(73)
"""
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                program,
                HERE / "InGame",
                HERE / "Release",
                phase,
            ],
            cwd=self.repo,
            check=False,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(done.returncode, 73, done.stderr)

    def test_cleanup_after_exit_on_either_side_of_active_recovery(self):
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        write(original / "my-file", "important")
        for phase in ("prepare", "restored"):
            with self.subTest(phase=phase):
                self.interrupt_child(phase)
                (folder,) = self.install.glob(f".rimworld-{phase}-*")
                self.assertTrue((folder / "session/log-backup/Player.log").is_file())
                self.assertFalse(recovery.location(self.runplan).exists())
                with (
                    patch.object(session.sys, "platform", "darwin"),
                    patch.object(workshop, "game_running", return_value=False),
                    session.locked(self.prepare("--work", str(self.root / "next"))),
                ):
                    self.assertFalse(folder.exists())
                    self.assertEqual((original / "my-file").read_text(), "important")
                    self.assertEqual((self.logs / "Player.log").read_text(), "old log")

    def test_cleanup_requires_ownership_and_disposable_contents(self):
        self.interrupt_child("prepare")
        (folder,) = self.install.glob(".rimworld-prepare-*")
        unmanaged = self.install / ".rimworld-restored-other"
        write(unmanaged / "keep", "personal")
        copied = self.install / ".rimworld-prepare-copy"
        shutil.copytree(folder, copied)
        link = self.install / ".rimworld-prepare-link"
        link.symlink_to(folder)
        payload = folder / "session"
        parked = payload / "parked-mods/keep"
        write(parked, "important")
        recovery.cleanup(self.runplan)
        self.assertEqual(parked.read_text(), "important")
        parked.unlink()
        (payload / "session.json").unlink()  # A partial preparation is disposable.
        with patch.object(self.runplan, "logs", self.mods):
            recovery.cleanup(self.runplan)
            self.assertTrue(folder.is_dir())
        recovery.cleanup(self.runplan)
        self.assertFalse(folder.exists())
        self.assertTrue(link.is_symlink())
        self.assertTrue((copied / recovery.OWNER).is_file())
        self.assertEqual((unmanaged / "keep").read_text(), "personal")

    def test_cleanup_preserves_unknown_files_in_owned_scratch_folders(self):
        for name in (
            "notes",
            "session/other",
            "session/copies/Demo/notes",
            "session/log-backup/other.log",
        ):
            with (
                self.subTest(name=name),
                recovery.scratch(self.runplan, "prepare") as payload,
            ):
                personal = payload.parent / name
                write(personal, "keep")
                recovery.cleanup(self.runplan)
                self.assertEqual(personal.read_text(), "keep")
                personal.unlink()
                recovery.cleanup(self.runplan)
                self.assertFalse(payload.parent.exists())

    def test_cleanup_refuses_links_even_in_expected_locations(self):
        for name in ("session.json", "copies/Demo", "log-backup/Player.log"):
            with (
                self.subTest(name=name),
                recovery.scratch(self.runplan, "prepare") as payload,
            ):
                link = payload / name
                link.parent.mkdir(exist_ok=True)
                link.symlink_to(self.logs / "Player.log")
                recovery.cleanup(self.runplan)
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.read_text(), "old log")

    def test_cleanup_checks_the_session_identity_before_removal(self):
        with recovery.scratch(self.runplan, "prepare") as payload:
            # A fresh empty directory has the right layout but the wrong identity.
            moved = payload.rename(self.root / "moved")
            payload.mkdir()
            recovery.cleanup(self.runplan)
            self.assertTrue(payload.is_dir())
            payload.rmdir()
            # A completed rename can leave only the valid ownership marker.
            recovery.cleanup(self.runplan)
            self.assertFalse(payload.parent.exists())
            self.assertTrue(moved.is_dir())

    def test_cleanup_rejects_invalid_owner_and_destination(self):
        with recovery.scratch(self.runplan, "prepare") as payload:
            marker = payload.parent / recovery.OWNER
            original = json.loads(marker.read_text())
            wrong = dict(original["destination"], logs=str(self.mods))
            for record in ([], dict(original, destination=wrong)):
                with self.subTest(record=record):
                    marker.write_text(json.dumps(record))
                    recovery.cleanup(self.runplan)
                    self.assertTrue(payload.is_dir())
            marker.write_text(json.dumps(original))
            recovery.cleanup(self.runplan)
            self.assertFalse(payload.parent.exists())

    def test_finished_restore_allows_later_replacement_of_installed_mod(self):
        installed = self.mods / "Installed"
        make_mod(installed, "me.demo")
        self.interrupt_child("restored")
        (folder,) = self.install.glob(".rimworld-restored-*")
        installed.rename(self.root / "old-version")
        make_mod(installed, "me.demo")
        write(installed / "new-file", "updated")
        parked = folder / "session/parked-mods/Installed"
        parked.mkdir()
        recovery.cleanup(self.runplan)
        self.assertTrue(parked.is_dir())
        parked.rmdir()
        recovery.cleanup(self.runplan)
        self.assertFalse(folder.exists())
        self.assertEqual((installed / "new-file").read_text(), "updated")

    def test_restored_cleanup_ignores_a_deleted_copy_and_its_live_replacement(self):
        root = recovery.start(self.runplan, [], ["Demo"])
        (root / "copies/Demo").rmdir()
        (root / "session.json").rename(root / "restoring.json")
        with recovery.scratch(self.runplan, "restored") as payload:
            root.rename(payload)
            replacement = self.mods / "Demo/notes"
            write(replacement, "new install")
            recovery.cleanup(self.runplan)
            self.assertFalse(payload.parent.exists())
            self.assertEqual(replacement.read_text(), "new install")

    def test_recovery_preserves_an_unreadable_journal_for_inspection(self):
        root = recovery.start(self.runplan, [], [])
        journal = root / "session.json"
        journal.write_text("{")
        write(self.logs / "Player.log", "current log")
        with self.assertRaisesRegex(release.Failure, "Invalid recovery record"):
            recovery.restore(self.runplan, interrupted=True)
        self.assertEqual(journal.read_text(), "{")
        self.assertEqual((self.logs / "Player.log").read_text(), "current log")
        self.assertEqual((root / "log-backup/Player.log").read_text(), "old log")

    def test_active_restore_still_checks_originals_already_returned(self):
        installed = self.mods / "Installed"
        make_mod(installed, "me.demo")
        root = recovery.start(self.runplan, [installed], ["Demo"])
        write(installed / "new-file", "updated")
        with self.assertRaisesRegex(release.Failure, "changed original"):
            recovery.restore(self.runplan)
        self.assertTrue(root.is_dir())
        self.assertEqual((installed / "new-file").read_text(), "updated")

    def test_recover_after_abrupt_exit(self):
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        write(original / "my-file", "important")
        write(self.logs / "Player-prev.log", "older log")
        self.interrupt_child("active")
        self.assertEqual(
            {p.name for p in self.mods.iterdir()},
            {"DETest_Demo", "DETest_Harness", ".srl-ingame-tests.lock"},
        )
        self.assertFalse(original.exists())
        with (
            patch.object(session.sys, "platform", "darwin"),
            patch.object(workshop, "game_running", return_value=False),
            session.locked(self.prepare("--work", str(self.root / "next"))),
        ):
            self.assertEqual(
                set(self.mods.iterdir()),
                {original, self.mods / ".srl-ingame-tests.lock"},
            )
            self.assertEqual((original / "my-file").read_text(), "important")
            self.assertEqual((self.logs / "Player.log").read_text(), "old log")
            self.assertEqual((self.logs / "Player-prev.log").read_text(), "older log")
        self.assertFalse(recovery.location(self.runplan).exists())

    def test_legacy_recovery_checks_even_unmoved_originals_and_restores_old_digests(
        self,
    ):
        live, saved = self.mods / "Live", self.mods / "Saved"
        for mod in (live, saved):
            write(mod / "notes", "original")
        write(saved / ".DS_Store", "old Finder metadata")
        root = recovery.start(self.runplan, [live, saved], [])
        journal = root / "session.json"
        record = json.loads(journal.read_text())
        del record["install_id"]
        # Recorded by d04ae54 for this fixture, including the Finder metadata.
        record["parked"]["Saved"][1] = (
            "ea59cc5550f398c188d132d16a761f98661a75d77760a0cec09cb1189528eacd"
        )
        self.assertNotEqual(record["parked"]["Saved"][1], recovery.digest(saved))
        journal.write_text(json.dumps(record))
        parked = saved.rename(root / "parked-mods/Saved")
        write(live / "notes", "edited")
        with self.assertRaisesRegex(release.Failure, "changed original: .*Live"):
            recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((live / "notes").read_text(), "edited")
        self.assertTrue(parked.exists())
        write(live / "notes", "original")
        recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((saved / "notes").read_text(), "original")
        self.assertEqual((saved / ".DS_Store").read_text(), "old Finder metadata")
        self.assertFalse(root.exists())

    def test_legacy_record_still_requires_the_right_install_and_directory_identities(
        self,
    ):
        root = recovery.start(self.runplan, [], [])
        journal = root / "session.json"
        record = json.loads(journal.read_text())
        del record["install_id"]
        for change in (
            {"install": str(self.repo)},
            {"mods_id": None},
            {"logs_id": None},
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(release.Failure, "belongs to different"),
            ):
                journal.write_text(json.dumps(dict(record, **change)))
                recovery.restore(self.runplan, interrupted=True)
        journal.write_text(json.dumps(record))
        recovery.restore(self.runplan, interrupted=True)
        self.assertFalse(root.exists())

    def test_recovery_retry_preserves_edits_to_originals_already_in_mods(self):
        returned, blocked, unmoved = (
            self.mods / name for name in ("First", "Second", "Third")
        )
        for mod in (returned, blocked, unmoved):
            write(mod / "notes", "original")
        root = recovery.start(self.runplan, [returned, blocked, unmoved], [])
        for mod in (returned, blocked):
            mod.rename(root / "parked-mods" / mod.name)
        write(blocked / "notes", "conflict")
        with self.assertRaisesRegex(release.Failure, "Cannot put .* back over"):
            recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((returned / "notes").read_text(), "original")
        self.assertEqual((blocked / "notes").read_text(), "conflict")

        blocked.rename(self.root / "conflict")
        for mod in (returned, unmoved):
            write(mod / "notes", "edited")
        recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((blocked / "notes").read_text(), "original")
        for mod in (returned, unmoved):
            self.assertEqual((mod / "notes").read_text(), "edited")
        self.assertFalse(root.exists())

    def test_recovery_retry_still_checks_identity_and_parked_contents(self):
        live, saved = self.mods / "Live", self.mods / "Saved"
        for mod in (live, saved):
            write(mod / "notes", "original")
        root = recovery.start(self.runplan, [live, saved], [])
        parked = saved.rename(root / "parked-mods" / saved.name)
        (root / "session.json").rename(root / "restoring.json")

        original = live.rename(self.root / "original")
        shutil.copytree(original, live)
        with self.assertRaisesRegex(release.Failure, "changed original: .*Live"):
            recovery.restore(self.runplan, interrupted=True)
        live.rename(self.root / "replacement")
        original.rename(live)
        write(parked / "notes", "edited")
        with self.assertRaisesRegex(release.Failure, "changed original: .*Saved"):
            recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((parked / "notes").read_text(), "edited")

    def test_unexpected_backup_stops_restore_before_moving_files(self):
        installed = self.mods / "Installed"
        write(installed / "notes", "original")
        root = recovery.start(self.runplan, [installed], ["Demo"])
        parked = installed.rename(root / "parked-mods/Installed")
        active = (root / "copies/Demo").rename(self.mods / "Demo")
        write(self.logs / "Player.log", "newer log")
        extra = root / "log-backup/Player-prev.log"
        write(extra, "unrecorded")
        with self.assertRaisesRegex(
            release.Failure, "Unexpected files in .*log-backup"
        ):
            recovery.restore(self.runplan, interrupted=True)
        self.assertTrue(active.is_dir())
        self.assertFalse(installed.exists())
        self.assertEqual((parked / "notes").read_text(), "original")
        self.assertEqual(extra.read_text(), "unrecorded")
        self.assertEqual((self.logs / "Player.log").read_text(), "newer log")
        extra.unlink()
        recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((installed / "notes").read_text(), "original")
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")

    def test_recovery_does_not_trust_tampered_backup(self):
        folder = recovery.start(self.runplan, [], ["Demo"])
        write(folder / "log-backup/Player.log", "bad")
        with self.assertRaisesRegex(release.Failure, "Changed log backup"):
            recovery.restore(self.runplan)
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")

    def test_interrupted_recovery_preserves_new_logs_and_files_even_on_retry(self):
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        self.interrupt_child("active")
        write(self.mods / "DETest_Demo/extra", "new data")
        write(self.logs / "Player.log", "newer")
        write(self.logs / "Player-prev.log", "newer too")
        # Crash before returning the original, which comes before the logs.
        rename = Path.rename

        def interrupt(path, dest):
            if dest == original:
                raise KeyboardInterrupt
            return rename(path, dest)

        with (
            patch.object(Path, "rename", interrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            recovery.restore(self.runplan, interrupted=True)
        self.assertTrue(recovery.location(self.runplan).exists())
        with (
            patch.object(session.sys, "platform", "darwin"),
            patch.object(workshop, "game_running", return_value=False),
            session.locked(self.runplan),
        ):
            self.assertTrue(original.is_dir())
        kept = list(self.install.glob(".rimworld-recovered-*"))
        self.assertIn("newer", [(p / "Player.log").read_text() for p in kept])
        self.assertIn(
            "newer too",
            [f.read_text() for p in kept for f in p.glob("Player-prev.log")],
        )
        self.assertIn(
            "new data",
            [
                f.read_text()
                for p in kept
                for f in p.glob("session/copies/DETest_Demo/extra")
            ],
        )
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")
        self.assertFalse((self.logs / "Player-prev.log").exists())

    def test_recover_deleted_copy_and_finder_metadata(self):
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        self.interrupt_child("active")
        root = recovery.location(self.runplan)
        shutil.rmtree(self.mods / "DETest_Demo")
        for name in (
            ".",
            "copies",
            "parked-mods",
            "log-backup",
            "parked-mods/Installed/About",
        ):
            write(root / name / ".DS_Store", "Finder")
        link = root / "copies/.DS_Store"
        link.unlink()
        link.symlink_to(self.logs / "Player.log")
        with self.assertRaisesRegex(release.Failure, "Unexpected files"):
            recovery.restore(self.runplan, interrupted=True)
        link.unlink()
        recovery.restore(self.runplan, interrupted=True)
        self.assertEqual(plan.package_id(original), "me.demo")

    def test_missing_copy_after_same_named_original_returned(self):
        original = self.mods / "Demo"
        make_mod(original, "me.demo")
        root = recovery.start(self.runplan, [original], ["Demo"])
        (root / "copies/Demo").rmdir()
        (root / "session.json").rename(root / "restoring.json")
        recovery.restore(self.runplan, interrupted=True)
        self.assertEqual(plan.package_id(original), "me.demo")

    def renumber(self, path, change):
        """Rewrite the device numbers in a recovery record, as if its volumes were mounted again since."""

        def visit(value, key=None):
            if isinstance(value, dict):
                return {k: visit(v, k) for k, v in value.items()}
            if isinstance(value, list) and len(value) == 2:
                if isinstance(value[0], list):  # A parked original and its digest.
                    return [visit(value[0], key), value[1]]
                return [change(key, value[0]), value[1]]
            return value

        path.write_text(json.dumps(visit(json.loads(path.read_text()))))

    def test_recovery_after_a_volume_gets_another_device_number(self):
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        write(original / "my-file", "important")
        self.interrupt_child("active")
        journal = recovery.location(self.runplan) / "session.json"
        saved = journal.read_text()
        # Mods and logs share a volume here, so they can't have moved apart.
        for name, problem in (
            ("install_id", "belongs to different"),
            ("logs_id", "belongs to different"),
            ("Installed", "changed original"),
            ("DETest_Demo", "Test copy replaced"),
        ):
            with self.subTest(name=name):
                self.renumber(journal, lambda key, dev, n=name: dev + (key == n))
                with self.assertRaisesRegex(release.Failure, problem):
                    recovery.restore(self.runplan, interrupted=True)
                self.assertFalse(original.exists())
                journal.write_text(saved)
        for name in ("install_id", "mods_id", "logs_id"):
            with self.subTest(replaced=name):
                record = json.loads(saved)
                record[name][1] += 1  # Another folder is at the same path now.
                journal.write_text(json.dumps(record))
                with self.assertRaisesRegex(release.Failure, "belongs to different"):
                    recovery.restore(self.runplan, interrupted=True)
        journal.write_text(saved)
        self.renumber(journal, lambda key, dev: dev + 4)
        recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((original / "my-file").read_text(), "important")
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")
        self.assertFalse(journal.parent.exists())

    def test_cleanup_after_a_volume_gets_another_device_number(self):
        for phase in ("prepare", "restored"):
            with self.subTest(phase=phase):
                self.interrupt_child(phase)
                (folder,) = self.install.glob(f".rimworld-{phase}-*")
                marker = folder / recovery.OWNER
                saved = marker.read_text()
                for name in ("folder_id", "session_id", "mods_id"):
                    self.renumber(marker, lambda key, dev, n=name: dev + (key == n))
                    recovery.cleanup(self.runplan)
                    self.assertTrue(folder.is_dir(), name)
                    marker.write_text(saved)
                self.renumber(marker, lambda key, dev: dev + 4)
                for journal in folder.glob("session/*.json"):
                    self.renumber(journal, lambda key, dev: dev + 4)
                recovery.cleanup(self.runplan)
                self.assertFalse(folder.exists())

    def test_a_disk_filled_by_staging_still_gets_the_originals_back(self):
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        copy = self.mods / "DETest_Demo"
        full = OSError(errno.ENOSPC, "No space left on device")
        rename = Path.rename

        def fill(source, target, **kwargs):
            write(Path(target) / "partial", "fills the disk")
            raise full

        def limited(source, target):
            # On a full APFS volume, a rename fails until something is deleted.
            if (copy / "partial").exists():
                raise full
            return rename(source, target)

        with (
            patch.object(session.shutil, "copytree", side_effect=fill),
            patch.object(Path, "rename", limited),
            self.assertRaises(OSError) as caught,
            session.staged(self.runplan),
        ):
            self.fail("staged on a full disk")
        self.assertIs(caught.exception, full)
        self.assertEqual(list(self.mods.iterdir()), [original])
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")
        self.assertFalse(recovery.location(self.runplan).exists())

    def test_logs_that_cannot_be_restored_do_not_keep_the_originals_away(self):
        original = self.mods / "Installed"
        make_mod(original, "me.demo")
        full = OSError(errno.ENOSPC, "No space left on device")
        real = shutil.copy2

        def copy(source, target, **kwargs):
            if "log-backup" in str(source):
                raise full
            return real(source, target, **kwargs)

        with (
            patch.object(recovery.shutil, "copy2", copy),
            self.assertRaisesRegex(release.Failure, "Restore failed: .*No space left"),
            session.staged(self.runplan),
        ):
            write(self.logs / "Player.log", "test log")
        self.assertEqual(list(self.mods.iterdir()), [original])
        self.assertEqual((self.logs / "Player.log").read_text(), "test log")
        recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((self.logs / "Player.log").read_text(), "old log")
        self.assertEqual(plan.package_id(original), "me.demo")
        self.assertFalse(recovery.location(self.runplan).exists())

    def test_a_copy_that_cannot_be_deleted_still_moves_aside(self):
        original = self.mods / "Demo"
        make_mod(original, "me.demo")
        root = recovery.start(self.runplan, [original], ["Demo"])
        original.rename(root / "parked-mods/Demo")
        active = (root / "copies/Demo").rename(original)
        write(active / "file", "test copy")
        with patch.object(recovery.shutil, "rmtree"):
            recovery.restore(self.runplan)
        self.assertEqual(plan.package_id(original), "me.demo")
        self.assertFalse((original / "file").exists())

    def test_recovery_does_not_remove_replacement_copy(self):
        self.interrupt_child("active")
        target = self.mods / "DETest_Demo"
        target.rename(self.root / "old")
        write(target / "keep", "user files")
        with self.assertRaisesRegex(release.Failure, "Test copy replaced"):
            recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((target / "keep").read_text(), "user files")

    def test_unmoved_original_and_destination_alias(self):
        installed = self.mods / "Installed"
        make_mod(installed, "me.demo")
        root = recovery.start(self.runplan, [installed], ["Demo"])
        record = root / "session.json"
        data = json.loads(record.read_text())
        alias = self.root / "also-logs"
        alias.symlink_to(self.logs)
        record.write_text(json.dumps(dict(data, logs=str(alias))))
        write(installed / "edit", "kept")
        recovery.restore(self.runplan, interrupted=True)
        self.assertEqual((installed / "edit").read_text(), "kept")

    def test_kill_race_still_reaps_the_process(self):
        with (
            patch.object(runner, "wait_game", side_effect=[False, False, True]) as wait,
            patch.object(os, "killpg", side_effect=ProcessLookupError) as kill,
        ):
            runner.stop(Mock(pid=123), None)
        kill.assert_called_with(123, signal.SIGKILL)
        self.assertEqual(wait.call_count, 3)
