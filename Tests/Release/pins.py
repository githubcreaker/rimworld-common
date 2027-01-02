"""Compare and update the shared revision in mod checkouts. Never stage or commit."""

import argparse
import os
import re
from pathlib import Path, PurePosixPath

import bootstrap
import release
import workshop
from release import LOCK, SETTINGS, Failure, git, git_text, say

WORKFLOW = ".github/workflows/mod.yml"
DEPLOY = "Tests/Deploy/RimWorld.targets"
BUILD = "Tests/ModBuild.targets"
# The project imports BUILD explicitly. MSBuild discovers the other two by name.
BUILD_FILES = {
    BUILD: BUILD,
    "Directory.Build.targets": "Tests/CodeQL.targets",
    "Tests/Directory.Build.props": "Tests/TestDefaults.targets",
}
REPOSITORY = bootstrap.REMOTE.removeprefix("https://github.com/").removesuffix(".git")
# GitHub accepts only fixed text here, so each mod names the commit it pins again.
CALL = re.compile(
    rf"""(?m)^(\s*uses:\s*["']?{re.escape(f"{REPOSITORY}/{WORKFLOW}")}@)([^\s"'#]*)"""
)


def committed_pin(common, revision):
    """Read Git objects directly, without running historical code or switching branches."""
    if not bootstrap.has_commit(common, revision):
        raise Failure(f"Unknown common revision {revision}. Fetch its history first")
    hashes = {}
    tree = git(common, "ls-tree", "-r", "-z", revision, "--", "Tests")
    for record in tree.split(b"\0"):
        if not record:
            continue
        meta, name = record.split(b"\t", 1)
        path = PurePosixPath(os.fsdecode(name)).relative_to("Tests")
        if str(path.parent) in bootstrap.FOLDERS and bootstrap.tool_file(path):
            mode, _, blob = meta.split()
            if mode not in (b"100644", b"100755"):
                raise Failure(f"Invalid shared tool at {revision}: {path}")
            hashes[str(path)] = release.sha256(
                git(common, "cat-file", "blob", blob.decode())
            )
    return bootstrap.pin_text(revision, hashes)


def siblings(common, update):
    """Only existing consumers opt into a bulk update. A new mod needs an explicit path."""
    for root in sorted(common.parent.iterdir()):
        if root == common or root.is_symlink() or not (root / ".git").exists():
            continue
        if (root / SETTINGS).is_file() and (
            not update
            or os.path.lexists(root / LOCK)
            or git(root, "ls-files", "--", LOCK)
        ):
            yield root


def read_pin(root):
    if not (root / ".git").exists() or not (root / SETTINGS).is_file():
        raise Failure(f"Expected a mod checkout with {SETTINGS} in {root}")
    path = root / LOCK
    if path.resolve() != path or (path.exists() and not path.is_file()):
        raise Failure(f"Expected a regular file at {path}")
    return workshop.read_text(path)


def describe(common, revision, same_tools, target):
    if revision == target:
        return "Current"
    changed = git(
        common, "diff", "--name-only", "--no-renames", "-z", revision, target
    ).split(b"\0")[:-1]
    if changed and all(name.lower().endswith(b".md") for name in changed):
        return "Documentation only"
    if same_tools:
        if WORKFLOW.encode() in changed:
            return "Shared workflow changed"
        return "Tool checksums unchanged"
    return "Tools changed"


def published_launcher(common, revision, contents):
    """A pin-only update may leave an older official launcher in the mod."""
    path = "Tests/Release/bootstrap.py"
    history = git_text(
        common,
        "log",
        "--first-parent",
        "--no-renames",
        "--diff-filter=AM",
        "--format=%H",
        revision,
        "--",
        path,
    )
    return any(
        git(common, "show", f"{commit}:{path}") == contents
        for commit in history.splitlines()
    )


def launcher_change(root, common, revision, new):
    """Install a missing launcher or refresh an unmodified copy of a published one."""
    path = root / "Tests/run.py"
    if path.resolve() != path or (path.exists() and not path.is_file()):
        raise Failure(f"Expected a regular file at {path}")
    old = workshop.read_text(path)
    if old == new:
        return None
    if git(root, "status", "--porcelain", "--", "Tests/run.py"):
        raise Failure(f"Local changes to {path}")
    if old is not None and (
        not revision or not published_launcher(common, revision, old.encode())
    ):
        raise Failure(f"Refusing to overwrite a custom launcher at {path}")
    return path, old, new


def local_copy(root, name):
    """Never follow a link in a local MSBuild file or one of its parents."""
    path = root / name
    if path.resolve() != path or (path.exists() and not path.is_file()):
        raise Failure(f"Expected a regular file at {path}")
    return workshop.read_text(path)


def check_build_files(root, project):
    """Check the offline copies a project uses. Return whether it deploys directly."""
    xml = release.parse_xml(project.read_bytes())
    if xml is None:
        raise Failure(f"{project} isn't valid XML")
    imports = [
        entry.get("Project", "").replace("\\", "/") for entry in xml.iter("Import")
    ]

    def imported(name):
        if local_copy(root, name) is None and not any(
            Path(item).name == Path(name).name for item in imports
        ):
            return False
        if not any(
            (project.parent / item).resolve() == root / name for item in imports
        ):
            raise Failure(f"{project} must import {name}")
        return True

    files = BUILD_FILES.copy() if imported(BUILD) else {}
    direct = imported(DEPLOY)
    if direct:
        files[DEPLOY] = DEPLOY
    for name, source in files.items():
        if local_copy(root, name) != (release.COMMON.parent / source).read_text(
            encoding="utf-8"
        ):
            raise Failure(
                f"{name} is missing or differs from rimworld-common. Check the pin and restore the shared file"
            )
    return direct


