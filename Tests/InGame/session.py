"""Stage an isolated game run. Roll back only changes owned by this run, even on SIGTERM."""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from contextlib import ExitStack, contextmanager
from pathlib import Path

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
    """Empty the folder, or make it. Its marker is never deleted, so the next run
    still accepts a folder that was only partly emptied."""
    markers = list(markers_for(path, tag))
    if exists(path):
        require(
            owned(path, tag),
            f"Refusing to replace {path}: missing ownership marker or symlink. Use another --work folder",
        )
        for child in list(path.iterdir()):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            elif child not in markers or child.is_symlink():
                child.unlink()
    # Preserve compatibility when alternating between the shared and shell runners.
    with workshop.shielded():
        path.mkdir(exist_ok=True)
        for marker in markers:
            marker.touch()


def batch_index(folder):
    """A batch folder's process.json, or None when it is missing or not an index."""
    path = folder / "process.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        info = json.loads(path.read_bytes())
    except ValueError:
        return None
    if (
        isinstance(info, dict)
        and isinstance(info.get("phases"), list)
        and len(info["phases"]) == 2
    ):
        return info
    return None


def old_batch(folder, tag):
    """Recognize pre-marker batches only by the runner's layout and index."""
    if owned(folder, tag):
        return True
    if (
        folder.is_symlink()
        or not folder.is_dir()
        or not re.fullmatch(r"batch-[a-z0-9_]{8}", folder.name)
    ):
        return False
    files = list(folder.iterdir())
    if {p.name for p in files} != {"Player.log", "stdout.txt", "process.json"} or any(
        p.is_symlink() or not p.is_file() for p in files
    ):
        return False
    return batch_index(folder) is not None


def batch_files(folder, results):
    """Read only runner log and stdout paths from an index in a reused work folder."""
    info = batch_index(folder)
    logs, outputs = set(), set()
    for phase in info["phases"] if info else ():
        if not isinstance(phase, dict):
            continue
        for key, pattern, paths in (
            ("log", "*.log", logs),
            ("stdout", "stdout-*.txt", outputs),
        ):
            name = phase.get(key)
            if name is None:
                continue
            require(
                isinstance(name, str)
                and not release.path_problem(name)
                and len(Path(name).parts) <= 2
                and all(release.NAME.fullmatch(part) for part in Path(name).parts)
                and Path(name).match(pattern),
                f"Unsafe {key} path in {folder}/process.json: {name!r}",
            )
            paths.add(results / name)
    return logs, logs | outputs


TABLES = (("mods.tsv", workshop.LIST_HEADER), ("outcomes.tsv", release.OUTCOMES_HEADER))
ZIP_ERRORS = (
    OSError,
    zipfile.BadZipFile,
    EOFError,
    RuntimeError,
    ValueError,
    zlib.error,
)


def history_path(folder):
    return folder.parent / "history" / (folder.name + ".zip")


def archived_owner(folder, tag):
    """Removal can stop after deleting the marker or either legacy table."""
    archive = history_path(folder)
    if archive.parent.is_symlink() or archive.is_symlink() or not archive.is_file():
        return False
    try:
        with zipfile.ZipFile(archive) as saved:
            if marker_for(folder, tag).name in saved.namelist():
                return True
            for name, header in TABLES:
                with saved.open(name) as source:
                    if (
                        source.readline(len(header) + 3).rstrip(b"\r\n")
                        != header.encode()
                    ):
                        return False
    except (KeyError, *ZIP_ERRORS):
        return False
    return True


def old_results(folder, tag):
    if owned(folder, tag):
        return True
    if (
        folder.is_symlink()
        or not folder.is_dir()
        or not re.fullmatch(r"previous-[a-z0-9_]{8}", folder.name)
    ):
        return False
    if any(not exists(folder / name) for name, _ in TABLES):
        # This only identifies a candidate. Check every surviving byte
        # against the archive before allowing any removal.
        return archived_owner(folder, tag)
    for name, header in TABLES:
        path = folder / name
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as source:
            if source.readline(len(header) + 3).rstrip(b"\r\n") != header.encode():
                return False
    return True


