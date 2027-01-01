"""Copy this file unchanged to a mod's Tests/run.py. Requires Python 3.14 or later and Git."""

import contextlib
import hashlib
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

REMOTE = "https://github.com/githubcreaker/rimworld-common.git"
LOCK = "Tests/Release/common.sha256"
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
STOP_CODES = {128 + sig for sig in STOP_SIGNALS}
# Git sets these for hooks and `git rebase --exec`. They override `git -C`, so
# commands meant for a temporary clone would change the author's repository.
GIT_LOCATION = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
)


def require_python():
    """Check the interpreter before reading a pin or fetching tools."""
    if sys.version_info < (3, 14):  # noqa: UP036 - report an unsupported interpreter
        print(
            f"RimWorld tools require Python 3.14 or later. Running {sys.version.split()[0]}.",
            file=sys.stderr,
        )
        sys.exit(2)


def leave_git_hook():
    """Find each repository by its folder, even when a Git hook runs this tool."""
    for name in GIT_LOCATION:
        os.environ.pop(name, None)


class Stopped(KeyboardInterrupt):
    """SIGTERM or SIGHUP, given as its argument, taken as an interruption like Ctrl-C."""


def heeded():
    """The stop signals to handle. `nohup` ignores SIGHUP, so that closing the terminal doesn't end the command."""
    return [
        sig
        for sig in STOP_SIGNALS
        if sig != signal.SIGHUP or signal.getsignal(sig) != signal.SIG_IGN
    ]


@contextlib.contextmanager
def stopping():
    """Raise `Stopped` for SIGTERM and SIGHUP. By default they end Python at once, leaving its temporary folders."""

    def stop(signum, _frame):
        raise Stopped(signum)

    old = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for sig in heeded():
                if sig != signal.SIGINT:
                    old[sig] = signal.signal(sig, stop)
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def stop_code(error):
    """The exit code for an interruption, as a shell gives it."""
    return 128 + (error.args[0] if isinstance(error, Stopped) else signal.SIGINT)


def run_tool(command, *, cwd=None, env=None, log=None):
    """Forward the first stop request and wait for the tool to undo its changes."""
    child = None
    requested = None
    sent = False

    def forward():
        nonlocal sent
        if child is not None and requested is not None and not sent:
            sent = True
            # `Popen.wait` can hold its own lock when a signal arrives. Avoid
            # calling `poll` or `send_signal` from inside that signal handler.
            try:
                os.killpg(child.pid, requested)
            except (ProcessLookupError, PermissionError):  # fmt: skip
                # The child exited before the request reached it. macOS refuses
                # to signal a group whose processes have all exited.
                pass

    def stop(signum, _frame):
        nonlocal requested
        if requested is None:
            requested = signum
            forward()

    # Separate groups keep a terminal Ctrl-C from reaching the child twice.
    # Keep these handlers installed through the last log line and the wait.
    old = {sig: signal.signal(sig, stop) for sig in heeded()}
    try:
        with subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            start_new_session=True,
            stdout=subprocess.PIPE if log is not None else None,
            stderr=subprocess.STDOUT if log is not None else None,
            text=True,
            errors="replace",
        ) as child:
            forward()  # A request may have arrived during process creation.
            if log is not None:
                assert child.stdout is not None
                for line in child.stdout:
                    log.write(line)
                    # The terminal may have closed. Keep reading, so that the
                    # tool can finish undoing its changes.
                    with contextlib.suppress(OSError):
                        sys.stdout.write(line)
                        sys.stdout.flush()
            status = child.wait()
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    if requested is not None:
        return 128 + requested
    return 128 - status if status < 0 else status


def cache_root():
    if path := os.environ.get("RIMWORLD_COMMON_CACHE"):
        return Path(path).expanduser().absolute()
    if sys.platform == "darwin":
        base = Path.home() / "Library/Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "rimworld-common"


def tool_file(path):
    suffixes = (".py", ".sh", ".targets", ".cs")
    return path.suffix in suffixes and not path.name.startswith(("test_", "__"))


FOLDERS = (".", "Release", "InGame", "Deploy")


def common_hashes(tests):
    return {
        path.relative_to(tests).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for folder in FOLDERS
        for path in sorted((tests / folder).iterdir())
        if tool_file(path)
    }


def pin_text(revision, hashes):
    return f"# commit {revision}\n" + "".join(
        f"{hashes[name]}  {name}\n" for name in sorted(hashes)
    )


def pin_revision(pin):
    header = re.fullmatch(rb"# commit ([0-9a-f]{40})", pin.partition(b"\n")[0])
    if not header:
        raise ValueError(f"Invalid commit header in {LOCK}")
    return header[1].decode("ascii")


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args])