def build_changes(root, common, revision, sources, update):
    """Opt in to the build and deployment files separately. Preserve any custom versions."""
    files = {}
    for name in (BUILD, DEPLOY):
        if local_copy(root, name) is not None or git(root, "ls-files", "--", name):
            files.update(BUILD_FILES if name == BUILD else {DEPLOY: DEPLOY})
    for name, source in files.items():
        old = local_copy(root, name)
        if old == sources[source]:
            continue
        path = root / name
        kind = "deploy target" if name == DEPLOY else "build file"
        if update:
            if git(root, "status", "--porcelain", "--", name):
                raise Failure(f"Local changes to {path}")
            if (
                not revision
                or not git(common, "ls-tree", revision, "--", source)
                or git(common, "show", f"{revision}:{source}").decode() != old
            ):
                raise Failure(f"Refusing to overwrite a custom {kind} at {path}")
        yield kind, (path, old, sources[source])


def workflow_calls(root):
    """The mod's workflow files that call the shared workflow, with their text and the commits they name."""
    folder = root / ".github/workflows"
    for path in sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")]):
        text = workshop.read_text(path)
        commits = {match[2] for match in CALL.finditer(text or "")}
        if not commits:
            continue
        if path.resolve() != path:
            raise Failure(f"Expected a regular file at {path}")
        if not all(re.fullmatch("[a-f0-9]{40}", commit) for commit in commits):
            raise Failure(f"Expected a full common commit after {WORKFLOW}@ in {path}")
        yield path, text, commits


def main(argv, repo=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("status", "update"))
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--repo", action="append", type=Path, help="mod root (repeatable)"
    )
    group.add_argument("--all", action="store_true", help="all adjacent pinned mods")
    parser.add_argument("--dry-run", action="store_true", help="preview an update")
    parser.add_argument(
        "--bootstrap", action="store_true", help="also install or refresh Tests/run.py"
    )
    args = parser.parse_args(argv)
    update = args.action == "update"
    if repo and args.all:
        parser.error("choose either --repo or --all")
    if not update and (args.dry_run or args.bootstrap):
        parser.error("--dry-run and --bootstrap apply to pins update")
    roots = ([repo] if repo else []) + (args.repo or [])
    if update and not (roots or args.all):
        parser.error("pins update requires --repo PATH or --all")

    common = release.COMMON.parent
    target = git_text(common, "rev-parse", "--verify", "HEAD^{commit}")
    expected = committed_pin(common, target)
    launcher_source = git(common, "show", f"{target}:Tests/Release/bootstrap.py")
    sources = {
        source: git(common, "show", f"{target}:{source}").decode()
        for source in (DEPLOY, *BUILD_FILES.values())
    }
    if update and release.fingerprint() != expected:
        raise Failure("The common checkout differs from its committed tools")
    if not update and git(common, "status", "--porcelain", "--", "Tests"):
        say("Comparing committed tools only. Tests/ has local changes")
    if not roots:
        roots = list(siblings(common, update))
    if not roots:
        raise Failure("No adjacent mod checkouts found. Use --repo PATH")

    roots = list(dict.fromkeys(p.resolve() for p in roots))
    width = max(len(root.name) for root in roots)
    say(f"{'Mod':<{width}}  Pinned   Common HEAD  Status")
    known = {target: expected}
    changes = []
    errors = False
    launchers = []
    targets = []
    builds = []
    workflows = []
    for root in roots:
        short = "-"
        try:
            pin = read_pin(root)
            revision = None
            state = "Missing pin"
            if pin is not None:
                revision = bootstrap.pin_revision(pin.encode())
                short = revision[:7]
                if revision not in known:
                    known[revision] = committed_pin(common, revision)
                if known[revision] != pin:
                    raise Failure(f"{LOCK} differs from the committed checksums")
                same = pin.partition("\n")[2] == expected.partition("\n")[2]
                state = describe(common, revision, same, target)
            if update and pin != expected:
                if git(root, "status", "--porcelain", "--", LOCK):
                    raise Failure(f"Local changes to {LOCK}, leaving it untouched")
                changes.append((root / LOCK, pin, expected))
            for kind, change in build_changes(root, common, revision, sources, update):
                state += f", {kind} differs ({change[0].relative_to(root)})"
                if update:
                    if kind == "deploy target":
                        targets.append(change)
                    else:
                        builds.append(change)
            for path, text, commits in workflow_calls(root):
                if revision and commits != {revision}:
                    state += f", {path.name} names another commit"
                if update and commits != {target}:
                    # Change only the commit, so local edits to the workflow stay.
                    new = CALL.sub(rf"\g<1>{target}", text)
                    workflows.append((path, text, new))
            if args.bootstrap:
                if change := launcher_change(
                    root, common, revision, launcher_source.decode()
                ):
                    launchers.append(change)
                    state += ", refresh launcher"
            else:
                launcher = root / "Tests/run.py"
                if not launcher.is_file():
                    state += ", missing launcher"
                elif launcher.is_symlink() or launcher.read_bytes() != launcher_source:
                    state += ", launcher differs"
        except (Failure, OSError, ValueError) as exc:
            state = f"ERROR: {exc}"
            errors = True
        say(f"{root.name:<{width}}  {short:7}  {target[:7]}      {state}")
    if errors:
        raise Failure("Check the errors above. No pins changed")
    if update:
        count = f"{len(changes)} pin(s), {len(workflows)} workflow(s) and {len(launchers)} launcher(s)"
        if targets:
            count += f", {len(targets)} deploy target(s)"
        if builds:
            count += f", {len(builds)} build file(s)"
        if args.dry_run:
            say(f"Would update {count}")
        else:
            workshop.replace_files(changes + workflows + launchers + targets + builds)
            say(f"Updated {count}. Review the changes before committing")
    return 0