def archived(archive, folder, paths):
    """Whether a sound archive holds every remaining path of folder, files byte for byte."""
    if archive.is_symlink() or not archive.is_file():
        return False
    try:
        with zipfile.ZipFile(archive) as saved:
            if saved.testzip() is not None:
                return False
            names = set(saved.namelist())
            for path in paths:
                name = path.relative_to(folder).as_posix()
                if path.is_dir():
                    if name + "/" not in names:
                        return False
                else:
                    if (
                        name not in names
                        or saved.getinfo(name).file_size != path.stat().st_size
                    ):
                        return False
                    with saved.open(name) as original, path.open("rb") as loose:
                        while chunk := original.read(1024 * 1024):
                            if loose.read(len(chunk)) != chunk:
                                return False
                        if loose.read(1):
                            return False
    except ZIP_ERRORS:
        return False
    return True


def publish(temp, archive):
    """Name a verified archive without ever replacing an existing file."""
    try:
        os.link(temp, archive)
    except FileExistsError:
        raise Failure(f"{archive} appeared while archiving") from None
    except OSError:
        # Volumes such as exFAT have no hard links. The work folder lock keeps
        # other runners out between this check and the rename.
        require(not exists(archive), f"{archive} appeared while archiving")
        os.rename(temp, archive)


def remove_previous(folder, paths):
    for path in reversed(paths):
        if path.is_dir():
            path.rmdir()
        else:
            path.unlink()
    folder.rmdir()


def check_previous(folder):
    """Check for conflicts without creating, moving or removing any files."""
    archive = history_path(folder)
    require(not archive.parent.is_symlink(), f"Linked history folder: {archive.parent}")
    paths = sorted(folder.rglob("*"))
    for path in paths:
        require(
            not path.is_symlink() and (path.is_file() or path.is_dir()),
            f"Unsafe previous result: {path}",
        )
    published = exists(archive)
    if published:
        # A run stopped after publishing the archive, before removing every
        # loose copy. Finish only if the archive still holds what is left.
        require(
            archived(archive, folder, paths),
            f"{archive} already exists and doesn't match {folder}. Move one of them out of {folder.parent}",
        )
    return paths, published


def compress_previous(folder):
    """Publish a verified archive before removing any loose copies."""
    paths, published = check_previous(folder)
    archive = history_path(folder)
    if published:
        with workshop.shielded():
            remove_previous(folder, paths)
        say(f"Removed loose copies already in {archive}")
        return
    archive.parent.mkdir(exist_ok=True)
    handle, name = tempfile.mkstemp(suffix=".part", dir=archive.parent)
    temp = Path(name)
    try:
        with os.fdopen(handle, "w+b") as file:
            with zipfile.ZipFile(
                file, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False
            ) as output:
                for path in paths:
                    output.write(path, path.relative_to(folder))
            file.flush()
            os.fsync(file.fileno())
            try:
                with zipfile.ZipFile(file) as check:
                    require(
                        check.testzip() is None, f"Could not verify archive of {folder}"
                    )
            except ZIP_ERRORS as error:
                raise Failure(
                    f"Could not verify archive {archive} of {folder}: {error}"
                ) from None
        with workshop.shielded():
            publish(temp, archive)
            remove_previous(folder, paths)
    finally:
        temp.unlink(missing_ok=True)
    say(f"Archived results: {archive}")


