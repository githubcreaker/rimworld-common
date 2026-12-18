"""Stage an isolated game run. Roll back only changes owned by this run, even on SIGTERM."""

import fcntl
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from contextlib import ExitStack, contextmanager

import recovery
import release
import workshop
from plan import input_file, package_id, require
from release import Failure, say


def exists(path):
    return path.exists() or path.is_symlink()


def marker_for(path, tag):
    return path / f".{tag.lower()}-{path.name}"


def markers_for(path, tag):
    yield marker_for(path, tag)
    if path.name == "savedata":
        yield path / f".{tag.lower().removesuffix('test')}-ingame-tests-savedata"


def owned(path, tag):
    if path.is_symlink() or not path.is_dir():
        return False
    return any(not m.is_symlink() and m.is_file() for m in markers_for(path, tag))


def reset_owned(path, tag):
    if exists(path):
        require(
            owned(path, tag),
            f"Refusing to replace {path}: missing ownership marker or symlink. Use another --work folder",
        )
        shutil.rmtree(path)
    path.mkdir()
    # Preserve compatibility when alternating between the shared and shell runners.
    for marker in markers_for(path, tag):
        marker.touch()


def prepare_results(run):
    """Preserve the other configurations and accept a legacy runner's work folder."""
    results = run.results
    if exists(run.savedata):
        require(owned(run.savedata, run.tag), f"Unknown save data at {run.savedata}")
    if exists(results):
        require(
            results.is_dir() and not results.is_symlink(),
            f"Invalid results folder: {results}",
        )
        require(
            owned(results, run.tag)
            or not any(results.iterdir())
            or (
                owned(run.savedata, run.tag) and not any(results.glob(".*test-results"))
            ),
            f"Unrecognized results folder: {results}. Use another --work folder",
        )
    else:
        results.mkdir()
    marker = marker_for(results, run.tag)
    require(not marker.is_symlink(), f"Linked marker: {marker}")
    marker.touch()
    targets = [results / "outcomes.tsv", results / "mods.tsv"]
    for launch in run.launches:
        require(not launch.out.is_symlink(), f"Linked results folder: {launch.out}")
        targets.extend((launch.stdout, launch.log))
    if run.profile.get("layout") == "per-config":
        for config in run.selected:
            folder = results / config
            for pattern in (
                "player-*.log",
                "stdout-*.txt",
                "stopped-*.txt",
                "settings-window*.png",
            ):
                targets.extend(folder.glob(pattern))
    for target in set(targets):
        if exists(target):
            require(
                not target.is_symlink() and target.is_file(),
                f"Unsafe results file: {target}",
            )
    for target in set(targets):
        target.unlink(missing_ok=True)


def build(run):
    config = run.proj.config
    source = input_file(run.proj.root, config.folder)
    require(
        package_id(run.copies[run.folder]).lower() == config.package_id.lower(),
        "Wrong mod package",
    )
    if run.args.package:
        run.inventory = run.args.inventory.read_text(encoding="utf-8")
        release.parse_inventory(run.inventory)
        require(
            release.folder_inventory(run.args.package) == run.inventory,
            "Package does not match its inventory",
        )
    projects = []
    for folder in run.local.values():
        projects.extend(folder.glob("*.csproj"))
    # An independent harness (no ProjectReference) needs a separate mod build.
    referenced = any(
        (project.parent / ref.attrib["Include"]).resolve()
        == (run.proj.root / config.build.project).resolve()
        for project in projects
        for ref in ET.parse(project).iter("ProjectReference")
    )
    if not referenced and not run.args.package:
        cmd = release.build_command(config, run.place.rimworld, run.harmony)
        # The release build keeps its warning policy. Development runs match
        # the harness projects, which use ordinary compiler warnings.
        cmd = [arg for arg in cmd if arg.lower() != "-warnaserror"]
        require(subprocess.call(cmd, cwd=run.proj.root) == 0, "Mod build failed")
    harmony_dll = run.harmony / "1.7/Assemblies/0Harmony.dll"
    for project in projects:
        cmd = [
            "dotnet",
            "build",
            str(project),
            "-c",
            "Release",
            "--disable-build-servers",
            "-nologo",
            "-v",
            "quiet",
            "-p:DeployToRimWorld=false",
            f"-p:RimWorldManagedDir={run.place.managed}/",
            f"-p:HarmonyDll={harmony_dll}",
            f"-p:HarmonyAssembly={harmony_dll}",
        ]
        require(
            subprocess.call(cmd, cwd=run.proj.root) == 0, f"Build failed for {project}"
        )
    if run.args.package and referenced:
        dll = config.build.dll
        require(
            (source / dll).read_bytes() == (run.args.package / dll).read_bytes(),
            "The DLL built here isn't the package's",
        )


