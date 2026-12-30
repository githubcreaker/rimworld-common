"""Exercise the mod's input files without a build, network access or a game launch."""

import argparse
import re
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pins
import release
import workshop
import xmlcheck
from plan import Run, require


def shared_runner(tests):
    """Check the release command before validating or rehearsing a shared game profile."""
    tool = release.COMMON / "run.py"
    command = release.runner_command(
        tests, tests.groups[0], [], "package", "inventory", "work"
    )
    require(
        tests.runner == ("{python}", "-I", "{common}/run.py", "game")
        and tool.is_file()
        and command[:4] == [sys.executable, "-I", str(tool), "game"],
        'Expected tests.runner = ["{python}", "-I", "{common}/run.py", "game"] '
        f"with the dispatcher at {tool}",
    )


def release_images(proj):
    """Check the artwork and review steps for the images this mod ships."""
    config = proj.config
    for image in (xmlcheck.MOD_ICON, xmlcheck.PREVIEW):
        shipped = proj.root / config.folder / image
        if image not in config.files:
            require(not shipped.exists(), f"{image} is missing from mod.files")
            continue
        if original := config.copies.get(image):
            require(
                shipped.read_bytes() == (proj.root / original).read_bytes(),
                f"{config.folder}/{image} isn't the same as {original}",
            )
        require(
            any(image in step for step in config.manual_checks),
            f"release.manual_checks should mention {image}",
        )


def tested_mods(proj):
    """Check the recorded versions once the first run has written them."""
    rows = workshop.read_rows(proj.tested_path, workshop.MOD_HEADER)
    if rows is None:
        return
    require(
        rows
        and rows[0][0] == workshop.GAME_ID
        and sorted(rows, key=workshop.order_key) == rows,
        f"{proj.tested_name} should start with the game and be sorted by package ID and source",
    )
    require(
        rows[0][1] == workshop.GAME_SOURCE,
        f"{proj.tested_name} should list {workshop.GAME_ID} from {workshop.GAME_SOURCE}",
    )
    for row in rows:
        require(
            row[1] and re.fullmatch("[a-f0-9]{64}", row[5]),
            f"Missing source or invalid digest for {row[0]}",
        )
    for mod in proj.configured_mods():
        source = f"workshop {mod.workshop_id}"
        require(
            workshop.tested_row(rows, mod.package_id, source),
            f"{proj.tested_name} has no record for {mod.package_id} from {source}",
        )


def main(argv):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    proj = workshop.project(Path.cwd())
    config, tests = proj.config, proj.tests
    shared_runner(tests)
    run = Run(proj, ["--plan"])
    for path in [
        *(f"{config.folder}/{file}" for file in config.files),
        *config.copies.values(),
        config.build.project,
    ]:
        require((proj.root / path).is_file(), f"Missing file {path}")
    pins.check_deploy(proj.root, proj.root / config.build.project)
    release_images(proj)
    tested_mods(proj)
    problems = release.skip_problems(config)
    require(not problems, "\n".join(problems))
    for group in tests.groups:
        run.check_logs(
            [run.launch(c, n) for c in group.configs for n in tests.scenarios]
        )
        for name in group.configs:
            for scenario, sc in run.scenarios.items():
                missing = set(sc.needs) - set(tests.configs[name])
                require(
                    not missing,
                    f"{group.name} {name} cannot run {scenario}, missing DLCs {sorted(missing)}",
                )
    # Exercise both edits on a disposable group. Removing a real group's
    # only mod could delete the last group and invalidate good settings.
    probe = "example-probe"
    while probe in {g.name for g in tests.groups}:
        probe += "-1"
    items = proj.group_items()
    item = next(str(i) for i in range(1, len(items) + 2) if str(i) not in items)
    text, edited = workshop.add_to_settings(
        proj,
        probe,
        (next(iter(tests.configs)),),
        [release.Mod(item, "probe.example", "Probe")],
    )
    # The extra group lets us also exercise every real removal in memory,
    # even in a project whose only group would otherwise disappear.
    temporary = replace(proj, text=text, config=edited)
    for group in tests.groups:
        for mod in group.mods:
            _, changed, _, _ = workshop.remove_from_settings(
                temporary, mod.workshop_id, group.name
            )
            require(
                not any(
                    m.workshop_id == mod.workshop_id
                    for g in changed.tests.groups
                    if g.name == group.name
                    for m in g.mods
                ),
                f"Could not remove {mod.name} from {group.name}",
            )
    restored, _, _, removed = workshop.remove_from_settings(temporary, item, probe)
    require(
        removed == [probe] and tomllib.loads(restored) == tomllib.loads(proj.text),
        "Editing a temporary group would change other settings",
    )
    run.call("validate", run)
    launches = sum(len(group.configs) * len(tests.scenarios) for group in tests.groups)
    if run.batches:
        count = sum(1 for group in tests.groups for _ in run.release_plan(group))
        release.say(
            f"Release plan: {launches} results in {count} processes (saved {launches - count})"
        )
        launches = count
    release.say(f"{config.package} uses {proj.profile_path}")
    release.say(
        f"PASSED {len(tests.scenarios)} scenarios, {len(tests.groups)} release groups, {launches} launches"
    )
    return 0
