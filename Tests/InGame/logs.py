"""Read evidence from one launch, including the run ID, actual mods, DLL and errors."""

import re
from dataclasses import dataclass
from pathlib import Path

import workshop

RECORD = re.compile(r"^\d{4}-\d\d-\d\d [0-9:.]+ +([A-Z]+) \[([^\]]+)\] ?", re.MULTILINE)
LOADING = re.compile(r"Loading game from file (.+) with mods:")
UNSAVED = re.compile(
    r"Object with load ID (\S+) is referenced .*but is not deep-saved\."
)
UNRESOLVED = re.compile(r"Could not resolve reference to object with loadID (\S+)")
NULL_RELATION = re.compile(r'Pawn .+ has relation ".+" with null pawn after loading\.')


def missing_references(text):
    """Yield (save name, object ID) hints from Verse, never from harness output or stack traces."""
    loaded = None
    for record in RECORD.finditer(text):
        if record[2] != "Verse":
            continue
        start = record.end()
        if record[1] == "INFO":
            if match := LOADING.match(text, start):
                loaded = match[1]
        elif record[1] in ("WARN", "ERROR"):
            if match := UNSAVED.match(text, start):
                yield None, match[1]
            elif match := UNRESOLVED.match(text, start):
                yield loaded, match[1]
            elif NULL_RELATION.match(text, start):
                yield loaded, None
            elif text.startswith(
                "Trying to save reference to a discarded thing ", start
            ):
                yield None, None


def game_mods(text):
    """Only use a completed list. A second list may be in progress when the watcher reads the log."""
    lists = re.findall(r" with mods:\r?\n((?:  - [^\n]*\n)+)(?!  - )(?=[^\n]*\n)", text)
    return (
        [
            line[4:].removesuffix(" (incompatible version)").lower()
            for line in lists[-1].splitlines()
        ]
        if lists
        else []
    )


def start_line(text, tag, harness, run_id):
    marker = f"[{tag}] start scenario={harness} run={run_id}"
    return next(
        (
            line
            for line in reversed(text.splitlines())
            if marker + " " in line or line.endswith(marker)
        ),
        "",
    )


def active(launch):
    return [
        workshop.GAME_ID,
        *(f"ludeon.rimworld.{d.lower()}" for d in launch.dlcs),
        *(p.lower() for p in launch.mods),
    ]


class ErrorRecords(list):
    """Keep the list interface for existing hooks. The first early entries precede startup."""

    early = 0


def errors(text, workshop_dir=None):
    markers = list(RECORD.finditer(text))
    command = re.search(
        r"^\d{4}-\d\d-\d\d [0-9:.]+ +INFO \[Verse\] Command line arguments:",
        text,
        re.MULTILINE,
    )
    records = ErrorRecords()
    for i, marker in enumerate(markers):
        if marker[1] not in ("ERROR", "FATAL", "CRITICAL"):
            continue
        end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
        lines = text[marker.end() : end].splitlines() or [""]
        if (
            workshop_dir
            and lines[0].startswith(
                "Tried loading mod with the same packageId multiple times: "
            )
            and len(lines) >= 3
            and all(line.startswith(str(workshop_dir) + "/") for line in lines[1:3])
        ):
            continue
        if command and marker.start() < command.start():
            records.early += 1
        records.append((marker.start(), lines))
    return records.early, records


@dataclass
class Result:
    started: bool
    checks: int
    early: int
    mods: list[str]
    skips: list[str]
    problems: list[str]
    skip: str = ""
    seconds: float | None = None


def outcome_problems(header, checks, skips):
    """Compare optional TEST totals with the records the release check will receive."""
    problems = []
    skipped = re.findall(r" skipped=(\S*)", header)
    if skipped and skipped != [str(skips)]:
        problems.append(f"RESULT skipped={','.join(skipped)} but read {skips} skips")
    # TestOutcomes can omit the skip total, report it separately, or include it in both totals.
    allowed = {str(checks)}
    if skipped:
        allowed.add(str(checks + skips))
    tests = re.findall(r" tests=(\S*)", header)
    if tests and (len(tests) != 1 or tests[0] not in allowed):
        problems.append(
            f"RESULT tests={','.join(tests)} but read {checks} passes and {skips} skips"
        )
    return problems


