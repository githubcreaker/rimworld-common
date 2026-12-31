#!/usr/bin/env python3
"""Keeps the Steam Workshop mods a RimWorld mod's in-game tests load in step: the groups of tests in release.toml,
the list of the versions last tested, and the Steam subscriptions the mods come from. RELEASE.md here says how; the
settings are release.toml's tests.groups, tests.base_mods and tests.tested_mods, plus runner.toml's [workshop].

From the repository root, with Python 3.14 or later and nothing to install:

    python3 -I Tests/run.py workshop inventory [--offline]
    python3 -I Tests/run.py workshop status [--mod DIR ...] [--base DIR ...] [--groups]
    python3 -I Tests/run.py workshop add ITEM --group NAME [--config NAME ...]
    python3 -I Tests/run.py workshop remove ITEM [--group NAME] [--keep-subscribed]
    python3 -I Tests/run.py workshop subscribe ITEM ... [--timeout SECONDS]
    python3 -I Tests/run.py workshop unsubscribe ITEM ... [--timeout SECONDS]

and, for a test runner:

    python3 -I Tests/run.py workshop list --out FILE [--mod DIR ...] [--base DIR ...] [--groups]
    python3 -I Tests/run.py workshop record --results DIR
    python3 -I Tests/run.py workshop differ FILE
    python3 -I Tests/run.py workshop sum DIR
    python3 -I Tests/run.py workshop game

inventory lists all RimWorld subscriptions of the signed-in Steam account as TSV. It works without a mod checkout.
With --offline it reads the subscriptions recorded in the local Steam library instead.

status compares the game, base mods, scenario mods and every group's mods with the versions last tested.
With --mod or --base it checks the game and the specified folders. Add --groups to include the configured mods too.
It warns when another subscribed item has the same package ID as a listed mod. A --base folder takes the place
of the base mod with its package ID.

add subscribes to a Workshop item and its dependencies, waits for Steam to download them, and adds them to a group.
remove takes an item out of the groups, and, when no group loads it any more, out of the list of the versions tested and
out of the subscriptions. subscribe and unsubscribe change only the subscriptions, through the Steam client, which must
be running and signed in, as the game's own library does it: Steam shows the game as running meanwhile.

list prints and writes the list of the game and the mods a run starts with, each with how it compares with the version
last tested, and differ names those of a list that call for a warning. record writes the versions a run that passed
tested into the list of the versions last tested: the game and each mod from Steam its launches loaded, unless the
runner marked it as changed during the run. sum gives a mod folder's SHA-256 as the lists give it, and game the game's
line.
"""

import argparse
import contextlib
import ctypes
import datetime
import difflib
import json
import os
import re
import shlex
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

# Direct invocations also need the shared planner for dependency checks.
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "InGame")]
# Load `release` before `tomllib` so older Python versions get the upgrade message.
import release  # noqa: I001
import bootstrap
from release import Failure, folder_sum, say

import tomllib

APP_ID = 294100
GAME_ID = "ludeon.rimworld"
GAME_SOURCE = f"steam {APP_ID}"
MOD_FIELDS = release.MOD_FIELDS
MOD_HEADER = "\t".join(MOD_FIELDS)
LIST_HEADER = MOD_HEADER + "\tstatus"
# The status a runner gives a mod in its list when the version its launches loaded isn't the one listed, as when
# Steam updated it during the run: record leaves it out.
CHANGED_IN_RUN = release.CHANGED_IN_RUN
STEAM_DEFAULT = Path.home() / "Library/Application Support/Steam/steamapps"


# ----- Where things are


@dataclass(frozen=True)
class Places:
    """The game's folder, and Steam's records of the game and of the Workshop items, as the runner finds them."""

    rimworld: Path
    game_acf: (
        Path | None
    )  # Steam's record of the game, when the game is in a Steam library
    workshop: Path  # the Workshop's folder of RimWorld's items
    workshop_acf: Path  # Steam's record of them

    @property
    def app(self):
        return release.app_dir(self.rimworld)

    @property
    def managed(self):
        return release.managed_dir(self.rimworld)


def absolute(path):
    """A path made absolute, without ./, ../ or repeated and trailing slashes, as the runner's own helper gives it."""
    return Path(os.path.abspath(path))


def places(environ=None):
    """Where things are: RIMWORLD_DIR and WORKSHOP_DIR, or Steam's places on macOS."""
    environ = os.environ if environ is None else environ
    rimworld = absolute(
        environ.get("RIMWORLD_DIR") or STEAM_DEFAULT / "common/RimWorld"
    )
    game_acf = None
    steamapps = STEAM_DEFAULT
    if (
        rimworld.name == "RimWorld"
        and rimworld.parent.name == "common"
        and rimworld.parent.parent.name == "steamapps"
    ):
        steamapps = rimworld.parent.parent
        game_acf = steamapps / f"appmanifest_{APP_ID}.acf"
    workshop = absolute(
        environ.get("WORKSHOP_DIR") or steamapps / f"workshop/content/{APP_ID}"
    )
    base = str(workshop).removesuffix(f"/content/{APP_ID}")
    return Places(
        rimworld, game_acf, workshop, Path(base) / f"appworkshop_{APP_ID}.acf"
    )


# ----- Steam's records


def parse_vdf(text):
    """Steam's KeyValues text, as in its .acf files: nested tables of strings. A key given twice keeps its last value."""
    root, stack, key = {}, [], None
    stack.append(root)
    for token in re.finditer(r'"((?:[^"\\]|\\.)*)"|([{}])', text):
        if token.group(2) == "{":
            if key is None:
                raise ValueError("a block with no name")
            child = {}
            stack[-1][key] = child
            stack.append(child)
            key = None
        elif token.group(2) == "}":
            if len(stack) == 1:
                raise ValueError("a } with no block to close")
            if key is not None:
                raise ValueError("a key with no value")
            stack.pop()
            key = None
        else:
            value = re.sub(
                r"\\(.)",
                lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)),
                token.group(1),
            )
            if key is None:
                key = value
            else:
                stack[-1][key] = value
                key = None
    if len(stack) != 1 or key is not None:
        raise ValueError("an incomplete Steam record")
    return root


def read_vdf(path):
    """A record of Steam's, or an empty one where it is missing or unreadable, which tells nothing."""
    try:
        return parse_vdf(Path(path).read_text(encoding="utf-8", errors="replace"))
    # Keep the parentheses so older interpreters can reach the version check.
    except (OSError, ValueError):  # fmt: skip
        return {}


def table(parent, *keys):
    for key in keys:
        parent = parent.get(key) if isinstance(parent, dict) else None
    return parent if isinstance(parent, dict) else {}


def value(parent, key):
    found = parent.get(key)
    return found if isinstance(found, str) and found else None


@dataclass(frozen=True)
class ItemRecord:
    """What Steam's record says of a Workshop item: the installed version's content manifest ID and when its maker
    published it, and the newest version's manifest ID, which differs while Steam has an update it hasn't downloaded
    yet, as it downloads them only while the game isn't running."""

    manifest: str | None = None
    published: str | None = None
    latest: str | None = None


def item_record(record, item):
    workshop = table(record, "AppWorkshop")
    installed = table(workshop, "WorkshopItemsInstalled", item)
    details = table(workshop, "WorkshopItemDetails", item)
    return ItemRecord(
        value(installed, "manifest"),
        value(installed, "timeupdated"),
        value(details, "latest_manifest"),
    )


def utc_time(seconds, fmt="%Y-%m-%d %H:%M"):
    """Format a time in seconds since 1970 in UTC. Leave unknown or out-of-range times blank."""
    if not seconds or not re.fullmatch(r"[0-9]+", seconds):
        return ""
    try:
        return datetime.datetime.fromtimestamp(int(seconds), datetime.UTC).strftime(fmt)
    except (OSError, OverflowError, ValueError):  # fmt: skip
        return ""


# ----- The lines of the lists


def metadata(folder, filename):
    """An XML document from the mod's About folder, or None if it can't be read."""
    try:
        return release.parse_xml((Path(folder) / "About" / filename).read_bytes())
    except OSError:
        return None


def about(folder):
    """A mod's About.xml, or None where it is missing or isn't a mod's."""
    root = metadata(folder, "About.xml")
    return root if root is not None and root.tag == "ModMetaData" else None


def text_of(root, tag):
    """An element's whole text, empty where there is none, as returned by `string()` in `xmllint`."""
    element = root.find(tag) if root is not None else None
    return "" if element is None else "".join(element.itertext())


def game_version(places):
    """The game's version, the first line of its Version.txt, without carriage returns and tabs."""
    try:
        lines = (
            (places.app / "Version.txt")
            .read_text(encoding="utf-8", errors="replace")
            .split("\n")
        )
    except OSError:
        return ""
    return lines[0].replace("\r", "").replace("\t", "")


def game_line(places):
    """The list's line for the game: its version, when Steam installed it, its build ID and the SHA-256 of its
    `Assembly-CSharp.dll`."""
    build = updated = ""
    if places.game_acf is not None:
        try:
            text = places.game_acf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if found := re.search(r'"buildid"\s+"([^"]*)"', text):
            build = found.group(1)
        if found := re.search(r'"LastUpdated"\s+"([^"]*)"', text):
            updated = utc_time(found.group(1))
    dll = places.managed / "Assembly-CSharp.dll"
    try:
        digest = release.sha256(dll.read_bytes())
    except OSError:
        digest = ""
    return (GAME_ID, GAME_SOURCE, game_version(places), updated, build, digest), False


def mod_line(places, package_id, folder, record=None):
    """The list's line for a mod in a folder, and whether Steam has a newer version of it than the one installed. Its
    source is "workshop <item>" for a folder, its links followed, directly in the Workshop's folder, and otherwise
    "folder <path>", which is listed but never compared or recorded. A mod that isn't installed has only the first two
    fields."""
    folder = absolute(folder)
    workshop = places.workshop.resolve() if places.workshop.is_dir() else None
    item = version = digest = updated = steam = ""
    pending = False
    if folder.is_dir():
        real = folder.resolve()
        if workshop is not None and real.parent == workshop:
            item = real.name
        version = re.sub(r"[\t\r\n]", "", text_of(about(folder), "modVersion"))
        digest = folder_sum(folder)
    elif folder.parent == places.workshop:
        item = folder.name
    source = f"folder {folder}"
    if item:
        source = f"workshop {item}"
        if digest:
            found = item_record(
                read_vdf(places.workshop_acf) if record is None else record, item
            )
            steam = found.manifest or ""
            updated = utc_time(found.published)
            pending = found.latest is not None and found.latest != found.manifest
    return (package_id, source, version, updated, steam, digest), pending


def read_text(path):
    """A file's text, or None where it is missing."""
    try:
        return release.decoded(Path(path).read_bytes(), path)
    except FileNotFoundError:
        return None


def parse_rows(text, header, name):
    """A tab-separated list's lines after its header, each padded to the header's fields."""
    lines = text.split("\n")
    if lines[0].rstrip("\r") != header:
        raise Failure(f"{name} doesn't start with the header {header!r}")
    width = header.count("\t") + 1
    return [
        (row + [""] * width)[:width]
        for row in (line.rstrip("\r").split("\t") for line in lines[1:] if line)
    ]


def read_rows(path, header):
    """A tab-separated list's lines after its header, each padded to the header's fields; none where it is missing."""
    text = read_text(path)
    return None if text is None else parse_rows(text, header, path)


def tested_text(lines):
    return MOD_HEADER + "\n" + "".join("\t".join(line) + "\n" for line in lines)


def tested_row(rows, package_id, source):
    """The tested list's line for a package ID, case ignored, from a source: two Workshop items can share a package
    ID, as a mod and another maker's port of it do, and each has a line of its own."""
    for row in rows or ():
        if row[0].lower() == package_id.lower() and row[1] == source:
            return row
    return None


