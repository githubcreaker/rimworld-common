"""Tests of release.py: each mistake a release can carry, made on purpose in a folder of its own, must be caught.
They use a made-up mod, Example, with settings of its own.

    python3 -m unittest discover -s <the folder holding both>

They need git, not the game, the .NET SDK or the linters.
"""

import contextlib
import dataclasses
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release

HERE = Path(__file__).resolve().parent

# One black RGB pixel.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c63606060000000040001f61738550000000049454e44ae426082"
)

CONFIG = """
[mod]
folder = "Example"
package = "Example"
package_id = "someone.Example"
manifest_identifier = "Example"
files = [
    "1.7/Assemblies/Example.dll",
    "About/About.xml",
    "About/Manifest.xml",
    "About/Preview.png",
    "Languages/English/Keyed/Example.xml",
    "LICENSE.txt",
]
[mod.copies]
"LICENSE.txt" = "LICENSE"
[mod.declarations]
supportedVersions = ["1.7"]
modDependencies = ["brrainz.harmony"]
loadAfter = ["brrainz.harmony"]
incompatibleWith = ["someone.Rival"]

[release]
manual_checks = ["The preview reads well."]

[build]
project = "Source/Example/Example.csproj"
dll = "1.7/Assemblies/Example.dll"
command = ["dotnet", "build", "-p:Managed={managed}/", "-p:Harmony={harmony}", "{rimworld}"]

[translations]
key_prefix = "Example."
code = ["Source"]

[tests]
runner = ["bash", "Tests/run.sh"]
scenarios = ["main", "load"]
[tests.configs]
core = []
all = ["Royalty", "Biotech"]
Biotech = ["Biotech"]
[tests.skips]
"the Royalty checks" = { expansion = "Royalty" }
"the Biotech checks" = { expansion = "Biotech" }
"the Character Editor checks" = { mods = ["void.charactereditor"] }
[[tests.groups]]
name = "baseline"
configs = ["core", "all", "Biotech"]
[[tests.groups]]
name = "character-editor"
configs = ["all"]
mods = [{ workshop_id = "1874644848", package_id = "void.CharacterEditor", name = "Character Editor" }]
"""
# The declarations `ABOUT` makes for a mod with the settings in `MINIMAL`.
DECLARATIONS = """
[mod.declarations]
supportedVersions = ["1.7"]
modDependencies = ["brrainz.harmony"]
loadAfter = ["brrainz.harmony"]
incompatibleWith = ["someone.Rival"]
"""
MINIMAL = """
[mod]
folder = "Example"
package = "Example"
package_id = "someone.Example"
files = ["About/About.xml"]
"""
ABOUT = """<?xml version="1.0" encoding="utf-8" ?>
<ModMetaData>
\t<name>Example</name>
\t<author>Someone</author>
\t<packageId>someone.Example</packageId>
\t<modVersion>{version}</modVersion>
\t<supportedVersions><li>1.7</li></supportedVersions>
\t<modDependencies><li><packageId>brrainz.harmony</packageId><displayName>Harmony</displayName><steamWorkshopUrl>steam://url/CommunityFilePage/2009463077</steamWorkshopUrl></li></modDependencies>
\t<loadAfter><li>brrainz.harmony</li></loadAfter>
\t<incompatibleWith><li>someone.Rival</li></incompatibleWith>
\t<description>An example.</description>
</ModMetaData>
"""
MANIFEST = (
    "<Manifest><identifier>Example</identifier><version>{version}</version></Manifest>"
)
ENGLISH = """<LanguageData>
\t<Example.Operation>operation: {OPERATION}</Example.Operation>
\t<Example.OperationBy>operation by {DOCTOR}: {OPERATION}</Example.OperationBy>
</LanguageData>
"""


def config(text=CONFIG):
    return release.load_config(text)


def evaluated_properties(version="0.1.0", **more):
    """The version properties as MSBuild evaluates them for a project that sets only <Version>."""
    found = dict.fromkeys(
        ("Version", "AssemblyVersion", "FileVersion", "InformationalVersion"), ""
    )
    found.update(dict.fromkeys(release.GENERATED_VERSIONS, ""), Version=version)
    found.update(more)
    return found


def mod(version="0.1.0", about=None, manifest=None):
    """The mod's files, as release.mod_files gives them, with the version written in each."""
    files = {
        "1.7/Assemblies/Example.dll": b"MZ dll",
        "About/About.xml": (about or ABOUT).format(version=version).encode(),
        "About/Manifest.xml": (manifest or MANIFEST).format(version=version).encode(),
        "About/Preview.png": PNG,
        "Languages/English/Keyed/Example.xml": ENGLISH.encode(),
        "LICENSE.txt": b"MIT License\n",
    }
    return {path: ("100644", content) for path, content in files.items()}


