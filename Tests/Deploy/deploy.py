"""Build the mod and run the shared MSBuild mirror, or exercise just the mirror on throwaway copies."""

import argparse
import contextlib
import os
import signal
import subprocess
import tempfile
from pathlib import Path

import bootstrap
import pins
import release
import workshop

HERE = Path(__file__).resolve().parent
TARGETS = HERE / "RimWorld.targets"


def call(command, **options):
    """Run a command to its end. A stop signal goes to it first, so that it can remove its temporary folders."""
    status = bootstrap.run_tool(command, **options)
    if status in bootstrap.STOP_CODES:
        raise bootstrap.Stopped(status - 128)
    return status


def call_both(first, second, env):
    """Run two commands at once. Show the second one's output after the first ends, so that their lines don't mix."""
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as log:
        other = None
        try:
            other = subprocess.Popen(
                second,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            status = call(first, env=env)
            code = other.wait()
        finally:
            # A stop reached only the first command. Let the second remove its temporary folders too.
            if other is not None and other.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(other.pid, signal.SIGTERM)
                other.wait()
        log.seek(0)
        print(log.read(), end="", flush=True)
    return (128 - code if code < 0 else code) or status


def escaped(value):
    """A property's value for MSBuild, which reads %20 as a space, and a comma or semicolon as the next property."""
    return str(value).replace("%", "%25").replace(";", "%3B").replace(",", "%2C")


def main(config, argv, test=False):
    parser = argparse.ArgumentParser(description=__doc__)
    place = workshop.places()
    if not test:
        parser.add_argument("--mods", type=Path, default=place.app / "Mods")
        parser.add_argument(
            "--name", default=config.package, help="single folder under Mods"
        )
    args = parser.parse_args(argv)
    if not config.build:
        raise release.Failure("deploy needs a [build] project and DLL in release.toml")
    root = Path.cwd()
    project = release.inside(root, config.build.project)
    source = release.inside(root, config.folder)
    if not project or not project.is_file() or not source or not source.is_dir():
        raise release.Failure("missing project or mod folder in the mod checkout")
    if (root / config.folder).is_symlink():
        raise release.Failure(f"{config.folder} is a link")
    release.folder_files(source)  # Check before the build can write into the mod.
    if workshop.text_of(workshop.about(source), "packageId") != config.package_id:
        raise release.Failure(f"{source} doesn't have package ID {config.package_id}")
    if test:
        direct = pins.check_build_files(root, project)
        suite = [
            "bash",
            str(HERE / "run.sh"),
            config.folder,
            config.package,
            config.build.project,
            config.build.dll,
            str(TARGETS),
        ]
        # MSBuild imports environment variables as case-insensitive properties.
        # Cases testing the default Mods path must never inherit a real destination.
        env = {
            key: value
            for key, value in os.environ.items()
            if key.lower()
            not in {
                "rimworldmodsdir",
                "rwmodsdir",
                "rimworldmodfoldername",
                "rwfoldername",
            }
        }
        if direct:
            # Exercise the build's entry point even if the command's rehearsal fails.
            return call_both(suite, [*suite, "direct"], env)
        return call(suite, env=env)
    # Only the separate mirror target may deploy. The configured Release build writes the mod folder.
    harmony = Path(
        os.environ.get("HARMONY_DIR") or place.workshop / "2009463077"
    ).resolve()
    command = release.build_command(config, place.rimworld, harmony)
    if call(command):
        raise release.Failure("Release build failed")
    release.folder_files(source)  # reject links and special files
    properties = {
        "DeployToRimWorld": "false",
        "Configuration": "Release",
        "CustomAfterMicrosoftCommonTargets": TARGETS,
        "RWSource": source,
        "RWDll": config.build.dll,
        "RWFolderName": args.name,
        "RWInstallDir": place.rimworld,
        "RWModsDir": args.mods.resolve(),
    }
    return call(
        [
            "dotnet",
            "msbuild",
            str(project),
            "-nologo",
            "-nodeReuse:false",
            "-t:RimWorldCommonDeploy",
            *(f"-p:{name}={escaped(value)}" for name, value in properties.items()),
        ]
    )
