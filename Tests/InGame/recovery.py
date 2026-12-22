"""Recover an interrupted game session under the same locks as a normal restoration.

Publish one complete record before moving anything. Rename on the Mods volume
so the original and test directories retain their identities at every step.
"""

import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

import release
from plan import require

LOGS = ("Player.log", "Player-prev.log")
OWNER = ".rimworld-common-owner.json"


def location(run):
    install = run.place.rimworld.resolve()
    mods = run.mods_dir.resolve()
    parent = install if install.stat().st_dev == mods.stat().st_dev else mods.parent
    return parent / ".rimworld-common-recovery"


def identity(path):
    st = path.lstat()
    return [st.st_dev, st.st_ino]


def destination(run):
    return {
        "install": str(run.place.rimworld.resolve()),
        "mods": str(run.mods_dir.resolve()),
        "logs": str(run.logs.resolve()),
        "install_id": identity(run.place.rimworld.resolve()),
        "mods_id": identity(run.mods_dir.resolve()),
        "logs_id": identity(run.logs.resolve()),
    }


def recorded_devices(run, recorded):
    """Map each device number in a record to the current one, or return None for another destination.

    macOS numbers a volume when it mounts it. A remounted drive keeps its inodes
    but can have another number, so only require folders to share volumes as they
    did. Accept alternate casing. Older records lack `install_id`.
    """
    current = destination(run)
    devices = {}
    for key in ("install", "mods", "logs"):
        name = key + "_id"
        if key != "install" or name in recorded:
            old, new = recorded.get(name), current[name]
            if (
                not isinstance(old, list)
                or len(old) != 2
                or old[1] != new[1]
                or devices.setdefault(old[0], new[0]) != new[0]
            ):
                return None
        path = Path(recorded[key])
        if (
            not path.is_absolute()
            or not path.is_dir()
            or not path.samefile(current[key])
        ):
            return None
    return devices if len(set(devices.values())) == len(devices) else None


def same_identity(path, recorded, devices):
    device, inode = recorded
    return identity(path) == [devices.get(device), inode]


def contents(folder):
    """Finder can create metadata while someone inspects the interrupted run."""
    for entry in folder.iterdir():
        if entry.name == ".DS_Store" and not entry.is_symlink() and entry.is_file():
            continue
        yield entry


def digest(path, *, legacy=False):
    """Hash a parked original without following links into other directories."""
    result = hashlib.sha256()

    def visit(item):
        if item.is_symlink():
            content = ["link", os.readlink(item)]
        elif item.is_file():
            with item.open("rb") as stream:
                content = ["file", hashlib.file_digest(stream, "sha256").hexdigest()]
        else:
            require(item.is_dir(), f"Unsupported file in mod: {item}")
            content = ["dir"]
        result.update(json.dumps([str(item.relative_to(path)), content]).encode())
        if content == ["dir"]:
            for child in sorted(item.iterdir() if legacy else contents(item)):
                visit(child)

    visit(path)
    return result.hexdigest()


def owner(run, folder, phase):
    return {
        "version": 1,
        "phase": phase,
        "folder": folder.name,
        "folder_id": identity(folder),
        "destination": destination(run),
    }


@contextmanager
def scratch(run, phase):
    """Keep the ownership marker outside the journal across either atomic rename."""
    root = location(run)
    with tempfile.TemporaryDirectory(
        dir=root.parent, prefix=f".rimworld-{phase}-"
    ) as tmp:
        folder = Path(tmp)
        payload = folder / "session"
        if phase == "prepare":
            payload.mkdir()
            source = payload
        else:
            source = root
        record = dict(owner(run, folder, phase), session_id=identity(source))
        (folder / OWNER).write_text(json.dumps(record))
        yield payload


