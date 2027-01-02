"""Compare MSBuild warnings from two isolated builds of the same mod."""

import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Warning:
    rule: str
    text: str
    key: tuple[str, ...]


def read(log, repo):
    """Keep the location for display. A line inserted above a warning shouldn't make it new."""
    sources = {}
    warnings = []
    for line in log.read_text(encoding="utf-8-sig").splitlines():
        # Strip MSBuild's worker/project prefix and the random snapshot path.
        text = re.sub(r"^\s*\d+(?::\d+)?>", "", line).replace(str(repo) + os.sep, "")
        match = re.search(r"\bwarning ([\w-]+):", text)
        if not match:
            continue
        # Project-level warnings have no source position.
        key = (text,)
        if location := re.fullmatch(r"(.+)\((\d+)(?:,\d+)*\):\s*(warning .+)", text):
            name, number, diagnostic = location.groups()
            if name not in sources:
                path = (repo / name).resolve()
                # A #line directive can name a file outside the build.
                sources[name] = (
                    path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                    if path.is_relative_to(repo) and path.is_file()
                    else []
                )
            lines = sources[name]
            index = int(number) - 1
            source = lines[index].strip() if 0 <= index < len(lines) else ""
            key = (name, diagnostic, source)
        warnings.append(Warning(match[1], text, key))
    return warnings


def changes(current, previous):
    """Match occurrences individually, including repeated diagnostics on identical lines."""
    remaining = Counter(warning.key for warning in previous)
    added = []
    for warning in current:
        if remaining[warning.key]:
            remaining[warning.key] -= 1
        else:
            added.append(warning)
    return added, remaining.total()


def summary(path, lines):
    if path:
        with Path(path).open("a", encoding="utf-8") as report:
            print("## C# warnings (informational)\n", *lines, "", sep="\n", file=report)


def report(current, previous, commit, path):
    counts = Counter(warning.rule for warning in current)
    for warning in current:
        print(warning.text)
    total = f"Informational C# analysis: {len(current)} warning(s)"
    print(total)
    for rule, count in counts.most_common():
        print(f"  {rule}: {count}")
    if previous is None:
        if path or commit:
            note = "No baseline available. Changes in warnings are unknown."
            print(note)
            summary(path, [total, "", note])
        return

    added, resolved = changes(current, previous)
    status = (
        f"{len(added)} new, {len(current) - len(added)} existing, {resolved} resolved "
        f"({len(current)} current, {len(previous)} at {commit[:12]})."
    )
    print(status)
    lines = [status]
    if added:
        print("New warnings:")
        for warning in added:
            print("  " + warning.text)
        # Indent as literal code, including Markdown in filenames and diagnostic messages.
        # Bound the job summary independently of the complete list in the log.
        lines.extend(["", "### New warnings", ""])
        for warning in added[:50]:
            text = warning.text
            lines.append("    " + (text if len(text) <= 600 else text[:597] + "..."))
        lines.extend(["", "See the analysis log for the complete diagnostics."])
    summary(path, lines)
