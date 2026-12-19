# /// script
# requires-python = ">=3.11"
# dependencies = ["coverage==7.18.0"]
# ///
"""Measure the shared unit suite and report branch and line coverage separately."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "coverage-report"


def row(name, stats):
    branches = stats["num_branches"]
    percent = stats["percent_branches_covered_display"] + "%" if branches else "—"
    return (
        f"| {name} | {stats['covered_branches']}/{branches} | {percent} | "
        f"{stats['missing_branches']} | {stats['percent_statements_covered_display']}% |"
    )


def main():
    REPORT.mkdir(exist_ok=True)
    data = REPORT / "coverage.json"
    # Keep subprocess data separate from previous or interrupted runs.
    with tempfile.TemporaryDirectory() as temp:
        env = dict(os.environ, COVERAGE_FILE=str(Path(temp) / ".coverage"))
        for args in (
            ["run", "-m", "unittest", "discover", "-s", "Tests"],
            ["combine"],
            ["json", "-o", str(data)],
            ["html", "-d", str(REPORT)],
        ):
            subprocess.run(
                [sys.executable, "-m", "coverage", *args], cwd=ROOT, env=env, check=True
            )

    results = json.loads(data.read_text(encoding="utf-8"))
    lines = [
        "## Python unit test coverage",
        "",
        "Open `index.html` in the branch-coverage artifact to see missed branches.",
        "",
        "| File | Branches hit | Branch coverage | Missed branches | Line coverage |",
        "| --- | ---: | ---: | ---: | ---: |",
        row("**Total**", results["totals"]),
    ]
    for name, details in sorted(results["files"].items()):
        lines.append(row(f"`{name}`", details["summary"]))
    summary = "\n".join(lines) + "\n"
    (REPORT / "summary.md").write_text(summary, encoding="utf-8")
    print(summary, end="")


if __name__ == "__main__":
    main()