def disposable(run, folder, phase):
    """Only discard known scratch data. Never discard a parked original."""
    marker = folder / OWNER
    payload = folder / "session"
    if (
        folder.is_symlink()
        or not folder.is_dir()
        or marker.is_symlink()
        or not marker.is_file()
    ):
        return False
    if {p.name for p in contents(folder)} - {OWNER, "session"}:
        return False
    record = json.loads(marker.read_text())
    if not isinstance(record, dict):
        return False
    session_id = record.pop("session_id", None)
    folder_id = record.pop("folder_id", None)
    recorded = record.pop("destination", None)
    expected = owner(run, folder, phase)
    del expected["destination"], expected["folder_id"]
    if (
        any(not isinstance(i, list) or len(i) != 2 for i in (session_id, folder_id))
        or record != expected
        or not isinstance(recorded, dict)
    ):
        return False
    devices = recorded_devices(run, recorded)
    if devices is None or not same_identity(folder, folder_id, devices):
        return False
    if not os.path.lexists(payload):
        # A crash on the empty side of the rename left only the marker.
        return True
    if (
        payload.is_symlink()
        or not payload.is_dir()
        or not same_identity(payload, session_id, devices)
    ):
        return False
    if phase == "restored":
        read_record(run, payload, restored=True)
        return True
    # Preparation can stop before the journal is complete. At this point
    # there can be log backups and empty destinations, never mod data.
    for item in contents(payload):
        if item.is_symlink():
            return False
        if item.name == "parked-mods" and item.is_dir():
            if any(contents(item)):
                return False
        elif item.name == "copies" and item.is_dir():
            if any(
                p.is_symlink() or not p.is_dir() or any(contents(p))
                for p in contents(item)
            ):
                return False
        elif item.name == "log-backup" and item.is_dir():
            if any(
                p.name not in LOGS or p.is_symlink() or not p.is_file()
                for p in contents(item)
            ):
                return False
        elif item.name != "session.json" or not item.is_file():
            return False
    return True


def cleanup(run):
    """Best effort after active recovery, while the game directories are locked."""
    parent = location(run).parent
    for phase in ("prepare", "restored"):
        for folder in parent.glob(f".rimworld-{phase}-*"):
            try:
                if disposable(run, folder, phase):
                    shutil.rmtree(folder)
                    release.say(f"Removed interrupted run's temporary folder {folder}")
            except (OSError, ValueError, KeyError, TypeError, release.Failure) as exc:
                release.say(f"Leaving temporary folder {folder}: {exc}")


def start(run, move, names):
    """Prepare originals and empty destinations before publishing the recovery folder."""
    root = location(run)
    require(not os.path.lexists(root), f"Existing recovery folder: {root}")
    with scratch(run, "prepare") as temp:
        copies = temp / "copies"
        copies.mkdir()
        (temp / "parked-mods").mkdir()
        backup = temp / "log-backup"
        backup.mkdir()
        record = dict(destination(run), copies={}, parked={}, original_logs={})
        for name in LOGS:
            path = run.logs / name
            if os.path.lexists(path):
                require(path.is_file() and not path.is_symlink(), f"Unsafe log: {path}")
                shutil.copy2(path, backup / name)
                record["original_logs"][name] = digest(backup / name)
        for path in move:
            record["parked"][path.name] = [identity(path), digest(path)]
        for name in names:
            (copies / name).mkdir()
            record["copies"][name] = identity(copies / name)
        (temp / "session.json").write_text(json.dumps(record))
        temp.rename(root)
    return root


