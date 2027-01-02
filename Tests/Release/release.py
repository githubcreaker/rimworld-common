#!/usr/bin/env python3
"""Checks a release of a RimWorld mod, makes its download and tests that download in the game. RELEASE.md here says
how, and how to use it in another mod's repository: the mod's own settings are in Tests/Release/release.toml in the mod.

From the repository root, with Python 3.14 or later and nothing to install:

    python3 -I Tests/run.py release check [--development] [--commit REV | --worktree]
    python3 -I Tests/run.py release qualify --out DIR [--commit REV | --worktree] [--only GROUP ...]
        [--config NAME ...] [--standalone] [--no-game] [--workshop DIR]
    python3 -I Tests/run.py release verify --report DIR/release-report.json [--report ...] [--explained FILE]
        [--staging DIR]
    python3 -m unittest discover -s <this folder>      (this tool's own tests)

check reads a commit, HEAD unless --commit names another, in a clone made for it, so edits not committed play no part:
the commit's release.toml too. It checks the XML, the version everywhere it is written, the changelog, what About.xml
declares, the files in the mod's folder, the translation keys the code names, and the docs. With --worktree it reads
the files as they are instead, committed or not. Between releases, --development allows an Unreleased section and
an annotated version tag on an earlier commit in the same history.

qualify checks the same in a clone in DIR, then builds the DLL again and compares it with the committed one, makes the
download, <package>-<version>.zip, checks it, extracts it, and runs the mod's in-game tests on that extracted copy,
once for each group of tests release.toml lists. DIR/release-report.json says what ran and whether the download may be
published. --only and --config leave out the other groups and configurations, as when a failed one is run again. With
--standalone the shared runner starts each scenario in a process of its own.

verify checks a qualified download again without building or testing: the tag, the report, the ZIP and its checksum,
and the files of the tagged commit. Given several reports of the same download, it needs each result to have passed in
one of them and a cause in the --explained file for each that failed. With --staging it also checks the folder to
upload to the Steam Workshop.

Nothing here tags, pushes or uploads: publishing stays a separate step, done by hand.
"""

import argparse
import contextlib
import datetime
import hashlib
import io
import json
import ntpath
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NoReturn
from urllib.parse import quote

# The pinned launcher also runs this module directly with python3 -I.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import bootstrap

bootstrap.require_python()
bootstrap.leave_git_hook()
import tomllib

import xmlcheck
from bootstrap import LOCK, pin_text

SETTINGS = "Tests/Release/release.toml"
COMMON = HERE.parent
RIMWORLD_VERSION = "1.7"
DLCS = ("Royalty", "Ideology", "Biotech", "Anomaly", "Odyssey")
HARMONY_DLL = f"{RIMWORLD_VERSION}/Assemblies/0Harmony.dll"
WORKSHOP_ID = "About/PublishedFileId.txt"  # the Workshop item's ID, which the game writes on the first upload
# Files the game, a mod manager or release.py read by name, which a mod must give in this case: on macOS another
# case reads as the same file.
NAMED_FILES = (
    "About/About.xml",
    "About/Manifest.xml",
    "About/ModIcon.png",
    "About/Preview.png",
    WORKSHOP_ID,
    "LoadFolders.xml",
)
REPORT = "release-report.json"
SHARED_RUNNER = ("{python}", "-I", "{common}/run.py", "game")
INVENTORY = "inventory.txt"
MOD_FIELDS = ("package_id", "source", "version", "updated", "steam_version", "sha256")
CHANGED_IN_RUN = "changed during the run"
# The first line of the test runner's outcomes.tsv. RELEASE.md here says what each column holds.
OUTCOMES_HEADER = (
    "config\tscenario\toutcome\tchecks\tearly_errors\tmods\tskipped\tproblems"
)
# What About.xml can declare about the game and other mods. release.toml lists what the mod declares, as reviewed;
# any of these it doesn't list must be absent or empty. The game reads the VERSIONED ones for the version it runs:
# a <...ByVersion> element's entry for that version, even an empty one, takes the place of the plain list.
PLAIN = ("supportedVersions", "forceLoadAfter", "forceLoadBefore")
VERSIONED = ("modDependencies", "loadAfter", "loadBefore", "incompatibleWith")
DECLARATIONS = PLAIN + VERSIONED
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
# The MSBuild properties that, set to false, leave the DLL's version to something other than <Version>.
GENERATED_VERSIONS = (
    "GenerateAssemblyInfo",
    "GenerateAssemblyVersionAttribute",
    "GenerateAssemblyFileVersionAttribute",
    "GenerateAssemblyInformationalVersionAttribute",
)
GAME_VERSION = re.compile(r"[0-9]+\.[0-9]+")
# A name release.py makes a folder or file of, or passes to the test runner: one part of a path, never . or ..
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
WORKSHOP_ITEM = re.compile(r"[1-9][0-9]*")
# The game reads a Workshop ID as an unsigned 64-bit number, and takes one it can't read, as it does 0, for no item.
LARGEST_WORKSHOP_ID = 2**64 - 1
A_WORKSHOP_ID = f"a Steam Workshop item's ID, a number from 1 to {LARGEST_WORKSHOP_ID}"


def tag_name_problem(name):
    """Why git can't take a name for a tag, by its rules for a reference's name, or None. Only letters, digits, ., -,
    _, / and braces are allowed here, which leaves out the characters git refuses."""
    if not re.fullmatch(r"[A-Za-z0-9._/{}-]+", name):
        return "give letters, digits, '.', '-', '_', '/' or braces only"
    parts = name.split("/")
    if any(not part for part in parts):
        return "it starts or ends with /, or has two in a row"
    if any(part.startswith(".") or part.endswith(".lock") for part in parts):
        return "a part between slashes starts with . or ends with .lock"
    if ".." in name or name.endswith("."):
        return "it holds .. or ends with ."
    return None


def package_id_problem(text, dependency=False):
    """Why the game doesn't take text as a mod's `packageId`, or None, as ModMetaData.TryParsePackageId and
    ModMetaData.ValidateDependencies judge it: 2 to 60 letters, digits and dots, read as written, with a dot but not
    first or last, and never two in a row. A mod's own, unlike a dependency's, can't hold the word `Ludeon`, which the
    game keeps for its own content."""
    if not all(c.isascii() and (c.isalnum() or c == ".") for c in text) or not 2 <= len(text) <= 60:  # fmt: skip
        return "it must be 2 to 60 letters, digits and dots, with nothing around them"
    if "." not in text:
        return "it must have a dot"
    if text.startswith(".") or text.endswith(".") or ".." in text:
        return "it can't start or end with a dot, or have two in a row"
    if not dependency and "ludeon" in text.lower():
        return "the game keeps the word Ludeon for its own content"
    return None


def is_workshop_id(text):
    # Compared by length first: Python won't convert a number of thousands of digits.
    return (
        bool(WORKSHOP_ITEM.fullmatch(text))
        and len(text) <= len(str(LARGEST_WORKSHOP_ID))
        and int(text) <= LARGEST_WORKSHOP_ID
    )


# The earliest time a ZIP can hold, the same for every file of every build.
ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def say(text=""):
    print(text, flush=True)


def decoded(data, name):
    """A text file's contents; fails, naming the file, where it isn't UTF-8."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise Failure(f"{name}: invalid UTF-8 at byte {e.start}") from None


def run(args, cwd, env=None, check=True):
    """Runs a command and returns what it printed, stdout and stderr together."""
    done = subprocess.run(
        args,
        check=False,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    if check and done.returncode != 0:
        raise Failure(
            f"{' '.join(str(a) for a in args)} exited with {done.returncode}:\n{done.stdout.strip()}"
        )
    return done


def git(repo, *args):
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=False, capture_output=True
    )
    if done.returncode != 0:
        raise Failure(
            f"git {' '.join(args)} exited with {done.returncode}: {done.stderr.decode(errors='replace').strip()}"
        )
    return done.stdout


def git_text(repo, *args):
    return git(repo, *args).decode().strip()


def tagged_commit(repo, tag):
    """The commit a tag points to, through an annotated tag too, or None if there is no such tag."""
    done = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/tags/{tag}^{{commit}}",
        ],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return done.stdout.decode().strip() if done.returncode == 0 else None


def repository_root():
    """The mod is selected by the caller, independently of this tool's checkout."""
    done = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        check=False,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise Failure(f"{Path.cwd()} isn't in a git repository")
    return Path(done.stdout.strip()).resolve()


def expand(args, values):
    """A command with each {name} given in values replaced; other braces are left as they are."""
    expanded = []
    for arg in args:
        for name, value in values.items():
            arg = arg.replace("{" + name + "}", str(value))
        expanded.append(arg)
    return expanded


class Failure(Exception):
    """A step that couldn't go on."""


# ----- The settings


@dataclass(frozen=True)
class Mod:
    """Another mod, from the Steam Workshop, that a group of tests loads."""

    workshop_id: str
    package_id: str
    name: str


@dataclass(frozen=True)
class Group:
    """One run of the in-game tests: its configurations, and the other mods it loads, in load order."""

    name: str
    configs: tuple
    mods: tuple = ()


@dataclass(frozen=True)
class Build:
    project: str  # the C# project, from the repository's root
    dll: str  # the DLL it builds, from the mod's folder
    command: tuple  # the Release build, run from the repository's root


@dataclass(frozen=True)
class Translations:
    key_prefix: (
        str  # every key the code names that starts with this must have an English text
    )
    code: tuple  # the folders of C# code to search, from the repository's root
    test_languages: str | None  # optional test overlay, outside the shipped mod
    def_fields: dict  # optional local Def types and their translated fields
    gender_arguments: tuple  # names with an underscore, such as `LOVER_sex`


@dataclass(frozen=True)
class Tests:
    runner: tuple  # the command that runs the tests, from the repository's root
    scenarios: tuple  # each launch a configuration runs
    configs: dict  # each configuration, with the expansions it loads
    groups: tuple
    expansion_skips: dict  # a check skipped as expected without this expansion
    mod_skips: dict  # a check skipped as expected without any of these mods
    without_mod: tuple = ()  # the scenarios that run without the mod itself
    runner_mods: tuple = ()  # the mods the runner loads itself, as a test harness, by package ID, lower-cased
    base_mods: tuple = ()  # the Workshop items every launch loads besides a group's mods, as Harmony
    # The list of the versions last tested, which workshop.py keeps, from the repository's root.
    tested_mods: str | None = None


@dataclass(frozen=True)
class Config:
    """release.toml: what this tool needs to know of the mod. RELEASE.md here describes each setting."""

    where: str
    folder: str
    package: str
    package_id: str
    manifest_identifier: str | None
    workshop_id: (
        str | None
    )  # the Workshop item a release updates; None for the first publication
    files: tuple
    copies: dict
    declarations: dict  # what the game reads for every supported version
    declarations_by_version: (
        dict  # what differs for one version: {version: {declaration: list}}
    )
    changelog: str
    tag: str
    manual_checks: tuple
    lint: tuple
    build: Build | None
    translations: Translations | None
    tests: Tests | None
    metadata: xmlcheck.Metadata | None = None

    def tag_for(self, version):
        return self.tag.replace("{version}", version)

    def checklist(self):
        """Manual checks to record at qualification and confirm at verification."""
        checks = list(self.manual_checks)
        if self.tests is None:
            checks.append(
                f"{self.where} gives no in-game tests: load the download in RimWorld and check it by hand."
            )
        return checks

    def reviewed(self, version, tag):
        """The list reviewed for a declaration the game reads for one version."""
        return self.declarations_by_version.get(version, {}).get(
            tag, self.declarations.get(tag, [])
        )