def has_commit(common, revision):
    return (common / ".git").exists() and subprocess.run(
        ["git", "-C", common, "cat-file", "-e", f"{revision}^{{commit}}"],
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0


def cached_checkout(cache, revision, source, verify):
    """Publish only complete checkouts and verify the winner of a concurrent fetch."""
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = cache / revision
    if not os.path.lexists(target):
        with tempfile.TemporaryDirectory(dir=cache) as temp:
            staged = Path(temp) / "checkout"
            staged.mkdir()
            git(staged, "init", "--quiet")
            cwd, repo = source()
            # Do not store credentials in the cache or include them in diagnostics.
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
                        repo,
                        revision,
                    ],
                    cwd=cwd,
                    env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
                    check=False,
                    capture_output=True,
                    timeout=120,
                )
            except subprocess.TimeoutExpired:
                raise RuntimeError(
                    "Timed out fetching the pinned common commit"
                ) from None
            if result.returncode:
                raise RuntimeError(
                    f"Cannot fetch rimworld-common {revision}. Check the repository and network connection"
                )
            git(staged, "checkout", "--quiet", "--detach", revision)
            verify(staged, cached=False)
            try:
                staged.rename(target)
            except OSError:
                if not os.path.lexists(target):
                    raise
    verify(target, cached=True)
    return target


def verified_tools(root, pin, *, cached):
    """Verify the full pin with this trusted script before running any downloaded code."""
    if any(
        p.is_symlink() or not p.is_dir() for p in (root, root / ".git", root / "Tests")
    ):
        raise ValueError(f"Invalid common checkout at {root}")
    revision = git(root, "rev-parse", "HEAD").decode().strip()
    if revision != pin_revision(pin) or git(root, "diff", "--name-only", "HEAD"):
        raise ValueError(f"Wrong revision or local changes at {root}")
    extra = git(root, "ls-files", "--others", "-z").split(b"\0")
    if any(
        name and not (cached and b"/__pycache__/" in name and name.endswith(b".pyc"))
        for name in extra
    ):
        raise ValueError(f"Unexpected files in {root}")
    if pin_text(revision, common_hashes(root / "Tests")).encode() != pin:
        raise ValueError(f"{LOCK} differs from the shared tools at {revision}")


def main(mod, args):
    require_python()
    leave_git_hook()
    common = mod.parent / "rimworld-common"
    if not args or args[0] in ("-h", "--help"):
        print(
            "Usage: python3 Tests/run.py [--dev] COMMAND [ARGS ...]\n"
            "Use the verified pin by default. --dev uses ../rimworld-common directly.\n"
            "Commands: validate, xml, vale, test-vale, analyze, test-properties, "
            "game, workshop, deploy, test-deploy, test-runner, release"
        )
        return 0

    def run(root, argv):
        tool = [sys.executable, "-I", "-B", root / "Tests/run.py"]
        # Vale takes paths relative to the caller, even from a subfolder.
        if argv[:1] == ["vale"]:
            return run_tool([*tool, "--repo", mod, *argv])
        return run_tool([*tool, *argv], cwd=mod)

    if args[0] == "--dev":
        if not (common / "Tests/run.py").is_file():
            raise FileNotFoundError(f"--dev requires a checkout at {common}")
        return run(common, args[1:])

    path = mod / LOCK
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Expected a regular file at {path}")
    pin = path.read_bytes()
    revision = pin_revision(pin)

    def source():
        return mod, common if has_commit(common, revision) else REMOTE

    def verify(root, *, cached):
        verified_tools(root, pin, cached=cached)

    target = cached_checkout(cache_root(), revision, source, verify)
    # A clean clone excludes stale bytecode and isolates nested game commands.
    with tempfile.TemporaryDirectory(prefix="rimworld-common-") as folder:
        root = Path(folder) / "common"
        # Historical release commands can also resolve older commits from the
        # neighboring Git object store, even when this cached clone is shallow.
        reference = (
            ["--reference-if-able", common] if (common / ".git").exists() else []
        )
        git(
            mod,
            "-c",
            "advice.detachedHead=false",
            "clone",
            "--quiet",
            "--no-hardlinks",
            *reference,
            "--",
            target,
            root,
        )
        # Historical releases may select a different pin from the mod's history.
        git(root, "remote", "set-url", "origin", REMOTE)
        verify(root, cached=False)
        return run(root, args)


if __name__ == "__main__":
    try:
        with stopping():
            sys.exit(main(Path(__file__).resolve().parents[1], sys.argv[1:]))
    except KeyboardInterrupt as stop:
        sys.exit(stop_code(stop))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Cannot start rimworld-common: {error}", file=sys.stderr)
        sys.exit(1 if isinstance(error, ValueError) else 2)
