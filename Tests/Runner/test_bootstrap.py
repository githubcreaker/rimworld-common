"""Exercise fresh clones, offline reuse and pin changes with local Git remotes."""

import ast
import contextlib
import io
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TESTS / "Release"))
import bootstrap
import pins
import release
import workshop
from test_release import ABOUT, DECLARATIONS, MINIMAL, common_checkout, git, repository

ENTRY_POINTS = (
    "run.py",
    "Release/bootstrap.py",
    "Release/release.py",
    "Release/workshop.py",
    "Release/xmlcheck.py",
)


class PythonVersion(unittest.TestCase):
    def test_older_python_stops_before_loading_a_mod_or_its_pin(self):
        # Python 3.10 has no `tomllib`, so importing it before the check
        # would end in a traceback instead of the message.
        for version, setup in (
            ((3, 13), ""),
            ((3, 10), "sys.modules['tomllib'] = None\n"),
        ):
            probe = (
                "import runpy, sys\n"
                f"sys.version_info = ({version[0]}, {version[1]}, 0, 'final', 0)\n"
                f"{setup}"
                "runpy.run_path(sys.argv[1], run_name='__main__')"
            )
            for tool in ENTRY_POINTS:
                with self.subTest(version=version, tool=tool):
                    result = subprocess.run(
                        [sys.executable, "-I", "-c", probe, TESTS / tool, "--help"],
                        check=False,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("Python 3.14 or later", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_entry_points_parse_on_older_python(self):
        """Python parses a whole file before it runs any of it, the version check included.

        Test with 3.9, the Python that comes with macOS. With target-version
        py314, `ruff format` turns `except (A, B):` into `except A, B:`, which
        Python 3.13 and earlier can't parse. Keep `# fmt: skip` on those lines.
        """
        for tool in ENTRY_POINTS:
            with self.subTest(tool=tool):
                path = TESTS / tool
                try:
                    ast.parse(
                        path.read_text(encoding="utf-8"), path, feature_version=(3, 9)
                    )
                except SyntaxError as error:
                    self.fail(
                        f"Python 3.9 can't parse {tool}:{error.lineno}: {error.msg}"
                    )


class ToolSignals(unittest.TestCase):
    def test_stop_during_spawn_is_forwarded_once_and_handlers_are_restored(self):
        before = {sig: signal.getsignal(sig) for sig in bootstrap.STOP_SIGNALS}
        with (
            patch.object(bootstrap.subprocess, "Popen") as popen,
            patch.object(
                bootstrap.os, "killpg", side_effect=ProcessLookupError
            ) as send,
        ):
            child = popen.return_value.__enter__.return_value
            child.pid = 123

            def spawn(*args, **kwargs):
                signal.raise_signal(signal.SIGINT)
                return popen.return_value

            def finish():
                signal.raise_signal(signal.SIGINT)
                return 0

            popen.side_effect = spawn
            child.wait.side_effect = finish
            self.assertEqual(bootstrap.run_tool(["tool"]), 130)
            send.assert_called_once_with(child.pid, signal.SIGINT)
            child.wait.assert_called_once()
        self.assertEqual({sig: signal.getsignal(sig) for sig in before}, before)

    def test_a_tool_that_has_just_exited(self):
        # macOS refuses to signal a group whose processes have all exited.
        for error in (ProcessLookupError, PermissionError):
            with (
                self.subTest(error=error),
                patch.object(bootstrap.os, "killpg", side_effect=error) as send,
                patch.object(bootstrap.subprocess, "Popen") as popen,
            ):
                child = popen.return_value.__enter__.return_value
                child.wait.side_effect = lambda: signal.raise_signal(signal.SIGTERM)
                self.assertEqual(bootstrap.run_tool(["tool"]), 143)
                send.assert_called_once()

    def test_a_closed_terminal_doesn_t_stop_the_tool_s_cleanup(self):
        class Closed(io.StringIO):
            def write(self, _text):
                raise OSError(5, "Input/output error")

        log = io.StringIO()
        code = "print('undoing', flush=True); print('undone')"
        with contextlib.redirect_stdout(Closed()):
            status = bootstrap.run_tool([sys.executable, "-I", "-c", code], log=log)
        self.assertEqual((status, log.getvalue()), (0, "undoing\nundone\n"))

    def test_stop_signals_interrupt_a_command_and_give_its_exit_code(self):
        before = {sig: signal.getsignal(sig) for sig in bootstrap.STOP_SIGNALS}
        for sig in bootstrap.STOP_SIGNALS:
            with self.subTest(sig=sig):
                with (
                    self.assertRaises(KeyboardInterrupt) as stop,
                    bootstrap.stopping(),
                ):
                    signal.raise_signal(sig)
                self.assertEqual(bootstrap.stop_code(stop.exception), 128 + sig)
                self.assertEqual({s: signal.getsignal(s) for s in before}, before)

    def test_nohup_keeps_a_command_running_when_the_terminal_closes(self):
        self.addCleanup(signal.signal, signal.SIGHUP, signal.getsignal(signal.SIGHUP))
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        with bootstrap.stopping():
            signal.raise_signal(signal.SIGHUP)
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        with patch.object(bootstrap.subprocess, "Popen") as popen:
            child = popen.return_value.__enter__.return_value

            def finish():
                signal.raise_signal(signal.SIGHUP)
                return 0

            child.wait.side_effect = finish
            self.assertEqual(bootstrap.run_tool(["tool"]), 0)
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)


class Checkout(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "bootstrap fixtures"
        self.common = self.root / "rimworld-common"
        self.revision = common_checkout(self.common)
        self.tool = self.common / "Tests/run.py"
        self.pin = release.fingerprint(self.common / "Tests").encode()
        self.mod = self.make_mod("First mod")
        self.cache = self.root / "shared cache"
        self.cached = self.cache / self.revision
        self.remote = self.root / "remote"

    def make_mod(self, name, *, pinned=True):
        root = self.root / name
        root.mkdir()
        files = {
            release.SETTINGS: (MINIMAL + DECLARATIONS).encode(),
            "Example/About/About.xml": ABOUT.format(version="1.0.0").encode(),
            "CHANGELOG.md": b"# Changelog\n\n## 1.0.0\n\n- First.\n",
        }
        if pinned:
            files[release.LOCK] = self.pin
            files["Tests/run.py"] = Path(bootstrap.__file__).read_bytes()
        repository(root, files)
        return root

    def cli(self, *args, root=None, expected=0):
        # Redirect only the fixed upstream URL. No test can contact GitHub.
        env = dict(
            os.environ,
            RIMWORLD_COMMON_CACHE=str(self.cache),
            GIT_ALLOW_PROTOCOL="file",
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{self.remote.as_uri()}.insteadOf",
            GIT_CONFIG_VALUE_0=bootstrap.REMOTE,
        )
        result = subprocess.run(
            [sys.executable, "-I", (root or self.mod) / "Tests/run.py", *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(result.returncode, expected, output)
        return output

    def advance(self, filename="README.md"):
        with (self.common / filename).open("a") as f:
            f.write("\n# Another version\n")
        git(self.common, "add", "--", filename)
        git(self.common, "commit", "-qm", "Update tools")
        return release.fingerprint(self.common / "Tests").encode()


class Dispatcher(Checkout):
    def test_vale_suite_ignores_leftover_caches_and_runs_local_tests(self):
        shared = self.common / ".vale/tests/test_lint.py"
        shared.parent.mkdir(parents=True)
        shared.write_text(
            "import sys\nfrom pathlib import Path\n"
            "assert sys.argv[1:] == ['--mod', str(Path.cwd())]\n"
            "print('Ran shared checks')\n"
        )
        local = self.mod / ".vale/tests"
        (local / "__pycache__").mkdir(parents=True)
        self.assertIn("Ran shared checks", self.cli("--dev", "test-vale"))
        (local / "test_extra.py").write_text(
            "import unittest\nclass Extra(unittest.TestCase):\n"
            "    def test_local(self): print('Ran local checks')\n"
        )
        output = self.cli("--dev", "test-vale")
        self.assertIn("Ran shared checks", output)
        self.assertIn("Ran local checks", output)
        shared.write_text("raise SystemExit(7)\n")
        self.assertNotIn("Ran local checks", self.cli("--dev", "test-vale", expected=7))

    def test_shared_commands_use_the_selected_data_only_mod(self):
        def run(*args, expected=0):
            return self.cli(
                "--repo", self.mod, *args, root=self.common, expected=expected
            )

        self.assertIn("0 problem(s)", run("xml"))
        folder = self.mod / "Example"
        self.assertEqual(
            run("workshop", "sum", "Example").strip(), workshop.folder_sum(folder)
        )
        (folder / "About/About.xml").write_text("<broken>")
        self.assertIn("About.xml", run("xml", expected=1))

    def test_usage_errors_identify_missing_settings_and_extra_arguments(self):
        self.assertIn(
            f"no {release.SETTINGS}",
            self.cli("workshop", "status", root=self.common, expected=2),
        )
        self.assertIn(
            "fingerprint takes no arguments",
            self.cli("fingerprint", "extra", root=self.common, expected=2),
        )


class Bootstrap(Checkout):
    def test_vale_uses_mod_rules_and_paths_relative_to_the_caller(self):
        (self.mod / ".vale.ini").write_text("Vocab = Example\n")
        (self.root / "from caller.txt").write_text("A\u2019s\n", encoding="utf-8")
        for args in ((), ("--dev",)):
            with self.subTest(args=args):
                output = self.cli(*args, "vale", "from caller.txt", expected=1)
                self.assertIn(
                    "from caller.txt:1:2: error: Example.StraightQuotes:", output
                )

    def test_fetch_cannot_prompt_or_wait_indefinitely(self):
        with (
            patch.dict(os.environ, GIT_TERMINAL_PROMPT="1"),
            patch.object(bootstrap, "git"),
            patch.object(
                bootstrap.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("git", 120),
            ) as fetch,
            self.assertRaisesRegex(RuntimeError, "Timed out fetching"),
        ):
            bootstrap.cached_checkout(
                self.cache,
                self.revision,
                lambda: (self.mod, bootstrap.REMOTE),
                self.fail,
            )
        self.assertIn("fetch", fetch.call_args.args[0])
        self.assertEqual(fetch.call_args.kwargs["timeout"], 120)
        self.assertEqual(fetch.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_release_fetches_missing_history_from_the_configured_remote(self):
        previous = git(self.mod, "rev-parse", "HEAD")
        (self.mod / release.LOCK).write_bytes(self.advance())
        git(self.mod, "commit", "-qam", "New pin")
        # Only the redirected GitHub remote has the older commit. The launcher
        # and its temporary clone start with a shallow copy of the new pin.
        self.common.rename(self.remote)
        output = self.cli("release", "check", "--commit", previous)
        self.assertIn(f"Using pinned rimworld-common {self.revision}", output)
        self.assertIn("PASSED", output)
        self.assertEqual(git(self.cached, "rev-parse", "HEAD"), self.revision)

    def test_workshop_advice_survives_the_temporary_checkout(self):
        with (self.mod / release.SETTINGS).open("a") as settings:
            settings.write("""
[tests]
runner = ["{python}", "-I", "{common}/run.py", "game"]
scenarios = ["main"]
[tests.configs]
core = []
[[tests.groups]]
name = "baseline"
configs = ["core"]
mods = [{workshop_id = "111", package_id = "some.mod", name = "Some Mod"}]
""")
        profile = self.mod / "Tests/InGame/runner.toml"
        profile.parent.mkdir()
        profile.write_text('prefix = "TEST"')
        workshop = self.root / "Workshop"
        for item in ("111", "222"):
            about = workshop / item / "About/About.xml"
            about.parent.mkdir(parents=True)
            about.write_text(
                "<ModMetaData><packageId>some.mod</packageId></ModMetaData>"
            )
        with patch.dict(
            os.environ, WORKSHOP_DIR=str(workshop), RIMWORLD_DIR=str(self.root)
        ):
            output = self.cli("workshop", "status", expected=1)
        advice = next(
            line for line in output.splitlines() if "workshop unsubscribe" in line
        )
        command = shlex.split(advice.split("load: ")[-1])
        self.assertEqual(
            command, ["python3", "-I", "Tests/run.py", "workshop", "unsubscribe", "222"]
        )
        self.assertTrue((self.mod / command[2]).is_file())

    def test_sibling_can_be_dirty_and_on_another_revision(self):
        self.advance()
        self.tool.write_text("raise SystemExit('local edits ran')\n")
        self.assertIn("0 problem(s)", self.cli("xml"))
        self.assertEqual(git(self.cached, "rev-parse", "HEAD"), self.revision)
        self.assertIn("local edits ran", self.cli("--dev", "xml", expected=1))
        self.assertIn("local edits ran", self.tool.read_text())
        self.assertFalse(list(self.cached.rglob("__pycache__")))

    def test_fresh_clone_fetches_once_and_another_mod_works_offline(self):
        second = self.make_mod("Second")
        self.common.rename(self.remote)
        self.assertIn("0 problem(s)", self.cli("xml"))
        self.remote.rename(self.root / "offline")
        self.assertIn("PASSED", self.cli("release", "check", root=second))
        self.assertIn("0 problem(s)", self.cli("xml", root=second))
        self.assertEqual(list(self.cache.iterdir()), [self.cached])
        self.assertFalse(list(self.cached.rglob("__pycache__")))
        self.assertEqual(git(second, "status", "--porcelain"), "")
        self.assertIn("--dev requires", self.cli("--dev", "validate", expected=2))

    def test_forwards_arguments_and_returns_command_status(self):
        self.tool.write_text(
            "import sys, os\nprint(os.getcwd(), repr(sys.argv[1:]), sys.flags.isolated)\nsys.exit(17)\n"
        )
        pin = self.advance("Tests/run.py")
        (self.mod / release.LOCK).write_bytes(pin)
        args = ["game", "--plan", "with spaces", "--config=core"]
        self.assertIn(f"{self.mod} {args!r} 1", self.cli(*args, expected=17))

    def test_release_check_in_a_git_hook_leaves_the_repository_alone(self):
        """Git hands a hook the repository and index it is using, which `git -C` doesn't override."""
        log = self.root / "hook.log"
        unpinned = self.make_mod("Unpinned mod", pinned=False)
        self.enterContext(
            patch.dict(
                os.environ,
                RIMWORLD_COMMON_CACHE=str(self.cache),
                GIT_ALLOW_PROTOCOL="file",
            )
        )
        for mod, tool in ((self.mod, "Tests/run.py"), (unpinned, self.tool)):
            linked = self.root / f"{mod.name} linked"
            git(mod, "worktree", "add", "-q", "-b", "other", linked)
            hook = mod / ".git/hooks/pre-commit"
            hook.parent.mkdir(exist_ok=True)
            command = [sys.executable, "-I", tool, "release", "check", "--worktree"]
            hook.write_text(
                f"#!/bin/sh\nexec {shlex.join(map(str, command))} >{shlex.quote(str(log))} 2>&1\n"
            )
            hook.chmod(0o755)
            for checkout in (linked, mod):
                with self.subTest(tool=tool, checkout=checkout.name):
                    (checkout / "notes.txt").write_text("private")
                    with (checkout / "CHANGELOG.md").open("a") as f:
                        f.write("- Second.\n")
                    result = subprocess.run(
                        ["git", "-C", checkout, "-c", "user.name=test",
                         "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
                         "commit", "-qam", "mine"],
                        check=False, capture_output=True, text=True,
                    )  # fmt: skip
                    output = result.stderr + (log.read_text() if log.exists() else "")
                    self.assertEqual(result.returncode, 0, output)
                    self.assertIn("PASSED", output)
                    self.assertEqual(
                        git(checkout, "log", "--format=%s").splitlines(),
                        ["mine", "first"],
                    )
                    self.assertEqual(
                        git(checkout, "status", "--porcelain"), "?? notes.txt"
                    )
                    self.assertEqual(git(mod, "config", "core.bare"), "false")

    def test_release_can_select_an_older_pin_from_local_history_offline(self):
        previous = git(self.mod, "rev-parse", "HEAD")
        (self.mod / release.LOCK).write_bytes(self.advance())
        git(self.mod, "commit", "-qam", "New pin")
        out = self.cli("release", "check", "--commit", previous)
        self.assertIn(f"Using pinned rimworld-common {self.revision}", out)
        self.assertIn("PASSED", out)
        self.assertEqual(git(self.cached, "rev-parse", "HEAD"), self.revision)

    def test_no_fetch_for_help_or_missing_invalid_and_linked_pins(self):
        path = self.mod / release.LOCK
        path.unlink()
        self.assertIn("--dev", self.cli("--help"))
        self.assertIn("regular file", self.cli("xml", expected=1))
        path.write_text("# commit ../escape\n")
        self.assertIn("Invalid commit", self.cli("xml", expected=1))
        target = path.rename(self.root / "actual")
        path.symlink_to(target)
        self.assertIn("regular file", self.cli("xml", expected=1))
        self.assertFalse(self.cache.exists())

    def test_mismatched_hashes_prevent_publication_and_execution(self):
        self.tool.write_text("raise SystemExit('must never run')\n")
        new = self.advance("Tests/run.py")
        path = self.mod / release.LOCK
        for bad in (
            new.splitlines(keepends=True)[0],
            new + b"extra\n",
            new.split(b"\n", 1)[0] + b"\n" + self.pin.split(b"\n", 1)[1],
        ):
            path.write_bytes(bad)
            out = self.cli("xml", expected=1)
            self.assertIn("differs", out)
            self.assertNotIn("must never run", out)
            self.assertEqual(list(self.cache.iterdir()), [])

    def test_cache_cannot_substitute_code_or_a_different_checkout(self):
        self.cli("xml")
        extra = self.cached / "Tests/Runner"
        extra.mkdir()
        (extra / "validate.py").write_text("raise SystemExit('unexpected code')")
        self.assertIn("Unexpected files", self.cli("validate", expected=1))
        (extra / "validate.py").unlink()
        (self.cached / "Tests/run.py").write_text("raise SystemExit('altered code')")
        self.assertIn("local changes", self.cli("xml", expected=1))
        directory = self.cached.rename(self.root / "old cache")
        self.cached.symlink_to(directory)
        self.assertIn("Invalid common checkout", self.cli("xml", expected=1))

    def test_unavailable_commit_does_not_run_sibling_or_leave_partial_cache(self):
        (self.mod / release.LOCK).write_bytes(
            self.pin.replace(self.revision.encode(), b"f" * 40)
        )
        self.assertIn("Cannot fetch", self.cli("xml", expected=2))
        self.assertEqual(list(self.cache.iterdir()), [])


class Pins(Checkout):
    def install_build(self):
        for name, source in pins.BUILD_FILES.items():
            (self.mod / name).write_bytes((self.common / source).read_bytes())
        git(self.mod, "add", "--", *pins.BUILD_FILES)
        git(self.mod, "commit", "-qm", "Use the shared build files")

    def test_pin_refreshes_all_build_copies_only_for_mods_using_the_shared_build(self):
        self.install_build()
        other = self.make_mod("Own build")
        custom = other / "Directory.Build.targets"
        custom.write_text("<Project/>")
        for source in pins.BUILD_FILES.values():
            new_pin = self.advance(source)
        self.assertIn("build file differs", self.pins("status"))
        self.assertIn("3 build file(s)", self.pins("update", "--all", "--dry-run"))
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)
        for name, source in pins.BUILD_FILES.items():
            self.assertNotEqual(
                (self.mod / name).read_bytes(), (self.common / source).read_bytes()
            )
        self.assertIn("3 build file(s)", self.pins("update", "--all"))
        for name, source in pins.BUILD_FILES.items():
            self.assertEqual(
                (self.mod / name).read_bytes(), (self.common / source).read_bytes()
            )
        self.assertNotIn("build file differs", self.pins("status"))
        self.assertFalse((other / pins.BUILD).exists())
        self.assertEqual(custom.read_text(), "<Project/>")
        for root in self.mod, other:
            self.assertEqual((root / release.LOCK).read_bytes(), new_pin)

    def test_a_changed_or_linked_build_file_stops_the_whole_pin_update(self):
        self.install_build()
        other = self.make_mod("Another mod")
        build = self.mod / pins.BUILD
        original = build.read_bytes()
        self.advance(pins.BUILD)
        local = self.mod / "Directory.Build.targets"
        local.write_text("<Project/>")
        self.assertIn("Local changes", self.pins("update", "--all", expected=2))
        git(self.mod, "commit", "-qm", "Customize CodeQL", "--", local.name)
        self.assertIn("custom build file", self.pins("update", "--all", expected=2))
        local.unlink()
        local.symlink_to(self.common / "Tests/CodeQL.targets")
        self.assertIn("regular file", self.pins("update", "--all", expected=2))
        self.assertTrue(local.is_symlink())
        self.assertEqual(build.read_bytes(), original)
        for root in self.mod, other:
            self.assertEqual((root / release.LOCK).read_bytes(), self.pin)

    def install_deploy(self):
        path = self.mod / pins.DEPLOY
        path.parent.mkdir()
        path.write_bytes((self.common / pins.DEPLOY).read_bytes())
        git(self.mod, "add", pins.DEPLOY)
        git(self.mod, "commit", "-qm", "Enable offline deployment")
        return path

    def test_pin_update_refreshes_only_existing_deploy_targets(self):
        target = self.install_deploy()
        old = target.read_bytes()
        other = self.make_mod("Shared command only")
        new_pin = self.advance(pins.DEPLOY)
        self.assertIn("deploy target differs", self.pins("status"))
        self.assertIn("1 deploy target", self.pins("update", "--all", "--dry-run"))
        self.assertEqual(target.read_bytes(), old)
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)
        self.assertIn("1 deploy target", self.pins("update", "--all"))
        self.assertEqual(target.read_bytes(), (self.common / pins.DEPLOY).read_bytes())
        self.assertNotEqual(target.read_bytes(), old)
        self.assertFalse((other / pins.DEPLOY).exists())
        for root in (self.mod, other):
            self.assertEqual((root / release.LOCK).read_bytes(), new_pin)
        self.assertNotIn("deploy target differs", self.pins("status"))

    def test_an_edited_custom_or_linked_target_blocks_all_updates(self):
        target = self.install_deploy()
        other = self.make_mod("Second")
        self.advance(pins.DEPLOY)
        target.write_text("local")
        self.assertIn("Local changes", self.pins("update", "--all", expected=2))
        git(self.mod, "commit", "-qm", "Custom target", "--", pins.DEPLOY)
        self.assertIn("custom deploy target", self.pins("update", "--all", expected=2))
        self.assertEqual(target.read_text(), "local")
        target.unlink()
        self.assertIn("Local changes", self.pins("update", "--all", expected=2))
        target.symlink_to(self.common / pins.DEPLOY)
        self.assertIn("regular file", self.pins("update", "--all", expected=2))
        self.assertTrue(target.is_symlink())
        for root in (self.mod, other):
            self.assertEqual((root / release.LOCK).read_bytes(), self.pin)

    def test_bulk_update_skips_linked_mod_directories(self):
        outside = self.root.parent / "other mod"
        self.make_mod("Linked").rename(outside)
        (self.root / "Linked").symlink_to(outside, target_is_directory=True)
        new = self.advance()
        output = self.pins("update", "--all")
        self.assertIn("Updated 1 pin(s)", output)
        self.assertNotIn("Linked", output)
        self.assertEqual((self.mod / release.LOCK).read_bytes(), new)
        self.assertEqual((outside / release.LOCK).read_bytes(), self.pin)

    def test_refresh_after_pin_only_updates(self):
        launcher = self.mod / "Tests/run.py"
        initial = launcher.read_bytes()
        for _ in range(2):
            self.advance("Tests/Release/bootstrap.py")
            self.pins("update", "--all")
            git(self.mod, "add", release.LOCK)
            git(self.mod, "commit", "-qm", "Update only the pin")
        self.assertIn("launcher differs", self.pins("status"))
        self.assertIn(
            "0 pin(s), 0 workflow(s) and 1 launcher",
            self.pins("update", "--all", "--bootstrap", "--dry-run"),
        )
        self.assertEqual(launcher.read_bytes(), initial)
        self.pins("update", "--all", "--bootstrap")
        self.assertEqual(
            launcher.read_bytes(),
            (self.common / "Tests/Release/bootstrap.py").read_bytes(),
        )
        self.assertNotIn("launcher differs", self.pins("status"))
        self.assertIn(
            "Updated 0 pin(s), 0 workflow(s) and 0 launcher(s)",
            self.pins("update", "--all", "--bootstrap"),
        )

    def pins(self, *args, expected=0):
        return self.cli("pins", *args, root=self.common, expected=expected)

    def test_status_compares_committed_changes_without_touching_files(self):
        self.assertIn("Current", self.pins("status"))
        self.advance()
        self.assertIn("Documentation only", self.pins("status"))
        self.advance("Tests/test_only.py")
        self.assertIn("Tool checksums unchanged", self.pins("status"))
        self.advance("Tests/InGame/runner.py")
        self.assertIn("Tools changed", self.pins("status"))
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)
        self.assertFalse(self.cache.exists())

    def test_status_points_out_a_change_to_the_shared_workflow(self):
        (self.common / pins.WORKFLOW).parent.mkdir(parents=True)
        self.advance(pins.WORKFLOW)
        self.assertIn("Shared workflow changed", self.pins("status"))

    def add_workflow(self, root, text, name="xml.yml"):
        path = root / ".github/workflows" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def test_adopting_the_template_sets_the_workflow_to_the_pinned_commit(self):
        template = (TESTS / "CI/xml.yml").read_text()
        other = self.make_mod("New", pinned=False)
        workflow = self.add_workflow(other, template)
        output = self.pins("update", "--repo", other, "--bootstrap")
        self.assertIn("Updated 1 pin(s), 1 workflow(s) and 1 launcher(s)", output)
        self.assertEqual(
            workflow.read_text(), template.replace("0" * 40, self.revision)
        )
        self.assertNotIn("another commit", self.pins("status", "--repo", other))
        self.assertTrue((TESTS.parent / pins.WORKFLOW).is_file())

    def test_update_changes_only_the_commit_in_a_workflow(self):
        call = f"{pins.REPOSITORY}/{pins.WORKFLOW}"
        text = (
            f"# uses: {call}@main\n"
            "jobs:\n"
            f"  mod:\n    uses: {call}@{self.revision} # shared\n"
            f'  again:\n    uses: "{call}@{self.revision}"\n'
            f"  other:\n    uses: someone/else/{pins.WORKFLOW}@{self.revision}\n"
        )
        first = self.add_workflow(self.mod, text)
        second = self.add_workflow(self.mod, text.replace("\n", "\r\n"), "more.yaml")
        unrelated = self.add_workflow(self.mod, "name: Mine\n", "mine.yml")
        git(self.mod, "add", ".github")
        git(self.mod, "commit", "-qm", "Call the shared workflow")
        text += "# A local edit\n"
        first.write_bytes(text.encode())
        self.advance()
        new = git(self.common, "rev-parse", "HEAD")

        self.assertIn(
            "Would update 1 pin(s), 2 workflow(s)",
            self.pins("update", "--all", "--dry-run"),
        )
        self.assertEqual(first.read_bytes().decode(), text)
        self.assertIn("Updated 1 pin(s), 2 workflow(s)", self.pins("update", "--all"))
        expected = text.replace(f"{call}@{self.revision}", f"{call}@{new}")
        self.assertEqual(first.read_bytes().decode(), expected)
        self.assertEqual(
            second.read_bytes().decode(),
            expected.removesuffix("# A local edit\n").replace("\n", "\r\n"),
        )
        self.assertEqual(unrelated.read_text(), "name: Mine\n")
        self.assertEqual(git(self.mod, "diff", "--cached", "--name-only"), "")
        self.assertIn("Updated 0 pin(s), 0 workflow(s)", self.pins("update", "--all"))

    def test_a_workflow_left_behind_is_reported_and_repaired(self):
        call = f"jobs:\n  mod:\n    uses: {pins.REPOSITORY}/{pins.WORKFLOW}@"
        workflow = self.add_workflow(self.mod, call + "f" * 40)
        self.assertIn(
            "Current, xml.yml names another commit", self.pins("status", "--all")
        )
        self.assertIn("Updated 0 pin(s), 1 workflow(s)", self.pins("update", "--all"))
        self.assertEqual(workflow.read_text(), call + self.revision)
        self.assertNotIn("another commit", self.pins("status"))

    def test_an_unusable_workflow_stops_a_bulk_update(self):
        second = self.make_mod("Second")
        call = f"jobs:\n  mod:\n    uses: {pins.REPOSITORY}/{pins.WORKFLOW}@"
        self.advance()
        workflow = self.add_workflow(second, call + "main")
        for ref in ("main", self.revision[:12], ""):
            workflow.write_text(call + ref)
            self.assertIn(
                "Expected a full common commit",
                self.pins("update", "--all", expected=2),
            )
            self.assertEqual(workflow.read_text(), call + ref)
        outside = self.root / "outside.yml"
        outside.write_text(call + self.revision)
        workflow.unlink()
        workflow.symlink_to(outside)
        self.assertIn(
            f"Expected a regular file at {workflow}",
            self.pins("update", "--all", expected=2),
        )
        self.assertEqual(outside.read_text(), call + self.revision)
        for root in (self.mod, second):
            self.assertEqual((root / release.LOCK).read_bytes(), self.pin)

    def test_shared_workflow_stops_when_the_mod_pins_another_commit(self):
        # Run the workflow's own step. It checks out common at its own commit.
        source = (TESTS.parent / pins.WORKFLOW).read_text()
        self.assertIn("ref: ${{ job.workflow_sha }}\n", source)
        step = re.search(
            r"name: Verify the shared tools\n.*?run: \|-\n(.*?)\n {8}\w",
            source,
            re.DOTALL,
        )
        assert step
        self.mod.rename(self.root / "mod")
        lock = self.root / "mod" / release.LOCK

        def verify():
            return subprocess.run(
                ["bash", "-c", textwrap.dedent(step[1])],
                cwd=self.root,
                env=dict(os.environ, RUNNER_TEMP=str(self.root)),
                capture_output=True,
                text=True,
                check=False,
            )

        result = verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lock.write_bytes(self.pin.replace(self.revision.encode(), b"f" * 40))
        result = verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("< # commit " + "f" * 40, result.stdout)
        self.assertIn("> # commit " + self.revision, result.stdout)
        self.assertIn("::error::", result.stdout)
        lock.unlink()
        self.assertEqual(verify().returncode, 1)

    def test_updates_selected_mod_then_all_without_staging_or_touching_other_edits(
        self,
    ):
        second = self.make_mod("Second")
        other = self.make_mod("Unpinned", pinned=False)
        new = self.advance()
        (self.mod / "notes").write_text("keep")
        git(self.mod, "add", "notes")
        before = git(self.mod, "write-tree")
        self.assertIn("requires", self.pins("update", expected=2))
        self.assertIn("Would update 2", self.pins("update", "--all", "--dry-run"))
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)
        self.assertIn("Updated 1", self.pins("update", "--repo", self.mod.name))
        self.assertEqual((self.mod / release.LOCK).read_bytes(), new)
        self.assertEqual((second / release.LOCK).read_bytes(), self.pin)
        self.assertIn("Updated 1", self.pins("update", "--all"))
        self.assertEqual((second / release.LOCK).read_bytes(), new)
        self.assertFalse((other / release.LOCK).exists())
        self.assertEqual(before, git(self.mod, "write-tree"))
        self.assertEqual((self.mod / "notes").read_text(), "keep")
        self.assertIn("Updated 0", self.pins("update", "--all"))

    def test_explicit_adoption_installs_the_canonical_launcher(self):
        other = self.make_mod("New", pinned=False)
        self.assertIn("Missing pin", self.pins("status", "--repo", other))
        self.cli("--repo", other, "pins", "update", "--bootstrap", root=self.common)
        self.assertEqual((other / release.LOCK).read_bytes(), self.pin)
        self.assertEqual(
            (other / "Tests/run.py").read_bytes(), Path(bootstrap.__file__).read_bytes()
        )
        self.assertIn("0 problem(s)", self.cli("xml", root=other))

    def test_bootstrap_refreshes_an_official_copy_and_preserves_custom_code(self):
        new = self.advance("Tests/Release/bootstrap.py")
        self.pins("update", "--all", "--bootstrap")
        self.assertEqual((self.mod / release.LOCK).read_bytes(), new)
        self.assertEqual(
            (self.mod / "Tests/run.py").read_bytes(),
            (self.common / "Tests/Release/bootstrap.py").read_bytes(),
        )
        other = self.make_mod("Custom")
        (other / "Tests/run.py").write_text("print('custom')\n")
        git(other, "commit", "-qam", "My own launcher")
        self.assertIn(
            "custom launcher",
            self.pins("update", "--repo", other, "--bootstrap", expected=2),
        )
        self.assertEqual((other / release.LOCK).read_bytes(), self.pin)

    def test_bulk_errors_leave_every_pin_intact(self):
        second = self.make_mod("Second")
        path = second / release.LOCK
        self.advance()
        for broken, reason in (
            (b"invalid", "Invalid commit header"),
            (self.pin + b"extra", "differs"),
            (
                self.pin.replace(self.revision.encode(), b"f" * 40),
                "Unknown common revision",
            ),
        ):
            path.write_bytes(broken)
            self.assertIn(reason, self.pins("update", "--all", expected=2))
            self.assertEqual(path.read_bytes(), broken)
            self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)
        path.unlink()
        self.assertIn("Local changes", self.pins("update", "--all", expected=2))
        path.symlink_to(self.mod / release.LOCK)
        self.assertIn("regular file", self.pins("update", "--all", expected=2))
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)

    def test_bulk_update_rejects_linked_launcher_before_changing_any_mod(self):
        second = self.make_mod("Second")
        launcher = second / "Tests/run.py"
        target = self.root / "original.py"
        launcher.rename(target)
        original = target.read_bytes()
        launcher.symlink_to(target)
        git(second, "commit", "-am", "Link the launcher")
        self.advance("Tests/Release/bootstrap.py")

        output = self.pins("update", "--all", "--bootstrap", expected=2)
        self.assertIn(f"Expected a regular file at {launcher}", output)
        for root in (self.mod, second):
            self.assertEqual(git(root, "status", "--porcelain"), "")
            self.assertEqual((root / release.LOCK).read_bytes(), self.pin)
        self.assertEqual(launcher.readlink(), target)
        self.assertEqual(target.read_bytes(), original)

    def test_committed_tool_symlink_is_not_a_pinnable_file(self):
        name = "Tests/Release/link.py"
        (self.common / name).symlink_to("release.py")
        git(self.common, "add", name)
        git(self.common, "commit", "-m", "Link a tool")
        output = self.pins("update", "--all", expected=2)
        self.assertIn("Invalid shared tool", output)
        self.assertIn("Release/link.py", output)
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)

    def test_clean_checkout_with_different_file_bytes_cannot_be_pinned(self):
        # A Git checkout filter can change the fingerprint without a dirty diff.
        name = "Tests/endings.py"
        (self.common / ".gitattributes").write_text(f"{name} text eol=crlf\n")
        tool = self.common / name
        tool.write_bytes(b"# original\n")
        git(self.common, "add", ".gitattributes", name)
        git(self.common, "commit", "-m", "Convert line endings on checkout")
        tool.unlink()
        git(self.common, "checkout", "HEAD", "--", name)
        self.assertEqual(tool.read_bytes(), b"# original\r\n")
        self.assertEqual(git(self.common, "status", "--porcelain"), "")
        self.assertIn(
            "checkout differs from its committed tools",
            self.pins("update", "--all", expected=2),
        )
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)

    def test_uncommitted_tools_cannot_be_pinned(self):
        self.advance()
        (self.common / "Tests/extra.py").touch()
        self.assertIn("Tests/ has local changes", self.pins("status"))
        self.assertIn("uncommitted", self.pins("update", "--all", expected=2))
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)

    def test_invalid_selections_do_not_widen_an_update(self):
        self.advance()
        self.assertIn(
            "choose either",
            self.cli(
                "--repo",
                self.mod,
                "pins",
                "update",
                "--all",
                root=self.common,
                expected=2,
            ),
        )
        self.assertIn(
            "Expected a mod", self.pins("update", "--repo", self.root, expected=2)
        )
        self.assertIn(
            "apply to pins update", self.pins("status", "--bootstrap", expected=2)
        )
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)

    def test_bulk_update_stays_within_adjacent_checkouts(self):
        self.advance()
        (self.root / "nested").mkdir()
        nested = self.mod.rename(self.root / "nested" / self.mod.name)
        self.assertIn(
            "No adjacent mod checkouts", self.pins("update", "--all", expected=2)
        )
        self.assertEqual((nested / release.LOCK).read_bytes(), self.pin)

    def test_bulk_refresh_preserves_a_local_launcher_edit(self):
        self.advance("Tests/Release/bootstrap.py")
        second = self.make_mod("Second")
        tool = second / "Tests/run.py"
        tool.write_text("# Keep my changes")
        out = self.pins("update", "--all", "--bootstrap", expected=2)
        self.assertIn("Local changes", out)
        self.assertEqual(tool.read_text(), "# Keep my changes")
        self.assertEqual((self.mod / release.LOCK).read_bytes(), self.pin)
        self.assertEqual(
            (self.mod / "Tests/run.py").read_bytes(),
            Path(bootstrap.__file__).read_bytes(),
        )


if __name__ == "__main__":
    unittest.main()