def load_config(text, where=Path(SETTINGS).name):
    """The settings in release.toml's text; fails on one missing, of the wrong type, or that this tool doesn't know."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise Failure(f"{where} isn't valid TOML: {e}") from None

    def fail(name, message) -> NoReturn:
        raise Failure(f"{where}: {name} {message}")

    def table(parent, key, name, known, required=True):
        value = parent.get(key)
        if value is None:
            if required:
                fail(name, "is missing")
            return None
        if not isinstance(value, dict):
            fail(name, "must be a table")
        for unknown in sorted(set(value) - set(known or value)):
            fail(f"{name}.{unknown}", "isn't a setting release.py knows")
        return value

    def string(parent, key, name, default=None):
        value = parent.get(key, default)
        if value is None:
            fail(name, "is missing")
        if not isinstance(value, str) or not value:
            fail(name, "must be a string, not empty")
        return value

    def strings(parent, key, name, required=True, empty=True):
        value = parent.get(key)
        if value is None:
            if required:
                fail(name, "is missing")
            return ()
        if not empty and not value:
            fail(name, "must list at least one")
        if not isinstance(value, list) or not all(
            isinstance(v, str) and v for v in value
        ):
            fail(name, "must be a list of strings, none empty")
        return tuple(value)

    def command(parent, key, name):
        return strings(parent, key, name, empty=False)

    def relative(value, name):
        """A path in the repository, from its root, that can't lead out of it."""
        if problem := path_problem(value):
            fail(
                name,
                f"is {value!r}: {problem}, where a path from the repository's root is needed",
            )
        return value

    def one_name(value, name):
        """A name release.py makes a folder or file of: one part of a path."""
        if not NAME.fullmatch(value):
            fail(name, f"is {value!r}: give letters, digits, '.', '-' or '_' only, starting with a letter or digit")  # fmt: skip
        return value

    def workshop_item(value, name):
        if not is_workshop_id(value):
            fail(name, f"is {value!r}, not {A_WORKSHOP_ID}")
        return value

    def workshop_mods(parent, key, name):
        """A list of Steam Workshop items, each with its ID, package ID and name."""
        value = parent.get(key, [])
        if not isinstance(value, list):
            fail(name, "must be a list of tables")
        mods = []
        for j, item in enumerate(value):
            item = table({"m": item}, "m", f"{name}[{j}]", ("workshop_id", "package_id", "name"))  # fmt: skip
            assert item is not None
            mods.append(
                Mod(
                    workshop_item(string(item, "workshop_id", f"{name}[{j}].workshop_id"), f"{name}[{j}].workshop_id"),
                    string(item, "package_id", f"{name}[{j}].package_id"),
                    string(item, "name", f"{name}[{j}].name"),
                )
            )  # fmt: skip
        items, package_ids = set(), set()
        for j, mod in enumerate(mods):
            if problem := package_id_problem(mod.package_id):
                fail(f"{name}[{j}].package_id", f"is {mod.package_id!r}, which the game doesn't take: {problem}")  # fmt: skip
            if mod.workshop_id in items:
                fail(f"{name}[{j}]", f"gives Workshop item {mod.workshop_id} again")
            if mod.package_id.lower() in package_ids:
                fail(f"{name}[{j}]", f"gives package ID {mod.package_id} again: the game loads one mod of a package ID")  # fmt: skip
            items.add(mod.workshop_id)
            package_ids.add(mod.package_id.lower())
        return tuple(mods)

    top = data
    for unknown in sorted(
        set(top) - {"mod", "release", "build", "translations", "tests"}
    ):
        fail(f"[{unknown}]", "isn't a section release.py knows")
    mod = table(
        top,
        "mod",
        "mod",
        (
            "folder", "package", "package_id", "manifest_identifier", "workshop_id", "files", "copies",
            "declarations", "metadata",
        ),
    )  # fmt: skip
    assert mod is not None
    folder = relative(string(mod, "folder", "mod.folder").rstrip("/"), "mod.folder")
    package = one_name(string(mod, "package", "mod.package"), "mod.package")
    workshop_id = mod.get("workshop_id")
    if workshop_id is not None:
        workshop_id = workshop_item(
            string(mod, "workshop_id", "mod.workshop_id"), "mod.workshop_id"
        )
    files = strings(mod, "files", "mod.files")
    for path in files:
        if problem := path_problem(path):
            fail("mod.files", f"lists {path!r}: {problem}")
        if path == WORKSHOP_ID:
            fail("mod.files", f"lists {WORKSHOP_ID}, which never goes in the download")
    copies = table(mod, "copies", "mod.copies", None, required=False) or {}
    for path, original in copies.items():
        if path not in files:
            fail(f"mod.copies.{path!r}", "isn't one of mod.files")
        if not isinstance(original, str) or not original:
            fail(f"mod.copies.{path!r}", "must name a file in the repository")
        relative(original, f"mod.copies.{path!r}")
    section = table(mod, "declarations", "mod.declarations", None, required=False) or {}
    declarations, declarations_by_version = {}, {}
    for key in section:
        name = f"mod.declarations.{key}"
        if key in DECLARATIONS:
            declarations[key] = list(strings(section, key, name))
        elif GAME_VERSION.fullmatch(key):
            versioned = table(section, key, f"mod.declarations.{key!r}", VERSIONED)
            assert versioned is not None
            declarations_by_version[key] = {
                tag: list(strings(versioned, tag, f"mod.declarations.{key!r}.{tag}"))
                for tag in versioned
            }
        else:
            fail(name, f"isn't a declaration release.py knows, one of {', '.join(DECLARATIONS)}, or a version, as \"1.6\"")  # fmt: skip
    for version in declarations_by_version:
        if version not in declarations.get("supportedVersions", []):
            fail(f"mod.declarations.{version!r}", "is for a version mod.declarations.supportedVersions doesn't list")  # fmt: skip
    manifest_identifier = mod.get("manifest_identifier")
    if manifest_identifier is not None:
        manifest_identifier = string(
            mod, "manifest_identifier", "mod.manifest_identifier"
        )

    metadata = None
    details = table(
        mod,
        "metadata",
        "mod.metadata",
        ("name", "github", "manifest_branch", "preview_ratio"),
        required=False,
    )
    if details is not None:
        name = string(details, "name", "mod.metadata.name")
        github = string(details, "github", "mod.metadata.github")
        if not re.fullmatch(r"[\w-]+/[\w.-]+", github, re.ASCII) or github.endswith(
            ("/.", "/..")
        ):
            fail("mod.metadata.github", "must be a GitHub owner/repository")
        manifest_uri = None
        if "About/Manifest.xml" in files or manifest_identifier is not None:
            branch = string(details, "manifest_branch", "mod.metadata.manifest_branch")
            if problem := tag_name_problem(branch):
                fail("mod.metadata.manifest_branch", f"is invalid: {problem}")
            manifest_uri = f"https://raw.githubusercontent.com/{github}/{quote(branch)}/{quote(folder)}/About/Manifest.xml"
        elif "manifest_branch" in details:
            fail(
                "mod.metadata.manifest_branch",
                "requires About/Manifest.xml in mod.files",
            )
        ratio = details.get("preview_ratio")
        if ratio is not None:
            if not (
                isinstance(ratio, list)
                and len(ratio) == 2
                and all(type(v) is int and v > 0 for v in ratio)
            ):
                fail(
                    "mod.metadata.preview_ratio",
                    "must be two positive integers, e.g. [16, 9]",
                )
            if xmlcheck.PREVIEW not in files:
                fail(
                    "mod.metadata.preview_ratio",
                    f"requires {xmlcheck.PREVIEW} in mod.files",
                )
        metadata = xmlcheck.Metadata(
            name,
            f"https://github.com/{github}",
            manifest_uri,
            tuple(ratio) if ratio else None,
        )

    release = (
        table(top, "release", "release", ("changelog", "tag", "manual_checks", "lint"), required=False)
        or {}
    )  # fmt: skip
    lint = release.get("lint", [])
    if not isinstance(lint, list):
        fail("release.lint", "must be a list of commands")
    lint = tuple(
        command({"c": c}, "c", f"release.lint[{i}]") for i, c in enumerate(lint)
    )
    tag = string(release, "tag", "release.tag", "v{version}")
    if "{version}" not in tag:
        fail("release.tag", "must hold {version}")
    if problem := tag_name_problem(tag.replace("{version}", "1.2.3")):
        fail(
            "release.tag",
            f"is {tag!r}, which git can't take as a tag's name: {problem}",
        )
    changelog = relative(
        string(release, "changelog", "release.changelog", "CHANGELOG.md"),
        "release.changelog",
    )

    build = None
    if (section := table(top, "build", "build", ("project", "dll", "command"), required=False)) is not None:  # fmt: skip
        build = Build(
            relative(string(section, "project", "build.project"), "build.project"),
            string(section, "dll", "build.dll"),
            command(section, "command", "build.command"),
        )
        if build.dll not in files:
            fail("build.dll", f"is {build.dll}, which mod.files doesn't list")

    translations = None
    if (section := table(top, "translations", "translations", ("key_prefix", "code", "test_languages", "def_fields", "gender_arguments"), required=False)) is not None:  # fmt: skip
        overlay = None
        if "test_languages" in section:
            name = "translations.test_languages"
            overlay = relative(string(section, "test_languages", name), name)
            if overlay == folder or overlay.startswith(folder + "/"):
                fail(name, "must be outside the shipped mod")
        fields = (
            table(
                section, "def_fields", "translations.def_fields", None, required=False
            )
            or {}
        )
        translations = Translations(
            string(section, "key_prefix", "translations.key_prefix"),
            tuple(
                relative(path, "translations.code")
                for path in strings(section, "code", "translations.code", empty=False)
            ),
            overlay,
            {
                tag: strings(fields, tag, f"translations.def_fields.{tag}", empty=False)
                for tag in fields
            },
            strings(
                section,
                "gender_arguments",
                "translations.gender_arguments",
                required=False,
            ),
        )

    tests = None
    if (section := table(top, "tests", "tests", ("runner", "scenarios", "without_mod", "configs", "groups", "skips", "runner_mods", "base_mods", "tested_mods", "standard_configs"), required=False)) is not None:  # fmt: skip
        configs = table(section, "configs", "tests.configs", None)
        assert configs is not None
        configs = {
            one_name(name, "a name in tests.configs"): strings(configs, name, f"tests.configs.{name}")
            for name in configs
        }  # fmt: skip
        standard = section.get("standard_configs", False)
        if not isinstance(standard, bool):
            fail("tests.standard_configs", "must be true or false")
        if standard:
            for key, expected in (("core", ()), ("all", DLCS)):
                if configs.get(key) != expected:
                    fail(
                        f"tests.configs.{key}",
                        f"must be {list(expected)} when tests.standard_configs is true",
                    )
        scenarios = tuple(
            one_name(s, "tests.scenarios")
            for s in strings(section, "scenarios", "tests.scenarios", empty=False)
        )
        without_mod = strings(section, "without_mod", "tests.without_mod", required=False)  # fmt: skip
        for scenario in without_mod:
            if scenario not in scenarios:
                fail("tests.without_mod", f"names {scenario!r}, which tests.scenarios doesn't")  # fmt: skip
        groups = section.get("groups")
        if not isinstance(groups, list) or not groups:
            fail("[[tests.groups]]", "must list at least one group")
        found = []
        for i, entry in enumerate(groups):
            name = f"tests.groups[{i}]"
            entry = table({"g": entry}, "g", name, ("name", "configs", "mods"))
            assert entry is not None
            group_configs = strings(entry, "configs", f"{name}.configs", empty=False)
            if len(set(group_configs)) != len(group_configs):
                fail(f"{name}.configs", "names a configuration twice")
            for config in group_configs:
                if config not in configs:
                    fail(
                        f"{name}.configs",
                        f"names {config!r}, which tests.configs doesn't",
                    )
            mods = workshop_mods(entry, "mods", f"{name}.mods")
            group_name = one_name(string(entry, "name", f"{name}.name"), f"{name}.name")
            found.append(Group(group_name, group_configs, tuple(mods)))
        if len({g.name for g in found}) != len(found):
            fail("[[tests.groups]]", "gives a name twice")
        expansion_skips, mod_skips = {}, {}
        for check, rule in (table(section, "skips", "tests.skips", None, required=False) or {}).items():  # fmt: skip
            name = f"tests.skips.{check!r}"
            rule = table({"r": rule}, "r", name, ("expansion", "mods"))
            assert rule is not None
            if ("expansion" in rule) == ("mods" in rule):
                fail(name, "must give an expansion or mods, one of the two")
            if "expansion" in rule:
                expansion = string(rule, "expansion", f"{name}.expansion")
                known = sorted({e for loaded in configs.values() for e in loaded})
                if expansion not in known:
                    fail(f"{name}.expansion", f"is {expansion!r}, which no configuration in tests.configs loads: {', '.join(known) or 'none'}")  # fmt: skip
                expansion_skips[check] = expansion
            else:
                mod_skips[check] = tuple(
                    m.lower()
                    for m in strings(rule, "mods", f"{name}.mods", empty=False)
                )
        base_mods = workshop_mods(section, "base_mods", "tests.base_mods")
        # An item is one mod, whichever group tests it: a package ID changed between groups would hide what needs it.
        first = {}
        for listed, entries in (("tests.base_mods", base_mods), *((f"tests.groups[{i}].mods", g.mods) for i, g in enumerate(found))):  # fmt: skip
            for j, entry in enumerate(entries):
                seen, package_id = first.setdefault(entry.workshop_id, (f"{listed}[{j}]", entry.package_id))  # fmt: skip
                if package_id.lower() != entry.package_id.lower():
                    fail(f"{listed}[{j}]", f"gives Workshop item {entry.workshop_id} as {entry.package_id}, but {seen} as {package_id}: give the package ID its About.xml has now in both")  # fmt: skip
        tested_mods = section.get("tested_mods")
        if tested_mods is not None:
            tested_mods = relative(string(section, "tested_mods", "tests.tested_mods"), "tests.tested_mods")  # fmt: skip
        tests = Tests(
            command(section, "runner", "tests.runner"),
            scenarios,
            configs,
            tuple(found),
            expansion_skips,
            mod_skips,
            without_mod,
            tuple(
                m.lower()
                for m in strings(
                    section, "runner_mods", "tests.runner_mods", required=False
                )
            ),
            base_mods,
            tested_mods,
        )

    package_id = string(mod, "package_id", "mod.package_id")
    if problem := package_id_problem(package_id):
        fail("mod.package_id", f"is {package_id!r}, which the game doesn't take: {problem}")  # fmt: skip
    return Config(
        where=where,
        folder=folder,
        package=package,
        package_id=package_id,
        manifest_identifier=manifest_identifier,
        workshop_id=workshop_id,
        files=files,
        copies=copies,
        declarations=declarations,
        declarations_by_version=declarations_by_version,
        changelog=changelog,
        tag=tag,
        manual_checks=strings(
            release, "manual_checks", "release.manual_checks", required=False
        ),
        lint=lint,
        build=build,
        translations=translations,
        tests=tests,
        metadata=metadata,
    )


def common_hashes(common=COMMON):
    """Executable files in the shared toolchain. Mod-specific inputs belong to the mod commit."""
    return bootstrap.common_hashes(common)


def common_revision(common=COMMON):
    root = common.parent
    if not (root / ".git").exists():
        return None
    try:
        return git_text(root, "rev-parse", "--verify", "HEAD^{commit}")
    except Failure:
        return None


def fingerprint(common=COMMON):
    """Only pin a revision whose checkout can reproduce these exact tools."""
    revision = common_revision(common)
    if not revision:
        raise Failure("Commit rimworld-common before pinning a revision")
    root = common.parent
    hashes = common_hashes(common)
    tracked = set(
        git_text(root, "ls-tree", "-r", "--name-only", revision, "Tests").splitlines()
    )
    if git(root, "diff", "--name-only", revision, "--", "Tests") or any(
        f"Tests/{name}" not in tracked for name in hashes
    ):
        raise Failure(
            "The shared tools have uncommitted changes. Use a clean rimworld-common checkout"
        )
    return pin_text(revision, hashes)


def read_config(source_dir):
    path = Path(source_dir) / SETTINGS
    if not path.exists():
        raise Failure(
            f"there is no {SETTINGS}; RELEASE.md, beside release.py, says what it holds"
        )
    return load_config(decoded(path.read_bytes(), SETTINGS), SETTINGS)


# ----- The source


@dataclass
class Source:
    """A checkout made for this run, of a commit of the repository or of a snapshot of its working tree."""

    dir: Path
    commit: str
    snapshot: bool


def clone(repo, rev, dest):
    commit = git_text(
        repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}"
    )
    git(repo, "clone", "--quiet", "--no-checkout", str(repo), str(dest))
    git(
        dest,
        "-c",
        "advice.detachedHead=false",
        "checkout",
        "--quiet",
        "--detach",
        commit,
    )
    return Source(Path(dest), commit, False)


def snapshot(repo, dest):
    """A commit, in a repository of its own, of the working tree's files that git doesn't ignore, committed or not."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for name in git(
        repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard"
    ).split(b"\0"):
        if not name:
            continue
        path = os.fsdecode(name)
        source, target = Path(repo) / path, dest / path
        if not os.path.lexists(source) or target.exists():
            continue  # deleted, or listed twice as a file in conflict is
        if source.is_dir() and not source.is_symlink():
            say(
                f"Note: {path.rstrip('/')} is a git repository of its own, which a commit would hold none of the files"
                " of, so the snapshot leaves it out"
            )
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), target)
        else:
            shutil.copy2(source, target)
    who = [
        "-c",
        "user.name=release.py",
        "-c",
        "user.email=release.py@localhost",
        "-c",
        "commit.gpgsign=false",
    ]
    git(dest, "-c", "init.defaultBranch=snapshot", "init", "--quiet")
    # Forced, as a committed file .gitignore matches is still committed: every file copied is the commit's.
    git(dest, "add", "--all", "--force")
    git(
        dest,
        *who,
        "commit",
        "--quiet",
        "--no-verify",
        "--allow-empty",
        "-m",
        "Snapshot of the working tree",
    )
    return Source(dest, git_text(dest, "rev-parse", "HEAD"), True)


def mod_files(repo, commit, folder):
    """The mod folder's files at a commit, by path in the folder: (git mode, content)."""
    files = {}
    listing = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", folder)
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode, kind, obj = meta.decode().split()
        path = os.fsdecode(name)[len(folder) + 1 :]
        content = git(repo, "cat-file", "blob", obj) if kind == "blob" else b""
        files[path] = (mode, content)
    return files


def package_files(files):
    """The files the download holds, from `mod_files`: all but the Workshop ID."""
    return {
        path: content for path, (_, content) in files.items() if path != WORKSHOP_ID
    }


# ----- The checks that need no game


def parse_xml(data):
    """The root element, or None for a file that isn't well-formed: the XML check reports that. The text is read as
    the game reads it, by its byte-order mark or else as UTF-8, whatever encoding it declares: other authors' mods
    declare some that Python's parser doesn't take, such as gb2312."""
    codec = next(
        (name for bom, name in xmlcheck.BOMS if data.startswith(bom)), "utf-8-sig"
    )
    try:
        return ET.fromstring(data.decode(codec, errors="replace"))
    except ET.ParseError:
        return None


def list_items(element, tag):
    """A list's items: each <li>'s text, or a dependency's <packageId>, with any <alternativePackageIds>, which the
    game takes in its place, after "or", as "brrainz.harmony or other.harmony"."""
    if tag == "modDependencies":
        return [
            " or ".join(
                [(li.findtext("packageId") or "").strip()]
                + [
                    (alt.text or "").strip()
                    for alt in li.findall("alternativePackageIds/li")
                ]
            )
            for li in element.findall("li")
        ]
    return [(li.text or "").strip() for li in element.findall("li")]