def read_record(run, root, *, restored=False, interrupted=False):
    restoring = root / "restoring.json"
    path = restoring if os.path.lexists(restoring) else root / "session.json"
    for folder in (root, root / "parked-mods", root / "copies", root / "log-backup"):
        require(
            folder.is_dir() and not folder.is_symlink(),
            f"Invalid recovery folder: {folder}",
        )
    require(
        path.is_file() and not path.is_symlink(), f"Missing recovery record at {path}"
    )
    require(
        {p.name for p in contents(root)}
        == {path.name, "parked-mods", "copies", "log-backup"},
        f"Unexpected files in {root}",
    )
    try:
        record = json.loads(path.read_text())
        devices = recorded_devices(run, record)
        require(
            devices is not None,
            f"Recovery at {root} belongs to different Mods or Logs folders",
        )
        copies, parked, originals = (
            record[key] for key in ("copies", "parked", "original_logs")
        )
        require(
            all(isinstance(d, dict) for d in (copies, parked, originals)),
            f"Invalid record: {path}",
        )
        for name in copies.keys() | parked.keys():
            require(
                name not in ("", ".", "..") and Path(name).name == name,
                f"Invalid mod name in {path}",
            )
        require(originals.keys() <= set(LOGS), f"Invalid log names in {path}")
        for part, names in (
            ("copies", copies),
            ("parked-mods", parked),
            ("log-backup", originals),
        ):
            require(
                {p.name for p in contents(root / part)} <= names.keys(),
                f"Unexpected files in {root / part}",
            )
        for name, expected in originals.items():
            saved = root / "log-backup" / name
            require(
                saved.is_file()
                and not saved.is_symlink()
                and digest(saved) == expected,
                f"Changed log backup: {saved}",
            )
        if restored:
            # The final rename happens after every original is back. A later
            # install may replace it, so inspect only the disposable session.
            require(
                not any(contents(root / "parked-mods")), f"Parked originals in {root}"
            )
        for name, (original, checksum) in parked.items():
            if restored:
                continue
            saved = root / "parked-mods" / name
            moved = os.path.lexists(saved)
            source = saved if moved else run.mods_dir / name
            # On a retry, originals already in Mods may have been edited since
            # they returned or may never have moved. Still check their identity.
            in_place = interrupted and not moved and "install_id" in record
            require(
                os.path.lexists(source)
                and same_identity(source, original, devices)
                and (
                    in_place
                    or digest(source) == checksum
                    or (
                        "install_id" not in record
                        and digest(source, legacy=True) == checksum
                    )
                ),
                f"Missing or changed original: {source}",
            )
        active = []
        for name, expected in copies.items():
            saved = root / "copies" / name
            source = saved
            if not os.path.lexists(saved):
                if restored:
                    continue
                source = run.mods_dir / name
                if not os.path.lexists(source):
                    continue  # A disposable copy was removed by hand.
                if name in parked and same_identity(source, parked[name][0], devices):
                    continue  # Its same-named original is already back.
                active.append(name)
            require(
                source.is_dir()
                and same_identity(source, expected, devices)
                and not source.is_symlink(),
                f"Test copy replaced: {source}",
            )
        return path, active, parked, originals
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise release.Failure(f"Invalid recovery record: {path}") from exc


def restore(run, *, interrupted=False):
    """Repeatable after interruption, including an interruption during restoration."""
    root = location(run)
    path, active, parked, originals = read_record(run, root, interrupted=interrupted)
    if not interrupted:
        # Staging may have filled the disk, and even a rename can need free space.
        # Any copy that can't be deleted here still moves aside below.
        for name in active:
            shutil.rmtree(run.mods_dir / name, ignore_errors=True)
    if path.name == "session.json":
        path.rename(root / "restoring.json")
    for name in active:
        if os.path.lexists(run.mods_dir / name):
            (run.mods_dir / name).rename(root / "copies" / name)
    # Return the originals before the logs, as copying a log also needs space.
    for name in parked:
        saved = root / "parked-mods" / name
        if os.path.lexists(saved):
            target = run.mods_dir / name
            require(
                not os.path.lexists(target), f"Cannot put {saved} back over {target}"
            )
            saved.rename(target)
    # A later invocation cannot distinguish test output from work done after
    # the crash. Keep live logs before replacing them, and retain the journal
    # with its staged copies once the parked originals have all been returned.
    keep = None
    if interrupted:
        keep = Path(tempfile.mkdtemp(dir=root.parent, prefix=".rimworld-recovered-"))
        release.say(f"Keeping interrupted run's logs and copies in {keep}")
    for name in LOGS:
        log = run.logs / name
        if os.path.lexists(log):
            require(log.is_file() and not log.is_symlink(), f"Unsafe player log: {log}")
            if keep:
                shutil.copy2(log, keep / name)
        if name in originals:
            with tempfile.NamedTemporaryFile(dir=run.logs, delete=False) as tmp:
                temp = Path(tmp.name)
            try:
                shutil.copy2(root / "log-backup" / name, temp)
                temp.replace(log)
            finally:
                temp.unlink(missing_ok=True)
        else:
            log.unlink(missing_ok=True)
    if keep:
        root.rename(keep / "session")
    else:
        # Once all originals are back only disposable test files remain.
        with scratch(run, "restored") as target:
            root.rename(target)
