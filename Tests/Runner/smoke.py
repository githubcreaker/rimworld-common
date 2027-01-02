"""Rehearse release groups with real builds and a stand-in for RimWorld.

Use the development rules for the changelog and tags. Leave the real
logs, saves and Mods folder alone. A rehearsal can never be published.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__":
    # The isolated child runs qualification with the stand-in's environment.
    here = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(here / sub) for sub in ("Release", "InGame", "Runner")]

import bootstrap
import release
import validate
import workshop
from plan import DLCS, Run, require
from release import Failure, say


def causes(out, report):
    """Qualification's problems. For a group whose tests the runner couldn't run, its last FAILED line says why, so that
    replaces what is missing because of it."""
    found = report["problems"]
    for name, entry in (report.get("tests") or {}).items():
        log = out / "tests" / name / "run.txt"
        if entry.get("exit") == 2 and log.is_file():
            lines = log.read_text().splitlines()
            failed = [line for line in lines if line.startswith("FAILED: ")]
            if failed:
                why = f"{name}: {failed[-1].removeprefix('FAILED: ')}"
                found = [why, *(p for p in found if p not in entry["problems"])]
    return found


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
        validate.shared_runner(workshop.project(repo).tests)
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
            FAKE_LANGUAGES=json.dumps(
                {
                    f"{config}-{name}": scenario.switch_language
                    for config in run.configs
                    for name, scenario in run.scenarios.items()
                    if scenario.switch_language
                }
                | {  # The run ID of a second scenario is the first one's with .2 after it.
                    f"{config}-{first}.2": language
                    for config in run.configs
                    for first, (second, _) in run.batches.items()
                    if (language := run.scenarios[second].switch_language)
                }
            ),
        )
        out = root / "candidate"
        code = bootstrap.run_tool(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                str(proj.root),
                *([] if options.all else ["--only", group]),
                "--out",
                str(out),
                "--workshop",
                str(run.place.workshop),
            ],
            cwd=repo,
            env=env,
        )
        if code in bootstrap.STOP_CODES:
            return code
        locks = {folder / ".srl-ingame-tests.lock" for folder in (old.parent, logs)}
        require(
            (old / "notes").read_text() == "original"
            and set(old.parent.iterdir()) - locks == {old},
            "Mods was not restored",
        )
        require(
            (logs / "Player.log").read_text() == "original log"
            and set(logs.iterdir()) - locks == {logs / "Player.log"},
            "Logs were not restored",
        )
        if not (out / release.REPORT).is_file():
            raise Failure("Missing qualification report")
        report = json.loads((out / release.REPORT).read_text())
        # Give the first cause, not the evidence that is missing because of it.
        if report["problems"]:
            raise Failure(
                "Fake-game qualification failed: " + "\n  ".join(causes(out, report))
            )
        # The runner keeps its lock files, but a run that stops before the tests never makes them.
        for lock in sorted(locks):
            require(lock.is_file(), f"The runner left no lock file at {lock}")
        process_reports_ok = True
        for name in groups:
            log = out / "tests" / name / "run.txt"
            if log.is_file():
                text = log.read_text()
                require(
                    ("PASS smoke" in text or "TEST smoke PASS: ok" in text)
                    and "Summary" in text,
                    f"Missing check details in {log}",
                )
                group = next(g for g in proj.tests.groups if g.name == name)
                planned = list(run.release_plan(group))
                expected = [
                    (phases[0].config, [phase.name for phase in phases])
                    for phases, _ in planned
                    if len(phases) == 2
                ]
                actual = []
                for path in log.parent.glob("results/batch-*/process.json"):
                    index = json.loads(path.read_text())
                    require(index["group"] == name, f"Wrong group in {path}")
                    actual.append(
                        (index["config"], [p["scenario"] for p in index["phases"]])
                    )
                require(
                    sorted(actual) == sorted(expected),
                    f"Wrong scenario pairs for {name}: {actual}, expected {expected}",
                )
                entry = report.get("tests", {}).get(name, {})
                process_reports_ok &= (
                    entry.get("process_mode") == "batch"
                    and entry.get("processes") == len(planned)
                    and entry.get("shared")
                    == [{"config": cfg, "scenarios": names} for cfg, names in expected]
                )
                say(f"{name}: {entry.get('processes')} processes, {len(actual)} shared")
            else:
                raise Failure(f"Missing archived group output at {log}")
        require(
            code == 1
            and report["snapshot"]
            and not report["eligible"]
            and process_reports_ok
            and all(
                report.get("tests", {}).get(g, {}).get("exit") == 0 for g in groups
            ),
            "Fake-game qualification failed",
        )
        say(
            f"PASSED {len(groups)} group(s) with a stand-in for RimWorld. No in-game behavior was tested."
        )
        return 0


if __name__ == "__main__":
    # Keep this entry point separate from the strict `release qualify` CLI.
    if len(sys.argv) < 2 or not os.environ.get("FAKE_TAG"):
        sys.exit("Run Tests/run.py test-runner to set up the stand-in first.")
    sys.exit(
        release.main(
            ["qualify", "--worktree", *sys.argv[2:]], rehearsal_root=Path(sys.argv[1])
        )
    )