def declared(root, tag):
    """A declaration's plain list, empty when About.xml doesn't give it."""
    element = root.find(tag)
    return [] if element is None else list_items(element, tag)


def declared_by_version(root, tag):
    """The lists a <...ByVersion> element gives for a declaration, by version, as the game reads them: the version
    from the element's name, lower-cased and without its v; the first element of a version only; and an empty one
    as an empty list, which takes the plain list's place all the same. One marked IsNull gives None: the game then
    keeps the plain list."""
    element = root.find(tag + "ByVersion")
    if element is None or (element.get("IsNull") or "").lower() == "true":
        return {}  # marked IsNull, the whole element is null, and the game reads the plain list
    found = {}
    for child in element:
        version = child.tag.lower().removeprefix("v")
        if version not in found:
            null = (child.get("IsNull") or "").lower() == "true"
            found[version] = None if null else list_items(child, tag)
    return found


def attribute_effect(name, role):
    """What the game makes of an attribute on an element of a declaration in About.xml, by the element's role: the
    declaration, a <...ByVersion> element, a version's entry in it, a list's item, or a value inside an item. None
    for IsNull on a version's entry, which release.py reads: the game then keeps the plain list."""
    if name == "IsNull":
        return {
            "declaration": "the game then reads no list at all",
            "by version": "the game then ignores the element, and reads the plain lists for every version",
            "version": None,
            "item": "the game then reads a null entry",
        }.get(role, "the game then reads no value")
    if name in ("MayRequire", "MayRequireAnyOf"):
        if role == "item":
            some = "those mods are" if name == "MayRequire" else "one of those mods is"
            return f"the game reads the entry only while {some} active"
        return "the game ignores it there, though it reads as a condition"
    return "release.py doesn't know what the game makes of it"


def attribute_problems(root):
    """Attributes in About.xml's declarations, which make what the game reads differ from the elements' text, so
    that it can't be compared with what was reviewed: an entry marked MayRequire, say, depends on which mods are
    active."""
    places = []
    for tag in DECLARATIONS:
        element = root.find(tag)
        if element is not None:
            places.append((element, "declaration", f"<{tag}>"))
            places += items(element, f"<{tag}>")
    for tag in VERSIONED:
        element = root.find(tag + "ByVersion")
        if element is not None:
            places.append((element, "by version", f"<{tag}ByVersion>"))
            for entry in element:
                where = f"<{entry.tag}> in <{tag}ByVersion>"
                places.append((entry, "version", where))
                places += items(entry, where)
    problems = []
    for node, role, where in places:
        for name, value in node.attrib.items():
            if (effect := attribute_effect(name, role)) is not None:
                problems.append(
                    f'About/About.xml: {where} has {name}="{value}": {effect}, so mod.declarations can\'t review'
                    " what the game reads; release.py reviews only plain lists"
                )
    return problems


def items(element, where):
    """A list's items, and the values inside them, as (element, role, where) for `attribute_problems`."""
    found = []
    for item in element:
        name = (item.findtext("packageId") or item.text or "").strip()
        place = (
            f"the <{item.tag}> {name!r} in {where}"
            if name
            else f"a <{item.tag}> in {where}"
        )
        found.append((item, "item", place))
        found += [
            (inner, "value", f"<{inner.tag}> in {place}")
            for inner in item.iter()
            if inner is not item
        ]
    return found


def effective(root, tag, version):
    """What the game reads for a declaration when it runs this version, and the element it comes from."""
    by_version = declared_by_version(root, tag)
    if by_version.get(version) is not None:
        return by_version[version], f"<{tag}ByVersion><v{version}>"
    return declared(root, tag), f"<{tag}>"


def loaded_folders(files, version):
    """The mod's folders the game always loads for a version, according to `xmlcheck`. Use the folders in `LoadFolders.xml`,
    or else the version's folder or the nearest one, Common and the mod's own folder ("")."""
    entries = {}
    name = next(
        (p for p in sorted(files, key=lambda p: p != "LoadFolders.xml") if p.lower() == "loadfolders.xml"),
        None,
    )  # fmt: skip
    if name is not None:
        try:
            entries = xmlcheck.load_folder_entries(xmlcheck.parse(files[name][1]))
        except xmlcheck.Malformed:
            pass  # the XML check reports it
    top = {p.split("/")[0] for p in files if "/" in p}
    return [
        f
        for f, conditional in xmlcheck.folders_for(version, top, entries)
        if not conditional
    ]


def mod_version(about):
    return (about.findtext("modVersion") or "").strip() if about is not None else None


def metadata_problems(config, files, evaluated):
    """What release.toml requires of the mod's metadata: its package ID and identifier, the declarations reviewed, a
    version of three numbers, and, for a mod with code, a DLL the game loads for each supported version, and the
    version in the Release build MSBuild evaluates, as {property: value}, or a description of why it couldn't, with
    nothing else to give the DLL another. The XML check has the rest, the version the same in About.xml, Manifest.xml
    and the project among them. Returns the version and the problems."""
    problems = []
    if "About/About.xml" not in files:
        problems.append(f"{config.folder} has no About/About.xml")
    about = parse_xml(files.get("About/About.xml", (None, b""))[1])
    version = mod_version(about)
    if about is not None:
        if (about.findtext("packageId") or "") != config.package_id:
            problems.append(f"About/About.xml: the packageId isn't {config.package_id}")
        review = f"if the change is meant, review it and update mod.declarations in {config.where}"
        problems += attribute_problems(about)
        for tag in PLAIN:
            reviewed = config.declarations.get(tag, [])
            if (found := declared(about, tag)) != reviewed:
                problems.append(
                    f"About/About.xml: <{tag}> declares {found}, where {reviewed} was reviewed; {review}"
                )
        for supported in declared(about, "supportedVersions"):
            for tag in VERSIONED:
                reviewed = config.reviewed(supported, tag)
                found, source = effective(about, tag, supported)
                if found != reviewed:
                    problems.append(
                        f"About/About.xml: for {supported}, the game reads {found} from {source}, where {reviewed}"
                        f" was reviewed for <{tag}>; {review}"
                    )
        if config.build:
            for supported in declared(about, "supportedVersions"):
                folders = loaded_folders(files, supported)
                if not any(
                    p.startswith(f"{f}/Assemblies/" if f else "Assemblies/") and p.lower().endswith(".dll")
                    for f in folders
                    for p in files
                ):  # fmt: skip
                    problems.append(
                        f"About/About.xml supports {supported}, but no folder the game loads for it, of"
                        f" {', '.join(f or '(the top)' for f in folders) or 'none'}, has a DLL in Assemblies"
                    )
    if config.manifest_identifier is not None:
        manifest = parse_xml(files.get("About/Manifest.xml", (None, b""))[1])
        if "About/Manifest.xml" not in files:
            problems.append(
                f"{config.folder} has no About/Manifest.xml, which {config.where} gives an identifier for"
            )
        elif (
            manifest is not None
            and (manifest.findtext("identifier") or "").strip()
            != config.manifest_identifier
        ):
            problems.append(
                f"About/Manifest.xml: the identifier isn't {config.manifest_identifier}"
            )
    if config.build and isinstance(evaluated, dict):
        # Set by the project, a Directory.Build.props or anything else MSBuild imports, these give the DLL a
        # version of their own; unset, each comes from <Version>.
        for name in ("AssemblyVersion", "FileVersion", "InformationalVersion"):
            if evaluated.get(name):
                problems.append(
                    f"{config.build.project}: MSBuild evaluates {name} as {evaluated[name]}, which would give the DLL"
                    " another version than <Version>; set none"
                )
        for name in GENERATED_VERSIONS:
            if evaluated.get(name, "").lower() == "false":
                problems.append(
                    f"{config.build.project}: MSBuild evaluates {name} as false, so the DLL's version wouldn't come"
                    " from <Version>"
                )
    if not version or not VERSION.fullmatch(version):
        problems.append(
            f"About/About.xml: the modVersion, {version!r}, isn't three numbers, as 1.2.3"
        )
    elif config.build and evaluated is not None:
        found = evaluated.get("Version") if isinstance(evaluated, dict) else evaluated
        if found != version:
            problems.append(
                f"{config.build.project}: MSBuild evaluates the Release build's version as {found}, not {version}"
            )
    return version, problems


def xml_problems(config, source_dir, version_files):
    """The XML check, xmlcheck.py: every XML file, and the mod's by where they are, as the game reads them."""
    try:
        found = xmlcheck.check(
            source_dir,
            mod=config.folder,
            version_files=version_files,
            translations_config=config.translations,
            metadata=config.metadata,
            report=say,
        )
    except ValueError as error:
        # A required input can be committed but absent from the checkout.
        return [f"XML: {error}"]
    return [f"XML: {path}:{line}: {message}" for path, line, message in found]


def evaluated_version(project, source_dir):
    """The version properties MSBuild evaluates for the Release build, as {name: value}, from what it prints on
    stdout alone, as warnings, such as one about its build server, go to stderr; a description in brackets when they
    can't be had."""
    # Without its build server, which has nothing to do for a few properties, and can warn as it starts.
    env = dict(os.environ, DOTNET_CLI_USE_MSBUILD_SERVER="0")
    names = (
        "Version",
        "AssemblyVersion",
        "FileVersion",
        "InformationalVersion",
        *GENERATED_VERSIONS,
    )
    try:
        done = subprocess.run(
            ["dotnet", "msbuild", project, "-nologo", "-p:Configuration=Release", *(f"-getProperty:{n}" for n in names)],
            check=False, cwd=source_dir, env=env, capture_output=True, encoding="utf-8", errors="replace",
        )  # fmt: skip
    except FileNotFoundError:
        return "(the .NET SDK isn't installed)"
    if done.returncode != 0:
        return f"(MSBuild failed, with {done.returncode}: {(done.stdout + done.stderr).strip()})"
    if done.stderr.strip():
        say(f"Note: MSBuild warned, as it read the version:\n{done.stderr.strip()}")
    try:
        found = json.loads(done.stdout)["Properties"]
        if not all(isinstance(found.get(n), str) for n in names):
            raise ValueError
    # Keep the parentheses so older interpreters can reach the version check.
    except (ValueError, KeyError, TypeError):  # fmt: skip
        return f"(MSBuild printed what isn't the properties asked for: {done.stdout.strip()!r})"
    return {n: found[n] for n in names}


def tag_problems(repo, tag, commit, snapshot_mode, must_exist, *, development=False):
    """The release's tag, if there is one yet, must be annotated, as git tag -a makes it, and point to the commit
    released."""
    problems = []
    tagged = tagged_commit(repo, tag)
    if tagged is None:
        if must_exist:
            problems.append(f"there is no tag {tag}")
        return problems
    kind = git_text(repo, "cat-file", "-t", f"refs/tags/{tag}")
    if kind != "tag":
        problems.append(
            f"the tag {tag} is a lightweight one; make it with git tag -a, so that it records who tagged and when"
        )
    if development:
        # A snapshot is a temporary commit in a separate repository. Its
        # real history ends at the mod checkout's HEAD.
        tip = "HEAD" if snapshot_mode else commit
        result = run(
            ["git", "merge-base", "--is-ancestor", tagged, tip], repo, check=False
        )
        if result.returncode == 1:
            problems.append(f"the tag {tag} is outside the history of {tip}")
        elif result.returncode:
            raise Failure(f"cannot check the history of {tag}: {result.stdout.strip()}")
    elif snapshot_mode:
        problems.append(
            f"the tag {tag} exists, at {tagged[:12]}, and a snapshot of the working tree isn't that commit"
        )
    elif tagged != commit:
        problems.append(f"the tag {tag} points to {tagged}, not to {commit}")
    return problems


def version_key(version):
    return tuple(int(n) for n in version.split("."))


def changelog_problems(
    text, version, name="CHANGELOG.md", *, development=False, tagged=False
):
    """Check numbered sections newest first. During development a single
    draft may precede them or stand alone before the first release."""
    problems = []
    sections = []
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            sections.append((line[3:].strip(), number, []))
        elif sections:
            sections[-1][2].append(line)
    if development and sections and sections[0][0] == "Unreleased":
        _, _, draft = sections.pop(0)
        if not any(line.strip() for line in draft):
            problems.append(f"{name}'s Unreleased section is empty")
        if not sections and not tagged:
            return problems
    seen = set()
    previous = None
    for heading, number, _ in sections:
        if not VERSION.fullmatch(heading):
            problems.append(
                f"{name}:{number}: the heading {heading!r} isn't a version, as ## 1.2.3"
            )
            continue
        if heading in seen:
            problems.append(f"{name}:{number}: version {heading} has a second section")
        elif previous and version_key(heading) >= version_key(previous):
            problems.append(
                f"{name}:{number}: version {heading} comes after {previous}, not before"
            )
        seen.add(heading)
        previous = heading
    if not sections:
        problems.append(f"{name} has no section for version {version}")
    elif sections[0][0] != version:
        problems.append(
            f"{name}'s first section is {sections[0][0]!r}, not this version, {version}"
        )
    elif not any(line.strip() for line in sections[0][2]):
        problems.append(f"{name}'s section for {version} is empty")
    return problems


def file_problems(config, files, originals):
    """The mod's files: those approved, each a plain file, and each copy the same as its original, whose content
    originals gives (None for one not there)."""
    problems = []
    folder = config.folder
    listed = set(files) - {WORKSHOP_ID}
    for path in sorted(listed - set(config.files)):
        problems.append(
            f"{folder}/{path} isn't an approved file; if it should ship, review it and add it to mod.files"
            f" in {config.where}"
        )
    for path in sorted(set(config.files) - listed):
        problems.append(f"{folder}/{path} is approved but not committed")
    cased = {}
    for path in sorted(files):
        for name in NAMED_FILES:
            if path.lower() == name.lower() and path != name:
                problems.append(
                    f"{folder}/{path} must be named {name}: on macOS the game reads it as that, and release.py"
                    " doesn't"
                )
        key = unicodedata.normalize("NFC", path).casefold()
        if key in cased:
            problems.append(
                f"{folder}/{cased[key]} and {folder}/{path} are the same file on macOS and Windows"
            )
        cased.setdefault(key, path)
    for path, (mode, _) in sorted(files.items()):
        if mode != "100644":
            problems.append(
                f"{folder}/{path} is committed with mode {mode}, not as a plain file (100644)"
            )
        problem = path_problem(path)
        if problem:
            problems.append(f"{folder}/{path}: {problem}")
    for path, original in sorted(config.copies.items()):
        if path in files and files[path][1] != originals.get(original):
            problems.append(f"{folder}/{path} isn't the same as {original}")
    problems += workshop_problems(
        config, files.get(WORKSHOP_ID, (None, None))[1], f"{folder}/{WORKSHOP_ID}"
    )
    return problems


def workshop_problems(config, content, where):
    """The Workshop ID file, by its content (None for none), against the item release.toml says a release updates:
    none for a first publication, which makes a new item, and that item's ID for a later one."""
    # As the game reads it: text, without a byte-order mark, between spaces and line breaks.
    found = (
        None
        if content is None
        else content.decode("utf-8-sig", errors="replace").strip(" \t\n\v\f\r")
    )
    if found is not None and not is_workshop_id(found):
        return [f"{where} doesn't hold {A_WORKSHOP_ID}"]
    if config.workshop_id is None and found is not None:
        problem = (
            f"{where} names Workshop item {found}, where {config.where} gives no mod.workshop_id, as for a first"
            " publication; to update that item, give its ID there"
        )
        return [problem]
    if config.workshop_id is not None and found is None:
        problem = (
            f"there is no {where}, where {config.where} gives Workshop item {config.workshop_id} to update; without"
            " it the game would make a new item"
        )
        return [problem]
    if config.workshop_id is not None and found != config.workshop_id:
        return [
            f"{where} names Workshop item {found}, not {config.workshop_id}, the one {config.where} gives"
        ]
    return []