def git(repo, *args):
    who = [
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@localhost",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "tag.gpgsign=false",
    ]
    return subprocess.run(
        ["git", "-C", str(repo), *who, *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def repository(folder, files):
    """A git repository with one commit of these files, by path from its root."""
    git(folder, "-c", "init.defaultBranch=main", "init", "--quiet")
    for path, content in files.items():
        target = Path(folder) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    git(folder, "add", "--all")
    git(folder, "commit", "--quiet", "-m", "first")
    return git(folder, "rev-parse", "HEAD")


def common_checkout(common):
    """Commit the current tool sources in a disposable shared repository."""
    common.mkdir(parents=True)
    return repository(
        common,
        {
            f"Tests/{name}": (release.COMMON / name).read_bytes()
            for name in release.common_hashes()
        },
    )


class Usage(unittest.TestCase):
    def test_the_usage_text_gives_every_option(self):
        doc = release.__doc__ or ""
        for command in ("check", "qualify", "verify"):
            given = doc.partition(f"release {command}")[2].partition("python3 -")[0]
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                release.main([command, "--help"])
            options = set(re.findall(r"--[a-z-]+", out.getvalue())) - {"--help"}
            self.assertTrue(options)
            for option in options:
                with self.subTest(command=command, option=option):
                    self.assertIn(option, given)

    def test_the_guide_gives_the_defaults(self):
        guide = (HERE / "RELEASE.md").read_text()
        config = release.load_config(MINIMAL)
        self.assertIn(
            f"`changelog` defaults to `{config.changelog}` and `tag` to `{config.tag}`",
            guide,
        )


class Settings(unittest.TestCase):
    def failure(self, text):
        with self.assertRaises(release.Failure) as caught:
            release.load_config(text)
        return str(caught.exception)

    def test_standard_configs_are_opt_in_and_leave_extra_configurations_alone(self):
        self.assertEqual(config().tests.configs["all"], ("Royalty", "Biotech"))
        standard = CONFIG.replace(
            "[tests]", "[tests]\nstandard_configs = true"
        ).replace(
            'all = ["Royalty", "Biotech"]',
            'all = ["Royalty", "Ideology", "Biotech", "Anomaly", "Odyssey"]',
        )
        self.assertEqual(config(standard).tests.configs["Biotech"], ("Biotech",))
        for change, key in (
            ('core = ["Royalty"]', "core"),
            ("", "core"),
            ("", "all"),
            ('all = ["Ideology", "Biotech", "Anomaly", "Odyssey"]', "all"),
            ('all = ["Ideology", "Royalty", "Biotech", "Anomaly", "Odyssey"]', "all"),
            (
                'all = ["Royalty", "Ideology", "Biotech", "Anomaly", "Odyssey", "Odyssey"]',
                "all",
            ),
        ):
            with self.subTest(change=change, key=key):
                prior = next(
                    line
                    for line in standard.splitlines()
                    if line.startswith(key + " =")
                )
                self.assertIn(
                    f"tests.configs.{key} must be",
                    self.failure(standard.replace(prior, change)),
                )
        self.assertIn(
            "tests.standard_configs must be true or false",
            self.failure(standard.replace("= true", "= 1")),
        )

    def test_metadata_derives_urls_from_the_reviewed_repository_branch_and_folder(self):
        settings = CONFIG.replace('folder = "Example"', 'folder = "Mods/Test #1 %20"')
        settings += '\n[mod.metadata]\nname = "My Example"\ngithub = "Owner/Example"\nmanifest_branch = "master"\npreview_ratio = [16, 9]\n'
        metadata = config(settings).metadata
        self.assertEqual(metadata.name, "My Example")
        self.assertEqual(metadata.preview_ratio, (16, 9))
        self.assertEqual(metadata.repository, "https://github.com/Owner/Example")
        self.assertEqual(
            metadata.manifest_uri,
            "https://raw.githubusercontent.com/Owner/Example/master/Mods/Test%20%231%20%2520/About/Manifest.xml",
        )

    def test_metadata_settings_require_reviewed_values_and_applicable_files(self):
        details = '\n[mod.metadata]\nname = "Example"\ngithub = "owner/repo"\n'
        self.assertIsNone(config(MINIMAL).metadata)
        self.assertIsNone(config(MINIMAL + details).metadata.manifest_uri)
        for text, reason in (
            (MINIMAL + details.replace("owner/repo", "owner/repo/more"), "github"),
            (MINIMAL + details.replace("owner/repo", "owner/.."), "github"),
            (MINIMAL + details.replace('name = "Example"', ""), "name"),
            (MINIMAL + details + 'manifest_branch = "main"', "manifest_branch"),
            (CONFIG + details, "manifest_branch"),
            (CONFIG + details + 'manifest_branch = "../main"', "manifest_branch"),
            (MINIMAL + details + "preview_ratio = [16, 9]", "preview_ratio"),
        ):
            with self.subTest(reason=reason, text=text):
                self.assertIn(f"mod.metadata.{reason}", self.failure(text))
        for ratio in (
            "[0, 9]",
            "[16, -1]",
            "[true, 9]",
            "[16]",
            "[16, 9, 4]",
            '"16:9"',
        ):
            with self.subTest(ratio=ratio):
                self.assertIn(
                    "two positive integers",
                    self.failure(MINIMAL + details + f"preview_ratio = {ratio}"),
                )

    def test_required_settings_and_nonempty_test_groups(self):
        no_groups = CONFIG.partition("[[tests.groups]]")[0]
        for text, problem in (
            ("[release]", "mod is missing"),
            ("mod = 1", "mod must be a table"),
            (MINIMAL.partition("files =")[0], "mod.files is missing"),
            (
                MINIMAL + '\n[release]\nlint = "check"',
                "release.lint must be a list of commands",
            ),
            (no_groups, "[[tests.groups]] must list at least one group"),
            (
                no_groups.replace("[tests]", "[tests]\ngroups = []"),
                "[[tests.groups]] must list at least one group",
            ),
        ):
            with self.subTest(text=text):
                self.assertIn(problem, self.failure(text))

    def test_download_paths_and_copy_sources(self):
        for name, reason in (
            ("../outside", "empty, . or .. part"),
            ("/absolute", "not a plain relative path"),
            (r"About/bad\tname", "a control character"),
        ):
            with self.subTest(name=name):
                problem = self.failure(MINIMAL.replace("About/About.xml", name))
                self.assertIn("mod.files", problem)
                self.assertIn(reason, problem)
        for source in ('""', "42"):
            with self.subTest(source=source):
                problem = self.failure(CONFIG.replace('= "LICENSE"', f"= {source}"))
                self.assertIn("mod.copies.'LICENSE.txt' must name a file", problem)

    def test_the_example(self):
        c = config()
        self.assertEqual(
            (c.folder, c.package, c.package_id),
            ("Example", "Example", "someone.Example"),
        )
        self.assertEqual(c.tag_for("1.2.3"), "v1.2.3")
        self.assertEqual(c.changelog, "CHANGELOG.md")
        assert c.tests is not None
        self.assertEqual(
            [g.name for g in c.tests.groups], ["baseline", "character-editor"]
        )
        self.assertEqual(
            c.tests.mod_skips,
            {"the Character Editor checks": ("void.charactereditor",)},
        )
        self.assertEqual(c.tests.groups[1].mods[0].package_id, "void.CharacterEditor")

    def test_a_mod_without_code_or_tests(self):
        c = config(MINIMAL)
        self.assertEqual(
            (c.build, c.translations, c.tests, c.lint, c.manifest_identifier),
            (None, None, None, (), None),
        )

    def test_a_setting_or_section_it_doesn_t_know(self):
        self.assertIn(
            "mod.folders isn't a setting", self.failure(MINIMAL + 'folders = "x"\n')
        )
        self.assertIn(
            "[deploy] isn't a section", self.failure(MINIMAL + "[deploy]\nx = 1\n")
        )

    def test_a_missing_or_mistyped_setting(self):
        self.assertIn(
            "mod.package_id is missing",
            self.failure(MINIMAL.replace('package_id = "someone.Example"\n', "")),
        )
        self.assertIn(
            "mod.files must be a list",
            self.failure(MINIMAL.replace('["About/About.xml"]', '"About/About.xml"')),
        )
        self.assertIn("isn't valid TOML", self.failure("[mod"))
        self.assertIn(
            "mod.package_id is 'Example', which the game doesn't take: it must have a dot",
            self.failure(MINIMAL.replace('"someone.Example"', '"Example"')),
        )

    def test_settings_that_contradict(self):
        self.assertIn(
            "build.dll is 1.7/Assemblies/Other.dll, which mod.files doesn't list",
            self.failure(
                CONFIG.replace(
                    'dll = "1.7/Assemblies/Example.dll"',
                    'dll = "1.7/Assemblies/Other.dll"',
                )
            ),
        )
        self.assertIn(
            "names 'Odyssey', which tests.configs doesn't",
            self.failure(CONFIG.replace('configs = ["all"]', 'configs = ["Odyssey"]')),
        )
        self.assertIn(
            "one of the two",
            self.failure(
                CONFIG.replace(
                    '{ expansion = "Royalty" }',
                    '{ expansion = "Royalty", mods = ["x.y"] }',
                )
            ),
        )
        self.assertIn(
            "release.tag must hold {version}",
            self.failure(CONFIG.replace("[release]", '[release]\ntag = "latest"')),
        )
        self.assertIn(
            "isn't one of mod.files",
            self.failure(
                CONFIG.replace('"LICENSE.txt" = "LICENSE"', '"COPYING.txt" = "COPYING"')
            ),
        )
        self.assertIn(
            "never goes in the download",
            self.failure(
                MINIMAL.replace(
                    '["About/About.xml"]',
                    '["About/About.xml", "About/PublishedFileId.txt"]',
                )
            ),
        )
        self.assertIn(
            "gives a name twice",
            self.failure(
                CONFIG.replace('name = "character-editor"', 'name = "baseline"')
            ),
        )
        self.assertIn(
            "tests.without_mod names 'reinstall', which tests.scenarios doesn't",
            self.failure(
                CONFIG.replace('runner = ["bash"', 'without_mod = ["reinstall"]\nrunner = ["bash"')
            ),
        )  # fmt: skip

    def test_names_and_paths_that_could_lead_elsewhere(self):
        for old, new, setting in (
            ('package = "Example"', 'package = "../Example"', "mod.package"),
            ('package = "Example"', 'package = "Ex/ample"', "mod.package"),
            ('package = "Example"', 'package = ".."', "mod.package"),
            ('folder = "Example"', 'folder = "/Users/someone/Example"', "mod.folder"),
            ('folder = "Example"', 'folder = "../Example"', "mod.folder"),
            ('"LICENSE.txt" = "LICENSE"', '"LICENSE.txt" = "/etc/passwd"', "mod.copies"),
            ("[release]", '[release]\nchangelog = "../CHANGELOG.md"', "release.changelog"),
            ("[release]", '[release]\ntag = "v{version} final"', "release.tag"),
            ('project = "Source/', 'project = "/Source/', "build.project"),
            ('code = ["Source"]', 'code = ["Source", "../other"]', "translations.code"),
            ('name = "baseline"', 'name = "../baseline"', "tests.groups[0].name"),
            ('workshop_id = "1874644848"', 'workshop_id = "../1874644848"', "workshop_id"),
            ("core = []", '"core/x" = []', "tests.configs"),
            ('scenarios = ["main", "load"]', 'scenarios = ["main", "../load"]', "tests.scenarios"),
            ("[mod.copies]", 'workshop_id = "12a"\n[mod.copies]', "mod.workshop_id"),
            ("[mod.copies]", 'workshop_id = "18446744073709551616"\n[mod.copies]', "mod.workshop_id"),
            ("[mod.copies]", f'workshop_id = "{"9" * 5000}"\n[mod.copies]', "mod.workshop_id"),
            ('workshop_id = "1874644848"', 'workshop_id = "18446744073709551616"', "workshop_id"),
        ):  # fmt: skip
            with self.subTest(new):
                self.assertIn(setting, self.failure(CONFIG.replace(old, new)))

    def test_a_tag_git_can_t_take(self):
        for tag in (
            "v{version}/",
            "release//v{version}",
            "release/.v{version}",
            "v{version}.lock",
            "v{version}.",
        ):
            with self.subTest(tag):
                self.assertIn(
                    "release.tag",
                    self.failure(
                        CONFIG.replace("[release]", f'[release]\ntag = "{tag}"')
                    ),
                )
        self.assertEqual(config(CONFIG.replace("[release]", '[release]\ntag = "release/v{version}"')).tag_for("1.0.0"), "release/v1.0.0")  # fmt: skip

    def test_skips_and_folders_that_name_nothing(self):
        for old, new, message in (
            ('{ expansion = "Royalty" }', '{ expansion = "Royalt" }', "is 'Royalt', which no configuration in tests.configs loads: Biotech, Royalty"),
            ('{ mods = ["void.charactereditor"] }', "{ mods = [] }", "must list at least one"),
            ('code = ["Source"]', "code = []", "translations.code must list at least one"),
            ('scenarios = ["main", "load"]', 'scenarios = ["main", "load"]\nrunner_mods = "owtest.harness"', "tests.runner_mods"),
        ):  # fmt: skip
            with self.subTest(new):
                self.assertIn(message, self.failure(CONFIG.replace(old, new)))
        settings = config(CONFIG.replace('scenarios = ["main", "load"]', 'scenarios = ["main", "load"]\nrunner_mods = ["OWTest.Harness"]'))  # fmt: skip
        assert settings.tests is not None
        self.assertEqual(settings.tests.runner_mods, ("owtest.harness",))

    def test_a_skip_for_a_mod_no_launch_loads(self):
        skips = '{ mods = ["void.CharacterEditor", "void.charactereditr"] }'
        settings = config(CONFIG.replace('{ mods = ["void.charactereditor"] }', skips))
        (problem,) = release.skip_problems(settings)
        self.assertIn(
            "tests.skips.'the Character Editor checks' in release.toml names void.charactereditr, which no launch loads",
            problem,
        )
        self.assertEqual(release.skip_problems(config(MINIMAL)), [])

    def test_skips_for_any_mod_a_launch_can_load(self):
        for package_id in (
            "Void.CharacterEditor",  # a group's
            "OWTest.Harness",  # the runner's
            "Base.Mod",  # tests.base_mods
            "Brrainz.Harmony",  # a dependency
            "Old.Library",  # a dependency in one version
            "Someone.Example",  # the mod, which tests.without_mod leaves out
            "Ludeon.RimWorld.Royalty",
        ):
            with self.subTest(package_id=package_id):
                text = (
                    CONFIG.replace('["void.charactereditor"]', f'["{package_id}"]')
                    .replace(
                        "[tests.configs]",
                        'runner_mods = ["owtest.harness"]\nbase_mods = [{ workshop_id = "1", package_id = "base.mod",'
                        ' name = "Base" }]\n[tests.configs]',
                    )
                    .replace("[release]", '[mod.declarations."1.7"]\nmodDependencies = ["new.library or old.library"]\n\n[release]')
                )  # fmt: skip
                settings = config(text)
                assert settings.tests is not None
                self.assertEqual(
                    settings.tests.mod_skips["the Character Editor checks"],
                    (package_id.lower(),),
                )
                self.assertEqual(release.skip_problems(settings), [])

    def test_declarations_by_version(self):
        c = config(
            CONFIG.replace('supportedVersions = ["1.7"]', 'supportedVersions = ["1.6", "1.7"]')
            .replace("[release]", '[mod.declarations."1.6"]\nloadAfter = []\n\n[release]')
        )  # fmt: skip
        self.assertEqual(c.reviewed("1.6", "loadAfter"), [])
        self.assertEqual(c.reviewed("1.7", "loadAfter"), ["brrainz.harmony"])
        self.assertEqual(c.reviewed("1.6", "modDependencies"), ["brrainz.harmony"])
        self.assertIn(
            "is for a version mod.declarations.supportedVersions doesn't list",
            self.failure(CONFIG.replace("[release]", '[mod.declarations."1.5"]\nloadAfter = []\n\n[release]')),
        )  # fmt: skip
        self.assertIn(
            "mod.declarations.'1.7'.forceLoadAfter isn't a setting",
            self.failure(CONFIG.replace("[release]", '[mod.declarations."1.7"]\nforceLoadAfter = []\n\n[release]')),
        )  # fmt: skip
        self.assertIn(
            "mod.declarations.loadAfterByVersion isn't a declaration release.py knows",
            self.failure(CONFIG.replace('loadAfter = ["brrainz.harmony"]', 'loadAfterByVersion = ["v1.7: x.y"]')),
        )  # fmt: skip


class Example(unittest.TestCase):
    """The example of the settings in RELEASE.md, which a mod's own settings start from."""

    def test_the_example_is_settings_that_agree(self):
        text = (HERE / "RELEASE.md").read_text()
        start = text.index("```toml\n", text.index("## The settings")) + len(
            "```toml\n"
        )
        example = release.load_config(text[start : text.index("```", start)])
        files = set(example.files)
        self.assertIn("About/About.xml", files)
        if example.manifest_identifier is not None:
            self.assertIn("About/Manifest.xml", files)
        assert example.build is not None
        self.assertIn(example.build.dll, files)
        for version in example.declarations["supportedVersions"]:
            self.assertTrue(
                any(f.startswith(f"{version}/Assemblies/") for f in files), version
            )
        for copy in example.copies:
            self.assertIn(copy, files)


class Metadata(unittest.TestCase):
    """What release.toml requires; xmlcheck.py's tests have the rest."""

    def problems(self, files, evaluated="0.1.0", settings=None, **more):
        """The problems, with MSBuild evaluating the version as given, and any other property as more gives it."""
        if isinstance(evaluated, str) and not evaluated.startswith("("):
            evaluated = evaluated_properties(evaluated, **more)
        return release.metadata_problems(settings or config(), files, evaluated)

    def assemblies(self, files):
        """The problems with where the DLL is, leaving out the supported versions' not being reviewed."""
        return [p for p in self.problems(files)[1] if "Assemblies" in p]

    def test_the_metadata_passes(self):
        self.assertEqual(self.problems(mod()), ("0.1.0", []))

    def test_the_evaluated_version_counts(self):
        _, problems = self.problems(mod(), evaluated="0.1.0-beta")
        self.assertEqual(
            problems,
            [
                "Source/Example/Example.csproj: MSBuild evaluates the Release build's version as 0.1.0-beta, not 0.1.0"
            ],
        )

    def test_a_version_not_three_numbers(self):
        _, problems = self.problems(mod(version="0.1"), evaluated="0.1")
        self.assertEqual(
            problems,
            ["About/About.xml: the modVersion, '0.1', isn't three numbers, as 1.2.3"],
        )

    def test_a_package_id_with_spaces_around_it(self):
        _, problems = self.problems(mod(about=ABOUT.replace(">someone.Example<", "> someone.Example <")))  # fmt: skip
        self.assertIn("About/About.xml: the packageId isn't someone.Example", problems)

    def test_another_mod_s_identity(self):
        files = mod(
            about=ABOUT.replace("someone.Example", "other.Example"),
            manifest=MANIFEST.replace(">Example<", ">Other<"),
        )
        _, problems = self.problems(files)
        self.assertEqual(
            problems,
            [
                "About/About.xml: the packageId isn't someone.Example",
                "About/Manifest.xml: the identifier isn't Example",
            ],
        )

    def test_a_changed_declaration_needs_review(self):
        about = ABOUT.replace(
            "<loadAfter><li>brrainz.harmony</li></loadAfter>",
            "<loadAfter><li>brrainz.harmony</li><li>some.mod</li></loadAfter>",
        )
        _, problems = self.problems(mod(about=about))
        self.assertEqual(
            problems,
            [
                (
                    "About/About.xml: for 1.7, the game reads ['brrainz.harmony', 'some.mod'] from <loadAfter>, where"
                    " ['brrainz.harmony'] was reviewed for <loadAfter>; if the change is meant, review it and update"
                    " mod.declarations in release.toml"
                )
            ],
        )

    def test_a_declaration_not_listed_must_be_absent(self):
        about = ABOUT.replace(
            "<description>", "<loadBefore><li>other.mod</li></loadBefore><description>"
        )
        _, problems = self.problems(mod(about=about))
        self.assertIn(
            "for 1.7, the game reads ['other.mod'] from <loadBefore>, where [] was reviewed",
            problems[0],
        )
        about = ABOUT.replace(
            "<description>",
            "<forceLoadAfter><li>other.mod</li></forceLoadAfter><description>",
        )
        _, problems = self.problems(mod(about=about))
        self.assertIn(
            "<forceLoadAfter> declares ['other.mod'], where [] was reviewed",
            problems[0],
        )

    def test_a_dropped_incompatibility_needs_review(self):
        about = ABOUT.replace(
            "\t<incompatibleWith><li>someone.Rival</li></incompatibleWith>\n", ""
        )
        _, problems = self.problems(mod(about=about))
        self.assertIn("the game reads [] from <incompatibleWith>", problems[0])

    def test_an_empty_override_for_a_version_drops_a_dependency(self):
        for tag in ("modDependencies", "incompatibleWith"):
            about = ABOUT.replace(
                "<description>",
                f"<{tag}ByVersion><v1.7 /></{tag}ByVersion><description>",
            )
            _, problems = self.problems(mod(about=about))
            self.assertEqual(len(problems), 1, tag)
            self.assertIn(
                f"for 1.7, the game reads [] from <{tag}ByVersion><v1.7>", problems[0]
            )

    def test_a_declaration_that_depends_on_other_mods(self):
        # The review's cases: Harmony needed only with Odyssey, and the rival incompatible only with Odyssey. The
        # lists' text is what was reviewed, but the game reads it only while Odyssey is active.
        odyssey = '<li MayRequire="Ludeon.RimWorld.Odyssey">'
        cases = {
            "<modDependencies><li>": f"<modDependencies>{odyssey}",
            "<incompatibleWith><li>": f"<incompatibleWith>{odyssey.replace('MayRequire', 'MayRequireAnyOf')}",
            "<modDependencies>": '<modDependencies IsNull="true">',
            "<description>": '<loadAfterByVersion IsNull="true"><v1.7 /></loadAfterByVersion><description>',
            "<packageId>brrainz.harmony</packageId>": '<packageId MayRequire="x.y">brrainz.harmony</packageId>',
        }
        expected = [
            (
                "the <li> 'brrainz.harmony' in <modDependencies> has MayRequire=\"Ludeon.RimWorld.Odyssey\": the game"
                " reads the entry only while those mods are active"
            ),
            (
                "the <li> 'someone.Rival' in <incompatibleWith> has MayRequireAnyOf=\"Ludeon.RimWorld.Odyssey\": the"
                " game reads the entry only while one of those mods is active"
            ),
            '<modDependencies> has IsNull="true": the game then reads no list at all',
            (
                '<loadAfterByVersion> has IsNull="true": the game then ignores the element, and reads the plain'
                " lists for every version"
            ),
            (
                "<packageId> in the <li> 'brrainz.harmony' in <modDependencies> has MayRequire=\"x.y\": the game"
                " ignores it there, though it reads as a condition"
            ),
        ]
        for (old, new), message in zip(cases.items(), expected, strict=True):
            with self.subTest(new):
                _, problems = self.problems(mod(about=ABOUT.replace(old, new, 1)))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(
                    problems[0].startswith("About/About.xml: " + message), problems[0]
                )
                self.assertIn(
                    "so mod.declarations can't review what the game reads", problems[0]
                )
        # IsNull on a version's entry is read: the game keeps the plain list.
        about = ABOUT.replace("<description>", '<loadAfterByVersion><v1.7 IsNull="true" /></loadAfterByVersion><description>')  # fmt: skip
        self.assertEqual(self.problems(mod(about=about)), ("0.1.0", []))

    def test_an_override_for_a_version_as_the_game_reads_it(self):
        override = (
            "<modDependenciesByVersion>\n\t\t<v1.7>\n\t\t\t<li>\n\t\t\t\t<packageId>brrainz.harmony</packageId>\n"
            "\t\t\t\t<displayName>Harmony</displayName>\n\t\t\t</li>\n\t\t</v1.7>\n\t</modDependenciesByVersion>\n\t"
        )
        about = ABOUT.replace("<description>", override + "<description>")
        self.assertEqual(self.problems(mod(about=about)), ("0.1.0", []))
        # Another version's override, which the game doesn't read in 1.7, and one marked IsNull, which keeps the
        # plain list.
        about = ABOUT.replace(
            "<description>",
            '<loadAfterByVersion><v1.6 /><v1.7 IsNull="true" /></loadAfterByVersion><description>',
        )
        self.assertEqual(self.problems(mod(about=about)), ("0.1.0", []))
        # The first of two for one version, as the game takes it.
        about = ABOUT.replace(
            "<description>",
            "<loadAfterByVersion><v1.7><li>brrainz.harmony</li></v1.7><V1.7 /></loadAfterByVersion><description>",
        )
        self.assertEqual(self.problems(mod(about=about)), ("0.1.0", []))

    def test_a_version_reviewed_on_its_own(self):
        about = ABOUT.replace(
            "<li>1.7</li></supportedVersions>",
            "<li>1.6</li><li>1.7</li></supportedVersions>",
        ).replace(
            "<description>",
            "<loadAfterByVersion><v1.6><li>other.mod</li></v1.6></loadAfterByVersion><description>",
        )
        settings = config(
            CONFIG.replace('supportedVersions = ["1.7"]', 'supportedVersions = ["1.6", "1.7"]')
            .replace("[release]", '[mod.declarations."1.6"]\nloadAfter = ["other.mod"]\n\n[release]')
            .replace('"1.7/Assemblies/Example.dll",', '"1.6/Assemblies/Example.dll", "1.7/Assemblies/Example.dll",')
        )  # fmt: skip
        files = mod(about=about)
        files["1.6/Assemblies/Example.dll"] = ("100644", b"MZ dll")
        self.assertEqual(self.problems(files, settings=settings), ("0.1.0", []))
        _, problems = self.problems(files)
        self.assertIn("supportedVersions> declares ['1.6', '1.7']", problems[0])
        self.assertIn(
            "for 1.6, the game reads ['other.mod'] from <loadAfterByVersion><v1.6>, where ['brrainz.harmony'] was"
            " reviewed",
            problems[1],
        )

    def test_a_supported_version_without_its_folder(self):
        about = ABOUT.replace(
            "<li>1.7</li></supportedVersions>",
            "<li>1.7</li><li>1.8</li></supportedVersions>",
        )
        # Without LoadFolders.xml the game loads 1.7/ for 1.8, the newest folder before it.
        self.assertEqual(self.assemblies(mod(about=about)), [])
        files = mod(
            about=about.replace("<li>1.7</li><li>1.8</li>", "<li>1.6</li><li>1.7</li>")
        )
        files["1.6/Defs/A.xml"] = ("100644", b"<Defs/>")
        self.assertEqual(
            self.assemblies(files),
            ["About/About.xml supports 1.6, but no folder the game loads for it, of 1.6, (the top), has a DLL in Assemblies"],
        )  # fmt: skip

    def test_a_version_that_would_differ_in_the_dll(self):
        # As MSBuild evaluates them, so a Directory.Build.props counts too.
        _, problems = self.problems(
            mod(), AssemblyVersion="1.0.0", GenerateAssemblyFileVersionAttribute="False"
        )
        self.assertEqual(
            problems,
            [
                (
                    "Source/Example/Example.csproj: MSBuild evaluates AssemblyVersion as 1.0.0, which would give the DLL"
                    " another version than <Version>; set none"
                ),
                (
                    "Source/Example/Example.csproj: MSBuild evaluates GenerateAssemblyFileVersionAttribute as false, so"
                    " the DLL's version wouldn't come from <Version>"
                ),
            ],
        )

    def test_a_version_msbuild_can_t_give(self):
        _, problems = self.problems(mod(), evaluated="(MSBuild failed, with 1: error)")
        self.assertEqual(
            problems,
            [
                (
                    "Source/Example/Example.csproj: MSBuild evaluates the Release build's version as (MSBuild failed, with"
                    " 1: error), not 0.1.0"
                )
            ],
        )

    def test_a_dll_in_a_folder_the_game_loads(self):
        about = ABOUT.replace(
            "<li>1.7</li></supportedVersions>",
            "<li>1.6</li><li>1.7</li></supportedVersions>",
        )
        files = mod(about=about)
        files["LoadFolders.xml"] = ("100644", b"<loadFolders><v1.6><li>/</li><li>Common</li></v1.6><v1.7><li>1.7</li></v1.7></loadFolders>")  # fmt: skip
        # 1.6 loads the mod's own folder and Common, neither with a DLL.
        self.assertEqual(
            self.assemblies(files),
            [
                (
                    "About/About.xml supports 1.6, but no folder the game loads for it, of Common, (the top), has a DLL"
                    " in Assemblies"
                )
            ],
        )
        files["Common/Assemblies/Example.dll"] = ("100644", b"MZ")
        self.assertEqual(self.assemblies(files), [])
        # A folder loaded only with another mod doesn't count.
        files["LoadFolders.xml"] = ("100644", b'<loadFolders><v1.6><li>/</li><li IfModActive="other.mod">Common</li></v1.6><v1.7><li>1.7</li></v1.7></loadFolders>')  # fmt: skip
        self.assertEqual(len(self.assemblies(files)), 1)

    def test_a_dependency_s_alternatives(self):
        about = ABOUT.replace(
            "<displayName>Harmony</displayName>",
            "<alternativePackageIds><li>other.Harmony</li></alternativePackageIds><displayName>Harmony</displayName>",
        )
        _, problems = self.problems(mod(about=about))
        self.assertEqual(len(problems), 1)
        self.assertIn("brrainz.harmony or other.Harmony", problems[0])
        settings = config(CONFIG.replace('modDependencies = ["brrainz.harmony"]', 'modDependencies = ["brrainz.harmony or other.Harmony"]'))  # fmt: skip
        self.assertEqual(
            self.problems(mod(about=about), settings=settings), ("0.1.0", [])
        )

    def test_a_mod_without_code(self):
        settings = config(MINIMAL)
        files = {"About/About.xml": ("100644", ABOUT.format(version="1.0.0").encode())}
        version, problems = release.metadata_problems(settings, files, None)
        self.assertEqual(version, "1.0.0")
        self.assertNotIn("Assemblies", " ".join(problems))
        self.assertNotIn("MSBuild", " ".join(problems))


class Changelog(unittest.TestCase):
    def test_a_good_changelog(self):
        text = "# Changelog\n\nIntro.\n\n## 0.2.0\n\n- New.\n\n### Details\n\n## 0.1.0\n\n- First.\n"
        self.assertEqual(release.changelog_problems(text, "0.2.0"), [])

    def test_a_heading_twice(self):
        problems = release.changelog_problems(
            "## 0.2.0\n\n- New.\n\n## 0.2.0\n\n- Again.\n", "0.2.0"
        )
        self.assertTrue(
            any("version 0.2.0 has a second section" in p for p in problems), problems
        )

    def test_an_unreleased_section_alone(self):
        problems = release.changelog_problems("## Unreleased\n\n- New.\n", "0.1.0")
        self.assertTrue(
            any("'Unreleased' isn't a version" in p for p in problems), problems
        )
        self.assertTrue(
            any("first section is 'Unreleased'" in p for p in problems), problems
        )

    def test_another_version_first(self):
        problems = release.changelog_problems(
            "## 0.1.0\n\n- First.\n", "0.1.1", "changelog.md"
        )
        self.assertEqual(
            problems,
            ["changelog.md's first section is '0.1.0', not this version, 0.1.1"],
        )

    def test_development_before_the_first_release(self):
        for heading in ("Unreleased", "0.1.0"):
            with self.subTest(heading=heading):
                self.assertEqual(
                    release.changelog_problems(
                        f"## {heading}\nFirst.\n", "0.1.0", development=True
                    ),
                    [],
                )

    def test_development_keeps_the_numbered_history(self):
        draft = "## Unreleased\nFix.\n"
        current = "## 1.0.0\nFirst.\n"
        for text, reason in (
            ("", "no section"),
            (draft, "no section for version 1.0.0"),
            ("## Unreleased\n\n" + current, "Unreleased section is empty"),
            (draft + draft + current, "'Unreleased' isn't a version"),
            (current + draft, "'Unreleased' isn't a version"),
            (draft + "## 1.0.0\n", "section for 1.0.0 is empty"),
            (draft + "## 1.0.1\nFix.\n", "not this version"),
            (draft + current + current, "second section"),
            (draft + current + "## 2.0.0\nLater.\n", "comes after"),
        ):
            with self.subTest(text=text):
                problems = release.changelog_problems(
                    text, "1.0.0", development=True, tagged=True
                )
                self.assertIn(reason, " ".join(problems))

    def test_an_empty_section(self):
        problems = release.changelog_problems(
            "## 0.2.0\n\n## 0.1.0\n\n- First.\n", "0.2.0"
        )
        self.assertEqual(problems, ["CHANGELOG.md's section for 0.2.0 is empty"])

    def test_versions_out_of_order(self):
        problems = release.changelog_problems(
            "## 0.1.0\n\n- A.\n\n## 0.2.0\n\n- B.\n", "0.1.0"
        )
        self.assertTrue(any("0.2.0 comes after 0.1.0" in p for p in problems), problems)

    def test_a_heading_in_a_code_block_is_text(self):
        text = "## 0.1.0\n\n```text\n## not a heading\n```\n"
        self.assertEqual(release.changelog_problems(text, "0.1.0"), [])


class Tags(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.first = repository(self.repo, {"a.txt": b"a"})
        (self.repo / "a.txt").write_bytes(b"b")
        git(self.repo, "commit", "--quiet", "-am", "second")
        self.second = git(self.repo, "rev-parse", "HEAD")

    def tearDown(self):
        self.temp.cleanup()

    def test_an_intended_tag_may_not_exist_yet(self):
        self.assertEqual(
            release.tag_problems(self.repo, "v0.1.0", self.second, False, False), []
        )

    def test_verify_needs_the_tag(self):
        self.assertEqual(
            release.tag_problems(self.repo, "v0.1.0", self.second, False, True),
            ["there is no tag v0.1.0"],
        )

    def test_an_annotated_tag_on_the_commit(self):
        git(self.repo, "tag", "-a", "-m", "release", "v0.1.0", self.second)
        self.assertEqual(
            release.tag_problems(self.repo, "v0.1.0", self.second, False, True), []
        )

    def test_a_lightweight_tag(self):
        git(self.repo, "tag", "v0.1.0", self.second)
        problems = release.tag_problems(self.repo, "v0.1.0", self.second, False, True)
        self.assertEqual(len(problems), 1)
        self.assertIn("the tag v0.1.0 is a lightweight one", problems[0])

    def test_a_tag_on_another_commit(self):
        git(self.repo, "tag", "-a", "-m", "release", "v0.1.0", self.first)
        problems = release.tag_problems(self.repo, "v0.1.0", self.second, False, False)
        self.assertEqual(
            problems, [f"the tag v0.1.0 points to {self.first}, not to {self.second}"]
        )

    def test_development_still_requires_an_annotated_tag(self):
        git(self.repo, "tag", "v0.1.0", self.first)
        problems = release.tag_problems(
            self.repo, "v0.1.0", self.second, False, False, development=True
        )
        self.assertIn("lightweight", " ".join(problems))

    def test_development_rejects_a_tag_from_a_later_commit(self):
        git(self.repo, "tag", "-a", "-m", "release", "v0.1.0", self.second)
        git(self.repo, "checkout", "--detach", self.first)
        for snapshot in (False, True):
            problems = release.tag_problems(
                self.repo, "v0.1.0", self.first, snapshot, False, development=True
            )
            self.assertIn("outside the history", " ".join(problems))

    def test_a_tag_and_a_snapshot(self):
        git(self.repo, "tag", "-a", "-m", "release", "v0.1.0", self.second)
        problems = release.tag_problems(self.repo, "v0.1.0", "snapshot", True, False)
        self.assertIn("a snapshot of the working tree isn't that commit", problems[0])


class Files(unittest.TestCase):
    def problems(self, files, license_text=b"MIT License\n"):
        return release.file_problems(config(), files, {"LICENSE": license_text})

    def test_the_approved_files_pass(self):
        self.assertEqual(self.problems(mod()), [])

    def test_a_control_character_in_a_committed_filename(self):
        files = mod()
        files["About/bad\tname"] = ("100644", b"extra")
        self.assertIn(
            "Example/About/bad\tname: a control character in the path",
            self.problems(files),
        )

    def test_names_windows_can_t_have(self):
        for path, name in (
            ("Textures/What?.png", "What?.png"),
            ("Defs/Aux.xml", "Aux.xml"),
            ("Defs/con/Things.xml", "con"),
            ("Defs/LPT1", "LPT1"),
            ("Defs./Things.xml", "Defs."),
            ("Defs/Things.xml ", "Things.xml "),
            ('Defs/"A" <B>|*.xml', '"A" <B>|*.xml'),
        ):
            with self.subTest(path=path):
                files = mod()
                files[path] = ("100644", b"extra")
                self.assertIn(
                    f"Example/{path}: Windows can't have a file or folder named {name!r}",
                    self.problems(files),
                )
        for path in ("Defs/Auxiliary.xml", "Defs/Console.con.xml", "Défs/日本 (1) & [2].xml", ".hidden/COM.xml"):  # fmt: skip
            with self.subTest(path=path):
                self.assertIsNone(release.path_problem(path))

    def test_translation_sources_exclude_links_outside_the_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp).resolve()
            root = parent / "repo"
            code = root / "Source"
            code.mkdir(parents=True)
            (parent / "outside.cs").write_text("unrelated")
            (code / "escaped.cs").symlink_to(parent / "outside.cs")
            local = code / "local.cs"
            local.write_text("own source")
            problems = []
            self.assertEqual(
                release.code_sources(config(), root, problems),
                {str(local): "own source"},
            )
            self.assertEqual(problems, [])

    def test_an_extra_assembly(self):
        files = mod()
        files["1.7/Assemblies/0Harmony.dll"] = ("100644", b"MZ")
        problems = self.problems(files)
        self.assertEqual(len(problems), 1)
        self.assertIn(
            "Example/1.7/Assemblies/0Harmony.dll isn't an approved file", problems[0]
        )

    def test_a_missing_file(self):
        files = mod()
        del files["About/Preview.png"]
        self.assertEqual(
            self.problems(files),
            ["Example/About/Preview.png is approved but not committed"],
        )

    def test_a_link(self):
        files = mod()
        files["About/Preview.png"] = ("120000", b"../elsewhere.png")
        self.assertEqual(
            self.problems(files),
            [
                "Example/About/Preview.png is committed with mode 120000, not as a plain file (100644)"
            ],
        )

    def test_a_name_in_another_case(self):
        files = mod()
        files["About/publishedfileid.txt"] = ("100644", b"3100000000")
        files["About/preview.png"] = ("100644", PNG)
        problems = self.problems(files)
        self.assertIn(
            "Example/About/publishedfileid.txt must be named About/PublishedFileId.txt: on macOS the game reads it as"
            " that, and release.py doesn't",
            problems,
        )
        self.assertIn("Example/About/Preview.png and Example/About/preview.png are the same file on macOS and Windows", problems)  # fmt: skip

    def test_a_copy_not_the_same_as_its_original(self):
        self.assertEqual(
            self.problems(mod(), b"Other\n"),
            ["Example/LICENSE.txt isn't the same as LICENSE"],
        )
        self.assertEqual(
            self.problems(mod(), None),
            ["Example/LICENSE.txt isn't the same as LICENSE"],
        )

    def test_the_workshop_item_a_release_updates(self):
        updating = config(CONFIG.replace("[mod.copies]", 'workshop_id = "3100000000"\n[mod.copies]'))  # fmt: skip
        files = mod()
        files[release.WORKSHOP_ID] = ("100644", b"3100000000\n")
        self.assertEqual(release.file_problems(updating, files, {"LICENSE": b"MIT License\n"}), [])  # fmt: skip
        self.assertNotIn(release.WORKSHOP_ID, release.package_files(files))
        files[release.WORKSHOP_ID] = ("100644", b"3100000001\n")
        self.assertEqual(
            release.file_problems(updating, files, {"LICENSE": b"MIT License\n"}),
            ["Example/About/PublishedFileId.txt names Workshop item 3100000001, not 3100000000, the one release.toml gives"],
        )  # fmt: skip
        del files[release.WORKSHOP_ID]
        self.assertIn("without it the game would make a new item", release.file_problems(updating, files, {"LICENSE": b"MIT License\n"})[0])  # fmt: skip

    def test_a_first_publication_has_no_workshop_item(self):
        files = mod()
        self.assertEqual(self.problems(files), [])
        files[release.WORKSHOP_ID] = ("100644", b"3100000000\n")
        self.assertIn("gives no mod.workshop_id, as for a first publication", self.problems(files)[0])  # fmt: skip
        files[release.WORKSHOP_ID] = ("100644", b"0\n")
        largest = "Example/About/PublishedFileId.txt doesn't hold a Steam Workshop item's ID, a number from 1 to 18446744073709551615"  # fmt: skip
        self.assertEqual(self.problems(files), [largest])
        # The review's case, one past the largest the game reads, which would make it publish a new item.
        files[release.WORKSHOP_ID] = ("100644", b"18446744073709551616\n")
        self.assertEqual(self.problems(files), [largest])
        files[release.WORKSHOP_ID] = ("100644", b"9" * 5000)
        self.assertEqual(self.problems(files), [largest])
        # The largest, between the spaces, line breaks and byte-order mark the game reads past.
        updating = config(CONFIG.replace("[mod.copies]", 'workshop_id = "18446744073709551615"\n[mod.copies]'))  # fmt: skip
        files[release.WORKSHOP_ID] = (
            "100644",
            b"\xef\xbb\xbf 18446744073709551615\r\n",
        )
        self.assertEqual(release.file_problems(updating, files, {"LICENSE": b"MIT License\n"}), [])  # fmt: skip


class Languages(unittest.TestCase):
    def test_shared_prefix_for_keys_and_save_data(self):
        code = {
            "settings.cs": """
            /// <see cref="Example.Type"/>
            // "Example.Comment"
            /* "Example.Other" */
            var url = "https://example.org"; Show("Example.Label", "Example.Tip");
            Scribe_Values.Look(ref option, "Example.Save", false);
            Scribe_Values.Look(
                ref settings.value, "Example.OtherSave");
            var s = @"Example.Verbatim";
            "Example.Save".Translate();
            string[] expected = { "Example.Dynamic" };
        """
        }
        self.assertEqual(
            release.language_problems(config(), mod(), code),
            [
                f"Example.{name}, which the code names, has no English text"
                for name in ("Dynamic", "Label", "Save", "Tip", "Verbatim")
            ],
        )

    def test_translation_settings(self):
        def with_options(options):
            return config(CONFIG.replace("[tests]", options + "\n[tests]"))

        parsed = with_options(
            'test_languages = "Tests/Languages"\n[translations.def_fields]\n"Demo.Event" = ["label"]'
        )
        self.assertEqual(parsed.translations.def_fields, {"Demo.Event": ("label",)})
        self.assertEqual(parsed.translations.test_languages, "Tests/Languages")
        self.assertEqual(parsed.translations.gender_arguments, ())
        self.assertEqual(
            with_options(
                'gender_arguments = ["LOVER_sex"]'
            ).translations.gender_arguments,
            ("LOVER_sex",),
        )
        for setting in (
            'gender_arguments = "LOVER_sex"',
            "gender_arguments = [1]",
            'test_languages = "../outside"',
            'test_languages = "Example/Languages"',
            "def_fields = { JobDef = [] }",
            'def_fields = "label"',
        ):
            with (
                self.subTest(setting=setting),
                self.assertRaisesRegex(release.Failure, "translations"),
            ):
                with_options(setting)

    def test_every_key_the_code_names_is_in_english(self):
        code = {
            "a.cs": '"Example.Operation".Translate(); ("Example.Settings." + x).Translate();'
        }
        self.assertEqual(release.language_problems(config(), mod(), code), [])

    def test_a_key_the_code_names_without_english(self):
        problems = release.language_problems(
            config(), mod(), {"a.cs": '"Example.Missing".Translate()'}
        )
        self.assertEqual(
            problems, ["Example.Missing, which the code names, has no English text"]
        )

    def named(self, code):
        """The keys `language_problems` finds in C# code, none of them in English."""
        suffix = ", which the code names, has no English text"
        problems = release.language_problems(config(), mod(), {"a.cs": code})
        self.assertTrue(all(p.endswith(suffix) for p in problems), problems)
        return [p.removesuffix(suffix).removeprefix("Example.") for p in problems]

    def test_keys_in_interpolated_strings(self):
        for code, keys in (
            # The code in a hole counts, however it nests.
            ('$"{"Example.A".Translate()}: {n}"', ["A"]),
            ('$"{(on ? "Example.On" : "Example.Off").Translate()}"', ["Off", "On"]),
            ('$"- {x.Label}: {"Example.A".Translate(x)} "; F("Example.B");', ["A", "B"]),
            ('$"{F($"{"Example.A".Translate()}")}" + "Example.B"', ["A", "B"]),
            ('$"{new[] { "Example.A" }[0]}" + "Example.B"', ["A", "B"]),
            ('$@"C:\\{"Example.A".Translate()}""quoted"""; F("Example.B");', ["A", "B"]),
            ('@$"C:\\{"Example.A".Translate()}\\"; F("Example.B");', ["A", "B"]),
            ('$$"""{x} "{{"Example.A".Translate()}}" """; F("Example.B");', ["A", "B"]),
            # A format, doubled braces and an escaped quote are text.
            ('$"{n:0.00} {{"; F("Example.A"); G($"}} \\" {n,5:F1}", "Example.B");', ["A", "B"]),
            ('$"{(a ? b : c)} {d}"; F("Example.A");', ["A"]),
            ("$\"{(c == '}' ? 1 : 2)}\"; F(\"Example.A\");", ["A"]),
            # As before, one without holes is a key, and one built from parts isn't.
            ('$"Example.A"; $"Example.{x}"; $"Example.B{x}";', ["A"]),
            ('"""Example.A"""; F("Example.B");', ["A", "B"]),
            # What isn't finished ends the search, without an error.
            ('F("Example.A"); $"{G(', ["A"]),
            ('F("Example.A"); $"{n:0', ["A"]),
            ('F("Example.A"); $"""{G()} ', ["A"]),
        ):  # fmt: skip
            with self.subTest(code=code):
                self.assertEqual(self.named(code), keys)

    def test_an_apostrophe_outside_code_hides_no_key(self):
        for line in ("#region Pawn's", "  # endregion Pawn's", "#error Don't", "#warning Don't"):  # fmt: skip
            with self.subTest(line=line):
                code = f'{line}\nF("Example.A");\nchar c = \'c\';\nF("Example.B");\n'
                self.assertEqual(self.named(code), ["A", "B"])
        self.assertEqual(self.named("""F('"', "Example.A", '\\'', "Example.B")"""), ["A", "B"])  # fmt: skip

    def test_save_fields_of_any_form(self):
        for call in (
            'Scribe_Values.Look<int>(ref option, "Example.Save")',
            'Scribe_Collections.Look<string, List<int?>>(ref a.b, "Example.Save", LookMode.Value)',
            'Scribe_Values.Look(ref this.options[0].on, "Example.Save", true)',
            'Scribe_Values.Look(ref grid[i, F(j)], "Example.Save")',
        ):  # fmt: skip
            with self.subTest(call=call):
                self.assertEqual(self.named(call + '; F("Example.A");'), ["A"])

    def test_english_text_for_each_version(self):
        about = ABOUT.replace("<li>1.7</li>", "<li>1.6</li><li>1.7</li>")
        code = {"a.cs": 'F("Example.Operation");'}
        english = ("100644", ENGLISH.encode())
        other = (
            "100644",
            b"<LanguageData><Example.Other>x</Example.Other></LanguageData>",
        )
        path = "Languages/English/Keyed/Example.xml"
        always = "Example.Operation, which the code names, has no English text in the folders the game always loads for "  # fmt: skip

        def problems(places, dlls=("1.7",), settings=None):
            files = mod(about=about)
            del files[path]
            files |= {f"{v}/Assemblies/Example.dll": ("100644", b"MZ") for v in dlls}
            if settings:
                files["LoadFolders.xml"] = ("100644", settings.encode())
            return release.language_problems(config(), files | places, code)

        # An older version's own folder, with its own DLL, needs no text for new code.
        self.assertEqual(problems({f"1.7/{path}": english}, ("1.6", "1.7")), [])
        self.assertEqual(problems({f"1.6/{path}": english}, ("1.6", "1.7")), [always + "1.7"])  # fmt: skip
        self.assertEqual(problems({f"Common/{path}": english}), [])
        # The game reads one file at each path, the first folder's.
        self.assertEqual(problems({f"Common/{path}": english, f"1.7/{path}": other}), [always + "1.6, 1.7"])  # fmt: skip
        # A DLL that both versions load needs text in both, and a folder that needs another mod isn't enough.
        folders = (
            "<loadFolders><v1.6><li>1.7</li><li>Old</li></v1.6>"
            '<v1.7><li>1.7</li><li IfModActive="x.y">Extra</li></v1.7></loadFolders>'
        )
        self.assertEqual(problems({f"1.7/{path}": english}, settings=folders), [])
        self.assertEqual(problems({f"Old/{path}": english}, settings=folders), [always + "1.7"])  # fmt: skip
        self.assertEqual(problems({f"Extra/{path}": english}, settings=folders), [always + "1.6, 1.7"])  # fmt: skip

    def test_a_mod_without_the_setting(self):
        self.assertEqual(
            release.language_problems(
                config(MINIMAL), mod(), {"a.cs": '"Example.Missing"'}
            ),
            [],
        )


class Text(unittest.TestCase):
    """Text that isn't UTF-8, or that declares another encoding, as other authors' mods do."""

    def test_xml_is_read_as_the_game_reads_it(self):
        for name in ("utf-8", "gb2312", "ISO-8859-1", "no-such-encoding"):
            text = f'<?xml version="1.0" encoding="{name}"?>\n<a>Müller 鹿</a>'
            for data in (
                text.encode(),
                text.encode("utf-8-sig"),
                text.encode("utf-16"),
                text.encode("utf-32"),
            ):
                with self.subTest(name=name, start=data[:4]):
                    root = release.parse_xml(data)
                    self.assertEqual(root.text, "Müller 鹿")
        # The game replaces bytes that aren't UTF-8, and goes on.
        self.assertEqual(release.parse_xml(b"<a>M\xfcller</a>").text, "M\ufffdller")
        self.assertIsNone(release.parse_xml(b"<a>"))

    def test_settings_that_aren_t_utf8_are_named(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / release.SETTINGS
            path.parent.mkdir(parents=True)
            path.write_bytes(b"# M\xfcller\n" + MINIMAL.encode())
            with self.assertRaisesRegex(
                release.Failure, f"^{release.SETTINGS}: invalid UTF-8 at byte 3$"
            ):
                release.read_config(temp)


class Lint(unittest.TestCase):
    def test_lint_uses_the_shared_tools_in_the_release_checkout(self):
        problems = self.problems(
            ("{python}", "-I", "{common}/run.py", "vale", "missing.md")
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("missing.md: no such file", problems[0])

    def problems(self, *commands):
        lint = json.dumps(
            [list(c) for c in commands]
        )  # a JSON array of strings is TOML too
        settings = release.load_config(f"{MINIMAL}[release]\nlint = {lint}\n")
        with tempfile.TemporaryDirectory() as temp:
            return release.lint_problems(settings, temp)

    def test_a_clean_run(self):
        self.assertEqual(
            self.problems(("{python}", "-c", "print('Success: no issues')")), []
        )

    def test_a_failure_an_alert_and_a_missing_linter(self):
        problems = self.problems(
            ("{python}", "-c", "raise SystemExit(1)"),
            ("{python}", "-c", "print('a.md:3:7: warning: wordy')"),
            ("no-such-linter-here",),
        )
        self.assertEqual(len(problems), 3)
        self.assertIn("a.md:3:7: warning: wordy", problems[1])
        self.assertEqual(
            problems[2],
            "no-such-linter-here isn't installed, which release.toml lints with",
        )

    def test_output_that_isn_t_utf8(self):
        code = "import sys; sys.stdout.buffer.write(b'a.md:3:7: M\\xfcller\\n')"
        problems = self.problems(("{python}", "-c", code))
        self.assertEqual(len(problems), 1)
        self.assertIn("a.md:3:7: M\ufffdller", problems[0])

    def test_a_linter_that_can_t_be_run(self):
        with tempfile.TemporaryDirectory() as folder:
            problems = self.problems((folder,))
        self.assertEqual(len(problems), 1)
        self.assertIn(
            "which release.toml lints with, can't be run: Permission denied",
            problems[0],
        )


class Build(unittest.TestCase):
    """The build is stood in for by a command that writes the DLL, or doesn't."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name) / "source"
        self.dir.mkdir()
        files = {f"Example/{path}": content for path, (_, content) in mod().items()}
        self.source = release.Source(self.dir, repository(self.dir, files), False)
        self.dll = self.dir / "Example/1.7/Assemblies/Example.dll"
        self.log = Path(self.temp.name) / "build.txt"

    def tearDown(self):
        self.temp.cleanup()

    def build(self, content):
        write = (
            f"import pathlib; pathlib.Path({str(self.dll)!r}).write_bytes({content!r})"
        )
        return release.build_problems(
            config(), self.source, [sys.executable, "-c", write], self.log
        )

    def test_the_command_is_filled_in(self):
        self.assertEqual(
            release.build_command(config(), "/R", "/H"),
            [
                "dotnet",
                "build",
                "-p:Managed=/R/RimWorld.app/Contents/MacOS/",
                "-p:Harmony=/H",
                "/R",
            ],
        )

    def test_the_same_dll(self):
        self.assertEqual(self.build(b"MZ dll"), [])

    def test_a_build_that_writes_nothing(self):
        self.assertEqual(
            release.build_problems(config(), self.source, ["true"], self.log),
            ["the build wrote no DLL"],
        )

    def test_a_committed_dll_not_built_from_the_source(self):
        problems = self.build(b"MZ newer dll")
        self.assertEqual(len(problems), 1)
        self.assertIn(
            f"built {release.sha256(b'MZ newer dll')}, committed {release.sha256(b'MZ dll')}",
            problems[0],
        )

    def test_a_failed_build(self):
        problems = release.build_problems(config(), self.source, ["false"], self.log)
        self.assertTrue(problems[0].startswith("the build failed"), problems)

    def test_a_build_that_changes_other_files(self):
        command = [
            sys.executable,
            "-c",
            f"import pathlib; d = pathlib.Path({str(self.dll)!r}); d.write_bytes(b'MZ dll'); (d.parent / 'extra.dll').write_bytes(b'x')",
        ]
        problems = release.build_problems(config(), self.source, command, self.log)
        self.assertEqual(len(problems), 1)
        self.assertIn("the build changed the checkout", problems[0])
        self.assertIn("extra.dll", problems[0])


class MSBuildVersion(unittest.TestCase):
    """The version MSBuild evaluates, from a stand-in for `dotnet`, a shell script, on the PATH."""

    def version(self, script):
        with tempfile.TemporaryDirectory() as temp:
            dotnet = Path(temp) / "dotnet"
            dotnet.write_text("#!/bin/sh\n" + script)
            dotnet.chmod(0o755)
            path = os.environ["PATH"]
            os.environ["PATH"] = temp + os.pathsep + path
            try:
                with contextlib.redirect_stdout(io.StringIO()) as printed:
                    return release.evaluated_version(
                        "x.csproj", temp
                    ), printed.getvalue()
            finally:
                os.environ["PATH"] = path

    # What MSBuild prints for several properties, each given as -getProperty:Name.
    PRINT = (
        'printf \'{"Properties": {\'; first=1; for a in "$@"; do case $a in -getProperty:*) n=${a#-getProperty:};'
        ' [ $first = 1 ] || printf ", "; first=0; v=""; [ "$n" = Version ] && v=${VERSION:-0.1.0};'
        ' printf \'"%s": "%s"\' "$n" "$v";; esac; done; printf \'}}\\n\'\n'
    )

    def test_the_properties(self):
        found, _ = self.version(self.PRINT)
        self.assertEqual(found, evaluated_properties())

    def test_a_warning_on_stderr_isn_t_the_version(self):
        found, printed = self.version(
            self.PRINT + "echo 'MSBUILD : warning : the build server fell back' >&2\n"
        )
        self.assertEqual(found, evaluated_properties())
        self.assertIn("MSBuild warned", printed)

    def test_without_the_build_server(self):
        found, _ = self.version("VERSION=$DOTNET_CLI_USE_MSBUILD_SERVER; " + self.PRINT)
        self.assertEqual(found["Version"], "0")

    def test_other_output_or_a_failure(self):
        self.assertIn("isn't the properties asked for", self.version("echo 0.1.0\n")[0])
        self.assertIn(
            "isn't the properties asked for",
            self.version("echo '{\"Properties\": {}}'\n")[0],
        )
        self.assertIn(
            "MSBuild failed, with 1",
            self.version("echo error MSB1009 >&2; exit 1\n")[0],
        )


class CheckSource(unittest.TestCase):
    """Every check that needs no game, on a whole repository of a mod without code."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.files = {
            "Example/About/About.xml": ABOUT.format(version="1.0.0").encode(),
            "CHANGELOG.md": b"# Changelog\n\n## 1.0.0\n\n- First.\n",
        }
        self.settings = config(MINIMAL + DECLARATIONS)

    def tearDown(self):
        self.temp.cleanup()

    def check(self, files):
        commit = repository(self.dir, files)
        return release.check_source(
            self.settings,
            release.Source(self.dir, commit, False),
            self.dir,
            need_tag=False,
        )

    def test_a_good_mod(self):
        self.assertEqual(self.check(self.files), ("1.0.0", []))

    def test_release_enforces_reviewed_metadata_and_preview_ratio_before_build(self):
        settings = MINIMAL.replace(
            '["About/About.xml"]', '["About/About.xml", "About/Preview.png"]'
        )
        self.settings = config(
            settings
            + DECLARATIONS
            + '\n[mod.metadata]\nname = "Different"\ngithub = "owner/project"\npreview_ratio = [16, 9]'
        )
        self.files["Example/About/Preview.png"] = PNG
        _, problems = self.check(self.files)
        for issue in (
            "<name>",
            "<url>",
            "Source: https://github.com/owner/project",
            "16:9",
        ):
            self.assertIn(issue, "\n".join(problems))

    def test_release_counts_crlf_for_workshop_descriptions(self):
        path = "Example/About/About.xml"
        self.files[path] = self.files[path].replace(
            b"An example.", b"x" * 7998 + b"\ny"
        )
        _, problems = self.check(self.files)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(f"XML: {path}:", problems[0])
        self.assertIn("<description> is 8,001 UTF-8 bytes", problems[0])

    def test_a_renamed_jpeg_fails_source_validation(self):
        self.settings = config(
            MINIMAL.replace(
                '["About/About.xml"]', '["About/About.xml", "About/Preview.png"]'
            )
            + DECLARATIONS
        )
        self.files["Example/About/Preview.png"] = b"\xff\xd8\xff\xe0"
        _, problems = self.check(self.files)
        self.assertEqual(
            problems, ["XML: Example/About/Preview.png:1: missing PNG signature"]
        )

    def test_source_checks_copies_against_the_original_in_the_checkout(self):
        self.settings = config(
            MINIMAL.replace('["About/About.xml"]', '["About/About.xml", "LICENSE.txt"]')
            + '\n[mod.copies]\n"LICENSE.txt" = "LICENSE"\n'
            + DECLARATIONS
        )
        self.files["Example/LICENSE.txt"] = self.files["LICENSE"] = b"Original"
        self.assertEqual(self.check(self.files), ("1.0.0", []))
        source = release.Source(self.dir, "HEAD", False)
        original = self.dir / "LICENSE"
        original.write_bytes(b"Changed")
        for missing in (False, True):
            with self.subTest(missing=missing):
                if missing:
                    original.unlink()
                self.assertEqual(
                    release.check_source(
                        self.settings, source, self.dir, need_tag=False
                    ),
                    ("1.0.0", ["Example/LICENSE.txt isn't the same as LICENSE"]),
                )

    def test_source_checks_require_the_declared_metadata(self):
        files = mod(version="1.0.0")
        for name in ("About/About.xml", "About/Manifest.xml"):
            with self.subTest(name=name):
                incomplete = files.copy()
                del incomplete[name]
                _, problems = release.metadata_problems(
                    config(), incomplete, evaluated_properties("1.0.0")
                )
                self.assertIn(f"Example has no {name}", "\n".join(problems))

    def test_checkout_pin_must_also_match_the_source_commit(self):
        commit = repository(self.dir, {release.LOCK: b"old"})
        (self.dir / release.LOCK).write_bytes(b"current")
        source = release.Source(self.dir, commit, False)
        with patch.object(release, "fingerprint", return_value="current"):
            self.assertIn(
                "differs from the shared tools", "\n".join(release.pin_problems(source))
            )

    def test_committed_metadata_missing_from_checkout_is_a_source_problem(self):
        commit = repository(self.dir, self.files)
        (self.dir / "Example/About/About.xml").unlink()
        _, problems = release.check_source(
            self.settings,
            release.Source(self.dir, commit, False),
            self.dir,
            need_tag=False,
        )
        self.assertIn("XML: Example has no About/About.xml", problems)

    def qualify_build(
        self, *, fail=False, omit=None, version="1.0.0", tests="", flags=(), name="repo"
    ):
        repo, out = self.dir / name, self.dir / f"{name}-candidate"
        repo.mkdir()
        dll = "1.7/Assemblies/Example.dll"
        settings = (
            MINIMAL.replace(
                '["About/About.xml"]',
                f'["About/About.xml", "About/Preview.png", "{dll}"]',
            )
            + DECLARATIONS
            + """
[build]
project = "Example.csproj"
dll = "1.7/Assemblies/Example.dll"
command = ["{python}", "build.py"]
"""
            + tests
        )
        build = (
            "from pathlib import Path\n"
            f"Path('Example/{dll}').write_bytes(b'MZ dll')\n"
            "print('wrote DLL')\n"
        )
        if fail:
            build += "print('build failed after writing DLL')\nraise SystemExit(17)\n"
        files = {
            **self.files,
            release.SETTINGS: settings.encode(),
            "Example/About/Preview.png": PNG,
            "Example/" + dll: b"MZ dll",
            "Example.csproj": f"<Project><PropertyGroup><Version>{version}</Version></PropertyGroup></Project>".encode(),
            "build.py": build.encode(),
        }
        if omit:
            del files[omit]
        repository(repo, files)
        with (
            patch.object(release, "repository_root", return_value=repo),
            patch.object(
                release, "evaluated_version", return_value=evaluated_properties("1.0.0")
            ) as evaluate,
            patch.object(release, "game_environment", return_value={}),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            status = release.main(["qualify", "--out", str(out), *flags])
        if omit == "Example.csproj":
            evaluate.assert_not_called()
        else:
            evaluate.assert_called_once()
        self.assertEqual(status, 1, output.getvalue())
        report = json.loads((out / release.REPORT).read_text())
        self.assertFalse(report["eligible"])
        return out, output.getvalue(), report

    def check_missing_source(self, name, reason):
        with (
            patch.object(release, "build_problems") as build,
            patch.object(release, "make_zip") as package,
        ):
            out, output, report = self.qualify_build(omit=name)
        build.assert_not_called()
        package.assert_not_called()
        self.assertIn("the checks failed, so nothing was built or packaged", output)
        self.assertIn(reason, "\n".join(report["problems"]))
        self.assertNotIn("package", report)
        self.assertFalse(list(out.glob("*.zip")))

    def test_missing_project_stops_qualification_before_build(self):
        self.check_missing_source("Example.csproj", "there is no Example.csproj")

    def test_xml_checks_project_version_even_when_evaluated_version_matches(self):
        out, _, report = self.qualify_build(version="2.0.0")
        self.assertIn("Example.csproj <Version>: 2.0.0", "\n".join(report["problems"]))
        self.assertFalse((out / "build.txt").exists())
        self.assertNotIn("package", report)

    def test_missing_changelog_stops_qualification_before_build(self):
        self.check_missing_source("CHANGELOG.md", "there is no CHANGELOG.md")

    def test_missing_mod_metadata_stops_qualification_before_build(self):
        self.check_missing_source(
            "Example/About/About.xml", "Example has no About/About.xml"
        )

    def test_successful_build_packages_the_matching_dll_but_still_needs_a_pin(self):
        out, _, report = self.qualify_build()
        self.assertEqual(report["problems"], [])
        self.assertEqual(
            report["not_eligible_because"],
            [f"the commit has no {release.LOCK} pin for rimworld-common"],
        )
        self.assertIn("wrote DLL", (out / "build.txt").read_text())
        with zipfile.ZipFile(out / report["package"]["zip"]) as archive:
            self.assertEqual(
                archive.read("Example/1.7/Assemblies/Example.dll"), b"MZ dll"
            )

    def test_qualify_gives_each_group_the_pairing_mode(self):
        tests = """
[tests]
runner = ["{python}", "-I", "{common}/run.py", "game"]
scenarios = ["main"]
[tests.configs]
core = []
[[tests.groups]]
name = "first"
configs = ["core"]
"""
        for flags, standalone in (((), False), (("--standalone",), True)):
            results = self.dir / "results"
            results.mkdir(exist_ok=True)
            header = "\t".join((*release.MOD_FIELDS, "status"))
            (results / "mods.tsv").write_text(
                f"{header}\nludeon.rimworld\tsteam 294100\t1.7\t\t\t{'c' * 64}\t\n"
            )
            (results / "processes.json").write_text(
                json.dumps([{"config": "core", "scenarios": ["main"]}])
            )
            (results / "outcomes.tsv").write_text(
                release.OUTCOMES_HEADER
                + "\ncore\tmain\tPASSED\t1\t0\tludeon.rimworld,someone.example\t\t\n"
            )
            with (
                self.subTest(flags=flags),
                patch.object(release, "run_group", return_value=(0, results)) as run,
            ):
                _, _, report = self.qualify_build(
                    tests=tests, flags=flags, name=f"repo{len(flags)}"
                )
                self.assertEqual(run.call_args.args[2].name, "first")
                self.assertIs(run.call_args.args[8], standalone)
                entry = report["tests"]["first"]
                self.assertEqual(entry["problems"], [])
                self.assertEqual(
                    entry["process_mode"], "standalone" if standalone else "batch"
                )
                self.assertEqual(entry["processes"], 1)
                self.assertEqual(entry["shared"], [])
        # A successful run must leave its list of launches behind.
        (results / "processes.json").unlink()
        with patch.object(release, "run_group", return_value=(0, results)):
            _, _, report = self.qualify_build(tests=tests, name="repo-missing")
        self.assertTrue(
            any(
                problem.startswith("first: cannot read")
                for problem in report["tests"]["first"]["problems"]
            ),
            report["tests"]["first"]["problems"],
        )

    def test_qualification_stops_on_build_failure_even_if_the_dll_matches(self):
        out, output, report = self.qualify_build(fail=True)
        self.assertIn("the build failed, so nothing was packaged", output)
        self.assertIn("build failed after writing DLL", (out / "build.txt").read_text())
        self.assertEqual(len(report["problems"]), 1)
        self.assertIn("the build failed, with 17", report["problems"][0])
        self.assertNotIn("package", report)
        self.assertFalse(list(out.glob("*.zip")))

    def test_a_skip_for_a_mod_no_launch_loads_fails_the_check(self):
        skips = '[tests.skips]\n"the extra checks" = { mods = ["demo.xtra"] }\n'
        self.settings = config(MINIMAL + DECLARATIONS + TestGroups.TESTS + skips)
        _, problems = self.check(self.files)
        self.assertEqual(problems, release.skip_problems(self.settings))
        self.assertEqual(len(problems), 1)

    def test_invalid_utf8_reports_both_files(self):
        self.settings = config(
            MINIMAL
            + DECLARATIONS
            + '[translations]\nkey_prefix = "Example."\ncode = ["Source"]\n'
        )
        files = dict(
            self.files, **{"CHANGELOG.md": b"xxx\x80", "Source/Demo.cs": b"\xff"}
        )
        _, problems = self.check(files)
        self.assertIn("CHANGELOG.md: invalid UTF-8 at byte 3", problems)
        self.assertIn("Source/Demo.cs: invalid UTF-8 at byte 0", problems)

    def test_a_file_the_checkout_holds_otherwise(self):
        # As a Git filter, an `eol` attribute or core.autocrlf would leave it.
        commit = repository(self.dir, self.files)
        (self.dir / "Example/About/About.xml").write_bytes(self.files["Example/About/About.xml"].replace(b"\n", b"\r\n"))  # fmt: skip
        _, problems = release.check_source(self.settings, release.Source(self.dir, commit, False), self.dir, need_tag=False)  # fmt: skip
        self.assertEqual(len(problems), 1)
        self.assertIn(
            "Example/About/About.xml in the checkout isn't what git stores", problems[0]
        )

    def test_code_folders_that_aren_t_there(self):
        self.settings = config(MINIMAL + DECLARATIONS + '[translations]\nkey_prefix = "Example."\ncode = ["Source"]\n')  # fmt: skip
        self.assertEqual(
            self.check(self.files)[1],
            ["translations.code in release.toml names Source, which isn't a folder of C# code here"],
        )  # fmt: skip
        files = dict(self.files, **{"Source/Example.cs": b"class Example {}\n"})
        self.assertEqual(self.check(files)[1], [])

    def test_problems_from_each_part(self):
        files = dict(self.files)
        files["Example/About/Extra.xml"] = b"<a>"
        files["CHANGELOG.md"] = b"## 0.9.0\n\n- Old.\n"
        version, problems = self.check(files)
        self.assertEqual(version, "1.0.0")
        self.assertTrue(
            any(
                p.startswith("XML: Example/About/Extra.xml:1: not well-formed")
                for p in problems
            ),
            problems,
        )
        self.assertIn(
            "CHANGELOG.md's first section is '0.9.0', not this version, 1.0.0", problems
        )
        self.assertIn(
            "Example/About/Extra.xml isn't an approved file; if it should ship, review it and add it to mod.files in release.toml",
            problems,
        )


class Download(unittest.TestCase):
    def setUp(self):
        self.files = release.package_files(mod())
        self.inventory = release.parse_inventory(release.inventory_text(self.files))

    def remade(self, entries):
        """A ZIP of (name, content, mode) entries, written as given."""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, content, mode in entries:
                info = zipfile.ZipInfo(name, date_time=release.ZIP_TIME)
                info.create_system = 3
                info.external_attr = mode << 16
                archive.writestr(info, content)
        return buffer.getvalue()

    def entries(self):
        return [
            (f"Example/{p}", c, stat.S_IFREG | 0o644)
            for p, c in sorted(self.files.items())
        ]

    def zip_problems(self, data):
        return release.zip_problems(data, self.inventory, "Example")

    def test_the_same_files_make_the_same_zip(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            first = subprocess.run(
                [sys.executable, "-c", ZIP_SCRIPT],
                cwd=a,
                check=True,
                capture_output=True,
            ).stdout
            second = subprocess.run(
                [sys.executable, "-c", ZIP_SCRIPT],
                cwd=b,
                check=True,
                capture_output=True,
            ).stdout
        self.assertEqual(first, second)
        self.assertEqual(
            release.make_zip(self.files, "Example"),
            release.make_zip(dict(reversed(list(self.files.items()))), "Example"),
        )

    def test_the_zip_passes_and_extracts_to_its_inventory(self):
        data = release.make_zip(self.files, "Example")
        self.assertEqual(self.zip_problems(data), [])
        with tempfile.TemporaryDirectory() as temp:
            release.extract(data, Path(temp) / "x")
            self.assertEqual(
                release.folder_inventory(Path(temp) / "x" / "Example"),
                release.inventory_text(self.files),
            )
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(
                {i.compress_type for i in archive.infolist()}, {zipfile.ZIP_STORED}
            )
            self.assertEqual(
                [i.filename for i in archive.infolist()],
                sorted(f"Example/{p}" for p in self.files),
            )

    def test_an_extra_assembly(self):
        data = self.remade(
            self.entries()
            + [("Example/1.7/Assemblies/0Harmony.dll", b"MZ", stat.S_IFREG | 0o644)]
        )
        self.assertEqual(
            self.zip_problems(data),
            [
                "the ZIP holds 1.7/Assemblies/0Harmony.dll, which the inventory doesn't list"
            ],
        )

    def test_a_link(self):
        entries = self.entries()
        entries[3] = (entries[3][0], b"../../elsewhere", stat.S_IFLNK | 0o777)
        self.assertIn("isn't a plain file", self.zip_problems(self.remade(entries))[0])

    def test_an_entry_not_made_on_unix(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, content, mode in self.entries():
                info = zipfile.ZipInfo(name, date_time=release.ZIP_TIME)
                info.create_system = 0 if name.endswith("Preview.png") else 3
                info.external_attr = mode << 16 if info.create_system == 3 else 0
                archive.writestr(info, content)
        self.assertEqual(
            self.zip_problems(buffer.getvalue()),
            [
                ("the ZIP's entry Example/About/Preview.png wasn't made on Unix (system 0), as release.py makes each,"
                " so it can't be told from a link"),
                "the ZIP lacks About/Preview.png, which the inventory lists",
            ],
        )  # fmt: skip

    def test_a_duplicate_entry(self):
        entries = self.entries()
        with self.assertWarns(UserWarning):
            data = self.remade(entries + [entries[0]])
        self.assertEqual(
            self.zip_problems(data),
            [
                f"the ZIP's entries {entries[0][0]} and {entries[0][0]} are the same file on some systems"
            ],
        )

    def test_names_that_clash_on_some_systems(self):
        data = self.remade(
            self.entries() + [("Example/about/about.xml", b"x", stat.S_IFREG | 0o644)]
        )
        self.assertIn("are the same file on some systems", self.zip_problems(data)[0])

    def test_a_second_top_folder(self):
        data = self.remade(
            self.entries() + [("Other/About/About.xml", b"x", stat.S_IFREG | 0o644)]
        )
        self.assertEqual(
            self.zip_problems(data),
            [
                "the ZIP's entry Other/About/About.xml is outside its one top folder, Example/"
            ],
        )

    def test_paths_that_leave_the_folder(self):
        for name in (
            "Example/../evil.dll",
            "/Example/evil.dll",
            "Example\\evil.dll",
            "C:/evil.dll",
        ):
            problems = self.zip_problems(
                self.remade(self.entries() + [(name, b"x", stat.S_IFREG | 0o644)])
            )
            self.assertEqual(len(problems), 1, name)
            self.assertIn(
                "not a plain relative path"
                if ".." not in name
                else "a path with an empty, . or .. part",
                problems[0],
            )

    def test_a_folder_entry(self):
        data = self.remade(
            self.entries() + [("Example/About/", b"", stat.S_IFDIR | 0o755)]
        )
        self.assertIn("a folder entry", self.zip_problems(data)[0])

    def test_a_changed_file(self):
        entries = self.entries()
        entries[0] = (entries[0][0], b"MZ other dll", entries[0][2])
        problems = self.zip_problems(self.remade(entries))
        self.assertEqual(len(problems), 1)
        self.assertIn("1.7/Assemblies/Example.dll in the ZIP is 12 bytes", problems[0])

    def test_an_inventory_out_of_order_or_twice(self):
        lines = release.inventory_text(self.files).splitlines(keepends=True)
        with self.assertRaises(release.Failure):
            release.parse_inventory("".join(reversed(lines)))
        with self.assertRaises(release.Failure):
            release.parse_inventory(lines[0] + lines[0])

    def test_a_link_in_a_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "a.txt").write_text("a")
            (Path(temp) / "b.txt").symlink_to("a.txt")
            with self.assertRaises(release.Failure):
                release.folder_inventory(temp)


ZIP_SCRIPT = f"""
import sys
sys.path.insert(0, {str(HERE)!r})
import release, test_release
sys.stdout.buffer.write(release.make_zip(release.package_files(test_release.mod()), "Example"))
"""


class Outcomes(unittest.TestCase):
    """The runner's outcomes.tsv, written here as RELEASE.md says a runner writes it."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.results = Path(self.temp.name)
        self.tests = config().tests
        assert self.tests is not None
        self.baseline_group, self.editor_group = self.tests.groups

    def tearDown(self):
        self.temp.cleanup()

    def test_process_report_uses_actual_launches_and_checks_the_evidence(self):
        path = self.results / "processes.json"
        names = ["main", "load"]
        runs = [{"config": "core", "scenario": s, "outcome": "PASSED"} for s in names]
        pair = {"config": "core", "scenarios": names}
        path.write_text(json.dumps([pair]))
        self.assertEqual(
            release.process_summary(self.results, "batch", runs),
            {"processes": 1, "shared": [pair]},
        )
        with self.assertRaisesRegex(release.Failure, "standalone"):
            release.process_summary(self.results, "standalone", runs)
        starts = [{"config": "core", "scenarios": [s]} for s in names]
        path.write_text(json.dumps(starts))
        self.assertEqual(
            release.process_summary(self.results, "batch", runs),
            {"processes": 2, "shared": []},
        )
        for invalid, message in (
            ("broken", "cannot read"),
            ("{}", "invalid process mode or start list"),
            ("[null]", "invalid launch"),
            ("[{}]", "invalid launch"),
            (json.dumps([{"config": 1, "scenarios": names}]), "invalid launch"),
            (
                json.dumps([{"config": "core", "scenarios": [*names, "extra"]}]),
                "invalid launch",
            ),
            (
                json.dumps([{"config": "core", "scenarios": ["main", ""]}]),
                "invalid launch",
            ),
            (json.dumps(starts[::-1]), "processes disagree with outcomes"),
        ):
            with (
                self.subTest(value=invalid),
                self.assertRaisesRegex(release.Failure, message),
            ):
                path.write_text(invalid)
                release.process_summary(self.results, "batch", runs)
        path.write_text(json.dumps(starts))
        with self.assertRaisesRegex(release.Failure, "invalid process mode"):
            release.process_summary(self.results, "mixed", runs)

    def write(self, rows, group=None):
        """Rows of (config, scenario, outcome) or (config, scenario, outcome, skipped), each with the mods a runner
        loads for it: the configuration's expansions, then Harmony, the group's mods and the mod."""
        assert self.tests is not None
        group = group or self.baseline_group
        lines = [release.OUTCOMES_HEADER]
        for row in rows:
            c, s, o, skipped = (*row, "")[:4]
            mods = ["ludeon.rimworld"]
            mods += [
                f"ludeon.rimworld.{e.lower()}" for e in self.tests.configs.get(c, ())
            ]
            mods += ["brrainz.harmony"] + [m.package_id.lower() for m in group.mods]
            mods += ["someone.example"]
            lines.append(f"{c}\t{s}\t{o}\t12\t0\t{','.join(mods)}\t{skipped}\t")
        (self.results / "outcomes.tsv").write_text("\n".join(lines) + "\n")

    def set(self, config, scenario, field, value):
        """Sets one field of the row of a configuration's scenario."""
        table = self.results / "outcomes.tsv"
        lines = table.read_text().splitlines()
        column = lines[0].split("\t").index(field)
        for i, line in enumerate(lines):
            fields = line.split("\t")
            if fields[:2] == [config, scenario]:
                fields[column] = value
                lines[i] = "\t".join(fields)
        table.write_text("\n".join(lines) + "\n")

    def edit(self, old, new):
        table = self.results / "outcomes.tsv"
        text = table.read_text()
        self.assertIn(old, text)
        table.write_text(text.replace(old, new, 1))

    def baseline(self):
        return [
            (c, s, "PASSED")
            for c in self.baseline_group.configs
            for s in self.tests.scenarios
        ]

    def problems(self, group=None, tests=None):
        return release.outcome_problems(
            tests or self.tests, group or self.baseline_group, self.results, "someone.Example", ("brrainz.harmony",)
        )  # fmt: skip

    def test_every_pair_passes(self):
        self.write(self.baseline())
        runs, _, problems = self.problems()
        self.assertEqual((len(runs), problems), (6, []))

    def test_malformed_mod_list_blocks_otherwise_passing_results(self):
        self.write(self.baseline())
        header = "\t".join((*release.MOD_FIELDS, "status"))
        for content, reason in (
            ("wrong header\n", "invalid header"),
            (header + "\nsomeone.extra\tworkshop 111\n", "invalid row"),
        ):
            with self.subTest(reason=reason):
                (self.results / "mods.tsv").write_text(content)
                runs, _, problems = self.problems()
                self.assertEqual(len(runs), 6)
                self.assertEqual(len(problems), 1)
                self.assertIn(reason, problems[0])
                self.assertIn("mods.tsv", problems[0])

    def test_truncated_extra_outcome_cannot_hide_among_complete_results(self):
        self.write(self.baseline())
        with (self.results / "outcomes.tsv").open("a") as table:
            table.write("core\tmain\tPASSED\n")
        runs, _, problems = self.problems()
        self.assertEqual(len(runs), 6)
        self.assertEqual(len(problems), 1)
        self.assertIn("hasn't 8 fields", problems[0])
        self.assertIn("outcomes.tsv", problems[0])

    def test_staged_input_changes_block_qualification_but_new_versions_do_not(self):
        self.write(self.baseline())
        path = self.results / "mods.tsv"
        header = "\t".join((*release.MOD_FIELDS, "status"))
        row = "someone.addon\tworkshop 111\t2\t\t\tdigest\t"
        for status in ("as tested", "changed since tested: newer build"):
            path.write_text(f"{header}\n{row}{status}\n")
            self.assertEqual(self.problems()[2], [])
        for status in ("changed during the run", "changed during the run: as tested"):
            path.write_text(f"{header}\n{row}{status}\n")
            self.assertIn(
                "someone.addon changed during the run", str(self.problems()[2])
            )

    def test_one_pair_twice_and_one_missing(self):
        pairs = self.baseline()
        pairs[pairs.index(("Biotech", "load", "PASSED"))] = ("core", "main", "PASSED")
        self.write(pairs)
        self.assertEqual(
            self.problems()[2],
            [
                "baseline: no result for Biotech load",
                "baseline: 2 results for core main, not one",
            ],
        )

    def test_a_failure_and_a_configuration_not_run(self):
        pairs = [p for p in self.baseline() if p[0] != "Biotech"] + [
            ("Biotech", "*", "NOT RUN")
        ]
        pairs[0] = ("core", "main", "FAILED")
        self.write(pairs)
        problems = self.problems()[2]
        self.assertIn("baseline: core main FAILED", problems)
        self.assertIn("baseline: Biotech * NOT RUN", problems)
        self.assertIn("baseline: no result for Biotech main", problems)
        self.assertIn(
            "baseline: a result for Biotech *, which this group doesn't run", problems
        )

    def test_expected_skips(self):
        pairs = self.baseline()
        pairs[0] = (
            "core",
            "main",
            "PASSED",
            "the Royalty checks;the Biotech checks;the Character Editor checks",
        )
        pairs[-1] = ("Biotech", "load", "PASSED", "the Royalty checks")
        self.write(pairs)
        _, skips, problems = self.problems()
        self.assertEqual((len(skips), problems), (4, []))

    def test_a_check_skipped_where_it_should_run(self):
        pairs = self.baseline()
        pairs[-1] = ("Biotech", "load", "PASSED", "the Biotech checks")
        self.write(pairs)
        self.assertEqual(
            self.problems()[2],
            [
                "baseline: Biotech load skipped 'the Biotech checks', which should have run"
            ],
        )

    def test_a_requested_integration_skipped(self):
        self.write(
            [
                ("all", "main", "PASSED", "the Character Editor checks"),
                ("all", "load", "PASSED"),
            ],
            self.editor_group,
        )
        self.assertEqual(
            self.problems(self.editor_group)[2],
            [
                "character-editor: all main skipped 'the Character Editor checks', which should have run"
            ],
        )

    def test_an_unknown_skip(self):
        pairs = self.baseline()
        pairs[0] = ("core", "main", "PASSED", "the new checks")
        self.write(pairs)
        self.assertIn("which tests.skips doesn't list", self.problems()[2][0])

    def test_errors_before_the_game_started(self):
        self.write(self.baseline())
        self.edit("core\tmain\tPASSED\t12\t0", "core\tmain\tPASSED\t12\t2")
        self.edit("core\tload\tPASSED\t12\t0", "core\tload\tPASSED\t12\tsome")
        self.assertEqual(
            self.problems()[2],
            [
                "baseline: core main: the engine logged 2 error(s) before the game started",
                "baseline: core load: early_errors is 'some', not a count",
            ],
        )

    def test_a_pass_its_own_fields_contradict(self):
        self.write(self.baseline())
        self.set("core", "main", "checks", "0")
        self.set("core", "load", "checks", "")
        self.set("all", "main", "mods", "ludeon.rimworld")
        self.set("Biotech", "main", "problems", "the save didn't load")
        self.set("Biotech", "load", "mods", "ludeon.rimworld,ludeon.rimworld.anomaly,ludeon.rimworld.biotech,someone.example")  # fmt: skip
        self.assertEqual(
            self.problems()[2],
            [
                "baseline: core main PASSED, but with 0 checks, not a positive count",
                "baseline: core load PASSED, but with no checks, not a positive count",
                "baseline: all main PASSED, but without the mod, someone.Example, among the mods loaded",
                (
                    "baseline: all main PASSED, but with the expansions [] loaded, not ['ludeon.rimworld.biotech',"
                    " 'ludeon.rimworld.royalty']"
                ),
                "baseline: Biotech main PASSED, but giving problems: the save didn't load",
                (
                    "baseline: Biotech load PASSED, but with the expansions ['ludeon.rimworld.anomaly',"
                    " 'ludeon.rimworld.biotech'] loaded, not ['ludeon.rimworld.biotech']"
                ),
            ],
        )  # fmt: skip

    def test_other_mods_loaded(self):
        self.write(self.baseline())
        mods = (
            "ludeon.rimworld,brrainz.harmony,owtest.harness,other.mod,someone.example"
        )
        self.set("core", "main", "mods", mods)
        self.assertEqual(
            self.problems()[2],
            [
                ("baseline: core main PASSED, but with other mods loaded, owtest.harness, other.mod, than the"
                " group's, tests.base_mods, the mod's dependencies and tests.runner_mods")
            ],
        )  # fmt: skip
        # The runner's own mods, and the mod's dependencies, are expected.
        tests = dataclasses.replace(self.tests, runner_mods=("owtest.harness",))
        self.assertIn(
            "other mods loaded, other.mod, than", self.problems(tests=tests)[2][0]
        )
        self.set("core", "main", "mods", mods.replace("other.mod,", ""))
        self.assertEqual(self.problems(tests=tests)[2], [])
        without = release.outcome_problems(
            tests, self.baseline_group, self.results, "someone.Example"
        )
        self.assertIn("other mods loaded, brrainz.harmony, than", without[2][0])

    def test_counts_that_aren_t_plain_digits(self):
        self.write(self.baseline())
        self.set("core", "main", "checks", "\u00b2")
        self.set("core", "load", "early_errors", "\u00b2")
        problems = self.problems()[2]
        self.assertIn(
            "baseline: core main PASSED, but with \u00b2 checks, not a positive count",
            problems,
        )
        self.assertEqual(len(problems), 2)

    def test_a_group_s_mod_missing_from_a_pass(self):
        self.write([("all", "main", "PASSED"), ("all", "load", "PASSED")], self.editor_group)  # fmt: skip
        self.set(
            "all",
            "main",
            "mods",
            "ludeon.rimworld,ludeon.rimworld.royalty,ludeon.rimworld.biotech,someone.example",
        )
        self.assertEqual(
            self.problems(self.editor_group)[2],
            ["character-editor: all main PASSED, but without Character Editor, void.CharacterEditor, among the mods loaded"],
        )  # fmt: skip

    def test_base_mods(self):
        """Every launch with the mod loads the base mods, and a check that needs one runs there."""
        tests = config(
            CONFIG.replace('runner = ["bash"', 'without_mod = ["load"]\nbase_mods = [{ workshop_id = "2009463077", package_id = "brrainz.harmony", name = "Harmony" }]\nrunner = ["bash"')
            .replace("[tests.skips]", '[tests.skips]\n"the Harmony checks" = { mods = ["brrainz.harmony"] }')
        ).tests  # fmt: skip
        pairs = self.baseline()
        pairs[1] = ("core", "load", "PASSED", "the Harmony checks")
        self.write(pairs)
        text = (self.results / "outcomes.tsv").read_text()
        lines = [
            line.replace(",brrainz.harmony", "").replace(",someone.example", "") if "\tload\t" in line else line
            for line in text.splitlines()
        ]  # fmt: skip
        (self.results / "outcomes.tsv").write_text("\n".join(lines) + "\n")
        self.assertEqual(self.problems(tests=tests)[2], [])
        self.edit("all\tmain\tPASSED\t12\t0\tludeon.rimworld,ludeon.rimworld.royalty,ludeon.rimworld.biotech,brrainz.harmony,", "all\tmain\tPASSED\t12\t0\tludeon.rimworld,ludeon.rimworld.royalty,ludeon.rimworld.biotech,")  # fmt: skip
        self.set("core", "main", "skipped", "the Harmony checks")
        self.assertEqual(
            self.problems(tests=tests)[2],
            [
                "baseline: core main skipped 'the Harmony checks', which should have run",
                (
                    "baseline: all main PASSED, but without Harmony, brrainz.harmony, among the mods loaded, which"
                    " tests.base_mods has every launch with the mod load"
                ),
            ],
        )

    def test_a_scenario_without_the_mod(self):
        tests = config(CONFIG.replace('runner = ["bash"', 'without_mod = ["load"]\nrunner = ["bash"')).tests  # fmt: skip
        self.write(self.baseline())
        problems = self.problems(tests=tests)[2]
        self.assertEqual(len(problems), 3)
        self.assertIn("baseline: core load PASSED, but with the mod, someone.Example, loaded, where tests.without_mod runs it without", problems)  # fmt: skip
        text = (self.results / "outcomes.tsv").read_text()
        lines = [
            line.replace(",someone.example", "") if "\tload\t" in line else line
            for line in text.splitlines()
        ]
        (self.results / "outcomes.tsv").write_text("\n".join(lines) + "\n")
        self.assertEqual(self.problems(tests=tests)[2], [])

    def test_no_outcomes_or_another_format(self):
        self.assertIn("the test runner wrote no", self.problems()[2][0])
        (self.results / "outcomes.tsv").write_text(
            "config\tscenario\toutcome\tchecks\tearly_errors\tmods\tproblems\n"
        )
        self.assertIn(
            "doesn't start with the line RELEASE.md gives", self.problems()[2][0]
        )

    def test_the_runner_s_command(self):
        mods = [{"folder": "/W/1874644848"}]
        args = release.runner_command(
            self.tests, self.editor_group, mods, "/P", "/I", "/K"
        )
        self.assertEqual(
            args,
            [
                "bash",
                "Tests/run.sh",
                "--package",
                "/P",
                "--inventory",
                "/I",
                "--work",
                "/K",
                "--config",
                "all",
                "--with-mod",
                "/W/1874644848",
            ],
        )

    def test_only_the_shared_runner_gets_the_group_and_pairing_mode(self):
        shared = dataclasses.replace(
            self.tests, runner=("{python}", "-I", "{common}/run.py", "game")
        )
        group = self.editor_group
        for tests, standalone, extra in (
            (self.tests, True, []),
            (shared, False, ["--release-group", group.name]),
            (shared, True, ["--release-group", group.name, "--standalone"]),
        ):
            with (
                self.subTest(runner=tests.runner, standalone=standalone),
                tempfile.TemporaryDirectory() as temp,
                patch.object(release.bootstrap, "run_tool", return_value=0) as call,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                out = Path(temp) / "out"
                source = release.Source(Path(temp), "", False)
                status, _ = release.run_group(
                    tests, source, group, [], out, "/P", "/I", {}, standalone
                )
                self.assertEqual(status, 0)
                work = out / "tests" / group.name
                self.assertEqual(
                    call.call_args.args[0],
                    release.runner_command(tests, group, [], "/P", "/I", work) + extra,
                )


class SharedRelease:
    """A mod that launches its pinned tools from a sibling checkout, entirely offline."""

    def __init__(self, temp, settings, files):
        self.root = Path(temp).resolve() / "bootstrap fixtures"
        common = self.root / "rimworld-common"
        self.revision = common_checkout(common)
        self.repo = self.root / "Example mod"
        self.repo.mkdir()
        self.cache = self.root / "cache"
        self.out = self.root / "out"
        # Keep clones of these exact sources separate from historical pins.
        self.clones = self.root / "current-release"
        self.clones.mkdir()
        self.commit = repository(
            self.repo,
            {
                "Tests/run.py": (common / "Tests/Release/bootstrap.py").read_bytes(),
                release.LOCK: release.fingerprint(common / "Tests").encode(),
                release.SETTINGS: (settings + DECLARATIONS).encode(),
                "Example/About/About.xml": ABOUT.format(version="1.0.0").encode(),
                "CHANGELOG.md": b"# Changelog\n\n## 1.0.0\n\n- First.\n",
                **files,
            },
        )

    def run(self, *args, **env):
        return subprocess.run(
            [sys.executable, "-I", "Tests/run.py", "release", *args],
            cwd=self.repo,
            env=dict(
                os.environ,
                GIT_ALLOW_PROTOCOL="file",
                RIMWORLD_COMMON_CACHE=str(self.cache),
                RIMWORLD_DIR=str(self.root / "no-game"),
                TMPDIR=str(self.clones),
                **env,
            ),
            capture_output=True,
            text=True,
            check=False,
        )


class Development(unittest.TestCase):
    def test_pinned_checks_between_releases(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        fixture = SharedRelease(temp, MINIMAL, {})
        repo = fixture.repo
        git(repo, "tag", "-a", "-m", "First release", "v1.0.0")
        log = repo / "CHANGELOG.md"
        log.write_text("# Changelog\n\n## Unreleased\n\nFix.\n\n## 1.0.0\n\nFirst.\n")

        done = fixture.run("check", "--development", "--worktree")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("development check", done.stdout)
        git(repo, "commit", "-am", "Fix after release")
        for args in ((), ("--commit", "HEAD"), ("--worktree",)):
            with self.subTest(args=args):
                done = fixture.run("check", "--development", *args)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                strict = fixture.run("check", *args)
                self.assertEqual(strict.returncode, 1, strict.stdout + strict.stderr)
                self.assertIn("'Unreleased' isn't a version", strict.stdout)
                self.assertIn("the tag v1.0.0", strict.stdout)

        done = fixture.run("qualify", "--out", fixture.out)
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("'Unreleased' isn't a version", done.stdout)
        self.assertIn("the tag v1.0.0", done.stdout)
        for args in (
            ("qualify", "--out", fixture.out),
            ("verify", "--report", fixture.out / release.REPORT),
        ):
            done = fixture.run(*args, "--development")
            self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
            self.assertIn("unrecognized arguments: --development", done.stderr)

        # A worktree check still catches changes outside the changelog.
        (repo / "Example/extra.txt").write_text("Not reviewed")
        done = fixture.run("check", "--development", "--worktree")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn("extra.txt", done.stdout)


class TestGroups(unittest.TestCase):
    """Test groups for `qualify`, run by a runner that only says what it was given and exits as FAKE_EXIT says."""

    RUNNER = """#!/usr/bin/env bash
while [ $# -gt 0 ]; do
  if [ "$1" = --work ]; then work=$2; fi
  shift
done
mkdir -p "$work/results"
printf 'config\\tscenario\\toutcome\\tchecks\\tearly_errors\\tmods\\tskipped\\tproblems\\n' >"$work/results/outcomes.tsv"
exit "$FAKE_EXIT"
"""
    TESTS = """
[tests]
runner = ["bash", "Tests/run.sh"]
scenarios = ["main"]
[tests.configs]
core = []
[[tests.groups]]
name = "first"
configs = ["core"]
[[tests.groups]]
name = "second"
configs = ["core"]
"""

    def qualify(self, status):
        with tempfile.TemporaryDirectory() as temp:
            fixture = SharedRelease(
                temp, MINIMAL + self.TESTS, {"Tests/run.sh": self.RUNNER.encode()}
            )
            done = fixture.run("qualify", "--out", fixture.out, FAKE_EXIT=str(status))
            path = fixture.out / release.REPORT
            self.assertTrue(path.is_file(), done.stdout + done.stderr)
            report = json.loads(path.read_text())
            self.assertEqual(report["common_commit"], fixture.revision)
            self.assertFalse(report["eligible"])
            return done, report["tests"]

    def check_packaging_failure(self, reason):
        """Qualify a real source commit, failing only the packaging step."""
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp).resolve() / "repo"
            repo.mkdir()
            out = repo.parent / "out"
            repository(
                repo,
                {
                    release.SETTINGS: (MINIMAL + DECLARATIONS + self.TESTS).encode(),
                    "Example/About/About.xml": ABOUT.format(version="1.0.0").encode(),
                    "CHANGELOG.md": b"# Changelog\n\n## 1.0.0\n\n- First.\n",
                },
            )
            with (
                patch.object(release, "repository_root", return_value=repo),
                patch.object(release, "game_environment", return_value={}),
                patch.object(
                    release,
                    "run_group",
                    side_effect=AssertionError(
                        "launched a test group after a packaging failure"
                    ),
                ),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                status = release.main(["qualify", "--out", str(out)])
            self.assertEqual(status, 1, output.getvalue())
            report = json.loads((out / release.REPORT).read_text())
            self.assertFalse(report["eligible"])
            self.assertEqual(report["problems"], [reason])
            self.assertIn("the download failed its checks", output.getvalue())
            self.assertNotIn("tests", report)

    def test_rejected_zip_is_never_extracted(self):
        with (
            patch.object(release, "zip_problems", return_value=["invalid ZIP"]),
            patch.object(release, "extract") as extract,
        ):
            self.check_packaging_failure("invalid ZIP")
        extract.assert_not_called()

    def test_different_second_zip_stops_before_testing(self):
        make_zip = release.make_zip

        def second_differs(files, top):
            data = make_zip(files, top)
            return data if build.call_count == 1 else data + b"changed"

        with patch.object(release, "make_zip", side_effect=second_differs) as build:
            self.check_packaging_failure(
                "two builds of the ZIP from the same files differ"
            )
        self.assertEqual(build.call_count, 2)

    def test_mismatched_extraction_stops_before_testing(self):
        extract = release.extract

        def add_extra_file(data, dest):
            extract(data, dest)
            (dest / "Example/extra.dll").write_bytes(b"unexpected")

        with patch.object(release, "extract", side_effect=add_extra_file):
            self.check_packaging_failure(
                "the files extracted from the ZIP aren't those inventoried"
            )

    def test_runner_output_is_shown_and_archived_for_each_failure(self):
        runner = (
            "import sys\n"
            "from pathlib import Path\n"
            "group = Path(sys.argv[sys.argv.index('--work') + 1]).name\n"
            "print(f'PASS: {group} loaded', flush=True)\n"
            "print(f'FAIL: {group} save', file=sys.stderr)\n"
            "sys.exit(1)\n"
        )
        tests = self.TESTS.replace(
            '["bash", "Tests/run.sh"]', '["{python}", "Tests/probe.py"]'
        )
        with tempfile.TemporaryDirectory() as temp:
            fixture = SharedRelease(
                temp, MINIMAL + tests, {"Tests/probe.py": runner.encode()}
            )
            done = fixture.run("qualify", "--out", fixture.out)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            for name in ("first", "second"):
                lines = f"PASS: {name} loaded\nFAIL: {name} save\n"
                self.assertIn(lines, done.stdout)
                self.assertEqual(
                    (fixture.out / "tests" / name / "run.txt").read_text(), lines
                )

    def test_missing_executable_is_reported_for_each_group(self):
        tests = self.TESTS.replace('["bash", "Tests/run.sh"]', '["./absent-runner"]')
        with tempfile.TemporaryDirectory() as temp:
            fixture = SharedRelease(temp, MINIMAL + tests, {})
            done = fixture.run("qualify", "--out", fixture.out)
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            report = json.loads((fixture.out / release.REPORT).read_text())
            self.assertFalse(report["eligible"])
            for name in ("first", "second"):
                entry = report["tests"][name]
                self.assertIsNone(entry["exit"])
                self.assertIn(
                    f"{name}: the test runner, ./absent-runner, wasn't found",
                    entry["problems"],
                )

    def test_unknown_group_and_no_game_cannot_qualify_a_tested_mod(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = SharedRelease(temp, MINIMAL + self.TESTS, {})
            rejected = fixture.root / "unknown-group"
            done = fixture.run("qualify", "--out", rejected, "--only", "absent")
            self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
            self.assertIn("no group named absent", done.stdout + done.stderr)
            self.assertIn("its groups: first, second", done.stdout + done.stderr)
            self.assertFalse((rejected / release.REPORT).exists())
            done = fixture.run("qualify", "--out", fixture.out, "--no-game")
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            report = json.loads((fixture.out / release.REPORT).read_text())
            self.assertFalse(report["eligible"])
            self.assertEqual(report["problems"], [])
            self.assertEqual(report["tests"], {})
            self.assertFalse((fixture.out / "tests").exists())
            self.assertEqual(
                report["not_eligible_because"],
                [
                    "--no-game left out the in-game tests",
                    "these test groups didn't run: first, second",
                ],
            )

    def test_a_runner_that_can_t_run_the_tests_stops_the_groups(self):
        done, groups = self.qualify(2)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertEqual(groups["first"]["exit"], 2)
        self.assertIn("first: the test runner exited with 2, as it couldn't run the tests", groups["first"]["problems"])  # fmt: skip
        self.assertNotIn("exit", groups["second"])
        self.assertEqual(groups["second"]["problems"], ["second: not run, as the test runner couldn't run first's tests"])  # fmt: skip
        self.assertEqual(done.stdout.count("=== Tests: "), 1)

    def test_a_runner_whose_tests_failed_goes_on_to_the_next_group(self):
        done, groups = self.qualify(1)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertEqual((groups["first"]["exit"], groups["second"]["exit"]), (1, 1))
        self.assertIn(
            "second: the test runner exited with 1", groups["second"]["problems"]
        )


class QualifyEndings(unittest.TestCase):
    """However qualification ends, its report says so and that the candidate can't be published."""

    TESTS = TestGroups.TESTS.replace(
        'configs = ["core"]\n[[tests.groups]]\nname = "second"',
        'configs = ["core"]\nmods = [{ workshop_id = "111", package_id = "Some.Mod", name = "Some Mod" }]\n'
        '[[tests.groups]]\nname = "second"',
    )

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo, self.out = self.root / "repo", self.root / "out"
        self.repo.mkdir()
        self.mod = self.root / "workshop/111"
        (self.mod / "About").mkdir(parents=True)
        (self.mod / "About/About.xml").write_text(
            "<ModMetaData><name>Some Mod</name><packageId>Some.Mod</packageId></ModMetaData>"
        )
        repository(
            self.repo,
            {
                release.SETTINGS: (MINIMAL + DECLARATIONS + self.TESTS).encode(),
                "Example/About/About.xml": ABOUT.format(version="1.0.0").encode(),
                "CHANGELOG.md": b"# Changelog\n\n## 1.0.0\n\n- First.\n",
            },
        )
        self.enterContext(
            patch.object(release, "repository_root", return_value=self.repo)
        )
        self.enterContext(patch.object(release, "game_environment", return_value={}))

    def qualify(self, run_group, *, status):
        shutil.rmtree(self.out, ignore_errors=True)
        with (
            patch.object(release, "run_group", side_effect=run_group),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(output),
        ):
            result = release.main(
                [
                    "qualify",
                    "--out",
                    str(self.out),
                    "--workshop",
                    str(self.root / "workshop"),
                ]
            )
        self.assertEqual(result, status, output.getvalue())
        report = json.loads((self.out / release.REPORT).read_text())
        self.assertFalse(report["eligible"])
        return output.getvalue(), report

    def passed(self, tests, source, group, mods, out, *_):
        """What a runner leaves for a group whose scenarios all passed."""
        results = out / "tests" / group.name / "results"
        results.mkdir(parents=True)
        loaded = ["ludeon.rimworld", "someone.example"]
        loaded += [m["package_id"].lower() for m in mods]
        (results / "outcomes.tsv").write_text(
            f"{release.OUTCOMES_HEADER}\ncore\tmain\tPASSED\t1\t0\t{','.join(loaded)}\t\t\n"
        )
        return 0, results

    def test_finder_s_files_in_a_workshop_folder_don_t_count(self):
        def opened(name):
            def run(*args):
                (self.mod / name).write_text("new")
                return self.passed(*args)

            return run

        _, report = self.qualify(opened("About/.DS_Store"), status=1)
        self.assertEqual(report["problems"], [])
        self.assertEqual(
            report["not_eligible_because"],
            [f"the commit has no {release.LOCK} pin for rimworld-common"],
        )
        _, report = self.qualify(opened("About/Updated.xml"), status=1)
        self.assertEqual(
            report["problems"],
            ["first: Some Mod changed on disk during the run, as Steam updates it"],
        )

    def test_an_error_in_one_group_leaves_the_others_to_run(self):
        for error in (release.Failure("no results"), PermissionError(13, "Denied")):

            def fails(tests, source, group, *rest, error=error):
                if group.name == "first":
                    raise error
                return self.passed(tests, source, group, *rest)

            with self.subTest(error=error):
                output, report = self.qualify(fails, status=1)
                self.assertEqual(report["problems"], [f"first: {error}"])
                self.assertEqual(report["tests"]["second"]["problems"], [])
                self.assertIn(
                    "these test groups didn't run: first",
                    report["not_eligible_because"],
                )
                self.assertNotIn("Traceback", output)

    def test_an_error_between_the_stages(self):
        for name, error in (
            ("make_zip", release.Failure("too large")),
            ("inventory_text", OSError(28, "No space left on device")),
            ("check_source", release.Failure("can't read it")),
        ):
            with self.subTest(name), patch.object(release, name, side_effect=error):
                output, report = self.qualify(self.passed, status=2)
                self.assertEqual(report["problems"], [f"the run ended early: {error}"])
                self.assertIn("NOT ELIGIBLE to publish:", output)

    def test_a_stop_during_a_group(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                started = []

                def stopped(tests, source, group, *_, sig=sig, started=started):
                    started.append(group.name)
                    signal.raise_signal(sig)
                    self.fail("the signal didn't stop the run")

                output, report = self.qualify(stopped, status=128 + sig)
                self.assertEqual(started, ["first"])
                self.assertIn("Stopped during test group first.", output)
                self.assertEqual(
                    report["problems"],
                    [
                        "first: stopped before its tests ended",
                        "the run was stopped before it ended",
                    ],
                )
                self.assertNotIn("second", report["tests"])

    def test_a_stop_before_the_groups(self):
        with patch.object(release, "make_zip", side_effect=KeyboardInterrupt):
            _, report = self.qualify(self.passed, status=130)
        self.assertEqual(report["problems"], ["the run was stopped before it ended"])

    def test_a_build_command_that_can_t_be_run(self):
        folder = self.repo / "Example"
        build = release.Build("Example.csproj", "Example.dll", (str(folder),))
        settings = dataclasses.replace(config(MINIMAL), build=build)
        source = release.Source(self.repo, "HEAD", False)
        self.assertEqual(
            release.build_problems(settings, source, [str(folder)], self.root / "log"),
            [f"{folder}, which the build needs, can't be run: Permission denied"],
        )


class Publishing(unittest.TestCase):
    """Qualify a data-only mod once and verify each candidate through its launcher."""

    @classmethod
    def setUpClass(cls):
        temp = cls.enterClassContext(tempfile.TemporaryDirectory())
        settings = MINIMAL.replace(
            '["About/About.xml"]', '["About/About.xml", "About/Preview.png"]'
        )
        cls.fixture = SharedRelease(temp, settings, {"Example/About/Preview.png": PNG})
        cls.repo = cls.fixture.repo
        cls.commit = cls.fixture.commit
        cls.out = cls.fixture.out
        cls.report = cls.out / release.REPORT
        done = cls.run_tool("qualify", "--out", str(cls.out))
        assert done.returncode == 0, done.stdout + done.stderr
        cls.extracted = cls.out / "extracted" / "Example"

    @classmethod
    def run_tool(cls, *args):
        return cls.fixture.run(*args)

    def verify(self, *more):
        done = self.run_tool("verify", "--report", str(self.report), *more)
        return done.returncode, done.stdout

    def tearDown(self):
        subprocess.run(["git", "-C", str(self.repo), "tag", "-d", "v1.0.0"], capture_output=True, check=False)  # fmt: skip

    def tag(self, *args):
        git(self.repo, "tag", *args, "v1.0.0", self.commit)

    def test_the_qualified_download(self):
        report = json.loads(self.report.read_text())
        self.assertTrue(report["eligible"], report["not_eligible_because"])
        self.assertEqual(
            (report["tag"], report["workshop_id"], report["tests"]),
            ("v1.0.0", None, None),
        )
        self.assertEqual(sorted(p.name for p in self.extracted.rglob("*")), ["About", "About.xml", "Preview.png"])  # fmt: skip
        self.assertEqual(report["commit"], self.commit)
        self.assertEqual(report["config"], release.SETTINGS)
        self.assertEqual(report["common_commit"], self.fixture.revision)
        self.assertEqual(report["tool_sha256"], release.common_hashes())
        for name in ("release.py", "xmlcheck.py"):
            self.assertEqual(
                report["tool_sha256"][f"Release/{name}"],
                release.sha256((HERE / name).read_bytes()),
            )
        self.assertEqual(
            release.pin_text(report["common_commit"], report["tool_sha256"]).encode(),
            release.git(self.repo, "show", f"{self.commit}:{release.LOCK}"),
        )

    def test_check_rejects_a_tool_changed_in_the_pinned_checkout(self):
        tool = self.fixture.cache / self.fixture.revision / "Tests/Release/xmlcheck.py"
        original = tool.read_bytes()
        try:
            tool.write_bytes(original + b"\n# changed\n")
            done = self.run_tool("check")
            self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
            self.assertIn("Wrong revision or local changes", done.stderr)
            self.assertNotIn("PASSED:", done.stdout)
        finally:
            tool.write_bytes(original)
        self.assertEqual(self.run_tool("check").returncode, 0)

    def test_verify_checks_the_tool_that_qualified(self):
        self.tag("-a", "-m", "Example 1.0.0")
        report = json.loads(self.report.read_text())
        changed = self.out / "changed-report.json"
        report["tool_sha256"]["Release/release.py"] = "0" * 64
        changed.write_text(json.dumps(report))
        done = self.run_tool("verify", "--report", str(changed))
        self.assertEqual(done.returncode, 1)
        self.assertIn(
            f"the tools in the report don't match {release.LOCK} at {self.commit}",
            done.stdout,
        )
        self.assertNotIn("PASSED:", done.stdout)
        self.assertNotIn("Traceback", done.stderr)

    def test_verifier_rejects_reports_that_cannot_select_a_pin(self):
        # The launcher rejects these reports before it can call the verifier.
        report = json.loads(self.report.read_text())
        path = self.out / "invalid-source.json"
        for data, expected, reason in (
            ([], 2, "isn't a report qualify wrote"),
            (dict(report, commit=None), 2, "names no commit, tag or version"),
            (
                dict(report, snapshot=True),
                1,
                "working-tree snapshot cannot be verified",
            ),
        ):
            with (
                self.subTest(reason=reason),
                patch.object(release, "repository_root", return_value=self.repo),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                path.write_text(json.dumps(data))
                status = release.main(["verify", "--report", str(path)])
                self.assertEqual(status, expected, output.getvalue())
                self.assertIn(reason, output.getvalue())
                self.assertNotIn("PASSED:", output.getvalue())

    def test_verify_without_its_files(self):
        for name, text, message in (
            ("none.json", None, "can't read the report"),
            ("bad.json", "{", "isn't a report qualify wrote"),
            ("list.json", "[]", "does not name a full mod commit"),
        ):
            with self.subTest(name):
                path = self.fixture.root / name
                if text is not None:
                    path.write_text(text)
                done = self.run_tool("verify", "--report", str(path))
                self.assertEqual(
                    (done.returncode, done.stderr.count("Traceback")),
                    (2, 0),
                    done.stderr,
                )
                self.assertIn(message, done.stdout + done.stderr)
        inventory = self.out / release.INVENTORY
        moved = inventory.with_suffix(".moved")
        inventory.rename(moved)
        try:
            done = self.run_tool("verify", "--report", str(self.report))
            self.assertEqual(
                (done.returncode, done.stderr.count("Traceback")), (2, 0), done.stderr
            )
            self.assertIn("can't read the inventory", done.stdout + done.stderr)
        finally:
            moved.rename(inventory)

    def test_an_out_folder_qualify_can_t_use(self):
        a_file = self.fixture.root / "a-file"
        a_file.write_text("x")
        cases = [(str(a_file), "isn't a folder")]
        upper = Path(str(self.repo).upper())
        if upper.exists() and os.path.samefile(
            upper, self.repo
        ):  # a file system that ignores case
            cases.append((str(upper / "out"), "is inside the repository"))
        for out, message in cases:
            with self.subTest(out):
                done = self.run_tool("qualify", "--out", out)
                self.assertEqual(done.returncode, 2)
                self.assertIn(message, done.stdout + done.stderr)
        self.assertFalse((self.repo / "out").exists())

    def test_qualification_never_reuses_an_earlier_output_directory(self):
        previous = self.out.parent / "previous"
        previous.mkdir()
        archived = previous / release.REPORT
        archived.write_text("previous result")
        done = self.run_tool("qualify", "--out", str(previous))
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertIn("isn't empty", done.stdout)
        self.assertEqual(list(previous.iterdir()), [archived])
        self.assertEqual(archived.read_text(), "previous result")

    def test_a_run_without_the_game_is_never_eligible(self):
        out = self.fixture.root / "without-game"
        done = self.run_tool("qualify", "--no-game", "--out", str(out))
        self.assertEqual(done.returncode, 1, done.stdout)
        report = json.loads((out / release.REPORT).read_text())
        self.assertEqual(
            report["not_eligible_because"], ["--no-game left out the in-game tests"]
        )
        self.tag("-a", "-m", "Example 1.0.0")
        for flag in (False, True, "false", 1):
            with self.subTest(eligible=flag):
                path = out / release.REPORT
                path.write_text(json.dumps(dict(report, eligible=flag)))
                done = self.run_tool("verify", "--report", str(path))
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn("isn't eligible", done.stdout)

    def test_verify_rejects_inconsistent_or_malformed_evidence(self):
        self.tag("-a", "-m", "Example 1.0.0")
        report = json.loads(self.report.read_text())
        path = self.out / "invalid-report.json"
        for change in (
            {"eligible": "false"},
            {"eligible": 1},
            {"eligible": False},
            {"problems": ["failed test"]},
            {"not_eligible_because": None},
            {"workshop_id": "111"},
            {"package": dict(report["package"], zip="wrong.zip")},
            {"package": dict(report["package"], zip_sha256="0" * 64)},
            {"package": dict(report["package"], inventory_sha256="0" * 64)},
        ):
            with self.subTest(change=change):
                path.write_text(json.dumps(dict(report, **change)))
                done = self.run_tool("verify", "--report", str(path))
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_verify_rejects_malformed_tool_and_package_evidence(self):
        self.tag("-a", "-m", "Example 1.0.0")
        report = json.loads(self.report.read_text())
        path = self.out / "invalid-evidence.json"
        for change, status, reason in (
            ({"snapshot": True}, 2, "Cannot verify a working-tree snapshot"),
            ({"commit": None}, 2, "does not name a full mod commit"),
            ({"version": 123}, 2, "commit, tag or version"),
            ({"tests": {}}, 1, "unexpected test groups"),
            (
                {"tool_sha256": {"Release/release.py": "bad"}},
                1,
                "doesn't record the tool",
            ),
            (
                {"tool_sha256": {**report["tool_sha256"], "extra": "0" * 64}},
                1,
                f"the tools in the report don't match {release.LOCK}",
            ),
            ({"package": None}, 2, "invalid package"),
            ({"manual_checks": None}, 2, "invalid manual checks"),
            ({"manual_checks": [True]}, 2, "invalid manual checks"),
        ):
            with self.subTest(change=change):
                path.write_text(json.dumps(dict(report, **change)))
                done = self.run_tool("verify", "--report", str(path))
                self.assertEqual(done.returncode, status, done.stdout + done.stderr)
                self.assertIn(reason, done.stdout)
                self.assertNotIn("Traceback", done.stderr)
                self.assertNotIn("PASSED:", done.stdout)

    def test_verify_checks_the_inventory_against_the_tagged_source(self):
        # Everything in the download agrees, but the preview was replaced after qualification.
        self.tag("-a", "-m", "Example 1.0.0")
        report = json.loads(self.report.read_text())
        package = report["package"]
        files = release.package_files(
            release.mod_files(self.repo, self.commit, "Example")
        )
        files["About/Preview.png"] = b"changed preview"
        inventory = release.inventory_text(files).encode()
        data = release.make_zip(files, "Example")
        package.update(
            zip_sha256=release.sha256(data),
            inventory_sha256=release.sha256(inventory),
            files=[
                {"path": name, "size": len(content), "sha256": release.sha256(content)}
                for name, content in sorted(files.items())
            ],
        )
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            path = out / release.REPORT
            path.write_text(json.dumps(report))
            (out / release.INVENTORY).write_bytes(inventory)
            (out / package["zip"]).write_bytes(data)
            (out / (package["zip"] + ".sha256")).write_text(
                f"{package['zip_sha256']}  {package['zip']}\n"
            )
            release.extract(data, out / "extracted")
            done = self.run_tool("verify", "--report", str(path))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn(
            "the mod's files at v1.0.0 aren't those in the download", done.stdout
        )
        self.assertIn("FAILED: 1 problem(s)", done.stdout)

    def test_verify_checks_the_checksum_file(self):
        self.tag("-a", "-m", "Example 1.0.0")
        path = self.out / "Example-1.0.0.zip.sha256"
        original = path.read_bytes()
        try:
            path.write_text("incorrect\n")
            status, output = self.verify()
            self.assertEqual(status, 1, output)
            self.assertIn("doesn't give the ZIP's SHA-256", output)
        finally:
            path.write_bytes(original)

    def candidate(self):
        """Give each test its own copy of the qualified download."""
        self.tag("-a", "-m", "Example 1.0.0")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        out = Path(temp.name)
        report = json.loads(self.report.read_text())
        name = report["package"]["zip"]
        for file in (release.REPORT, release.INVENTORY, name, name + ".sha256"):
            shutil.copyfile(self.out / file, out / file)
        shutil.copytree(self.out / "extracted", out / "extracted")
        return out

    def replace_zip(self, out, data):
        # Keep the outer checksums valid so only the entries can fail verification.
        path = out / release.REPORT
        report = json.loads(path.read_text())
        name = report["package"]["zip"]
        report["package"]["zip_sha256"] = release.sha256(data)
        path.write_text(json.dumps(report))
        (out / name).write_bytes(data)
        (out / (name + ".sha256")).write_text(f"{release.sha256(data)}  {name}\n")

    def rejected(self, out, reason, *, status=1):
        done = self.run_tool("verify", "--report", str(out / release.REPORT))
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertNotIn("PASSED:", done.stdout)
        self.assertIn(reason, done.stdout)
        return done.stdout

    def test_verify_compares_zip_entries_to_the_inventory(self):
        out = self.candidate()
        files = release.folder_files(out / "extracted/Example")
        files["About/Preview.png"] = bytes(len(PNG))  # Same size, different content.
        self.replace_zip(out, release.make_zip(files, "Example"))
        output = self.rejected(out, f"About/Preview.png in the ZIP is {len(PNG)} bytes")
        self.assertIn("FAILED: 1 problem(s)", output)

    def test_verify_reports_a_bad_crc_without_crashing(self):
        out = self.candidate()
        data = (out / "Example-1.0.0.zip").read_bytes()
        # Flip one byte in the uncompressed description without updating the CRC.
        self.assertEqual(data.count(b"An example."), 1)
        self.replace_zip(out, data.replace(b"An example.", b"An example!"))
        output = self.rejected(out, "CRC")
        self.assertIn("Example/About/About.xml", output)

    def test_verify_rejects_encrypted_entries_before_reading_them(self):
        out = self.candidate()
        data = bytearray((out / "Example-1.0.0.zip").read_bytes())
        # Set the encryption flag in the first local header and central directory entry.
        data[data.index(b"PK\x03\x04") + 6] |= 1
        data[data.index(b"PK\x01\x02") + 8] |= 1
        self.replace_zip(out, data)
        self.rejected(out, "Example/About/About.xml is encrypted")

    def test_verify_reports_damaged_zip_headers_without_crashing(self):
        out = self.candidate()
        data = (out / "Example-1.0.0.zip").read_bytes()
        directory = data.index(b"PK\x01\x02")
        unsupported = bytearray(data)
        unsupported[directory + 6] = 255  # Version needed to extract.
        self.replace_zip(out, unsupported)
        self.rejected(out, "the ZIP can't be read")

        # The central directory name is decoded at open, the local one at read.
        for header, flags, name, reason in (
            (directory, 8, 46, "the ZIP can't be read"),
            (0, 6, 30, "can't read the ZIP's entry Example/About/About.xml"),
        ):
            with self.subTest(header=header):
                damaged = bytearray(data)
                damaged[header + flags + 1] |= 8  # UTF-8 name, flag bit 11.
                damaged[header + name] = 0xFF
                self.replace_zip(out, damaged)
                self.rejected(out, reason)

    def test_verify_rejects_compression_before_decoding_even_with_matching_hashes(self):
        out = self.candidate()
        buffer = io.BytesIO()
        with (
            zipfile.ZipFile(out / "Example-1.0.0.zip") as source,
            zipfile.ZipFile(buffer, "w") as repacked,
        ):
            for entry in source.infolist():
                repacked.writestr(
                    entry, source.read(entry), compress_type=zipfile.ZIP_DEFLATED
                )
        data = bytearray(buffer.getvalue())
        for damaged in (False, True):
            with self.subTest(damaged=damaged):
                if damaged:
                    # Invalid DEFLATE block type just after the first local header and name.
                    data[30 + len(b"Example/About/About.xml")] = 7
                self.replace_zip(out, data)
                self.rejected(out, "Example/About/About.xml is compressed")

    def test_verify_reports_unreadable_checksums(self):
        out = self.candidate()
        checksum = out / "Example-1.0.0.zip.sha256"
        checksum.write_bytes(b"\xff\xfe")
        self.rejected(out, f"can't read {checksum.name}")
        checksum.unlink()
        checksum.mkdir()
        self.rejected(out, f"can't read {checksum.name}")

    def test_verify_rejects_a_malformed_inventory_line(self):
        out = self.candidate()
        path = out / release.INVENTORY
        path.write_text(path.read_text() + "bad line\n")
        self.rejected(out, "inventory's line 3 isn't a SHA-256", status=2)

    def test_verify_requires_the_configured_tag_even_on_the_right_commit(self):
        out = self.candidate()
        git(self.repo, "tag", "-a", "-m", "Other tag", "other", self.commit)
        self.addCleanup(git, self.repo, "tag", "-d", "other")
        path = out / release.REPORT
        report = json.loads(path.read_text())
        path.write_text(json.dumps(dict(report, tag="other")))
        output = self.rejected(out, "the report's tag, other, isn't the one")
        self.assertIn("FAILED: 1 problem(s)", output)

    def test_verify_rejects_workshop_id_in_extracted_download(self):
        out = self.candidate()
        (out / "extracted/Example" / release.WORKSHOP_ID).write_text("3100000000\n")
        self.rejected(out, f"the extracted folder holds {release.WORKSHOP_ID}")

    def test_verify_needs_an_annotated_tag_on_the_commit(self):
        status, output = self.verify()
        self.assertEqual(status, 1)
        self.assertIn("there is no tag v1.0.0", output)
        self.tag()
        status, output = self.verify()
        self.assertEqual(status, 1)
        self.assertIn("the tag v1.0.0 is a lightweight one", output)
        git(self.repo, "tag", "-d", "v1.0.0")
        self.tag("-a", "-m", "Example 1.0.0")
        status, output = self.verify()
        self.assertEqual(status, 0, output)
        self.assertIn("run verify again with --staging", output)
        self.assertIn("this is a first publication", output)

    def test_verify_checks_the_extracted_folder(self):
        self.tag("-a", "-m", "Example 1.0.0")
        about = self.extracted / "About/About.xml"
        original = about.read_bytes()
        try:
            about.write_bytes(original.replace(b"An example.", b"Changed."))
            status, output = self.verify()
            self.assertEqual(status, 1)
            self.assertIn("About/About.xml in the extracted folder is", output)
        finally:
            about.write_bytes(original)
        moved = self.out / "moved"
        self.extracted.rename(moved)
        try:
            status, output = self.verify()
            self.assertEqual(status, 1)
            self.assertIn(
                f"the extracted folder, {self.extracted}, isn't there", output
            )
        finally:
            moved.rename(self.extracted)

    def test_verify_checks_the_folder_to_upload(self):
        self.tag("-a", "-m", "Example 1.0.0")
        staging = self.fixture.root / "Mods" / "Example"
        shutil.copytree(self.extracted, staging)
        try:
            self.assertEqual(self.verify("--staging", str(staging))[0], 0)
            (staging / release.WORKSHOP_ID).write_text("3100000000\n")
            status, output = self.verify("--staging", str(staging))
            self.assertEqual(status, 1)
            self.assertIn("names Workshop item 3100000000, where", output)
            (staging / release.WORKSHOP_ID).unlink()
            (staging / "About/Notes.txt").write_text("not released")
            status, output = self.verify("--staging", str(staging))
            self.assertEqual(status, 1)
            self.assertIn("the folder to upload holds About/Notes.txt", output)
        finally:
            shutil.rmtree(staging.parent)


class SeveralReports(unittest.TestCase):
    """Reports of one download weighed together. A stand-in for the shared runner leaves each report's results."""

    TESTS = """
[tests]
runner = ["{python}", "-I", "{common}/run.py", "game"]
scenarios = ["main", "load", "again"]
[tests.configs]
core = []
all = ["Royalty"]
[tests.skips]
"the Royalty checks" = { expansion = "Royalty" }
[[tests.groups]]
name = "first"
configs = ["core", "all"]
[[tests.groups]]
name = "second"
configs = ["core"]
mods = [{ workshop_id = "111", package_id = "Some.Mod", name = "Some Mod" }]
"""
    # The colony failed in main, so what loads it failed too.
    FAILED = {  # noqa: RUF012 - read only
        ("first", "core", "main"): {"problems": "RESULT FAIL checks=3 failed=1"},
        ("first", "core", "load"): {"problems": "no colony; it builds on main, which failed"},
        ("first", "core", "again"): {"problems": "no colony; it builds on load, which failed"},
    }  # fmt: skip
    CAUSE = 'group = "first"\nconfig = "core"\nscenario = "main"\ncause = "A raider fled."\n'

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.mod = self.root / "workshop/111"
        (self.mod / "About").mkdir(parents=True)
        (self.mod / "About/About.xml").write_text(
            "<ModMetaData><name>Some Mod</name><packageId>Some.Mod</packageId></ModMetaData>"
        )
        self.tools = {"InGame/runner.py": "a" * 64, "Release/release.py": "b" * 64}
        self.revision = "1" * 40
        self.environment = {
            "python": "3.14.0",
            "game_version": "1.7.1",
            "steam_build": "11",
            "harmony_version": "3.0",
            "sha256": {"Assembly-CSharp.dll": "c" * 64, "0Harmony.dll": "d" * 64},
        }
        self.settings = MINIMAL + DECLARATIONS + self.TESTS
        for name, stand_in in (
            ("repository_root", lambda: self.repo),
            ("common_revision", lambda *_: self.revision),
            ("common_hashes", lambda *_: dict(self.tools)),
            ("fingerprint", lambda *_: release.pin_text(self.revision, self.tools)),
            ("game_environment", lambda *_: json.loads(json.dumps(self.environment))),
            ("run_group", self.run_group),
        ):
            self.enterContext(patch.object(release, name, stand_in))
        self.first = repository(
            self.repo,
            {
                release.SETTINGS: self.settings.encode(),
                release.LOCK: release.fingerprint().encode(),
                "Example/About/About.xml": ABOUT.format(version="1.0.0").encode(),
                "CHANGELOG.md": b"# Changelog\n\n## 1.0.0\n\n- First.\n",
            },
        )

    def commit(self, **files):
        """Commit files by the last part of their names, which repeat nowhere here."""
        paths = {
            "settings": release.SETTINGS,
            "about": "Example/About/About.xml",
            "harness": "Tests/InGame/harness.txt",
            "pin": release.LOCK,
        }
        for name, text in files.items():
            target = self.repo / paths[name]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        git(self.repo, "add", "--all")
        git(self.repo, "commit", "--quiet", "--allow-empty", "-m", "next")
        return git(self.repo, "rev-parse", "HEAD")

    def tag(self, *args):
        git(self.repo, "tag", "-f", *(args or ("-a", "-m", "Example 1.0.0")), "v1.0.0")

    def run_group(self, tests, source, group, mods, out, *_):
        results = out / "tests" / group.name / "results"
        results.mkdir(parents=True)
        rows, starts = [release.OUTCOMES_HEADER], []
        failed = False
        for configuration in group.configs:
            for scenario in tests.scenarios:
                loaded = ["ludeon.rimworld", "someone.example"]
                loaded += [f"ludeon.rimworld.{e.lower()}" for e in tests.configs[configuration]]  # fmt: skip
                loaded += [m["package_id"].lower() for m in mods]
                row = {"outcome": "PASSED", "checks": "3", "early": "0", "mods": ",".join(loaded), "skipped": "", "problems": ""}  # fmt: skip
                if change := self.results.get((group.name, configuration, scenario)):
                    row |= {"outcome": "FAILED"} | change
                failed |= row["outcome"] != "PASSED"
                rows.append("\t".join((configuration, scenario, *row.values())))
                if not row["problems"].startswith("needs "):
                    starts.append({"config": configuration, "scenarios": [scenario]})
        (results / "outcomes.tsv").write_text("\n".join(rows) + "\n")
        (results / "processes.json").write_text(json.dumps(starts))
        header = "\t".join((*release.MOD_FIELDS, "status"))
        row = f"Scenario.Mod\tworkshop 222\t\t\t\t{self.digest}\t{self.changed}"
        (results / "mods.tsv").write_text(f"{header}\n{row}\n")
        (results.parent / "run.txt").write_text(f"Running\n{self.log}\nSummary\n")
        return int(failed) if self.exit is None else self.exit, results

    def qualify(self, name, results=(), *more, status=1, **stand_in):
        """Qualify HEAD. results holds the fields that differ from those of a passed result."""
        self.results = dict(results)
        self.exit = stand_in.get("exit")
        self.log = stand_in.get("log", "")
        self.changed = stand_in.get("changed", "")
        self.digest = stand_in.get("digest", "e" * 64)
        out = self.root / name
        # Qualify refuses an older commit than the tag's.
        tag = git(self.repo, "for-each-ref", "--format=%(objectname)", "refs/tags")
        if tag:
            git(self.repo, "tag", "-d", "v1.0.0")
        done, output = self.release("qualify", "--out", out, "--workshop", self.root / "workshop", *more)  # fmt: skip
        self.assertEqual(done, status, output)
        if tag:
            git(self.repo, "update-ref", "refs/tags/v1.0.0", tag)
        return out / release.REPORT

    def release(self, *args):
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(output),
        ):
            status = release.main([str(arg) for arg in args])
        return status, output.getvalue()

    def causes(self, *entries):
        """Write a cause for each (commit, its other lines)."""
        path = self.root / "causes.toml"
        path.write_text(
            "".join(f'[[failure]]\ncommit = "{c}"\n{text}\n' for c, text in entries)
        )
        return path

    def verify(self, reports, causes=None, *more):
        args = [a for report in reports for a in ("--report", report)]
        if causes:
            args += ["--explained", causes]
        return self.release("verify", *args, *more)

    def refused(self, reason, reports, causes=None, *more, status=1):
        done, output = self.verify(reports, causes, *more)
        self.assertEqual(done, status, output)
        self.assertIn(reason, output)
        self.assertNotIn("PASSED:", output)
        return output

    def pair(self):
        """A report whose main failed with what builds on it, one of a later commit that passed, and the cause."""
        reports = [self.qualify("one", self.FAILED)]
        self.commit(harness="fixed")
        reports.append(self.qualify("two", status=0))
        self.tag()
        cause = self.CAUSE + 'covers = ["load", "again"]\n'
        return reports, self.causes((self.first, cause))

    def test_each_result_passed_once_and_each_failure_has_a_cause(self):
        reports, causes = self.pair()
        status, output = self.verify(reports, causes)
        self.assertEqual(status, 0, output)
        self.assertIn(f"{self.root}/one: 6 of 9 results passed, at {self.first}", output)  # fmt: skip
        self.assertIn(f"{self.root}/two: 9 of 9 results passed", output)
        for result, change in self.FAILED.items():
            self.assertIn(f"  FAILED {' '.join(result)}: {change['problems']}", output)
        self.assertIn("    Cause: A raider fled.", output)
        self.assertEqual(output.count("    Cause, as for main: A raider fled."), 2)
        self.assertIn("by 2 report(s) together, with 3 explained failure(s).", output)
        self.assertNotIn("No report is of the tagged commit", output)
        # The passing report still stands alone, but needs the file for the other's failures.
        self.assertEqual(self.verify(reports[1:])[0], 0)
        self.refused("isn't eligible to publish", reports[:1])
        output = self.refused("no cause; give it with --explained", reports)
        self.assertEqual(output.count("No cause given"), 3)
        self.assertIn("FAILED: 3 problem(s); don't publish Example-1.0.0.zip", output)
        # The tag can move on while the mod stays the same.
        self.commit(harness="other checks")
        self.tag()
        status, output = self.verify(reports, causes)
        self.assertEqual(status, 0, output)
        self.assertIn("No report is of the tagged commit: run release check --commit v1.0.0", output)  # fmt: skip

    def test_a_cause_does_not_replace_a_passed_result(self):
        reports, causes = self.pair()
        output = self.refused("no report has a passed result for first core main", reports[:1], causes)  # fmt: skip
        self.assertIn("FAILED: 3 problem(s)", output)
        # Two runs can fail the same way. Neither shows that it passes.
        again = self.qualify("three", {("first", "core", "main"): {"problems": "x"}})
        head = git(self.repo, "rev-parse", "HEAD")
        both = self.causes((self.first, self.CAUSE + 'covers = ["load", "again"]\n'), (head, self.CAUSE))  # fmt: skip
        output = self.refused("no report has a passed result for first core main", [reports[0], again], both)  # fmt: skip
        self.assertIn("FAILED: 1 problem(s)", output)

    def test_tag_cannot_rename_the_qualified_download(self):
        reports, causes = self.pair()
        self.commit(
            settings=self.settings.replace('package = "Example"', 'package = "Renamed"')
        )
        self.tag()
        self.refused("the tagged settings require Renamed-1.0.0.zip", reports, causes)

    def test_shared_runner_needs_its_archived_mod_list(self):
        reports, causes = self.pair()
        path = reports[1].parent / "tests/first/results/mods.tsv"
        header, row = path.read_text().splitlines()
        path.unlink()
        self.refused("missing mods.tsv", reports, causes)
        self.refused("missing mods.tsv", reports[1:])
        path.write_text(header + "\n")
        self.refused("empty mod list in", reports, causes)
        conflict = row.replace("e" * 64, "f" * 64)
        path.write_text(f"{header}\n{row}\n{conflict}\n")
        self.refused("conflicting hashes for scenario.mod", reports, causes)

    def test_passes_in_a_failed_group_need_recorded_starts(self):
        reports, causes = self.pair()
        # Only the first report contributes the three passes in "first all".
        reports[1] = self.qualify("retry", (), "--only", "first", "--config", "core")
        status, output = self.verify(reports, causes)
        self.assertEqual(status, 0, output)
        path = reports[0].parent / "tests/first/results/processes.json"
        starts = json.loads(path.read_text())
        report = json.loads(reports[0].read_text())
        for recorded in ([], starts[:-1], starts[:3] + starts[3:][::-1]):
            with self.subTest(starts=recorded):
                path.write_text(json.dumps(recorded))
                report["tests"]["first"]["processes"] = len(recorded)
                reports[0].write_text(json.dumps(report))
                self.refused("processes disagree with outcomes", reports, causes)

    def test_only_a_result_that_builds_on_the_failure_is_covered(self):
        reports, causes = self.pair()
        other = dict(self.FAILED)
        other["first", "core", "load"] = {"problems": "RESULT FAIL checks=9 failed=1"}
        git(self.repo, "checkout", "--quiet", "--detach", self.first)
        reports[0] = self.qualify("own", other)
        output = self.refused("covers it by main, but it doesn't say that it builds on that one", reports, causes)  # fmt: skip
        self.assertIn("own: first core load failed", output)
        # `again` builds on `load`, which has no cause, not on `main`.
        self.assertIn("own: first core again failed", output)
        causes.write_text(causes.read_text().replace('covers = ["load", "again"]', ""))
        self.refused("first core load failed, with no cause in", reports, causes)
        # A scenario that needs its parent to pass never starts.
        other["first", "core", "load"] = {"problems": "needs main to pass", "checks": "", "mods": ""}  # fmt: skip
        reports[0] = self.qualify("needs", other)
        causes = self.causes((self.first, self.CAUSE + 'covers = ["load", "again"]\n'))
        status, output = self.verify(reports, causes)
        self.assertEqual(status, 0, output)

    def test_a_second_failure_of_the_same_commit_needs_its_own_cause(self):
        only = {("first", "core", "main"): {"problems": "RESULT FAIL"}}
        reports = [self.qualify("one", only), self.qualify("two", only)]
        reports.append(self.qualify("three", status=0))
        for number, path in enumerate(reports):
            data = json.loads(path.read_text())
            data["created"] = f"2026-12-24T0{number}:00:00+00:00"
            path.write_text(json.dumps(data))
        self.tag()
        causes = self.causes((self.first, self.CAUSE))
        output = self.refused('Add created = "2026-12-24T01:00:00+00:00"', reports, causes)  # fmt: skip
        self.assertEqual(output.count("No cause given"), 2)
        dated = [
            (self.first, self.CAUSE + f'created = "2026-12-24T0{n}:00:00+00:00"\n')
            for n in range(2)
        ]
        self.refused("two: first core main failed", reports, self.causes(dated[0]))
        status, output = self.verify(reports, self.causes(*dated))
        self.assertEqual(status, 0, output)
        # With only one of the failures the cause is clear without a date.
        status, output = self.verify(reports[1:], self.causes((self.first, self.CAUSE)))
        self.assertEqual(status, 0, output)

    def test_partial_runs_add_up(self):
        """A failed group or configuration can be run again alone."""
        first = {("second", "core", "main"): {"problems": "RESULT FAIL"}, **self.FAILED}
        one = self.qualify("one", first)
        self.commit(harness="fixed")
        head = git(self.repo, "rev-parse", "HEAD")
        two = self.qualify("two", (), "--only", "second")
        three = self.qualify("three", (), "--only", "first", "--config", "core")
        self.tag()
        self.assertEqual(
            json.loads(two.read_text())["not_eligible_because"],
            ["these test groups didn't run: first"],
        )
        data = json.loads(three.read_text())
        self.assertEqual(data["tests"]["first"]["configs"], ["core"])
        self.assertEqual(
            data["not_eligible_because"],
            [
                "these test groups didn't run: second",
                "these configurations didn't run: first all",
            ],
        )
        causes = self.causes(
            (self.first, self.CAUSE + 'covers = ["load", "again"]\n'),
            (self.first, self.CAUSE.replace("first", "second")),
        )
        status, output = self.verify([one, two, three], causes)
        self.assertEqual(status, 0, output)
        self.assertIn(f"{self.root}/three: 3 of 3 results passed, at {head}", output)
        output = self.refused("no report has a passed result for second core main", [one, three], causes)  # fmt: skip
        self.assertNotIn("first", output.partition("PROBLEM")[2])
        self.refused("no report has a passed result for first all main", [two, three])

    def test_what_no_cause_excuses(self):
        reports, _ = self.pair()
        main = ("first", "core", "main")
        cause = self.CAUSE + 'covers = ["load", "again"]\n'
        git(self.repo, "checkout", "--quiet", "--detach", self.first)
        fail = {"problems": "RESULT FAIL"}
        mods = "ludeon.rimworld,someone.example"
        for number, (results, stand_in, reason) in enumerate((
            ({}, {"exit": 1}, "first: the test runner exited with 1, with 0 failed result(s)"),
            ({main: fail}, {"exit": 0}, "first: the test runner exited with 0, with 1 failed result(s)"),
            ({main: fail}, {"exit": 2}, "first: the test runner exited with 2, as it couldn't run the tests"),
            ({main: fail}, {"exit": 7}, "first: the test runner exited with 7"),
            ({main: fail | {"skipped": "the Royalty checks;odd"}}, {}, "skipped 'odd', which tests.skips doesn't list"),
            ({("first", "all", "main"): fail | {"skipped": "the Royalty checks"}}, {}, "which should have run"),
            ({main: fail | {"early": "2"}}, {}, "the engine logged 2 error(s) before the game started"),
            ({main: fail | {"mods": mods + ",odd.mod"}}, {}, "first: core main ran with other mods or files than planned"),
            ({main: fail | {"mods": "ludeon.rimworld"}}, {}, "core main ran with other mods or files than planned"),
            ({main: {"problems": "active mods a, expected b"}}, {}, "core main ran with other mods or files"),
            ({main: {"problems": "x; unexpected mod load order: b,a"}}, {}, "core main ran with other mods or files"),
            ({main: {"problems": "Example was loaded from /a, expected /b"}}, {}, "core main ran with other mods"),
            ({main: {"problems": "package copy changed before launch"}}, {}, "core main ran with other mods or files"),
            ({main: fail}, {"log": "The package copy changed after the last launch"}, "the package copy changed during the run"),
            ({main: fail}, {"log": "Traceback (most recent call last):"}, "the test runner ended in an error"),
            ({main: fail}, {"changed": "changed during the run"}, "Scenario.Mod changed during the run"),
            ({main: {"outcome": "SKIPPED"}}, {}, "first: core main SKIPPED"),
            ({main: {"outcome": "NOT RUN", "problems": "limit"}}, {}, "first: core main NOT RUN: limit"),
        )):  # fmt: skip
            with self.subTest(reason=reason):
                bad = self.qualify(f"bad{number}", results, **stand_in)
                self.refused(
                    reason, [bad, reports[1]], self.causes((self.first, cause))
                )

    def test_runs_that_stopped_early_or_left_out_the_game(self):
        reports, causes = self.pair()
        passed = reports[1]
        no_game = self.qualify("no-game", (), "--no-game")
        self.refused("--no-game left out the in-game tests", [no_game, passed])
        original = self.run_group

        def changed(tests, source, group, *rest):
            if group.name == "second":
                (self.mod / "About/New.xml").write_text("new")
            return original(tests, source, group, *rest)

        def stopped(*_):
            raise KeyboardInterrupt

        def updated(*args):
            self.environment["steam_build"] = "12"
            return original(*args)

        def broken(*_):
            raise release.Failure("no results")

        for number, (run_group, status, reason) in enumerate((
            (stopped, 130, "the run was stopped before it ended"),
            (broken, 1, "first: no results"),
            (changed, 1, "second: Some Mod changed on disk during the run"),
            (updated, 1, "the game, Harmony or the tools changed during the run"),
        )):  # fmt: skip
            with self.subTest(reason=reason):
                with patch.object(release, "run_group", run_group):
                    bad = self.qualify(f"bad{number}", status=status)
                self.refused(reason, [bad, passed], causes)
        # The checks before the tests failed, so there is no download to compare.
        self.commit(about=ABOUT.format(version="1.0.1"))
        bad = self.qualify("bad")
        self.refused("names no tag", [bad, passed], status=2)

    def test_what_must_match_across_the_reports(self):
        reports, causes = self.pair()
        self.commit(harness="again")
        self.tag()
        environment = json.loads(json.dumps(self.environment))
        for number, (change, reason) in enumerate((
            ({"game_version": "1.7.2"}, "the game's version differs: 1.7.1 in"),
            ({"steam_build": "12"}, "the Steam build differs: 11 in"),
            ({"harmony_version": None}, "Harmony's version differs: 3.0 in"),
            ({"sha256": {**environment["sha256"], "0Harmony.dll": "0" * 64}}, "0Harmony.dll's SHA-256 differs"),
            ({"sha256": {"Assembly-CSharp.dll": "c" * 64}}, "0Harmony.dll's SHA-256 differs"),
            ({"sha256": None}, "it doesn't record the game and Harmony it ran with"),
        )):  # fmt: skip
            with self.subTest(reason=reason):
                self.environment = {**environment, **change}
                other = self.qualify(f"game{number}", status=0)
                self.refused(reason, [reports[0], other], causes)
        self.environment = {**environment, "python": "3.15.0"}
        self.assertEqual(
            self.verify([reports[0], self.qualify("python", status=0)], causes)[0], 0
        )
        other = self.qualify("scenario", status=0, digest="f" * 64)
        self.refused("the files of scenario.mod differ between", [reports[0], other], causes)  # fmt: skip
        (self.mod / "About/New.xml").write_text("new")
        other = self.qualify("updated", status=0)
        self.refused("second: the files of some.mod differ between", [reports[0], other], causes)  # fmt: skip

    def test_only_the_test_runner_must_be_the_same_tool(self):
        reports, causes = self.pair()
        for name, status in (("Release/release.py", 0), ("InGame/runner.py", 1)):
            with self.subTest(name=name):
                self.tools[name] = "9" * 64
                self.revision = "2" * 40
                self.commit(pin=release.fingerprint())
                self.tag()
                other = self.qualify(f"tools{status}", status=0)
                done, output = self.verify([reports[0], other], causes)
                self.assertEqual(done, status, output)
        self.assertIn("the test runner's InGame/runner.py differs", output)
        self.assertNotIn("the tools in the report don't match", output)
        # Each report's tools must be those its own commit pins.
        data = json.loads(other.read_text())
        data["tool_sha256"]["InGame/runner.py"] = "a" * 64
        other.write_text(json.dumps(data))
        self.refused("tools1: the tools in the report don't match", [reports[0], other], causes)  # fmt: skip

    def test_the_mod_and_the_history_must_be_those_of_the_tag(self):
        reports, causes = self.pair()
        head = git(self.repo, "rev-parse", "HEAD")
        self.commit(about=ABOUT.format(version="1.0.0").replace("An example", "New"))
        self.tag()
        output = self.refused("the mod's files at v1.0.0 aren't those in the download", reports, causes)  # fmt: skip
        self.assertIn("FAILED: 1 problem(s)", output)
        newer = self.qualify("newer", status=0)
        output = self.refused("the ZIP's SHA-256 differs", [reports[0], newer], causes)
        self.assertIn("the inventory's SHA-256 differs", output)
        git(self.repo, "checkout", "--quiet", "--detach", self.first)
        self.commit(harness="another branch")
        self.tag()
        self.refused(f"two: its commit isn't in the history of v1.0.0, at {git(self.repo, 'rev-parse', 'HEAD')}", reports, causes)  # fmt: skip
        git(self.repo, "checkout", "--quiet", "--detach", head)
        self.tag("-m", "x", "-a")
        self.assertEqual(self.verify(reports, causes)[0], 0)
        git(self.repo, "tag", "-d", "v1.0.0")
        self.refused("there is no tag v1.0.0", reports, causes, status=2)
        git(self.repo, "tag", "v1.0.0")
        self.refused("the tag v1.0.0 is a lightweight one", reports, causes)

    def test_the_tagged_settings_decide_which_results_count(self):
        reports, causes = self.pair()
        mods = 'mods = [{ workshop_id = "111", package_id = "Some.Mod", name = "Some Mod" }]'
        for change, reason in (
            (('"again"]', '"again", "new"]'), "no report has a passed result for second core new"),
            (('configs = ["core"]\nmods', 'configs = ["core", "all"]\nmods'), "no report has a passed result for second all load"),
            ((mods, ""), "doesn't count by the settings at v1.0.0: the group had other mods"),
            (('"{python}", "-I", "{common}/run.py", "game"', '"bash", "Tests/run.sh"'), "another test runner ran it"),
            (("scenarios =", 'without_mod = ["load"]\nscenarios ='), "with the mod, someone.Example, loaded, where tests.without_mod"),
        ):  # fmt: skip
            with self.subTest(reason=reason):
                self.assertIn(change[0], self.settings)
                self.commit(settings=self.settings.replace(*change))
                self.tag()
                self.refused(reason, reports, causes)
        # A result the tag no longer asks for isn't missed, but its failure still needs a cause.
        self.commit(settings=self.settings.replace('"load", "again"]', '"load"]'))
        self.tag()
        self.assertEqual(self.verify(reports, causes)[0], 0)
        self.refused("first core again failed", reports, self.causes((self.first, self.CAUSE)))  # fmt: skip
        self.commit(pin="")
        git(self.repo, "rm", "--quiet", release.LOCK)
        git(self.repo, "commit", "--quiet", "-m", "No pin")
        self.tag()
        self.refused(f"the tagged commit has no {release.LOCK} pin", reports, causes)

    def test_a_report_changed_by_hand(self):
        reports, causes = self.pair()
        original = json.loads(reports[0].read_text())

        def entry(**changes):
            tests = json.loads(json.dumps(original["tests"]))
            tests["first"] |= changes
            return {"tests": tests}

        for change, reason, status in (
            ({"snapshot": True}, "it qualified a snapshot", 1),
            ({"commit": "HEAD"}, "does not name a full mod commit", 2),
            ({"tag": "v2.0.0"}, "the reports are for different tags: v2.0.0, v1.0.0", 2),
            ({"tag": ["v1.0.0"]}, "names no tag", 2),
            ({"version": "1.0.1"}, "its version is '1.0.1', but modVersion is 1.0.0", 1),
            ({"workshop_id": "1"}, "the report's Workshop item, 1, isn't the one", 1),
            ({"manual_checks": ["Other."]}, "the report's manual checks differ", 1),
            ({"package": {**original["package"], "zip_sha256": "0" * 64}}, "isn't the ZIP the report records", 1),
            ({"environment": None}, "doesn't record the game and Harmony", 1),
            ({"tool_sha256": None}, "doesn't record the tool that qualified", 1),
            ({"eligible": True}, "eligibility disagrees with its problems", 1),
            ({"problems": []}, "eligibility disagrees with its problems", 1),
            ({"problems": None}, "doesn't say what kept it from being eligible", 1),
            ({"not_eligible_because": []}, "eligibility disagrees with its problems", 1),
            ({"tests": None}, "the report has other test groups than its commit", 1),
            ({"tests": {"odd": {}}}, "the report has other test groups than its commit", 1),
            ({"tests": {"first": None}}, "first: malformed group in the report", 1),
            (entry(configs=["all", "core"]), "first: malformed group in the report", 1),
            (entry(configs=["core"]), "a result for all main, which this group doesn't run", 1),
            (entry(evidence="tests/second"), "first: malformed group in the report", 1),
            (entry(mods=[{"package_id": "a.b"}]), "first: ", 1),
            (entry(exit=None, problems=[]), "first: the test runner didn't run its tests", 1),
            (entry(exit=True), "first: ", 1),
            (entry(runs=[]), "first: archived results disagree with the report", 1),
            (entry(processes=1), "first: archived processes disagree with the report", 1),
            (entry(problems=["first: odd"]), "first: odd", 1),
        ):  # fmt: skip
            with self.subTest(change=change):
                reports[0].write_text(json.dumps({**original, **change}))
                output = self.refused(reason, reports, causes, status=status)
                self.assertNotIn("Traceback", output)
        reports[0].write_text(json.dumps(original))
        self.assertEqual(self.verify(reports, causes)[0], 0)
        copy = self.root / "copy"
        shutil.copytree(reports[1].parent, copy)
        for again in (reports[1], copy / release.REPORT):
            self.refused("the same report is given twice", [*reports, again], causes, status=2)  # fmt: skip
        (reports[1].parent / "Example-1.0.0.zip").write_bytes(b"other")
        self.refused("two: Example-1.0.0.zip isn't the ZIP the report records", reports, causes)  # fmt: skip
        results = reports[0].parent / "tests/first"
        (results / "run.txt").unlink()
        self.refused("can't read the runner's output", reports, causes, status=2)

    def test_the_causes_file(self):
        reports, causes = self.pair()
        good = causes.read_text()
        for text, reason in (
            ("[[failure", "causes.toml: "),
            ("[failure]\n", "give each cause in a [[failure]] table"),
            ("note = 1\n" + good, "give each cause in a [[failure]] table"),
            (good + 'why = "x"\n', "[[failure]] 1 has unknown settings: why"),
            (good.replace('"A raider fled."', '" "'), "[[failure]] 1 needs cause, as text"),
            (good.replace('scenario = "main"\n', ""), "[[failure]] 1 needs scenario, as text"),
            (good.replace(self.first, self.first[:12]), "commit must be the report's full commit"),
            (good.replace('["load", "again"]', '"load"'), "covers must be a list of scenarios"),
            (good + "created = 2026-12-24\n", "[[failure]] 1 needs created, as text"),
        ):  # fmt: skip
            with self.subTest(reason=reason):
                causes.write_text(text)
                self.refused(reason, reports, causes, status=2)
        self.refused("can't read the causes", reports, self.root / "none", status=2)
        guide = (HERE / "RELEASE.md").read_text().partition("### Several reports")[2]
        causes.write_text(guide.split("```toml\n", 1)[1].split("```", 1)[0])
        (example,) = release.load_causes(causes)
        self.assertEqual(example.covers, ("load", "remove"))
        # A cause for nothing here may belong to a report left out, so it's only mentioned.
        extra = self.CAUSE.replace("main", "load").replace("core", "all")
        causes = self.causes((self.first, self.CAUSE + 'covers = ["load", "again"]\n'), (self.first, extra))  # fmt: skip
        status, output = self.verify(reports, causes)
        self.assertEqual(status, 0, output)
        self.assertIn(f"gives a cause for first all load at {self.first}, which matches no failure here", output)  # fmt: skip
        causes.write_text("")
        self.assertEqual(self.verify(reports[1:], causes)[0], 0)

    def test_the_folder_to_upload(self):
        reports, causes = self.pair()
        staging = self.root / "staging"
        shutil.copytree(reports[0].parent / "extracted/Example", staging)
        status, output = self.verify(reports, causes, "--staging", staging)
        self.assertEqual(status, 0, output)
        self.assertNotIn("run verify again with --staging", output)
        (staging / "Extra.txt").write_text("x")
        self.refused("Extra.txt", reports, causes, "--staging", staging)

    def test_the_dll_must_come_from_the_tagged_source(self):
        reports, causes = self.pair()
        with patch.object(release, "source_problems", return_value=["another DLL"]):
            self.refused("PROBLEM another DLL", reports, causes)
        settings = config()
        self.assertIsNotNone(settings.build)
        source = self.repo / "Source/Example/Example.cs"
        source.parent.mkdir(parents=True)
        source.write_text("one")
        one = self.commit()
        source.write_text("two")
        two = self.commit()
        source.with_name("Other.cs").write_text("three")
        three = self.commit()

        def problems(*commits):
            items = [release.Evidence(self.root, {}, c, settings) for c in commits]
            return release.source_problems(self.repo, settings, items, two, "v1.0.0")

        self.assertEqual(problems(one, two), [])
        self.assertIn("none of them built the DLL from it", problems(one, three)[0])
        no_build = dataclasses.replace(settings, build=None)
        self.assertEqual(release.source_problems(self.repo, no_build, [], two, "v"), [])

    def test_configurations_to_run_again(self):
        for args, reason in (
            (("--config", "odd"), "no chosen group runs the configuration odd"),
            (("--only", "second", "--config", "all"), "second runs core"),
            (("--only", "first", "--only", "second", "--config", "all"), "second runs core, not all"),
        ):  # fmt: skip
            with self.subTest(args=args):
                out = self.root / "rejected"
                shutil.rmtree(out, ignore_errors=True)
                status, output = self.release("qualify", "--out", out, *args)
                self.assertEqual(status, 2, output)
                self.assertIn(reason, output)
                self.assertFalse((out / release.REPORT).exists())
        data = json.loads(self.qualify("all", (), "--config", "all").read_text())
        self.assertEqual(list(data["tests"]), ["first"])
        data = json.loads(self.qualify("both", (), "--config", "all", "--config", "core", status=0).read_text())  # fmt: skip
        self.assertTrue(data["eligible"])
        self.assertEqual(data["tests"]["first"]["configs"], ["core", "all"])


class Snapshot(unittest.TestCase):
    def test_a_snapshot_preserves_links_instead_of_packaging_their_targets(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            repo.mkdir()
            repository(repo, {"original": b"contents"})
            (repo / "link").symlink_to("original")
            source = release.snapshot(repo, Path(temp) / "copy")
            self.assertEqual(os.readlink(source.dir / "link"), "original")
            self.assertTrue(
                git(source.dir, "ls-tree", source.commit, "link").startswith("120000 ")
            )
            self.assertEqual(git(source.dir, "show", "HEAD:link"), "original")

    def test_a_snapshot_has_new_files_and_not_ignored_ones(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            repo.mkdir()
            repository(
                repo, {".gitignore": b"*.log\n", "a.txt": b"a", "gone.txt": b"g"}
            )
            (repo / "a.txt").write_text("changed")
            (repo / "new.txt").write_text("new")
            (repo / "debug.log").write_text("ignored")
            (repo / "gone.txt").unlink()
            source = release.snapshot(repo, Path(temp) / "copy")
            listed = git(source.dir, "ls-files").splitlines()
            self.assertEqual(sorted(listed), [".gitignore", "a.txt", "new.txt"])
            self.assertEqual((source.dir / "a.txt").read_text(), "changed")
            self.assertTrue(source.snapshot)

    def test_a_committed_file_gitignore_matches_and_a_repository_inside(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            repo.mkdir()
            repository(
                repo, {"a.txt": b"a", "kept.log": b"committed before it was ignored"}
            )
            (repo / ".gitignore").write_text("*.log\n")
            inner = repo / "inner"
            inner.mkdir()
            git(inner, "init", "--quiet")
            (inner / "b.txt").write_text("b")
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                source = release.snapshot(repo, Path(temp) / "copy")
            self.assertEqual(sorted(git(source.dir, "ls-files").splitlines()), [".gitignore", "a.txt", "kept.log"])  # fmt: skip
            self.assertIn("inner is a git repository of its own", printed.getvalue())


class GameEnvironment(unittest.TestCase):
    def test_files_that_can_t_be_read(self):
        with tempfile.TemporaryDirectory() as temp:
            game, harmony = Path(temp) / "RimWorld", Path(temp) / "Harmony"
            (harmony / "About").mkdir(parents=True)
            (game / "RimWorld.app").mkdir(parents=True)
            (game / "RimWorld.app/Version.txt").write_text("")
            (harmony / "About/About.xml").write_text("<ModMetaData>")
            found = release.game_environment(game, harmony, temp)
            self.assertEqual(
                (found["game_version"], found["harmony_version"]), (None, None)
            )

    def test_the_version_from_the_app(self):
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp) / "steamapps/common/RimWorld"
            (game / "RimWorld.app").mkdir(parents=True)
            (game / "RimWorld.app/Version.txt").write_text("1.7.5041 rev1065\r\n")
            (game / "Version.txt").write_text(
                "1.7.5028 rev893\r\n"
            )  # what earlier 1.7 builds left
            (Path(temp) / "steamapps/appmanifest_294100.acf").write_text(
                '"AppState"\n{\n\t"buildid"\t\t"27448281"\n}\n'
            )
            found = release.game_environment(game, Path(temp) / "Harmony", temp)
            self.assertEqual(
                (found["game_version"], found["steam_build"]),
                ("1.7.5041 rev1065", "27448281"),
            )

    def test_group_requires_the_installed_package_id_ignoring_case(self):
        group = config().tests.groups[1]
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "1874644848"
            about = folder / "About/About.xml"
            found, problems = release.group_mods(group, temp)
            self.assertEqual(found, [])
            self.assertIn(f"Character Editor isn't in {folder}", problems[0])
            about.parent.mkdir(parents=True)
            for pid, reason in (
                ("", "gives packageId ''"),
                ("other.mod", "is 'other.mod', not void.CharacterEditor"),
            ):
                with self.subTest(pid=pid):
                    about.write_text(
                        f"<ModMetaData><packageId>{pid}</packageId></ModMetaData>"
                    )
                    found, problems = release.group_mods(group, temp)
                    self.assertEqual(found, [])
                    self.assertIn(reason, problems[0])
            about.write_text(
                "<ModMetaData><packageId>VOID.charactereditor</packageId></ModMetaData>"
            )
            found, problems = release.group_mods(group, temp)
            self.assertEqual(problems, [])
            self.assertEqual([mod["folder"] for mod in found], [str(folder)])

    def test_a_group_s_mod_with_malformed_about_xml(self):
        group = config().tests.groups[1]
        with tempfile.TemporaryDirectory() as temp:
            about = Path(temp) / "1874644848/About/About.xml"
            about.parent.mkdir(parents=True)
            about.write_text("<ModMetaData>")
            found, problems = release.group_mods(group, temp)
            self.assertEqual(
                (found, problems),
                ([], [f"character-editor: {about} isn't well-formed XML"]),
            )
            # A package ID with spaces around it, which the game doesn't take, though it is the mod's.
            about.write_text("<ModMetaData><packageId> void.CharacterEditor </packageId></ModMetaData>")  # fmt: skip
            found, problems = release.group_mods(group, temp)
            self.assertEqual(
                (found, problems),
                ([], [f"character-editor: {about} gives packageId ' void.CharacterEditor ', which the game doesn't take: it must be 2 to 60 letters, digits and dots, with nothing around them"]),
            )  # fmt: skip


if __name__ == "__main__":
    unittest.main()