def mod_status(line, pending, rows, tested_name):
    """How a line compares with the version last tested: "as tested", or what differs."""
    package_id, source, version, updated, steam, digest = line
    if source.startswith("folder "):
        return "not compared, as it isn't from Steam"
    tested = tested_row(rows, package_id, source)
    is_game = package_id.lower() == GAME_ID
    if not digest:
        status = "not installed"
    elif tested is None:
        status = f"new: not in {tested_name}"
    elif digest == tested[5] and (not is_game or steam == tested[4]):
        status = "as tested"
        # Only when Steam's record gives a manifest ID now and gave one then: one missing tells nothing.
        if steam and tested[4] and steam != tested[4]:
            status = "as tested (Steam republished it with the same files)"
    else:
        details = []
        when = "published on Steam"
        if is_game:
            when = "installed by Steam"
            if steam != tested[4]:
                details.append(
                    f"build {tested[4] or 'unknown'} when tested, {steam or 'unknown'} now"
                )
            if digest != tested[5]:
                details.append("its Assembly-CSharp.dll differs")
        else:
            details.append("its files differ")
        if version != tested[2]:
            details.append(
                f"version {tested[2] or 'none'} when tested, {version or 'none'} now"
            )
        if updated != tested[3]:
            details.append(
                f"{when} {updated or 'at an unknown time'}, the tested one {tested[3] or 'at an unknown time'}"
            )
        status = "changed since tested: " + "; ".join(details)
    if pending:
        status += "; Steam has a newer version it hasn't downloaded yet"
    return status


def warns(status):
    """Whether a status calls for a warning: all do but "as tested" and "not compared", and any with an update Steam
    hasn't downloaded yet."""
    if status.endswith("hasn't downloaded yet"):
        return True
    return not status.startswith(("as tested", "not compared"))


# ----- The settings


@dataclass(frozen=True)
class Project:
    root: Path
    settings_path: str  # release.toml, from the root
    text: str
    config: release.Config

    @property
    def tests(self):
        if self.config.tests is None:
            raise Failure(
                f"{self.settings_path} has no [tests]: RELEASE.md says what it holds"
            )
        return self.config.tests

    @property
    def tested_name(self):
        return self.tests.tested_mods or "Tests/InGame/tested-mods.tsv"

    @property
    def profile_path(self):
        return self.root / "Tests/InGame/runner.toml"

    @cached_property
    def profile(self):
        path = self.profile_path
        if not path.is_file():
            if any("{common}" in part for part in self.tests.runner):
                raise Failure(f"missing {path} for the shared runner")
            return {}
        try:
            return tomllib.loads(release.decoded(path.read_bytes(), path))
        except tomllib.TOMLDecodeError as e:
            raise Failure(f"{path}: {e}") from None

    @cached_property
    def scenario_mods(self):
        """Items selected by individual scenarios rather than a whole release group."""
        items = self.profile.get("workshop", {})
        if not isinstance(items, dict):
            raise Failure(f"{self.profile_path}: workshop must be a table")
        mods = []
        for pid, item in items.items():
            if (
                not isinstance(item, str)
                or not release.is_workshop_id(item)
                or release.package_id_problem(pid)
            ):
                raise Failure(
                    f"{self.profile_path}: invalid Workshop mapping {pid} = {item!r}"
                )
            if pid.lower() not in self.tests.runner_mods:
                raise Failure(f"{self.profile_path}: {pid} isn't in tests.runner_mods")
            if any(
                item == m.workshop_id or pid.lower() == m.package_id.lower()
                for m in (
                    *mods,
                    *self.tests.base_mods,
                    *(m for g in self.tests.groups for m in g.mods),
                )
            ):
                raise Failure(
                    f"{self.profile_path}: duplicate Workshop item or package ID for {pid}"
                )
            mods.append(release.Mod(item, pid, pid))
        return tuple(mods)

    @property
    def tested_path(self):
        return self.root / self.tested_name

    def configured_mods(self):
        """Workshop mods from the base list, individual scenarios and every group."""
        return (
            *self.tests.base_mods,
            *self.scenario_mods,
            *(m for g in self.tests.groups for m in g.mods),
        )

    def group_items(self):
        return {m.workshop_id for m in self.configured_mods()}


def project(root=None):
    root = release.repository_root() if root is None else Path(root)
    relative = release.SETTINGS
    path = root / relative
    try:
        text = release.decoded(path.read_bytes(), relative)
    except FileNotFoundError:
        raise Failure(
            f"there is no {relative}; RELEASE.md, beside workshop.py, says what it holds"
        ) from None
    return Project(root, relative, text, release.load_config(text, relative))


def workshop_command(root, *args):
    """Keep advice usable after the launcher's temporary common checkout goes away."""
    here = root / "Tests/run.py"
    if not here.is_file():
        here = release.COMMON / "run.py"
    try:
        shown = here.relative_to(root).as_posix()
    except ValueError:
        shown = str(here)
    return shlex.join(["python3", "-I", shown, "workshop", *args])


def tool_command(proj, *args):
    return workshop_command(proj.root, *args)


# ----- The list of the game and the mods


def entries_of(proj, folders, place, groups=False, bases=()):
    """The mods to list, each with its package ID and folder: those in the folders given, read from their About.xml,
    then, with groups or without any folder, the base, scenario and group mods in the Workshop's folder. Each of
    bases is a base mod's folder, as when the runner loads Harmony from elsewhere: it must have a base mod's package
    ID, and that base mod comes from it. A folder given that isn't there is listed as not installed when it would be a
    Workshop item the settings name. Each once, by package ID and folder, in the order of their package IDs, case
    ignored."""
    tests = proj.tests
    named = {m.workshop_id: m for m in proj.configured_mods()}
    base_ids = {m.package_id.lower(): m for m in tests.base_mods}
    found, replaced = [], set()
    for given, is_base in [(f, False) for f in folders or ()] + [
        (f, True) for f in bases
    ]:
        folder = absolute(given)
        if (
            not folder.is_dir()
            and folder.parent == place.workshop
            and folder.name in named
        ):
            package_id = named[folder.name].package_id
        elif not (folder / "About/About.xml").is_file():
            raise Failure(f"{given} isn't a mod's folder: it has no About/About.xml")
        else:
            package_id = text_of(about(folder), "packageId")
            if problem := release.package_id_problem(package_id):
                raise Failure(f"{given}/About/About.xml gives packageId {package_id!r}, which the game doesn't take: {problem}")  # fmt: skip
        if is_base:
            if package_id.lower() not in base_ids:
                bases_named = (
                    both([m.package_id for m in tests.base_mods])
                    if tests.base_mods
                    else "none"
                )
                raise Failure(
                    f"{given} is {package_id}, not a base mod: tests.base_mods has {bases_named}"
                )
            replaced.add(base_ids[package_id.lower()].workshop_id)
        found.append((package_id, folder))
    if groups or not (folders or bases):
        found += [
            (mod.package_id, place.workshop / item)
            for item, mod in named.items()
            if item not in replaced
        ]
    seen, entries = set(), []
    for package_id, folder in found:
        key = (package_id.lower(), str(folder))
        if key not in seen:
            seen.add(key)
            entries.append((package_id, folder))
    return sorted(
        entries,
        key=lambda e: (
            e[0].lower().encode(),
            f"{e[0].lower()}\t{e[0]}\t{e[1]}".encode(),
        ),
    )


def mod_list(proj, folders, place, groups=False, bases=()):
    """The list as installed now: the game, then the mods, each line with its status."""
    return list_entries(proj, entries_of(proj, folders, place, groups, bases), place)


def list_entries(proj, entries, place):
    rows = read_rows(proj.tested_path, MOD_HEADER)
    record = read_vdf(place.workshop_acf)
    lines = [game_line(place)] + [
        mod_line(place, pid, folder, record) for pid, folder in entries
    ]
    return [
        (line, mod_status(line, pending, rows, proj.tested_name))
        for line, pending in lines
    ], rows is not None


def show_list(proj, listed, exists):
    """Prints the list, and returns the package IDs of the lines that call for a warning."""
    if exists:
        say(
            f"The game and the mods, against the versions last tested, which {proj.tested_name} lists:"
        )
    else:
        say(
            f"The game and the mods ({proj.tested_name}, which lists the versions last tested, isn't there yet:"
            " recording a run that passed writes it):"
        )
    differ = []
    for (package_id, source, version, updated, steam, _), status in listed:
        day = updated[:10]
        if source.startswith("steam "):
            where = (
                "Steam"
                + (f" build {steam}" if steam else "")
                + (f", installed {day}" if day else "")
            )
        elif source.startswith("workshop "):
            where = f"Workshop item {source.removeprefix('workshop ')}" + (
                f", published {day}" if day else ""
            )
        else:
            where = source.removeprefix("folder ")
        say(f"  {package_id} {version or '(no version)'}, {where}: {status}")
        if warns(status):
            differ.append(package_id)
    return differ


def shared_package_ids(listed, place):
    """The package IDs that more than one installed Workshop item has, where one of them is listed, with all those
    items and the listed ones: with more than one subscribed, the game logs an error as it starts, even with none
    active."""
    listed_items = {}
    for (package_id, source, *_), _ in listed:
        if source.startswith("workshop "):
            listed_items.setdefault(package_id.lower(), set()).add(
                source.removeprefix("workshop ")
            )
    return [
        (package_id, items, sorted(listed_items[package_id]))
        for package_id, items in sorted(installed_items(place).items())
        if len(items) > 1 and package_id in listed_items
    ]


def both(items):
    """Items named in a sentence, as "1, 2 and 3"."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def cached_subscriptions(record, path):
    """Items Steam marked as subscribed in this library, possibly by more than one account."""
    app = table(record, "AppWorkshop")
    if value(app, "appid") != str(APP_ID) or not isinstance(
        app.get("WorkshopItemDetails"), dict
    ):
        raise Failure(
            f"Can't read RimWorld subscription details from {path}. Try a live inventory."
        )
    details = table(app, "WorkshopItemDetails")
    installed = table(app, "WorkshopItemsInstalled")
    states = {}
    for item, row in details.items():
        if not isinstance(row, dict) or not release.is_workshop_id(item):
            raise Failure(f"Invalid Workshop item in {path}")
        account = row.get("subscribedby", "0")
        if account == "0":
            continue
        if not isinstance(account, str) or not re.fullmatch(r"[1-9][0-9]*", account):
            raise Failure(
                f"Invalid subscription marker in {path}. Try a live inventory."
            )
        states[item] = ITEM_INSTALLED if item in installed else 0
    if details and not any("subscribedby" in row for row in details.values()):
        raise Failure(f"No subscription markers in {path}. Try a live inventory.")
    return states


def inventory_row(place, record, item, state):
    """Keep one row per subscription even when Steam hasn't installed it or its files are incomplete."""
    folder = place.workshop / item
    info = item_record(record, item) if state & ITEM_INSTALLED else ItemRecord()
    name = package = version = digest = ""
    error = None
    if not state & ITEM_INSTALLED:
        status = "not installed"
    elif not folder.is_dir():
        status = "missing folder"
    else:
        root = about(folder)
        name = text_of(root, "name")
        package = text_of(root, "packageId")
        version = text_of(root, "modVersion").strip()
        if not version:
            manifest = metadata(folder, "Manifest.xml")
            if manifest is not None and manifest.tag == "Manifest":
                version = text_of(manifest, "version")
        status = "installed" if package.strip() else "missing or invalid About.xml"
        try:
            digest = folder_sum(folder, strict=True)
        except OSError as e:
            error = f"Can't hash Workshop item {item}: {e}"
            status = "hash failed"
    if state & ITEM_DOWNLOADING:
        status += ", downloading"
    elif state & (ITEM_NEEDS_UPDATE | ITEM_DOWNLOAD_PENDING) or (
        info.latest and info.manifest and info.latest != info.manifest
    ):
        status += ", update pending"
    updated = utc_time(info.published, "%Y-%m-%dT%H:%M:%SZ")
    return (
        item,
        name,
        package,
        version,
        info.manifest or "",
        updated,
        digest,
        status,
    ), error