# Keep quoted strings intact so that, for example, a URL doesn't start a
# comment. An apostrophe in a #region's name doesn't start a character. The
# literal second argument of Scribe_*.Look is a save field. Keys passed to
# helpers, returned from switches or held in arrays still count.
CS_TOKENS = (
    r"""//[^\n]*|/\*.*?\*/|'(?:\\[^\n]|[^'\\\n])*'"""
    r"|^[ \t]*\#[ \t]*(?:region|endregion|error|warning|pragma|line)\b[^\n]*"
    r"|\bScribe_\w+\s*\.\s*Look\s*(?:<[\w\s.,<>?\[\]]*>\s*)?"
    r'\(\s*ref\s+(?:[\w.]|\[[^\]"]*\])+\s*,\s*"[\w.]+"(?=\s*[,)])'
    r'|(?P<interpolated>\$@"|@\$"|\$+"{3,}|\$")'
    r'|@"(?P<verbatim>(?:""|[^"])*)"'
    r'|(?P<quotes>"{3,})(?P<raw>.*?)(?P=quotes)(?!")'
    r'|"(?P<literal>(?:\\[^\n]|[^"\\\n])*)"'
)
CS_CODE = re.compile(CS_TOKENS, re.DOTALL | re.MULTILINE)
# In a hole of an interpolated string, brackets say where it ends.
CS_HOLE = re.compile(CS_TOKENS + r"|(?P<bracket>[()\[\]{}:])", re.DOTALL | re.MULTILINE)


def cs_strings(text, at=0, hole=0):
    """Each string in C# code, as written, but one with holes: those are code, whose strings count instead, as in
    $"{"Key".Translate()}: {n}". hole is the number of braces that close the hole being read, or 0 for a whole file.
    Returns where a hole ends."""
    depth = 0
    while token := (CS_HOLE if hole else CS_CODE).search(text, at):
        at, kind = token.end(), token.lastgroup
        if kind == "interpolated":
            at = yield from cs_interpolated(text, at, token[0])
        elif kind == "bracket":
            if token[0] in "([{":
                depth += 1
            elif not depth:
                # The closing brace, or the colon before a format.
                end = text.find("}" * hole, token.start())
                return len(text) if end < 0 else end + hole
            elif token[0] != ":":
                depth -= 1
        elif kind:
            yield token[kind]
    return len(text)


def cs_interpolated(text, at, opening):
    """The strings of one interpolated string, read from after its opening quotes. Returns where it ends."""
    start, holes = at, False
    quotes, braces = opening.count('"'), 1
    if quotes > 1:
        # In a raw string, a hole takes as many braces as there are dollar signs.
        braces = opening.count("$")
        part = re.compile(rf'(?P<hole>\{{{{{braces},}})|(?P<end>"{{{quotes},}})')
    elif "@" in opening:
        part = re.compile(r'""|\{\{|(?P<hole>\{)|(?P<end>")')
    else:
        part = re.compile(r'\\[^\n]|\{\{|(?P<hole>\{)|(?P<end>["\n])')
    while found := part.search(text, at):
        at = found.end()
        if found["hole"]:
            holes = True
            at = yield from cs_strings(text, at, braces)
        elif found["end"]:
            if not holes:
                yield text[start : found.start()]
            return at
    return len(text)


def english_keys(files, version=None):
    """The keys with English text, whatever other mods are active: those in the folders the game always loads for a
    version, where a file in an earlier folder replaces one at the same path in a later, or with no version, in all."""
    keyed = "Languages/English/Keyed/"
    chosen = {}
    if version is None:
        chosen = {path: path for path in files if f"/{keyed}" in f"/{path}"}
    else:
        for folder in loaded_folders(files, version):
            top = f"{folder}/{keyed}" if folder else keyed
            for path in files:
                name = path.removeprefix(top)
                if path.startswith(top) and name not in chosen:
                    chosen[name] = path
    return {
        entry.tag
        for path in chosen.values()
        if path.lower().endswith(".xml")
        and (root := parse_xml(files[path][1])) is not None
        for entry in root
    }


def language_problems(config, files, sources):
    """Every key the code names, with the prefix release.toml gives, has its English text, in each version of the game
    that loads the DLL built from it. The XML check has the rest: each language file's keys, and each translation's
    keys and arguments against English's."""
    if config.translations is None:
        return []
    key = re.compile(
        rf"{re.escape(config.translations.key_prefix)}[A-Za-z0-9_.]*[A-Za-z0-9_]"
    )
    used = {
        value
        for text in sources.values()
        for value in cs_strings(text)
        if key.fullmatch(value)
    }
    about = parse_xml(files.get("About/About.xml", (None, b""))[1])
    versions = declared(about, "supportedVersions") if about is not None else []
    if config.build:
        # A version can keep an older DLL, of code that isn't here now.
        dll = config.build.dll
        versions = [
            v
            for v in versions
            if any(
                dll.startswith(f"{f}/Assemblies/" if f else "Assemblies/")
                for f in loaded_folders(files, v)
            )
        ] or versions
    english = {v: english_keys(files, v) for v in versions}
    anywhere = english_keys(files)
    problems = []
    for found in sorted(used):
        lacking = [v for v in versions if found not in english[v]]
        if found not in anywhere:
            problems.append(f"{found}, which the code names, has no English text")
        elif lacking:
            problems.append(
                f"{found}, which the code names, has no English text in the folders the game always loads for"
                f" {', '.join(lacking)}"
            )
    return problems


def inside(base, relative):
    """The path of a file or folder in base, or None if it isn't there or a link leads it out of base."""
    base = Path(base).resolve()
    path = (base / relative).resolve()
    return path if path.exists() and (path == base or base in path.parents) else None


def checked_text(path, root, problems):
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        problems.append(
            f"{path.relative_to(Path(root).resolve())}: invalid UTF-8 at byte {e.start}"
        )
        return None


def code_sources(config, source_dir, problems):
    if config.translations is None:
        return {}
    sources = {}
    for folder in config.translations.code:
        path = inside(source_dir, folder)
        for p in sorted(path.rglob("*.cs")) if path else []:
            if inside(source_dir, p.relative_to(Path(source_dir).resolve())) is None:
                continue
            if (text := checked_text(p, source_dir, problems)) is not None:
                sources[str(p)] = text
    return sources


def lint_problems(config, source_dir):
    """Each lint command release.toml gives fails on a nonzero exit, or on a line that names a place in a file, as
    path:line:column:, since some linters exit 0 on a warning."""
    problems = []
    for args in config.lint:
        args = expand(args, {"python": sys.executable, "common": COMMON})
        try:
            done = run(args, source_dir, check=False)
        except FileNotFoundError:
            problems.append(
                f"{args[0]} isn't installed, which {config.where} lints with"
            )
            continue
        except OSError as e:
            problems.append(
                f"{args[0]}, which {config.where} lints with, can't be run: {e.strerror}"
            )
            continue
        alerts = [
            line
            for line in done.stdout.splitlines()
            if re.search(r":[0-9]+:[0-9]+:", line)
        ]
        if done.returncode != 0 or alerts:
            problems.append(f"{' '.join(args)} found problems:\n{done.stdout.strip()}")
    return problems


def checkout_problems(config, source, files):
    """The mod's files must be in the checkout as git stores them: the checks read the checkout, and the download
    is made of what git stores. A Git filter such as Git LFS, the `eol`, `text` or `ident` attribute, or `core.autocrlf` could
    make them differ."""
    problems = []
    for path, (mode, content) in sorted(files.items()):
        copy = Path(source.dir) / config.folder / path
        if (
            mode in ("100644", "100755")
            and copy.is_file()
            and not copy.is_symlink()
            and copy.read_bytes() != content
        ):
            problems.append(
                f"{config.folder}/{path} in the checkout isn't what git stores, as a Git filter (Git LFS's too),"
                " an eol, text or ident attribute, or core.autocrlf would make it; the download is made of what"
                " git stores, so give the mod's files none of those"
            )
    return problems


def pin_problems(source):
    """Check the mod's pin against the running tools and the selected commit."""
    pin = source.dir / LOCK
    if not pin.exists() and not pin.is_symlink():
        say(
            f"Note: no {LOCK} in this revision. An unpinned run cannot qualify for publishing."
        )
        return []
    try:
        expected = fingerprint().encode()
    except Failure as e:
        return [str(e)]
    if (
        pin.is_symlink()
        or pin.read_bytes() != expected
        or git(source.dir, "show", f"{source.commit}:{LOCK}") != expected
    ):
        return [
            f"{LOCK} differs from the shared tools. Use the matching checkout or review and update the pin."
        ]
    return []


def skip_problems(config):
    """The mods tests.skips names that no launch loads. A misspelled one would excuse its check in every launch.

    These settings still load, since `workshop remove` can take a mod out of its last group."""
    tests = config.tests
    if tests is None:
        return []
    known = {config.package_id.lower(), *tests.runner_mods, *dependencies(config)}
    known |= {m.package_id.lower() for m in tests.base_mods}
    known |= {m.package_id.lower() for g in tests.groups for m in g.mods}
    known |= {f"ludeon.rimworld.{e.lower()}" for c in tests.configs.values() for e in c}
    return [
        f"tests.skips.{check!r} in {config.where} names {m}, which no launch loads: correct the package ID, or list it"
        " in tests.runner_mods if only local runs load it"
        for check, mods in tests.mod_skips.items()
        for m in mods
        if m not in known
    ]


def check_source(config, source, root, need_tag, *, development=False):
    """Every check that needs no build and no game. Returns the version and the problems."""
    files = mod_files(source.dir, source.commit, config.folder)
    problems = checkout_problems(config, source, files) + skip_problems(config)
    # Only pass existing inputs to `xmlcheck` and MSBuild. The metadata
    # check reports a missing About.xml from the committed file list.
    version_files = []
    evaluated = None
    if config.build:
        path = inside(source.dir, config.build.project)
        if not (path and path.is_file()):
            problems.append(f"there is no {config.build.project}, the build's project")
        else:
            version_files.append(config.build.project)
            evaluated = evaluated_version(config.build.project, source.dir)
    if "About/About.xml" in files:
        problems += xml_problems(config, source.dir, version_files)
    version, found = metadata_problems(config, files, evaluated)
    problems += found
    if version and VERSION.fullmatch(version):
        tag = config.tag_for(version)
        changelog = inside(source.dir, config.changelog)
        if changelog and changelog.is_file():
            if (text := checked_text(changelog, source.dir, problems)) is not None:
                problems += changelog_problems(
                    text,
                    version,
                    config.changelog,
                    development=development,
                    tagged=development and tagged_commit(root, tag) is not None,
                )
        else:
            problems.append(f"there is no {config.changelog}")
        problems += tag_problems(
            root, tag, source.commit, source.snapshot, need_tag, development=development
        )
    originals = {}
    for original in config.copies.values():
        path = inside(source.dir, original)
        originals[original] = path.read_bytes() if path and path.is_file() else None
    problems += file_problems(config, files, originals)
    if config.translations is not None:
        for folder in config.translations.code:
            path = inside(source.dir, folder)
            if not (path and path.is_dir() and any(path.rglob("*.cs"))):
                problems.append(
                    f"translations.code in {config.where} names {folder}, which isn't a folder of C# code here"
                )
    sources = code_sources(config, source.dir, problems)
    problems += language_problems(config, files, sources)
    problems += lint_problems(config, source.dir)
    return version, problems


# ----- The build


def app_dir(rimworld):
    """The game's app, which holds its DLLs and, from 1.7.5031, its Data and local Mods folders and Version.txt."""
    return Path(rimworld) / "RimWorld.app"


def managed_dir(rimworld):
    return app_dir(rimworld) / "Contents/MacOS"


def build_command(config, rimworld, harmony):
    """release.toml's build command, with `{rimworld}`, `{managed}` (the game's DLLs), `{harmony}` and `{python}` filled in."""
    assert config.build is not None
    return expand(
        config.build.command,
        {
            "rimworld": rimworld,
            "managed": managed_dir(rimworld),
            "harmony": harmony,
            "python": sys.executable,
        },
    )


def build_problems(config, source, command, log):
    """Builds the DLL again, as a Release build, where the committed one was taken away first: it must come out the
    same, byte for byte, and change nothing else in the checkout."""
    assert config.build is not None
    problems = []
    dll = source.dir / config.folder / config.build.dll
    committed = mod_files(source.dir, source.commit, config.folder).get(
        config.build.dll, (None, b"")
    )[1]
    dll.unlink(missing_ok=True)
    try:
        done = run(command, source.dir, check=False)
    except FileNotFoundError:
        return [f"{command[0]} isn't installed, which the build needs"]
    except OSError as e:
        return [f"{command[0]}, which the build needs, can't be run: {e.strerror}"]
    Path(log).write_text(done.stdout, encoding="utf-8")
    if done.returncode != 0:
        problems.append(
            f"the build failed, with {done.returncode}; its output is in {log}"
        )
    if not dll.exists():
        problems.append("the build wrote no DLL")
    elif (built := dll.read_bytes()) != committed:
        problems.append(
            f"the DLL built from the source isn't the committed one: built {sha256(built)},"
            f" committed {sha256(committed)}; check the .NET SDK, the game's and Harmony's DLLs, and whether the"
            " committed DLL was built from this commit"
        )
    # The DLL is left out, as the problems above say how it differs.
    changed = git_text(
        source.dir,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--",
        ".",
        f":(exclude){config.folder}/{config.build.dll}",
    )
    if changed:
        problems.append(f"the build changed the checkout:\n{changed}")
    return problems


# ----- The download


def make_zip(files, top):
    """The download: every file under one top folder, stored uncompressed, in path order, with one time and mode."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in sorted(files):
            info = zipfile.ZipInfo(f"{top}/{path}", date_time=ZIP_TIME)
            info.compress_type = zipfile.ZIP_STORED
            info.create_system = 3  # Unix, so that the mode below is read
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(info, files[path])
    return buffer.getvalue()


def inventory_text(files):
    """One line per file, in path order: its SHA-256, its size in bytes and its path."""
    return "".join(f"{sha256(files[p])} {len(files[p])} {p}\n" for p in sorted(files))


def parse_inventory(text):
    entries = {}
    for number, line in enumerate(text.splitlines(), 1):
        match = re.fullmatch(r"([0-9a-f]{64}) ([0-9]+) (.+)", line)
        if not match:
            raise Failure(
                f"the inventory's line {number} isn't a SHA-256, a size and a path: {line!r}"
            )
        if match.group(3) in entries:
            raise Failure(f"the inventory lists {match.group(3)} twice")
        entries[match.group(3)] = (int(match.group(2)), match.group(1))
    if text != "".join(f"{h} {s} {p}\n" for p, (s, h) in sorted(entries.items())):
        raise Failure(
            "the inventory isn't in path order, one line each, as release.py writes it"
        )
    return entries


def path_problem(path):
    """Why a path in the download, or in the mod's folder, could extract somewhere else or clash, or None."""
    if not path or path.startswith("/") or "\\" in path or ":" in path:
        return "not a plain relative path"
    if any(part in ("", ".", "..") for part in path.split("/")):
        return "a path with an empty, . or .. part"
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        return "a control character in the path"
    if refused := [part for part in path.split("/") if ntpath.isreserved(part)]:
        # As a?.xml, aux.xml or a name that ends in a dot or space.
        return f"Windows can't have a file or folder named {refused[0]!r}"
    return None


