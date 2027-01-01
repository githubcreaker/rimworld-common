#!/usr/bin/env python3
"""Run shared tests and release tools in one RimWorld mod checkout."""

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / sub) for sub in ("Release", "InGame", "Deploy", "Runner")]
import bootstrap
import release
import xmlcheck


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--repo",
        type=Path,
        help="mod repository root (default current directory)",
    )
    parser.add_argument(
        "command",
        choices=(
            "xml",
            "vale",
            "test-vale",
            "validate",
            "release",
            "workshop",
            "game",
            "deploy",
            "test-deploy",
            "analyze",
            "test-properties",
            "test-runner",
            "fingerprint",
            "pins",
        ),
    )
    parser.add_argument(
        "args", nargs=argparse.REMAINDER, help="arguments for that command, e.g. --help"
    )
    args = parser.parse_args(argv)
    try:
        with bootstrap.stopping():
            return dispatch(parser, args)
    except KeyboardInterrupt as stop:
        return bootstrap.stop_code(stop)
    except (OSError, release.Failure) as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 2


def dispatch(parser, args):
    if args.command == "vale":
        import prose

        return prose.main((args.repo or Path.cwd()).resolve(), args.args, mod=True)
    if args.command == "test-vale":
        if args.args:
            parser.error("test-vale takes no arguments")
        root = (args.repo or Path.cwd()).resolve()
        python = [sys.executable, "-I", "-B"]
        suite = HERE.parent / ".vale/tests/test_lint.py"
        status = bootstrap.run_tool([*python, suite, "--mod", root], cwd=root)
        # A checkout that used to have local tests may still have a bytecode cache.
        if status or not any((root / ".vale/tests").rglob("test*.py")):
            return status
        return bootstrap.run_tool(
            [*python, "-m", "unittest", "discover", "-s", ".vale/tests"], cwd=root
        )
    if args.command == "pins":
        import pins

        return pins.main(args.args, args.repo)
    if args.command == "fingerprint":
        if args.args:
            parser.error("fingerprint takes no arguments")
        print(release.fingerprint(), end="")
        return 0
    os.chdir(args.repo or Path.cwd())
    # The subscription inventory belongs to the Steam account, independent of a mod's test plan.
    standalone = args.command == "release" or (
        args.command == "workshop"
        and args.args[:1] in (["inventory"], ["--help"], ["-h"])
    )
    if not standalone and not Path(release.SETTINGS).is_file():
        parser.error(
            f"no {release.SETTINGS} in {Path.cwd()}. Give --repo with a mod root"
        )
    if args.command == "release":
        import pinned

        return release.main(args.args, launcher=pinned.launch)
    if args.command == "workshop":
        import workshop

        return workshop.main(args.args)
    if args.command == "game":
        import runner

        return runner.main(args.args)
    if args.command == "validate":
        import validate

        return validate.main(args.args)
    if args.command == "test-runner":
        import smoke

        return smoke.main(args.args)
    config = release.read_config(Path.cwd())
    if args.command in ("analyze", "test-properties"):
        import csharp

        return csharp.main(config, args.command, args.args)
    if args.command == "xml":
        options = ["--mod", config.folder]
        if config.build:
            options += ["--version-file", config.build.project]
        return xmlcheck.main(
            options + args.args,
            translations_config=config.translations,
            approved_files=config.files,
            metadata=config.metadata,
        )
    import deploy

    return deploy.main(config, args.args, test=args.command == "test-deploy")


if __name__ == "__main__":
    sys.exit(main())
