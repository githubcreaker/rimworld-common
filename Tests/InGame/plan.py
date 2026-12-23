"""Resolve a mod's scenario descriptions into ordered launches. This step never starts the game."""

import argparse
import os
import re
import runpy
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path

import release
import workshop
import xmlcheck
from release import Failure

DLCS = ("Royalty", "Ideology", "Biotech", "Anomaly", "Odyssey")


def require(condition, message):
    if not condition:
        raise Failure(message)


def input_file(base, name):
    require(
        isinstance(name, str) and not release.path_problem(name),
        f"Invalid relative path {name!r}",
    )
    path = release.inside(base, name)
    if path is None:
        raise Failure(f"Missing file or folder {name!r} inside {base}")
    return path


def full_language(name):
    """The full name of the game's language that a short or misspelled name is for, or None."""
    short = xmlcheck.short_language(name).lower()
    return next(
        (
            full
            for full in xmlcheck.GAME_LANGUAGES
            if xmlcheck.short_language(full).lower() == short
        ),
        None,
    )


def mod_languages(root, overlays):
    """Custom language folders in this mod's load folders, including test overlays."""
    if not root.is_dir():
        return
    top = {p.name for p in root.iterdir() if p.is_dir()}
    entries = {}
    for path in root.glob("LoadFolders.xml", case_sensitive=False):
        try:
            entries = xmlcheck.load_folder_entries(xmlcheck.parse(path.read_bytes()))
        except xmlcheck.Malformed as e:
            raise Failure(f"Invalid {path}: {e}") from None
        break
    for folder, _ in xmlcheck.folders_for(release.RIMWORLD_VERSION, top, entries):
        languages = Path(folder) / "Languages"
        for target, source in [(Path(), root), *overlays]:
            # An overlay may supply all of Languages or just one language.
            if languages.is_relative_to(target):
                base = release.inside(source, languages.relative_to(target))
                if base:
                    for info in base.glob("*/LanguageInfo.xml", case_sensitive=True):
                        if info.is_file():
                            yield info.parent.name
            elif target.parent == languages and (source / "LanguageInfo.xml").is_file():
                yield target.name


def package_id(folder):
    pid = workshop.text_of(workshop.about(folder), "packageId")
    if problem := release.package_id_problem(pid):
        raise Failure(
            f"{folder}/About/About.xml has invalid packageId {pid!r}: {problem}"
        )
    return pid


def table(value, where, allowed=None):
    require(isinstance(value, dict), f"{where} must be a table")
    if allowed and (unknown := value.keys() - set(allowed.split())):
        raise Failure(f"Unknown setting in {where}: {', '.join(sorted(unknown))}")
    return value


@dataclass
class Scenario:
    mods: list[str]
    harness: str = ""
    parent: str = ""
    needs: list[str] = field(default_factory=list)
    args: list[str] = field(default_factory=list)
    language: str = "English"
    switch_language: str = ""  # the one the harness changes to at the main menu
    quick: bool = True
    draw: bool = False
    need_pass: bool = False
    settings: str = ""


@dataclass
class Launch:
    config: str
    dlcs: tuple
    name: str
    scenario: Scenario
    mods: list[str]
    out: Path
    log: Path
    stdout: Path
    args: list[str]
    measure: bool = False