def zip_problems(data, inventory, top):
    """Check for plain, uncompressed files under one top folder and compare them with the inventory."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, NotImplementedError, ValueError) as e:
        return [f"the ZIP can't be read: {e}"]
    problems = []
    with archive:
        seen = {}
        found = {}
        for info in archive.infolist():
            name = info.filename
            problem = path_problem(name.rstrip("/") if info.is_dir() else name)
            if problem:
                problems.append(f"the ZIP's entry {name!r}: {problem}")
                continue
            if not name.startswith(top + "/"):
                problems.append(
                    f"the ZIP's entry {name} is outside its one top folder, {top}/"
                )
                continue
            if info.is_dir():
                problems.append(
                    f"the ZIP has a folder entry, {name}, where it holds files only"
                )
                continue
            mode = info.external_attr >> 16
            if info.create_system != 3:
                # Only an entry made on Unix gives a mode, which says whether it is a link.
                problems.append(
                    f"the ZIP's entry {name} wasn't made on Unix (system {info.create_system}), as release.py makes"
                    " each, so it can't be told from a link"
                )
                continue
            if not stat.S_ISREG(mode):
                problems.append(
                    f"the ZIP's entry {name} isn't a plain file (mode {oct(mode)}), as a link would be"
                )
                continue
            if info.flag_bits & 1:
                problems.append(f"the ZIP's entry {name} is encrypted")
                continue
            if info.compress_type != zipfile.ZIP_STORED:
                problems.append(
                    f"the ZIP's entry {name} is compressed. Release files must be stored uncompressed"
                )
                continue
            key = unicodedata.normalize("NFC", name).casefold()
            if key in seen:
                problems.append(
                    f"the ZIP's entries {seen[key]} and {name} are the same file on some systems"
                )
                continue
            seen[key] = name
            # Reading the full entry checks its CRC after we've ruled out encryption.
            try:
                content = archive.read(info)
            except (zipfile.BadZipFile, EOFError, NotImplementedError, ValueError) as e:
                problems.append(f"can't read the ZIP's entry {name}: {e}")
                continue
            found[name[len(top) + 1 :]] = (len(content), sha256(content))
    return problems + inventory_problems(found, inventory, "the ZIP")


def inventory_problems(found, inventory, where):
    """How files, as {path: (size, SHA-256)}, differ from the inventory's."""
    problems = []
    for path in sorted(set(found) - set(inventory)):
        problems.append(f"{where} holds {path}, which the inventory doesn't list")
    for path in sorted(set(inventory) - set(found)):
        problems.append(f"{where} lacks {path}, which the inventory lists")
    for path in sorted(set(found) & set(inventory)):
        if found[path] != inventory[path]:
            problems.append(
                f"{path} in {where} is {found[path][0]} bytes, {found[path][1]}; the inventory says"
                f" {inventory[path][0]} bytes, {inventory[path][1]}"
            )
    return problems


def extract(data, dest):
    """Extract the files checked by `zip_problems` into a folder that must not exist yet."""
    dest = Path(dest)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            target = dest / info.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "xb") as f:
                f.write(archive.read(info))


def folder_files(folder):
    """A folder's files, by path in it; fails on a link or anything but a file or folder."""
    files = {}
    for path in sorted(Path(folder).rglob("*")):
        relative = path.relative_to(folder).as_posix()
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise Failure(f"{path} isn't a plain file or folder")
        if path.is_file():
            files[relative] = path.read_bytes()
    return files


def folder_inventory(folder):
    """The inventory of a folder's files, as `inventory_text` gives it; fails on a link or anything but a file."""
    return inventory_text(folder_files(folder))


def folder_sum(folder, *, strict=False):
    """A mod folder's SHA-256: of a list of its files, each with its own SHA-256, in the order of their paths, as
    `find -L . -type f | sort | xargs shasum -a 256 | shasum -a 256` gives it. Links are followed, as the copies a
    runner makes follow them. About/PublishedFileId.txt, which the copies leave out, and the .DS_Store files Finder adds
    don't count. In strict mode, report an unreadable directory or file instead of hashing a partial listing."""

    def failed(error):
        if strict:
            raise error

    folder = os.fspath(folder)
    paths = []
    for top, _, names in os.walk(folder, onerror=failed, followlinks=True):
        for name in names:
            full = os.path.join(top, name)
            path = "./" + os.path.relpath(full, folder).replace(os.sep, "/")
            if name == ".DS_Store" or path == "./About/PublishedFileId.txt":
                continue
            try:
                if stat.S_ISREG(os.stat(full).st_mode):
                    paths.append((os.fsencode(path), full))
            except OSError as e:
                failed(e)
    listing = hashlib.sha256()
    for encoded, full in sorted(paths):
        digest = hashlib.sha256()
        with open(full, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        line = digest.hexdigest().encode() + b"  "
        # `shasum` marks a name with a backslash or a line break, and escapes both.
        if b"\\" in encoded or b"\n" in encoded:
            line = b"\\" + line + encoded.replace(b"\\", b"\\\\").replace(b"\n", b"\\n")
        else:
            line += encoded
        listing.update(line + b"\n")
    return listing.hexdigest()


def folder_problems(config, folder, inventory, where, workshop):
    """A folder to publish, against the inventory: the same files, and, with workshop, the Workshop ID file
    release.toml asks for, a first publication having none; without it, no Workshop ID file at all."""
    folder = Path(folder)
    if not folder.is_dir():
        return [f"{where}, {folder}, isn't there"]
    try:
        files = folder_files(folder)
    except Failure as e:
        return [f"{where}: {e}"]
    published = files.pop(WORKSHOP_ID, None)
    found = {path: (len(data), sha256(data)) for path, data in files.items()}
    problems = inventory_problems(found, inventory, where)
    if workshop:
        problems += workshop_problems(config, published, f"{WORKSHOP_ID} in {where}")
    elif published is not None:
        problems.append(f"{where} holds {WORKSHOP_ID}, which the download never does")
    return problems


# ----- The game


def game_environment(rimworld, harmony, root):
    """What the build and the tests ran against: tools, game, Harmony, each DLL's SHA-256."""
    rimworld, harmony = Path(rimworld), Path(harmony)
    steamapps = rimworld.parent.parent
    build = None
    manifest = steamapps / "appmanifest_294100.acf"
    if manifest.exists():
        match = re.search(
            r'"buildid"\s+"([0-9]+)"', manifest.read_text(errors="replace")
        )
        build = match.group(1) if match else None
    version_file = app_dir(rimworld) / "Version.txt"
    lines = (
        version_file.read_text(errors="replace").splitlines()
        if version_file.is_file()
        else []
    )
    game_version = (lines[0].strip() or None) if lines else None
    about = harmony / "About/About.xml"
    harmony_version = None
    if about.is_file():
        harmony_about = parse_xml(about.read_bytes())
        if harmony_about is not None:
            harmony_version = (
                harmony_about.findtext("modVersion") or ""
            ).strip() or None
    files = {
        "Assembly-CSharp.dll": managed_dir(rimworld) / "Assembly-CSharp.dll",
        "UnityStubs.dll": managed_dir(rimworld) / "UnityStubs.dll",
        "0Harmony.dll": harmony / HARMONY_DLL,
    }
    try:
        sdk = run(["dotnet", "--version"], root, check=False).stdout.strip()
    except FileNotFoundError:
        sdk = None
    return {
        "dotnet_sdk": sdk,
        "python": platform.python_version(),
        "os": platform.platform(),
        "machine": platform.machine(),
        "game_version": game_version,
        "steam_build": build,
        "harmony_version": harmony_version,
        "sha256": {
            name: sha256(p.read_bytes()) if p.exists() else None
            for name, p in files.items()
        },
    }


def expected_skip(tests, name, config, loaded):
    """Whether a check the runner skipped is expected to skip in a configuration with these mods loaded; None for
    a check release.toml doesn't list."""
    if name in tests.expansion_skips:
        return tests.expansion_skips[name] not in tests.configs.get(config, ())
    if name in tests.mod_skips:
        return not any(mod in loaded for mod in tests.mod_skips[name])
    return None


def wrong_mods(tests, group, package_id, config, scenario, mods, others=()):
    """The mods a launch loaded, or left out, against what the configuration, the group and the scenario call for.
    others are the mods it may load besides: the mod's dependencies, by package ID, lower-cased."""
    found = []
    loaded = [m.strip().lower() for m in mods if m.strip()]
    for mod in group.mods:
        if mod.package_id.lower() not in loaded:
            found.append(f"without {mod.name}, {mod.package_id}, among the mods loaded")
    # The base mods come with the mod; a scenario without it can leave them out.
    for mod in tests.base_mods if scenario not in tests.without_mod else ():
        if mod.package_id.lower() not in loaded:
            found.append(
                f"without {mod.name}, {mod.package_id}, among the mods loaded, which tests.base_mods has every launch"
                " with the mod load"
            )
    if scenario in tests.without_mod and package_id.lower() in loaded:
        found.append(
            f"with the mod, {package_id}, loaded, where tests.without_mod runs it without"
        )
    elif scenario not in tests.without_mod and package_id.lower() not in loaded:
        found.append(f"without the mod, {package_id}, among the mods loaded")
    # The game's expansions, by their package IDs, as `ludeon.rimworld.biotech`.
    expansions = {m for m in loaded if m.startswith("ludeon.rimworld.")}
    wanted = {f"ludeon.rimworld.{e.lower()}" for e in tests.configs.get(config, ())}
    if expansions != wanted:
        found.append(
            f"with the expansions {sorted(expansions)} loaded, not {sorted(wanted)}"
        )
    allowed = {"ludeon.rimworld", package_id.lower(), *tests.runner_mods, *others}
    allowed |= {m.package_id.lower() for m in (*tests.base_mods, *group.mods)}
    extra = [
        m for m in loaded if m not in allowed and not m.startswith("ludeon.rimworld.")
    ]
    if extra:
        found.append(
            f"with other mods loaded, {', '.join(extra)}, than the group's, tests.base_mods, the mod's"
            " dependencies and tests.runner_mods"
        )
    return found


def failure_text(group, run):
    """A result that didn't pass, as a report's problems give it. Verify compares these with the reports of earlier
    revisions, so another wording would make it refuse them."""
    why = run["problems"]
    return f"{group.name}: {run['config']} {run['scenario']} {run['outcome']}{': ' + why if why else ''}"


def row_problems(tests, group, package_id, run, skipped, others=()):
    """What settings say of one launch, besides that it failed: a PASSED its own fields contradict, early engine
    errors and unexpected skips. Returns the skips, each with whether it was expected, and the problems."""
    config, scenario, mods = run["config"], run["scenario"], run["mods"]
    where = f"{group.name}: {config} {scenario}"
    skips, problems = [], []
    if run["outcome"] == "PASSED":
        checks = run["checks"]
        if not re.fullmatch(r"[0-9]+", checks) or int(checks) == 0:
            problems.append(
                f"{where} PASSED, but with {checks or 'no'} checks, not a positive count"
            )
        if run["problems"]:
            problems.append(f"{where} PASSED, but giving problems: {run['problems']}")
        for found in wrong_mods(tests, group, package_id, config, scenario, mods, others):  # fmt: skip
            problems.append(f"{where} PASSED, but {found}")
    early = run["early_errors"]
    if early and not re.fullmatch(r"[0-9]+", early):
        problems.append(f"{where}: early_errors is {early!r}, not a count")
    elif early not in ("", "0"):
        problems.append(
            f"{where}: the engine logged {early} error(s) before the game started"
        )
    # The mods a skip counts as loaded: the group's and the base mods, which the launch must load, and any other.
    loaded = {m.package_id.lower() for m in group.mods}
    loaded |= {m.strip().lower() for m in mods if m.strip()}
    if scenario not in tests.without_mod:
        loaded |= {m.package_id.lower() for m in tests.base_mods}
    for name in skipped:
        expected = expected_skip(tests, name, config, loaded)
        skips.append(
            {"config": config, "scenario": scenario, "check": name, "expected": bool(expected)}
        )  # fmt: skip
        if expected is None:
            problems.append(
                f"{where} skipped {name!r}, which tests.skips doesn't list; review it and add it there"
            )
        elif not expected:
            problems.append(f"{where} skipped {name!r}, which should have run")
    return skips, problems


def input_problems(group, results, *, shared, digests):
    """Check the runner's input list. When comparing reports, collect Workshop hashes from the same rows."""
    path = Path(results) / "mods.tsv"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return [f"{group.name}: missing mods.tsv in {results}"] if shared else []
    except (OSError, UnicodeError) as exc:
        return [f"{group.name}: could not read {path}: {exc}"]
    header = (*MOD_FIELDS, "status")
    if not lines or lines[0] != "\t".join(header):
        return [f"{group.name}: invalid header in {path}"]
    if shared and len(lines) == 1:
        return [f"{group.name}: empty mod list in {path}"]
    problems = []
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) != len(header):
            problems.append(f"{group.name}: invalid row in {path}")
            continue
        if fields[-1].startswith(CHANGED_IN_RUN):
            problems.append(f"{group.name}: {fields[0]} {CHANGED_IN_RUN}")
        if digests is not None:
            row = dict(zip(header, fields, strict=True))
            if row["source"].startswith("workshop ") and row["sha256"]:
                mod = row["package_id"].lower()
                if digests.setdefault(mod, row["sha256"]) != row["sha256"]:
                    problems.append(
                        f"{group.name}: conflicting hashes for {mod} in {path}"
                    )
    return problems


def outcome_problems(tests, group, results, package_id, others=(), *, digests=None):
    """What the runner's outcomes.tsv says of a group: one passed run of each of its configurations' scenarios, each
    consistent with what it should have loaded, and only expected skips. others are the mods a launch may load
    besides its group's and the runner's: the mod's dependencies. Returns the runs, the skips and the problems."""
    problems = input_problems(
        group, results, shared=tests.runner == SHARED_RUNNER, digests=digests
    )
    runs, skips = [], []
    table = Path(results) / "outcomes.tsv"
    if not table.exists():
        return (
            runs,
            skips,
            problems + [f"{group.name}: the test runner wrote no {table}"],
        )
    try:
        lines = table.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        return runs, skips, problems + [f"{group.name}: could not read {table}: {exc}"]
    if not lines or lines[0] != OUTCOMES_HEADER:
        return (
            runs,
            skips,
            problems
            + [
                f"{group.name}: {table} doesn't start with the line RELEASE.md gives for it"
            ],
        )
    columns = OUTCOMES_HEADER.count("\t") + 1
    counts = {}
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) != columns:
            problems.append(
                f"{group.name}: a line of {table} hasn't {columns} fields: {line!r}"
            )
            continue
        config, scenario, outcome, checks, early, mods, skipped, why = fields
        run = {
            "config": config,
            "scenario": scenario,
            "outcome": outcome,
            "checks": checks,
            "early_errors": early,
            "mods": mods.split(",") if mods else [],
            "problems": why,
        }
        runs.append(run)
        counts[(config, scenario)] = counts.get((config, scenario), 0) + 1
        if outcome != "PASSED":
            problems.append(failure_text(group, run))
        names = [name.strip() for name in skipped.split(";") if name.strip()]
        listed, found = row_problems(tests, group, package_id, run, names, others)
        skips += listed
        problems += found
    wanted = {(c, s) for c in group.configs for s in tests.scenarios}
    for pair in sorted(wanted):
        if counts.get(pair, 0) == 0:
            problems.append(f"{group.name}: no result for {pair[0]} {pair[1]}")
        elif counts[pair] > 1:
            problems.append(
                f"{group.name}: {counts[pair]} results for {pair[0]} {pair[1]}, not one"
            )
    for pair in sorted(set(counts) - wanted):
        problems.append(
            f"{group.name}: a result for {pair[0]} {pair[1]}, which this group doesn't run"
        )
    return runs, skips, problems