def command_inventory(args):
    place = places()
    record = read_vdf(place.workshop_acf)
    if args.offline:
        states = cached_subscriptions(record, place.workshop_acf)
    elif game_running():
        raise Failure(
            "RimWorld is running: quit it first for the live list, or use --offline to read the subscriptions"
            " recorded in this library"
        )
    else:
        with Steam(steam_library(place)) as steam:
            states = steam.subscriptions()
    failed = False
    say(
        "workshop_id\tname\tpackage_id\tversion\tsteam_version\tupdated_utc\tsha256\tstatus"
    )
    for item in sorted(states, key=int):
        row, error = inventory_row(place, record, item, states[item])
        if error:
            print(error, file=sys.stderr)
            failed = True
        say("\t".join(" ".join(field.split()) for field in row))
    return 1 if failed else 0


def command_status(args):
    proj, place = project(), places()
    listed, exists = mod_list(proj, args.mod, place, args.groups, args.base or ())
    return show_status(proj, place, listed, exists)


def show_status(proj, place, listed, exists):
    differ = show_list(proj, listed, exists)
    shared = shared_package_ids(listed, place)
    configured = proj.group_items()
    for package_id, items, listed_items in shared:
        # The items the settings name stay, listed or not: unsubscribe refuses them.
        tested = sorted(set(listed_items) | (set(items) & configured))
        others = [i for i in items if i not in tested]
        advice = f" Unsubscribe from those the tests don't load: {tool_command(proj, 'unsubscribe', *others)}" if others else ""  # fmt: skip
        say(
            f"WARNING: Workshop items {both(items)} are all {package_id}, and the tests load {both(tested)}: with more"
            f" than one subscribed, the game logs an error as it starts, even with none active.{advice}"
        )
    if differ:
        say(f"These differ from the versions last tested: {', '.join(differ)}.")
    return 1 if differ or shared else 0


def command_list(args):
    proj, place = project(), places()
    listed, exists = mod_list(proj, args.mod, place, args.groups, args.base or ())
    show_list(proj, listed, exists)
    out = Path(args.out)
    text = (
        LIST_HEADER
        + "\n"
        + "".join("\t".join(line) + f"\t{status}\n" for line, status in listed)
    )
    try:
        out.write_text(text, encoding="utf-8")
    except OSError as e:
        raise Failure(f"couldn't write {out}: {e}") from None
    return 0


def command_differ(args):
    listed = read_rows(args.list, LIST_HEADER)
    if listed is None:
        raise Failure(f"there is no {args.list}")
    say(", ".join(row[0] for row in listed if warns(row[6])))
    return 0


def command_sum(args):
    if not Path(args.folder).is_dir():
        raise Failure(f"{args.folder} isn't a folder")
    say(folder_sum(args.folder))
    return 0


def command_game(_args):
    line, _ = game_line(places())
    say("\t".join(line))
    return 0


# ----- Recording what a run tested


def order_key(row):
    """The tested list's order: the game first, then the mods by package ID, case ignored, and source."""
    key = "0" if row[0].lower() == GAME_ID else f"1{row[0].lower()} {row[1]}"
    return key.encode(), "\t".join(row).encode()


def record(rows, listed, loaded):
    """The tested list's new lines, and what changed: the run's line for the game and for each mod from Steam that its
    launches loaded, in place of their earlier lines, unless it changed during the run, or another listed copy, from
    Steam or a folder, has its package ID, so that the launches' package IDs don't say which they loaded. The lines of the mods the run didn't load
    stay, as each group tests other mods."""
    new, keys, recorded, added, updated, left_out, ambiguous = (
        [],
        set(),
        [],
        [],
        [],
        [],
        [],
    )
    # Every copy listed with its files counts, a folder's too, though only Steam's are recorded.
    sources = {}
    for row in listed:
        if row[5]:
            sources.setdefault(row[0].lower(), set()).add(row[1])
    for row in listed:
        line, status = tuple(row[:6]), row[6]
        package_id, source = line[0], line[1]
        if not line[5] or source.startswith("folder "):
            continue
        if package_id.lower() != GAME_ID and package_id.lower() not in loaded:
            continue
        if status.startswith(CHANGED_IN_RUN):
            left_out.append(package_id)
            continue
        if len(sources[package_id.lower()]) > 1:
            ambiguous.append(f"{package_id} ({source})")
            continue
        new.append(line)
        recorded.append(package_id)
        # Package ID and source, which together pick a line: the line of another item with this package ID stays.
        keys.add((package_id.lower(), source))
        tested = tested_row(rows, package_id, source)
        if tested is None:
            added.append(package_id)
        elif tuple(tested) != line:
            updated.append(package_id)
    # A Workshop item is one mod: once recorded, its line under an earlier package ID goes.
    items = {source for _, source in keys if source.startswith("workshop ")}
    kept = [
        tuple(r)
        for r in rows or ()
        if (r[0].lower(), r[1]) not in keys and r[1] not in items
    ]
    return (
        sorted(new + kept, key=order_key),
        recorded,
        added,
        updated,
        left_out,
        ambiguous,
    )


def command_record(args):
    return record_results(project(), Path(args.results))


def record_results(proj, results):
    outcomes = read_rows(results / "outcomes.tsv", release.OUTCOMES_HEADER)
    listed = read_rows(results / "mods.tsv", LIST_HEADER)
    if outcomes is None or listed is None:
        raise Failure(
            f"{results} needs both outcomes.tsv and mods.tsv, which a run writes"
        )
    if not outcomes or any(row[2] != "PASSED" for row in outcomes):
        say(f"Nothing recorded: not every launch in {results / 'outcomes.tsv'} passed.")
        return 1
    loaded = {
        m.strip().lower() for row in outcomes for m in row[5].split(",") if m.strip()
    }
    old = read_text(proj.tested_path)
    rows = None if old is None else parse_rows(old, MOD_HEADER, proj.tested_path)
    lines, recorded, added, updated, left_out, ambiguous = record(rows, listed, loaded)
    replace_files([(proj.tested_path, old, tested_text(lines))])
    say(
        f"Recorded as tested in {proj.tested_name}: {', '.join(recorded) or 'nothing'}."
    )
    if added:
        say(f"  New there: {', '.join(added)}.")
    if updated:
        say(f"  At another version than before: {', '.join(updated)}.")
    present = {(line[0].lower(), line[1]) for line in lines}
    renamed = [r[0] for r in rows or () if (r[0].lower(), r[1]) not in present]
    if renamed:
        say(
            f"  Taken out, as their Workshop items have other package IDs now: {', '.join(renamed)}."
        )
    if left_out:
        say(f"  Left out, as they changed during the run: {', '.join(left_out)}.")
    if ambiguous:
        say(
            f"  Left out, as another item listed has the package ID, so the launches don't say which they loaded:"
            f" {', '.join(ambiguous)}."
        )
    return 0


# ----- Steam


(
    ITEM_SUBSCRIBED,
    ITEM_INSTALLED,
    ITEM_NEEDS_UPDATE,
    ITEM_DOWNLOADING,
    ITEM_DOWNLOAD_PENDING,
) = 1, 4, 8, 16, 32
SUBSCRIBE_RESULT, UNSUBSCRIBE_RESULT = (
    1313,
    1315,
)  # their callbacks' IDs, in Steam's remote storage range
RESULT_NAMES = {
    2: "it failed",
    3: "no connection to Steam",
    8: "the item's ID isn't valid",
    9: "there is no such item",
    15: "access denied",
    16: "it timed out",
    20: "Steam's service is unavailable",
    21: "not signed in",
    25: "a limit was reached",
    84: "too many requests: try again later",
}


# Subscribe and unsubscribe requests return a 32-bit result and the item's 64-bit ID, packed to 4 bytes, as
# Steam's library lays it out on macOS and Linux.
CALL_RESULT = struct.Struct("<iQ")


def steam_library(place, environ=None):
    """The game's own copy of Steam's library, or the one STEAM_API_LIB names."""
    environ = os.environ if environ is None else environ
    if given := environ.get("STEAM_API_LIB"):
        return Path(given)
    return place.managed / "libsteam_api.dylib"


@contextlib.contextmanager
def silenced():
    """Sends what Steam's library prints nowhere: as it starts, it names the Steam account signed in, which stays
    private. Its C buffers are emptied before the output goes back, so nothing it printed comes out later."""
    for stream in (sys.stdout, sys.stderr):
        # Steam still has to shut down after the terminal closes.
        with contextlib.suppress(OSError):
            stream.flush()
    libc = ctypes.CDLL(None)
    saved = [os.dup(1), os.dup(2)]
    null = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null, 1)
        os.dup2(null, 2)
        yield
    finally:
        libc.fflush(None)
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in (*saved, null):
            os.close(fd)


# SIGTERM or SIGHUP, taken as an interruption, so that workshop.py puts back what it changed as for Ctrl-C.
Stopped = bootstrap.Stopped
STOPPING = bootstrap.STOP_SIGNALS


@contextlib.contextmanager
def shielded():
    """Holds back SIGINT, SIGTERM and SIGHUP until the block is done, then delivers the first that came, so that a
    change and workshop.py's note of it, as a file moved into place and the list of files to put back, happen
    together. Signals reach Python only in the main thread: elsewhere it holds back nothing."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    held, old = [], {}
    try:
        for signum in STOPPING:
            old[signum] = signal.signal(signum, lambda n, _: held.append(n))
        yield
    finally:
        for signum, handler in old.items():
            signal.signal(signum, handler)
        if held:
            signal.raise_signal(held[0])


def game_running():
    """Whether RimWorld is running, by `pgrep`, which exits with 1 only when it finds none: any other answer stops."""
    try:
        code = subprocess.run(
            ["pgrep", "-x", "RimWorld"], check=False, capture_output=True
        ).returncode
    except OSError as e:
        raise Failure(
            f"couldn't check whether RimWorld is running: pgrep didn't run: {e}"
        ) from None
    if code not in (0, 1):
        raise Failure(
            f"couldn't check whether RimWorld is running (pgrep exited with {code})"
        )
    return code == 0


# Steam documents no limit on how fast a game may change subscriptions, but has a result for "too many requests",
# 84, apart from 25, a limit reached, which may last. So requests go one at a time, SPACING seconds apart, and after
# result 84 the next waits BACKOFF seconds, by how many came in a row: 15, 30, then 60 for each later one.
RATE_LIMITED = 84
SPACING = 2
BACKOFF = (15, 30, 60)
RETRIES = 3  # how many times one change is asked for again after result 84
WORKSHOP_PAGE = "https://steamcommunity.com/sharedfiles/filedetails/?id="


class Throttled(Failure):
    """Steam answered a request with result 84, too many requests, and no retry was left."""


def described(result):
    """Steam's result, in words where workshop.py knows them, and its number."""
    return f"{RESULT_NAMES[result]} (result {result})" if result in RESULT_NAMES else f"Steam answered with result {result}"  # fmt: skip


def own_command(*args):
    """How to run this tool from the current folder, for a message."""
    return workshop_command(Path.cwd().resolve(), *args)


def doing_to(wanted):
    return "subscribing to" if wanted else "unsubscribing from"


def unsubscribe_refusal(item):
    """Why workshop.py unsubscribe would refuse an item, by release.toml as it is now, or None if it would take it."""
    try:
        proj = project()
        used = proj.group_items()
    except (Failure, OSError, ValueError) as e:
        return f"workshop.py unsubscribe won't, as it can't read release.toml's tests ({e})"
    if item in used:
        return f"workshop.py unsubscribe refuses it, as {proj.settings_path}'s tests use it"
    return None


