"""Build, stage and run a series of game launches, then record their results."""

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import batch
import logs
import release
import session
import workshop
from plan import DLCS, Run, input_file, require
from release import say


def write_xml(path, root):
    ET.indent(root)
    path.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))


def configure(run, launch, snapshots):
    config = run.savedata / "Config"
    config.mkdir(exist_ok=True)
    if run.settings:
        run.settings.unlink(missing_ok=True)
        if launch.scenario.settings:
            shutil.copy2(input_file(run.inputs, launch.scenario.settings), run.settings)
        elif launch.scenario.parent in snapshots:
            run.settings.write_bytes(snapshots[launch.scenario.parent])
    # Explicit command-line inputs override both a fixture and inherited settings.
    for path in run.args.mod_config:
        shutil.copy2(path, config)
    prefs = ET.Element("PrefsData")
    for key, value in {
        "volumeMaster": 0,
        "screenWidth": run.screen[0],
        "screenHeight": run.screen[1],
        "uiScale": 1,
        "ignoreSystemScaling": True,
        "adaptiveTrainingEnabled": False,
        "fullscreen": False,
        "runInBackground": True,
        "pauseOnLoad": False,
        "automaticPauseMode": "Never",
        "pauseOnError": False,
        "openLogOnWarnings": False,
        "devMode": True,
        "langFolderName": launch.scenario.language,
        "disableQuickStartCryptoSickness": True,
    }.items():
        ET.SubElement(prefs, key).text = str(value)
    write_xml(config / "Prefs.xml", prefs)
    mods = ET.Element("ModsConfigData")
    ET.SubElement(mods, "version").text = release.RIMWORLD_VERSION
    active = ET.SubElement(mods, "activeMods")
    for pid in logs.active(launch):
        ET.SubElement(active, "li").text = pid
    known = ET.SubElement(mods, "knownExpansions")
    for dlc in DLCS:
        ET.SubElement(known, "li").text = f"ludeon.rimworld.{dlc.lower()}"
    write_xml(config / "ModsConfig.xml", mods)


def player_log(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def wait_game(process, timeout, measure):
    """Reap measured games directly, including those stopped by the watchdog."""
    if process.returncode is not None:
        return True
    if not measure:
        try:
            process.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False
    # A wrapper like /usr/bin/time would also receive the group's termination
    # signal. wait4 gives the child's own peak resident size even on SIGKILL.
    deadline = time.monotonic() + timeout
    while True:
        with workshop.shielded():
            pid, status, usage = os.wait4(process.pid, os.WNOHANG)
            if pid:
                process.returncode = os.waitstatus_to_exitcode(status)
                rss = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
                measure.write(f"\n{rss}  maximum resident set size\n".encode())
                return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(remaining, 0.05))


def stop(process, measure):
    if not wait_game(process, 0, measure):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if not wait_game(process, 5, measure):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # Exited between the wait and the signal. Still reap it.
            require(wait_game(process, 5, measure), "RimWorld did not stop")


def use_mod_flag(run, launch):
    # -mod= automatically loads every installed expansion, even newly installed DLC.
    if (
        not run.profile.get("use_mod_flag")
        or run.args.without_dlc
        or launch.config not in ("all", "default")
    ):
        return False
    installed = {
        path.name
        for path in (run.place.app / "Data").iterdir()
        if path.is_dir() and path.name != "Core" and not path.name.startswith(".")
    }
    return installed == set(launch.dlcs)