def prepare_results(run):
    """Preserve the other configurations and accept a legacy runner's work folder."""
    results = run.results
    if exists(run.savedata):
        require(
            owned(run.savedata, run.tag),
            f"Unknown save data at {run.savedata}: missing ownership marker or symlink. "
            "Delete it if it's an old run's, or use another --work folder",
        )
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
    targets = [
        results / "outcomes.tsv",
        results / "mods.tsv",
        results / "processes.json",
    ]
    for launch in run.launches:
        require(not launch.out.is_symlink(), f"Linked results folder: {launch.out}")
        targets.extend((launch.stdout, launch.log))
        if not run.args.headless:
            targets.extend(
                launch.out / name for name in run.screenshots.get(launch.name, [])
            )
    if run.profile.get("layout") == "per-config" and not run.screenshots:
        for config in run.selected:
            folder = results / config
            for pattern in (
                "player-*.log",
                "stdout-*.txt",
                "stopped-*.txt",
                "settings-window*.png",
            ):
                targets.extend(folder.glob(pattern))
    destinations = set(targets)
    batches, companions = set(), set()
    for folder in results.glob("batch-*"):
        if old_batch(folder, run.tag):
            logs, streams = batch_files(folder, results)
            if not logs or logs & destinations:
                batches.add(folder)
                # A partial retry still needs the untouched partner's files
                # both in results and beside the archived index.
                companions.update(streams - destinations)
    for target in destinations | companions:
        require(
            not target.parent.is_symlink(), f"Linked results folder: {target.parent}"
        )
        if exists(target):
            require(
                not target.is_symlink() and target.is_file(),
                f"Unsafe results file: {target}",
            )
    replaced = batches | {p for p in destinations if p.is_file()}
    for log in destinations:
        if log.suffix == ".log":
            saves = log.with_suffix(".saves")
            if exists(saves):
                require(owned(saves, run.tag), f"Unrecognized test saves: {saves}")
                replaced.add(saves)
    if replaced:
        older = [
            p for p in sorted(run.work.glob("previous-*")) if old_results(p, run.tag)
        ]
        # Older runners could leave several folders. Find any conflict before
        # rotating even the first one. Recheck each at the point of removal.
        if len(older) > 1:
            for folder in older:
                check_previous(folder)
        for folder in older:
            compress_previous(folder)
        previous = Path(tempfile.mkdtemp(prefix="previous-", dir=run.work))
        marker_for(previous, run.tag).touch()
        say(f"Previous results: {previous}")
        for path in sorted(companions):
            if path.is_file():
                saved = previous / path.relative_to(results)
                saved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, saved)
        for target in sorted(replaced):
            saved = previous / target.relative_to(results)
            saved.parent.mkdir(parents=True, exist_ok=True)
            target.replace(saved)
    marker.touch()


def harness_properties(run, referenced):
    """Share game paths with a transitive build, never the mod's output or deploy switches."""
    harmony = run.harmony / release.HARMONY_DLL
    properties = {
        "rimworldmanageddir": f"RimWorldManagedDir={run.place.managed}/",
        "harmonydll": f"HarmonyDll={harmony}",
        "harmonyassembly": f"HarmonyAssembly={harmony}",
    }
    if referenced:
        config = run.proj.config
        expanded = release.build_command(config, run.place.rimworld, run.harmony)
        requested = {name.lower() for name in run.profile.get("shared_properties", [])}
        for raw, arg in zip(config.build.command, expanded, strict=True):
            match = re.fullmatch(
                r"(?:--?|/)(?:p|property):([\w.]+)=(.*)", arg, re.IGNORECASE
            )
            if not match:
                continue
            name, value = match.groups()
            key = name.lower()
            if key in {
                "deploytorimworld",
                "outdir",
                "outputpath",
                "baseoutputpath",
            }:
                continue
            if key in requested or any(
                token in raw for token in ("{rimworld}", "{managed}", "{harmony}")
            ):
                require(
                    not re.search(r"[,;]\s*[\w.]+=", value),
                    "Use one MSBuild property per argument",
                )
                # Some harness HintPaths append the assembly name directly.
                if key == "rimworldmanageddir":
                    require(value, "RimWorldManagedDir cannot be empty")
                    value = value.rstrip("/") + "/"
                properties[key] = f"{name}={value}"
                requested.discard(key)
        require(
            not requested,
            f"Missing or unsafe shared build properties: {', '.join(sorted(requested))}",
        )
    # Link harness sources from the same checkout as this runner, including in release snapshots.
    properties["rimworldcommontests"] = f"RimWorldCommonTests={release.COMMON}"
    return [f"-p:{value}" for value in properties.values()]


def build(run):
    config = run.proj.config
    source = input_file(run.proj.root, config.folder)
    require(
        package_id(run.copies[run.folder]).lower() == config.package_id.lower(),
        "Wrong mod package",
    )
    if run.args.package:
        run.inventory = release.decoded(
            run.args.inventory.read_bytes(), run.args.inventory
        )
        release.parse_inventory(run.inventory)
        require(
            release.folder_inventory(run.args.package) == run.inventory,
            "Package does not match its inventory",
        )
    projects = []
    for folder in run.local.values():
        projects.extend(folder.glob("*.csproj"))
    # An independent harness (no ProjectReference) needs a separate mod build.
    referenced = {
        project
        for project in projects
        for ref in project_xml(project).findall(".//{*}ProjectReference")
        if (include := ref.get("Include"))
        and (project.parent / include.replace("\\", "/")).resolve()
        == (run.proj.root / config.build.project).resolve()
    }
    if not referenced and not run.args.package:
        cmd = release.build_command(config, run.place.rimworld, run.harmony)
        # The release build keeps its warning policy. Development runs match
        # the harness projects, which use ordinary compiler warnings.
        cmd = [arg for arg in cmd if arg.lower() != "-warnaserror"]
        require(subprocess.call(cmd, cwd=run.proj.root) == 0, "Mod build failed")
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
            *harness_properties(run, project in referenced),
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


