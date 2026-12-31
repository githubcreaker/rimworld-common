"""Tests for workshop.py, with neither Steam nor the game: a fake Steam library and folders made for each test stand in
for them. From the repository root: `python3 -m unittest discover -s Tests/Release`"""

import contextlib
import ctypes
import errno
import io
import itertools
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import typing
import unittest
from pathlib import Path
from unittest import mock

import release
import workshop
from release import Failure

HERE = Path(__file__).resolve().parent

SETTINGS = """
[mod]
folder = "Example"
package = "Example"
package_id = "someone.Example"
files = ["About/About.xml"]

[tests]
runner = ["bash", "Tests/run.sh"]
scenarios = ["main"]
runner_mods = ["test.harness"]
base_mods = [
    { workshop_id = "2009463077", package_id = "brrainz.harmony", name = "Harmony" },
]
tested_mods = "Tests/tested-mods.tsv"

[tests.configs]
core = []
Royalty = ["Royalty"]

# The groups: this comment is the section's own.
[[tests.groups]]
name = "first"
configs = ["core"]
mods = [
    { workshop_id = "111", package_id = "Some.Mod", name = "Some Mod" },
]

[[tests.groups]]
name = "baseline"
configs = ["core", "Royalty"]

# Two mods, one needing the other.
[[tests.groups]]
name = "pair"
configs = ["core"]
mods = [
    { workshop_id = "111", package_id = "Some.Mod", name = "Some Mod" },
    { workshop_id = "222", package_id = "Other.Mod", name = "Other Mod" },
]

[[tests.groups]]
name = "last"
configs = ["Royalty"]
mods = [
    { workshop_id = "333", package_id = "Last.Mod", name = "Last Mod" },
]
"""

ACF = """"AppWorkshop"
{
\t"appid"\t\t"294100"
\t"WorkshopItemsInstalled"
\t{
\t\t"111"
\t\t{
\t\t\t"size"\t\t"10"
\t\t\t"timeupdated"\t\t"1765990500"
\t\t\t"manifest"\t\t"42"
\t\t}
\t\t"222"
\t\t{
\t\t\t"manifest"\t\t"7"
\t\t}
\t}
\t"WorkshopItemDetails"
\t{
\t\t"111"
\t\t{
\t\t\t"manifest"\t\t"42"
\t\t\t"timeupdated"\t\t"1765990500"
\t\t\t"latest_manifest"\t\t"43"
\t\t}
\t\t"222"
\t\t{
\t\t\t"latest_manifest"\t\t"7"
\t\t}
\t}
}
"""

GAME_ACF = """"AppState"
{
\t"appid"\t\t"294100"
\t"buildid"\t\t"27448281"
\t"LastUpdated"\t\t"1765916040"
}
"""


def about(package_id, version="1.0", dependencies="", by_version="", supported=()):
    versions = "".join(f"<li>{v}</li>" for v in supported)
    return (
        f"<?xml version='1.0' encoding='utf-8'?>\n<ModMetaData><name>{package_id} by name</name>"
        f"<packageId>{package_id}</packageId><modVersion>{version}</modVersion>"
        f"<supportedVersions>{versions}</supportedVersions>"
        f"<modDependencies>{dependencies}</modDependencies>{by_version}</ModMetaData>"
    )


def needs(package_id, url="", alternatives=(), name=None, download=True):
    """A dependency, with a Workshop link where `url` gives one, else a download link, which the game wants one of."""
    alt = "".join(f"<li>{a}</li>" for a in alternatives)
    alt = f"<alternativePackageIds>{alt}</alternativePackageIds>" if alt else ""
    if url:
        link = f"<steamWorkshopUrl>{url}</steamWorkshopUrl>"
    else:
        link = (
            f"<downloadUrl>https://example.com/{package_id}</downloadUrl>"
            if download
            else ""
        )
    name = f"{package_id} by name" if name is None else name
    return f"<li><packageId>{package_id}</packageId><displayName>{name}</displayName>{alt}{link}</li>"


def write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