@dataclass
class Request:
    """A change to an item's subscription asked of Steam, outstanding until Steam's state of the item shows it or
    Steam refuses it."""

    wanted: bool  # whether the item is to be subscribed to
    callback: int
    handle: int = 0
    result: int | None = None  # Steam's answer once it came, 0 when it came without one
    undo: bool = False  # whether it puts back a change, for restore()
    waited: bool = False  # whether settle()'s wait for Steam's answer ran out: then Steam's state of the item alone shows it


class Steam:
    """The Steam client, through Steam's library, as the game itself: it changes the subscriptions of whoever is signed
    in to Steam, which downloads and removes the items as it does for the game. Steam answers each request later and
    can apply it later still. So before it asks Steam to change an item's subscription, it notes whether the item was
    subscribed to, and the request as outstanding; it forgets the item once Steam has refused every request for it.
    When the with block it opens ends with an error, interruptions included, it waits a while for any request still
    outstanding, then puts back each subscription Steam has changed, by Steam's own state of the item, and names those
    it couldn't put back or can't tell about. Its requests wait their turn, as pace() says; it knows nothing of another
    invocation of workshop.py, so never run two at once."""

    def __init__(self, library, wait=0.25, clock=time.monotonic, sleep=time.sleep):
        self.library, self.wait, self.clock, self.sleep = (
            Path(library),
            wait,
            clock,
            sleep,
        )
        self.lib = None
        self.before = {}  # item: whether it was subscribed to before the first request to change that
        self.pending = {}  # item: the Request outstanding for it
        self.last_start = None  # when the last request was made
        self.cooldown_until = None  # when Steam may be asked again, after result 84
        self.throttles = 0  # results 84 in a row, until a change is done
        self.carried = set()  # items whose state in Steam showed a request carried out
        self.stop_undoing = False  # whether Steam answered a request putting back a change with result 84
        self.restoring = False  # whether restore() has begun

    def __enter__(self):
        if game_running():
            raise Failure(
                "RimWorld is running: quit it first. Change the subscriptions only between test runs, as Steam"
                " removes an item's files when it's unsubscribed"
            )
        try:
            lib = ctypes.CDLL(str(self.library))
        except OSError as e:
            raise Failure(
                f"couldn't load Steam's library, {self.library}: {e}; give another with STEAM_API_LIB"
            ) from None
        lib.SteamAPI_IsSteamRunning.restype = ctypes.c_bool
        if not lib.SteamAPI_IsSteamRunning():
            raise Failure("Steam isn't running: start it and sign in, then try again")
        os.environ["SteamAppId"] = os.environ["SteamGameId"] = str(APP_ID)
        message = ctypes.create_string_buffer(1024)
        if hasattr(lib, "SteamAPI_InitFlat"):
            lib.SteamAPI_InitFlat.restype = ctypes.c_int
            lib.SteamAPI_InitFlat.argtypes = [ctypes.c_char_p]
            with silenced():
                code = lib.SteamAPI_InitFlat(message)
            if code != 0:
                text = message.value.decode(errors="replace") or f"code {code}"
                raise Failure(
                    f"Steam's library didn't start: {text}; Steam must be running and signed in"
                )
        else:
            lib.SteamAPI_InitSafe.restype = ctypes.c_bool
            with silenced():
                started = lib.SteamAPI_InitSafe()
            if not started:
                raise Failure(
                    "Steam's library didn't start; Steam must be running and signed in"
                )
        self.lib = lib
        try:
            self.ugc = self.interface("SteamAPI_SteamUGC_v", range(30, 13, -1))
            self.utils = self.interface("SteamAPI_SteamUtils_v", range(15, 8, -1))
            self.declare()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    @property
    def api(self) -> ctypes.CDLL:
        assert self.lib is not None, (
            "Steam's library is loaded only inside a with block"
        )
        return self.lib

    def __exit__(self, kind, *_):
        if self.lib is None:
            return False
        try:
            if kind is not None:
                self.restore()
        finally:
            with silenced():
                self.lib.SteamAPI_Shutdown()
            self.lib = None
        return False

    def keep(self):
        """Keeps the changes made so far: leaving the with block with an error no longer puts them back."""
        self.before.clear()
        self.pending.clear()
        self.carried.clear()

    def say(self, text):
        """Prints a message. Once restore() has begun, a closed terminal or pipe no longer stops it."""
        try:
            say(text)
        except OSError:
            if not self.restoring:
                raise

    def restore(self, settle=30):
        """Puts back each subscription changed since its item was noted. First it waits up to settle seconds for each
        request still outstanding, to know what Steam did with it and any pause Steam asked for. Then it takes the
        items in turn, with what Steam has done since, and asks once to put back each one Steam changed, as
        set_subscribed() does with undo; an item whose request is still outstanding has one more turn at the end, and
        is left alone if it still is. Last, with Steam's answers taken in once more, it names those it couldn't put
        back or can't tell about, with Steam's last answer and how to put each back."""
        self.restoring = True
        items, failed, undos, settled, stopped = list(self.before.items()), {}, {}, False, False  # fmt: skip

        def as_it_was(was):
            return (
                "subscribed, as Steam downloads it again" if was else "not subscribed"
            )

        try:
            for item in list(self.pending):
                self.settle(item, settle)
            settled, queue, later = True, list(items), set()
            while queue:
                item, was = queue.pop(0)
                try:
                    self.reconcile()
                    if item not in self.before:
                        continue  # Steam refused every request for it
                    if item in self.pending:
                        if item not in later:
                            later.add(item)
                            queue.append((item, was))
                        continue
                    if self.set_subscribed(item, was, undo=True):
                        self.say(
                            f"Put Workshop item {item} back as it was: {as_it_was(was)}."
                        )
                except (Failure, OSError) as e:
                    failed[item] = str(e)
                    if (request := self.pending.get(item)) is not None and request.undo:
                        undos[item] = request
        except KeyboardInterrupt:
            stopped = True
        left = []
        with contextlib.suppress(KeyboardInterrupt):
            self.reconcile()
            for item, was in items:
                if item not in self.before:
                    continue
                request, undo = self.pending.get(item), undos.get(item)
                if request is not None and request.undo:
                    why = "Steam hadn't finished putting it back, and may yet"
                elif request is not None:
                    waited = (
                        f"within {settle:g} s"
                        if settled
                        else "before workshop.py was stopped"
                    )
                    why = f"Steam hadn't finished {doing_to(request.wanted)} it {waited}, and may yet"
                elif self.subscribed(item) == was:
                    if item in failed:
                        self.say(
                            f"Workshop item {item} is back as it was after all: {as_it_was(was)}."
                        )
                    continue
                elif undo is not None and undo.result not in (None, 0, 1):
                    why = f"{doing_to(was)} Workshop item {item}: {described(undo.result)}"
                elif item in failed:
                    why = failed[item]
                elif stopped:
                    why = "stopped before it was put back"
                else:
                    why = f"Steam finished {doing_to(not was)} it only after its turn to be put back"
                left.append(f"  {item}, {'subscribed' if was else 'not subscribed'} before: {why}. {self.how_to_put_back(item, was)}")  # fmt: skip
        if left:
            self.say("WARNING: couldn't put back these subscriptions as they were: check them in Steam.")  # fmt: skip
            for line in left:
                self.say(line)

    def how_to_put_back(self, item, was):
        """What puts an item's subscription back as it was, for a message: unsubscribing on its Workshop page when
        workshop.py unsubscribe would refuse it, by release.toml as it is now."""
        if not was and (why := unsubscribe_refusal(item)) is not None:
            return f"To put it back, unsubscribe from it in Steam, on its Workshop page, {WORKSHOP_PAGE}{item}: {why}"
        return f"To put it back: {own_command('subscribe' if was else 'unsubscribe', item)}"

    def pace(self):
        """Waits until Steam may be asked to change a subscription again: SPACING seconds after the last request
        began, and past any pause after result 84, with Steam's callbacks run meanwhile, and the answers to requests
        still outstanding taken in, as one can bring a pause. Time spent since, as on a download, counts."""
        said = None
        while True:
            self.reconcile()
            times = [t for t in (None if self.last_start is None else self.last_start + SPACING, self.cooldown_until) if t is not None]  # fmt: skip
            if not times:
                return
            target, now = max(times), self.clock()
            if now >= target:
                return
            if target - now > SPACING and target != said:
                self.say(f"  waiting {target - now:.0f} s, as Steam answered with too many requests")  # fmt: skip
                said = target
            self.sleep(min(self.wait, target - now) if self.wait > 0 else target - now)
            self.api.SteamAPI_RunCallbacks()

    def noted(self, request, result):
        """Takes in Steam's answer to a request. After result 84 the next request waits, longer for each in a row;
        after one to a request putting back a change, no more such requests are made."""
        request.result = result
        if result == RATE_LIMITED:
            self.throttles += 1
            self.cooldown_until = self.clock() + BACKOFF[min(self.throttles, len(BACKOFF)) - 1]  # fmt: skip
            self.stop_undoing |= request.undo

    def refused(self, item):
        """Notes that Steam refused the request outstanding for an item. Unless Steam's state of the item showed an
        earlier one carried out, the item is forgotten: whatever changes it later isn't workshop.py's to put back."""
        self.pending.pop(item, None)
        if item not in self.carried:
            self.before.pop(item, None)

    def close(self, item, request):
        """Takes in Steam's answer to an item's outstanding request, if it has come, and returns whether the request
        is done: Steam refused it, or answered it and its state of the item shows it carried out. Until Steam answers,
        that state can come from elsewhere, so it counts alone only once settle() has waited its own time for the
        answer, as Steam can lose an answer."""
        with shielded():
            if request.result is None and request.handle and self.answered(request.handle):  # fmt: skip
                self.noted(request, self.answer(request.handle, request.callback))
            if request.result not in (None, 0, 1):
                self.refused(item)
            elif (request.result is not None or request.waited) and self.subscribed(item) == request.wanted:  # fmt: skip
                del self.pending[item]
                self.carried.add(item)
            else:
                return False
        return True

    def reconcile(self):
        """Takes in, without waiting, what Steam has done with each request still outstanding."""
        for item, request in list(self.pending.items()):
            self.close(item, request)

    def settle(self, item, timeout):
        """Waits up to timeout seconds for the request outstanding for an item, if any, to be done, as close() says,
        however long workshop.py waited for Steam's answer before; then Steam's state of the item alone counts. Returns
        whether nothing is outstanding."""
        request = self.pending.get(item)
        if request is None:
            return True
        doing = doing_to(request.wanted)
        self.say(f"Waiting up to {timeout:g} s for Steam to finish {doing} Workshop item {item}...")  # fmt: skip
        try:
            self.until(lambda: self.close(item, request), f"{doing} Workshop item {item}", timeout)  # fmt: skip
        except Failure:
            request.waited = True
            return self.close(item, request)
        return True

    def interface(self, prefix, versions):
        for version in versions:
            accessor = getattr(self.lib, f"{prefix}{version:03d}", None)
            if accessor is not None:
                accessor.restype = ctypes.c_void_p
                if pointer := accessor():
                    return pointer
        raise Failure(
            f"Steam's library, {self.library}, has no {prefix.removeprefix('SteamAPI_Steam')[:-2]} interface workshop.py knows"
        )

    def declare(self):
        lib, p, item = self.lib, ctypes.c_void_p, ctypes.c_uint64
        for name, restype, argtypes in (
            ("SteamAPI_RunCallbacks", None, []),
            ("SteamAPI_ISteamUGC_SubscribeItem", ctypes.c_uint64, [p, item]),
            ("SteamAPI_ISteamUGC_UnsubscribeItem", ctypes.c_uint64, [p, item]),
            ("SteamAPI_ISteamUGC_GetNumSubscribedItems", ctypes.c_uint32, [p, ctypes.c_bool]),
            ("SteamAPI_ISteamUGC_GetSubscribedItems", ctypes.c_uint32,
             [p, ctypes.POINTER(item), ctypes.c_uint32, ctypes.c_bool]),
            ("SteamAPI_ISteamUGC_GetItemState", ctypes.c_uint32, [p, item]),
            ("SteamAPI_ISteamUGC_DownloadItem", ctypes.c_bool, [p, item, ctypes.c_bool]),
            ("SteamAPI_ISteamUGC_GetItemDownloadInfo", ctypes.c_bool,
             [p, item, ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64)]),
            ("SteamAPI_ISteamUGC_GetItemInstallInfo", ctypes.c_bool,
             [p, item, ctypes.POINTER(ctypes.c_uint64), ctypes.c_char_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]),
            ("SteamAPI_ISteamUtils_IsAPICallCompleted", ctypes.c_bool, [p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_bool)]),
            ("SteamAPI_ISteamUtils_GetAPICallResult", ctypes.c_bool,
             [p, ctypes.c_uint64, p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_bool)]),
        ):  # fmt: skip
            function = getattr(lib, name)
            function.restype, function.argtypes = restype, argtypes

    def until(self, done, what, timeout, progress=None):
        """Runs Steam's callbacks until done() is true, or fails after timeout seconds; progress() every 5 s."""
        start = last = self.clock()
        while True:
            self.api.SteamAPI_RunCallbacks()
            if done():
                return
            now = self.clock()
            if now - start > timeout:
                raise Failure(f"{what}: Steam didn't finish within {timeout:g} s")
            if progress is not None and now - last >= 5:
                progress()
                last = now
            self.sleep(self.wait)

    def answered(self, handle):
        """Whether Steam has answered a call it answers later."""
        failed = ctypes.c_bool()
        return bool(
            self.api.SteamAPI_ISteamUtils_IsAPICallCompleted(
                self.utils, handle, ctypes.byref(failed)
            )
        )

    def answer(self, handle, callback):
        """The result Steam answered a call with, or 0 when its answer holds none."""
        failed, answer = ctypes.c_bool(), ctypes.create_string_buffer(CALL_RESULT.size)
        if (
            not self.api.SteamAPI_ISteamUtils_GetAPICallResult(
                self.utils,
                handle,
                answer,
                CALL_RESULT.size,
                callback,
                ctypes.byref(failed),
            )
            or failed.value
        ):
            return 0
        return CALL_RESULT.unpack(answer.raw)[0]

    def state(self, item):
        return self.api.SteamAPI_ISteamUGC_GetItemState(self.ugc, int(item))

    def subscriptions(self):
        """Read every subscription, including locally disabled items. Retry if the list changed during the read."""
        count = self.api.SteamAPI_ISteamUGC_GetNumSubscribedItems
        read = self.api.SteamAPI_ISteamUGC_GetSubscribedItems
        for _ in range(2):
            size = count(self.ugc, True)
            if not size:
                return {}
            ids = (ctypes.c_uint64 * size)()
            if read(self.ugc, ids, size, True) != size or count(self.ugc, True) != size:
                continue
            if 0 not in ids and len(set(ids)) == size:
                return {str(item): self.state(item) for item in ids}
        raise Failure(
            "Steam returned an incomplete subscription list. Try the inventory again."
        )

    def folder(self, item):
        """The folder Steam installed an item in, or None."""
        size, stamp, folder = (
            ctypes.c_uint64(),
            ctypes.c_uint32(),
            ctypes.create_string_buffer(4096),
        )
        if not self.api.SteamAPI_ISteamUGC_GetItemInstallInfo(
            self.ugc,
            int(item),
            ctypes.byref(size),
            folder,
            len(folder),
            ctypes.byref(stamp),
        ):
            return None
        return (
            Path(folder.value.decode(errors="surrogateescape"))
            if folder.value
            else None
        )

    def installed(self, item):
        state = self.state(item)
        busy = ITEM_NEEDS_UPDATE | ITEM_DOWNLOADING | ITEM_DOWNLOAD_PENDING
        return bool(
            state & ITEM_SUBSCRIBED and state & ITEM_INSTALLED and not state & busy
        )

    def subscribed(self, item):
        return bool(self.state(item) & ITEM_SUBSCRIBED)

    def set_subscribed(self, item, wanted, timeout=60, undo=False):
        """Subscribes to an item or unsubscribes from it, unless it is so already, and waits until Steam's state of the
        item says so. Returns whether it changed. Each request waits its turn, as pace() says, and after result 84,
        too many requests, is made again, up to RETRIES times. With undo, it puts back a change, for restore(): it
        asks once, and not at all once Steam has answered another such request with result 84. Before the first
        request, it notes whether the item was subscribed to."""
        what = f"{doing_to(wanted)} Workshop item {item}"
        function, callback = (
            (self.api.SteamAPI_ISteamUGC_SubscribeItem, SUBSCRIBE_RESULT)
            if wanted
            else (self.api.SteamAPI_ISteamUGC_UnsubscribeItem, UNSUBSCRIBE_RESULT)
        )
        retries, first = (
            (0 if undo else RETRIES),
            None,
        )  # first: when the first request began

        def done():
            if self.subscribed(item) == wanted:
                return True
            if undo and self.stop_undoing:
                raise Throttled(f"{what}: not asked, as Steam answered a request putting back another with too many requests")  # fmt: skip
            return False

        for attempt in range(retries + 1):
            if done():
                return False
            self.pace()
            if done():
                return False
            assert item not in self.pending, f"Workshop item {item} has a request outstanding already"  # fmt: skip
            # Noted as outstanding before it's made, and its handle and Steam's answer, with any pause it asks for,
            # as they come, so that whatever stops workshop.py, restore() knows what Steam may still do.
            with shielded():
                self.before.setdefault(item, not wanted)
                request = self.pending[item] = Request(wanted, callback, undo=undo)
                self.last_start = self.clock()
                first = self.last_start if first is None else first
                request.handle = function(self.ugc, int(item))
                if not request.handle:
                    self.refused(item)
            if not request.handle:
                raise Failure(f"{what}: Steam refused the request")
            self.until(lambda r=request: self.answered(r.handle), what, 60)
            with shielded():
                self.noted(request, self.answer(request.handle, callback))
                if request.result not in (0, 1):
                    self.refused(item)
            if request.result == 0:
                raise Failure(f"{what}: Steam gave no answer")
            if request.result == RATE_LIMITED:
                if attempt < retries:
                    say(f"{what}: {described(RATE_LIMITED)}: retry {attempt + 1} of {retries}")  # fmt: skip
                    continue
                after = f", after {retries} retries over {self.last_start - first:.0f} s" if retries else ""  # fmt: skip
                raise Throttled(f"{what}: {described(RATE_LIMITED)}{after}")
            if request.result != 1:
                raise Failure(f"{what}: {described(request.result)}")
            self.until(lambda: self.subscribed(item) == wanted, what, timeout)
            with shielded():
                del self.pending[item]
                self.carried.add(item)
            self.throttles = 0
            return True
        raise AssertionError("unreachable")

    def subscribe(self, item, timeout=600):
        """Subscribes to an item, if it isn't yet, and waits until Steam has downloaded its newest version. Returns
        whether it subscribed, and the item's folder."""
        what = f"subscribing to Workshop item {item}"
        subscribed = self.set_subscribed(item, True)
        if not self.installed(item):
            self.api.SteamAPI_ISteamUGC_DownloadItem(self.ugc, int(item), True)

            def progress():
                done, total = ctypes.c_uint64(), ctypes.c_uint64()
                if self.api.SteamAPI_ISteamUGC_GetItemDownloadInfo(self.ugc, int(item), ctypes.byref(done), ctypes.byref(total)) and total.value:  # fmt: skip
                    say(
                        f"  item {item}: {done.value / 1e6:.1f} of {total.value / 1e6:.1f} MB"
                    )
                else:
                    say(f"  item {item}: waiting for Steam to download it")

            self.until(
                lambda: self.installed(item),
                f"downloading Workshop item {item}",
                timeout,
                progress,
            )
        folder = self.folder(item)
        if folder is None or not (folder / "About/About.xml").is_file():
            raise Failure(
                f"{what}: Steam says it's installed, but its About/About.xml isn't in {folder}"
            )
        return subscribed, folder

    def unsubscribe(self, item, timeout=60):
        """Unsubscribes from an item, if it is subscribed. Returns whether it unsubscribed."""
        return self.set_subscribed(item, False, timeout)


