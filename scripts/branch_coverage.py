# /// script
# requires-python = ">=3.14"
# dependencies = ["coverage==7.18.0"]
# ///
"""Measure the shared unit suite and report branch and line coverage separately."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# `uv` installs this dependency only in the script's isolated environment.
from coverage import CoverageData  # ty: ignore[import-not-found]

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "coverage-report"


def source_path(name):
    # Directory aliases handle common checkouts, but a mod also renames
    # bootstrap.py to run.py. Attribute that copy to the launcher.
    if Path(name).match("bootstrap fixtures/*/Tests/run.py"):
        return str(ROOT / "Tests/Release/bootstrap.py")
    return name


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
            if args == ["combine"]:
                combined = CoverageData(basename=env["COVERAGE_FILE"])
                combined.read()
                env["COVERAGE_FILE"] = str(Path(temp) / "report")
                mapped = CoverageData(basename=env["COVERAGE_FILE"])
                mapped.update(combined, map_path=source_path)
                mapped.write()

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