def group_mods(group, workshop):
    """The folders of a group's mods, each checked to be that mod, with what was found."""
    found, problems = [], []
    for mod in group.mods:
        folder = Path(workshop) / mod.workshop_id
        about = folder / "About/About.xml"
        if not about.exists():
            problems.append(
                f"{group.name}: {mod.name} isn't in {folder}; subscribe to it on the Steam Workshop"
            )
            continue
        root = parse_xml(about.read_bytes())
        if root is None:
            problems.append(f"{group.name}: {about} isn't well-formed XML")
            continue
        package_id = root.findtext("packageId") or ""
        if problem := package_id_problem(package_id):
            problems.append(f"{group.name}: {about} gives packageId {package_id!r}, which the game doesn't take: {problem}")  # fmt: skip
            continue
        if package_id.lower() != mod.package_id.lower():
            problems.append(
                f"{group.name}: {folder} is {package_id!r}, not {mod.package_id}"
            )
            continue
        found.append(
            {"workshop_id": mod.workshop_id, "package_id": package_id, "name": (root.findtext("name") or "").strip(),
             "version": (root.findtext("modVersion") or "").strip() or None, "folder": str(folder),
             "files_sha256": folder_sum(folder)}
        )  # fmt: skip
    return found, problems


def runner_command(tests, group, mods, package, inventory, work):
    """The test runner's command for a group, as RELEASE.md describes it."""
    args = expand(tests.runner, {"python": sys.executable, "common": COMMON})
    args += ["--package", str(package), "--inventory", str(inventory)]
    args += ["--work", str(work)]
    for config in group.configs:
        args += ["--config", config]
    for mod in mods:
        args += ["--with-mod", mod["folder"]]
    return args


def process_summary(results, mode, runs):
    """Read actual starts, including hook splits and fallback launches."""
    path = results / "processes.json"
    try:
        starts = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise Failure(f"cannot read {path}: {error}") from None
    if mode not in ("batch", "standalone") or not isinstance(starts, list):
        raise Failure(f"invalid process mode or start list at {path}")
    actual = []
    shared = []
    for start in starts:
        if not isinstance(start, dict):
            raise Failure(f"invalid launch at {path}")
        names = start.get("scenarios")
        if (
            not isinstance(start.get("config"), str)
            or not isinstance(names, list)
            or len(names) not in (1, 2)
            or not all(isinstance(name, str) and name for name in names)
        ):
            raise Failure(f"invalid launch at {path}")
        actual.extend((start["config"], name) for name in names)
        if len(names) == 2:
            shared.append(start)
    if shared and mode == "standalone":
        raise Failure(f"shared process in standalone mode at {path}")
    # A failed prerequisite can prevent a scenario from starting. Every pass
    # still needs a launch, and all recorded launches must be in outcome order.
    launched = set(actual)
    expected = [
        (row["config"], row["scenario"])
        for row in runs
        if row["outcome"] == "PASSED" or (row["config"], row["scenario"]) in launched
    ]
    if actual != expected:
        raise Failure(f"processes disagree with outcomes at {path}")
    return {"processes": len(starts), "shared": shared}


def run_group(
    tests, source, group, mods, out, package, inventory, env, standalone=False
):
    """Runs the in-game tests of one group on the extracted download, showing the runner's output and keeping it."""
    work = Path(out) / "tests" / group.name
    work.mkdir(parents=True)
    args = runner_command(tests, group, mods, package, inventory, work)
    if tests.runner == SHARED_RUNNER:
        args += ["--release-group", group.name]
        if standalone:
            args.append("--standalone")
    say(f"\n=== Tests: {group.name}")
    with open(work / "run.txt", "w", encoding="utf-8", buffering=1) as log:
        try:
            status = bootstrap.run_tool(args, cwd=source.dir, env=env, log=log)
        except FileNotFoundError:
            return None, work / "results"
    return status, work / "results"


# ----- The commands


def prepare_source(args, dest, root):
    if args.worktree:
        say("Reading the working tree as it is, committed or not")
        return snapshot(root, dest)
    changed = git_text(root, "status", "--porcelain")
    if changed:
        say(
            f"Note: the checkout has changes not committed, which the commit's checks leave out:\n{changed}"
        )
    return clone(root, args.commit, dest)


def chosen_groups(config, only, configs):
    """The groups of tests to run, each with the configurations to run."""
    all_groups = config.tests.groups if config.tests else ()
    groups = [g for g in all_groups if not only or g.name in only]
    if not configs:
        return groups
    if unknown := sorted(set(configs) - {c for g in groups for c in g.configs}):
        raise Failure(
            f"no chosen group runs the configuration {', '.join(unknown)}; "
            + ("; ".join(f"{g.name} runs {', '.join(g.configs)}" for g in groups) or f"{config.where} has no groups")
        )  # fmt: skip
    chosen = []
    for group in groups:
        kept = tuple(c for c in group.configs if c in configs)
        if kept:
            chosen.append(replace(group, configs=kept))
        elif only:
            raise Failure(
                f"{group.name} runs {', '.join(group.configs)}, not {', '.join(configs)}"
            )
    return chosen


def left_out(groups, ran):
    """What a run left out of the test matrix, as its report gives the reasons. ran holds the configurations of each
    group that ran."""
    reasons = []
    if missing := [g.name for g in groups if g.name not in ran]:
        reasons.append(f"these test groups didn't run: {', '.join(missing)}")
    if partial := [
        f"{g.name} {c}"
        for g in groups
        if g.name in ran
        for c in g.configs
        if c not in ran[g.name]
    ]:
        reasons.append(f"these configurations didn't run: {', '.join(partial)}")
    return reasons


def report_problems(problems):
    for problem in problems:
        say("PROBLEM " + problem.replace("\n", "\n    "))


def command_check(args):
    root = repository_root()
    with tempfile.TemporaryDirectory(prefix="release-check-") as temp:
        source = prepare_source(args, Path(temp) / "source", root)
        config = read_config(source.dir)
        say(
            f"Checking {config.package}, {'a snapshot of the working tree' if source.snapshot else source.commit}"
        )
        problems = pin_problems(source)
        version, found = check_source(
            config, source, root, need_tag=False, development=args.development
        )
        problems += found
    report_problems(problems)
    mode = "development check, " if args.development else ""
    say(
        f"{'FAILED' if problems else 'PASSED'}: {mode}version {version}, {len(problems)} problem(s)"
    )
    return 1 if problems else 0


def command_qualify(args):
    root = repository_root()
    # Only the stand-in uses development checks. Its disposable repository
    # has no tags, so use the mod checkout for tag and ancestry checks.
    rehearsal = args.rehearsal_root is not None
    history = args.rehearsal_root if rehearsal else root
    if rehearsal and not args.worktree:
        raise Failure("A rehearsal needs a working tree snapshot")
    out = Path(args.out).resolve()
    # Compared as the same folder on disk, so that one named in another case on macOS is found too.
    if any(p.exists() and os.path.samefile(p, root) for p in (out, *out.parents)):
        raise Failure(
            f"{out} is inside the repository; give a folder outside it, as the checks read every file there"
        )
    if out.exists() and not out.is_dir():
        raise Failure(
            f"{out} isn't a folder; give a new folder for everything qualify makes"
        )
    if out.exists() and any(out.iterdir()):
        raise Failure(
            f"{out} isn't empty; give a new folder, so that nothing from an earlier run is taken for this one"
        )
    out.mkdir(parents=True, exist_ok=True)
    # Made absolute here, as the build and the tests run in the clone, not in the folder release.py runs in.
    rimworld = Path(
        os.environ.get(
            "RIMWORLD_DIR",
            Path.home() / "Library/Application Support/Steam/steamapps/common/RimWorld",
        )
    ).resolve()
    workshop = Path(args.workshop).resolve()
    harmony = Path(os.environ.get("HARMONY_DIR", workshop / "2009463077")).resolve()

    source = prepare_source(args, out / "source", root)
    config = read_config(source.dir)
    tests = config.tests
    all_groups = tests.groups if tests else ()
    unknown = set(args.only or ()) - {g.name for g in all_groups}
    if unknown:
        raise Failure(
            f"no group named {', '.join(sorted(unknown))} in {config.where};"
            f" its groups: {', '.join(g.name for g in all_groups) or 'none'}"
        )
    groups = chosen_groups(config, args.only or (), args.config or ())
    say(
        f"Qualifying {config.package}, {'a snapshot of the working tree' if source.snapshot else source.commit},"
        f" in {out}"
    )
    manual_checks = config.checklist()
    report = {
        "created": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "commit": source.commit,
        "snapshot": source.snapshot,
        "config": config.where,
        "common_commit": common_revision(),
        "tool_sha256": common_hashes(),
        "environment": game_environment(rimworld, harmony, root),
        "manual_checks": manual_checks,
    }
    problems = []
    ran = {}

    def finish(stopped=None):
        """Writes the report and says whether the candidate may be published."""
        if stopped:
            say(f"\nStopped: {stopped}")
        reasons = list(problems)
        if not (source.dir / LOCK).is_file():
            reasons.append(f"the commit has no {LOCK} pin for rimworld-common")
        if (
            common_revision() != report["common_commit"]
            or common_hashes() != report["tool_sha256"]
        ):
            reasons.append("the shared tools changed during qualification")
        if source.snapshot:
            reasons.append(
                "a snapshot of the working tree, not a commit, was qualified"
            )
        if args.no_game:
            reasons.append("--no-game left out the in-game tests")
        reasons += left_out(all_groups, ran)
        report.update(
            problems=problems, eligible=not reasons, not_eligible_because=reasons
        )
        (out / REPORT).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        say(f"\nReport: {out / REPORT}")
        if reasons:
            say("NOT ELIGIBLE to publish:")
            for reason in reasons:
                say("  " + reason.replace("\n", "\n    "))
            return 1
        say(
            f"ELIGIBLE to publish: {config.package}-{report['version']}.zip, from {source.commit},"
            f" as {report['tag']}."
        )
        say(publishing(config, config.package))
        say("Still to check by hand:")
        for item in manual_checks:
            say("  " + item)
        return 0

    def test_group(group, entry, package, env, stopped_in):
        """Runs one group's tests, and notes in its entry what they did and every problem."""
        found = entry["problems"]
        entry["mods"], more = group_mods(group, workshop)
        found += more
        if stopped_in is not None:
            found.append(
                f"{group.name}: not run, as the test runner couldn't run {stopped_in}'s tests"
            )
        if found:
            return
        entry["exit"], results = run_group(
            tests,
            source,
            group,
            entry["mods"],
            out,
            package,
            out / INVENTORY,
            env,
            args.standalone,
        )
        if entry["exit"] in bootstrap.STOP_CODES:
            raise bootstrap.Stopped(entry["exit"] - 128)
        ran[group.name] = group.configs
        if entry["exit"] is None:
            found.append(
                f"{group.name}: the test runner, {tests.runner[0]}, wasn't found"
            )
        elif entry["exit"] == 2:
            found.append(
                f"{group.name}: the test runner exited with 2, as it couldn't run the tests"
            )
        elif entry["exit"] != 0:
            found.append(f"{group.name}: the test runner exited with {entry['exit']}")
        entry["runs"], entry["skips"], more = outcome_problems(
            tests, group, results, config.package_id, dependencies(config)
        )
        found += more
        if tests.runner == SHARED_RUNNER and (
            entry["exit"] == 0 or (results / "processes.json").exists()
        ):
            try:
                entry.update(
                    process_summary(results, entry["process_mode"], entry["runs"])
                )
            except Failure as error:
                found.append(f"{group.name}: {error}")
        for mod in entry["mods"]:
            if folder_sum(mod["folder"]) != mod["files_sha256"]:
                found.append(
                    f"{group.name}: {mod['name']} changed on disk during the run, as Steam updates it"
                )

    def stages():
        say("\n=== Checks")
        found = pin_problems(source)
        version, more = check_source(
            config, source, history, need_tag=False, development=rehearsal
        )
        found += more
        problems.extend(found)
        report_problems(found)
        if problems:
            return finish("the checks failed, so nothing was built or packaged")
        tag = config.tag_for(version)
        report.update(
            version=version, tag=tag, tag_exists=tagged_commit(history, tag) is not None, workshop_id=config.workshop_id
        )  # fmt: skip

        if config.build:
            say("\n=== Build")
            found = build_problems(
                config,
                source,
                build_command(config, rimworld, harmony),
                out / "build.txt",
            )
            problems.extend(found)
            report_problems(found)
            if problems:
                return finish("the build failed, so nothing was packaged")

        say("\n=== Download")
        files = package_files(mod_files(source.dir, source.commit, config.folder))
        data = make_zip(files, config.package)
        if make_zip(dict(reversed(list(files.items()))), config.package) != data:
            problems.append("two builds of the ZIP from the same files differ")
        inventory = inventory_text(files)
        name = f"{config.package}-{version}.zip"
        (out / name).write_bytes(data)
        (out / f"{name}.sha256").write_text(
            f"{sha256(data)}  {name}\n", encoding="utf-8"
        )
        (out / INVENTORY).write_text(inventory, encoding="utf-8")
        found = zip_problems(data, parse_inventory(inventory), config.package)
        package = out / "extracted" / config.package
        if not found:
            extract(data, out / "extracted")
            if folder_inventory(package) != inventory:
                found.append(
                    "the files extracted from the ZIP aren't those inventoried"
                )
        problems.extend(found)
        report_problems(found)
        report["package"] = {
            "top": config.package,
            "zip": name,
            "zip_sha256": sha256(data),
            "inventory": INVENTORY,
            "inventory_sha256": sha256(inventory.encode()),
            "files": [
                {"path": p, "size": len(files[p]), "sha256": sha256(files[p])}
                for p in sorted(files)
            ],
        }
        say(f"{name}: {len(data)} bytes, {sha256(data)}")
        if problems:
            return finish("the download failed its checks, so it wasn't tested")

        groups_run = {}
        report["tests"] = groups_run if tests else None
        if tests is None:
            say(f"\n=== Tests: none in {config.where}")
        elif args.no_game:
            say("\n=== Tests: not run (--no-game)")
        else:
            env = dict(
                os.environ,
                RIMWORLD_DIR=str(rimworld),
                HARMONY_DIR=str(harmony),
                WORKSHOP_DIR=str(workshop),
            )
            # A runner that exits 2 couldn't run the tests, as when the game doesn't load the mods: those of the groups
            # after it would fail the same way, so they aren't run.
            stopped_in = None
            for group in groups:
                entry = {
                    "configs": list(group.configs),
                    "mods": [],
                    "evidence": f"tests/{group.name}",
                }
                groups_run[group.name] = entry
                if tests.runner == SHARED_RUNNER:
                    entry["process_mode"] = "standalone" if args.standalone else "batch"
                found = entry["problems"] = []
                try:
                    test_group(group, entry, package, env, stopped_in)
                except (Failure, OSError) as e:
                    found.append(f"{group.name}: {e}")
                except KeyboardInterrupt:
                    found.append(f"{group.name}: stopped before its tests ended")
                    problems.extend(found)
                    with contextlib.suppress(OSError):  # The terminal may have closed.
                        say(f"Stopped during test group {group.name}.")
                    raise
                if entry.get("exit") == 2:
                    stopped_in = group.name
                problems.extend(found)
                report_problems(found)
            if report["environment"] != game_environment(rimworld, harmony, root):
                problems.append(
                    "the game, Harmony or the tools changed during the run, as Steam updates them"
                )
        return finish()

    # However it ends from here on, the report says so, and that the candidate can't be published.
    try:
        return stages()
    except (Failure, OSError) as e:
        problems.append(f"the run ended early: {e}")
        report_problems(problems[-1:])
        finish()
        return 2
    except KeyboardInterrupt:
        problems.append("the run was stopped before it ended")
        with contextlib.suppress(OSError):  # The terminal may have closed.
            finish()
        raise