def item_ids(items):
    for item in items:
        if not release.is_workshop_id(item):
            raise Failure(f"{item!r} isn't {release.A_WORKSHOP_ID}")
    return items


def command_subscribe(args):
    with Steam(steam_library(places())) as steam:
        for item in item_ids(args.items):
            subscribed, folder = steam.subscribe(item, args.timeout)
            name = text_of(about(folder), "name").strip() or "?"
            say(
                f"{'Subscribed to' if subscribed else 'Already subscribed to'} Workshop item {item}, {name}, in {folder}"
            )
    return 0


def command_unsubscribe(args):
    proj = project()
    used = proj.group_items()
    items = item_ids(args.items)
    for item in items:
        if item in used:
            raise Failure(
                f"Workshop item {item} is in release.toml's tests: take it out first, which also unsubscribes:"
                f" {tool_command(proj, 'remove', item)}"
            )
    with Steam(steam_library(places())) as steam:
        for item in items:
            done = steam.unsubscribe(item, args.timeout)
            say(
                f"{'Unsubscribed from' if done else 'Not subscribed to'} Workshop item {item}"
            )
    return 0


# ----- Editing release.toml


def toml_string(text):
    return json.dumps(text, ensure_ascii=False)


def mod_entry(mod, indent="    "):
    return (
        f"{indent}{{ workshop_id = {toml_string(mod.workshop_id)}, package_id = {toml_string(mod.package_id)},"
        f" name = {toml_string(mod.name)} }},"
    )


GROUP_HEADER = re.compile(r"\[\[\s*tests\.groups\s*\]\]\s*(#.*)?$")


def group_blocks(lines):
    """Each [[tests.groups]] entry's lines, as (start, header, end): from the comment lines right above its header to
    its last line that isn't blank, before the next table."""
    headers = [i for i, line in enumerate(lines) if line.startswith("[")]
    blocks = []
    for n, header in enumerate(headers):
        if not GROUP_HEADER.fullmatch(lines[header].rstrip()):
            continue
        start = header
        while start > 0 and lines[start - 1].startswith("#"):
            start -= 1
        end = headers[n + 1] if n + 1 < len(headers) else len(lines)
        while end > header + 1 and (
            lines[end - 1].startswith("#") or not lines[end - 1].strip()
        ):
            end -= 1
        blocks.append((start, header, end))
    return blocks


def check_layout(proj, new_text, want):
    """Fails unless the edited settings read as want, the settings' data as they should be."""
    try:
        read = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError:
        read = None
    if read != want:
        raise Failure(
            f"couldn't edit {proj.settings_path} as needed, as its [[tests.groups]] aren't laid out as workshop.py"
            " edits them: one table a line in each group's mods = [ ... ]. Make the change by hand"
        )


def checked_edit(proj, new_text, want):
    """The edited settings, once they read as want and release.py takes them."""
    check_layout(proj, new_text, want)
    return release.load_config(new_text, proj.settings_path)


def add_to_settings(proj, group, configs, mods):
    """release.toml with mods added to a group, at its end, or in a new group after the last one."""
    new_text, want = added_text(proj, group, configs, mods)
    return new_text, checked_edit(proj, new_text, want)


# A line that ends an inline table, up to its brace, then the rest, a comment at most: no comma follows the table.
LAST_ENTRY = re.compile(r"""((?:[^"'#]|"(?:\\.|[^"\\])*"|'[^']*')*\})(\s*(?:#.*)?)""")