@contextmanager
def locked(run):
    require(
        sys.platform == "darwin", "The game runner needs the macOS build of RimWorld"
    )
    require(
        (run.place.managed / "RimWorld").is_file()
        and (run.place.app / "Data/Core").is_dir(),
        "Set RIMWORLD_DIR to the RimWorld 1.7 install",
    )
    require(
        run.mods_dir.is_dir() and run.logs.is_dir(),
        "Missing Mods or logs directory. Start RimWorld once first",
    )
    run.work.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        for folder in dict.fromkeys(
            (run.place.rimworld.resolve(), run.mods_dir.resolve(), run.logs, run.work)
        ):
            for legacy in [
                *folder.glob(".*test-lock"),
                *folder.glob(".*-ingame-tests.pending"),
            ]:
                raise Failure(
                    f"Unfinished run at {legacy}. Restore it with the original runner first"
                )
            lock = folder / ".rimworld-common-lock"
            require(
                not exists(lock), f"Old runner lock at {lock}. Check its owner file"
            )
            # The kernel releases these locks even after SIGKILL. RimWorld
            # enumerates hidden subfolders of Mods as if they were mods.
            with workshop.shielded():
                fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                stack.callback(os.close, fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Failure(f"Another run owns {folder}") from None
        require(
            not workshop.game_running(), "RimWorld is running. Quit it before testing"
        )
        if exists(recovery.location(run)):
            say(f"Restoring interrupted run from {recovery.location(run)}")
            with workshop.shielded():
                recovery.restore(run)
        for path in (
            run.work / "log-backup",
            run.work / "parked-mods",
            run.work / "backup" / "pending",
        ):
            require(
                not exists(path), f"An interrupted run left {path}. Restore it first"
            )
        yield


@contextmanager
def staged(run):
    parked = recovery.location(run) / "parked-mods"
    # Park by the mod's own packageId, never by a reference to it in someone else's dependencies.
    ids = {
        run.proj.config.package_id.lower(),
        *(pid.lower() for pid, _ in run.remote.values()),
    }
    move = [
        p
        for p in run.mods_dir.iterdir()
        if p.is_dir()
        and workshop.text_of(workshop.about(p), "packageId").strip().lower() in ids
    ]
    for name in (*run.local, *run.copies, *run.remote):
        target = run.mods_dir / name
        require(
            not exists(target)
            or (target in move and name == run.folder == run.proj.config.package),
            f"Test folder {target} is already occupied",
        )
    sources = {name: path.resolve() for name, (_, path) in run.remote.items()}
    for folder in move:
        require(
            not run.work.is_relative_to(folder.resolve()),
            f"Work folder is inside {folder}",
        )
        # --with-mod can name an installed copy. After parking it, stage from
        # its new location. Resolve links while all the originals are in place.
        if not folder.is_symlink():
            for name, source in sources.items():
                if source == folder.resolve():
                    sources[name] = parked / folder.name
    names = (*run.local, *run.copies, *run.remote)
    root = recovery.start(run, move, names)
    try:
        for path in move:
            say(f"Moving {path.name} aside for the run")
            path.rename(parked / path.name)

        def reserve(name):
            path = run.mods_dir / name
            require(not exists(path), f"Test folder {path} is already occupied")
            (root / "copies" / name).rename(path)
            return path

        target = reserve(run.folder)
        shutil.copytree(
            run.copies[run.folder],
            target,
            dirs_exist_ok=True,
            ignore=None if run.args.package else shutil.ignore_patterns(".DS_Store"),
        )
        if run.args.dll:
            shutil.copy2(run.args.dll, target / run.proj.config.build.dll)
        for name, folder in run.local.items():
            target = reserve(name)
            projects = list(folder.glob("*.csproj"))
            if projects:
                for sub in ("About", "Defs", "Patches", "Languages"):
                    if (folder / sub).is_dir():
                        shutil.copytree(folder / sub, target / sub)
                (target / "Assemblies").mkdir()
                for project in projects:
                    assembly = (
                        ET.parse(project).findtext(".//AssemblyName") or project.stem
                    )
                    shutil.copy2(
                        input_file(folder, f"bin/{assembly}.dll"), target / "Assemblies"
                    )
            else:
                shutil.copytree(folder, target, dirs_exist_ok=True)
        for name, folder in run.overlays.items():
            shutil.copytree(folder, run.mods_dir / name, dirs_exist_ok=True)
        for name, (pid, _) in run.remote.items():
            folder = sources[name]
            if not folder.is_dir() and pid.lower() in run.items:
                continue
            require(
                package_id(folder).lower() == pid.lower(), f"Expected {pid} at {folder}"
            )
            target = reserve(name)
            shutil.copytree(
                folder,
                target,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".DS_Store"),
            )
            (target / release.WORKSHOP_ID).unlink(missing_ok=True)
            if workshop.folder_sum(target) != run.digests.get(pid.lower()):
                run.changed.add(pid.lower())
        yield
    finally:
        with workshop.shielded():
            try:
                recovery.restore(run)
            except (OSError, Failure) as e:
                raise Failure(f"Restore failed: {e}. Check {root}") from e