def dependencies(config):
    """The mods the mod depends on, by package ID, lower-cased, alternatives too, for any supported version."""
    lists = [config.declarations.get("modDependencies", [])]
    lists += [
        v.get("modDependencies", []) for v in config.declarations_by_version.values()
    ]
    return tuple(
        sorted(
            {
                m.lower()
                for given in lists
                for entry in given
                for m in entry.split(" or ")
            }
        )
    )


def publishing(config, top):
    """How to publish to the Steam Workshop, by the item release.toml gives."""
    if config.workshop_id is None:
        return (
            f"For the Steam Workshop this is a first publication, which makes a new item: check that the Workshop has"
            f" no item of this mod yet, upload {top} with no {WORKSHOP_ID}, then commit the one the game writes and"
            f" give its ID as mod.workshop_id in {config.where}."
        )
    return (
        f"For the Steam Workshop this updates item {config.workshop_id}: upload {top} with the committed"
        f" {WORKSHOP_ID} copied into it, and check it with verify --staging."
    )


def read_file(path, what):
    """A file's bytes; fails, saying what the file is, if it can't be read."""
    try:
        return Path(path).read_bytes()
    except OSError as e:
        raise Failure(f"can't read {what}, {path}: {e.strerror}") from None


def evidence_problems(report, config, out):
    """Compare the report to the committed test matrix and archived results."""
    tests = config.tests
    entries = report.get("tests")
    if tests is None:
        return [] if entries is None else ["unexpected test groups in the report"]
    if not isinstance(entries, dict) or set(entries) != {g.name for g in tests.groups}:
        return ["the report doesn't cover exactly the configured test groups"]
    problems = []
    for group in tests.groups:
        entry = entries[group.name]
        evidence = f"tests/{group.name}"
        if (
            not isinstance(entry, dict)
            or type(entry.get("exit")) is not int
            or entry["exit"] != 0
            or entry.get("problems") != []
            or entry.get("configs") != list(group.configs)
            or entry.get("evidence") != evidence
        ):
            problems.append(
                f"{group.name}: missing or unsuccessful group in the report"
            )
            continue
        runs, skips, found = outcome_problems(
            tests,
            group,
            out / evidence / "results",
            config.package_id,
            dependencies(config),
        )
        problems.extend(found)
        if runs != entry.get("runs") or skips != entry.get("skips"):
            problems.append(f"{group.name}: archived results disagree with the report")
        if tests.runner == SHARED_RUNNER:
            try:
                summary = process_summary(
                    out / evidence / "results", entry.get("process_mode"), runs
                )
                if type(entry.get("processes")) is not int or any(
                    entry.get(key) != value for key, value in summary.items()
                ):
                    problems.append(
                        f"{group.name}: archived processes disagree with the report"
                    )
            except Failure as error:
                problems.append(f"{group.name}: {error}")
    return problems


