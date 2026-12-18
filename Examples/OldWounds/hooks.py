"""Old Wounds' screenshot, coverage and battle benchmark conventions."""

import os
import re
import subprocess
from pathlib import Path

from plan import Scenario, require


def options(parser):
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--preview", type=Path)
    modes.add_argument("--shots", type=Path)
    modes.add_argument("--perf", type=int, metavar="N")
    parser.add_argument("--mouse", metavar="X,Y")
    parser.add_argument("--grouped", action="store_true")


def prepare(run):
    a = run.args
    if a.mouse or a.grouped:
        require(
            a.preview and (not a.mouse or re.fullmatch(r"\d+,\d+", a.mouse)),
            "Use --mouse X,Y and --grouped with --preview",
        )
    if run.extras:
        run.scenarios["remove"].mods.insert(0, "brrainz.harmony")
    if not a.preview and a.perf is None:
        return
    require(
        not a.without_dlc,
        "Use --config instead of --without-dlc with --preview or --perf",
    )
    require(
        not (a.record_mods or a.package or a.scenarios or len(a.config) > 1),
        "Use one configuration and no tests, package or recording with --preview or --perf",
    )
    run.selected = a.config or ["core"]
    if a.preview:
        require(not a.headless, "The preview needs graphics")
        run.screen = (1920, 1200)
        run.scenarios = {"preview": run.scenarios["main"]}
        return
    require(
        not a.window and 1 <= a.perf <= 99, "Use --perf 1 through 99 without --window"
    )
    a.headless = True
    run.timeout = os.environ.get("OW_TEST_TIMEOUT") or 900
    args = []
    for key in ("COLONISTS", "RAIDERS", "TICKS"):
        if value := os.environ.get("OW_PERF_" + key):
            require(re.fullmatch("[1-9][0-9]*", value), f"Invalid OW_PERF_{key}")
            args.append(f"-owperf{key.lower()}={value}")
    names = ["perf-setup"]
    for kind in ("", "load-"):
        for i in range(1, a.perf + 1):
            for mode in ("on", "off") if i % 2 else ("off", "on"):
                names.append(f"perf-{kind}{mode}-{i}")
    names.extend(["perf-probe", "perf-load-probe"])
    run.scenarios = {}
    for name in names:
        setup = name == "perf-setup"
        mods = ["brrainz.harmony", "$extras"]
        if not setup and "-off-" not in name:
            mods.append("$mod")
        run.scenarios[name] = Scenario(
            [*mods, "owtest.plain"],
            quick=setup,
            args=args,
            parent="" if setup else "perf-setup",
        )


def matching_saves(run, config):
    matches = {}
    for mode in ("on", "off"):
        for i in range(1, run.args.perf + 1):
            label = f"perf-{mode}-{i}"
            log = run.results / f"{config}-{label}.log"
            try:
                text = log.read_text(errors="replace")
            except FileNotFoundError:
                continue
            battles = re.findall(r"\[OWTEST\] PERF .* battle=(\S+)", text)
            if battles:
                matches.setdefault(battles[-1], {}).setdefault(
                    mode, "OWPerf_After_" + label
                )
    return next((pair for pair in matches.values() if len(pair) == 2), {})


def before(run, launch):
    a = run.args
    if a.perf:
        launch.measure = True
        if launch.name.startswith("perf-load-"):
            pair = matching_saves(run, launch.config)
            if pair:
                launch.args.append(
                    "-owperfsave=" + pair["off" if "-off-" in launch.name else "on"]
                )
    if launch.name in ("main", "preview") and (a.preview or a.shots):
        folder = (a.preview or a.shots).resolve() / launch.config
        require("=" not in str(folder), "The game can't use '=' in the screenshot path")
        folder.mkdir(parents=True, exist_ok=True)
        launch.args.append(f"-owtestshots={folder}")
        if a.mouse:
            launch.args.append("-owpreviewmouse=" + a.mouse)
        if a.grouped:
            launch.args.append("-owpreviewgrouped")


def after(run, launch):
    if launch.name == "main":
        coverage = run.savedata / "owtest-coverage.tsv"
        result = run.results / f"{launch.config}-coverage.tsv"
        result.unlink(missing_ok=True)
        if coverage.is_file():
            coverage.replace(result)
            print(f"Coverage report: {result}", flush=True)
    if launch.name in ("main", "preview") and (run.args.preview or run.args.shots):
        folder = (run.args.preview or run.args.shots).resolve() / launch.config
        print(f"Screenshot folder: {folder}", flush=True)
        for path in sorted(folder.glob("*.png")):
            print(f"Screenshot: {path}", flush=True)


def finish(run):
    if run.args.perf:
        status = subprocess.call(
            ["bash", run.inputs / "report.sh", run.results, run.selected[0], *run.names]
        )
        require(not status, "Benchmark reporting failed")


def validate(run):
    """Every SKIP a release can produce needs a rule. Headless-only checks never skip in a release."""
    logged = set()
    for path in run.assets.rglob("*.cs"):
        if {"bin", "obj"}.intersection(path.relative_to(run.assets).parts):
            continue
        logged.update(re.findall(r'"SKIP ([^:"]+):', path.read_text(encoding="utf-8")))
    listed = set(run.proj.tests.expansion_skips) | set(run.proj.tests.mod_skips)
    different = (logged - {"the settings page"}) ^ listed
    require(
        not different,
        f"Mismatch between harness skips and tests.skips: {sorted(different)}",
    )