def flock(stack, folder, *, srl=False):
    # Same Room Lovin' uses macOS `lockf` on a persistent file. Never unlink it:
    # another process may already have opened the same inode.
    if srl:
        path = folder / ".srl-ingame-tests.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    else:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Failure(f"Another run owns {folder}") from None


@contextmanager
def legacy_guard(path):
    """Block the shell runners' `mkdir` under our exclusive directory lock."""
    marker = b"rimworld-common legacy guard\n"
    if not exists(path):
        # Publish a complete file atomically where hard links are supported.
        with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
            temp.write(marker)
            temp.flush()
            try:
                os.link(temp.name, path)
            except OSError:
                # The shell runner uses `mkdir` without taking our directory lock.
                # Exclusive creation must never replace a competing lock.
                try:
                    guard = path.open("xb")
                except FileExistsError:
                    raise Failure(f"Another runner acquired {path}") from None
                try:
                    with guard:
                        guard.write(marker)
                except OSError:
                    path.unlink()  # A full disk can stop the write.
                    raise
    # The shell runners create directories, so an empty file is also a stale
    # guard, left by a full disk or a power failure.
    require(
        not path.is_symlink() and path.is_file() and path.read_bytes() in (marker, b""),
        f"Unfinished run at {path}. Restore it with the original runner first",
    )
    owned = recovery.identity(path)
    try:
        yield
    finally:
        if exists(path) and recovery.identity(path) == owned:
            path.unlink()


def project_xml(path):
    try:
        return ET.parse(path)
    except (ET.ParseError, LookupError, ValueError) as e:
        raise Failure(f"{path} isn't valid XML: {e}") from None


def game_closed():
    require(not workshop.game_running(), "RimWorld is running. Quit it before testing")


@contextmanager
def locked(run):
    require(
        sys.platform == "darwin", "The game runner needs the macOS build of RimWorld"
    )
    require(
        (run.place.managed / "RimWorld").is_file()
        and (run.place.app / "Data/Core").is_dir(),
        f"Set RIMWORLD_DIR to the RimWorld {release.RIMWORLD_VERSION} install",
    )
    require(
        run.mods_dir.is_dir() and run.logs.is_dir(),
        "Missing Mods or logs directory. Start RimWorld once first",
    )
    run.work.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        install = run.place.rimworld.resolve()
        mods = run.mods_dir.resolve()
        for folder in dict.fromkeys((install, mods, run.logs, run.work)):
            # Take the directory lock before recognizing a stale common guard.
            # Never put a lock directory where RimWorld enumerates mods.
            with workshop.shielded():
                flock(stack, folder)
                if folder in (mods, run.logs, run.work):
                    flock(stack, folder, srl=True)
                guards = set()
                if folder != mods:
                    for name in (".mlrtest-lock", ".owtest-lock"):
                        guard = folder / name
                        stack.enter_context(legacy_guard(guard))
                        guards.add(guard)
            for legacy in [
                *folder.glob(".*test-lock"),
                *folder.glob(".*-ingame-tests.pending"),
            ]:
                if legacy in guards:
                    continue
                raise Failure(
                    f"Unfinished run at {legacy}. Restore it with the original runner first"
                )
            lock = folder / ".rimworld-common-lock"
            require(
                not exists(lock), f"Old runner lock at {lock}. Check its owner file"
            )
        game_closed()
        if exists(recovery.location(run)):
            say(f"Restoring interrupted run from {recovery.location(run)}")
            with workshop.shielded():
                recovery.restore(run, interrupted=True)
        recovery.cleanup(run)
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
    # Park by the mod's own `packageId`, never by a reference to it in someone else's dependencies.
    ids = {
        run.proj.config.package_id.lower(),
        *(pid.lower() for pid, _ in run.remote.values()),
        # A harness installed for debugging would load in place of the staged one.
        *(package_id(folder).lower() for folder in run.local.values()),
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
    # It may have started during the build. Nothing has moved yet.
    game_closed()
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
                        project_xml(project).findtext(".//AssemblyName") or project.stem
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