class Steamless(unittest.TestCase):
    """A Steam library, a game and a repository, in a folder of their own."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name).resolve()
        steamapps = self.dir / "steamapps"
        self.rimworld = steamapps / "common/RimWorld"
        write(self.rimworld / "RimWorld.app/Version.txt", "1.7.5041 rev1065\r\nmore\n")
        write(self.rimworld / "RimWorld.app/Contents/MacOS/Assembly-CSharp.dll", b"dll")
        write(steamapps / "appmanifest_294100.acf", GAME_ACF)
        self.workshop = steamapps / "workshop/content/294100"
        write(steamapps / "workshop/appworkshop_294100.acf", ACF)
        write(self.workshop / "111/About/About.xml", about("Some.Mod"))
        write(
            self.workshop / "222/About/About.xml",
            about("Other.Mod", "2.0", needs("Some.Mod")),
        )
        write(
            self.workshop / "2009463077/About/About.xml",
            about("brrainz.harmony", "3.0"),
        )
        self.place = workshop.places({"RIMWORLD_DIR": str(self.rimworld)})
        self.root = self.dir / "repo"
        self.proj = self.project(SETTINGS)

    def project(self, text):
        write(self.root / "Tests/Release/release.toml", text)
        return workshop.Project(
            self.root, "Tests/Release/release.toml", text, release.load_config(text)
        )

    def quiet(self):
        return contextlib.redirect_stdout(io.StringIO())

    def output(self, function, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = function(*args)
        return result, out.getvalue()


class Records(unittest.TestCase):
    def test_items(self):
        record = workshop.parse_vdf(ACF)
        self.assertEqual(
            workshop.item_record(record, "111"),
            workshop.ItemRecord("42", "1765990500", "43"),
        )
        self.assertEqual(
            workshop.item_record(record, "222"), workshop.ItemRecord("7", None, "7")
        )
        self.assertEqual(workshop.item_record(record, "333"), workshop.ItemRecord())
        self.assertEqual(workshop.item_record({}, "111"), workshop.ItemRecord())

    def test_escapes_and_repeated_keys(self):
        self.assertEqual(
            workshop.parse_vdf(r'"a" { "b" "x\"y\\z" "b" "2" }'), {"a": {"b": "2"}}
        )
        self.assertEqual(workshop.parse_vdf(r'"b" "x\"y\\z"'), {"b": 'x"y\\z'})

    def test_broken_records_tell_nothing(self):
        with self.assertRaises(ValueError):
            workshop.parse_vdf("}")
        with self.assertRaises(ValueError):
            workshop.parse_vdf("{")
        self.assertEqual(workshop.read_vdf("/nonexistent/record.acf"), {})

    def test_utc_time(self):
        self.assertEqual(workshop.utc_time("0"), "1970-01-01 00:00")
        self.assertEqual(workshop.utc_time("1765990500"), "2025-12-17 16:55")
        for nothing in ("", None, "-1", "12a", "9" * 30, "9" * 5000):
            self.assertEqual(workshop.utc_time(nothing), "")


class Inventory(Steamless):
    HEADER = "workshop_id\tname\tpackage_id\tversion\tsteam_version\tupdated_utc\tsha256\tstatus"

    def setUp(self):
        super().setUp()
        self.enterContext(
            mock.patch.object(workshop, "places", return_value=self.place)
        )
        self.client = self.enterContext(mock.patch.object(workshop, "Steam"))
        self.steam = self.client.return_value.__enter__.return_value
        self.running = self.enterContext(
            mock.patch.object(workshop, "game_running", return_value=False)
        )
        self.enterContext(
            mock.patch.object(workshop, "project", side_effect=AssertionError)
        )
        self.cached = ACF.replace(
            '"latest_manifest"', '"subscribedby" "7654321" "latest_manifest"'
        )
        write(self.place.workshop_acf, self.cached)

    def inventory(self, *options, status=0):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            result, out = self.output(workshop.main, ["inventory", *options])
        self.assertEqual(result, status, err.getvalue())
        if not status:
            self.assertEqual(err.getvalue(), "")
        self.assertNotIn("7654321", out)
        if status == 2:
            self.assertEqual(out, "")
            return [], err.getvalue()
        header, *rows = out.splitlines()
        self.assertEqual(header, self.HEADER)
        fields = [row.split("\t") for row in rows]
        for row in fields:
            self.assertEqual(len(row), 8)
        return fields, err.getvalue()

    def test_live_uses_subscriptions_instead_of_folders_cached_items_or_test_groups(
        self,
    ):
        write(self.workshop / "9/About/About.xml", about("Some.Mod", "1.2.3"))
        write(
            self.workshop / "111/About/Manifest.xml",
            "<Manifest><version>wrong</version></Manifest>",
        )
        self.steam.subscriptions.return_value = {
            "111": workshop.ITEM_INSTALLED,
            "444": workshop.ITEM_INSTALLED,
            "9": workshop.ITEM_INSTALLED,
            "222": workshop.ITEM_DOWNLOADING,
        }
        rows, _ = self.inventory()
        self.assertEqual([row[0] for row in rows], ["9", "111", "222", "444"])
        self.assertEqual(
            rows[0][1:6], ["Some.Mod by name", "Some.Mod", "1.2.3", "", ""]
        )
        self.assertEqual(
            rows[1],
            [
                "111",
                "Some.Mod by name",
                "Some.Mod",
                "1.0",
                "42",
                "2025-12-17T16:55:00Z",
                workshop.folder_sum(self.workshop / "111"),
                "installed, update pending",
            ],
        )
        self.assertEqual(rows[2][1:], [""] * 6 + ["not installed, downloading"])
        self.assertEqual(rows[3][1:], [""] * 6 + ["missing folder"])
        self.assertEqual(self.steam.method_calls, [mock.call.subscriptions()])

    def test_live_does_not_fall_back_to_the_cache_on_error(self):
        self.client.return_value.__enter__.side_effect = Failure("Steam isn't running")
        _, err = self.inventory(status=2)
        self.assertIn("Steam isn't running", err)

    def test_a_running_game_stops_only_the_live_list_and_suggests_the_offline_one(self):
        self.running.return_value = True
        _, err = self.inventory(status=2)
        self.assertIn("RimWorld is running", err)
        self.assertIn("--offline", err)
        self.assertNotIn("unsubscribed", err)
        self.client.assert_not_called()
        rows, _ = self.inventory("--offline")
        self.assertEqual([row[0] for row in rows], ["111", "222"])

    def test_live_keeps_installation_and_update_state_without_a_steam_record(self):
        self.place.workshop_acf.unlink()
        self.steam.subscriptions.return_value = {
            "111": workshop.ITEM_INSTALLED | workshop.ITEM_NEEDS_UPDATE,
            "222": workshop.ITEM_INSTALLED | workshop.ITEM_DOWNLOAD_PENDING,
            "333": workshop.ITEM_DOWNLOAD_PENDING,
        }
        rows, _ = self.inventory()
        self.assertEqual(rows[0][4:6], ["", ""])
        self.assertEqual(rows[0][6], workshop.folder_sum(self.workshop / "111"))
        self.assertEqual(rows[0][-1], "installed, update pending")
        self.assertEqual(rows[1][-1], "installed, update pending")
        self.assertEqual(rows[2][6], "")
        self.assertIn("not installed", rows[2][-1])

    def test_no_subscriptions_is_a_header_only(self):
        self.steam.subscriptions.return_value = {}
        self.assertEqual(self.inventory(), ([], ""))
        write(
            self.place.workshop_acf,
            '"AppWorkshop" { "appid" "294100" "WorkshopItemDetails" {} }',
        )
        self.assertEqual(self.inventory("--offline"), ([], ""))

    def test_offline_uses_markers_and_keeps_pending_subscriptions(self):
        extra = """
        "5" { "subscribedby" "42" }
        "6" { "subscribedby" "0" }
        "7" { "manifest" "7" }
        """
        write(
            self.place.workshop_acf,
            self.cached.replace(
                '"WorkshopItemDetails"\n\t{', '"WorkshopItemDetails"\n\t{' + extra
            ),
        )
        rows, _ = self.inventory("--offline")
        self.client.assert_not_called()
        self.assertEqual([row[0] for row in rows], ["5", "111", "222"])
        self.assertEqual(rows[0][-1], "not installed")
        self.assertEqual(rows[2][3:6], ["2.0", "7", ""])

    def test_bad_cache_cannot_pass_for_an_empty_inventory(self):
        for text in (
            None,
            "garbage",
            self.cached.rstrip()[:-1],
            self.cached.replace("294100", "111"),
            self.cached.replace('"111"', '"../outside"'),
            self.cached.replace("7654321", "bad"),
            ACF,
            '"AppWorkshop" { "appid" }',
            # A marker with no value mustn't pass for an unsubscribed item.
            (
                '"AppWorkshop" { "appid" "294100" "WorkshopItemDetails"'
                ' { "5" { "subscribedby" } "6" { "subscribedby" "42" } } }'
            ),
        ):
            with self.subTest(text=text):
                if text is None:
                    self.place.workshop_acf.unlink()
                else:
                    write(self.place.workshop_acf, text)
                _, err = self.inventory("--offline", status=2)
                self.assertIn("appworkshop_294100.acf", err)
        self.client.assert_not_called()

    def test_missing_version_uses_manifest_but_never_the_supported_game_version(self):
        write(
            self.workshop / "111/About/About.xml",
            about("Some.Mod", " ", supported=["1.7"]),
        )
        write(
            self.workshop / "111/About/Manifest.xml",
            "<Manifest><version>2.3.4</version></Manifest>",
        )
        write(
            self.workshop / "222/About/About.xml",
            about("Other.Mod", "", supported=["1.7"]),
        )
        for other in ("broken", "<Package><version>9</version></Package>"):
            with self.subTest(manifest=other):
                write(self.workshop / "222/About/Manifest.xml", other)
                rows, _ = self.inventory("--offline")
                self.assertEqual([row[3] for row in rows], ["2.3.4", ""])
                self.assertEqual(rows[1][-1], "installed")

    def test_broken_about_still_has_a_hash_and_fields_cannot_add_rows_or_columns(self):
        write(self.workshop / "111/About/About.xml", "broken")
        write(self.workshop / "222/About/About.xml", about("Mód\t B", "2\n beta"))
        write(self.place.workshop_acf, self.cached.replace("1765990500", "9" * 100))
        rows, _ = self.inventory("--offline")
        self.assertEqual(rows[0][1:6], ["", "", "", "42", ""])
        self.assertEqual(rows[0][6], workshop.folder_sum(self.workshop / "111"))
        self.assertIn("invalid About.xml", rows[0][-1])
        self.assertEqual(rows[1][1:4], ["Mód B by name", "Mód B", "2 beta"])

    def test_hash_errors_are_reported_without_losing_the_next_item(self):
        folder = self.workshop / "111"
        original = workshop.folder_sum(folder)
        link = folder / "dangling"
        link.symlink_to(folder / "missing")
        rows, err = self.inventory("--offline", status=1)
        self.assertIn("111", err)
        self.assertIn("hash failed", rows[0][-1])
        self.assertEqual(rows[0][6], "")
        self.assertEqual(rows[1][6], workshop.folder_sum(self.workshop / "222"))
        self.assertEqual(workshop.folder_sum(folder), original)

    def test_an_unreadable_subfolder_cannot_silently_give_a_partial_hash(self):
        folder = self.workshop / "111"
        blocked = folder / "private"
        write(blocked / "Defs.xml", "unreadable")
        scan = os.scandir

        def restricted(path):
            if path == str(blocked):
                raise PermissionError("private folder")
            return scan(path)

        with mock.patch.object(os, "scandir", restricted):
            rows, err = self.inventory("--offline", status=1)
        self.assertIn("private folder", err)
        self.assertEqual(rows[0][6], "")
        self.assertEqual(rows[1][6], workshop.folder_sum(self.workshop / "222"))

    def test_command_works_from_a_directory_without_a_mod_and_honors_workshop_dir(self):
        command = [sys.executable, "-IB", str(HERE.parent / "run.py"), "workshop"]

        def invoke(*args):
            return subprocess.run(
                [*command, *args],
                cwd=self.dir,
                text=True,
                capture_output=True,
                timeout=20,
                check=False,
                env=dict(os.environ, WORKSHOP_DIR=str(self.workshop)),
            )

        result = invoke("inventory", "--offline")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[0], self.HEADER)
        self.assertIn(workshop.folder_sum(self.workshop / "111"), result.stdout)
        self.assertIn("inventory", invoke("--help").stdout)
        result = invoke("status")
        self.assertEqual(result.returncode, 2)
        self.assertIn("release.toml", result.stderr)


class FolderSum(unittest.TestCase):
    PIPELINE = (
        'cd "$1" && find -L . -type f ! -name .DS_Store ! -path ./About/PublishedFileId.txt -print0 |'
        " LC_ALL=C sort -z | xargs -0 shasum -a 256 | shasum -a 256 | cut -d ' ' -f 1"
    )

    def test_matches_the_shell_pipeline(self):
        with tempfile.TemporaryDirectory() as d:
            mod = Path(d) / "mod"
            for name, data in {
                "About/About.xml": b"<ModMetaData/>",
                "About/PublishedFileId.txt": b"1",
                "Defs/PublishedFileId.txt": b"2",
                ".DS_Store": b"x",
                "Defs/.DS_Store": b"y",
                "Defs/a b.xml": b"<Defs/>",
                "Défs/ü.xml": b"u",
                "Textures/x.png": bytes(range(256)),
                "back\\slash.txt": b"b",
                "Z": b"",
                "a": b"lower case after upper",
            }.items():
                write(mod / name, data)
            write(Path(d) / "elsewhere/linked.txt", b"through a link")
            (mod / "Linked").symlink_to(Path(d) / "elsewhere")
            (mod / "file-link").symlink_to(mod / "Z")
            (mod / "broken").symlink_to(Path(d) / "nowhere")
            expected = subprocess.run(
                ["bash", "-c", self.PIPELINE, "_", str(mod)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertRegex(expected, "^[0-9a-f]{64}$")
            self.assertEqual(workshop.folder_sum(mod), expected)
            (mod / "About/PublishedFileId.txt").write_bytes(b"another")
            self.assertEqual(workshop.folder_sum(mod), expected)
            (mod / "Z").write_bytes(b"changed")
            self.assertNotEqual(workshop.folder_sum(mod), expected)


class Lines(Steamless):
    def test_the_game(self):
        line, pending = workshop.game_line(self.place)
        self.assertEqual(
            line,
            (
                "ludeon.rimworld",
                "steam 294100",
                "1.7.5041 rev1065",
                "2025-12-16 20:14",
                "27448281",
                release.sha256(b"dll"),
            ),
        )
        self.assertFalse(pending)

    def test_a_game_outside_a_steam_library(self):
        place = workshop.places(
            {
                "RIMWORLD_DIR": str(self.dir / "elsewhere"),
                "WORKSHOP_DIR": str(self.workshop),
            }
        )
        self.assertIsNone(place.game_acf)
        self.assertEqual(
            place.workshop_acf, self.dir / "steamapps/workshop/appworkshop_294100.acf"
        )
        self.assertEqual(
            workshop.game_line(place)[0],
            ("ludeon.rimworld", "steam 294100", "", "", "", ""),
        )

    def test_a_workshop_item(self):
        line, pending = workshop.mod_line(self.place, "Some.Mod", self.workshop / "111")
        self.assertEqual(
            line,
            (
                "Some.Mod",
                "workshop 111",
                "1.0",
                "2025-12-17 16:55",
                "42",
                workshop.folder_sum(self.workshop / "111"),
            ),
        )
        self.assertTrue(
            pending, "Steam's record names a newer manifest than the one installed"
        )
        line, pending = workshop.mod_line(
            self.place, "Other.Mod", self.workshop / "222"
        )
        self.assertEqual(line[1:5], ("workshop 222", "2.0", "", "7"))
        self.assertFalse(pending)

    def test_through_a_link(self):
        (self.dir / "link").symlink_to(self.workshop / "111")
        line, _ = workshop.mod_line(self.place, "Some.Mod", self.dir / "link")
        self.assertEqual(line[1], "workshop 111")

    def test_a_mod_that_declares_an_encoding_python_can_t_read(self):
        xml = about("Local.Mod", "0.1")
        write(
            self.dir / "local/mod/About/About.xml",
            '<?xml version="1.0" encoding="gb2312"?>\n'
            + xml[xml.index("<ModMetaData>") :],
        )
        line, _ = workshop.mod_line(self.place, "Local.Mod", self.dir / "local/mod")
        self.assertEqual(line[2], "0.1")

    def test_lists_that_aren_t_utf8_are_named(self):
        path = self.dir / "tested-mods.tsv"
        path.write_bytes(workshop.MOD_HEADER.encode() + b"\nM\xfcller\n")
        start = len(workshop.MOD_HEADER) + 2
        with self.assertRaisesRegex(
            Failure, f"tested-mods.tsv: invalid UTF-8 at byte {start}$"
        ):
            workshop.read_rows(path, workshop.MOD_HEADER)

    def test_a_folder_elsewhere(self):
        write(self.dir / "local/mod/About/About.xml", about("Local.Mod", "0.1\t"))
        line, pending = workshop.mod_line(
            self.place, "Local.Mod", self.dir / "local/mod/"
        )
        self.assertEqual(
            line[:5], ("Local.Mod", f"folder {self.dir / 'local/mod'}", "0.1", "", "")
        )
        self.assertFalse(pending)
        write(self.workshop / "444/inner/About/About.xml", about("Inner.Mod"))
        self.assertTrue(
            workshop.mod_line(self.place, "Inner.Mod", self.workshop / "444/inner")[0][
                1
            ].startswith("folder ")
        )

    def test_not_installed(self):
        line, pending = workshop.mod_line(self.place, "Gone.Mod", self.workshop / "555")
        self.assertEqual(line, ("Gone.Mod", "workshop 555", "", "", "", ""))
        self.assertFalse(pending)


class Status(unittest.TestCase):
    GAME = (
        "ludeon.rimworld",
        "steam 294100",
        "1.7.5041 rev1065",
        "2026-12-16 20:14",
        "27448281",
        "g" * 64,
    )
    MOD = ("Some.Mod", "workshop 111", "1.0", "2026-01-01 00:00", "42", "a" * 64)
    TESTED = (GAME, MOD)

    def status(self, line, pending=False, rows=TESTED):
        return workshop.mod_status(tuple(line), pending, rows, "tested.tsv")

    def changed(self, line, **fields):
        names = workshop.MOD_FIELDS
        return tuple(
            fields.get(name, value) for name, value in zip(names, line, strict=True)
        )

    def test_as_tested(self):
        self.assertEqual(
            self.status(self.changed(self.MOD, package_id="some.mod")), "as tested"
        )
        self.assertEqual(
            self.status(self.changed(self.MOD, steam_version="")), "as tested"
        )
        self.assertEqual(
            self.status(self.changed(self.MOD, steam_version="43")),
            "as tested (Steam republished it with the same files)",
        )
        self.assertEqual(self.status(self.GAME), "as tested")

    def test_changed(self):
        self.assertEqual(
            self.status(
                self.changed(
                    self.MOD, version="1.1", updated="2026-02-01 00:00", sha256="b" * 64
                )
            ),
            "changed since tested: its files differ; version 1.0 when tested, 1.1 now; published on Steam 2026-02-01"
            " 00:00, the tested one 2026-01-01 00:00",
        )
        self.assertEqual(
            self.status(
                self.changed(self.MOD, version="", updated="", sha256="b" * 64)
            ),
            "changed since tested: its files differ; version 1.0 when tested, none now; published on Steam at an"
            " unknown time, the tested one 2026-01-01 00:00",
        )
        self.assertEqual(
            self.status(self.changed(self.GAME, steam_version="1")),
            "changed since tested: build 27448281 when tested, 1 now",
        )
        self.assertEqual(
            self.status(
                self.changed(self.GAME, sha256="h" * 64, updated="2026-12-17 01:00")
            ),
            "changed since tested: its Assembly-CSharp.dll differs; installed by Steam 2026-12-17 01:00, the tested"
            " one 2026-12-16 20:14",
        )

    def test_others(self):
        self.assertEqual(
            self.status(("Some.Mod", "workshop 111", "", "", "", "")), "not installed"
        )
        self.assertEqual(
            self.status(self.changed(self.MOD, source="workshop 999")),
            "new: not in tested.tsv",
        )
        self.assertEqual(self.status(self.MOD, rows=None), "new: not in tested.tsv")
        self.assertEqual(
            self.status(self.changed(self.MOD, source="folder /x")),
            "not compared, as it isn't from Steam",
        )
        self.assertEqual(
            self.status(self.MOD, pending=True),
            "as tested; Steam has a newer version it hasn't downloaded yet",
        )

    def test_which_warn(self):
        for status, warns in (
            ("as tested", False),
            ("as tested (Steam republished it with the same files)", False),
            ("not compared, as it isn't from Steam", False),
            ("as tested; Steam has a newer version it hasn't downloaded yet", True),
            ("new: not in tested.tsv", True),
            ("not installed", True),
            ("changed since tested: its files differ", True),
            ("changed during the run: as tested", True),
        ):
            with self.subTest(status):
                self.assertEqual(workshop.warns(status), warns)


class Listing(Steamless):
    def test_every_group_once_in_package_id_order(self):
        entries = workshop.entries_of(self.proj, None, self.place)
        self.assertEqual(
            [(p, f.name) for p, f in entries],
            [
                ("brrainz.harmony", "2009463077"),
                ("Last.Mod", "333"),
                ("Other.Mod", "222"),
                ("Some.Mod", "111"),
            ],
        )

    def test_the_folders_given(self):
        write(self.dir / "local/About/About.xml", about("a.local"))
        entries = workshop.entries_of(self.proj, [str(self.workshop / "222"), str(self.dir / "local"), str(self.workshop / "333")], self.place)  # fmt: skip
        self.assertEqual([p for p, _ in entries], ["a.local", "Last.Mod", "Other.Mod"])
        with self.assertRaisesRegex(Failure, "nothing isn't a mod's folder"):
            workshop.entries_of(self.proj, [str(self.dir / "nothing")], self.place)
        write(self.dir / "unnamed/About/About.xml", "<ModMetaData/>")
        with self.assertRaisesRegex(Failure, "unnamed/About/About.xml gives packageId '', which the game doesn't take: it must be 2 to 60"):  # fmt: skip
            workshop.entries_of(self.proj, [str(self.dir / "unnamed")], self.place)

    def test_the_groups_with_a_base_mod_from_elsewhere(self):
        """A runner that loads Harmony from its own folder lists that folder in place of the Workshop item."""
        write(self.dir / "harmony/About/About.xml", about("brrainz.Harmony"))
        entries = workshop.entries_of(self.proj, None, self.place, groups=True, bases=[str(self.dir / "harmony")])  # fmt: skip
        self.assertEqual(
            [(p, f.name) for p, f in entries],
            [
                ("brrainz.Harmony", "harmony"),
                ("Last.Mod", "333"),
                ("Other.Mod", "222"),
                ("Some.Mod", "111"),
            ],
        )
        with self.assertRaisesRegex(Failure, "1874644848 is void.CharacterEditor, not a base mod: tests.base_mods has brrainz.harmony"):  # fmt: skip
            write(
                self.dir / "1874644848/About/About.xml", about("void.CharacterEditor")
            )
            workshop.entries_of(self.proj, None, self.place, groups=True, bases=[str(self.dir / "1874644848")])  # fmt: skip
        with self.assertRaisesRegex(Failure, "missing isn't a mod's folder"):
            workshop.entries_of(self.proj, None, self.place, groups=True, bases=[str(self.dir / "missing")])  # fmt: skip
        # Given with --mod, it is listed besides the Workshop's copy, not in its place.
        entries = workshop.entries_of(self.proj, [str(self.dir / "harmony")], self.place, groups=True)  # fmt: skip
        self.assertEqual([f.name for _, f in entries][:2], ["harmony", "2009463077"])
        # A group's mod given is listed once, from where it is given.
        entries = workshop.entries_of(self.proj, [str(self.workshop / "111")], self.place, groups=True)  # fmt: skip
        self.assertEqual(
            [f.name for _, f in entries], ["2009463077", "333", "222", "111"]
        )

    def test_the_list_and_what_it_says(self):
        write(self.root / "Tests/tested-mods.tsv", workshop.MOD_HEADER + "\n")
        listed, exists = workshop.mod_list(self.proj, None, self.place)
        self.assertTrue(exists)
        self.assertEqual([line[0] for line, _ in listed], ["ludeon.rimworld", "brrainz.harmony", "Last.Mod", "Other.Mod", "Some.Mod"])  # fmt: skip
        differ, out = self.output(workshop.show_list, self.proj, listed, exists)
        self.assertEqual(
            differ,
            ["ludeon.rimworld", "brrainz.harmony", "Last.Mod", "Other.Mod", "Some.Mod"],
        )
        self.assertIn("  ludeon.rimworld 1.7.5041 rev1065, Steam build 27448281, installed 2025-12-16: new: not in Tests/tested-mods.tsv\n", out)  # fmt: skip
        self.assertIn(
            "  Last.Mod (no version), Workshop item 333: not installed\n", out
        )
        self.assertIn(
            "  Some.Mod 1.0, Workshop item 111, published 2025-12-17: new: not in Tests/tested-mods.tsv; Steam has a"
            " newer version it hasn't downloaded yet\n",
            out,
        )
        (self.root / "Tests/tested-mods.tsv").unlink()
        _, out = self.output(
            workshop.show_list,
            self.proj,
            *workshop.mod_list(self.proj, None, self.place),
        )
        self.assertIn("isn't there yet: recording a run that passed writes it", out)

    def test_another_item_with_a_package_id_in_use(self):
        write(self.workshop / "999/About/About.xml", about("some.mod"))
        listed, _ = workshop.mod_list(self.proj, None, self.place)
        self.assertEqual(
            workshop.shared_package_ids(listed, self.place),
            [("some.mod", ["111", "999"], ["111"])],
        )
        with mock.patch.object(workshop, "project", return_value=self.proj), mock.patch.object(workshop, "places", return_value=self.place):  # fmt: skip
            result, out = self.output(workshop.main, ["status"])
        self.assertEqual(result, 1)
        self.assertRegex(out, r"run\.py workshop unsubscribe 999\n")
        self.assertIn(
            "WARNING: Workshop items 111 and 999 are all some.mod, and the tests load 111: with more than one subscribed,"
            " the game logs an error as it starts, even with none active. Unsubscribe from those the tests don't load:"
            " python3 ",
            out,
        )

    def test_advice_spares_what_the_settings_name(self):
        """Listing one group's item, status names the other group's as tested, and advises only on the stray one."""
        write(self.workshop / "333/About/About.xml", about("Other.Mod"))
        write(self.workshop / "999/About/About.xml", about("other.mod"))
        proj = self.project(SETTINGS.replace('"333", package_id = "Last.Mod"', '"333", package_id = "Other.Mod"'))  # fmt: skip
        with mock.patch.object(workshop, "project", return_value=proj), mock.patch.object(workshop, "places", return_value=self.place):  # fmt: skip
            result, out = self.output(
                workshop.main, ["status", "--mod", str(self.workshop / "222")]
            )
        self.assertEqual(result, 1)
        self.assertIn(
            "Workshop items 222, 333 and 999 are all other.mod, and the tests load 222 and 333:",
            out,
        )
        self.assertRegex(out, r"run\.py workshop unsubscribe 999\n")

    def test_two_groups_items_with_one_package_id(self):
        """Two items the settings name, each in its own group, with one package ID: both are listed and warned of."""
        write(self.workshop / "333/About/About.xml", about("Other.Mod"))
        proj = self.project(
            SETTINGS.replace(
                '"333", package_id = "Last.Mod"', '"333", package_id = "Other.Mod"'
            )
        )
        listed, _ = workshop.mod_list(proj, None, self.place)
        self.assertEqual(
            workshop.shared_package_ids(listed, self.place),
            [("other.mod", ["222", "333"], ["222", "333"])],
        )

    def test_a_list_file_and_its_warnings(self):
        out_file = self.dir / "mods.tsv"
        args = mock.Mock(mod=None, base=None, groups=False, out=str(out_file))
        with mock.patch.object(workshop, "project", return_value=self.proj), mock.patch.object(workshop, "places", return_value=self.place):  # fmt: skip
            self.assertEqual(self.output(workshop.command_list, args)[0], 0)
        rows = workshop.read_rows(out_file, workshop.LIST_HEADER)
        assert rows is not None
        self.assertEqual(len(rows), 5)
        result, out = self.output(workshop.main, ["differ", str(out_file)])
        self.assertEqual(
            (result, out),
            (0, "ludeon.rimworld, brrainz.harmony, Last.Mod, Other.Mod, Some.Mod\n"),
        )


class Recording(Steamless):
    def test_missing_or_ambiguous_evidence_preserves_previously_tested_versions(self):
        results = self.dir / "results"
        previous = workshop.MOD_HEADER + "\nSome.Mod\tworkshop 111\t1\t\t42\told\n"
        tested = write(self.proj.tested_path, previous)
        evidence = {
            "outcomes.tsv": release.OUTCOMES_HEADER
            + "\ncore\tmain\tPASSED\t3\t0\tsome.mod\t\t\n",
            "mods.tsv": workshop.LIST_HEADER
            + "\nSome.Mod\tworkshop 111\t2\t\t43\tnew\tchanged since tested: ...\n"
            + "some.mod\tworkshop 444\t1\t\t12\tother\tnew: not in tested-mods.tsv\n",
        }
        for name, content in evidence.items():
            with self.subTest(only=name):
                path = write(results / name, content)
                with self.assertRaisesRegex(
                    Failure, "needs both outcomes.tsv and mods.tsv"
                ):
                    workshop.record_results(self.proj, results)
                self.assertEqual(tested.read_text(), previous)
                path.unlink()
        for name, content in evidence.items():
            write(results / name, content)
        status, output = self.output(workshop.record_results, self.proj, results)
        self.assertEqual(status, 0, output)
        self.assertIn("another item listed has the package ID", output)
        self.assertIn("Some.Mod (workshop 111), some.mod (workshop 444)", output)
        self.assertEqual(tested.read_text(), previous)

    def rows(self, *rows):
        return [list(r) for r in rows]

    def test_what_a_run_records(self):
        game_old = (
            "ludeon.rimworld",
            "steam 294100",
            "1.7.1",
            "2026-01-01 00:00",
            "1",
            "g" * 64,
        )
        game_new = (
            "ludeon.rimworld",
            "steam 294100",
            "1.7.2",
            "2026-02-01 00:00",
            "2",
            "h" * 64,
        )
        harmony = (
            "brrainz.harmony",
            "workshop 2009463077",
            "3.0",
            "2026-01-01 00:00",
            "5",
            "a" * 64,
        )
        port_old = ("Port.Mod", "workshop 9", "1.0", "2026-01-01 00:00", "6", "b" * 64)
        port_new = ("Port.Mod", "workshop 8", "1.0", "2026-01-01 00:00", "7", "c" * 64)
        other = ("Other", "workshop 5", "1.0", "2026-01-01 00:00", "8", "d" * 64)
        rows = self.rows(game_old, harmony, port_old, other)
        listed = self.rows(
            (*game_new, "changed since tested: ..."),
            (*harmony, "as tested"),
            (*port_new, "new: not in tested.tsv"),
            (
                "Changed.Mod",
                "workshop 7",
                "1",
                "",
                "",
                "e" * 64,
                "changed during the run: as tested",
            ),
            ("Unloaded", "workshop 6", "1", "", "", "f" * 64, "new: not in tested.tsv"),
            (
                "Local",
                "folder /x",
                "1",
                "",
                "",
                "f" * 64,
                "not compared, as it isn't from Steam",
            ),
            ("Missing", "workshop 4", "", "", "", "", "not installed"),
        )
        loaded = {"brrainz.harmony", "port.mod", "changed.mod", "local", "missing"}
        lines, recorded, added, updated, left_out, ambiguous = workshop.record(
            rows, listed, loaded
        )
        self.assertEqual(lines, [game_new, harmony, other, port_new, port_old])
        self.assertEqual(recorded, ["ludeon.rimworld", "brrainz.harmony", "Port.Mod"])
        self.assertEqual(added, ["Port.Mod"])
        self.assertEqual(updated, ["ludeon.rimworld"])
        self.assertEqual(left_out, ["Changed.Mod"])
        self.assertEqual(ambiguous, [])
        self.assertEqual(workshop.record(None, listed[:1], set())[0], [game_new])

    def test_a_package_id_two_items_have(self):
        """With two listed items of one package ID, a launch that loaded it doesn't say which: neither is recorded."""
        one = (
            "Port.Mod",
            "workshop 8",
            "1.0",
            "",
            "7",
            "c" * 64,
            "new: not in tested.tsv",
        )
        two = (
            "port.mod",
            "workshop 9",
            "1.1",
            "",
            "8",
            "d" * 64,
            "new: not in tested.tsv",
        )
        local = (
            "Port.Mod",
            "folder /x",
            "1.2",
            "",
            "",
            "e" * 64,
            "not compared, as it isn't from Steam",
        )
        lines, recorded, _, _, _, ambiguous = workshop.record(
            None, self.rows(one, two, local), {"port.mod"}
        )
        self.assertEqual((lines, recorded), ([], []))
        self.assertEqual(ambiguous, ["Port.Mod (workshop 8)", "port.mod (workshop 9)"])
        # A folder given counts too, though it is never recorded; an item that isn't installed doesn't.
        lines, recorded, _, _, _, ambiguous = workshop.record(
            None, self.rows(one, local), {"port.mod"}
        )
        self.assertEqual((recorded, ambiguous), ([], ["Port.Mod (workshop 8)"]))
        missing = ("Port.Mod", "workshop 10", "", "", "", "", "not installed")
        lines, recorded, *_ = workshop.record(
            None, self.rows(one, missing), {"port.mod"}
        )
        self.assertEqual(recorded, ["Port.Mod"])

    def test_an_item_whose_package_id_changed(self):
        """Its new line takes the place of the old one, but another item's line of the old package ID stays."""
        results = self.dir / "results"
        digest = "a" * 64
        kept = f"Old.Name\tworkshop 444\t1\t\t7\t{digest}\n"
        row = f"New.Name\tworkshop 111\t2\t\t43\t{digest}"
        tested = write(
            self.proj.tested_path,
            workshop.MOD_HEADER
            + f"\nOld.Name\tworkshop 111\t1\t\t42\t{digest}\n"
            + kept,
        )
        write(results / "mods.tsv", f"{workshop.LIST_HEADER}\n{row}\tnew: not in ...\n")
        write(
            results / "outcomes.tsv",
            release.OUTCOMES_HEADER + "\ncore\tmain\tPASSED\t3\t0\tnew.name\t\t\n",
        )
        status, output = self.output(workshop.record_results, self.proj, results)
        self.assertEqual(status, 0, output)
        self.assertIn(
            "Taken out, as their Workshop items have other package IDs now: Old.Name.",
            output,
        )
        self.assertEqual(tested.read_text(), f"{workshop.MOD_HEADER}\n{row}\n{kept}")
        _, output = self.output(workshop.record_results, self.proj, results)
        self.assertNotIn("Taken out", output)

    def test_the_command(self):
        results = self.dir / "results"
        tested = self.root / "Tests/tested-mods.tsv"
        write(tested, workshop.MOD_HEADER + "\nzz.kept\tworkshop 1\t1\t\t\tx\n")
        write(
            results / "mods.tsv",
            workshop.LIST_HEADER
            + "\nludeon.rimworld\tsteam 294100\t1.7\t\t1\tg\tnew: not in Tests/tested-mods.tsv"
            + "\nSome.Mod\tworkshop 111\t1.0\t\t42\ts\tnew: not in Tests/tested-mods.tsv\n",
        )
        outcome = "core\tmain\t{}\t3\t0\tludeon.rimworld,brrainz.harmony,some.mod,someone.example\t\t\n"
        write(results / "outcomes.tsv", release.OUTCOMES_HEADER + "\n" + outcome.format("PASSED") + outcome.format("FAILED"))  # fmt: skip
        with mock.patch.object(workshop, "project", return_value=self.proj):
            result, out = self.output(
                workshop.main, ["record", "--results", str(results)]
            )
            self.assertEqual(result, 1)
            self.assertIn("Nothing recorded: not every launch", out)
            self.assertEqual(
                tested.read_text(),
                workshop.MOD_HEADER + "\nzz.kept\tworkshop 1\t1\t\t\tx\n",
            )
            write(
                results / "outcomes.tsv",
                release.OUTCOMES_HEADER + "\n" + outcome.format("PASSED"),
            )
            result, out = self.output(
                workshop.main, ["record", "--results", str(results)]
            )
        self.assertEqual(result, 0)
        self.assertEqual(
            out,
            "Recorded as tested in Tests/tested-mods.tsv: ludeon.rimworld, Some.Mod.\n"
            "  New there: ludeon.rimworld, Some.Mod.\n",
        )
        self.assertEqual(
            tested.read_text(),
            workshop.MOD_HEADER
            + "\nludeon.rimworld\tsteam 294100\t1.7\t\t1\tg\nSome.Mod\tworkshop 111\t1.0\t\t42\ts\nzz.kept\tworkshop 1\t1\t\t\tx\n",
        )
        self.assertFalse((tested.parent / "tested-mods.tsv.new").exists())