def added_text(proj, group, configs, mods):
    """release.toml's text with the mods added, and the data it should then hold."""
    lines = proj.text.replace("\r\n", "\n").split("\n")
    data = tomllib.loads(proj.text)
    entries = [
        {"workshop_id": m.workshop_id, "package_id": m.package_id, "name": m.name}
        for m in mods
    ]
    blocks = group_blocks(lines)
    names = [g.name for g in proj.tests.groups]
    if group in names:
        index = names.index(group)
        data["tests"]["groups"][index].setdefault("mods", []).extend(entries)
        if index >= len(blocks):
            raise Failure(
                f"couldn't find group {group} in {proj.settings_path}: add the mods by hand"
            )
        _, header, end = blocks[index]
        for i in range(header, end):
            if empty := re.fullmatch(r"(\s*mods\s*=\s*\[)\s*\](\s*(?:#.*)?)", lines[i]):
                lines[i : i + 1] = [empty[1] + empty[2], "]"]
                end += 1
                break
        opening = next(
            (
                i
                for i in range(header, end)
                if re.fullmatch(r"\s*mods\s*=\s*\[\s*(#.*)?", lines[i])
            ),
            None,
        )
        if opening is None:
            lines[end:end] = ["mods = ["] + [mod_entry(m) for m in mods] + ["]"]
        else:
            closing = next(
                (
                    i
                    for i in range(opening, end)
                    if re.fullmatch(r"\s*\]\s*(#.*)?", lines[i])
                ),
                None,
            )
            if closing is None:
                raise Failure(
                    f"couldn't find the end of group {group}'s mods in {proj.settings_path}: add them by hand"
                )
            first = lines[opening + 1] if closing > opening + 1 else "    "
            indent = first[: len(first) - len(first.lstrip())] or "    "
            for i in range(closing - 1, opening, -1):
                if lines[i].strip() and not lines[i].lstrip().startswith("#"):
                    if entry := LAST_ENTRY.fullmatch(lines[i]):
                        lines[i] = f"{entry[1]},{entry[2]}"
                    break
            lines[closing:closing] = [mod_entry(m, indent) for m in mods]
    else:
        data["tests"]["groups"].append(
            {"name": group, "configs": list(configs), "mods": entries}
        )
        if not blocks:
            raise Failure(
                f"couldn't find [[tests.groups]] in {proj.settings_path}: add the group by hand"
            )
        end = blocks[-1][2]
        lines[end:end] = (
            ["", "[[tests.groups]]", f"name = {toml_string(group)}"]
            + [f"configs = [{', '.join(toml_string(c) for c in configs)}]", "mods = ["]
            + [mod_entry(m) for m in mods]
            + ["]"]
        )
    return "\n".join(lines), data


def remove_from_settings(proj, item, group=None):
    """release.toml without an item in a group, or in any group; a group left with no mods goes. Returns the text,
    the settings and the names of the groups it left and of those it removed."""
    lines = proj.text.replace("\r\n", "\n").split("\n")
    data = tomllib.loads(proj.text)
    blocks = group_blocks(lines)
    groups = proj.tests.groups
    if len(blocks) != len(groups):
        raise Failure(
            f"couldn't match [[tests.groups]] in {proj.settings_path} to its groups: take it out by hand"
        )
    left, removed = [], []
    entry = re.compile(
        r'\s*\{[^{}]*\bworkshop_id\s*=\s*"'
        + re.escape(item)
        + r'"[^{}]*\}\s*,?\s*(#.*)?'
    )
    # From the last group up, so that the lines of the groups above stay where they are.
    for index in range(len(groups) - 1, -1, -1):
        g = groups[index]
        if (group is not None and g.name != group) or item not in {
            m.workshop_id for m in g.mods
        }:
            continue
        start, header, end = blocks[index]
        kept = [
            m
            for m in data["tests"]["groups"][index].get("mods", [])
            if m.get("workshop_id") != item
        ]
        if kept:
            data["tests"]["groups"][index]["mods"] = kept
            found = [i for i in range(header, end) if entry.fullmatch(lines[i])]
            if len(found) != 1:
                raise Failure(
                    f"couldn't find item {item}'s line in group {g.name} in {proj.settings_path}: take it out by hand"
                )
            del lines[found[0]]
            left.append(g.name)
        else:
            del data["tests"]["groups"][index]
            if index == 0:
                # The comment above the first group can be the section's own: it stays, right above the next group.
                # So do any notes between the two.
                start = header
                while end < len(lines) and not lines[end].strip():
                    end += 1
            elif start > 0 and not lines[start - 1].strip():
                start -= 1  # the blank line before the group
            del lines[start:end]
            removed.append(g.name)
    new_text = "\n".join(lines)
    if not data["tests"]["groups"]:
        raise Failure(
            "Removing this item would delete the last test group. Add a baseline group first."
        )
    return new_text, checked_edit(proj, new_text, data), left[::-1], removed[::-1]


def with_line_endings(old, new):
    """The new text with the old one's line endings: a line that stays keeps its own, and a new one has the commonest."""
    if old is None or new is None or "\r\n" not in old:
        return new
    before = old.split("\n")
    plain = [line.removesuffix("\r") for line in before[:-1]]  # each ended by a newline
    after = new.replace("\r\n", "\n").split("\n")
    crlf = [was != line for was, line in zip(before, plain, strict=False)]
    ends = [2 * sum(crlf) >= len(crlf)] * (len(after) - 1)
    matcher = difflib.SequenceMatcher(None, plain, after[:-1], autojunk=False)
    for i, j, size in matcher.get_matching_blocks():
        ends[j : j + size] = crlf[i : i + size]
    return (
        "".join(
            line + ("\r\n" if end else "\n")
            for line, end in zip(after, ends, strict=False)
        )
        + after[-1]
    )


def staged(path, text):
    """A new file beside path, of a name no other file has, holding text, with path's permissions, or a new file's
    where path isn't there yet."""
    path = Path(path)
    handle, name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temp = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mask = os.umask(0)
            os.umask(mask)
            mode = 0o666 & ~mask
        os.chmod(temp, mode)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp


def check_unchanged(changes):
    """Fails when a file changed since it was read, as by an edit made while Steam downloaded a mod. changes are
    (path, the text read, the text to write); None for a file that wasn't there."""
    for path, old, _ in changes:
        if read_text(path) != old:
            raise Failure(
                f"{path} changed while workshop.py worked, so it wrote nothing: run it again"
            )


def replace_files(changes):
    """Writes the files of changes, (path, the text read, the new text or None to remove it), all or none, as far as
    it can. It writes each new text beside its file first, then moves each into place once its file is checked again
    as it was read, with SIGINT, SIGTERM and SIGHUP held back until it has noted the file as replaced. If anything
    stops it, those signals included, it puts back the files it replaced, but for one edited since, which it leaves
    and names. A SIGKILL or a crash can still leave some replaced."""
    # Compare and roll back exact bytes, including the original line endings.
    changes = [(path, old, with_line_endings(old, new)) for path, old, new in changes]
    check_unchanged(changes)
    temps, done = [], []
    try:
        for path, _, new in changes:
            temps.append(None if new is None else staged(path, new))
        for (path, old, new), temp in zip(changes, temps, strict=True):
            with shielded():
                check_unchanged([(path, old, new)])
                if temp is None:
                    Path(path).unlink(missing_ok=True)
                else:
                    os.replace(temp, path)
                done.append((path, old, new))
    except BaseException as e:
        with shielded():
            left = put_back(done)
            if left:
                say(
                    f"WARNING: couldn't put back as they were: {'; '.join(left)}. Restore them from git."
                )
        if isinstance(e, OSError):
            raise Failure(f"couldn't write {e.filename or 'a file'}: {e.strerror or e}{'' if left else ', so it changed nothing'}") from None  # fmt: skip
        raise
    finally:
        for temp in temps:
            if temp is not None:
                temp.unlink(missing_ok=True)


def put_back(done):
    """Puts back the files `replace_files` replaced, (path, the text before, the text it wrote), last first, each once
    it is checked again, right before, as it was written; returns those it couldn't, as one edited since."""
    left = []
    for path, old, new in reversed(done):
        edited = f"{path}, which was edited after workshop.py wrote it"
        try:
            temp = None if old is None else staged(path, old)
            try:
                if read_text(path) != new:
                    left.append(edited)
                elif temp is None:
                    Path(path).unlink(missing_ok=True)
                else:
                    os.replace(temp, path)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
        except OSError as e:
            left.append(f"{path} ({e})")
    return left


# ----- Adding and removing


@dataclass(frozen=True)
class Dependency:
    package_ids: tuple  # the package ID, then any alternatives the game takes in its place, lower-cased
    name: str
    workshop_id: str | None


def as_loaded(text):
    """An element's text as the game's XML loader gives it: it keeps no text of XML whitespace alone, spaces, tabs and
    line breaks, so that text is empty."""
    return "" if not text.strip(" \t\r\n") else text


def valid_package_id(text):
    """Whether the game keeps a dependency with this package ID, by release.package_id_problem."""
    return release.package_id_problem(text, dependency=True) is None


def release_of(text):
    """A version as the game reads one in `supportedVersions`, as (1, 6) for "1.6": two whole numbers at least, of
    which only the first two count; None for anything else."""
    parts = text.strip().split(".")
    if len(parts) < 2:
        return None
    try:
        numbers = [int(part) for part in parts[:2]]
    except ValueError:
        return None
    return None if min(numbers) < 0 else (numbers[0], numbers[1])


def game_release(place):
    """The running game's version, as (1, 7), from its Version.txt."""
    found = release_of(".".join(game_version(place).split(".")[:2]))
    if found is None:
        raise Failure(
            f"couldn't read the game's version from {place.app / 'Version.txt'}"
        )
    return found


def is_null(element):
    return (element.get("IsNull") or "").lower() == "true"


def dependencies(root, game):
    """What a mod's About.xml says it depends on, as the game reads it when it runs version game, as (1, 7): the
    <modDependenciesByVersion> entry for that version; else, for a mod that supports no version the game takes, the
    entry for the newest version it supports before that one; else <modDependencies>. An entry marked IsNull gives the
    plain list. Like the game, it drops a dependency with no valid package ID, no display name, or neither a Workshop
    nor a download link but for the game's own. Each comes with its Workshop item from its <steamWorkshopUrl>."""
    supported = {
        r
        for li in root.findall("supportedVersions/li")
        if (r := release_of(li.text or ""))
    }
    fallback = None
    if game not in supported and (earlier := [r for r in supported if r < game]):
        fallback = "{}.{}".format(*max(earlier))
    element = root.find("modDependencies")
    by_version = root.find("modDependenciesByVersion")
    if by_version is not None and not is_null(by_version):
        entries = {}
        for child in by_version:
            entries.setdefault(child.tag.lower().removeprefix("v"), child)
        for key in ("{}.{}".format(*game), fallback):
            if key is not None and key in entries:
                if not is_null(entries[key]):
                    element = entries[key]
                break
    found = []
    for li in [] if element is None else element.findall("li"):
        # As the game reads them: as written, so that it drops a `packageId` with spaces around it, but empty where
        # there's only whitespace, so that it drops a name or a URL of spaces too.
        package_id = as_loaded(li.findtext("packageId") or "")
        name = as_loaded(li.findtext("displayName") or "")
        url = as_loaded(li.findtext("steamWorkshopUrl") or "")
        download = as_loaded(li.findtext("downloadUrl") or "")
        if not valid_package_id(package_id) or not name:
            continue
        if not url and not download and "ludeon" not in package_id.lower():
            continue
        name = name.strip() or package_id
        alternatives = [
            as_loaded(a.text or "") for a in li.findall("alternativePackageIds/li")
        ]
        # As https://steamcommunity.com/sharedfiles/filedetails/?id=<item> or steam://url/CommunityFilePage/<item>.
        match = re.search(r"(?:[?&]id=|/filedetails/|/CommunityFilePage/)([0-9]+)", url)
        item = (
            match.group(1) if match and release.is_workshop_id(match.group(1)) else None
        )
        found.append(
            Dependency(
                tuple(i.lower() for i in (package_id, *alternatives) if i), name, item
            )
        )
    return found