def read_report(path):
    try:
        report = json.loads(read_file(path, "the report").decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise Failure(f"{path} isn't a report qualify wrote: {e}") from None
    if not isinstance(report, dict):
        raise Failure(f"{path} isn't a report qualify wrote")
    return report


def report_identity(path, report):
    """The commit, tag and version a report names. Fails where a field verify reads has another type."""
    identity = report.get("commit"), report.get("tag"), report.get("version")
    if not all(isinstance(value, str) and value for value in identity):
        raise Failure(
            f"{path} names no commit, tag or version: it isn't a report of a qualified candidate"
        )
    if not isinstance(report.get("package", {}), dict):
        raise Failure(f"{path} has invalid package evidence: expected an object")
    checks = report.get("manual_checks")
    if "manual_checks" in report and (
        not isinstance(checks, list) or not all(isinstance(item, str) for item in checks)
    ):  # fmt: skip
        raise Failure(f"{path} has invalid manual checks: expected a list of strings")
    return identity


def committed_config(root, commit, whose):
    try:
        return load_config(
            decoded(git(root, "show", f"{commit}:{SETTINGS}"), SETTINGS), SETTINGS
        )
    except Failure as e:
        raise Failure(f"can't read the settings of {whose}, {commit}: {e}") from None


def checklist_problems(report, config, commit):
    if report.get("manual_checks") == config.checklist():
        return []
    return [
        f"the report's manual checks differ from those required by {SETTINGS} at {commit}"
    ]


def record_problems(report, config, tag, version):
    """What the report says of the release, against the settings of its commit."""
    problems = []
    if config.tag_for(version) != tag:
        problems.append(
            f"the report's tag, {tag}, isn't the one {config.where} gives for {version}"
        )
    if report.get("workshop_id") != config.workshop_id:
        problems.append(
            f"the report's Workshop item, {report.get('workshop_id')}, isn't the one {config.where} gives,"
            f" {config.workshop_id}"
        )
    # The names come from the settings, not the report, so that a report changed by hand can't lead elsewhere.
    top, name = config.package, f"{config.package}-{version}.zip"
    package = report.get("package", {})
    if (package.get("top"), package.get("zip"), package.get("inventory")) != (
        top,
        name,
        INVENTORY,
    ):
        problems.append(
            f"the report's download isn't {name}, holding {top}/, with {INVENTORY}"
        )
    return problems


def tool_problems(root, report, commit):
    """The tools the report records, against the pin at its commit."""
    hashes = report.get("tool_sha256")
    if (
        not isinstance(hashes, dict)
        or not hashes
        or any(
            not isinstance(h, str)
            or not re.fullmatch(r"[0-9a-f]{64}", h)
            or "\n" in path
            or "\r" in path
            for path, h in hashes.items()
        )
    ):
        return ["the report doesn't record the tool that qualified the candidate"]
    try:
        pin = git(root, "show", f"{commit}:{LOCK}")
    except Failure:
        pin = None
    revision = report.get("common_commit")
    if (
        not isinstance(revision, str)
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
        or pin != pin_text(revision, hashes).encode()
    ):
        return [f"the tools in the report don't match {LOCK} at {commit}"]
    return []


def download_problems(report, config, out, version, files, where):
    """The download beside a report, against the report and the mod's files at a commit. Returns the inventory too."""
    problems = []
    top, name = config.package, f"{config.package}-{version}.zip"
    package = report.get("package", {})
    inventory = read_file(out / INVENTORY, "the inventory").decode(
        "utf-8", errors="replace"
    )
    if sha256(inventory.encode()) != package.get("inventory_sha256"):
        problems.append("the inventory isn't the one the report records")
    entries = parse_inventory(inventory)
    data = read_file(out / name, "the ZIP")
    if sha256(data) != package.get("zip_sha256"):
        problems.append(
            f"{name} isn't the ZIP the report records: {sha256(data)}, not {package.get('zip_sha256')}"
        )
    checksum = out / f"{name}.sha256"
    try:
        recorded = checksum.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        problems.append(f"can't read {checksum.name}: {e}")
    else:
        if recorded != f"{sha256(data)}  {name}\n":
            problems.append(f"{checksum.name} doesn't give the ZIP's SHA-256")
    problems += zip_problems(data, entries, top)
    if inventory_text(files) != inventory:
        problems.append(f"the mod's files at {where} aren't those in the download")
    problems += folder_problems(
        config, out / "extracted" / top, entries, "the extracted folder", workshop=False
    )
    return entries, problems


def command_verify(args):
    root = repository_root()
    if several(args):
        return verify_several(root, args)
    path = Path(args.report[0]).resolve()
    out = path.parent
    report = read_report(path)
    reasons = report.get("not_eligible_because")
    if (
        report.get("eligible") is not True
        or report.get("snapshot") is not False
        or report.get("problems") != []
        or reasons != []
    ):
        say("FAILED: the report isn't eligible to publish")
        if report.get("snapshot"):
            say("A working-tree snapshot cannot be verified for publication.")
        if isinstance(reasons, list):
            for reason in reasons:
                say(f"  {reason}")
        return 1
    commit, tag, version = report_identity(path, report)
    problems = tag_problems(root, tag, commit, False, True)
    config = committed_config(root, commit, "the report's commit")
    problems += checklist_problems(report, config, commit)
    # Check the version before using it in a download path. Read the same
    # committed files for both the version and the inventory comparison.
    files = package_files(mod_files(root, commit, config.folder))
    committed_version = mod_version(parse_xml(files.get("About/About.xml", b"")))
    if version != committed_version or not VERSION.fullmatch(version):
        report_problems(problems)
        say(
            f"FAILED: cannot verify report version {version!r} against modVersion {committed_version} "
            f"in {config.folder}/About/About.xml at {commit}"
        )
        return 1
    problems += evidence_problems(report, config, out)
    problems += record_problems(report, config, tag, version)
    problems += tool_problems(root, report, commit)
    entries, found = download_problems(report, config, out, version, files, tag)
    problems += found
    if args.staging:
        problems += folder_problems(
            config, Path(args.staging), entries, "the folder to upload", workshop=True
        )

    report_problems(problems)
    name = f"{config.package}-{version}.zip"
    if problems:
        say(f"FAILED: {len(problems)} problem(s); don't publish {name}")
        return 1
    say(f"PASSED: {name} is the download qualified for {tag}, at {commit}.")
    say_what_is_left(config, args.staging)
    return 0


def say_what_is_left(config, staging, more=()):
    say(publishing(config, config.package))
    say("Still to check by hand:")
    if not staging:
        say(
            f"  Once {config.package} is in place to upload, run verify again with --staging and that folder."
        )
    for item in (*more, *config.checklist()):
        say("  " + item)


# ----- Several reports of one download


# The end of a result that failed after the scenario it builds on did. One cause may then cover both.
BUILDS_ON = re.compile(
    r"(?:^|; )(?:it builds on (\S+), which failed|needs (\S+) to pass)$"
)
# What the shared runner says of a launch with other mods or files than planned, and of a run that changed them or
# broke off. Its exit status is then 1 as well, so a failed result beside it would hide it.
OTHER_INPUTS = re.compile(
    r"(?:^|; )(?:active mods |unexpected mod load order: |[^;]* was loaded from |package copy changed )"
)
RUN_PROBLEMS = {
    "The package copy changed after the last launch": "the package copy changed during the run",
    "Traceback (most recent call last):": "the test runner ended in an error",
}
ENVIRONMENT = {
    "game_version": "the game's version",
    "steam_build": "the Steam build",
    "harmony_version": "Harmony's version",
}


@dataclass(frozen=True)
class Cause:
    """Why a result failed, as someone wrote it for verify."""

    commit: str
    group: str
    config: str
    scenario: str
    cause: str
    covers: tuple = ()  # the scenarios that failed only because this one did
    created: str | None = None  # which report, where two of one commit have the failure

    @property
    def result(self):
        return self.group, self.config, self.scenario


@dataclass
class Evidence:
    """One of the reports weighed together, with its results by group, configuration and scenario."""

    out: Path
    report: dict
    commit: str
    config: Config  # the settings of its own commit
    problems: list = field(default_factory=list)  # those no cause excuses
    runs: dict = field(default_factory=dict)
    skips: dict = field(default_factory=dict)  # the checks each result skipped
    mods: dict = field(default_factory=dict)  # each group's Workshop mods, with hashes

    def failed(self):
        return {k: run for k, run in self.runs.items() if run["outcome"] == "FAILED"}

    def built_on(self, result):
        """The failed scenarios a failed result builds on, nearest first."""
        failed, found = self.failed(), []
        group, config, scenario = result
        while (group, config, scenario) in failed and scenario not in found:
            found.append(scenario)
            why = BUILDS_ON.search(failed[group, config, scenario]["problems"])
            scenario = (why[1] or why[2]) if why else None
        return found[1:]


def several(args):
    """Whether verify weighs reports together. One report alone needs only the tools and settings of its commit."""
    return len(args.report) > 1 or args.explained is not None


def release_commit(root, reports):
    """The tag the reports are for and the commit it points to, whose tools and settings judge them together."""
    tags = []
    for report in reports:
        tag = report.get("tag") if isinstance(report, dict) else None
        if not isinstance(tag, str) or tag_name_problem(tag):
            raise Failure(
                "a report names no tag: it isn't a report of a qualified candidate"
            )
        tags.append(tag)
    if len(set(tags)) != 1:
        raise Failure(f"the reports are for different tags: {', '.join(tags)}")
    commit = tagged_commit(root, tags[0])
    if commit is None:
        raise Failure(
            f"there is no tag {tags[0]}. Several reports are verified for the commit it points to, so make it first"
        )
    return tags[0], commit


def load_causes(path):
    """The causes in the --explained file, as RELEASE.md describes it."""

    def fail(message) -> NoReturn:
        raise Failure(f"{path}: {message}")

    try:
        data = tomllib.loads(decoded(read_file(path, "the causes"), path))
    except tomllib.TOMLDecodeError as e:
        fail(e)
    entries = data.get("failure", [])
    if (
        set(data) - {"failure"}
        or not isinstance(entries, list)
        or not all(isinstance(entry, dict) for entry in entries)
    ):
        fail("give each cause in a [[failure]] table, with nothing outside them")
    required = ("commit", "group", "config", "scenario", "cause")
    causes = []
    for number, entry in enumerate(entries, 1):
        where = f"[[failure]] {number}"
        if unknown := sorted(set(entry) - {*required, "covers", "created"}):
            fail(f"{where} has unknown settings: {', '.join(unknown)}")
        for name in (*required, *(["created"] if "created" in entry else [])):
            if not isinstance(entry.get(name), str) or not entry[name].strip():
                fail(f"{where} needs {name}, as text")
        if not re.fullmatch(r"[0-9a-f]{40}", entry["commit"]):
            fail(f"{where}: commit must be the report's full commit")
        covers = entry.get("covers", [])
        if not isinstance(covers, list) or not all(isinstance(c, str) for c in covers):
            fail(f"{where}: covers must be a list of scenarios")
        texts = (entry[name] for name in required)
        causes.append(Cause(*texts, tuple(covers), entry.get("created")))
    return causes


def is_text_list(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def group_problems(item, group, entry):
    """Read one group's archived results into item. Returns what no cause excuses."""
    config, tests, name = item.config, item.config.tests, group.name
    status = entry.get("exit")
    if type(status) is not int or status not in (0, 1):
        how = "didn't run its tests" if status is None else f"exited with {status}"
        return entry["problems"] or [f"{name}: the test runner {how}"]
    shared = tests.runner == SHARED_RUNNER
    results = item.out / "tests" / name / "results"
    # Start with the group's mods. The runner's list adds those brought by scenarios.
    item.mods[name] = {
        m["package_id"].lower(): m["files_sha256"] for m in entry["mods"]
    }
    runs, skips, found = outcome_problems(
        tests,
        group,
        results,
        config.package_id,
        dependencies(config),
        digests=item.mods[name],
    )
    failed = [run for run in runs if run["outcome"] == "FAILED"]
    problems = []
    if status != int(bool(failed)):
        problems.append(
            f"{name}: the test runner exited with {status}, with {len(failed)} failed result(s)"
        )
    # A failed result, and the exit status it gives, are all that a cause can excuse.
    excused = {failure_text(group, run) for run in failed}
    problems += [p for p in found if p not in excused]
    known = {*found, f"{name}: the test runner exited with 1"}
    problems += [p for p in entry["problems"] if p not in known]
    if runs != entry.get("runs") or skips != entry.get("skips"):
        problems.append(f"{name}: archived results disagree with the report")
    for run in failed:
        launch = run["config"], run["scenario"]
        wrong = shared and OTHER_INPUTS.search(run["problems"]) or (
            run["mods"]
            and wrong_mods(tests, group, config.package_id, *launch, run["mods"], dependencies(config))
        )  # fmt: skip
        if wrong:
            problems.append(
                f"{name}: {' '.join(launch)} ran with other mods or files than planned"
            )
    if shared:
        try:
            summary = process_summary(results, entry.get("process_mode"), runs)
            if type(entry.get("processes")) is not int or any(
                entry.get(key) != value for key, value in summary.items()
            ):
                problems.append(f"{name}: archived processes disagree with the report")
        except Failure as error:
            problems.append(f"{name}: {error}")
        if failed:
            log = read_file(results.parent / "run.txt", "the runner's output")
            lines = {line.strip() for line in log.decode(errors="replace").splitlines()}
            problems += [
                f"{name}: {what}" for line, what in RUN_PROBLEMS.items() if line in lines
            ]  # fmt: skip
    for run in runs:
        result = name, run["config"], run["scenario"]
        item.runs[result] = run
        item.skips[result] = [
            s["check"] for s in skips if (s["config"], s["scenario"]) == result[1:]
        ]
    return problems


def matrix_problems(item):
    """Read every archived result of a report into item, and check that failed results are all that kept it from being
    eligible. Returns what no cause excuses."""
    report, tests = item.report, item.config.tests
    entries = report.get("tests")
    if tests is None:
        entries = {} if entries is None else None
    groups = {g.name: g for g in tests.groups} if tests else {}
    if not isinstance(entries, dict) or set(entries) - set(groups):
        return ["the report has other test groups than its commit"]
    problems, given, ran = [], [], {}
    for name, entry in entries.items():
        group = groups[name]
        configs = entry.get("configs") if isinstance(entry, dict) else None
        if (
            not is_text_list(configs)
            or not configs
            or configs != [c for c in group.configs if c in configs]
            or entry.get("evidence") != f"tests/{name}"
            or not is_text_list(entry.get("problems"))
        ):
            problems.append(f"{name}: malformed group in the report")
            continue
        mods = entry.get("mods")
        if (
            not isinstance(mods, list)
            or not all(isinstance(m, dict) and isinstance(m.get("files_sha256"), str) for m in mods)
            or [(m.get("workshop_id"), str(m.get("package_id")).lower()) for m in mods]
            != [(m.workshop_id, m.package_id.lower()) for m in group.mods]
        ):  # fmt: skip
            problems += entry["problems"] or [f"{name}: the report has other mods than the group"]  # fmt: skip
            continue
        given += entry["problems"]
        ran[name] = configs
        problems += group_problems(item, replace(group, configs=tuple(configs)), entry)
    recorded, reasons = report.get("problems"), report.get("not_eligible_because")
    if not is_text_list(recorded) or not is_text_list(reasons):
        return [*problems, "the report doesn't say what kept it from being eligible"]
    expected = recorded + left_out(groups.values(), ran)
    problems += [p for p in recorded if p not in given and p not in problems]
    problems += [p for p in reasons if p not in expected and p not in problems]
    if set(given) - set(recorded) or set(expected) - set(reasons) or report.get("eligible") is not (not reasons):  # fmt: skip
        problems.append("the report's eligibility disagrees with its problems")
    return problems


def gather(root, path, report, tagged):
    """Check one of several reports on its own, by the tools and settings of its commit."""
    commit, tag, version = report_identity(path, report)
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise Failure(f"{path} does not name a full mod commit")
    item = Evidence(
        path.parent, report, commit, committed_config(root, commit, "the report's commit")
    )  # fmt: skip
    config, problems = item.config, item.problems
    if report.get("snapshot") is not False:
        problems.append("it qualified a snapshot of the working tree, not a commit")
    done = run(["git", "merge-base", "--is-ancestor", commit, tagged], root, check=False)  # fmt: skip
    if done.returncode == 1:
        problems.append(f"its commit isn't in the history of {tag}, at {tagged}")
    elif done.returncode:
        raise Failure(f"cannot check the history of {tag}: {done.stdout.strip()}")
    problems += checklist_problems(report, config, commit)
    files = package_files(mod_files(root, commit, config.folder))
    committed = mod_version(parse_xml(files.get("About/About.xml", b"")))
    if version != committed or not VERSION.fullmatch(version):
        # The version names the download, so the rest can't be read.
        problems.append(
            f"its version is {version!r}, but modVersion is {committed} in {config.folder}/About/About.xml at {commit}"
        )
        return item
    problems += record_problems(report, config, tag, version)
    problems += tool_problems(root, report, commit)
    problems += download_problems(report, config, item.out, version, files, commit)[1]
    problems += matrix_problems(item)
    return item


def shared_inputs(item):
    """What must be the same in every report, by what to call it."""
    report = item.report
    package, environment = report.get("package", {}), report.get("environment")
    tools = report.get("tool_sha256")
    found = {
        "the ZIP's SHA-256": package.get("zip_sha256"),
        "the inventory's SHA-256": package.get("inventory_sha256"),
    }
    hashes = environment.get("sha256") if isinstance(environment, dict) else None
    if not isinstance(hashes, dict) or not set(environment) >= set(ENVIRONMENT):
        item.problems.append("it doesn't record the game and Harmony it ran with")
    else:
        found |= {what: environment[key] for key, what in ENVIRONMENT.items()}
        found |= {f"{name}'s SHA-256": h for name, h in hashes.items()}
    if isinstance(tools, dict):
        found |= {
            f"the test runner's {name}": h
            for name, h in tools.items()
            if name.startswith("InGame/")
        }
    return found


def mismatches(reports):
    """What differs between the reports, though one run would have had it the same throughout."""
    first, *others = reports
    inputs = shared_inputs(first)
    problems = []
    for other in others:
        theirs = shared_inputs(other)
        for what in dict.fromkeys((*inputs, *theirs)):
            if inputs.get(what) != theirs.get(what):
                problems.append(
                    f"{what} differs: {inputs.get(what)} in {first.out}, {theirs.get(what)} in {other.out}"
                )
    seen = {}
    for item in reports:
        for group, mods in item.mods.items():
            for mod, digest in mods.items():
                known, where = seen.setdefault((group, mod), (digest, item.out))
                if known != digest:
                    problems.append(
                        f"{group}: the files of {mod} differ between {where} and {item.out}"
                    )
    return problems


def why_not_counted(item, config, group, result):
    """Why a passed result says nothing of the tagged commit's test matrix, or None. The settings may have changed
    since the report's commit."""
    own = next(g for g in item.config.tests.groups if g.name == group.name)
    if [m.package_id.lower() for m in own.mods] != [m.package_id.lower() for m in group.mods]:  # fmt: skip
        return "the group had other mods"
    if item.config.tests.runner != config.tests.runner:
        return "another test runner ran it"
    _, found = row_problems(
        config.tests,
        group,
        config.package_id,
        item.runs[result],
        item.skips[result],
        dependencies(config),
    )
    return "; ".join(found) or None


def coverage_problems(reports, config, tag):
    """The results the tagged commit's test matrix asks for that no report has as passed."""
    problems = []
    for group in config.tests.groups if config.tests else ():
        for result in ((group.name, c, s) for c in group.configs for s in config.tests.scenarios):  # fmt: skip
            passed = [i for i in reports if i.runs.get(result, {}).get("outcome") == "PASSED"]  # fmt: skip
            why = [why_not_counted(item, config, group, result) for item in passed]
            if None not in why:
                problems.append(
                    f"no report has a passed result for {' '.join(result)}"
                    + "".join(
                        f"\nthe one in {item.out} doesn't count by the settings at {tag}: {reason}"
                        for item, reason in zip(passed, why, strict=True)
                    )
                )
    return problems


def explain(reports, causes, path):
    """Say how each report did, with the cause of every failure. Returns the failures that have none."""
    counts = {}
    for item in reports:
        for result in item.failed():
            counts[item.commit, *result] = counts.get((item.commit, *result), 0) + 1
    # A cause was written for one failure. It can't excuse the next one of the same commit unread.
    unclear = {c for c in causes if c.created is None and counts.get((c.commit, *c.result), 0) > 1}  # fmt: skip
    problems, used = [], set()
    for item in reports:
        failed = item.failed()
        passed = sum(run["outcome"] == "PASSED" for run in item.runs.values())
        say(
            f"\n{item.out}: {passed} of {len(item.runs)} results passed, at {item.commit}"
        )
        created = item.report.get("created")
        for result, run in failed.items():
            name, scenario = " ".join(result), result[2]
            say(f"  FAILED {name}: {run['problems']}")
            mine = [
                c
                for c in causes
                if (c.commit, *c.result[:2]) == (item.commit, *result[:2])
                and c.created in (None, created)
                and (c.scenario == scenario or scenario in c.covers)
            ]
            own = [c for c in mine if c.scenario == scenario]
            over = [c for c in mine if c.scenario in item.built_on(result)]
            cause = next((c for c in own + over if c not in unclear), None)
            if cause:
                used.add(cause)
                also = "" if cause.scenario == scenario else f", as for {cause.scenario}"  # fmt: skip
                say(f"    Cause{also}: " + cause.cause.strip().replace("\n", "\n    "))
                continue
            say("    No cause given")
            reason = f"no cause in {path}" if path else "no cause; give it with --explained"  # fmt: skip
            if own + over:
                reason = f'several reports of its commit have this failure. Add created = "{created}" to its cause in {path}'
            elif mine:
                reason = f"{path} covers it by {mine[0].scenario}, but it doesn't say that it builds on that one"
            problems.append(f"{item.out}: {name} failed, with {reason}")
    for cause in causes:
        if cause not in used and cause not in unclear:
            say(f"\nNote: {path} gives a cause for {' '.join(cause.result)} at {cause.commit}, which matches no failure here")  # fmt: skip
    return problems


def source_problems(root, config, reports, tagged, tag):
    """The DLL must come from the source at the tag. Only the reports built it."""
    if config.build is None:
        return []
    folder = Path(config.build.project).parent.as_posix()
    if any(not git(root, "diff", "--name-only", item.commit, tagged, "--", folder) for item in reports):  # fmt: skip
        return []
    advice = "Qualify the tagged commit too, if only for one configuration of a group"
    return [
        f"{folder} at {tag} differs from every report's, so none of them built the DLL from it. {advice}"
    ]


def verify_several(root, args):
    """Weigh several reports of one download together. Each result must have passed in one of them, and each failure
    needs a written cause."""
    paths = [Path(path).resolve() for path in args.report]
    causes = load_causes(args.explained) if args.explained else []
    found = [read_report(path) for path in paths]
    if any(report in found[:i] for i, report in enumerate(found)):
        raise Failure("the same report is given twice")
    tag, tagged = release_commit(root, found)
    config = committed_config(root, tagged, "the tagged commit")
    problems = tag_problems(root, tag, tagged, False, True)
    if not git(root, "ls-tree", tagged, "--", LOCK):
        problems.append(f"the tagged commit has no {LOCK} pin for rimworld-common")
    files = package_files(mod_files(root, tagged, config.folder))
    version = mod_version(parse_xml(files.get("About/About.xml", b""))) or ""
    if config.tag_for(version) != tag:
        problems.append(
            f"{config.where} at {tag} gives the tag {config.tag_for(version)} for its version, {version}"
        )
    reports = [gather(root, path, report, tagged) for path, report in zip(paths, found, strict=True)]  # fmt: skip
    problems += explain(reports, causes, args.explained)
    problems += mismatches(reports)
    name = f"{config.package}-{version}.zip"
    if any(item.config.package != config.package for item in reports):
        problems.append(
            f"the tagged settings require {name} with {config.package}/ at the top, but the qualified package name differs"
        )
    inventory = inventory_text(files)
    if any(item.report.get("package", {}).get("inventory_sha256") != sha256(inventory.encode()) for item in reports):  # fmt: skip
        problems.append(f"the mod's files at {tag} aren't those in the download")
    problems += source_problems(root, config, reports, tagged, tag)
    problems += coverage_problems(reports, config, tag)
    for item in reports:
        problems += [f"{item.out}: {problem}" for problem in item.problems]
    if args.staging:
        problems += folder_problems(
            config,
            Path(args.staging),
            parse_inventory(inventory),
            "the folder to upload",
            workshop=True,
        )

    say()
    report_problems(problems)
    if problems:
        say(f"FAILED: {len(problems)} problem(s); don't publish {name}")
        return 1
    failures = sum(len(item.failed()) for item in reports)
    say(
        f"PASSED: {name} is the download qualified for {tag}, at {tagged}, by {len(reports)} report(s) together,"
        f" with {failures} explained failure(s)."
    )
    more = []
    if tagged not in {item.commit for item in reports}:
        more.append(
            f"No report is of the tagged commit: run release check --commit {tag} for its changelog, docs and settings."
        )
    say_what_is_left(config, args.staging, more)
    return 0


def main(argv=None, *, launcher=None, rehearsal_root=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "qualify"):
        command = commands.add_parser(name)
        source = command.add_mutually_exclusive_group()
        source.add_argument(
            "--commit", default="HEAD", help="the commit to check (default HEAD)"
        )
        source.add_argument(
            "--worktree",
            action="store_true",
            help="read the working tree, committed or not",
        )
    commands.choices["check"].add_argument(
        "--development",
        action="store_true",
        help="allow a leading Unreleased section and an annotated version tag on an ancestor",
    )
    qualify = commands.choices["qualify"]
    qualify.set_defaults(rehearsal_root=rehearsal_root)
    qualify.add_argument(
        "--out",
        required=True,
        help="a new folder, outside the repository, for everything made",
    )
    qualify.add_argument(
        "--only",
        action="append",
        metavar="GROUP",
        help="run only this group of tests; give it again for more",
    )
    qualify.add_argument(
        "--config",
        action="append",
        metavar="NAME",
        help="run only this configuration of the groups chosen; give it again for more",
    )
    qualify.add_argument(
        "--standalone",
        action="store_true",
        help="use one process per scenario with the shared runner",
    )
    qualify.add_argument(
        "--no-game", action="store_true", help="stop before the in-game tests"
    )
    qualify.add_argument(
        "--workshop",
        default=os.environ.get("WORKSHOP_DIR")
        or str(
            Path.home()
            / "Library/Application Support/Steam/steamapps/workshop/content/294100"
        ),
        help="the Steam Workshop's folder of RimWorld's items, holding Harmony and the groups' mods",
    )
    verify = commands.add_parser("verify")
    verify.add_argument(
        "--report",
        action="append",
        required=True,
        metavar="FILE",
        help="the release-report.json that qualify wrote; give it again for more runs of the same download",
    )
    verify.add_argument(
        "--explained",
        metavar="FILE",
        help="a TOML file with the cause of each failed result in the reports",
    )
    verify.add_argument(
        "--staging",
        metavar="DIR",
        help="also check DIR, the folder to upload to the Steam Workshop, as in RimWorld's Mods folder",
    )
    args = parser.parse_args(argv)
    try:
        # SIGTERM and SIGHUP stop it as Ctrl-C does, removing its temporary folders.
        with bootstrap.stopping():
            if launcher is not None:
                status = launcher(args, argv)
                if status is not None:
                    return status
            return {
                "check": command_check,
                "qualify": command_qualify,
                "verify": command_verify,
            }[args.command](args)
    except KeyboardInterrupt as stop:
        return bootstrap.stop_code(stop)
    except (Failure, OSError) as e:
        say(f"FAILED: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