class Settings(Steamless):
    def test_shared_runner_rejects_missing_and_malformed_profiles(self):
        settings = SETTINGS.replace(
            '["bash", "Tests/run.sh"]', '["{common}/run.py", "game"]'
        )
        proj = self.project(settings)
        with self.assertRaisesRegex(
            Failure, "missing .*runner.toml for the shared runner"
        ):
            proj.group_items()
        for contents, reason in (
            ("[workshop", "runner.toml:"),
            ("workshop = []", "workshop must be a table"),
            ('[workshop]\n"test.harness" = 444', "invalid Workshop mapping"),
            ('[workshop]\n"extra.mod" = "444"', "extra.mod isn't in tests.runner_mods"),
        ):
            with (
                self.subTest(contents=contents),
                self.assertRaisesRegex(Failure, reason),
            ):
                write(proj.profile_path, contents)
                workshop.project(self.root).group_items()

    def test_scenario_mappings_cannot_reuse_a_package_or_workshop_item(self):
        self.project(
            SETTINGS.replace('["test.harness"]', '["test.harness", "test.addon"]')
        )
        profile = self.root / "Tests/InGame/runner.toml"
        for mapping in (
            '"test.addon" = "111"',  # Group item.
            '"test.addon" = "2009463077"',  # Base item.
            '"test.harness" = "444"\n"test.addon" = "444"',
            '"test.harness" = "444"\n"Test.Harness" = "555"',
        ):
            with (
                self.subTest(mapping=mapping),
                self.assertRaisesRegex(
                    Failure, "duplicate Workshop item or package ID"
                ),
            ):
                write(profile, "[workshop]\n" + mapping)
                workshop.project(self.root).group_items()

    def test_edits_keep_each_line_s_own_ending(self):
        path = self.dir / "mixed.txt"
        for old, new, want in (
            ("a\nb\r\nc\nd\n", "a\nc\nnew\nd\n", "a\nc\nnew\nd\n"),
            ("a\nb\r\nc\nd\n", "a\nb\nd\n", "a\nb\r\nd\n"),
            ("a\r\nb\nc\r\nd\r\n", "a\nb\nnew\nd\n", "a\r\nb\nnew\r\nd\r\n"),
            ("a\r\nb", "a\nb\nc", "a\r\nb\r\nc"),
            ("a\nb\n", "a\nc\n", "a\nc\n"),
            ("a\r\n", "", ""),
        ):
            with self.subTest(old=old, new=new):
                path.write_bytes(old.encode())
                workshop.replace_files([(path, old, new)])
                self.assertEqual(path.read_bytes(), want.encode())

    def test_workshop_edits_preserve_crlf_settings_and_version_records(self):
        path = self.root / self.proj.settings_path
        path.write_bytes(SETTINGS.replace("\n", "\r\n").encode())
        proj = workshop.project(self.root)
        new, _ = workshop.add_to_settings(
            proj, "pair", (), [release.Mod("444", "New.Mod", "New")]
        )
        tested = proj.tested_path
        old = "header\r\nold\r\n"
        write(tested, old)
        workshop.replace_files([(path, proj.text, new), (tested, old, "header\nnew\n")])
        self.assertEqual(tested.read_bytes(), b"header\r\nnew\r\n")
        self.assertEqual(path.read_bytes(), new.replace("\n", "\r\n").encode())
        updated = workshop.project(self.root)
        removed, *_ = workshop.remove_from_settings(updated, "444")
        workshop.replace_files([(path, updated.text, removed)])
        self.assertEqual(path.read_bytes(), proj.text.encode())

    def groups(self, config):
        return {g.name: [m.workshop_id for m in g.mods] for g in config.tests.groups}

    def test_adding_to_a_group(self):
        mods = [release.Mod("444", "New.Mod", 'A "quoted" name')]
        text, config = workshop.add_to_settings(self.proj, "pair", ("core",), mods)
        self.assertEqual(self.groups(config)["pair"], ["111", "222", "444"])
        self.assertIn(
            '    { workshop_id = "222", package_id = "Other.Mod", name = "Other Mod" },\n'
            '    { workshop_id = "444", package_id = "New.Mod", name = "A \\"quoted\\" name" },\n]\n',
            text,
        )
        self.assertEqual(text.replace(workshop.mod_entry(mods[0]) + "\n", ""), SETTINGS)

    def test_adding_to_a_group_without_mods(self):
        text, config = workshop.add_to_settings(
            self.proj, "baseline", (), [release.Mod("444", "New.Mod", "New")]
        )
        self.assertEqual(self.groups(config)["baseline"], ["444"])
        self.assertIn(
            'configs = ["core", "Royalty"]\nmods = [\n    { workshop_id = "444"', text
        )

    def test_adding_after_an_entry_with_no_comma(self):
        last = '{ workshop_id = "333", package_id = "Last.Mod", name = "Last Mod" }'
        for before, after in (
            ("", ","),
            ("  # needs {some} mod", ",  # needs {some} mod"),
            ("\n\n    # A note.", ",\n\n    # A note."),
            (",  # a comma already", ",  # a comma already"),
        ):
            with self.subTest(before=before):
                old = SETTINGS.replace(last + ",", last + before)
                text, config = workshop.add_to_settings(
                    self.project(old), "last", (), [release.Mod("444", "New.Mod", "N")]
                )
                self.assertEqual(self.groups(config)["last"], ["333", "444"])
                entry = (
                    '    { workshop_id = "444", package_id = "New.Mod", name = "N" },\n'
                )
                self.assertEqual(
                    text, SETTINGS.replace(last + ",\n", last + after + "\n" + entry)
                )

    def test_adding_to_an_empty_list(self):
        configs = 'configs = ["core", "Royalty"]\n'
        entry = '    { workshop_id = "444", package_id = "New.Mod", name = "N" },\n'
        for empty, opening in (
            ("mods = []", "mods = ["),
            ("mods=[ ]  # none yet", "mods=[  # none yet"),
        ):
            with self.subTest(empty=empty):
                old = SETTINGS.replace(configs, configs + empty + "\n")
                text, config = workshop.add_to_settings(
                    self.project(old),
                    "baseline",
                    (),
                    [release.Mod("444", "New.Mod", "N")],
                )
                self.assertEqual(self.groups(config)["baseline"], ["444"])
                self.assertEqual(
                    text,
                    SETTINGS.replace(configs, f"{configs}{opening}\n{entry}]\n"),
                )

    def test_a_new_group(self):
        mods = [
            release.Mod("444", "New.Mod", "New"),
            release.Mod("555", "Newer.Mod", "Newer"),
        ]
        text, config = workshop.add_to_settings(
            self.proj, "new", ("core", "Royalty"), mods
        )
        self.assertEqual(config.tests.groups[-1].name, "new")
        self.assertEqual(config.tests.groups[-1].configs, ("core", "Royalty"))
        self.assertTrue(
            text.startswith(
                SETTINGS.rstrip("\n") + '\n\n[[tests.groups]]\nname = "new"\n'
            )
        )

    def test_taking_one_out(self):
        text, config, left, removed = workshop.remove_from_settings(
            self.proj, "111", "pair"
        )
        self.assertEqual((left, removed), (["pair"], []))
        self.assertEqual(self.groups(config)["pair"], ["222"])
        self.assertEqual(self.groups(config)["first"], ["111"])
        self.assertEqual(
            text,
            SETTINGS.replace(
                '    { workshop_id = "111", package_id = "Some.Mod", name = "Some Mod" },\n    { workshop_id = "222"',
                '    { workshop_id = "222"',
            ),
        )

    def test_a_group_left_with_none_goes(self):
        text, config, left, removed = workshop.remove_from_settings(self.proj, "333")
        self.assertEqual((left, removed), ([], ["last"]))
        self.assertNotIn("last", self.groups(config))
        self.assertEqual(
            text, SETTINGS[: SETTINGS.index('\n[[tests.groups]]\nname = "last"')]
        )

    def test_the_first_group_keeps_the_section_s_comment(self):
        text, config, left, removed = workshop.remove_from_settings(self.proj, "111")
        self.assertEqual((left, removed), (["pair"], ["first"]))
        self.assertIn(
            '# The groups: this comment is the section\'s own.\n[[tests.groups]]\nname = "baseline"',
            text,
        )
        self.assertIn(
            '\n# Two mods, one needing the other.\n[[tests.groups]]\nname = "pair"',
            text,
        )
        self.assertEqual(list(self.groups(config)), ["baseline", "pair", "last"])

    def test_the_first_group_leaves_the_notes_below_it(self):
        notes = "# Every release also needs these.\n# Keep their order.\n\n# The game alone.\n"
        proj = self.project(
            SETTINGS.replace(
                '[[tests.groups]]\nname = "baseline"',
                notes + '[[tests.groups]]\nname = "baseline"',
            )
        )
        text, config, left, removed = workshop.remove_from_settings(proj, "111")
        self.assertEqual((left, removed), (["pair"], ["first"]))
        self.assertIn(
            "# The groups: this comment is the section's own.\n"
            + notes
            + '[[tests.groups]]\nname = "baseline"',
            text,
        )
        self.assertEqual(list(self.groups(config)), ["baseline", "pair", "last"])

    def test_a_layout_it_can_t_edit(self):
        one_line = SETTINGS.replace(
            'mods = [\n    { workshop_id = "333", package_id = "Last.Mod", name = "Last Mod" },\n]',
            'mods = [{ workshop_id = "333", package_id = "Last.Mod", name = "Last Mod" }, { workshop_id = "444", package_id = "x.y", name = "x" }]',
        )  # fmt: skip
        proj = self.project(one_line)
        with self.assertRaisesRegex(Failure, "take it out by hand"):
            workshop.remove_from_settings(proj, "333")
        with self.assertRaisesRegex(Failure, "Make the change by hand"):
            workshop.add_to_settings(proj, "last", (), [release.Mod("555", "y", "y")])

    def test_release_py_checks_the_new_settings(self):
        pair = '{ workshop_id = "222", package_id = "Other.Mod", name = "Other Mod" },'
        for old, new, message in (
            (
                'name = "pair"\nconfigs = ["core"]',
                'name = "pair"\nconfigs = ["core", "core"]',
                "tests.groups[2].configs names a configuration twice",
            ),
            (
                pair,
                pair.replace('"222"', '"111"'),
                "tests.groups[2].mods[1] gives Workshop item 111 again",
            ),
            (
                pair,
                pair.replace('"Other.Mod"', '"some.mod"'),
                "tests.groups[2].mods[1] gives package ID some.mod again",
            ),
            (
                '"Some.Mod", name = "Some Mod" },\n    { workshop_id = "222"',
                '"Some.Renamed", name = "Some Mod" },\n    { workshop_id = "222"',
                "tests.groups[2].mods[0] gives Workshop item 111 as Some.Renamed, but tests.groups[0].mods[0] as Some.Mod: give the package ID its About.xml has now in both",
            ),
            (
                '{ workshop_id = "333", package_id = "Last.Mod"',
                '{ workshop_id = "2009463077", package_id = "Last.Mod"',
                "tests.groups[3].mods[0] gives Workshop item 2009463077 as Last.Mod, but tests.base_mods[0] as brrainz.harmony",
            ),
            (
                'package_id = "Last.Mod"',
                'package_id = " Last.Mod"',
                "tests.groups[3].mods[0].package_id is ' Last.Mod', which the game doesn't take: it must be 2 to 60 letters, digits and dots, with nothing around them",
            ),
            (
                'package_id = "Last.Mod"',
                'package_id = "Ludeon.Last"',
                "tests.groups[3].mods[0].package_id is 'Ludeon.Last', which the game doesn't take: the game keeps the word Ludeon for its own content",
            ),
            (
                'workshop_id = "2009463077"',
                'workshop_id = "x"',
                "tests.base_mods[0].workshop_id",
            ),
            (
                'tested_mods = "Tests/tested-mods.tsv"',
                'tested_mods = "../x.tsv"',
                "tests.tested_mods",
            ),
            (
                'tested_mods = "Tests/tested-mods.tsv"',
                "tested_mods = 1",
                "tests.tested_mods",
            ),
            (
                SETTINGS[
                    SETTINGS.index("base_mods = [") : SETTINGS.index("tested_mods")
                ],
                "base_mods = 1\n",
                "tests.base_mods must be a list of tables",
            ),
        ):
            with (
                self.subTest(new),
                self.assertRaisesRegex(
                    Failure, message.replace("[", r"\[").replace(".", r"\.")
                ),
            ):
                release.load_config(SETTINGS.replace(old, new))
        tests = release.load_config(SETTINGS).tests
        assert tests is not None
        self.assertEqual(
            tests.base_mods, (release.Mod("2009463077", "brrainz.harmony", "Harmony"),)
        )
        self.assertEqual(tests.tested_mods, "Tests/tested-mods.tsv")


class Dependencies(unittest.TestCase):
    def root(self, text):
        root = release.parse_xml(text.encode())
        assert root is not None
        return root

    def test_package_ids_as_the_game_takes_them(self):
        for text, problem in (
            ("Some.Mod", None),
            ("A.b1.C2", None),
            ("x", "2 to 60 letters"),
            (" Some.Mod", "2 to 60 letters"),
            ("Some.Mod\n", "2 to 60 letters"),
            ("Some_Mod.x", "2 to 60 letters"),
            ("Somé.Mod", "2 to 60 letters"),
            ("a." + "b" * 59, "2 to 60 letters"),
            ("SomeMod", "must have a dot"),
            (".Some.Mod", "start or end with a dot"),
            ("Some.Mod.", "start or end with a dot"),
            ("Some..Mod", "two in a row"),
            ("Ludeon.RimWorld", "Ludeon"),
            ("someone.ludeonfan", "Ludeon"),
        ):
            with self.subTest(text):
                found = release.package_id_problem(text)
                if problem is None:
                    self.assertIsNone(found)
                else:
                    self.assertIn(problem, found or "")
        self.assertIsNone(release.package_id_problem("a." + "b" * 58))
        self.assertIsNone(release.package_id_problem("Ludeon.RimWorld.Royalty", dependency=True))  # fmt: skip
        # A dependency as the game reads it: its `packageId` as written, and text of XML whitespace alone empty, so
        # that a name or a URL of spaces, tabs and line breaks is none, but one of other spaces is kept.
        root = self.root(about("A.Mod", dependencies=needs(" Lib.Mod ") + needs("Two.Mod", name=" ") + needs("Three.Mod", name="\t\r\n ") + needs("Four.Mod", url=" ", download=False) + needs("Five.Mod", name="\u00a0") + needs("Six.Mod", alternatives=[" ", "Six.Alt"]) + needs("Ludeon.RimWorld.Ideology", download=False)))  # fmt: skip
        self.assertEqual([(d.package_ids, d.name) for d in workshop.dependencies(root, (1, 7))], [(("five.mod",), "Five.Mod"), (("six.mod", "six.alt"), "Six.Mod by name"), (("ludeon.rimworld.ideology",), "Ludeon.RimWorld.Ideology by name")])  # fmt: skip

    def test_what_a_mod_needs(self):
        root = self.root(
            about(
                "A.Mod",
                dependencies=needs(
                    "brrainz.harmony", "steam://url/CommunityFilePage/2009463077"
                )
                + needs(
                    "B.Mod",
                    "https://steamcommunity.com/sharedfiles/filedetails/?id=123",
                    ["B.Alt"],
                )
                + needs(
                    "C.Mod",
                    "https://steamcommunity.com/workshop/filedetails/?id=456&amp;searchtext=",
                )
                + needs("D.Mod", "https://example.com/d")
                + needs("E.Mod"),
                by_version="<modDependenciesByVersion><v1.6>"
                + needs("F.Mod")
                + "</v1.6><v1.5 IsNull='True'/></modDependenciesByVersion>",
            )
        )
        self.assertEqual(
            workshop.dependencies(root, (1, 7)),
            [
                workshop.Dependency(
                    ("brrainz.harmony",), "brrainz.harmony by name", "2009463077"
                ),
                workshop.Dependency(("b.mod", "b.alt"), "B.Mod by name", "123"),
                workshop.Dependency(("c.mod",), "C.Mod by name", "456"),
                workshop.Dependency(("d.mod",), "D.Mod by name", None),
                workshop.Dependency(("e.mod",), "E.Mod by name", None),
            ],
        )
        self.assertEqual(
            workshop.dependencies(root, (1, 6)),
            [workshop.Dependency(("f.mod",), "F.Mod by name", None)],
        )
        self.assertEqual(len(workshop.dependencies(root, (1, 5))), 5)

    def test_a_mod_for_an_earlier_version(self):
        """A mod that supports no version the game takes gets the dependencies of the newest one it supports before."""
        by_version = (
            "<modDependenciesByVersion><V1.5>" + needs("Five.Mod") + "</V1.5><v1.6>" + needs("Six.Mod")
            + "</v1.6><v1.6>" + needs("Second.Six") + "</v1.6><v1.8>" + needs("Eight.Mod")
            + "</v1.8></modDependenciesByVersion>"
        )  # fmt: skip
        for supported, game, wanted in (
            (("1.5", "1.6"), (1, 7), "six.mod"),
            (("1.5", "1.6.4", "1.8"), (1, 7), "six.mod"),
            (("1.5",), (1, 7), "five.mod"),
            (("1.6", "1.7"), (1, 7), "plain.mod"),
            (("1.8",), (1, 7), "plain.mod"),
            ((), (1, 7), "plain.mod"),
            (("1.5", "1.6"), (1, 5), "five.mod"),
            (("x", "1"), (1, 7), "plain.mod"),
        ):
            with self.subTest(supported=supported, game=game):
                root = self.root(about("A.Mod", dependencies=needs("Plain.Mod"), by_version=by_version, supported=supported))  # fmt: skip
                found = workshop.dependencies(root, game)
                self.assertEqual([d.package_ids[0] for d in found], [wanted])

    def test_what_the_game_drops(self):
        root = self.root(
            about(
                "A.Mod",
                dependencies=needs("No.Link", download=False)
                + needs("Ludeon.RimWorld.Biotech", download=False)
                + needs("No.Name", name="")
                + needs("Bad..Id")
                + needs("nodot")
                + needs("")
                + needs("Kept.Mod"),
            )
        )
        self.assertEqual(
            [d.package_ids[0] for d in workshop.dependencies(root, (1, 7))],
            ["ludeon.rimworld.biotech", "kept.mod"],
        )

    def test_package_ids_the_game_takes(self):
        for text, valid in (
            ("a.b", True),
            ("Some.Mod2", True),
            ("a" * 58 + ".b", True),
            ("a" * 59 + ".b", False),
            ("ab", False),
            (".a.b", False),
            ("a..b", False),
            ("a.b.", False),
            ("a_b.c", False),
            ("a.é", False),
        ):
            with self.subTest(text):
                self.assertEqual(workshop.valid_package_id(text), valid)

    def test_versions(self):
        for text, wanted in (
            ("1.6", (1, 6)),
            (" 1.6.4500 ", (1, 6)),
            ("1", None),
            ("1.x", None),
            ("1.-1", None),
            ("", None),
        ):
            with self.subTest(text):
                self.assertEqual(workshop.release_of(text), wanted)

    def test_every_subscribed_mod_reads(self):
        folder = workshop.places().workshop
        if not folder.is_dir():
            self.skipTest(f"no Workshop folder at {folder}")
        for about_xml in sorted(folder.glob("*/About/About.xml")):
            root = workshop.about(about_xml.parent.parent)
            if root is not None:
                for dependency in workshop.dependencies(root, (1, 7)):
                    self.assertTrue(dependency.package_ids, about_xml)


