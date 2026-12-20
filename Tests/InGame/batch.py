"""Evidence for two consecutive scenarios in one RimWorld process."""

import json
import re
import tempfile
from pathlib import Path

import logs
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


class Batch:
    def __init__(self, run, first, second, run_id):
        self.run = run
        self.phases = (first, second)
        self.ids = (run_id, run_id + ".2")
        self.folder = Path(tempfile.mkdtemp(prefix="batch-", dir=run.results))
        self.stdout = self.folder / "stdout.txt"
        self.boundary = f"[{run.tag}] NEXT scenario={harness(second)} run={self.ids[1]}"
        self.end = f"[{run.tag}] BATCH END run={self.ids[1]}"
        self.transition = None
        self.finished = None
        self.started = False
        self.first_settings = None

    def watch(self, text, elapsed):
        # The first RESULT is not a shutdown request. Allow a fresh start
        # deadline at the menu, and a full timeout for each scenario.
        if self.transition is None and self.boundary in text:
            self.transition = elapsed
            self.started = False
            if self.run.settings and self.run.settings.is_file():
                self.first_settings = self.run.settings.read_bytes()
        if self.finished is None and f"[{self.run.tag}] BATCH END " in text:
            self.finished = elapsed
        if self.finished is not None:
            if elapsed - self.finished >= self.run.exit_grace:
                return "the game did not exit after BATCH END"
            return ""
        index = int(self.transition is not None)
        phase = self.phases[index]
        age = elapsed - (self.transition or 0)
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

    def inspect(self, text, reason, code, elapsed):
        run = self.run
        parts = split(text, self.boundary)
        results = []
        info = []
        for i, (phase, run_id, part) in enumerate(
            zip(self.phases, self.ids, parts, strict=True)
        ):
            result = logs.inspect(
                run,
                phase,
                part,
                run_id,
                startup_mods=logs.game_mods(parts[0]) if i else None,
            )
            name = harness(phase)
            tag = f"[{run.tag}] "
            start = f"{tag}start scenario={name} run={run_id} "
            result_at = part.find(tag + "RESULT ")
            if (
                part.count(tag + "start ") != 1
                or logs.start_line(part, run.tag, name, run_id).count(" run=") != 1
                or start not in part
                or part.index(start) >= result_at
            ):
                result.problems.append(
                    f"missing, duplicate or out-of-order start for {name}"
                )
            line = part[result_at:].partition("\n")[0] if result_at >= 0 else ""
            if re.findall(r" run=(\S+)", line) != [run_id]:
                result.problems.append(f"missing or wrong result ID for {name}")
            if i and (
                text.count(tag + "NEXT ") != 1 or self.boundary + "\n" not in text
            ):
                result.problems.append("missing or invalid phase transition")
            if i and (
                text.count(tag + "BATCH END ") != 1
                or not any(line.endswith(self.end) for line in part.splitlines())
                or part.index(self.end) < result_at
            ):
                result.problems.append("missing or invalid BATCH END")
            if (i or result.problems) and (reason or code):
                result.problems.append(reason or f"the game exited with status {code}")
            if (
                i
                and self.first_settings is not None
                and self.run.settings
                and (
                    not self.run.settings.is_file()
                    or self.run.settings.read_bytes() != self.first_settings
                )
            ):
                result.problems.append("settings changed during the second phase")
            if i and not parts[1]:
                result.problems.append("second phase did not run")
            if self.transition is not None:
                result.seconds = elapsed - self.transition if i else self.transition
            info.append(
                {
                    "scenario": phase.name,
                    "run": run_id,
                    "seconds": result.seconds,
                    "checks": result.checks,
                    "skips": result.skips,
                    "log": str(phase.log.relative_to(run.results)),
                    "stdout": str(phase.stdout.relative_to(run.results)),
                    "problems": result.problems,
                }
            )
            results.append(result)
        index = {
            "config": self.phases[0].config,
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
        return results
