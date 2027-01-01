"""Build, stage and run a series of game launches, then record their results."""

import contextlib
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
import bootstrap
import logs
import release
import saves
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
        # macOS refuses to signal a group whose processes have all exited.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGTERM)
        if not wait_game(process, 5, measure):
            # It may exit between the wait and the signal. Still reap it.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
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
        if run.settings:
            command.append(f"-{flag}settingsfile={run.settings}")
    if run.args.headless and not launch.scenario.draw:
        command.append("-Headless")
    elif not run.args.window:
        env["WAYLITH_BACKEND"] = "offscreen"
    if use_mod_flag(run, launch):
        command.append("-mod=" + ",".join(launch.mods))
    log = run.logs / "Player.log"
    log.unlink(missing_ok=True)
    before = saves.snapshot(run.savedata)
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
                scenarios = [launch.name]
                run.starts.append({"config": launch.config, "scenarios": scenarios})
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
                try:
                    if process is not None:
                        stop(process, measure)
                finally:
                    # Keep the log of an interrupted scenario too.
                    text = player_log(log)
                    if pair:
                        pair.save(log)
                        parts = batch.split(text, pair.boundary)
                        for phase, part in zip(pair.phases, parts, strict=True):
                            saves.preserve(run, phase, part, before)
                    elif process is not None:
                        launch.log.write_text(text, encoding="utf-8")
                        saves.preserve(run, launch, text, before)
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
        results = pair.inspect(
            text, reason, process.returncode, time.monotonic() - started
        )
        if results[1] and results[1].started:
            scenarios.append(pair.phases[1].name)
        return results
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


def absent_dlcs(run, launch):
    return [d for d in launch.dlcs if not (run.place.app / "Data" / d).is_dir()]


def saved_files(run):
    """The files a launch starts with: each one's contents, or a link's target."""
    return {
        path: os.readlink(path) if path.is_symlink() else path.read_bytes()
        for path in run.savedata.rglob("*")
        if path.is_symlink() or path.is_file()
    }


def restore_files(run, files):
    now = saved_files(run)
    for path in now:
        if now[path] != files.get(path):
            path.unlink()  # never write through a link
    for path, data in files.items():
        if now.get(path) != data:
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(data, str):
                path.symlink_to(data)
            else:
                path.write_bytes(data)


def prepare_pair(run, phases):
    """Run both `before` hooks, each from the files configure() left, as in separate processes.

    Return what they changed if the two can't share a process, or "".
    """
    options = [(list(p.args), p.measure) for p in phases]
    start = saved_files(run)
    files = []
    for phase in phases:
        restore_files(run, start)
        run.call("before", run, phase)
        files.append(saved_files(run))
    restore_files(run, files[0])
    changed = ""
    if options != [(p.args, p.measure) for p in phases]:
        # Only the first scenario's options reach a shared process.
        changed = "launch options"
    elif files[0] != files[1]:
        changed = "save data"
    # The hook runs again if the second gets a process of its own.
    phases[1].args, phases[1].measure = options[1]
    return changed


def package_ok(run):
    return (
        run.inventory is None
        or release.folder_inventory(run.mods_dir / run.folder) == run.inventory
    )