class FakeSteam:
    """Subscribes to the mods made in a folder, by item, as the Steam class does, for the planner alone."""

    def __init__(self, folders, already=()):
        self.folders = folders
        self.held = set(already)
        self.subscribed = []

    def subscribe(self, item, timeout=600):
        self.subscribed.append(item)
        new = item not in self.held
        self.held.add(item)
        return new, self.folders[item]


class FakeLibrary:
    """Steam's library as the Steam class calls it: subscriptions answer on the next callback run, and a download takes
    two runs. An item's folder is the one folders gives, else the one in folder. Steam does what a call asks but never
    answers when the call's callback is in lost, and never finishes downloading an item in stalled. With slow, Steam
    takes a request at once but answers and applies it only that many callback runs later; with `stop_at`, Ctrl-C
    interrupts that callback run, counted from the first."""

    def __init__(self, folder, folders=None):
        self.folder = Path(folder)
        self.folders = folders or {}
        self.states = {}
        self.answers = {}
        self.handles = itertools.count(1)
        self.downloads = {}
        self.result = 1
        self.never_downloads = False
        self.stalled = set()
        self.lost = set()
        self.shut_down = False
        self.slow = 0
        self.script = {}  # (operation, item): the results of its requests, in order, each a result or (result, slow)
        self.calls = []  # (operation, item, time, handle) of each request
        self.answered_at = {}  # handle: the time Steam answered it
        self.clock = lambda: 0
        self.queued = []  # [callback runs left, what Steam does then]
        self.runs = 0
        self.stop_at = None

    def held(self):
        """The items subscribed to, in order."""
        return sorted(
            str(i) for i, s in self.states.items() if s & workshop.ITEM_SUBSCRIBED
        )

    def SteamAPI_Shutdown(self):
        self.shut_down = True

    def SteamAPI_RunCallbacks(self):
        self.runs += 1
        if self.runs == self.stop_at:
            raise KeyboardInterrupt
        for entry in list(self.queued):
            entry[0] -= 1
            if entry[0] <= 0:
                self.queued.remove(entry)
                entry[1]()
        for item in list(self.downloads):
            self.downloads[item] -= 1
            if (
                self.downloads[item] <= 0
                and not self.never_downloads
                and str(item) not in self.stalled
            ):
                del self.downloads[item]
                self.states[item] = workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED

    def SteamAPI_ISteamUGC_GetItemState(self, ugc, item):
        return self.states.get(item, 0)

    def answer(self, callback, item, change):
        operation = (
            "subscribe" if callback == workshop.SUBSCRIBE_RESULT else "unsubscribe"
        )
        queued = self.script.get((operation, item))
        entry = queued.pop(0) if queued else self.result
        result, slow = entry if isinstance(entry, tuple) else (entry, self.slow)
        handle = next(self.handles)
        self.calls.append((operation, item, self.clock(), handle))

        def apply():
            self.answered_at[handle] = self.clock()
            self.answers[handle] = (callback, result, item)
            if result == 1:
                change()

        if slow:
            self.queued.append([slow, apply])
        else:
            apply()
        return handle

    def SteamAPI_ISteamUGC_SubscribeItem(self, ugc, item):
        return self.answer(workshop.SUBSCRIBE_RESULT, item, lambda: self.states.__setitem__(item, workshop.ITEM_SUBSCRIBED))  # fmt: skip

    def SteamAPI_ISteamUGC_UnsubscribeItem(self, ugc, item):
        def change():
            self.states.pop(item, None)
            self.downloads.pop(item, None)

        return self.answer(workshop.UNSUBSCRIBE_RESULT, item, change)

    def SteamAPI_ISteamUGC_DownloadItem(self, ugc, item, high_priority):
        self.downloads[item] = 2
        self.states[item] = self.states.get(item, 0) | workshop.ITEM_DOWNLOADING
        return True

    def SteamAPI_ISteamUGC_GetItemDownloadInfo(self, ugc, item, done, total):
        return False

    def SteamAPI_ISteamUtils_IsAPICallCompleted(self, utils, handle, failed):
        return handle in self.answers and self.answers[handle][0] not in self.lost

    def SteamAPI_ISteamUtils_GetAPICallResult(
        self, utils, handle, buffer, size, callback, failed
    ):
        expected, result, item = self.answers[handle]
        if callback != expected:
            return False
        ctypes.memmove(buffer, workshop.CALL_RESULT.pack(result, item), size)
        return True

    def SteamAPI_ISteamUGC_GetItemInstallInfo(
        self, ugc, item, size, folder, length, stamp
    ):
        if not self.states.get(item, 0) & workshop.ITEM_INSTALLED:
            return False
        folder.value = str(
            self.folders.get(str(item), self.folder / str(item))
        ).encode()
        return True


class SteppedClock:
    """A monotonic clock that moves only as the code tested sleeps, so that waits can be measured. With `stop_at`, the
    sleep that reaches that time is interrupted, as by Ctrl-C."""

    def __init__(self):
        self.now = 0.0
        self.stop_at = None
        self.events = []  # (time, what happens then)

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        for event in [e for e in self.events if e[0] <= self.now]:
            self.events.remove(event)
            event[1]()
        if self.stop_at is not None and self.now >= self.stop_at:
            self.stop_at = None
            raise KeyboardInterrupt


class WiredSteam(workshop.Steam):
    """The Steam class on a FakeLibrary, which its with block opens as it would Steam's library. Its clock moves one
    second each time it's read, unless a SteppedClock is given, which moves as Steam's callbacks are polled."""

    def __init__(self, lib, clock=None):
        if clock is None:
            super().__init__("libsteam_api.dylib", wait=0, clock=itertools.count().__next__, sleep=lambda _: None)  # fmt: skip
        else:
            super().__init__("libsteam_api.dylib", wait=0.25, clock=clock, sleep=clock.sleep)  # fmt: skip
            lib.clock = clock
        self.fake = lib

    def __enter__(self):
        self.lib, self.ugc, self.utils = typing.cast(ctypes.CDLL, self.fake), 1, 2
        return self


