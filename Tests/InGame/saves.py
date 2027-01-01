"""Keep test saves that RimWorld reports as having broken references."""

import shutil
import stat
import tempfile
from pathlib import Path

import logs
import session
from release import say


def snapshot(savedata):
    """Record metadata only. Most launches never need to read a save."""
    folder = savedata / "Saves"
    files = {}
    if savedata.is_symlink() or folder.is_symlink():
        return files
    try:
        for path in folder.iterdir():
            if path.suffix.lower() != ".rws":
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                files[path] = (
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )
    except FileNotFoundError:
        pass
    except OSError as e:
        say(f"WARNING: Could not list test saves in {folder}: {e}")
    return files


def matching_saves(paths, ids):
    """Narrow multiple writes only if the XML accounts for every missing ID."""
    if len(paths) < 2 or None in ids:
        return paths
    needles = {f">{ref}<".encode() for ref in ids}
    found = set()
    matches = set()
    for path in paths:
        try:
            with path.open("rb") as source:
                for line in source:
                    for needle in needles:
                        if needle in line:
                            found.add(needle)
                            matches.add(path)
        except OSError:
            return paths
    return matches if found == needles else paths


def candidates(files, before, hints):
    # A load names its input, which may be unchanged even if the same
    # process wrote a different save. Never turn log text into a path.
    names = {name for name, _ in hints if name is not None}
    selected = {p for p in files if p.stem in names}
    for name in sorted(names - {p.stem for p in selected}):
        say(f"WARNING: Could not find the test save loaded as {name!r}")
    ids = {ref for name, ref in hints if name is None}
    if not ids:
        return selected

    # Save-time warnings give an object ID but no filename. Prefer writes
    # from this process. If ambiguous, look for the reference in the XML.
    pool = {p for p in files if files[p] != before.get(p)} or set(files)
    return selected | matching_saves(pool, ids)


def preserve(run, phase, text, before):
    """Collect evidence after the process stops, before hooks or a new configuration can replace it."""
    hints = set(logs.missing_references(text))
    if not hints:
        return
    files = snapshot(run.savedata)
    if not files:
        say(
            f"WARNING: Missing serialized reference in {phase.log}, no regular test save available"
        )
        return
    paths = candidates(files, before, hints)
    if not paths:
        return
    folder = phase.log.with_suffix(".saves")
    try:
        folder.mkdir(mode=0o700)
        session.marker_for(folder, run.tag).touch()
    except OSError as e:
        say(f"WARNING: Could not create {folder} for test saves: {e}")
        return
    for path in sorted(paths):
        target = folder / path.name
        try:
            # A failed copy must not look like a usable save.
            with tempfile.TemporaryDirectory(dir=folder) as staging:
                temp = Path(staging) / path.name
                shutil.copyfile(path, temp)
                temp.rename(target)
        except OSError as e:
            say(f"WARNING: Could not preserve {path} in {folder}: {e}")
        else:
            say(f"Preserved test save (missing serialized reference): {target}")