def arguments(argv, hooks):
    parser = argparse.ArgumentParser(
        description="Run the mod's in-game scenarios on macOS."
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--check-mods",
        action="store_true",
        help="read-only check of game and Workshop versions",
    )
    action.add_argument(
        "--record-mods",
        action="store_true",
        help="update the tested list after a passing run",
    )
    action.add_argument(
        "--plan",
        action="store_true",
        help="print the launch plan without building or running",
    )
    action.add_argument(
        "--plan-json",
        action="store_true",
        help="show scenarios and process boundaries without launching",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--batch",
        action="store_true",
        help="use the profile's tested pairs (default) and show process numbers with --plan",
    )
    mode.add_argument(
        "--standalone",
        action="store_true",
        help="start a fresh process for each scenario",
    )
    parser.add_argument("--release-group", help="name of the release group being run")
    parser.add_argument(
        "--limit", type=int, help="maximum game starts, including fallbacks"
    )
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--window", action="store_true")
    view.add_argument("--headless", action="store_true")
    configs = parser.add_mutually_exclusive_group()
    configs.add_argument("--config", action="append", default=[])
    configs.add_argument("--without-dlc", action="append", choices=DLCS, default=[])
    parser.add_argument("--with-mod", type=Path, action="append", default=[])
    parser.add_argument("--mod-config", type=Path, action="append", default=[])
    parser.add_argument("--work", type=Path)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--package", type=Path)
    source.add_argument("--dll", type=Path)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument(
        "scenarios", nargs="*", help="default all, in release.toml order"
    )
    common = set(vars(parser.parse_known_args([])[0]))
    if "options" in hooks:
        hooks["options"](parser)
    args = parser.parse_args(argv)
    require(args.limit is None or args.limit >= 0, "--limit must be nonnegative")
    # `argparse` converts string defaults when parsing, but `get_default` returns
    # the raw string. Compare like types, including an explicitly supplied default.
    changed = set()
    for option in parser._actions:
        key = option.dest
        if key in common or key not in vars(args):
            continue
        default = parser.get_default(key)
        if (
            default is not argparse.SUPPRESS
            and isinstance(default, str)
            and callable(option.type)
        ):
            default = option.type(default)
        if vars(args)[key] != default:
            changed.add(key)
    args.hook_options = sorted(changed)
    require(
        bool(args.package) == bool(args.inventory),
        "--package and --inventory go together",
    )
    for path in args.mod_config:
        require(
            path.is_file() and path.match("Mod_?*.xml"),
            f"Expected a Mod_<folder>_<class>.xml file: {path}",
        )
    if args.dll:
        require(args.dll.is_file(), f"No DLL at {args.dll}")
    return args