def play(run, launch, following=None):
    """Stop only this launch's process group. Keep the evidence from before a forced shutdown."""
    run_id = f"{launch.config}-{launch.name}-{os.getpid()}-{secrets.token_hex(5)}"
    harness = launch.scenario.harness or launch.name
    flag = run.tag.lower()
    env = dict(os.environ, WAYLITH_FATAL_ERROR_DIALOG="0")
    env.pop("WAYLITH_BACKEND", None)
    command = [
        run.place.managed / "RimWorld",
        *launch.args,
        "-NoCrashDialog",
        f"-savedatafolder={run.savedata}",
        f"-{flag}={harness}",
        f"-{flag}run={run_id}",
    ]
    pair = batch.Batch(run, launch, following, run_id) if following else None
    if pair:
        command.append(f"-{flag}next={batch.harness(following)}")
    if run.args.headless and not launch.scenario.draw:
        command.append("-Headless")
    elif not run.args.window:
        env["WAYLITH_BACKEND"] = "offscreen"
    if use_mod_flag(run, launch):
        command.append("-mod=" + ",".join(launch.mods))
    log = run.logs / "Player.log"
    log.unlink(missing_ok=True)
    started = time.monotonic()
    reason = ""
    reached = False
    result_at = None
    text = ""
    with (pair.stdout if pair else launch.stdout).open("wb") as out:
        process = None
        measure = out if launch.measure else None
        try:
            with workshop.shielded():
                process = subprocess.Popen(
                    command,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
            while not wait_game(process, 0.25, measure):
                elapsed = time.monotonic() - started
                if result_at is None:
                    text = player_log(log)
                    if pair:
                        reason = pair.watch(text, elapsed)
                        if reason:
                            break
                        continue
                    if f"[{run.tag}] RESULT " in text and (
                        reached or f"{flag}run={run_id}" in text
                    ):
                        result_at = elapsed
                if result_at is not None and elapsed - result_at >= run.exit_grace:
                    reason = (
                        f"the game did not exit within {run.exit_grace} s after RESULT"
                    )
                    break
                if elapsed >= int(run.timeout):
                    reason = f"the game was stopped after {run.timeout}s"
                    break
                if result_at is None and not reached:
                    reached = bool(logs.start_line(text, run.tag, harness, run_id))
                    if not reached and f"{flag}run={run_id}" in text:
                        loaded = logs.game_mods(text)
                        missing = [
                            pid for pid in logs.active(launch) if pid not in loaded
                        ]
                        if loaded and missing:
                            reason = f"stopped early, as the game loaded {', '.join(loaded)}, without {', '.join(missing)}"
                            break
                    if not reached and elapsed >= int(run.start_timeout):
                        reason = f"stopped early, as the harness didn't start within {run.start_timeout} s"
                        break
        finally:
            with workshop.shielded():
                if process is not None:
                    stop(process, measure)
                if pair:
                    pair.save(log)
    text = player_log(log)
    if not pair:
        launch.log.write_text(text, encoding="utf-8")
    for line in text.splitlines():
        message = line.partition(f"[{run.tag}] ")[2]
        if message.startswith(
            (
                "PASS ",
                "FAIL ",
                "SKIP ",
                "TEST ",
                "RESULT ",
                "NOTE coverage",
                "coverage:",
            )
        ):
            say("  " + message)
    if pair:
        return pair.inspect(
            text, reason, process.returncode, time.monotonic() - started
        )
    result = logs.inspect(run, launch, text, run_id)
    if reason:
        result.problems.append(reason)
    elif process.returncode:
        result.problems.append(f"the game exited with status {process.returncode}")
    return result


def entries(run):
    selected = list(run.extras.items()) + run.required
    if run.args.check_mods and not run.extras and not run.args.scenarios:
        for group in run.proj.tests.groups:
            selected.extend(
                (m.package_id, run.place.workshop / m.workshop_id) for m in group.mods
            )
        if not run.proj.group_items():
            for row in (
                workshop.read_rows(run.proj.tested_path, workshop.MOD_HEADER) or ()
            ):
                if row[1].startswith("workshop "):
                    item = row[1].split(" ", 1)[1]
                    require(
                        release.is_workshop_id(item), f"Invalid Workshop ID {item!r}"
                    )
                    selected.append((row[0], run.place.workshop / item))
    return sorted(set(selected), key=lambda e: (e[0].lower(), str(e[1])))


def write_list(path, listed, changed):
    with path.open("w", encoding="utf-8") as f:
        print(workshop.LIST_HEADER, file=f)
        for row, status in listed:
            if row[0].lower() in changed:
                status = f"{workshop.CHANGED_IN_RUN}: {status}"
            print(*row, status, sep="\t", file=f)


def package_ok(run):
    return (
        run.inventory is None
        or release.folder_inventory(run.mods_dir / run.folder) == run.inventory
    )


def run_launches(run, table):
    summary = []
    try:
        return launch_sequence(run, table, summary)
    finally:
        say("\nSummary")
        for line in summary:
            say("  " + line)
        shots = {
            phase.out / name
            for phase in run.launches
            for name in run.screenshots.get(phase.name, [])
            if not run.args.headless
        }
        for out in dict.fromkeys(launch.out for launch in run.launches):
            for shot in sorted(out.glob("*.png")):
                if not run.screenshots or shot in shots:
                    say(f"Screenshot: {shot}")
        say(f"Logs: {run.results}")


def launch_sequence(run, table, summary):
    failed = ran = started = False
    config = None
    previous = {}
    snapshots = {}

    def outcome(name, status, reason="", result=None):
        fields = [
            config,
            name,
            status,
            result.checks if result else "",
            result.early if result else "",
            ",".join(result.mods) if result else "",
            ";".join(result.skips) if result else "",
            reason,
        ]
        print(
            *(str(x).translate(str.maketrans("\t\r\n", "   ")) for x in fields),
            sep="\t",
            file=table,
            flush=True,
        )
        seconds = result.seconds if result else None
        if result and len(phases) == 1:
            seconds = time.monotonic() - began
        duration = f" in {seconds:.2f} s" if seconds is not None else ""
        line = f"{status} {config}: {name}{duration}" + (
            f" ({reason})" if reason else ""
        )
        say(line)
        summary.append(line)
        previous[name] = status

    for phases, _ in run.processes():
        launch = phases[0]
        if launch.config != config:
            config = launch.config
            snapshots.clear()
            previous.clear()
            session.reset_owned(run.savedata, run.tag)
            absent = [
                d for d in launch.dlcs if not (run.place.app / "Data" / d).is_dir()
            ]
            if absent:
                failed = True
                outcome("*", "NOT RUN", "not installed: " + ", ".join(absent))
        if "*" in previous:
            continue
        name = launch.name
        parent = launch.scenario.parent
        if launch.scenario.need_pass and previous.get(parent) != "PASSED":
            status = "SKIPPED" if previous.get(parent) == "SKIPPED" else "FAILED"
            outcome(name, status, f"needs {parent} to pass")
            failed |= status == "FAILED"
            continue
        missing = [d for d in launch.scenario.needs if d not in launch.dlcs]
        missing.extend(
            pid
            for folder, (pid, _) in run.remote.items()
            if pid.lower() in {m.lower() for m in launch.mods}
            and not (run.mods_dir / folder).is_dir()
        )
        if missing:
            for phase in phases:
                outcome(phase.name, "SKIPPED", "needs " + ", ".join(missing))
            failed |= bool(run.args.package)
            continue
        if not package_ok(run):
            outcome(name, "FAILED", "package copy changed before launch")
            return 1
        launch.out.mkdir(exist_ok=True)
        configure(run, launch, snapshots)
        for phase in phases:
            run.call("before", run, phase)
            say(f"Running {config} {phase.name}")
        began = time.monotonic()
        results = [play(run, launch)] if len(phases) == 1 else play(run, *phases)
        for phase, result in zip(phases, results, strict=True):
            name = phase.name
            parent = phase.scenario.parent
            run.call("after", run, phase)
            if run.settings and run.settings.is_file():
                snapshots[name] = run.settings.read_bytes()
            if result.early:
                say(
                    f"Engine logged {result.early} early error(s). These block release qualification."
                )
            if result.problems and previous.get(parent) == "FAILED":
                result.problems.append(f"it builds on {parent}, which failed")
            if result.problems:
                outcome(name, "FAILED", "; ".join(result.problems), result)
                failed = True
            elif result.skip:
                outcome(name, "SKIPPED", result.skip, result)
                failed |= bool(run.args.package)
            else:
                outcome(name, "PASSED", result=result)
                ran = True
            started |= result.started
        require(
            started,
            f"The harness didn't start in the first launch. See {launch.log}"
            + (" (" + "; ".join(result.problems) + ")" if result.problems else ""),
        )
    if not package_ok(run):
        say("The package copy changed after the last launch")
        failed = True
    run.call("finish", run)
    return int(failed or not ran)


def execute(run):
    if run.args.plan_json:
        groups = [
            {
                "config": phases[0].config,
                "scenarios": [p.name for p in phases],
                "reason": why or "declared pair",
            }
            for phases, why in run.processes()
        ]
        say(
            json.dumps(
                {
                    "scenarios": len(run.launches),
                    "processes": len(groups),
                    "plan": groups,
                }
            )
        )
        return 0
    if run.args.plan:
        groups = list(run.processes())
        for number, (phases, why) in enumerate(groups, 1):
            suffix = ""
            if run.args.batch or run.args.release_group:
                suffix = f" | Process {number}/{len(groups)} ({why or 'declared pair'})"
            for launch in phases:
                say(
                    f"{launch.config} {launch.name} -> {launch.scenario.harness or launch.name} | DLCs: {', '.join(launch.dlcs) or 'none'} | {', '.join(launch.mods)}{suffix}"
                )
        return 0
    listed, exists = workshop.list_entries(run.proj, entries(run), run.place)
    if run.args.check_mods:
        return workshop.show_status(run.proj, run.place, listed, exists)
    differ = workshop.show_list(run.proj, listed, exists)
    run.digests = {line[0].lower(): line[5] for line, _ in listed}
    run.changed = set()
    for m in run.proj.tests.base_mods:
        require(
            run.items[m.package_id.lower()][1].is_dir(),
            f"Missing required base mod {m.name}",
        )
    with session.locked(run):
        session.build(run)
        session.prepare_results(run)
        say(f"Logs: {run.results}")
        with session.staged(run):
            write_list(run.results / "mods.tsv", listed, run.changed)
            with (run.results / "outcomes.tsv").open("w", encoding="utf-8") as table:
                print(release.OUTCOMES_HEADER, file=table, flush=True)
                status = run_launches(run, table)
        game, _ = workshop.game_line(run.place)
        if any(game[i] != listed[0][0][i] for i in (2, 4, 5)):
            run.changed.add(workshop.GAME_ID)
        if run.args.package:
            # A scenario can supply dependencies outside the release group's
            # explicit extras. Check their sources too, after restoring Mods.
            for pid, folder in entries(run):
                current = workshop.folder_sum(folder) if folder.is_dir() else ""
                if current != run.digests.get(pid.lower()):
                    run.changed.add(pid.lower())
        if run.changed:
            write_list(run.results / "mods.tsv", listed, run.changed)
        if differ:
            say(f"WARNING: versions differ from last tested: {', '.join(differ)}")
        if run.changed:
            say(f"WARNING: changed during the run: {', '.join(sorted(run.changed))}")
            if run.args.package:
                return 1
        if run.args.record_mods and not status:
            return workshop.record_results(run.proj, run.results)
        return status


def main(argv):
    def stop_run(signum, _frame):
        raise workshop.Stopped(signum)

    old = {sig: signal.signal(sig, stop_run) for sig in workshop.STOPPING}
    try:
        return execute(Run(workshop.project(Path.cwd()), argv))
    except KeyboardInterrupt as e:
        return 128 + (e.args[0] if isinstance(e, workshop.Stopped) else signal.SIGINT)
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