def installed_items(place):
    """The installed Workshop items by their mods' package IDs, lower-cased."""
    found = {}
    if place.workshop.is_dir():
        for folder in sorted(place.workshop.iterdir()):
            package_id = text_of(about(folder), "packageId").lower()
            if package_id and release.is_workshop_id(folder.name):
                found.setdefault(package_id, []).append(folder.name)
    return found


def reserved_ids(proj):
    """Packages owned by the runner, which can't also be staged as group extras."""
    return {
        proj.config.package_id.lower(),
        *proj.tests.runner_mods,
        *(m.package_id.lower() for m in proj.tests.base_mods),
    }


def group_loads(proj, configs, folders):
    """Resolve actual launches including prepare hooks, without starting the game."""
    if proj.profile:
        from plan import Run

        args = ["--plan"]
        for config in configs:
            args.extend(["--config", config])
        for folder in folders:
            args.extend(["--with-mod", str(folder)])
        for launch in Run(proj, args).launches:
            yield (
                f"{launch.config}/{launch.name}",
                {
                    *(pid.lower() for pid in launch.mods),
                    *(f"{GAME_ID}.{dlc.lower()}" for dlc in launch.dlcs),
                },
            )
    else:
        # A legacy runner has no profile describing its optional test mods.
        extras = {text_of(about(folder), "packageId").lower() for folder in folders}
        for config in configs:
            active = extras | {
                f"{GAME_ID}.{dlc.lower()}" for dlc in proj.tests.configs[config]
            }
            for name in proj.tests.scenarios:
                ids = active.copy()
                if name not in proj.tests.without_mod:
                    ids.add(proj.config.package_id.lower())
                    ids.update(m.package_id.lower() for m in proj.tests.base_mods)
                yield f"{config}/{name}", ids


class Planner:
    """Works out the mods to add to a group for a Workshop item: the item's mod, after the mods it depends on, each
    subscribed to and downloaded. Each item a dependency is taken from must be a mod with the dependency's package ID,
    and no two of the group's mods can have one package ID."""

    def __init__(self, proj, steam, place, group_mods, configs, game):
        self.proj, self.steam, self.place = proj, steam, place
        self.group_mods, self.configs, self.game = (
            tuple(group_mods),
            tuple(configs),
            game,
        )
        self.planned = []
        self.folders = {
            m.workshop_id: place.workshop / m.workshop_id for m in self.group_mods
        }
        self.runner_dependencies = []
        self.fallbacks = {}
        self.requested = []
        self.checked = (
            False  # whether `base_mods` and the group's mods were checked as installed
        )
        self.resolving = []  # (item, package ID lower-cased) of each mod whose dependencies are being worked out
        self.names = {}
        self.subscribed = []  # the items this run subscribed to
        self.installed = None

    def check_installed(self):
        """Check installed package IDs before relying on a base or group mod to meet a dependency."""
        for where, mod in (*(("tests.base_mods", m) for m in self.proj.tests.base_mods), *(("the group", m) for m in self.group_mods)):  # fmt: skip
            folder = self.place.workshop / mod.workshop_id
            root = about(folder)
            if root is None:
                raise Failure(f"can't tell which mod Workshop item {mod.workshop_id}, {mod.name} in {where}, is now: {folder}/About/About.xml is missing or isn't a mod's. Subscribe to it first, with {tool_command(self.proj, 'subscribe', mod.workshop_id)}")  # fmt: skip
            found = text_of(root, "packageId")
            if found.lower() != mod.package_id.lower():
                raise Failure(f"Workshop item {mod.workshop_id}, {mod.name} in {where}, is {found or 'no packageId'} now, by its {folder}/About/About.xml, not {mod.package_id}: give it its new package ID there first, and run its tests again")  # fmt: skip

    def present(self):
        """Only group extras are guaranteed across every scenario."""
        return {m.package_id.lower() for m in (*self.group_mods, *self.planned)}

    def listed(self):
        """Each mod the settings name, with where: `base_mods`, then each group's."""
        tests = self.proj.tests
        yield from (("tests.base_mods", m) for m in tests.base_mods)
        yield from ((f"group {g.name}", m) for g in tests.groups for m in g.mods)

    def circle(self, start, last):
        chain = [self.names[i] for i, _ in self.resolving[start:]] + [last]
        raise Failure(
            f"the mods depend on each other in a circle, {' needs '.join(chain)}, which workshop.py doesn't order: add"
            " them by hand"
        )

    def add(self, item):
        """Prefer the runner where it covers every launch. Otherwise resolve a
        Workshop alternative in dependency order, reusing downloaded folders."""
        self.requested.append(item)
        while True:
            self.planned.clear()
            self.runner_dependencies.clear()
            for requested in self.requested:
                self.visit(requested)
            missing = self.missing_runner_dependency()
            if missing is None:
                return
            launch, consumer, dependency = missing
            reserved = reserved_ids(self.proj)
            alternatives = tuple(
                pid
                for pid in dependency.package_ids
                if pid not in reserved and not pid.startswith(GAME_ID + ".")
            )
            if not alternatives:
                raise Failure(
                    f"{consumer} needs {dependency.name} ({', '.join(dependency.package_ids)}), "
                    f"which the runner does not guarantee in {launch}. "
                    "Review the scenario's mods before adding this item to the group."
                )
            # A link in About.xml belongs to the primary ID only. An alternative
            # needs its own matching item in another group or on disk.
            link = (
                dependency.workshop_id
                if dependency.package_ids[0] in alternatives
                else None
            )
            self.fallbacks[dependency] = Dependency(alternatives, dependency.name, link)

    def missing_runner_dependency(self):
        if self.runner_dependencies:
            # A prepare hook can depend on the full set of extras, including
            # the parent of a transitive dependency.
            folders = [
                self.folders[m.workshop_id] for m in (*self.group_mods, *self.planned)
            ]
            for launch, active in group_loads(self.proj, self.configs, folders):
                for consumer, dependency in self.runner_dependencies:
                    if active.isdisjoint(dependency.package_ids):
                        return launch, consumer, dependency
        return None

    def visit(self, item, wanted=None):
        """Adds an item's mod after the mods it needs. wanted, for a dependency, is (the mod that needs it, the
        dependency, where its item comes from): the item's mod must have one of the dependency's package IDs."""
        if not self.checked:
            self.check_installed()
            self.checked = True
        known = next(
            (m for m in (*self.group_mods, *self.planned) if m.workshop_id == item),
            None,
        )
        if known is not None:
            self.check(item, known.package_id, wanted)
            return
        for i, (being, package_id) in enumerate(self.resolving):
            if being == item:
                self.check(item, package_id, wanted)
                self.circle(i, self.names[item])
        if item not in self.folders:
            subscribed, self.folders[item] = self.steam.subscribe(item)
            if subscribed:
                self.subscribed.append(item)
                say(f"Subscribed to Workshop item {item}, in {self.folders[item]}")
        folder = self.folders[item]
        root = about(folder)
        package_id = text_of(root, "packageId")
        name = text_of(root, "name").strip() or package_id
        if problem := release.package_id_problem(package_id):
            raise Failure(f"Workshop item {item}'s {folder}/About/About.xml gives packageId {package_id!r}, which the game doesn't take: {problem}")  # fmt: skip
        self.check(item, package_id, wanted)
        for where, mod in self.listed():
            if mod.workshop_id == item and mod.package_id.lower() != package_id.lower():
                raise Failure(f"Workshop item {item} is {package_id} now, but {where} tests it as {mod.package_id}: give it its new package ID there first, and run that group's tests again")  # fmt: skip
        self.names[item] = f"{name} (Workshop item {item})"
        if package_id.lower() in self.present():
            raise Failure(f"Workshop item {item}, {name}, is {package_id}, which the group loads already from another item")  # fmt: skip
        if package_id.lower() in reserved_ids(self.proj) or any(
            m.workshop_id == item for m in self.proj.scenario_mods
        ):
            raise Failure(
                f"Workshop item {item} ({package_id}) conflicts with a runner mod. "
                "It cannot also be a group extra."
            )
        for being, other in self.resolving:
            if other == package_id.lower():
                raise Failure(f"Workshop item {item}, {name}, is {package_id}, as Workshop item {being} that needs it is: add them by hand")  # fmt: skip
        self.resolving.append((item, package_id.lower()))
        try:
            for dependency in dependencies(root, self.game):
                self.need(name, dependency)
        finally:
            self.resolving.pop()
        self.planned.append(release.Mod(item, package_id, name))

    def check(self, item, package_id, wanted):
        if wanted is not None:
            name, dependency, where = wanted
            if package_id.lower() not in dependency.package_ids:
                raise Failure(f"{name} needs {dependency.package_ids[0]}, but Workshop item {item}, {where}, is another mod: {package_id}")  # fmt: skip

    def need(self, name, dependency):
        dependency = self.fallbacks.get(dependency, dependency)
        first = dependency.package_ids[0]
        choices = set(dependency.package_ids)
        if GAME_ID in choices or choices & self.present():
            return
        if choices & reserved_ids(self.proj):
            self.runner_dependencies.append((name, dependency))
            return
        for i, (_, package_id) in enumerate(self.resolving):
            if package_id in dependency.package_ids:
                self.circle(i, self.names[self.resolving[i][0]])
        if first.startswith(GAME_ID + "."):
            expansion = first.removeprefix(GAME_ID + ".")
            for config in self.configs:
                if expansion not in {
                    e.lower() for e in self.proj.tests.configs[config]
                }:
                    raise Failure(f"{name} needs {dependency.name}, which configuration {config} doesn't load: give configurations that do")  # fmt: skip
            return
        item, where = self.source(name, dependency)
        if item not in self.folders:
            say(
                f"{name} needs {dependency.name} ({first}): Workshop item {item}, {where}"
            )
        self.visit(item, (name, dependency, where))

    def source(self, name, dependency):
        """The Workshop item to take a dependency from, and why: one another group tests with that package ID; else the
        one installed; else the one the dependency's About.xml entry names, which can be out of date."""
        candidates = (
            ("which another group tests", "Workshop item in the other groups",
             lambda p: {m.workshop_id for g in self.proj.tests.groups for m in g.mods if m.package_id.lower() == p}),
            ("as installed", "installed Workshop item", lambda p: set(self.installed_items().get(p, ()))),
        )  # fmt: skip
        for where, many, items_for in candidates:
            for package_id in dependency.package_ids:
                items = sorted(items_for(package_id))
                if len(items) == 1:
                    return items[0], where
                if items:
                    raise Failure(
                        f"{name} needs {dependency.name} ({package_id}), which more than one {many} has: {both(items)}."
                        " Add the one to test with to the group first, with "
                        + tool_command(self.proj, "add", "ITEM", "--group", "GROUP")
                    )
        if dependency.workshop_id is None:
            raise Failure(f"{name} needs {dependency.name} ({dependency.package_ids[0]}), which no group tests and isn't installed, and its About.xml names no Workshop item for it: add it first")  # fmt: skip
        return dependency.workshop_id, "which its About.xml names"

    def installed_items(self):
        if self.installed is None:
            self.installed = installed_items(self.place)
        return self.installed

    def unused(self):
        """The items it subscribed to for a plan it then dropped, as another mod met the dependency."""
        planned = {m.workshop_id for m in self.planned}
        return [item for item in self.subscribed if item not in planned]

    def check_unique(self):
        """Fails when two of the group's mods, as planned, have one package ID."""
        seen = {}
        for mod in (*self.group_mods, *self.planned):
            other = seen.setdefault(mod.package_id.lower(), mod)
            if other is not mod:
                raise Failure(f"Workshop items {other.workshop_id} and {mod.workshop_id} would both be {mod.package_id} in the group")  # fmt: skip