class Adding(Steamless):
    def mod(self, item, package_id, dependencies=""):
        write(
            self.dir / f"items/{item}/About/About.xml",
            about(package_id, dependencies=dependencies),
        )
        return self.dir / f"items/{item}"

    def planner(self, steam, configs=("core",), group_mods=None):
        if group_mods is None:
            group_mods = self.proj.tests.groups[0].mods
        return workshop.Planner(
            self.proj, steam, self.place, group_mods, configs, (1, 7)
        )

    def plan(self, steam, item, configs=("core",), group_mods=None):
        planner = self.planner(steam, configs, group_mods)
        with self.quiet():
            planner.add(item)
        return planner.planned

    def command(self, steam, *args, project=None):
        found = {"side_effect": project} if project else {"return_value": self.proj}
        with mock.patch.object(workshop, "project", **found), mock.patch.object(workshop, "places", return_value=self.place), mock.patch.object(workshop, "Steam", return_value=steam):  # fmt: skip
            return self.output(workshop.main, list(args))

    def library(self, subscribed=("111", "222")):
        """A fake library with the items made here in their folders, the `Steamless` ones subscribed to."""
        lib = FakeLibrary(
            self.dir / "items", {i: self.workshop / i for i in ("111", "222", "333")}
        )
        for item in subscribed:
            lib.states[int(item)] = workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED
        return lib

    def test_dependencies_first(self):
        steam = FakeSteam({
            "100": self.mod("100", "Top.Mod", needs("brrainz.harmony", "steam://url/CommunityFilePage/2009463077")
                            + needs("ludeon.rimworld") + needs("Ludeon.RimWorld.Royalty")
                            + needs("Lib.Mod", "steam://url/CommunityFilePage/101") + needs("Some.Mod", "steam://url/CommunityFilePage/111")
                            + needs("someone.Example") + needs("Gone.Mod", alternatives=["some.mod"])),
            "101": self.mod("101", "Lib.Mod", needs("Base.Lib", "https://steamcommunity.com/sharedfiles/filedetails/?id=102")),
            "102": self.mod("102", "Base.Lib"),
        })  # fmt: skip
        with self.assertRaisesRegex(Failure, "Top.Mod by name needs Ludeon.RimWorld.Royalty by name, which configuration core doesn't load"):  # fmt: skip
            self.plan(steam, "100")
        steam.subscribed = []
        self.assertEqual(
            self.plan(steam, "100", ("Royalty",)),
            [
                release.Mod("102", "Base.Lib", "Base.Lib by name"),
                release.Mod("101", "Lib.Mod", "Lib.Mod by name"),
                release.Mod("100", "Top.Mod", "Top.Mod by name"),
            ],
        )
        self.assertEqual(steam.subscribed, ["100", "101", "102"])
        self.assertEqual(self.plan(steam, "111"), [])

    def test_legacy_runner_allowlist_does_not_prove_a_dependency_is_active(self):
        steam = FakeSteam({"100": self.mod("100", "Top.Mod", needs("test.harness"))})
        with self.assertRaisesRegex(Failure, "test.harness.*core/main"):
            self.plan(steam, "100")

    def test_legacy_extra_available_with_and_without_the_tested_mod(self):
        proj = self.project(
            SETTINGS.replace(
                'scenarios = ["main"]',
                'scenarios = ["main", "remove"]\nwithout_mod = ["remove"]',
            )
        )
        loads = dict(workshop.group_loads(proj, ["core"], [self.workshop / "111"]))
        self.assertIn("some.mod", loads["core/main"])
        self.assertEqual(loads["core/remove"], {"some.mod"})

    def test_legacy_sibling_satisfies_a_mixed_dependency(self):
        steam = FakeSteam(
            {
                "100": self.mod(
                    "100",
                    "Top.Mod",
                    needs("test.harness", alternatives=["Lib.Mod"])
                    + needs("Lib.Mod", "steam://url/CommunityFilePage/101"),
                ),
                "101": self.mod("101", "Lib.Mod"),
            }
        )
        planned = self.plan(steam, "100")
        self.assertEqual([m.workshop_id for m in planned], ["101", "100"])
        self.assertEqual(steam.subscribed, ["100", "101"])

    def test_fallback_preserves_primary_link_and_transitive_order(self):
        url = "steam://url/CommunityFilePage/"
        steam = FakeSteam(
            {
                "100": self.mod(
                    "100",
                    "Top.Mod",
                    needs("Lib.Mod", url + "101", alternatives=["test.harness"]),
                ),
                "101": self.mod("101", "Lib.Mod", needs("Base.Mod", url + "102")),
                "102": self.mod("102", "Base.Mod"),
            }
        )
        planned = self.plan(steam, "100")
        self.assertEqual([m.workshop_id for m in planned], ["102", "101", "100"])
        self.assertEqual(steam.subscribed, ["100", "101", "102"])

    def test_fallback_cannot_use_a_reserved_primary_link(self):
        steam = FakeSteam(
            {
                "100": self.mod(
                    "100",
                    "Top.Mod",
                    needs(
                        "test.harness",
                        "steam://url/CommunityFilePage/999",
                        alternatives=["Lib.Mod"],
                    ),
                ),
            }
        )
        with self.assertRaisesRegex(Failure, "lib.mod.*no Workshop item"):
            self.plan(steam, "100")
        self.assertEqual(steam.subscribed, ["100"])

    def test_fallback_still_detects_cycles(self):
        url = "steam://url/CommunityFilePage/"
        steam = FakeSteam(
            {
                "100": self.mod(
                    "100",
                    "Top.Mod",
                    needs("Lib.Mod", url + "101", alternatives=["test.harness"]),
                ),
                "101": self.mod("101", "Lib.Mod", needs("Top.Mod", url + "100")),
            }
        )
        with self.assertRaisesRegex(Failure, "in a circle"):
            self.plan(steam, "100")
        self.assertEqual(steam.subscribed, ["100", "101"])

    def test_a_dependency_from_where_the_tests_have_it(self):
        """A mod's About.xml can name an item that is out of date: a group's item, else the installed one, comes first."""
        stale = "steam://url/CommunityFilePage/999"
        steam = FakeSteam({
            "100": self.mod("100", "Top.Mod", needs("Other.Mod", stale)),
            "111": self.workshop / "111",
            "222": self.workshop / "222",
            "300": self.mod("300", "Uses.Installed", needs("Installed.Lib", stale)),
            "555": self.workshop / "555",
        })  # fmt: skip
        write(self.workshop / "555/About/About.xml", about("installed.lib"))
        planned = self.plan(steam, "100", group_mods=())
        self.assertEqual([m.workshop_id for m in planned], ["111", "222", "100"])
        self.assertNotIn("999", steam.subscribed)
        planned = self.plan(steam, "300", group_mods=())
        self.assertEqual([m.workshop_id for m in planned], ["555", "300"])
        write(self.workshop / "556/About/About.xml", about("Installed.Lib"))
        with self.assertRaisesRegex(Failure, r"needs Installed.Lib by name \(installed.lib\), which more than one installed Workshop item has: 555 and 556\."):  # fmt: skip
            self.plan(steam, "300", group_mods=())

    def test_circular_item_links_and_package_conflicts_restore_subscriptions(self):
        url = "steam://url/CommunityFilePage/"
        self.mod("444", "Top.Mod", needs("Lib.Mod", url + "555"))
        self.mod("555", "Lib.Mod", needs("Wrong.Mod", url + "444"))
        self.mod("666", "SOME.mod")
        self.mod("777", "First.Mod", needs("Second.Mod", url + "888"))
        self.mod("888", "Second.Mod", needs("First.Mod", url + "777"))
        for item, message in (
            ("444", "needs wrong.mod, but Workshop item 444"),
            ("666", "which the group loads already from another item"),
            ("777", "the mods depend on each other in a circle"),
        ):
            with self.subTest(item=item):
                lib = self.library()
                status, output = self.command(
                    WiredSteam(lib), "add", item, "--group", "first"
                )
                self.assertEqual(status, 2, output)
                self.assertIn(message, output)
                self.assertEqual(lib.held(), ["111", "222"])
                self.assertEqual(
                    (self.root / self.proj.settings_path).read_text(), SETTINGS
                )

    def test_installed_alternative_precedes_a_stale_workshop_link(self):
        write(self.workshop / "555/About/About.xml", about("Alternative.Lib"))
        steam = FakeSteam(
            {
                "444": self.mod(
                    "444",
                    "Top.Mod",
                    needs(
                        "Missing.Lib",
                        "steam://url/CommunityFilePage/999",
                        alternatives=["alternative.lib"],
                    ),
                ),
                "555": self.workshop / "555",
            }
        )
        planned = self.plan(steam, "444")
        self.assertEqual([mod.workshop_id for mod in planned], ["555", "444"])
        self.assertEqual(steam.subscribed, ["444", "555"])

    def test_another_group_can_use_a_different_item_with_the_same_package_id(self):
        self.mod("444", "Some.Mod")
        lib = self.library()
        status, output = self.command(
            WiredSteam(lib), "add", "444", "--group", "baseline"
        )
        self.assertEqual(status, 0, output)
        self.assertIn(
            "WARNING: Workshop item 111 in another group is Some.Mod too", output
        )
        self.assertEqual(lib.held(), ["111", "222", "444"])
        self.assertIn(
            'workshop_id = "444"', (self.root / self.proj.settings_path).read_text()
        )

    def test_mods_that_need_each_other(self):
        steam = FakeSteam({
            "500": self.mod("500", "Cyc.A", needs("Cyc.B", "steam://url/CommunityFilePage/501")),
            "501": self.mod("501", "Cyc.B", needs("Cyc.A", "steam://url/CommunityFilePage/500")),
        })  # fmt: skip
        with self.assertRaisesRegex(
            Failure,
            r"in a circle, Cyc.A by name \(Workshop item 500\) needs Cyc.B by name \(Workshop item 501\) needs Cyc.A by"
            r" name \(Workshop item 500\)",
        ):
            self.plan(steam, "500")

    def test_one_package_id_twice_in_a_chain(self):
        """A.Mod needs B.Mod, which needs A.Mod from another item: a circle, found before that item is subscribed to."""
        url = "steam://url/CommunityFilePage/"
        steam = FakeSteam({
            "444": self.mod("444", "A.Mod", needs("B.Mod", url + "555")),
            "555": self.mod("555", "B.Mod", needs("A.Mod", url + "666")),
            "556": self.mod("556", "B.Mod", needs("C.Mod", url + "666")),
            "445": self.mod("445", "A.Mod", needs("B.Mod", url + "556")),
            "666": self.mod("666", "A.Mod"),
        })  # fmt: skip
        with self.assertRaisesRegex(Failure, r"in a circle, A.Mod by name \(Workshop item 444\) needs B.Mod by name \(Workshop item 555\) needs A.Mod by name \(Workshop item 444\)"):  # fmt: skip
            self.plan(steam, "444")
        self.assertEqual(steam.subscribed, ["444", "555"])
        with self.assertRaisesRegex(Failure, "needs c.mod, but Workshop item 666, which its About.xml names, is another mod: A.Mod"):  # fmt: skip
            self.plan(steam, "445")

    def test_the_group_s_mods_as_installed(self):
        """A mod the group or `base_mods` loads whose author changed its package ID, or that isn't installed, stops it
        before it subscribes to anything: else a dependency could look met by a mod that is another now."""
        steam = FakeSteam({"444": self.mod("444", "Top.Mod", needs("Some.Mod"))})
        for path, text, message in (
            (self.workshop / "111/About/About.xml", about("Some.Renamed"), f"Workshop item 111, Some Mod in the group, is Some.Renamed now, by its {self.workshop}/111/About/About.xml, not Some.Mod: give it its new package ID there first"),
            (self.workshop / "111/About/About.xml", None, f"can't tell which mod Workshop item 111, Some Mod in the group, is now: {self.workshop}/111/About/About.xml is missing or isn't a mod's. Subscribe to it first, with "),
            (self.workshop / "2009463077/About/About.xml", about("brrainz.other"), "Workshop item 2009463077, Harmony in tests.base_mods, is brrainz.other now"),
        ):  # fmt: skip
            with self.subTest(message):
                kept = path.read_text()
                if text is None:
                    path.unlink()
                else:
                    write(path, text)
                with self.assertRaises(Failure) as caught:
                    self.plan(steam, "444")
                self.assertIn(message, str(caught.exception))
                self.assertEqual(steam.subscribed, [])
                write(path, kept)
        self.assertEqual([m.workshop_id for m in self.plan(steam, "444")], ["444"])

    def test_an_item_whose_package_id_changed(self):
        """An item another group tests as another package ID is refused: fix that group's entry first."""
        url = "steam://url/CommunityFilePage/"
        steam = FakeSteam({
            "111": self.mod("111", "Some.Renamed"),
            "444": self.mod("444", "Top.Mod", needs("Some.Renamed", url + "111")),
        })  # fmt: skip
        with self.assertRaisesRegex(Failure, "Workshop item 111 is Some.Renamed now, but group first tests it as Some.Mod: give it its new package ID there first"):  # fmt: skip
            self.plan(steam, "444", group_mods=())

    def test_the_wrong_item_for_a_dependency(self):
        """An item that is another mod is refused before its own dependencies, even one that needs the right mod."""
        url = "steam://url/CommunityFilePage/"
        steam = FakeSteam({
            "100": self.mod("100", "Top.Mod", needs("Lib.Mod", url + "201")),
            "201": self.mod("201", "Not.Lib", needs("Lib.Mod", url + "202")),
            "202": self.mod("202", "Lib.Mod"),
            "700": self.mod("700", "Invalid-ID"),
        })  # fmt: skip
        with self.assertRaisesRegex(Failure, "needs lib.mod, but Workshop item 201, which its About.xml names, is another mod: Not.Lib"):  # fmt: skip
            self.plan(steam, "100")
        self.assertEqual(steam.subscribed, ["100", "201"])
        with self.assertRaisesRegex(Failure, "gives packageId 'Invalid-ID', which the game doesn't take: it must be"):  # fmt: skip
            self.plan(steam, "700")
        for item, package_id, problem in (("701", " Some.Pad ", "with nothing around them"), ("702", "Ludeon.RimWorld", "keeps the word Ludeon")):  # fmt: skip
            write(self.dir / f"items/{item}/About/About.xml", about("x").replace("<packageId>x</packageId>", f"<packageId>{package_id}</packageId>"))  # fmt: skip
            with self.assertRaisesRegex(Failure, f"Workshop item {item}'s .* gives packageId '{package_id}', which the game doesn't take: .*{problem}"):  # fmt: skip
                self.plan(FakeSteam({item: self.dir / f"items/{item}"}), item)
        planner = self.planner(steam)
        planner.planned.append(release.Mod("9", "some.MOD", "Copy"))
        with self.assertRaisesRegex(
            Failure, "Workshop items 111 and 9 would both be some.MOD in the group"
        ):
            planner.check_unique()

    def test_what_it_can_t_add(self):
        steam = FakeSteam({
            "100": self.mod("100", "Top.Mod", needs("Lib.Mod")),
            "200": self.mod("200", "Top.Mod", needs("Lib.Mod", "steam://url/CommunityFilePage/201")),
            "201": self.mod("201", "Not.Lib"),
            "300": self.mod("300", "some.mod"),
        })  # fmt: skip
        for item, message in (
            (
                "100",
                (
                    r"needs Lib.Mod by name \(lib.mod\), which no group tests and isn't installed, and its About.xml names no"
                    " Workshop item for it"
                ),
            ),
            (
                "200",
                "needs lib.mod, but Workshop item 201, which its About.xml names, is another mod",
            ),
            ("300", "is some.mod, which the group loads already from another item"),
        ):
            with self.subTest(item), self.assertRaisesRegex(Failure, message):
                self.plan(steam, item)

    def test_adding_a_group(self):
        self.mod(
            "100", "Top.Mod", needs("Other.Mod", "steam://url/CommunityFilePage/999")
        )
        lib = self.library()
        result, out = self.command(
            WiredSteam(lib), "add", "100", "--group", "fresh", "--config", "core"
        )
        self.assertEqual(result, 0, out)
        self.assertIn("Group fresh in Tests/Release/release.toml, with core, now loads: Some.Mod by name, Other.Mod by name, Top.Mod by name.", out)  # fmt: skip
        tests = release.load_config(
            (self.root / "Tests/Release/release.toml").read_text()
        ).tests
        assert tests is not None
        self.assertEqual(
            [m.workshop_id for m in tests.groups[-1].mods], ["111", "222", "100"]
        )
        self.assertEqual(lib.held(), ["100", "111", "222"])
        self.assertTrue(lib.shut_down)

    def test_adding_an_existing_item_does_not_open_steam_or_edit_settings(self):
        steam = mock.MagicMock()
        result, output = self.command(steam, "add", "111", "--group", "first")
        self.assertEqual(result, 0, output)
        self.assertIn("in group first already", output)
        steam.__enter__.assert_not_called()
        self.assertEqual((self.root / self.proj.settings_path).read_text(), SETTINGS)

    def test_runner_item_or_package_conflict_rolls_back_the_new_subscription(self):
        profile = write(
            self.root / "Tests/InGame/runner.toml",
            '[workshop]\n"test.harness" = "444"\n',
        )
        self.mod("444", "Different.Mod")
        self.mod("555", "Test.Harness")
        for item in ("444", "555"):
            with self.subTest(item=item):
                lib = self.library()
                result, output = self.command(
                    WiredSteam(lib), "add", item, "--group", "first"
                )
                self.assertEqual(result, 2, output)
                self.assertIn("conflicts with a runner mod", output)
                self.assertEqual(
                    [(op, number) for op, number, _, _ in lib.calls],
                    [("subscribe", int(item)), ("unsubscribe", int(item))],
                )
                self.assertEqual(lib.held(), ["111", "222"])
                self.assertEqual(
                    (self.root / self.proj.settings_path).read_text(), SETTINGS
                )
                self.assertEqual(
                    profile.read_text(), '[workshop]\n"test.harness" = "444"\n'
                )
                self.assertFalse(self.proj.tested_path.exists())

    def test_a_failed_add_puts_back_the_subscriptions(self):
        """Whatever stops it, the subscriptions are as before, by Steam's state, those there before included."""
        settings = self.root / "Tests/Release/release.toml"
        self.mod(
            "200", "Top.Mod", needs("Lib.Mod", "steam://url/CommunityFilePage/201")
        )
        self.mod("201", "Not.Lib")
        self.mod(
            "300",
            "Stalls.Mod",
            needs("Stalled.Lib", "steam://url/CommunityFilePage/301"),
        )
        self.mod("301", "Stalled.Lib")
        self.mod("302", "Fine.Mod")
        self.mod(
            "303", "Empty.Mod", needs("Empty.Lib", "steam://url/CommunityFilePage/304")
        )
        write(self.dir / "items/304/Readme.txt", "no About.xml")
        for item, subscribed, change, message, put_back in (
            ("200", (), None, "needs lib.mod, but Workshop item 201, which its About.xml names, is another mod: Not.Lib", ["201", "200"]),
            ("300", (), lambda lib: lib.stalled.add("301"), "downloading Workshop item 301: Steam didn't finish within 600 s", ["300", "301"]),
            ("300", ("300",), lambda lib: lib.stalled.add("301"), "downloading Workshop item 301", ["301"]),
            ("302", (), lambda lib: lib.lost.add(workshop.SUBSCRIBE_RESULT), "subscribing to Workshop item 302: Steam didn't finish within 60 s", ["302"]),
            ("303", (), None, "subscribing to Workshop item 304: Steam says it's installed, but its About/About.xml isn't in", ["303", "304"]),
            ("302", (), lambda lib: setattr(lib, "SteamAPI_ISteamUGC_DownloadItem", lambda u, i, h, real=lib.SteamAPI_ISteamUGC_DownloadItem: write(settings, SETTINGS + "# edited\n") and real(u, i, h)), "release.toml changed while workshop.py worked, so it wrote nothing", ["302"]),
        ):  # fmt: skip
            with self.subTest(item=item, message=message):
                write(settings, SETTINGS)
                lib = self.library(("111", "222", *subscribed))
                before = lib.held()
                if change is not None:
                    change(lib)
                result, out = self.command(
                    WiredSteam(lib), "add", item, "--group", "fresh", "--config", "core"
                )
                self.assertEqual(result, 2, out)
                self.assertIn(message, out)
                self.assertEqual(lib.held(), before)
                for undone in put_back:
                    self.assertIn(
                        f"Put Workshop item {undone} back as it was: not subscribed.",
                        out,
                    )
                self.assertEqual(out.count("Put Workshop item"), len(put_back))
                self.assertNotIn("WARNING", out)
                self.assertIn(settings.read_text(), (SETTINGS, SETTINGS + "# edited\n"))
                self.assertTrue(lib.shut_down)

    def test_what_stops_it_before_steam(self):
        with mock.patch.object(workshop, "project", return_value=self.proj), mock.patch.object(workshop, "places", return_value=self.place), mock.patch.object(workshop, "Steam") as steam:  # fmt: skip
            for args, message in (
                (
                    ["add", "444", "--group", "pair", "--config", "core"],
                    "group pair is there already, with core: leave out --config",
                ),
                (
                    ["add", "444", "--group", "new"],
                    "group new is new: give its configurations with --config, from core, Royalty",
                ),
                (
                    ["add", "444", "--group", "new", "--config", "all"],
                    "there's no configuration all",
                ),
                (
                    [
                        "add",
                        "444",
                        "--group",
                        "new",
                        "--config",
                        "core",
                        "--config",
                        "core",
                    ],
                    "give each configuration once with --config",
                ),
                (
                    ["add", "444", "--group", "a/b", "--config", "core"],
                    "can't name a group",
                ),
                (["add", "x", "--group", "pair"], "'x' isn't"),
                (
                    ["unsubscribe", "222"],
                    "Workshop item 222 is in release.toml's tests: take it out first",
                ),
                (
                    ["unsubscribe", "2009463077"],
                    "Workshop item 2009463077 is in release.toml's tests",
                ),
                (["remove", "111", "--group", "nope"], "there's no group nope"),
                (
                    ["remove", "999"],
                    (
                        "Workshop item 999 isn't in any group in Tests/Release/release.toml, so nothing changed. To"
                        " unsubscribe from an item no group loads: python3 "
                    ),
                ),
                (
                    ["remove", "333", "--group", "pair"],
                    "Workshop item 333 isn't in group pair",
                ),
                (
                    ["remove", "2009463077"],
                    "Workshop item 2009463077 isn't in any group",
                ),
            ):
                with self.subTest(args):
                    result, out = self.output(workshop.main, args)
                    self.assertEqual(result, 2)
                    self.assertIn(message, out)
            steam.assert_not_called()
        self.assertEqual(
            (self.root / "Tests/Release/release.toml").read_text(), SETTINGS
        )

    def test_removing_what_another_mod_needs(self):
        with mock.patch.object(workshop, "project", return_value=self.proj), mock.patch.object(workshop, "places", return_value=self.place), mock.patch.object(workshop, "Steam") as steam:  # fmt: skip
            result, out = self.output(
                workshop.main, ["remove", "111", "--group", "pair"]
            )
            self.assertEqual(result, 2)
            self.assertIn("these need Workshop item 111: Other Mod in group pair", out)
            (self.workshop / "222/About/About.xml").unlink()
            result, out = self.output(
                workshop.main, ["remove", "111", "--group", "pair"]
            )
            self.assertEqual(result, 2)
            self.assertIn(
                f"can't tell whether these need Workshop item 111: Other Mod in group pair, whose {self.workshop}/222/About/About.xml"
                " is missing or isn't a mod's. Nothing changed",
                out,
            )
            self.assertEqual(
                (self.root / "Tests/Release/release.toml").read_text(), SETTINGS
            )
            for text, says in (("<ModMetaData/>", "gives no packageId, not Other.Mod"), (about("Else.Mod"), "gives packageId Else.Mod, not Other.Mod")):  # fmt: skip
                write(self.workshop / "222/About/About.xml", text)
                result, out = self.output(
                    workshop.main, ["remove", "111", "--group", "pair"]
                )
                self.assertEqual(result, 2)
                self.assertIn(f"Other Mod in group pair, whose {self.workshop}/222/About/About.xml {says}. Nothing changed", out)  # fmt: skip
            # The item's mod has a new package ID, which the other mod needs.
            write(self.workshop / "111/About/About.xml", about("Some.New"))
            write(self.workshop / "222/About/About.xml", about("Other.Mod", dependencies=needs("Some.New")))  # fmt: skip
            result, out = self.output(
                workshop.main, ["remove", "111", "--group", "pair"]
            )
            self.assertEqual(result, 2)
            self.assertIn("these need Workshop item 111: Other Mod in group pair", out)
            result, out = self.output(
                workshop.main, ["remove", "111", "--group", "first"]
            )
            self.assertEqual(result, 0)
            self.assertIn("Removed group first", out)
            self.assertIn("Another group still loads it", out)
            steam.assert_not_called()

    def repository(self):
        tested = write(self.root / "Tests/tested-mods.tsv", workshop.MOD_HEADER + "\nLast.Mod\tworkshop 333\t1\t\t\tx\nSome.Mod\tworkshop 111\t1\t\t\ty\n")  # fmt: skip
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        write(
            self.root / "Tests/Harness/Checks.cs",
            '// "the Last Mod checks" need last.mod\n',
        )
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        return tested

    def test_settings_it_can_t_edit_stop_it_before_any_download(self):
        self.mod("444", "New.Mod")
        entry = '{ workshop_id = "333", package_id = "Last.Mod", name = "Last Mod" }'
        self.proj = self.project(
            SETTINGS.replace(f"mods = [\n    {entry},\n]", f"mods = [{entry}]")
        )
        lib = self.library(("111", "222", "333"))
        status, output = self.command(WiredSteam(lib), "add", "444", "--group", "last")
        self.assertEqual(status, 2, output)
        self.assertIn("Make the change by hand", output)
        self.assertNotIn("Subscribed to", output)
        self.assertEqual(lib.calls, [])

    def test_an_item_only_a_dropped_plan_needed_isn_t_kept(self):
        """New.Mod needs Harmony or Prov.C, and Dep.B or Prov.C. The first plan counts on the runner's Harmony, so it
        takes Dep.B. One launch has no Harmony, so the next plan takes Prov.C, which meets both."""
        self.proj = self.project(
            SETTINGS.replace(
                'scenarios = ["main"]',
                'scenarios = ["main", "gone"]\nwithout_mod = ["gone"]',
            )
        )
        self.mod("555", "Dep.B")
        self.mod("777", "Prov.C")
        url = "https://steamcommunity.com/sharedfiles/filedetails/?id="
        self.mod(
            "888",
            "New.Mod",
            needs("Prov.C", url + "777", alternatives=["brrainz.harmony"])
            + needs("Dep.B", url + "555", alternatives=["Prov.C"]),
        )
        for already in ((), ("555",)):
            with self.subTest(already=already):
                write(self.root / self.proj.settings_path, self.proj.text)
                lib = self.library(("111", "222", *already))
                status, output = self.command(
                    WiredSteam(lib), "add", "888", "--group", "new", "--config", "core"
                )
                self.assertEqual(status, 0, output)
                self.assertEqual(self.groups_now()["new"], ["777", "888"], output)
                self.assertEqual(
                    lib.held(), sorted(("111", "222", "777", "888", *already))
                )
                self.assertEqual(
                    "Unsubscribed from Workshop item 555 again" in output, not already
                )

    def groups_now(self):
        config = release.read_config(self.root)
        return {g.name: [m.workshop_id for m in g.mods] for g in config.tests.groups}

    def test_unsupported_toml_layouts_leave_files_and_subscriptions_alone(self):
        self.mod("444", "New.Mod")
        tested = self.repository()
        before = tested.read_bytes()
        spaced = SETTINGS.replace("[[tests.groups]]", "[[tests . groups]]")
        compact = SETTINGS.replace("},\n]", "}, ]")
        for text, args, reason in (
            (spaced, ["add", "444", "--group", "first"], "couldn't find group first"),
            (
                spaced,
                ["add", "444", "--group", "new", "--config", "core"],
                "couldn't find [[tests.groups]]",
            ),
            (spaced, ["remove", "222"], "couldn't match [[tests.groups]]"),
            (
                compact,
                ["add", "444", "--group", "first"],
                "couldn't find the end of group first's mods",
            ),
            (compact, ["remove", "222"], "couldn't find item 222's line"),
        ):
            with self.subTest(args=args, reason=reason):
                self.proj = self.project(text)
                lib = self.library()
                status, output = self.command(WiredSteam(lib), *args)
                self.assertEqual(status, 2, output)
                self.assertIn(reason, output)
                self.assertEqual(
                    (self.root / self.proj.settings_path).read_text(), text
                )
                self.assertEqual(tested.read_bytes(), before)
                self.assertEqual(lib.held(), ["111", "222"])

    def test_removing_a_sibling_retains_the_group_and_unrelated_records(self):
        tested = self.repository()
        previous = tested.read_bytes()
        lib = self.library()
        status, output = self.command(
            WiredSteam(lib), "remove", "222", "--group", "pair"
        )
        self.assertEqual(status, 0, output)
        self.assertIn("Took Workshop item 222 out of group pair", output)
        self.assertEqual(lib.held(), ["111"])
        self.assertEqual(tested.read_bytes(), previous)
        self.assertEqual(
            (self.root / self.proj.settings_path).read_text(),
            "".join(
                line
                for line in SETTINGS.splitlines(keepends=True)
                if 'workshop_id = "222"' not in line
            ),
        )

    def test_removal_accepts_an_alternative_provided_by_a_remaining_sibling(self):
        sibling = release.Mod("333", "Last.Mod", "Last Mod")
        text, _ = workshop.add_to_settings(self.proj, "pair", ("core",), [sibling])
        self.proj = self.project(text)
        write(self.workshop / "333/About/About.xml", about("Last.Mod"))
        write(
            self.workshop / "222/About/About.xml",
            about(
                "Other.Mod", dependencies=needs("Some.Mod", alternatives=["last.mod"])
            ),
        )
        tested = self.repository()
        previous = tested.read_bytes()
        lib = self.library(("111", "222", "333"))
        status, output = self.command(
            WiredSteam(lib), "remove", "111", "--group", "pair"
        )
        self.assertEqual(status, 0, output)
        self.assertIn("Another group still loads it", output)
        self.assertEqual(tested.read_bytes(), previous)
        self.assertEqual(lib.calls, [])
        groups = release.read_config(self.root).tests.groups
        self.assertEqual(
            {g.name: [m.workshop_id for m in g.mods] for g in groups},
            {"first": ["111"], "baseline": [], "pair": ["222", "333"], "last": ["333"]},
        )

    def test_removing_the_last_use(self):
        tested = self.repository()
        steam = mock.MagicMock()
        steam.__enter__.return_value.unsubscribe.return_value = True
        result, out = self.command(steam, "remove", "333")
        self.assertEqual(result, 0, out)
        steam.__enter__.return_value.unsubscribe.assert_called_once_with("333")
        self.assertEqual(
            tested.read_text(),
            workshop.MOD_HEADER + "\nSome.Mod\tworkshop 111\t1\t\t\ty\n",
        )
        self.assertNotIn(
            "Last.Mod", (self.root / "Tests/Release/release.toml").read_text()
        )
        self.assertIn("Unsubscribed from Workshop item 333.", out)
        self.assertIn("Tests/Harness/Checks.cs:1:", out)

    def test_mentions_uses_the_default_tested_file(self):
        proj = self.project(
            SETTINGS.replace('tested_mods = "Tests/tested-mods.tsv"', "")
        )
        write(proj.tested_path, "Last.Mod\n")
        self.repository()
        found = workshop.mentions(proj, ["Last.Mod"])
        self.assertTrue(any("Checks.cs" in line for line in found))
        self.assertFalse(any(proj.tested_name in line for line in found))

    def test_mentions_in_a_file_that_isn_t_utf8(self):
        (self.root / "Notes.txt").write_bytes(b"M\xfcller needs Last.Mod\n")
        self.repository()
        found = workshop.mentions(self.project(SETTINGS), ["Last.Mod"])
        self.assertIn("Notes.txt:1:M\ufffdller needs Last.Mod", found)

    def test_a_dependency_steam_keeps_refusing(self):
        """Steam answers each request for a dependency with too many requests: add stops after the third retry, and
        puts back the mod it subscribed to once the pause is over, changing no file."""
        url = "steam://url/CommunityFilePage/"
        self.mod("444", "Top.Mod", needs("Dep.Mod", url + "445"))
        self.mod("445", "Dep.Mod")
        clock, lib = SteppedClock(), self.library()
        lib.script[("subscribe", 445)] = [84] * 4
        result, out = self.command(WiredSteam(lib, clock), "add", "444", "--group", "new", "--config", "core")  # fmt: skip
        self.assertEqual(result, 2, out)
        self.assertIn("FAILED: subscribing to Workshop item 445: too many requests: try again later (result 84), after 3 retries over 105 s", out)  # fmt: skip
        self.assertEqual([(o, str(i), at) for o, i, at, _ in lib.calls], [("subscribe", "444", 0), ("subscribe", "445", 2), ("subscribe", "445", 17), ("subscribe", "445", 47), ("subscribe", "445", 107), ("unsubscribe", "444", 167)])  # fmt: skip
        self.assertIn("Put Workshop item 444 back as it was: not subscribed.", out)
        self.assertNotIn("WARNING", out)
        self.assertEqual(lib.held(), ["111", "222"])
        self.assertEqual(
            (self.root / "Tests/Release/release.toml").read_text(), SETTINGS
        )

    def test_putting_back_an_item_another_group_uses(self):
        """An item another group uses, subscribed to as a dependency, that Steam won't unsubscribe from again is named
        with its Workshop page, as workshop.py unsubscribe refuses it."""
        url = "steam://url/CommunityFilePage/"
        self.mod("444", "Top.Mod", needs("Some.Mod", url + "111") + needs("Dep.Mod", url + "445"))  # fmt: skip
        self.mod("445", "Dep.Mod")
        lib = self.library(subscribed=("222",))
        lib.script[("subscribe", 445)], lib.script[("unsubscribe", 111)] = [9], [2]
        result, out = self.command(WiredSteam(lib, SteppedClock()), "add", "444", "--group", "new", "--config", "core")  # fmt: skip
        self.assertEqual(result, 2, out)
        self.assertIn("  111, not subscribed before: unsubscribing from Workshop item 111: it failed (result 2). To put it back, unsubscribe from it in Steam, on its Workshop page, https://steamcommunity.com/sharedfiles/filedetails/?id=111: workshop.py unsubscribe refuses it, as Tests/Release/release.toml's tests use it\n", out)  # fmt: skip
        self.assertIn("Put Workshop item 444 back as it was: not subscribed.", out)
        self.assertEqual(lib.held(), ["111", "222"])
        self.assertEqual(
            (self.root / "Tests/Release/release.toml").read_text(), SETTINGS
        )

    def test_advice_by_release_toml_as_it_is_now(self):
        """Putting back an unsubscribe is left to the item's Workshop page whenever workshop.py unsubscribe would
        refuse it, by release.toml as it is when the advice is given."""
        steam = WiredSteam(FakeLibrary(self.dir))
        page = "To put it back, unsubscribe from it in Steam, on its Workshop page, https://steamcommunity.com/sharedfiles/filedetails/?id="  # fmt: skip
        command = r"To put it back: python3 -I \S*run\.py workshop "
        missing = Failure("there is no Tests/Release/release.toml; RELEASE.md, beside workshop.py, says what it holds")  # fmt: skip
        no_tests = self.project(SETTINGS.split("[tests]")[0])
        unreadable = (
            "workshop.py unsubscribe won't, as it can't read release.toml's tests"
        )
        in_use = "workshop.py unsubscribe refuses it, as Tests/Release/release.toml's tests use it"
        no_section = (
            "Tests/Release/release.toml has no [tests]: RELEASE.md says what it holds"
        )
        for name, found, item, was, advice in (
            ("missing", missing, "444", False, re.escape(f"{page}444: {unreadable} ({missing})")),
            ("no tests", no_tests, "444", False, re.escape(f"{page}444: {unreadable} ({no_section})")),
            ("in use", self.proj, "111", False, re.escape(f"{page}111: {in_use}")),
            ("not in use", self.proj, "444", False, command + "unsubscribe 444"),
            ("subscribe", missing, "111", True, command + "subscribe 111"),
        ):  # fmt: skip
            with self.subTest(name), mock.patch.object(workshop, "project", side_effect=found if isinstance(found, Exception) else (lambda found=found: found)):  # fmt: skip
                self.assertRegex(steam.how_to_put_back(item, was), f"^{advice}$")

    def test_an_item_added_to_a_group_meanwhile(self):
        """An item another invocation adds to a group while add downloads it is left to its Workshop page, as
        workshop.py unsubscribe would refuse it then."""
        settings = self.root / "Tests/Release/release.toml"
        line = (
            '    { workshop_id = "111", package_id = "Some.Mod", name = "Some Mod" },\n'
        )
        edited = SETTINGS.replace(line, line + '    { workshop_id = "444", package_id = "Top.Mod", name = "Top Mod" },\n')  # fmt: skip
        self.mod("444", "Top.Mod")
        lib = self.library()
        lib.script[("unsubscribe", 444)] = [2]
        download = lib.SteamAPI_ISteamUGC_DownloadItem

        def downloading(ugc, item, high_priority):
            write(settings, edited)
            return download(ugc, item, high_priority)

        lib.SteamAPI_ISteamUGC_DownloadItem = downloading

        def reread():
            text = settings.read_text()
            return workshop.Project(self.root, "Tests/Release/release.toml", text, release.load_config(text))  # fmt: skip

        result, out = self.command(WiredSteam(lib, SteppedClock()), "add", "444", "--group", "new", "--config", "core", project=reread)  # fmt: skip
        self.assertEqual(result, 2, out)
        self.assertIn("release.toml changed while workshop.py worked, so it wrote nothing", out)  # fmt: skip
        self.assertIn("  444, not subscribed before: unsubscribing from Workshop item 444: it failed (result 2). To put it back, unsubscribe from it in Steam, on its Workshop page, https://steamcommunity.com/sharedfiles/filedetails/?id=444: workshop.py unsubscribe refuses it, as Tests/Release/release.toml's tests use it\n", out)  # fmt: skip
        self.assertEqual(lib.held(), ["111", "222", "444"])

    def test_commands_with_spaces(self):
        """The commands it gives work as given, with spaces in the path."""
        here = self.dir / "my tools/run.py"
        with (
            contextlib.chdir(self.root),
            mock.patch.object(release, "COMMON", here.parent),
        ):
            own = workshop.own_command("unsubscribe", "1")
            for_repository = workshop.tool_command(self.proj, "remove", "1")
            write(self.root / "Tests/run.py", "# launcher")
            for_mod = workshop.own_command("subscribe", "1")
        prefix = ["python3", "-I", str(here), "workshop"]
        self.assertEqual(shlex.split(own), [*prefix, "unsubscribe", "1"])
        self.assertEqual(shlex.split(for_repository), [*prefix, "remove", "1"])
        self.assertEqual(
            shlex.split(for_mod),
            ["python3", "-I", "Tests/run.py", "workshop", "subscribe", "1"],
        )

    def test_a_stop_once_the_files_are_written(self):
        """Ctrl-C right after the last file is written: the files and the subscription stay changed, together."""
        tested = self.repository()
        settings = self.root / "Tests/Release/release.toml"
        real, calls = os.replace, []

        def replace(*args):
            real(*args)
            calls.append(args)
            if len(calls) == 2:
                os.kill(os.getpid(), signal.SIGINT)

        lib = self.library(("111", "222", "333"))
        with mock.patch.object(workshop.os, "replace", side_effect=replace):
            result, out = self.command(WiredSteam(lib), "remove", "333")
        self.assertEqual(result, 130, out)
        self.assertNotIn("Put Workshop item", out)
        self.assertEqual(lib.held(), ["111", "222"])
        self.assertNotIn("333", settings.read_text())
        self.assertNotIn("workshop 333", tested.read_text())

    def test_sigterm_stops_it_as_ctrl_c_does(self):
        before = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(workshop, "command_status", side_effect=lambda args: os.kill(os.getpid(), signal.SIGTERM)):  # fmt: skip
            result, out = self.output(workshop.main, ["status"])
        self.assertEqual((result, out), (143, "Stopped.\n"))
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_a_closed_terminal_does_not_stop_the_rollback(self):
        """SIGHUP with a request outstanding: nothing more can be printed, and both subscriptions are still undone."""

        class Terminal(io.StringIO):
            gone = False

            def write(self, text):
                self.flush()
                return super().write(text)

            def flush(self):
                if self.gone:
                    raise OSError(errno.EIO, "Input/output error")

        self.mod("444", "New.Mod")
        self.mod("555", "Slow.Mod")
        lib, terminal = self.library(), Terminal()
        lib.script[("subscribe", 555)] = [(1, 5)]
        callbacks = lib.SteamAPI_RunCallbacks

        def run_callbacks():
            if lib.queued and not terminal.gone:
                terminal.gone = True
                signal.raise_signal(signal.SIGHUP)
            callbacks()

        with (
            mock.patch.object(lib, "SteamAPI_RunCallbacks", run_callbacks),
            mock.patch.object(workshop, "project", return_value=self.proj),
            mock.patch.object(workshop, "places", return_value=self.place),
            mock.patch.object(workshop, "Steam", return_value=WiredSteam(lib)),
            contextlib.redirect_stdout(terminal),
        ):
            result = workshop.main(["subscribe", "444", "555"])
        self.assertEqual([c[:2] for c in lib.calls[:2]], [("subscribe", 444), ("subscribe", 555)])  # fmt: skip
        self.assertEqual(lib.held(), ["111", "222"])
        self.assertTrue(lib.shut_down)
        self.assertEqual(result, 129)
        self.assertNotIn("Waiting up to", terminal.getvalue())

    def test_output_lost_before_a_rollback_still_stops_the_command(self):
        lib = self.library()
        self.mod("444", "New.Mod")
        steam = WiredSteam(lib)
        with mock.patch.object(workshop, "say", side_effect=BrokenPipeError), self.assertRaises(BrokenPipeError):  # fmt: skip
            steam.say("anything")

    def test_failed_remove_reports_an_unsuccessful_resubscription(self):
        tested = self.repository()
        settings = self.root / "Tests/Release/release.toml"
        original = tested.read_bytes()
        lib = self.library(("111", "222", "333"))
        lib.script[("subscribe", 333)] = [9]
        replace = os.replace

        def fail_second_write(source, target):
            if target == tested:
                self.assertNotIn("Last.Mod", settings.read_text())
                raise OSError("cannot update the tested list")
            replace(source, target)

        with mock.patch.object(workshop.os, "replace", side_effect=fail_second_write):
            status, output = self.command(WiredSteam(lib), "remove", "333")
        self.assertEqual(status, 2, output)
        self.assertIn("cannot update the tested list", output)
        self.assertEqual(settings.read_text(), SETTINGS)
        self.assertEqual(tested.read_bytes(), original)
        self.assertFalse(list(self.root.rglob("*.tmp")))
        self.assertEqual(lib.held(), ["111", "222"])
        self.assertTrue(lib.shut_down)
        self.assertIn(
            "333, subscribed before: subscribing to Workshop item 333", output
        )
        self.assertIn("there is no such item (result 9)", output)
        self.assertIn("workshop subscribe 333", output)

    def test_remove_keeps_subscription_without_creating_a_test_record(self):
        tested = self.repository()
        tested.unlink()
        steam = mock.MagicMock()
        status, output = self.command(steam, "remove", "333", "--keep-subscribed")
        self.assertEqual(status, 0, output)
        steam.__enter__.assert_not_called()
        self.assertIn("stays subscribed", output)
        self.assertFalse(tested.exists())
        self.assertNotIn("Last.Mod", (self.root / self.proj.settings_path).read_text())

    def test_direct_subscriptions_only_change_items_that_need_it(self):
        self.mod("444", "New.Mod")
        lib = self.library(("111",))
        status, output = self.command(WiredSteam(lib), "subscribe", "111", "444")
        self.assertEqual(status, 0, output)
        self.assertIn("Already subscribed to Workshop item 111", output)
        self.assertIn("Subscribed to Workshop item 444", output)
        self.assertEqual(lib.held(), ["111", "444"])
        status, output = self.command(WiredSteam(lib), "unsubscribe", "444", "555")
        self.assertEqual(status, 0, output)
        self.assertIn("Unsubscribed from Workshop item 444", output)
        self.assertIn("Not subscribed to Workshop item 555", output)
        self.assertEqual(lib.held(), ["111"])
        self.assertEqual(
            [(op, item) for op, item, _, _ in lib.calls],
            [("subscribe", 444), ("unsubscribe", 444)],
        )

    def test_subscribe_failure_rolls_back_only_new_subscriptions(self):
        self.mod("444", "New.Mod")
        lib = self.library(("111",))
        lib.script[("subscribe", 555)] = [9]
        status, output = self.command(WiredSteam(lib), "subscribe", "111", "444", "555")
        self.assertEqual(status, 2, output)
        self.assertIn("subscribing to Workshop item 555", output)
        self.assertEqual(lib.held(), ["111"])
        self.assertEqual(
            [(op, item) for op, item, _, _ in lib.calls],
            [("subscribe", 444), ("subscribe", 555), ("unsubscribe", 444)],
        )
        self.assertTrue(lib.shut_down)

    def test_unsubscribe_rolls_back_earlier_items_on_refusal(self):
        lib = self.library(("444", "555"))
        lib.script[("unsubscribe", 555)] = [9]
        status, output = self.command(WiredSteam(lib), "unsubscribe", "444", "555")
        self.assertEqual(status, 2, output)
        self.assertIn("unsubscribing from Workshop item 555", output)
        self.assertEqual(lib.held(), ["444", "555"])
        self.assertEqual(
            [(op, item) for op, item, _, _ in lib.calls],
            [("unsubscribe", 444), ("unsubscribe", 555), ("subscribe", 444)],
        )
        self.assertTrue(lib.shut_down)

    def test_a_failed_remove_changes_nothing(self):
        tested = self.repository()
        settings = self.root / "Tests/Release/release.toml"
        before = tested.read_text()
        # Without Steam: neither file changes.
        result, out = self.command(mock.MagicMock(__enter__=mock.Mock(side_effect=Failure("Steam isn't running"))), "remove", "333")  # fmt: skip
        self.assertEqual(result, 2)
        self.assertIn("Steam isn't running", out)
        self.assertEqual((settings.read_text(), tested.read_text()), (SETTINGS, before))
        # Steam unsubscribes but its answer never comes; an edit made while Steam unsubscribes; an interruption between
        # the two files: the files and the subscription stay as they were.
        edited = before + "Added.Mod\tworkshop 9\t1\t\t\tz\n"
        real_replace = os.replace

        def interrupted():
            calls = []

            def replace(*args):
                calls.append(args)
                if len(calls) == 2:
                    raise KeyboardInterrupt
                real_replace(*args)

            return mock.patch.object(workshop.os, "replace", side_effect=replace)

        for name, change, result_wanted, message, kept in (
            ("lost answer", lambda lib: lib.lost.add(workshop.UNSUBSCRIBE_RESULT), 2, "unsubscribing from Workshop item 333: Steam didn't finish within 60 s", before),
            ("edit", lambda lib: setattr(lib, "SteamAPI_ISteamUGC_UnsubscribeItem", lambda ugc, item, real=lib.SteamAPI_ISteamUGC_UnsubscribeItem: write(tested, edited) and real(ugc, item)), 2, "tested-mods.tsv changed while workshop.py worked", edited),
            ("interruption", None, 130, "Stopped.", before),
        ):  # fmt: skip
            with self.subTest(name):
                write(tested, before)
                lib = self.library(("111", "222", "333"))
                if change is not None:
                    change(lib)
                with (
                    interrupted()
                    if name == "interruption"
                    else contextlib.nullcontext()
                ):
                    result, out = self.command(WiredSteam(lib), "remove", "333")
                self.assertEqual(result, result_wanted, out)
                self.assertIn(message, out)
                self.assertIn(
                    "Put Workshop item 333 back as it was: subscribed, as Steam downloads it again.",
                    out,
                )
                self.assertEqual(lib.held(), ["111", "222", "333"])
                self.assertEqual(
                    (settings.read_text(), tested.read_text()), (SETTINGS, kept)
                )
                self.assertEqual(sorted(p.name for p in self.root.rglob("*.tmp")), [])


