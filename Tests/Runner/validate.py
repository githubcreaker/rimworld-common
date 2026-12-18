"""Exercise the mod's input files without a build, network access or a game launch."""

import argparse
import re
import tomllib
from pathlib import Path

import release
import workshop
from plan import Run, require


def main(argv):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    proj = workshop.project(Path.cwd())
    config, tests = proj.config, proj.tests
    run = Run(proj, ["--plan"])
    for path in [
        *(f"{config.folder}/{file}" for file in config.files),
        *config.copies.values(),
        config.build.project,
    ]:
        require((proj.root / path).is_file(), f"Missing file {path}")
    rows = workshop.read_rows(proj.tested_path, workshop.MOD_HEADER)
    if rows is not None:
        require(
            rows
            and rows[0][0] == workshop.GAME_ID
            and sorted(rows, key=workshop.order_key) == rows,
            f"{proj.tested_name} should start with the game and be sorted by package ID and source",
        )
        for row in rows:
            require(
                row[1] and re.fullmatch("[a-f0-9]{64}", row[5]),
                f"Missing source or invalid digest for {row[0]}",
            )
    # Check the text editor on these actual settings, in memory. No Steam calls or writes.
    for group in tests.groups:
        for mod in group.mods:
            workshop.remove_from_settings(proj, mod.workshop_id, group.name)
        for name in group.configs:
            for scenario, sc in run.scenarios.items():
                missing = set(sc.needs) - set(tests.configs[name])
                require(
                    not missing,
                    f"{group.name} {name} cannot run {scenario}, missing DLCs {sorted(missing)}",
                )
    if "example-probe" not in {g.name for g in tests.groups}:
        text, _ = workshop.add_to_settings(
            proj,
            "example-probe",
            (next(iter(tests.configs)),),
            [release.Mod("1", "probe.example", "Probe")],
        )
        require(
            tomllib.loads(text)["tests"]["groups"][:-1]
            == tomllib.loads(proj.text)["tests"]["groups"],
            "Adding a group would change another group",
        )
    run.call("validate", run)
    launches = sum(len(group.configs) * len(tests.scenarios) for group in tests.groups)
    release.say(f"{config.package} uses {proj.profile_path}")
    release.say(
        f"PASSED {len(tests.scenarios)} scenarios, {len(tests.groups)} release groups, {launches} launches"
    )
    return 0