def run_launches(run, table):
    summary = []
    run.starts.clear()
    try:
        return launch_sequence(run, table, summary)
    finally:
        if run.starts:
            (run.results / "processes.json").write_text(
                json.dumps(run.starts, indent=2) + "\n", encoding="utf-8"
            )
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

    def outcome(name, status, reason="", result=None, seconds=None):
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
        if seconds is None and result:
            seconds = result.seconds
        duration = f" in {seconds:.2f} s" if seconds is not None else ""
        line = f"{status} {config}: {name}{duration}" + (
            f" ({reason})" if reason else ""
        )
        say(line)
        summary.append(line)
        previous[name] = status

    def over_limit(phases):
        if run.args.limit is None or len(run.starts) < run.args.limit:
            return False
        for phase in phases:
            outcome(
                phase.name,
                "NOT RUN",
                f"game start limit reached (--limit {run.args.limit})",
            )
        return True

    for phases, _ in run.processes():
        launch = phases[0]
        if launch.config != config:
            config = launch.config
            snapshots.clear()
            previous.clear()
            session.reset_owned(run.savedata, run.tag)
            absent = absent_dlcs(run, launch)
            if absent:
                failed = True
                outcome("*", "NOT RUN", "not installed: " + ", ".join(absent))
        if "*" in previous:
            continue
        name = launch.name
        parent = launch.scenario.parent
        if launch.scenario.need_pass and previous.get(parent) == "NOT RUN":
            outcome(name, "NOT RUN", f"needs {parent}, which did not run")
            failed = True
            continue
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
        if over_limit(phases):
            failed = True
            continue
        if not package_ok(run):
            outcome(name, "FAILED", "package copy changed before launch")
            return 1
        launch.out.mkdir(exist_ok=True)
        configure(run, launch, snapshots)
        todo = [phases]
        fallback = False
        if len(phases) == 1:
            run.call("before", run, launch)
        elif "before" in run.hooks and (changed := prepare_pair(run, phases)):
            say(
                f"A hook changed the {changed} of {launch.name} or {phases[1].name}, so each runs in a separate process"
            )
            todo = [phases[:1], phases[1:]]
        while todo:
            together = todo.pop(0)
            if together[0] is not launch:
                if over_limit(together):
                    failed = True
                    continue
                if not package_ok(run):
                    outcome(
                        together[0].name, "FAILED", "package copy changed before launch"
                    )
                    return 1
                configure(run, together[0], snapshots)
                run.call("before", run, together[0])
                if fallback:
                    how = "failed"
                    if previous[launch.name] == "SKIPPED":
                        how = "was skipped"
                    say(
                        f"Running {together[0].name} in a separate process, as {launch.name} {how}"
                    )
            for phase in together:
                say(f"Running {config} {phase.name}")
            began = time.monotonic()
            if len(together) == 1:
                results = [play(run, together[0])]
            else:
                results = play(run, *together)
            seconds = time.monotonic() - began if len(together) == 1 else None
            for phase, result in zip(together, results, strict=True):
                name = phase.name
                parent = phase.scenario.parent
                if result is None:
                    fallback = True
                    todo.append([phase])
                    continue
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
                    outcome(name, "FAILED", "; ".join(result.problems), result, seconds)
                    failed = True
                elif result.skip:
                    outcome(name, "SKIPPED", result.skip, result, seconds)
                    failed |= bool(run.args.package)
                else:
                    outcome(name, "PASSED", result=result, seconds=seconds)
                    ran = True
                started |= result.started
            first = results[0]
            # A missing harness on the very first launch is a setup failure.
            # Keep the fail-fast policy, but account for the queued partner.
            if not started:
                for pending in todo:
                    for phase in pending:
                        outcome(
                            phase.name,
                            "NOT RUN",
                            "the harness didn't start in the first launch",
                        )
            require(
                started,
                f"The harness didn't start in the first launch. See {together[0].log}"
                + (" (" + "; ".join(first.problems) + ")" if first.problems else ""),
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
                "missing_dlcs": absent_dlcs(run, phases[0]),
            }
            for phases, why in run.processes()
        ]
        say(
            json.dumps(
                {
                    "scenarios": len(run.launches),
                    "processes": len(groups),
                    "runnable_processes": sum(not g["missing_dlcs"] for g in groups),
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
    if run.args.limit is not None:
        # A configuration whose expansions aren't installed never starts.
        planned = sum(
            1 for phases, _ in run.processes() if not absent_dlcs(run, phases[0])
        )
        require(
            planned <= run.args.limit,
            f"Plan needs {planned} game starts, exceeding --limit {run.args.limit}",
        )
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
        raise bootstrap.Stopped(signum)

    old = {sig: signal.signal(sig, stop_run) for sig in bootstrap.heeded()}
    try:
        return execute(Run(workshop.project(Path.cwd()), argv))
    except KeyboardInterrupt as e:
        return bootstrap.stop_code(e)
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