class Files(unittest.TestCase):
    """`replace_files` writes all the files or none, and never over an edit made meanwhile."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.a = write(self.dir / "a.toml", "a\n")
        self.b = write(self.dir / "b.tsv", "b\n")
        self.other = write(self.dir / "a.toml.new", "someone's own file\n")
        self.changes = [(self.a, "a\n", "A\n"), (self.b, "b\n", "B\n")]

    def replacing(self, on_call):
        """os.replace, with `on_call(n, args)` before its nth call."""
        real, calls = os.replace, []

        def replace(*args):
            calls.append(args)
            on_call(len(calls), args)
            real(*args)

        return mock.patch.object(workshop.os, "replace", side_effect=replace)

    def texts(self):
        return self.a.read_text(), self.b.read_text()

    def tearDown(self):
        self.assertEqual(self.other.read_text(), "someone's own file\n")
        self.assertEqual(sorted(p.name for p in self.dir.glob("*.tmp")), [])

    def test_both_files(self):
        os.chmod(self.a, 0o640)
        workshop.replace_files(self.changes + [(self.dir / "new.txt", None, "new\n"), (self.dir / "a.toml.new", "someone's own file\n", "someone's own file\n")])  # fmt: skip
        self.assertEqual(self.texts(), ("A\n", "B\n"))
        self.assertEqual(stat.S_IMODE(self.a.stat().st_mode), 0o640)
        mask = os.umask(0)
        os.umask(mask)
        self.assertEqual(
            stat.S_IMODE((self.dir / "new.txt").stat().st_mode), 0o666 & ~mask
        )
        workshop.replace_files([(self.dir / "new.txt", "new\n", None)])
        self.assertFalse((self.dir / "new.txt").exists())

    def test_rollback_removes_a_new_file_unless_edited_meanwhile(self):
        path = self.dir / "new.tsv"
        changes = [(path, None, "new\n"), self.changes[1]]

        def fail(n, args):
            if n == 2:
                self.assertEqual(path.read_text(), "new\n")
                if edited:
                    path.write_text("user edit\n")
                raise OSError(28, "No space left on device", str(self.b))

        for edited in (False, True):
            with (
                self.subTest(edited=edited),
                self.replacing(fail),
                contextlib.redirect_stdout(io.StringIO()) as output,
                self.assertRaisesRegex(Failure, "couldn't write .*b.tsv"),
            ):
                workshop.replace_files(changes)
            self.assertEqual(self.b.read_text(), "b\n")
            if edited:
                self.assertEqual(path.read_text(), "user edit\n")
                self.assertIn("new.tsv, which was edited", output.getvalue())
            else:
                self.assertFalse(path.exists())
                self.assertNotIn("WARNING", output.getvalue())

    def test_a_failure_or_an_interruption_writes_neither(self):
        def fail(n, args):
            if n == 2:
                raise OSError(28, "No space left on device", str(self.b))

        with self.replacing(fail), self.assertRaisesRegex(Failure, "couldn't write .*b.tsv: No space left on device, so it changed nothing"):  # fmt: skip
            workshop.replace_files(self.changes)
        self.assertEqual(self.texts(), ("a\n", "b\n"))

        def interrupt(n, args):
            if n == 2:
                raise KeyboardInterrupt

        with self.replacing(interrupt), self.assertRaises(KeyboardInterrupt):
            workshop.replace_files(self.changes)
        self.assertEqual(self.texts(), ("a\n", "b\n"))

    def test_a_signal_right_after_a_replacement(self):
        """A signal that comes right after a file is moved into place waits until it is noted, so the file is put
        back."""
        real = os.replace

        def stop(signum, _):
            raise workshop.Stopped(signum)

        old = signal.signal(signal.SIGTERM, stop)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        for n, signum in ((1, signal.SIGINT), (2, signal.SIGINT), (1, signal.SIGTERM)):
            with self.subTest(n=n, signum=signum):
                calls = []

                def replace(*args, n=n, signum=signum, calls=calls):
                    real(*args)
                    calls.append(args)
                    if len(calls) == n:
                        os.kill(os.getpid(), signum)

                with mock.patch.object(workshop.os, "replace", side_effect=replace), self.assertRaises(KeyboardInterrupt):  # fmt: skip
                    workshop.replace_files(self.changes)
                self.assertEqual(self.texts(), ("a\n", "b\n"))
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_an_edit_while_putting_back(self):
        """An edit made while the old text is made ready to put back stays."""
        real_staged, real_replace, staging = workshop.staged, os.replace, []

        def staged(path, text):
            staging.append(path)
            if len(staging) == 3:
                write(self.a, "edited\n")
            return real_staged(path, text)

        def replace(*args):
            if Path(args[1]) == self.b:
                raise OSError(5, "Input/output error", str(self.b))
            real_replace(*args)

        with mock.patch.object(workshop, "staged", side_effect=staged), mock.patch.object(workshop.os, "replace", side_effect=replace), contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(Failure, "couldn't write"):  # fmt: skip
            workshop.replace_files(self.changes)
        self.assertEqual(self.texts(), ("edited\n", "b\n"))
        self.assertIn(
            "a.toml, which was edited after workshop.py wrote it", out.getvalue()
        )

    def test_an_edit_meanwhile_stays(self):
        # b edited after a is written: b is checked again before it is replaced, and a is put back.
        def edit_b(n, args):
            if n == 1:
                write(self.b, "edited\n")

        with self.replacing(edit_b), self.assertRaisesRegex(Failure, "b.tsv changed while workshop.py worked"):  # fmt: skip
            workshop.replace_files(self.changes)
        self.assertEqual(self.texts(), ("a\n", "edited\n"))
        # If someone edits `a` after the write and `b` fails, keep and report the edit to `a`.
        write(self.b, "b\n")

        def edit_a(n, args):
            if n == 2:
                write(self.a, "edited\n")
                raise OSError(5, "Input/output error", str(self.b))

        with self.replacing(edit_a), contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(Failure, "couldn't write"):  # fmt: skip
            workshop.replace_files(self.changes)
        self.assertEqual(self.texts(), ("edited\n", "b\n"))
        self.assertIn(
            "a.toml, which was edited after workshop.py wrote it", out.getvalue()
        )


class SteamStartup(unittest.TestCase):
    """Exercise the real context manager, including the setup WiredSteam bypasses."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        self.enterContext(
            mock.patch.object(workshop, "game_running", return_value=False)
        )
        self.lib = self.enterContext(mock.patch.object(ctypes, "CDLL")).return_value
        self.lib.SteamAPI_IsSteamRunning.return_value = True
        self.lib.SteamAPI_InitFlat.return_value = 0
        self.steam = workshop.Steam("fake.dylib")

    def test_offline_client_never_initializes_or_changes_subscriptions(self):
        self.lib.SteamAPI_IsSteamRunning.return_value = False
        with self.assertRaisesRegex(Failure, "Steam isn't running"), self.steam:
            self.fail("entered with Steam offline")
        self.lib.SteamAPI_InitFlat.assert_not_called()
        self.lib.SteamAPI_ISteamUGC_SubscribeItem.assert_not_called()
        self.lib.SteamAPI_ISteamUGC_UnsubscribeItem.assert_not_called()
        self.lib.SteamAPI_Shutdown.assert_not_called()

    def test_startup_failure_reports_the_library_message_or_code(self):
        def refuse(buffer):
            buffer.value = message
            return 3

        self.lib.SteamAPI_InitFlat.side_effect = refuse
        for message, reason in ((b"invalid app", "invalid app"), (b"", "code 3")):
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(Failure, reason),
                self.steam,
            ):
                self.fail("entered after failed initialization")
        self.lib.SteamAPI_InitSafe.assert_not_called()
        self.lib.SteamAPI_Shutdown.assert_not_called()
        self.assertIsNone(self.steam.lib)

    def test_older_library_uses_safe_initialization_only_when_flat_is_absent(self):
        del self.lib.SteamAPI_InitFlat
        self.lib.SteamAPI_InitSafe.side_effect = [False, True]
        with self.assertRaisesRegex(Failure, "didn't start"), self.steam:
            self.fail("entered after failed initialization")
        self.lib.SteamAPI_Shutdown.assert_not_called()
        with self.steam as steam:
            self.assertIs(steam.api, self.lib)
            for key in ("SteamAppId", "SteamGameId"):
                self.assertEqual(os.environ[key], str(workshop.APP_ID))
        self.lib.SteamAPI_Shutdown.assert_called_once_with()
        self.assertIsNone(self.steam.lib)

    def test_interface_selection_skips_missing_and_null_accessors(self):
        del self.lib.SteamAPI_SteamUGC_v030
        self.lib.SteamAPI_SteamUGC_v029.return_value = None
        self.lib.SteamAPI_SteamUGC_v028.return_value = 123
        self.lib.SteamAPI_SteamUtils_v015.return_value = 456
        with self.steam as steam:
            self.assertEqual((steam.ugc, steam.utils), (123, 456))
            self.lib.SteamAPI_SteamUGC_v029.assert_called_once_with()
            self.lib.SteamAPI_SteamUGC_v027.assert_not_called()
            self.assertIs(
                self.lib.SteamAPI_ISteamUGC_SubscribeItem.restype, ctypes.c_uint64
            )
        self.lib.SteamAPI_Shutdown.assert_called_once_with()

    def test_read_all_subscriptions_including_disabled_and_64_bit_ids(self):
        count = self.lib.SteamAPI_ISteamUGC_GetNumSubscribedItems
        read = self.lib.SteamAPI_ISteamUGC_GetSubscribedItems
        count.return_value = 2
        large = 2**53 + 7

        def fill(ugc, ids, capacity, include_disabled):
            self.assertEqual(
                (ugc, capacity, include_disabled), (self.steam.ugc, 2, True)
            )
            ids[:] = [large, 9]
            return 2

        read.side_effect = fill
        self.lib.SteamAPI_ISteamUGC_GetItemState.side_effect = [5, 1]
        with self.steam as steam:
            self.assertEqual(steam.subscriptions(), {str(large): 5, "9": 1})
            count.assert_called_with(steam.ugc, True)
            self.assertEqual(count.argtypes, [ctypes.c_void_p, ctypes.c_bool])
            self.assertEqual(
                read.argtypes,
                [
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_uint64),
                    ctypes.c_uint32,
                    ctypes.c_bool,
                ],
            )
        self.lib.SteamAPI_ISteamUGC_SubscribeItem.assert_not_called()
        self.lib.SteamAPI_ISteamUGC_UnsubscribeItem.assert_not_called()
        self.lib.SteamAPI_ISteamUGC_DownloadItem.assert_not_called()
        self.lib.SteamAPI_Shutdown.assert_called_once_with()

    def test_subscription_count_can_change_between_calls(self):
        count = self.lib.SteamAPI_ISteamUGC_GetNumSubscribedItems
        read = self.lib.SteamAPI_ISteamUGC_GetSubscribedItems
        count.side_effect = [0, 1, 2, 2, 2]

        def fill(ugc, ids, size, include_disabled):
            ids[:] = [11, 12][:size]
            return size

        read.side_effect = fill
        self.lib.SteamAPI_ISteamUGC_GetItemState.return_value = 1
        with self.steam as steam:
            self.assertEqual(steam.subscriptions(), {})
            read.assert_not_called()
            self.assertEqual(steam.subscriptions(), {"11": 1, "12": 1})
        self.assertEqual(read.call_count, 2)

    def test_short_duplicate_or_invalid_subscription_lists_fail_cleanly(self):
        self.lib.SteamAPI_ISteamUGC_GetNumSubscribedItems.return_value = 2
        read = self.lib.SteamAPI_ISteamUGC_GetSubscribedItems
        with self.steam as steam:
            for items in ([4], [4, 4], [4, 0]):

                def fill(ugc, ids, size, include_disabled, values=items):
                    ids[: len(values)] = values
                    return len(values)

                read.side_effect = fill
                with (
                    self.subTest(items=items),
                    self.assertRaisesRegex(Failure, "incomplete subscription"),
                ):
                    steam.subscriptions()
            self.lib.SteamAPI_ISteamUGC_GetItemState.assert_not_called()

    def test_missing_interface_shuts_down_a_partly_initialized_client(self):
        for version in range(9, 16):
            delattr(self.lib, f"SteamAPI_SteamUtils_v{version:03d}")
        with self.assertRaisesRegex(Failure, "no Utils interface"), self.steam:
            self.fail("entered without SteamUtils")
        self.lib.SteamAPI_Shutdown.assert_called_once_with()
        self.assertIsNone(self.steam.lib)


