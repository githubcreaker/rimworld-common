"""Exercise a mod's release group with real builds and a fake game. No real logs, saves or Mods are touched."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import release
import workshop
from plan import DLCS, Run, require
from release import Failure, say


def main(args):
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--group", help="release group (default first)")
    selection.add_argument(
        "--all", action="store_true", help="test every release group"
    )
    options = parser.parse_args(args)
    proj = workshop.project(Path.cwd())
    group = options.group or proj.tests.groups[0].name
    groups = [g.name for g in proj.tests.groups] if options.all else [group]
    run = Run(proj, [])
    require(
        (run.place.managed / "Assembly-CSharp.dll").is_file(),
        "Set RIMWORLD_DIR to the real game for build references",
    )
    with tempfile.TemporaryDirectory(prefix="rimworld-smoke-") as folder:
        root = Path(folder).resolve()
        repo = release.snapshot(proj.root, root / "mod").dir
        # Exercise migration on a disposable snapshot, including the runner called in the inner clone made by `qualify`.
        if proj.profile_path.parent != run.assets:
            shutil.copytree(
                run.inputs,
                repo / "Tests/InGame",
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        runner = 'runner = ["{python}", "-I", "{common}/run.py", "game"]'
        text = re.sub(
            r"^runner\s*=\s*\[[^\]]*\]", runner, proj.text, flags=re.MULTILINE
        )
        require(
            release.load_config(text).tests.runner
            == ("{python}", "-I", "{common}/run.py", "game"),
            "Couldn't set the test runner in the snapshot",
        )
        (repo / release.SETTINGS).write_text(text)
        # A smoke test exercises the current tools, including uncommitted changes.
        # The disposable snapshot is always ineligible for publication.
        (repo / release.LOCK).unlink(missing_ok=True)
        install = root / "RimWorld"
        app = install / "RimWorld.app"
        managed = app / "Contents/MacOS"
        managed.mkdir(parents=True)
        for dll in run.place.managed.glob("*.dll"):
            (managed / dll.name).symlink_to(dll)
        shutil.copy2(Path(__file__).with_name("fake_game.py"), managed / "RimWorld")
        for name in ("Core", *DLCS):
            (app / "Data" / name).mkdir(parents=True)
        (app / "Version.txt").write_text(f"{release.RIMWORLD_VERSION}.9999 rev1\n")
        old = app / "Mods" / proj.config.package
        (old / "About").mkdir(parents=True)
        shutil.copy2(repo / proj.config.folder / "About/About.xml", old / "About")
        (old / "notes").write_text("original")
        logs = root / "logs"
        logs.mkdir()
        (logs / "Player.log").write_text("original log")
        env = dict(
            os.environ,
            RIMWORLD_DIR=str(install),
            LOG_DIR=str(logs),
            HARMONY_DIR=str(run.harmony),
            FAKE_TAG=run.tag,
            FAKE_DLL=proj.config.build.dll,
            FAKE_PACKAGE=proj.config.package_id,
            FAKE_FIELD=run.profile["dll_field"],
            FAKE_FORMAT=run.profile.get("log_format", "checks"),
            FAKE_ERRORS=json.dumps(run.hooks.get("FAKE_ERRORS", {})),
            FAKE_ERROR_RULES=json.dumps(run.hooks.get("FAKE_ERROR_RULES", [])),
        )
        out = root / "candidate"
        code = subprocess.call(
            [
                sys.executable,
                "-I",
                str(release.COMMON / "run.py"),
                "release",
                "qualify",
                "--worktree",
                *([] if options.all else ["--only", group]),
                "--out",
                str(out),
                "--workshop",
                str(run.place.workshop),
            ],
            cwd=repo,
            env=env,
        )
        lock = ".srl-ingame-tests.lock"
        require(
            (old / "notes").read_text() == "original"
            and set((app / "Mods").iterdir()) == {old, old.parent / lock},
            "Mods was not restored",
        )
        require(
            (logs / "Player.log").read_text() == "original log"
            and set(logs.iterdir()) == {logs / "Player.log", logs / lock},
            "Logs were not restored",
        )
        if not (out / release.REPORT).is_file():
            raise Failure("Missing qualification report")
        report = json.loads((out / release.REPORT).read_text())
        for name in groups:
            log = out / "tests" / name / "run.txt"
            if log.is_file():
                text = log.read_text()
                require(
                    ("PASS smoke" in text or "TEST smoke PASS: ok" in text)
                    and "Summary" in text,
                    f"Missing check details in {log}",
                )
            else:
                raise Failure(f"Missing archived group output at {log}")
        require(
            code == 1
            and report["snapshot"]
            and not report["eligible"]
            and not report["problems"]
            and all(
                report.get("tests", {}).get(g, {}).get("exit") == 0 for g in groups
            ),
            "Fake-game qualification failed",
        )
        say(
            f"PASSED {len(groups)} group(s) with a stand-in for RimWorld. No in-game behavior was tested."
        )
        return 0
