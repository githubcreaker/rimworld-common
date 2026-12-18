"""Build the mod and run the shared MSBuild mirror, or exercise just the mirror on throwaway copies."""

import argparse
import os
import subprocess
from pathlib import Path

import release
import workshop

HERE = Path(__file__).resolve().parent
TARGETS = HERE / "RimWorld.targets"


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
    if workshop.text_of(workshop.about(source), "packageId") != config.package_id:
        raise release.Failure(f"{source} doesn't have package ID {config.package_id}")
    if test:
        release.folder_files(source)  # No links to the real checkout in a scratch copy
        return subprocess.call(
            [
                "bash",
                str(HERE / "run.sh"),
                config.folder,
                config.package,
                config.build.project,
                config.build.dll,
                str(TARGETS),
            ]
        )
    # Only the separate mirror target may deploy. The configured Release build writes the mod folder.
    harmony = Path(
        os.environ.get("HARMONY_DIR") or place.workshop / "2009463077"
    ).resolve()
    command = release.build_command(config, place.rimworld, harmony)
    if subprocess.call(command):
        raise release.Failure("Release build failed")
    release.folder_files(source)  # reject links and special files
    return subprocess.call(
        [
            "dotnet",
            "msbuild",
            str(project),
            "-nologo",
            "-nodeReuse:false",
            "-t:RimWorldCommonDeploy",
            "-p:DeployToRimWorld=false",
            "-p:Configuration=Release",
            f"-p:CustomAfterMicrosoftCommonTargets={TARGETS}",
            f"-p:RWSource={source}",
            f"-p:RWDll={config.build.dll}",
            f"-p:RWFolderName={args.name}",
            f"-p:RWModsDir={args.mods.resolve()}",
        ]
    )