class SteamCalls(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        write(self.dir / "123/About/About.xml", about("Some.Mod"))
        self.lib = FakeLibrary(self.dir)
        self.steam = WiredSteam(self.lib).__enter__()
        self.enterContext(mock.patch.object(workshop, "unsubscribe_refusal", return_value=None))  # fmt: skip

    def test_subscribing_waits_for_the_download(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.steam.subscribe("123"), (True, self.dir / "123"))
        self.assertEqual(
            self.lib.states[123], workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED
        )
        self.assertEqual(self.steam.subscribe("123"), (False, self.dir / "123"))

    def test_unsubscribing(self):
        self.lib.states[123] = workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED
        self.assertTrue(self.steam.unsubscribe("123"))
        self.assertFalse(self.steam.unsubscribe("123"))

    def test_what_steam_refuses(self):
        self.lib.result = 9
        with self.assertRaisesRegex(
            Failure, "subscribing to Workshop item 123: there is no such item"
        ):
            self.steam.subscribe("123")
        self.lib.result = 77
        with self.assertRaisesRegex(Failure, "Steam answered with result 77"):
            self.steam.subscribe("123")
        self.lib.SteamAPI_ISteamUGC_SubscribeItem = lambda ugc, item: 0
        with self.assertRaisesRegex(Failure, "Steam refused the request"):
            self.steam.subscribe("123")

    def test_a_download_that_never_ends(self):
        self.lib.never_downloads = True
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(Failure, "downloading Workshop item 123: Steam didn't finish within 30 s"):  # fmt: skip
            self.steam.subscribe("123", timeout=30)
        self.assertIn("item 123: waiting for Steam to download it", out.getvalue())

    def test_an_item_with_no_mod(self):
        self.lib.folder = self.dir / "elsewhere"
        with self.assertRaisesRegex(Failure, "its About/About.xml isn't in"):
            self.steam.subscribe("123")

    def test_installed_state_without_install_info_cannot_supply_a_mod(self):
        self.lib.states[123] = workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED
        for success in (False, True):
            # Even a successful call can leave the output buffer empty.
            with (
                self.subTest(success=success),
                mock.patch.object(
                    self.lib,
                    "SteamAPI_ISteamUGC_GetItemInstallInfo",
                    return_value=success,
                ),
                self.assertRaisesRegex(
                    Failure,
                    "Steam says it's installed, but its About/About.xml isn't in None",
                ),
            ):
                self.steam.subscribe("123")
        self.assertEqual(self.lib.calls, [])
        self.assertEqual(self.lib.held(), ["123"])

    def test_failed_api_result_reconciles_an_applied_change_once(self):
        for success in (False, True):
            with self.subTest(success=success):
                _, lib, steam = self.stepped()

                def ambiguous(
                    utils, handle, buffer, size, callback, failed, success=success
                ):
                    # Return a plausible success in the buffer even though the call failed.
                    ctypes.memmove(buffer, workshop.CALL_RESULT.pack(1, 123), size)
                    ctypes.cast(failed, ctypes.POINTER(ctypes.c_bool))[0] = success
                    return success

                with (
                    mock.patch.object(
                        lib,
                        "SteamAPI_ISteamUtils_GetAPICallResult",
                        side_effect=ambiguous,
                    ),
                    self.assertRaisesRegex(Failure, "123: Steam gave no answer"),
                ):
                    steam.subscribe("123")
                self.assertEqual(lib.held(), ["123"])
                with self.quiet() as output:
                    steam.restore()
                    steam.restore()
                self.assertEqual(lib.held(), [])
                self.assertFalse(steam.pending)
                self.assertEqual(
                    [op for op, *_ in lib.calls], ["subscribe", "unsubscribe"]
                )
                self.assertNotIn("WARNING", output.getvalue())

    def test_what_it_puts_back(self):
        """Steam's state of each item it changed is put back as it was before, whatever Steam answered."""
        quiet = contextlib.redirect_stdout(io.StringIO())
        self.lib.never_downloads = True
        with quiet, self.assertRaisesRegex(Failure, "downloading Workshop item 123"):
            self.steam.subscribe("123", timeout=30)
        self.assertEqual(self.steam.before, {"123": False})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.steam.restore()
        self.assertEqual((self.lib.held(), out.getvalue()), ([], "Put Workshop item 123 back as it was: not subscribed.\n"))  # fmt: skip
        # Subscribed to already: nothing to put back.
        steam = WiredSteam(self.lib).__enter__()
        self.lib.states[123] = workshop.ITEM_SUBSCRIBED
        with quiet, self.assertRaisesRegex(Failure, "downloading Workshop item 123"):
            steam.subscribe("123", timeout=30)
        self.assertEqual(steam.before, {})
        # Unsubscribed, though Steam's answer never came: subscribed to again.
        self.lib.never_downloads = False
        self.lib.lost.add(workshop.UNSUBSCRIBE_RESULT)
        with self.assertRaisesRegex(Failure, "unsubscribing from Workshop item 123: Steam didn't finish within 60 s"):  # fmt: skip
            steam.unsubscribe("123")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        self.assertEqual(self.lib.held(), ["123"])
        self.assertIn("Put Workshop item 123 back as it was: subscribed, as Steam downloads it again.", out.getvalue())  # fmt: skip
        # What Steam won't put back is named.
        steam = WiredSteam(self.lib).__enter__()
        self.lib.lost = set()
        steam.unsubscribe("123")
        self.lib.result = 9
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        self.assertIn("WARNING: couldn't put back these subscriptions as they were: check them in Steam.\n  123, subscribed before: subscribing to Workshop item 123: there is no such item (result 9). To put it back: python3 ", out.getvalue())  # fmt: skip
        self.assertIn("run.py workshop subscribe 123\n", out.getvalue())

    def test_a_request_steam_applies_later(self):
        """Ctrl-C comes after Steam takes a request but before it applies it: workshop.py waits for it, then puts it
        back; when it never comes, or Ctrl-C comes again, it says so."""
        for wanted in (True, False):
            with self.subTest(wanted=wanted):
                lib = FakeLibrary(self.dir)
                if not wanted:
                    lib.states[123] = workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED
                steam = WiredSteam(lib).__enter__()
                lib.slow, lib.stop_at = 3, 1
                with self.assertRaises(KeyboardInterrupt):
                    steam.set_subscribed("123", wanted)
                self.assertEqual(lib.held(), [] if wanted else ["123"])
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    steam.restore()
                doing = "subscribing to" if wanted else "unsubscribing from"
                self.assertIn(f"Waiting up to 30 s for Steam to finish {doing} Workshop item 123...", out.getvalue())  # fmt: skip
                self.assertIn("Put Workshop item 123 back as it was", out.getvalue())
                self.assertNotIn("WARNING", out.getvalue())
                self.assertEqual(lib.held(), [] if wanted else ["123"])
        # Steam refuses it later: nothing to put back.
        lib = FakeLibrary(self.dir)
        steam = WiredSteam(lib).__enter__()
        lib.slow, lib.stop_at, lib.result = 3, 1, 9
        with self.assertRaises(KeyboardInterrupt):
            steam.set_subscribed("123", True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        self.assertEqual((lib.held(), steam.pending), ([], {}))
        self.assertNotIn("WARNING", out.getvalue())
        # Steam hasn't applied it within the time given: it may yet.
        lib = FakeLibrary(self.dir)
        steam = WiredSteam(lib).__enter__()
        lib.slow, lib.stop_at = 10**6, 1
        with self.assertRaises(KeyboardInterrupt):
            steam.set_subscribed("123", True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        self.assertIn("  123, not subscribed before: Steam hadn't finished subscribing to it within 30 s, and may yet. To put it back: python3 ", out.getvalue())  # fmt: skip
        # Ctrl-C again while it waits.
        lib.stop_at = lib.runs + 2
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        self.assertIn("  123, not subscribed before: Steam hadn't finished subscribing to it before workshop.py was stopped, and may yet. To put it back: ", out.getvalue())  # fmt: skip

    def stepped(self, lib=None):
        clock = SteppedClock()
        lib = lib or FakeLibrary(self.dir)
        return clock, lib, WiredSteam(lib, clock).__enter__()

    def times(self, lib):
        return [(operation, str(item), at) for operation, item, at, _ in lib.calls]

    def test_interrupted_restore_reconciles_pending_undo_before_retry(self):
        clock, lib, steam = self.stepped()
        self.subscribed_to(steam, ["1", "2"])
        clock.sleep(workshop.SPACING)
        # Interrupt the first undo after Steam accepted it but before answering.
        lib.script[("unsubscribe", 1)] = [(1, 3)]
        lib.stop_at = lib.runs + 1
        with self.quiet() as first:
            steam.restore()
        self.assertEqual(lib.held(), ["1", "2"])
        self.assertIn(
            "1, not subscribed before: Steam hadn't finished putting it back",
            first.getvalue(),
        )
        self.assertIn(
            "2, not subscribed before: stopped before it was put back", first.getvalue()
        )
        with self.quiet() as retry:
            steam.restore()
        self.assertEqual(lib.held(), [])
        self.assertFalse(steam.pending)
        self.assertNotIn("WARNING", retry.getvalue())
        self.assertEqual(
            [item for op, item, _, _ in lib.calls if op == "unsubscribe"], [1, 2]
        )

    def test_requests_wait_their_turn(self):
        """The first request goes at once, the next two seconds after the one before it began, whichever way, and a
        change that is made already takes no turn; time spent meanwhile counts."""
        clock, lib, steam = self.stepped()
        lib.states[2] = workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED
        self.assertTrue(steam.set_subscribed("1", True))
        self.assertFalse(steam.set_subscribed("1", True))
        self.assertTrue(steam.set_subscribed("2", False))
        clock.sleep(5)  # as on a download
        self.assertTrue(steam.set_subscribed("3", True))
        self.assertEqual(self.times(lib), [("subscribe", "1", 0), ("unsubscribe", "2", 2), ("subscribe", "3", 7)])  # fmt: skip

    def test_too_many_requests(self):
        """After result 84, the same change is asked for again, 15 then 30 seconds later, with a new request each time;
        the state before is noted once."""
        for wanted in (True, False):
            with self.subTest(wanted=wanted):
                _, lib, steam = self.stepped()
                if not wanted:
                    lib.states[123] = workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED
                operation = "subscribe" if wanted else "unsubscribe"
                lib.script[(operation, 123)] = [84, 84, 1]
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertTrue(steam.set_subscribed("123", wanted))
                self.assertEqual([at for *_, at in self.times(lib)], [0, 15, 45])
                self.assertEqual(len({handle for *_, handle in lib.calls}), 3)
                self.assertEqual((lib.held(), steam.before, steam.throttles), (["123"] if wanted else [], {"123": not wanted}, 0))  # fmt: skip
                for text in ("too many requests: try again later (result 84): retry 1 of 3", "retry 2 of 3", "  waiting 15 s, as Steam answered with too many requests", "  waiting 30 s"):  # fmt: skip
                    self.assertIn(text, out.getvalue())

    def test_a_late_answer_of_too_many_requests(self):
        """The pause after result 84 counts from when the answer came, whether workshop.py waited for it or put things
        back after Ctrl-C."""
        clock, lib, steam = self.stepped()
        lib.slow, lib.script[("subscribe", 123)] = 20, [84, 1]
        with self.quiet():
            steam.set_subscribed("123", True)
        first, second = lib.calls
        self.assertGreater(lib.answered_at[first[3]], 4)
        self.assertEqual(second[2], lib.answered_at[first[3]] + 15)
        # Ctrl-C while Steam has yet to answer a request for 2; its answer, 84, delays putting back 1.
        clock, lib, steam = self.stepped()
        steam.set_subscribed("1", True)
        lib.slow, lib.script[("subscribe", 2)], clock.stop_at = 40, [84], 3
        with self.assertRaises(KeyboardInterrupt):
            steam.set_subscribed("2", True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        late = lib.answered_at[lib.calls[1][3]]
        self.assertGreater(late, 3)
        self.assertEqual(self.times(lib)[2], ("unsubscribe", "1", late + 15))
        self.assertEqual(lib.held(), [])
        self.assertNotIn("WARNING", out.getvalue())

    def test_putting_back_after_too_many_requests(self):
        """Putting back waits out the pause Steam asked for, then asks once for each item; after another 84 it asks
        for no more, and names each item left with the command that puts it back."""
        _, lib, steam = self.stepped()
        steam.set_subscribed("1", True)
        steam.set_subscribed("2", True)
        lib.script[("subscribe", 3)] = [84] * 4
        with self.quiet(), self.assertRaisesRegex(workshop.Throttled, r"subscribing to Workshop item 3: too many requests: try again later \(result 84\), after 3 retries over 105 s"):  # fmt: skip
            steam.set_subscribed("3", True)
        lib.script[("unsubscribe", 1)] = [84]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        self.assertEqual(self.times(lib), [("subscribe", "1", 0), ("subscribe", "2", 2), ("subscribe", "3", 4), ("subscribe", "3", 19), ("subscribe", "3", 49), ("subscribe", "3", 109), ("unsubscribe", "1", 169)])  # fmt: skip
        self.assertEqual(lib.held(), ["1", "2"])
        text = out.getvalue()
        self.assertIn("  waiting 60 s, as Steam answered with too many requests", text)
        self.assertRegex(text, r"  1, not subscribed before: unsubscribing from Workshop item 1: too many requests: try again later \(result 84\)\. To put it back: python3 -I \S*run\.py workshop unsubscribe 1\n")  # fmt: skip
        self.assertRegex(text, r"  2, not subscribed before: unsubscribing from Workshop item 2: not asked, as Steam answered a request putting back another with too many requests\. To put it back: python3 -I \S*run\.py workshop unsubscribe 2\n")  # fmt: skip
        self.assertNotIn("3, not subscribed", text)

    def quiet(self):
        return contextlib.redirect_stdout(io.StringIO())

    def subscribed_to(self, steam, items):
        for item in items:
            steam.set_subscribed(item, True)

    def test_a_request_done_after_the_wait(self):
        """After Ctrl-C, a request Steam carries out once putting back stopped waiting for it is put back in its turn,
        and one it still hasn't is named, with the command; none is put back while still outstanding."""
        for runs, done in ((130, True), (400, False)):
            with self.subTest(done=done):
                clock, lib, steam = self.stepped()
                steam.set_subscribed("444", True)
                lib.script[("subscribe", 445)], lib.script[("unsubscribe", 444)], clock.stop_at = [(1, runs)], [(1, 4)], 3  # fmt: skip
                with self.assertRaises(KeyboardInterrupt):
                    steam.set_subscribed("445", True)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    steam.restore()
                calls, text = self.times(lib), out.getvalue()
                self.assertEqual(calls[:3], [("subscribe", "444", 0), ("subscribe", "445", 2), ("unsubscribe", "444", 33.25)])  # fmt: skip
                if done:
                    self.assertGreater(lib.answered_at[lib.calls[1][3]], 33.25)
                    self.assertEqual(calls[3:], [("unsubscribe", "445", 35.25)])
                    self.assertEqual(lib.held(), [])
                    self.assertIn("Put Workshop item 445 back as it was: not subscribed.", text)  # fmt: skip
                    self.assertNotIn("WARNING", text)
                else:
                    self.assertEqual(calls[3:], [])
                    self.assertRegex(text, r"  445, not subscribed before: Steam hadn't finished subscribing to it within 30 s, and may yet\. To put it back: python3 -I \S*run\.py workshop unsubscribe 445\n")  # fmt: skip

    def test_a_subscription_completed_only_after_its_last_turn_is_reported(self):
        clock, lib, steam = self.stepped()
        lib.script[("subscribe", 123)] = [(1, 4)]
        clock.stop_at = 0.25
        with self.assertRaises(KeyboardInterrupt):
            steam.set_subscribed("123", True)
        # One callback ran before interruption. Two more run in settle(0).
        # Deliver the last one during the final state check, after both turns.
        reconcile = steam.reconcile
        checks = 0

        def check():
            nonlocal checks
            checks += 1
            if checks == 3:
                lib.SteamAPI_RunCallbacks()
            reconcile()

        with (
            mock.patch.object(steam, "reconcile", side_effect=check),
            self.quiet() as output,
        ):
            steam.restore(settle=0)
        self.assertEqual(lib.held(), ["123"])
        self.assertEqual([op for op, *_ in lib.calls], ["subscribe"])
        self.assertIn("WARNING", output.getvalue())
        self.assertIn(
            "Steam finished subscribing to it only after its turn", output.getvalue()
        )
        self.assertIn("workshop unsubscribe 123", output.getvalue())

    def test_too_many_requests_after_the_wait(self):
        """Result 84 that comes once putting back stopped waiting for it holds back the requests after it."""
        clock, lib, steam = self.stepped()
        self.subscribed_to(steam, ("1", "2", "3"))
        lib.script[("subscribe", 4)], clock.stop_at = [(84, 130)], 7
        with self.assertRaises(KeyboardInterrupt):
            steam.set_subscribed("4", True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        late = lib.answered_at[lib.calls[3][3]]
        self.assertGreater(late, 37.25)
        self.assertEqual(self.times(lib)[4:], [("unsubscribe", "1", 37.25), ("unsubscribe", "2", late + 15), ("unsubscribe", "3", late + 17)])  # fmt: skip
        self.assertEqual(lib.held(), [])
        self.assertIn("  waiting 15 s, as Steam answered with too many requests", out.getvalue())  # fmt: skip
        self.assertNotIn("WARNING", out.getvalue())

    def test_late_answers_to_requests_putting_back(self):
        """What Steam answers too late to a request putting back a change, while workshop.py puts back others, is in the
        warning at the end: a change done after all isn't named, and result 84 stops the requests after it."""
        words = {84: r"too many requests: try again later \(result 84\)", 9: r"there is no such item \(result 9\)"}  # fmt: skip
        for result, held in ((1, []), (84, ["1", "3"]), (9, ["1"])):
            with self.subTest(result=result):
                _, lib, steam = self.stepped()
                self.subscribed_to(steam, ("1", "2", "3"))
                lib.script[("subscribe", 4)] = [9]
                with self.assertRaisesRegex(
                    Failure, r"there is no such item \(result 9\)"
                ):
                    steam.set_subscribed("4", True)
                lib.script[("unsubscribe", 1)], lib.script[("unsubscribe", 2)] = [(result, 244)], [(1, 12)]  # fmt: skip
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    steam.restore()
                asked = ["1", "2"] if result == 84 else ["1", "2", "3"]
                self.assertEqual([(o, i) for o, i, _ in self.times(lib)[4:]], [("unsubscribe", i) for i in asked])  # fmt: skip
                self.assertEqual(lib.held(), held)
                text = out.getvalue()
                self.assertNotIn("didn't finish within 60 s", text)
                if result == 1:
                    self.assertIn("Workshop item 1 is back as it was after all: not subscribed.", text)  # fmt: skip
                    self.assertNotIn("WARNING", text)
                else:
                    self.assertRegex(text, rf"  1, not subscribed before: unsubscribing from Workshop item 1: {words[result]}\. To put it back: python3 -I \S*run\.py workshop unsubscribe 1\n")  # fmt: skip
                if result == 84:
                    self.assertRegex(text, r"  3, not subscribed before: unsubscribing from Workshop item 3: not asked, as Steam answered a request putting back another with too many requests\. To put it back: python3 -I \S*run\.py workshop unsubscribe 3\n")  # fmt: skip

    def test_a_change_elsewhere_before_steam_answers(self):
        """An item changed elsewhere while Steam has yet to answer the request for it isn't counted as changed by
        Steam, whether Ctrl-C or the wait for the answer ran out first: once Steam refuses the request, putting back
        leaves the item as it is, after any pause."""
        stops = {
            # how it stops: when Steam answers, in callback runs from the request, and when the item changes elsewhere
            "Ctrl-C": (8, 3.25, 3.75),
            "no answer within 60 s": (247, 62.5, 63.25),
        }
        for stop, wanted, result in itertools.product(stops, (True, False), (84, 9)):
            with self.subTest(stop=stop, wanted=wanted, result=result):
                runs, changed, answered = stops[stop]
                clock, lib, steam = self.stepped()
                if not wanted:
                    lib.states.update({444: workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED, 445: workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED})  # fmt: skip
                operation, undo = ("subscribe", "unsubscribe") if wanted else ("unsubscribe", "subscribe")  # fmt: skip
                steam.set_subscribed("444", wanted)
                lib.script[(operation, 445)] = [(result, runs)]
                elsewhere = (lambda states=lib.states: states.__setitem__(445, workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED)) if wanted else (lambda states=lib.states: states.pop(445))  # fmt: skip
                clock.events.append((changed, elsewhere))
                if stop == "Ctrl-C":
                    clock.stop_at = 3
                    with self.assertRaises(KeyboardInterrupt):
                        steam.set_subscribed("445", wanted)
                else:
                    with self.assertRaisesRegex(
                        Failure, "Steam didn't finish within 60 s"
                    ):
                        steam.set_subscribed("445", wanted)
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    steam.restore()
                self.assertEqual(lib.answered_at[lib.calls[1][3]], answered)
                self.assertEqual(self.times(lib), [(operation, "444", 0), (operation, "445", 2), (undo, "444", answered + 15 if result == 84 else max(answered, 4))])  # fmt: skip
                self.assertEqual(lib.held(), ["445"] if wanted else ["444"])
                self.assertNotIn("WARNING", out.getvalue())

    def test_a_change_made_elsewhere_during_a_pause(self):
        """An item subscribed to elsewhere while workshop.py waits to ask again, after Steam refused its every
        request, is left as it is when putting back."""
        clock, lib, steam = self.stepped()
        steam.set_subscribed("1", True)
        lib.script[("subscribe", 5)] = [84]
        clock.events.append((7, lambda: lib.states.__setitem__(5, workshop.ITEM_SUBSCRIBED | workshop.ITEM_INSTALLED)))  # fmt: skip
        with self.quiet():
            self.assertFalse(steam.set_subscribed("5", True))
        self.assertEqual(steam.before, {"1": False})
        lib.script[("subscribe", 6)] = [9]
        with self.assertRaises(Failure):
            steam.set_subscribed("6", True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            steam.restore()
        self.assertEqual(self.times(lib), [("subscribe", "1", 0), ("subscribe", "5", 2), ("subscribe", "6", 17), ("unsubscribe", "1", 19)])  # fmt: skip
        self.assertEqual(lib.held(), ["5"])
        self.assertNotIn("WARNING", out.getvalue())

    def test_other_refusals_are_not_asked_again(self):
        """Any refusal but result 84, a limit reached among them, fails at once, and the item is forgotten."""
        _, lib, steam = self.stepped()
        lib.script[("subscribe", 7)] = [25]
        with self.assertRaisesRegex(Failure, r"^subscribing to Workshop item 7: a limit was reached \(result 25\)$"):  # fmt: skip
            steam.set_subscribed("7", True)
        self.assertEqual((len(lib.calls), steam.before, steam.pending), (1, {}, {}))

    def test_the_pause_starts_again_after_a_change(self):
        """Once a change is done, the next result 84 brings the shortest pause again."""
        _, lib, steam = self.stepped()
        lib.script[("subscribe", 8)], lib.script[("subscribe", 9)] = [84, 1], [84, 1]
        with self.quiet():
            steam.set_subscribed("8", True)
            steam.set_subscribed("9", True)
        self.assertEqual([at for *_, at in self.times(lib)], [0, 15, 17, 32])

    def test_leaving_puts_back_only_on_an_error(self):
        steam = WiredSteam(self.lib).__enter__()
        steam.set_subscribed("123", True)
        self.assertFalse(steam.__exit__(None, None, None))
        self.assertEqual((self.lib.held(), self.lib.shut_down), (["123"], True))
        steam = WiredSteam(self.lib).__enter__()
        steam.unsubscribe("123")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(
                steam.__exit__(KeyboardInterrupt, KeyboardInterrupt(), None)
            )
        self.assertEqual(self.lib.held(), ["123"])
        self.assertIsNone(steam.lib)

    def test_whether_the_game_runs(self):
        for code, running in ((0, True), (1, False)):
            with mock.patch.object(
                workshop.subprocess, "run", return_value=mock.Mock(returncode=code)
            ):
                self.assertEqual(workshop.game_running(), running)
        for code in (2, 3):
            with mock.patch.object(workshop.subprocess, "run", return_value=mock.Mock(returncode=code)), self.assertRaisesRegex(Failure, f"couldn't check whether RimWorld is running \\(pgrep exited with {code}\\)"):  # fmt: skip
                workshop.game_running()
        with mock.patch.object(workshop.subprocess, "run", side_effect=FileNotFoundError(2, "No such file")), self.assertRaisesRegex(Failure, "pgrep didn't run"):  # fmt: skip
            workshop.game_running()

    def test_starting(self):
        with mock.patch.object(workshop, "game_running", return_value=True), self.assertRaisesRegex(Failure, "RimWorld is running"):  # fmt: skip
            workshop.Steam(self.dir / "libsteam_api.dylib").__enter__()
        with mock.patch.object(workshop, "game_running", return_value=False), self.assertRaisesRegex(Failure, "couldn't load Steam's library"):  # fmt: skip
            workshop.Steam(self.dir / "libsteam_api.dylib").__enter__()

    def test_the_library_s_place(self):
        place = workshop.places({"RIMWORLD_DIR": "/games/RimWorld"})
        self.assertEqual(workshop.steam_library(place, {}), Path("/games/RimWorld/RimWorld.app/Contents/MacOS/libsteam_api.dylib"))  # fmt: skip
        self.assertEqual(
            workshop.steam_library(place, {"STEAM_API_LIB": "/x.dylib"}),
            Path("/x.dylib"),
        )


class CommandLine(unittest.TestCase):
    def test_sum(self):
        with tempfile.TemporaryDirectory() as d:
            write(Path(d) / "About/About.xml", "x")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(workshop.main(["sum", d]), 0)
            self.assertEqual(out.getvalue(), workshop.folder_sum(d) + "\n")
            with contextlib.redirect_stdout(out):
                self.assertEqual(workshop.main(["sum", str(Path(d) / "none")]), 2)

    def test_the_documented_commands(self):
        doc = workshop.__doc__ or ""
        for command in (
            "inventory",
            "status",
            "add",
            "remove",
            "subscribe",
            "unsubscribe",
            "list",
            "record",
            "sum",
            "game",
            "differ",
        ):
            usage = f"python3 -I Tests/run.py workshop {command}"
            self.assertIn(usage, doc)
            given = doc.partition(usage)[2].partition("python3 -I")[0]
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                workshop.main([command, "--help"])
            for option in set(re.findall(r"--[a-z-]+", out.getvalue())) - {"--help"}:
                with self.subTest(command=command, option=option):
                    self.assertIn(option, given)
        self.assertIn("workshop.py", (HERE / "RELEASE.md").read_text())


if __name__ == "__main__":
    unittest.main()