def command_add(args):
    proj, place = project(), places()
    tests = proj.tests
    item = item_ids([args.item])[0]
    if not release.NAME.fullmatch(args.group):
        raise Failure(f"{args.group!r} can't name a group: give letters, digits, '.', '-' or '_' only, starting with a letter or digit")  # fmt: skip
    existing = next((g for g in tests.groups if g.name == args.group), None)
    if existing is not None:
        if args.config:
            raise Failure(f"group {args.group} is there already, with {', '.join(existing.configs)}: leave out --config")  # fmt: skip
        configs, group_mods = existing.configs, existing.mods
    else:
        if not args.config:
            raise Failure(f"group {args.group} is new: give its configurations with --config, from {', '.join(tests.configs)}")  # fmt: skip
        if len(set(args.config)) != len(args.config):
            raise Failure("give each configuration once with --config")
        for config in args.config:
            if config not in tests.configs:
                raise Failure(f"there's no configuration {config} in tests.configs: give one of {', '.join(tests.configs)}")  # fmt: skip
        configs, group_mods = tuple(args.config), ()
    if item in {m.workshop_id for m in group_mods}:
        say(f"Workshop item {item} is in group {args.group} already.")
        return 0
    game = game_release(place)
    settings = proj.root / proj.settings_path
    # Settings it can't edit are refused before Steam downloads anything.
    check_layout(proj, *added_text(proj, args.group, configs, [release.Mod(item, "a.mod", "A mod")]))  # fmt: skip
    # If anything stops it, leaving the with block puts back the subscriptions it changed.
    with Steam(steam_library(place)) as steam:
        planner = Planner(proj, steam, place, group_mods, configs, game)
        planner.add(item)
        planner.check_unique()
        for extra in planner.unused():
            steam.unsubscribe(extra)
            say(f"Unsubscribed from Workshop item {extra} again, as the group doesn't need it")  # fmt: skip
        text, config = add_to_settings(proj, args.group, configs, planner.planned)
        # Written and kept as one: an interruption either puts back the subscriptions and the file, or neither.
        with shielded():
            replace_files([(settings, proj.text, text)])
            steam.keep()
    assert config.tests is not None
    group = next(g for g in config.tests.groups if g.name == args.group)
    say(f"Group {args.group} in {proj.settings_path}, with {', '.join(group.configs)}, now loads: {', '.join(m.name for m in group.mods)}.")  # fmt: skip
    for mod in planner.planned:
        others = sorted({m.workshop_id for g in config.tests.groups for m in g.mods if m.package_id.lower() == mod.package_id.lower()} - {mod.workshop_id})  # fmt: skip
        if others:
            say(f"WARNING: Workshop item {', '.join(others)} in another group is {mod.package_id} too: with both subscribed, the game logs an error as it starts.")  # fmt: skip
    say(
        "Next, run the group's tests, and once they pass, record the versions they passed with, as RELEASE.md says."
    )
    return 0


def mentions(proj, terms):
    """The repository's lines, besides the tested list, that name a Workshop item or a package ID, case ignored."""
    skip = [f":(exclude){proj.tested_name}"]
    patterns = [arg for term in terms for arg in ("-e", term)]
    done = subprocess.run(
        ["git", "-C", str(proj.root), "grep", "-n", "-I", "-F", "-i", *patterns, "--", ".", *skip],
        check=False, capture_output=True, encoding="utf-8", errors="replace",
    )  # fmt: skip
    return [line[:200] for line in done.stdout.splitlines()]


def dependents(proj, item, groups, place):
    """The mods left in these groups whose About.xml says they need the item's mod, with nothing else in its place, and
    those whose About.xml can't be read, or isn't the mod's the settings name, which could. The item's mod is the
    package ID each group gives it, and the one its own About.xml gives now, if that has changed."""
    now = text_of(about(place.workshop / item), "packageId").lower()
    needs, unknown, game = [], [], None
    for g in groups:
        package_ids = {m.package_id.lower() for m in g.mods if m.workshop_id == item} | ({now} - {""})  # fmt: skip
        others = [m for m in g.mods if m.workshop_id != item]
        # Validate every sibling before passing any folders to the scenario
        # planner. A missing mod must be reported, never counted as active.
        valid = []
        for mod in others:
            folder = place.workshop / mod.workshop_id
            root = about(folder)
            if root is None:
                unknown.append(f"{mod.name} in group {g.name}, whose {folder}/About/About.xml is missing or isn't a mod's")  # fmt: skip
                continue
            found = text_of(root, "packageId")
            if found.lower() != mod.package_id.lower():
                unknown.append(f"{mod.name} in group {g.name}, whose {folder}/About/About.xml gives {'packageId ' + found if found else 'no packageId'}, not {mod.package_id}")  # fmt: skip
                continue
            valid.append((mod, folder, root))
        present = {mod.package_id.lower() for mod, _, _ in valid}
        folders = [folder for _, folder, _ in valid]
        launches = None
        for mod, _, root in valid:
            game = game or game_release(place)
            for dependency in dependencies(root, game):
                choices = set(dependency.package_ids)
                if not package_ids & choices or choices & present or GAME_ID in choices:
                    continue
                if launches is None:
                    launches = list(group_loads(proj, g.configs, folders))
                if any(choices.isdisjoint(active) for _, active in launches):
                    needs.append(f"{mod.name} in group {g.name}")
    return needs, unknown


def command_remove(args):
    proj, place = project(), places()
    tests = proj.tests
    item = item_ids([args.item])[0]
    if args.group is not None and args.group not in {g.name for g in tests.groups}:
        raise Failure(f"there's no group {args.group} in {proj.settings_path}")
    groups = [
        g
        for g in tests.groups
        if item in {m.workshop_id for m in g.mods} and args.group in (None, g.name)
    ]
    if not groups:
        raise Failure(
            f"Workshop item {item} isn't in {'group ' + args.group if args.group else 'any group'} in"
            f" {proj.settings_path}, so nothing changed. To unsubscribe from an item no group loads:"
            f" {tool_command(proj, 'unsubscribe', item)}"
        )
    needs, unknown = dependents(proj, item, groups, place)
    problems = []
    if needs:
        problems.append(
            f"these need Workshop item {item}: {'; '.join(needs)}. Take them out first, or the whole group"
        )
    if unknown:
        problems.append(
            f"can't tell whether these need Workshop item {item}: {'; '.join(unknown)}. Nothing changed"
        )
    if problems:
        raise Failure("\n".join(problems))
    package_id = next(
        m.package_id for g in groups for m in g.mods if m.workshop_id == item
    )
    text, config, left, removed = remove_from_settings(proj, item, args.group)
    assert config.tests is not None
    still = {m.workshop_id for m in config.tests.base_mods} | {m.workshop_id for g in config.tests.groups for m in g.mods}  # fmt: skip
    changes = [(proj.root / proj.settings_path, proj.text, text)]
    untested = False
    still.update(m.workshop_id for m in proj.scenario_mods)
    if item not in still:
        old = read_text(proj.tested_path)
        if old is not None:
            rows = parse_rows(old, MOD_HEADER, proj.tested_path)
            kept = [tuple(row) for row in rows if row[1] != f"workshop {item}"]
            if len(kept) != len(rows):
                changes.append((proj.tested_path, old, tested_text(kept)))
                untested = True
    unsubscribed = None
    if item in still or args.keep_subscribed:
        replace_files(changes)
    else:
        # Steam's state changes only once the files are known to be as read. If they can't be written, or anything
        # else stops it, leaving the with block puts the subscription back.
        with Steam(steam_library(place)) as steam:
            check_unchanged(changes)
            unsubscribed = steam.unsubscribe(item)
            with shielded():
                replace_files(changes)
                steam.keep()
    for name in left:
        say(f"Took Workshop item {item} out of group {name} in {proj.settings_path}.")
    for name in removed:
        say(
            f"Removed group {name} from {proj.settings_path}, as it loaded no other mod."
        )
    if item in still:
        by = (
            "tests.base_mods"
            if item in {m.workshop_id for m in tests.base_mods}
            else "Another group"
        )
        say(
            f"{by} still loads it, so it stays subscribed and in {tests.tested_mods or 'the tested list'}."
        )
        return 0
    if untested:
        say(f"Took its line out of {proj.tested_name}.")
    if unsubscribed is None:
        say("It stays subscribed, as --keep-subscribed asks.")
    else:
        say(
            f"{'Unsubscribed from' if unsubscribed else 'It was not subscribed to'} Workshop item {item}."
        )
    if found := mentions(proj, [item, package_id]):
        say("The repository still names it here, to review by hand:")
        for line in found:
            say(f"  {line}")
    return 0


# ----- The command line


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    inventory = commands.add_parser(
        "inventory",
        help="list every RimWorld Workshop subscription, including items outside the test groups",
        description="Print a TSV of subscriptions, installed versions, UTC update times and SHA-256 hashes. "
        "Sign in to Steam and close RimWorld for a live inventory.",
    )
    inventory.add_argument(
        "--offline",
        action="store_true",
        help="use this library's cached subscription markers, which may be stale or include other accounts",
    )
    for name in ("status", "list"):
        command = commands.add_parser(name)
        command.add_argument(
            "--mod",
            action="append",
            metavar="DIR",
            help="list the mod in DIR; give it again for more",
        )
        command.add_argument(
            "--base",
            action="append",
            metavar="DIR",
            help="list the base mod in DIR, which must have a base mod's package ID, in that base mod's place",
        )
        command.add_argument(
            "--groups",
            action="store_true",
            help="with --mod or --base, include base, scenario and group mods too",
        )
    commands.choices["list"].add_argument(
        "--out", required=True, help="the file to write the list in"
    )
    add = commands.add_parser("add")
    add.add_argument("item", help="the Workshop item's ID")
    add.add_argument(
        "--group",
        required=True,
        help="the group of tests to add it to; a new one needs --config",
    )
    add.add_argument(
        "--config",
        action="append",
        metavar="NAME",
        help="a new group's configuration; give it again for more",
    )
    remove = commands.add_parser("remove")
    remove.add_argument("item", help="the Workshop item's ID")
    remove.add_argument("--group", help="take it out of this group only")
    remove.add_argument(
        "--keep-subscribed",
        action="store_true",
        help="leave the Steam subscription as it is",
    )
    for name in ("subscribe", "unsubscribe"):
        command = commands.add_parser(name)
        command.add_argument(
            "items", nargs="+", metavar="ITEM", help="a Workshop item's ID"
        )
        command.add_argument(
            "--timeout",
            type=float,
            default=600 if name == "subscribe" else 60,
            help="seconds to wait for Steam",
        )
    commands.add_parser("record").add_argument(
        "--results",
        required=True,
        help="a run's results folder, with its outcomes.tsv and mods.tsv",
    )
    commands.add_parser("sum").add_argument("folder", help="a mod's folder")
    commands.add_parser("differ").add_argument(
        "list", help="a list the list command wrote"
    )
    commands.add_parser("game")
    args = parser.parse_args(argv)
    try:
        # SIGTERM and SIGHUP stop it as Ctrl-C does, putting back what it changed.
        with bootstrap.stopping():
            return {
                "inventory": command_inventory,
                "status": command_status,
                "list": command_list,
                "add": command_add,
                "remove": command_remove,
                "subscribe": command_subscribe,
                "unsubscribe": command_unsubscribe,
                "record": command_record,
                "sum": command_sum,
                "differ": command_differ,
                "game": command_game,
            }[args.command](args)
    except Failure as e:
        if args.command == "inventory":
            print(f"FAILED: {e}", file=sys.stderr)
        else:
            say(f"FAILED: {e}")
        return 2
    except KeyboardInterrupt as e:
        with contextlib.suppress(OSError):  # The terminal may have closed.
            say("Stopped.")
        return bootstrap.stop_code(e)


if __name__ == "__main__":
    sys.exit(main())
