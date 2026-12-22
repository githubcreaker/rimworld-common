"""Evidence for two consecutive scenarios in one RimWorld process."""

import hashlib
import json
import re
import tempfile
from pathlib import Path

import logs
import session
from release import say


def harness(phase):
    return phase.scenario.harness or phase.name


def split(text, marker):
    """Leave startup with the first phase and the whole transition with the second."""
    pos = text.find(marker)
    if pos == -1:
        return text, ""
    cut = text.rfind("\n", 0, pos) + 1
    return text[:cut], text[cut:]


def settings_digest(path):
    """Match the harness snapshot, distinguishing an empty file from no file."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest().upper()
    except FileNotFoundError:
        return "absent"


class Batch:
    def __init__(self, run, first, second, run_id):
        self.run = run
        self.phases = (first, second)
        self.ids = (run_id, run_id + ".2")
        self.folder = Path(tempfile.mkdtemp(prefix="batch-", dir=run.results))
        session.marker_for(self.folder, run.tag).touch()
        self.stdout = self.folder / "stdout.txt"
        self.boundary = f"[{run.tag}] NEXT scenario={harness(second)} run={self.ids[1]}"
        self.end = f"[{run.tag}] BATCH END run={self.ids[1]}"
        self.transition = None
        self.finished = None
        self.started = False
        self.result_at = None
        # A separate process would start the second scenario from the settings
        # the runner wrote. The runner makes a pair after configure() and the
        # before hooks.
        self.initial_settings = settings_digest(run.settings) if run.settings else None

    def watch(self, text, elapsed):
        # The first RESULT is not a shutdown request, but NEXT must follow it
        # within the exit grace. Each scenario has its own start deadline and
        # a full timeout.
        tag = f"[{self.run.tag}] "
        if self.transition is None and self.boundary in text:
            self.transition = elapsed
            self.started = False
            self.result_at = None
        if self.finished is None and tag + "BATCH END " in text:
            self.finished = elapsed
        if self.finished is not None:
            if elapsed - self.finished >= self.run.exit_grace:
                return "the game did not exit after BATCH END"
            return ""
        index = int(self.transition is not None)
        phase = self.phases[index]
        age = elapsed - (self.transition or 0)
        # As a separate process must exit within the grace period after RESULT,
        # each scenario must hand over or end the batch within it.
        part = text[text.find(self.boundary) :] if index else text
        if (
            self.result_at is None
            and tag + "RESULT " in part
            and (
                index
                or self.started
                or f"{self.run.tag.lower()}run={self.ids[0]}" in text
            )
        ):
            self.result_at = elapsed
        if (
            self.result_at is not None
            and elapsed - self.result_at >= self.run.exit_grace
        ):
            if index:
                return (
                    f"the game did not exit within {self.run.exit_grace} s after RESULT"
                )
            return f"the game neither started {self.phases[1].name} nor exited within {self.run.exit_grace} s after RESULT"
        if not self.started:
            self.started = bool(
                logs.start_line(text, self.run.tag, harness(phase), self.ids[index])
            )
            if (
                not self.started
                and index == 0
                and f"{self.run.tag.lower()}run={self.ids[0]}" in text
            ):
                loaded = logs.game_mods(text)
                missing = [pid for pid in logs.active(phase) if pid not in loaded]
                if loaded and missing:
                    return f"stopped early, as the game loaded {', '.join(loaded)}, without {', '.join(missing)}"
            if not self.started and age >= int(self.run.start_timeout):
                return f"{phase.name} did not start within {self.run.start_timeout}s"
        if age >= int(self.run.timeout):
            return f"{phase.name} timed out after {self.run.timeout}s"
        return ""

    def save(self, log):
        """Keep the original streams even if interrupted between scenarios."""
        raw = self.folder / "Player.log"
        raw.write_bytes(log.read_bytes() if log.is_file() else b"")
        for source, field in ((raw, "log"), (self.stdout, "stdout")):
            data = source.read_bytes()
            pos = data.find(self.boundary.encode())
            cut = data.rfind(b"\n", 0, pos) + 1 if pos >= 0 else len(data)
            for phase, part in zip(self.phases, (data[:cut], data[cut:]), strict=True):
                getattr(phase, field).write_bytes(part)

    def check(self, i, part, text, startup_mods):
        """One scenario's own evidence, from its part of the log."""
        run = self.run
        phase, run_id = self.phases[i], self.ids[i]
        result = logs.inspect(run, phase, part, run_id, startup_mods=startup_mods)
        name = harness(phase)
        tag = f"[{run.tag}] "
        start = f"{tag}start scenario={name} run={run_id} "
        result_at = part.find(tag + "RESULT ")
        if (
            part.count(tag + "start ") != 1
            or logs.start_line(part, run.tag, name, run_id).count(" run=") != 1
            or start not in part
            or (result_at >= 0 and part.index(start) >= result_at)
        ):
            result.problems.append(
                f"missing, duplicate or out-of-order start for {name}"
            )
        if result_at >= 0:
            line = part[result_at:].partition("\n")[0]
            if re.findall(r" run=(\S+)", line) != [run_id]:
                result.problems.append(f"missing or wrong result ID for {name}")
        if i and (text.count(tag + "NEXT ") != 1 or self.boundary + "\n" not in text):
            result.problems.append("missing or invalid phase transition")
        if i and (
            text.count(tag + "BATCH END ") != 1
            or not any(line.endswith(self.end) for line in part.splitlines())
            or (result_at >= 0 and part.index(self.end) < result_at)
        ):
            result.problems.append("missing or invalid BATCH END")
        return result

    def inspect(self, text, reason, code, elapsed):
        """Return both results. None for the second means it needs a process of its own."""
        run = self.run
        first, second = self.phases
        parts = split(text, self.boundary)
        failure = reason or (f"the game exited with status {code}" if code else "")
        one = self.check(0, parts[0], text, None)
        two = None
        note = []
        if self.boundary in text:
            if failure and one.problems:
                one.problems.append(failure)
            two = self.check(1, parts[1], text, logs.game_mods(parts[0]))
            if failure:
                two.problems.append(failure)
            if self.initial_settings is not None:
                marker = f"[{run.tag}] SETTINGS "
                expected = f"{marker}run={self.ids[1]} sha256="
                handover = parts[1].partition(f"[{run.tag}] start ")[0]
                values = [
                    line.partition(expected)[2]
                    for line in handover.splitlines()
                    if expected in line
                ]
                if (
                    text.count(marker) != 1
                    or len(values) != 1
                    or not re.fullmatch(r"absent|[A-F0-9]{64}", values[0])
                ):
                    two.problems.append("missing or invalid settings snapshot at NEXT")
                elif values[0] != self.initial_settings:
                    two.problems.append(
                        f"{first.name} changed the settings that {second.name} starts with"
                    )
            if self.transition is not None:
                one.seconds = self.transition
                two.seconds = elapsed - self.transition
        else:
            # Anything that stopped the process happened during the first scenario.
            if failure:
                one.problems.append(failure)
            if one.problems or one.skip:
                how = "failed" if one.problems else "was skipped"
                note = [f"not run in this process, as {first.name} {how}"]
            else:
                two = logs.Result(
                    False,
                    0,
                    0,
                    [],
                    [],
                    [
                        f"the game ended the process after {first.name} without starting {second.name}"
                    ],
                )
        info = []
        for phase, run_id, result in zip(
            self.phases, self.ids, (one, two), strict=True
        ):
            info.append(
                {
                    "scenario": phase.name,
                    "run": run_id if result else None,
                    "seconds": result.seconds if result else None,
                    "checks": result.checks if result else 0,
                    "skips": result.skips if result else [],
                    "log": str(phase.log.relative_to(run.results)) if result else None,
                    "stdout": str(phase.stdout.relative_to(run.results))
                    if result
                    else None,
                    "problems": result.problems if result else note,
                }
            )
        index = {
            "config": first.config,
            "group": run.args.release_group,
            "phases": info,
            "exit": code,
            "seconds": elapsed,
            "transition_seconds_from_start": self.transition,
        }
        (self.folder / "process.json").write_text(
            json.dumps(index, indent=2) + "\n", encoding="utf-8"
        )
        say(f"Process evidence: {self.folder} ({elapsed:.2f} s)")
        return [one, two]