class Run:
    def __init__(self, proj, argv):
        self.proj = proj
        self.place = workshop.places()
        self.harmony = Path(
            os.environ.get("HARMONY_DIR") or self.place.workshop / "2009463077"
        ).resolve()
        self.inputs = self.assets = proj.profile_path.parent
        self.profile = p = table(
            proj.profile,
            proj.profile_path,
            "prefix dll_field mod_folder work timeout exit_grace local overlays defaults scenario workshop settings hooks "
            "batch screenshots layout log_format installed_dlcs use_mod_flag ignore_workshop_duplicates check_mod_order check_language shared_properties",
        )
        require(
            proj.config.build, "The shared in-game runner needs [build] in release.toml"
        )
        require(p, f"Supply {self.assets}/runner.toml")
        properties = p.get("shared_properties", [])
        require(
            isinstance(properties, list)
            and all(
                isinstance(name, str) and re.fullmatch(r"[\w.]+", name)
                for name in properties
            ),
            "shared_properties must list MSBuild property names",
        )
        for key in ("prefix", "dll_field", "mod_folder"):
            require(
                isinstance(p.get(key), str) and release.NAME.fullmatch(p[key]),
                f"Missing or invalid {key}",
            )
        for key in (
            "installed_dlcs",
            "use_mod_flag",
            "ignore_workshop_duplicates",
            "check_mod_order",
            "check_language",
        ):
            require(isinstance(p.get(key, False), bool), f"{key} must be true or false")
        require(
            p.get("layout", "flat") in ("flat", "per-config", "player"),
            "Unknown results layout",
        )
        require(
            p.get("log_format", "checks") in ("checks", "test"), "Unknown log format"
        )
        self.prefix = p["prefix"]
        self.tag = self.prefix.upper() + "TEST"
        if override := os.environ.get(self.prefix + "_TESTED_MODS"):
            tests = replace(proj.tests, tested_mods=str(Path(override).resolve()))
            self.proj = replace(proj, config=replace(proj.config, tests=tests))
        self.folder = p["mod_folder"]
        self.hooks = (
            runpy.run_path(str(input_file(self.inputs, p["hooks"])))
            if "hooks" in p
            else {}
        )
        self.args = arguments(argv, self.hooks)
        self.starts: list[dict] = []
        self.paths()
        known = self.mod_sources()
        self.read_scenarios(known)
        self.batches = self.read_batches()
        self.screenshots = table(p.get("screenshots", {}), "screenshots")
        for name, files in self.screenshots.items():
            require(
                name in self.scenarios
                and isinstance(files, list)
                and all(
                    isinstance(f, str)
                    and release.NAME.fullmatch(f)
                    and f.endswith(".png")
                    for f in files
                ),
                f"Invalid screenshot list for {name}",
            )
        self.select_launches()
        self.destinations()

    def paths(self):
        p, a, proj = self.profile, self.args, self.proj
        self.timeout = os.environ.get(self.prefix + "_TEST_TIMEOUT") or p.get(
            "timeout", 300
        )
        self.start_timeout = os.environ.get(self.prefix + "_TEST_START_TIMEOUT") or 120
        self.exit_grace = p.get("exit_grace", 15)
        default_work = p.get("work", proj.config.package.lower() + "-ingame-tests")
        require(
            isinstance(default_work, str) and release.NAME.fullmatch(default_work),
            "Invalid work folder name",
        )
        self.work = Path(
            a.work
            or os.environ.get(self.prefix + "_TEST_DIR")
            or Path(os.environ.get("TMPDIR") or "/tmp") / default_work
        ).resolve()
        require("=" not in str(self.work), f"The game can't use '=' in {self.work}")
        self.results = self.work / "results"
        self.savedata = self.work / "savedata"
        self.mods_dir = self.place.app / "Mods"
        self.logs = Path(
            os.environ.get("LOG_DIR")
            or Path.home()
            / "Library/Application Support/Ludeon Studios/RimWorld by Ludeon Studios/Logs"
        ).resolve()
        self.screen = (1280, 800)
        self.inventory = None
        self.settings = None
        if "settings" in p:
            require(
                isinstance(p["settings"], str)
                and release.NAME.fullmatch(p["settings"]),
                "Invalid settings class",
            )
            self.settings = (
                self.savedata / "Config" / f"Mod_{self.folder}_{p['settings']}.xml"
            )

    def mod_sources(self):
        p, a, proj = self.profile, self.args, self.proj
        self.local = {}
        known = {proj.config.package_id.lower()}
        for name, src in table(p.get("local", {}), "local").items():
            require(release.NAME.fullmatch(name), f"Invalid test folder {name}")
            folder = input_file(self.assets, src)
            pid = package_id(folder).lower()
            require(
                pid in proj.tests.runner_mods and pid not in known,
                f"Duplicate or unlisted test mod {pid}",
            )
            self.local[name] = folder
            known.add(pid)
        self.overlays = {}
        for name, src in table(p.get("overlays", {}), "overlays").items():
            require(
                not release.path_problem(name) and name.split("/")[0] in self.local,
                f"Invalid overlay {name}",
            )
            self.overlays[name] = input_file(self.assets, src)
        self.items = {}
        for mod in (*proj.tests.base_mods, *proj.scenario_mods):
            pid = mod.package_id.lower()
            require(pid not in known, f"Duplicate {pid}")
            self.items[pid] = (
                mod.package_id,
                self.harmony
                if pid == "brrainz.harmony"
                else self.place.workshop / mod.workshop_id,
            )
            known.add(pid)
        self.extras = {}
        for folder in a.with_mod:
            pid = package_id(folder)
            require(
                pid.lower() not in known and pid.lower() not in proj.tests.runner_mods,
                f"Duplicate --with-mod or runner mod {pid}",
            )
            self.extras[pid] = folder.resolve()
            known.add(pid.lower())
        return known

    def custom_language(self, name, ids):
        # A short name of a built-in language is an alias for its files only.
        if not name or name in xmlcheck.SHORT_LANGUAGES:
            return False
        config = self.proj.config
        if config.package_id.lower() in ids:
            root = self.args.package or self.proj.root / config.folder
            if name in mod_languages(root, []):
                return True
        for dest, root in self.local.items():
            if package_id(root).lower() in ids:
                overlays = [
                    (Path(path).relative_to(dest), source)
                    for path, source in self.overlays.items()
                    if Path(path).is_relative_to(dest)
                ]
                if name in mod_languages(root, overlays):
                    return True
        return any(
            pid.lower() in ids and name in mod_languages(root, [])
            for pid, root in (*self.items.values(), *self.extras.items())
        )

    def read_scenarios(self, known):
        p, proj = self.profile, self.proj
        overrides = table(p.get("scenario", {}), "scenario")
        require(
            not (overrides.keys() - set(proj.tests.scenarios)),
            "runner.toml overrides an unknown scenario",
        )
        require(
            len(set(proj.tests.scenarios)) == len(proj.tests.scenarios),
            "Duplicate scenario",
        )
        self.scenarios = {}
        for name in proj.tests.scenarios:
            fields = table(p.get("defaults", {}), "defaults") | table(
                overrides.get(name, {}), name
            )
            try:
                sc = Scenario(**deepcopy(fields))
            except TypeError as e:
                raise Failure(f"Scenario {name}: {e}") from None
            for key in ("mods", "args", "needs"):
                values = getattr(sc, key)
                require(
                    isinstance(values, list)
                    and all(isinstance(v, str) and v for v in values),
                    f"Invalid {name}.{key}",
                )
            for key in ("quick", "draw", "need_pass"):
                require(isinstance(getattr(sc, key), bool), f"Invalid {name}.{key}")
            for key in ("language", "switch_language", "harness", "parent", "settings"):
                require(isinstance(getattr(sc, key), str), f"Invalid {name}.{key}")
            ids = [m.lower() for m in self.expand(sc.mods)]
            for key in ("language", "switch_language"):
                value = getattr(sc, key)
                if key == "switch_language" and not value:
                    continue
                # With an unknown name the game starts in English and logs nothing.
                require(
                    value in xmlcheck.GAME_LANGUAGES
                    or self.custom_language(value, ids),
                    f"Unknown language {value!r} in {name}.{key}. "
                    + (
                        f"Use the full name of its folder, {full!r}"
                        if (full := full_language(value))
                        else "Use the full name of its folder in the game, as 'German (Deutsch)'"
                    ),
                )
            require(
                not sc.switch_language or p.get("check_language"),
                f"{name}.switch_language needs check_language = true",
            )
            require(
                release.NAME.fullmatch(sc.harness or name),
                f"Invalid harness for {name}",
            )
            require(
                not sc.parent or sc.parent in self.scenarios,
                f"{name} needs an earlier parent scenario",
            )
            require(set(sc.needs) <= set(DLCS), f"Unknown DLC in {name}")
            if sc.settings:
                require(
                    self.settings and input_file(self.inputs, sc.settings).is_file(),
                    f"Invalid settings in {name}",
                )
            require(
                len(ids) == len(set(ids)) and set(ids) <= known,
                f"Unknown or duplicate mods in {name}: {ids}",
            )
            require(sc.mods.count("$extras") == 1, f"{name} must include $extras once")
            require(
                not sc.need_pass or sc.parent, f"{name} needs a parent for need_pass"
            )
            with_mod = proj.config.package_id.lower() in ids
            require(
                with_mod == (name not in proj.tests.without_mod),
                f"{name} disagrees with tests.without_mod",
            )
            require(
                not with_mod
                or all(m.package_id.lower() in ids for m in proj.tests.base_mods),
                f"{name} omits a base mod",
            )
            self.scenarios[name] = sc

    def read_batches(self):
        """Accept only explicitly named pairs, with an unambiguous successor."""
        pairs = {}
        controls = {f"{g.name}/{c}" for g in self.proj.tests.groups for c in g.configs}
        rules = self.profile.get("batch", [])
        require(isinstance(rules, list), "Use [[batch]] for each pair")
        for rule in rules:
            row = table(rule, "batch", "scenarios standalone")
            names = row.get("scenarios")
            exclude = row.get("standalone", [])
            require(
                isinstance(names, list)
                and len(names) == 2
                and all(isinstance(n, str) and n in self.scenarios for n in names)
                and names[0] != names[1]
                and names[0] not in pairs,
                f"Invalid batch scenarios: {names}",
            )
            require(
                isinstance(exclude, list)
                and all(isinstance(c, str) and c in controls for c in exclude),
                f"Invalid batch controls: {exclude}",
            )
            pairs[names[0]] = (names[1], exclude)
        return pairs

    def split_reason(self, first, following, group):
        rule = self.batches.get(first.name)
        if not rule:
            return "no declared successor"
        name, exclude = rule
        if f"{group}/{first.config}" in exclude:
            return "fresh-process control"
        if not following or following.name != name or first.config != following.config:
            return "successor not selected next"
        a, b = first.scenario, following.scenario
        if (
            first.mods != following.mods
            or first.dlcs != following.dlcs
            or a.language != b.language
            or a.switch_language  # b would start in that language
            or a.args != b.args
            or a.draw != b.draw
            or a.settings != b.settings
            or a.needs != b.needs
            or a.need_pass
            or b.need_pass
            or (
                self.settings
                and any(sc.parent == first.name for sc in self.scenarios.values())
            )
            or (self.settings and a.parent != b.parent)
            or (not self.settings and b.parent not in ("", first.name, a.parent))
        ):
            return "different inputs or dependencies"
        return ""

    def processes(self, launches=None, group=None):
        """Keep the original scenario order and return one or two phases per process."""
        reason = ""
        if launches is None:
            launches = self.launches
            args = self.args
            known = [
                g.name
                for g in self.proj.tests.groups
                if [m.package_id.lower() for m in g.mods]
                == [k.lower() for k in self.extras]
            ]
            group = args.release_group or (known[0] if len(known) == 1 else None)
            if args.standalone:
                reason = "standalone mode"
            elif group not in known:
                reason = "custom mod list"
            elif (
                args.mod_config
                or args.without_dlc
                or args.window
                or args.headless
                or args.dll
                or args.hook_options
            ):
                reason = "custom launch options"
        i = 0
        while i < len(launches):
            first = launches[i]
            following = launches[i + 1] if i + 1 < len(launches) else None
            why = reason or self.split_reason(first, following, group)
            size = 1 if why else 2
            yield launches[i : i + size], why
            i += size

    def release_plan(self, group):
        """Count declared pairs within each configuration of a release group."""
        for cfg in group.configs:
            launches = [self.launch(cfg, name) for name in self.proj.tests.scenarios]
            yield from self.processes(launches, group.name)

    def select_launches(self):
        p, a, proj = self.profile, self.args, self.proj
        self.configs = dict(proj.tests.configs)
        if p.get("installed_dlcs") or a.without_dlc:
            for dlc in DLCS:
                self.configs.setdefault(dlc, (dlc,))
            self.configs["default"] = tuple(
                d
                for d in DLCS
                if d not in a.without_dlc and (self.place.app / "Data" / d).is_dir()
            )
        self.selected = a.config or (
            ["default"] if "default" in self.configs else list(self.configs)
        )
        self.call("prepare", self)
        require(
            type(self.exit_grace) is int and self.exit_grace > 0,
            "exit_grace must be a positive whole number of seconds",
        )
        for val in (self.timeout, self.start_timeout):
            require(
                re.fullmatch(r"[1-9][0-9]*", str(val)),
                "Timeouts must be positive whole seconds",
            )
        require(
            len(set(self.selected)) == len(self.selected), "Duplicate configuration"
        )
        self.names = []

        def include(name):
            if name in self.names:
                return
            require(name in self.scenarios, f"Unknown scenario {name}")
            if parent := self.scenarios[name].parent:
                include(parent)
            self.names.append(name)

        for name in a.scenarios or self.scenarios:
            include(name)
        for config in self.selected:
            require(
                config in self.configs and set(self.configs[config]) <= set(DLCS),
                f"Unknown configuration or DLC in {config}",
            )
        self.launches = [self.launch(c, n) for c in self.selected for n in self.names]
        self.check_logs(self.launches)

    def check_logs(self, launches):
        """`core` with `dlc-save` and `core-dlc` with `save` would both give `core-dlc-save.log`."""
        logs = {}
        for launch in launches:
            other = logs.setdefault(str(launch.log).lower(), launch)
            require(
                other is launch,
                f"{other.config} {other.name} and {launch.config} {launch.name} would share the log file"
                f' {launch.log.name}. Rename one, or set layout = "per-config"',
            )

    def destinations(self):
        proj, a = self.proj, self.args
        self.used = {pid.lower() for launch in self.launches for pid in launch.mods}
        self.required = [entry for pid, entry in self.items.items() if pid in self.used]
        self.copies = {
            self.folder: a.package or input_file(proj.root, proj.config.folder)
        }
        self.remote = {}
        for kind, entries in (("Item", self.required), ("Extra", self.extras.items())):
            for n, (pid, path) in enumerate(entries, 1):
                suffix = "Harmony" if pid.lower() == "brrainz.harmony" else f"{kind}{n}"
                self.remote[f"{self.prefix}Test_{suffix}"] = (pid, path)
        destinations = [self.folder, *self.local, *self.remote]
        require(
            len({s.lower() for s in destinations}) == len(destinations),
            "Two mods use the same test folder",
        )

    def call(self, name, *args):
        if name in self.hooks:
            return self.hooks[name](*args)

    def expand(self, tokens):
        values = {
            "$mod": [self.proj.config.package_id],
            "$extras": list(self.extras),
            "$workshop": [m.package_id for m in self.proj.scenario_mods],
        }
        return [pid for token in tokens for pid in values.get(token, [token])]

    def launch(self, config, name):
        sc = self.scenarios[name]
        ids = self.expand(sc.mods)
        layout = self.profile.get("layout", "flat")
        out = self.results / config if layout == "per-config" else self.results
        label = (
            name
            if layout == "per-config" or config == "default"
            else f"{config}-{name}"
        )
        log = out / (f"{label}.log" if layout == "flat" else f"player-{label}.log")
        args = (["-quicktest"] if sc.quick else []) + release.expand(
            sc.args, {"mods": ",".join(ids), "out": out}
        )
        return Launch(
            config,
            self.configs[config],
            name,
            sc,
            ids,
            out,
            log,
            out / f"stdout-{label}.txt",
            args,
        )
