"""Recover an interrupted game session under the same locks as a normal restoration.

Publish one complete record before moving anything. Rename on the Mods volume
so the original and test directories retain their identities at every step.
"""

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

import release
from plan import require

LOGS = ("Player.log", "Player-prev.log")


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
        "mods_id": identity(run.mods_dir.resolve()),
        "logs_id": identity(run.logs.resolve()),
    }


def digest(path):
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
            for child in sorted(item.iterdir()):
                visit(child)

    visit(path)
    return result.hexdigest()


def start(run, move, names):
    """Prepare originals and empty destinations before publishing the recovery folder."""
    root = location(run)
    require(not os.path.lexists(root), f"Existing recovery folder: {root}")
    temp = Path(tempfile.mkdtemp(dir=root.parent, prefix=".rimworld-prepare-"))
    try:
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
    finally:
        if temp.exists():
            shutil.rmtree(temp)
    return root


def read_record(run, root):
    path = root / "session.json"
    for folder in (root, root / "parked-mods", root / "copies", root / "log-backup"):
        require(
            folder.is_dir() and not folder.is_symlink(),
            f"Invalid recovery folder: {folder}",
        )
    require(
        path.is_file() and not path.is_symlink(), f"Missing recovery record at {path}"
    )
    require(
        {p.name for p in root.iterdir()}
        == {"session.json", "parked-mods", "copies", "log-backup"},
        f"Unexpected files in {root}",
    )
    try:
        record = json.loads(path.read_text())
        require(
            all(record[k] == v for k, v in destination(run).items()),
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
                {p.name for p in (root / part).iterdir()} <= names.keys(),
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
        for name, (original, checksum) in parked.items():
            saved = root / "parked-mods" / name
            source = saved if os.path.lexists(saved) else run.mods_dir / name
            require(
                os.path.lexists(source)
                and identity(source) == original
                and digest(source) == checksum,
                f"Missing or changed original: {source}",
            )
        for name, expected in copies.items():
            saved = root / "copies" / name
            source = saved if os.path.lexists(saved) else run.mods_dir / name
            require(
                os.path.lexists(source)
                and identity(source) == expected
                and not source.is_symlink(),
                f"Test copy replaced: {source}",
            )
        return copies, parked, originals
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise release.Failure(f"Invalid recovery record: {path}") from exc


def restore(run):
    """Repeatable after interruption, including an interruption during restoration."""
    root = location(run)
    copies, parked, originals = read_record(run, root)
    for name in copies:
        target = root / "copies" / name
        if not os.path.lexists(target):
            (run.mods_dir / name).rename(target)
    for name in LOGS:
        log = run.logs / name
        require(not log.is_symlink(), f"Linked player log: {log}")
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
    for name in parked:
        saved = root / "parked-mods" / name
        if os.path.lexists(saved):
            target = run.mods_dir / name
            require(
                not os.path.lexists(target), f"Cannot put {saved} back over {target}"
            )
            saved.rename(target)
    # Once all originals are back, an interruption can leave only disposable files.
    with tempfile.TemporaryDirectory(
        dir=root.parent, prefix=".rimworld-restored-"
    ) as done:
        root.rename(Path(done) / "finished")
