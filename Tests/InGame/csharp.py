"""Build a diagnostic copy of the mod without touching its shipping DLL or deploying it."""

import argparse
import os
import sys
import tempfile
from pathlib import Path

import bootstrap
import release
import warning_report
import workshop

HERE = Path(__file__).resolve().parent
ANALYSIS = (
    "-p:EnableNETAnalyzers=true",
    "-p:RunAnalyzers=true",
    "-p:RunAnalyzersDuringBuild=true",
    "-p:AnalysisLevel=latest-recommended",
    "-p:Nullable=enable",
    "-p:CheckForOverflowUnderflow=true",
    "-p:TreatWarningsAsErrors=false",
    "-p:WarningsAsErrors=",
)
EXECUTABLE = (
    "-p:OutputType=Exe",
    "-p:StartupObject=RimWorldTests.PropertyProgram",
    "-p:UseAppHost=false",
    "-p:GenerateRuntimeConfigurationFiles=true",
    "-p:RollForward=Major",
)


def options(command, argv):
    place = workshop.places()
    harmony = Path(os.environ.get("HARMONY_DIR") or place.workshop / "2009463077")
    analysis = command == "analyze"
    parser = argparse.ArgumentParser(
        prog=f"Tests/run.py {command}",
        description="Report compiler and .NET analyzer warnings (informational)."
        if analysis
        else "Test C# properties against the mod's code without starting RimWorld.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--game", type=Path, default=place.managed, help="game DLL folder"
    )
    parser.add_argument(
        "--harmony",
        type=Path,
        default=harmony / release.HARMONY_DLL,
        help="0Harmony.dll",
    )
    if analysis:
        parser.add_argument(
            "--baseline", metavar="REV", help="compare with this local Git revision"
        )
        parser.add_argument(
            "--summary", type=Path, help="append a Markdown report to this file"
        )
    else:
        parser.add_argument("--property", help="run only this named property")
        parser.add_argument("--seed", type=int, help="unsigned 32-bit seed (default 1)")
        select = parser.add_mutually_exclusive_group()
        select.add_argument(
            "--cases", type=int, help="cases per property (default 256)"
        )
        select.add_argument(
            "--case", type=int, help="replay one case by its 1-based number"
        )
        parser.add_argument(
            "--build-only",
            action="store_true",
            help="compile with reference assemblies, without running",
        )
    args = parser.parse_args(argv)
    if not analysis:
        if args.seed is not None and not 0 <= args.seed < 2**32:
            parser.error("--seed must be between 0 and 4294967295")
        for number in (args.case, args.cases):
            if number is not None and not 1 <= number <= 1_000_000:
                parser.error("case numbers and counts must be between 1 and 1000000")
        if args.property is not None and not args.property.strip():
            parser.error("--property needs a name")
        if args.build_only and (
            args.property or args.cases or args.case or args.seed is not None
        ):
            parser.error("--build-only cannot run selected cases")
    return args


def build_command(config, repo, out, game, harmony):
    # A project's own build targets may write outside its output folder.
    if any(path.is_symlink() for path in repo.rglob("*")):
        raise release.Failure(
            "Diagnostic builds need a snapshot without symbolic links"
        )
    return [
        "dotnet",
        "build",
        repo / config.build.project,
        "-c",
        "Release",
        "-o",
        out,
        "--disable-build-servers",
        "--no-incremental",
        "-nologo",
        "-p:DeployToRimWorld=false",
        f"-p:RimWorldManagedDir={game}/",
        f"-p:HarmonyAssembly={harmony}",
        f"-p:HarmonyDll={harmony}",
        f"-p:RimWorldCommonTests={HERE.parent}",
    ]


def analyze(config, repo, root, game, harmony):
    log = root / "warnings.txt"
    build = build_command(config, repo, root / "out", game, harmony)
    build.extend((*ANALYSIS, "-clp:ErrorsOnly", f"-flp:WarningsOnly;LogFile={log}"))
    status = bootstrap.run_tool(
        build, cwd=repo, env=dict(os.environ, DOTNET_CLI_UI_LANGUAGE="en-US")
    )
    if status:
        print(f"FAILED: analyze build exited with {status}", file=sys.stderr)
        return status, None
    return 0, warning_report.read(log, repo)


def compare(args, config, repo, root, game, harmony):
    status, current = analyze(config, repo, root, game, harmony)
    if status:
        warning_report.summary(
            args.summary, ["The current analysis build failed. See the step log."]
        )
        return status
    previous = None
    commit = args.baseline
    if commit:
        try:
            base = release.clone(Path.cwd(), commit, root / "baseline/mod")
            commit = base.commit
            old = release.read_config(base.dir)
            if not old.build:
                raise release.Failure("baseline has no [build] project")
            status, previous = analyze(old, base.dir, base.dir.parent, game, harmony)
            if status in bootstrap.STOP_CODES:
                return status
        except (release.Failure, OSError) as error:
            print(f"Cannot analyze the baseline: {error}", file=sys.stderr)
    warning_report.report(current, previous, commit, args.summary)
    return 0


def main(config, command, argv):
    args = options(command, argv)
    if not config.build:
        raise release.Failure(f"{command} needs a [build] project")
    game, harmony = args.game.resolve(), args.harmony.resolve()
    with tempfile.TemporaryDirectory(prefix="rimworld-csharp-") as temp:
        root = Path(temp).resolve()
        repo = release.snapshot(Path.cwd(), root / "mod").dir
        if command == "analyze":
            return compare(args, config, repo, root, game, harmony)
        out = root / "out"
        build = build_command(config, repo, out, game, harmony)
        tests = repo / "Tests/Properties"
        if not any(tests.glob("*.cs")):
            raise release.Failure("No property tests in Tests/Properties")
        build.extend(
            (
                *EXECUTABLE,
                f"-p:CustomAfterMicrosoftCommonTargets={HERE / 'Properties.targets'}",
                f"-p:ModProperties={tests}",
            )
        )
        status = bootstrap.run_tool(
            build, cwd=repo, env=dict(os.environ, DOTNET_CLI_UI_LANGUAGE="en-US")
        )
        if status:
            print(f"FAILED: {command} build exited with {status}", file=sys.stderr)
            return status
        if args.build_only:
            print("Compiled property tests only. No cases ran.")
            return 0
        return bootstrap.run_tool(
            [
                "dotnet",
                out / Path(config.build.dll).name,
                game,
                harmony,
                str(1 if args.seed is None else args.seed),
                str(args.case or 1),
                str(1 if args.case else args.cases or 256),
                args.property or "",
                f"-savedatafolder={root / 'saves'}",
            ],
            cwd=root,
        )
