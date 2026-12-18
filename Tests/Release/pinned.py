"""Select the release tools from the mod source being checked, without switching branches."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import release
from release import LOCK, Failure, git, git_text, say


class Unavailable(Failure):
    """The launcher could not obtain the requested commit to check it."""


def selected_pin(root, args):
    """The report identifies a mod commit. Only that commit can identify its tools."""
    if args.command == "verify":
        try:
            report = json.loads(release.read_file(args.report, "the report"))
        except ValueError:
            return None  # Let verify diagnose an invalid report.
        if isinstance(report, dict) and report.get("snapshot") is True:
            # Snapshot commits exist only inside the qualification workspace.
            # They can never be published, even if their object still exists.
            raise Failure(
                "Cannot verify a working-tree snapshot. Qualify a committed revision"
            )
        commit = report.get("commit") if isinstance(report, dict) else None
        if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
            raise Failure(f"{args.report} does not name a full mod commit")
    elif args.worktree:
        path = root / LOCK
        if path.is_symlink() or path.resolve() != path:
            raise Failure(f"Refusing a linked {LOCK}")
        if not path.exists() or not git(
            root, "ls-files", "--cached", "--others", "--exclude-standard", "--", LOCK
        ):
            return None
        if not path.is_file():
            raise Failure(f"{LOCK} must be a regular file")
        return release.read_file(path, LOCK)
    else:
        commit = git_text(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{args.commit}^{{commit}}",
        )
        args.commit = commit
    entry = git(root, "ls-tree", commit, "--", LOCK)
    if not entry:
        return None
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise Failure(f"{LOCK} must be a regular file at {commit}")
    return git(root, "show", f"{commit}:{LOCK}")


def cache_root():
    if path := os.environ.get("RIMWORLD_COMMON_CACHE"):
        return Path(path).expanduser().absolute()
    if sys.platform == "darwin":
        base = Path.home() / "Library/Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "rimworld-common"


def verify_checkout(root, pin, *, cached=False):
    """Check the detached checkout before importing or executing anything in it."""
    if (
        root.is_symlink()
        or (root / "Tests").is_symlink()
        or not (root / ".git").is_dir()
        or (root / ".git").is_symlink()
    ):
        raise Failure(f"Invalid cached checkout at {root}")
    # Older qualifications wrote bytecode into the cache. A clean execution
    # checkout never inherits it. Reject every untracked file there.
    unexpected = git(root, "ls-files", "--others", "-z", "--", "Tests").split(b"\0")
    if any(
        name and not (cached and b"/__pycache__/" in name and name.endswith(b".pyc"))
        for name in unexpected
    ):
        raise Failure(f"Unexpected files under {root}/Tests")
    if release.fingerprint(root / "Tests").encode() != pin:
        raise Failure(f"{LOCK} differs from the shared tools at {root}")


def fetch(staged, revision):
    """Fetch only into the cache. The pin supplies a commit, never a Git URL."""
    common = release.COMMON.parent
    local = subprocess.run(
        ["git", "-C", common, "cat-file", "-e", f"{revision}^{{commit}}"],
        stderr=subprocess.DEVNULL,
        check=False,
    )
    source = (
        str(common)
        if local.returncode == 0
        else git_text(common, "remote", "get-url", "origin")
    )
    # Resolve relative remotes beside the common checkout. Keep credentials
    # out of diagnostics and FETCH_HEAD when the remote is a URL.
    try:
        result = subprocess.run(
            [
                "git",
                "--git-dir",
                staged / ".git",
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-write-fetch-head",
                "--depth=1",
                "--",
                source,
                revision,
            ],
            cwd=common,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
            check=False,
            capture_output=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        raise Unavailable("Timed out fetching the pinned common commit") from None
    if result.returncode:
        raise Unavailable(
            "Cannot fetch the pinned common commit. Check rimworld-common's origin and revision"
        )


def checkout(revision, pin):
    cache = cache_root()
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = cache / revision
    if not os.path.lexists(target):
        with tempfile.TemporaryDirectory(dir=cache) as temp:
            staged = Path(temp) / "checkout"
            staged.mkdir()
            git(staged, "init", "--quiet")
            fetch(staged, revision)
            git(staged, "checkout", "--quiet", "--detach", revision)
            verify_checkout(staged, pin)
            try:
                staged.rename(target)
            except OSError:
                # Another launcher may have published this revision first.
                if not os.path.lexists(target):
                    raise
    verify_checkout(target, pin, cached=True)
    return target


def child_argv(args, argv):
    if args.command == "verify" or args.worktree:
        return argv
    # Replace branch names with the resolved mod commit, including --commit=REV
    # and any abbreviations accepted by the release parser.
    selector = argparse.ArgumentParser(add_help=False)
    selector.add_argument("--commit")
    _, rest = selector.parse_known_args(argv)
    return [*rest, "--commit", args.commit]


def launch(args, argv):
    """Return None to continue here, or the pinned command's exit status."""
    root = release.repository_root()
    pin = selected_pin(root, args)
    if pin is None:
        return None  # Unpinned development checks cannot qualify for publication.
    header = re.fullmatch(rb"# commit ([0-9a-f]{40})", pin.partition(b"\n")[0])
    if not header:
        say(f"PROBLEM {LOCK} differs from the shared tools: invalid commit header")
        return 1
    revision = header[1].decode("ascii")
    local = False
    if release.common_revision() == revision:
        try:
            current = release.fingerprint().encode()
        except Failure:
            pass  # A working checkout may have edits. Use a clean copy instead.
        else:
            if current != pin:
                say(f"PROBLEM {LOCK} differs from the shared tools at {revision}")
                return 1
            if args.command != "qualify":
                return None
            local = True
    try:
        target = release.COMMON.parent if local else checkout(revision, pin)
        # -B still reads bytecode and a nested -I runner ignores PYTHON*
        # variables. Run only committed files, even for older pinned runners.
        with tempfile.TemporaryDirectory(prefix="rimworld-common-") as temp:
            tools = release.clone(target, revision, Path(temp) / "common").dir
            verify_checkout(tools, pin)
            say(f"Using pinned rimworld-common {revision} from {target}")
            # A matching checkout is still mutable during a long qualification.
            # Enter this revision's verified release module once, without
            # recursively launching more clones. Older pins own their dispatch.
            command = [sys.executable, "-I", "-B"]
            if local:
                command.append(str(tools / "Tests/Release/release.py"))
            else:
                command.extend([str(tools / "Tests/run.py"), "release"])
            return subprocess.call([*command, *child_argv(args, argv)])
    except Unavailable as exc:
        raise Failure(f"Cannot use {LOCK} revision {revision}: {exc}") from None
    except (OSError, Failure) as exc:
        say(f"PROBLEM Cannot use {LOCK} revision {revision}: {exc}")
        return 1