def inspect(run, launch, text, run_id, *, startup_mods=None, batch=False):
    harness = launch.scenario.harness or launch.name
    start = start_line(text, run.tag, harness, run_id)
    problems = []
    mod_match = re.search(r" mods=(\S+)", start)
    alternate = run.profile.get("log_format") == "test"
    loaded = (
        (game_mods(text) or startup_mods or [])
        if alternate
        else mod_match[1].lower().split(",")
        if mod_match
        else []
    )
    wanted = active(launch)
    if not start:
        problems.append(
            "the harness didn't start"
            if f"{run.tag.lower()}run={run_id}" in text
            else "the log isn't from this launch"
        )
    elif sorted(loaded) != sorted(wanted):
        problems.append(f"active mods {','.join(loaded)}, expected {','.join(wanted)}")
    elif run.profile.get("check_mod_order", True) and [
        m for m in loaded if not m.startswith("ludeon.")
    ] != [m.lower() for m in launch.mods]:
        problems.append(f"unexpected mod load order: {','.join(loaded)}")
    prefix = f"[{run.tag}] "
    if start:
        metadata, _, dll = start.partition(" " + run.profile["dll_field"] + "=")
        result_at = text.find(prefix + "RESULT ")
        if (
            text.count(prefix + "start ") != 1
            or metadata.count(" run=") != 1
            or (result_at >= 0 and text.index(prefix + "start ") >= result_at)
        ):
            problems.append(f"duplicate or out-of-order start for {harness}")
        expected = run.mods_dir / run.folder / run.proj.config.build.dll
        if run.proj.config.package_id.lower() in wanted:
            valid = (
                Path(dll).is_absolute() and Path(dll).resolve() == expected.resolve()
            )
        else:
            valid = dll == "none"
            expected = "none"
        if not valid:
            problems.append(
                f"{run.proj.config.folder} was loaded from {dll or 'unknown'}, expected {expected}"
            )
    tag = re.escape(prefix)
    results = re.findall(tag + r"RESULT ([^\r\n]*)", text)
    result = results[-1] if results else ""
    header, _, reason = result.partition(" : ")
    ids = re.findall(r" run=(\S*)", header)
    if results and (batch or ids) and ids != [run_id]:
        problems.append(f"missing or wrong result ID for {harness}")
    skip = ""
    if not results:
        problems.append("no RESULT line")
    elif len(results) != 1:
        problems.append(f"ambiguous RESULT for {harness} ({len(results)} lines)")
    elif result.startswith("FAIL "):
        # Early aborts can precede scenario initialization and omit scenario=.
        problems.append("RESULT " + result)
    elif re.findall(r" scenario=(\S*)", header) != [harness]:
        problems.append(f"wrong RESULT for {harness}: {result}")
    elif alternate and result.startswith("SKIP "):
        skip = reason or "skipped by harness"
    elif not result.startswith("PASS "):
        problems.append("RESULT " + result)
    if start and run.profile.get("check_language"):
        wanted_language = launch.scenario.switch_language or launch.scenario.language
        ran = re.findall(
            tag + rf"LANGUAGE active=([^\r\n]*) run={re.escape(run_id)}\r?$",
            text,
            re.MULTILINE,
        )
        if ran and ran[-1] != wanted_language and not skip:
            problems.append(f"the game ran in {ran[-1]}, not {wanted_language}")
        elif not ran and result.startswith("PASS "):
            problems.append(f"no LANGUAGE line to show it ran in {wanted_language}")
    if alternate:
        checks = 0
        skips = []
        for line in re.findall(tag + r"TEST\b([^\r\n]*)", text):
            test = re.match(r" (\S.*?) (PASS|FAIL|SKIP):(?: |$)", line)
            if not test:
                # It may be a failure, so it can't be left out of the verdict.
                problems.append(f"unreadable check: TEST{line}")
            elif test[2] == "FAIL":
                problems.append(f"failed check: {test[1]}")
            elif test[2] == "SKIP":
                skips.append(test[1])
            else:
                checks += 1
        if result.startswith("PASS "):
            problems.extend(outcome_problems(header, checks, len(skips)))
    else:
        count = re.search(r" checks=([0-9]+)\b", header)
        checks = int(count[1]) if count else 0
        skips = re.findall(tag + r"SKIP ([^:\r\n]+):", text)
        if result.startswith("PASS "):
            # The checks format has individual FAIL lines.
            problems += [
                f"failed check: {name}"
                for name in re.findall(tag + r"FAIL ([^\r\n]+)", text)
            ]
    if result.startswith("PASS "):
        # A summary must not overrule its own totals, which are optional.
        problems += [
            f"RESULT PASS with {field}={value}"
            for field, value in re.findall(r" (failed|errors)=(\S+)", header)
            if value != "0"
        ]
    if result.startswith("PASS ") and not checks:
        problems.append("no checks ran")
    early, records = errors(
        text,
        run.place.workshop if run.profile.get("ignore_workshop_duplicates") else None,
    )
    custom = run.call("errors", launch, text, records)
    if custom is not None:
        problems.extend(custom)
    elif len(records) > early:
        problems.append(f"{len(records) - early} error record(s) in the log")
    return Result(bool(start), checks, early, loaded, skips, problems, skip)
