"""Tests of xmlcheck.py, each on a mod written for it in a folder of its own. Copy this file with xmlcheck.py.

`python3 -m unittest discover -s <the folder holding both>`
"""

import contextlib
import io
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import xmlcheck

ABOUT = """<?xml version="1.0" encoding="utf-8"?>
<ModMetaData>
  <name>Example</name>
  <author>Someone</author>
  <packageId>someone.example</packageId>
  <modVersion>1.2.3</modVersion>
  <supportedVersions>
    <li>1.7</li>
  </supportedVersions>
  <modDependencies>
    <li>
      <packageId>brrainz.harmony</packageId>
      <displayName>Harmony</displayName>
      <steamWorkshopUrl>steam://url/CommunityFilePage/2009463077</steamWorkshopUrl>
    </li>
  </modDependencies>
  <loadAfter>
    <li>brrainz.harmony</li>
  </loadAfter>
  <description>An example.</description>
</ModMetaData>
"""
MANIFEST = """<Manifest>
  <identifier>Example</identifier>
  <version>1.2.3</version>
  <manifestUri>https://example.com/Manifest.xml</manifestUri>
</Manifest>
"""
KEYED = """<LanguageData>
  <Example.Hello>Hello, {NAME}.</Example.Hello>
  <Example.Count>{COUNT} {COUNT_multiple ? times : time}, by {PAWN_definite}</Example.Count>
</LanguageData>
"""


class Base(unittest.TestCase):
    def setUp(self):
        # Removed at the end of the test, each folder, as a test with subtests calls this again for each.
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write(self, files):
        for path, text in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text if isinstance(text, bytes) else text.encode())

    def mod(self, **changes):
        files = {
            "Mod/About/About.xml": ABOUT,
            "Mod/About/Manifest.xml": MANIFEST,
            "Mod/1.7/Assemblies/Example.dll": b"MZ",
            "Mod/Languages/English/Keyed/Example.xml": KEYED,
        }
        files.update(changes)
        self.write({p: t for p, t in files.items() if t is not None})

    def problems(self, **options):
        return [f"{p}:{n}: {m}" for p, n, m in xmlcheck.check(self.root, **options)]

    def about(self, old, new):
        self.assertIn(old, ABOUT)
        self.mod(**{"Mod/About/About.xml": ABOUT.replace(old, new)})
        return self.problems()


class Files(Base):
    def test_a_wrong_root_is_reported_for_each_kind_of_mod_file(self):
        roots = {
            "Mod/About/About.xml": "ModMetaData",
            "Mod/About/Manifest.xml": "Manifest",
            "Mod/LoadFolders.xml": "loadFolders",
            "Mod/Defs/A.xml": "Defs",
            "Mod/Patches/A.xml": "Patch",
            "Mod/Languages/English/Keyed/Example.xml": "LanguageData",
            "Mod/Languages/English/DefInjected/ThingDef/A.xml": "LanguageData",
        }
        self.write(dict.fromkeys(roots, "<Wrong/>"))
        self.assertCountEqual(
            self.problems(),
            [
                f"{name}:1: the root is <Wrong>, not <{root}>"
                for name, root in roots.items()
            ],
        )

    def test_a_good_mod(self):
        self.mod()
        self.assertEqual(self.problems(), [])

    def test_any_xml_file_not_well_formed(self):
        self.mod(**{"Docs/notes.xml": "<a>\n<b></a>\n"})
        self.assertEqual(
            self.problems(),
            ["Docs/notes.xml:2: not well-formed XML: mismatched tag, column 6"],
        )

    def test_project_files_and_stylesheets(self):
        self.write(
            {
                "a.csproj": "<Projekt/>",
                "b.xsl": "<xsl:stylesheet xmlns:xsl='http://www.w3.org/1999/XSL/Transform'/>",
                "c.xsl": "<html/>",
            }
        )
        self.assertEqual(
            self.problems(),
            [
                "a.csproj:1: the root is <Projekt>, not <Project>",
                "c.xsl:1: the root is <html>, not an XSL stylesheet",
            ],
        )

    def test_another_encoding(self):
        self.mod(
            **{
                "Mod/Languages/English/Keyed/Other.xml": '<?xml version="1.0" encoding="ISO-8859-1"?>\n<LanguageData/>'.encode(
                    "latin-1"
                )
            }
        )
        self.assertEqual(
            self.problems(),
            [
                "Mod/Languages/English/Keyed/Other.xml:1: the encoding is ISO-8859-1, not UTF-8 as the game reads it"
            ],
        )

    def test_an_encoding_python_cannot_read(self):
        # The parser stops at some encodings and at names it doesn't know. The
        # game ignores the declaration, so the rest of the file still counts.
        for name in ("gb2312", "shift_jis", "no-such-encoding"):
            with self.subTest(name):
                declared = f'<?xml version="1.0" encoding="{name}"?>\n'
                self.mod(
                    **{
                        "Mod/Defs/A.xml": declared + "<Defs/>",
                        "Mod/Defs/B.xml": declared + "<Defs><a></Defs>",
                        "Mod/Defs/C.xml": "<Defs>",
                    }
                )
                problems = self.problems()
                self.assertIn(
                    f"Mod/Defs/A.xml:1: the encoding is {name}, not UTF-8 as the game reads it",
                    problems,
                )
                for path in ("Mod/Defs/B.xml:2", "Mod/Defs/C.xml:1"):
                    self.assertTrue(
                        any(
                            p.startswith(f"{path}: not well-formed XML")
                            for p in problems
                        ),
                        problems,
                    )

    def test_only_the_paths_given(self):
        self.mod(**{"Docs/notes.xml": "<a>"})
        self.assertEqual(self.problems(paths=["Mod"]), [])

    def test_files_git_ignores_are_left_out(self):
        self.mod(**{".gitignore": "ignored/\n", "ignored/x.xml": "<a>"})
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True)
        self.assertEqual(self.problems(), [])


class About(Base):
    def test_invalid_metadata_fields_point_to_the_offending_element(self):
        for original, replacement, diagnostic in (
            (
                "<author>Someone</author>",
                "<author><li>Someone</li></author>",
                "4: <author> holds elements, not text",
            ),
            (
                "</name>",
                "</name><steamAppId>29410O</steamAppId>",
                "3: <steamAppId> isn't a number",
            ),
            ("<li>1.7</li>", "", "7: <supportedVersions> lists no version"),
            (
                "<modDependencies>",
                "<modDependencies><mod/>",
                "10: <modDependencies> holds <mod>, not <li>",
            ),
        ):
            with self.subTest(replacement=replacement):
                self.assertIn(
                    f"Mod/About/About.xml:{diagnostic}",
                    self.about(original, replacement),
                )

    def test_dependency_workshop_url_requires_steam_or_https(self):
        self.assertEqual(
            self.about(
                "steam://url/CommunityFilePage/2009463077", "http://example.org/item"
            ),
            [
                "Mod/About/About.xml:14: <steamWorkshopUrl> isn't a steam:// or https:// address"
            ],
        )

    def test_missing_elements(self):
        self.mod(**{"Mod/About/About.xml": "<ModMetaData><name>X</name></ModMetaData>"})
        self.assertEqual(
            self.problems(),
            [
                "Mod/About/About.xml:1: <author> or <authors> is missing",
                "Mod/About/About.xml:1: <description> is missing",
                "Mod/About/About.xml:1: <packageId> is missing",
                "Mod/About/About.xml:1: <supportedVersions> is missing",
                "Mod/About/About.xml:1: the version, 1.2.3, isn't given in About/About.xml <modVersion>",
            ],
        )

    def test_an_unknown_an_obsolete_and_a_repeated_element(self):
        problems = self.about(
            "<description>An example.</description>",
            "<description>A.</description><descripton/><targetVersion>1.7</targetVersion><name>Y</name>",
        )
        self.assertEqual(
            problems,
            [
                "Mod/About/About.xml:20: <ModMetaData> has an element <descripton> it doesn't take",
                "Mod/About/About.xml:20: <name> is given more than once",
                "Mod/About/About.xml:20: <targetVersion> is obsolete: the game ignores it: use <supportedVersions>",
            ],
        )

    def test_package_ids(self):
        for bad in (
            "someone",
            "someone..example",
            ".someone.example",
            "someone.example.",
            "some one.example",
            "a" * 61 + ".b",
            "someone.ludeon",
        ):
            with self.subTest(bad):
                problems = self.about(
                    "<packageId>someone.example</packageId>",
                    f"<packageId>{bad}</packageId>",
                )
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("Mod/About/About.xml:5: the package ID", problems[0])

    def test_lists(self):
        problems = self.about(
            "<li>brrainz.harmony</li>\n  </loadAfter>",
            "<li>brrainz.harmony</li><li>Brrainz.Harmony</li><li/><li>Biotech</li><mod>x.y</mod>\n  </loadAfter>",
        )
        self.assertEqual(
            problems,
            [
                "Mod/About/About.xml:18: 'Biotech' in <loadAfter> isn't a package ID the game takes",
                "Mod/About/About.xml:18: <loadAfter> holds <mod>, not <li>",
                "Mod/About/About.xml:18: Brrainz.Harmony is given twice in <loadAfter>",
                "Mod/About/About.xml:18: an empty <li> in <loadAfter>",
            ],
        )

    def test_supported_versions(self):
        problems = self.about(
            "<li>1.7</li>", "<li>1.7</li><li>1.7.5028</li><li>1.7</li>"
        )
        self.assertEqual(
            problems,
            [
                "Mod/About/About.xml:8: 1.7 is given twice in <supportedVersions>",
                "Mod/About/About.xml:8: the version '1.7.5028' isn't the game's major.minor, as 1.6",
            ],
        )

    def test_a_version_folder_not_supported(self):
        self.mod(**{"Mod/1.6/Assemblies/Example.dll": b"MZ"})
        self.assertEqual(
            self.problems(),
            [
                "Mod/About/About.xml:7: the mod has a folder 1.6, a version <supportedVersions> doesn't list"
            ],
        )

    def test_alternative_dependency_ids_follow_the_package_id_rules(self):
        end = "</displayName>"
        for items, expected in (
            ("<li>alt.mod</li>", []),
            (
                "<li>bad id</li>",
                [
                    "'bad id' in <alternativePackageIds> isn't a package ID the game takes"
                ],
            ),
            (
                "<li>alt.mod</li><li>ALT.Mod</li>",
                ["ALT.Mod is given twice in <alternativePackageIds>"],
            ),
        ):
            with self.subTest(items=items):
                problems = self.about(
                    end, end + f"<alternativePackageIds>{items}</alternativePackageIds>"
                )
                self.assertEqual(
                    problems,
                    [f"Mod/About/About.xml:13: {problem}" for problem in expected],
                )

    def test_dependencies(self):
        dependency = "<li><packageId>other.mod</packageId><displayName>Other</displayName><downloadUrl>https://example.com</downloadUrl></li>"
        problems = self.about(
            "  </modDependencies>",
            f"    {dependency}{dependency}<li><packageId>bad</packageId><downloadUrl>ftp://x</downloadUrl></li><li><displayName>X</displayName><url>y</url></li><li><packageId>someone.example</packageId><displayName>Me</displayName><steamWorkshopUrl>steam://x</steamWorkshopUrl></li>\n  </modDependencies>",
        )
        self.assertEqual(
            problems,
            [
                "Mod/About/About.xml:16: <downloadUrl> isn't a web address",
                "Mod/About/About.xml:16: <li> has an element <url> it doesn't take",
                "Mod/About/About.xml:16: a dependency without a <packageId>",
                "Mod/About/About.xml:16: the dependency  has neither <downloadUrl> nor <steamWorkshopUrl>",
                "Mod/About/About.xml:16: the dependency 'bad' isn't a package ID the game takes",
                "Mod/About/About.xml:16: the dependency bad has no <displayName>",
                "Mod/About/About.xml:16: the dependency other.mod is given twice",
                "Mod/About/About.xml:16: the mod depends on itself",
            ],
        )

    def test_contradictions(self):
        problems = self.about(
            "<description>",
            "<loadBefore><li>brrainz.harmony</li><li>someone.example</li></loadBefore><incompatibleWith><li>brrainz.harmony</li></incompatibleWith><description>",
        )
        self.assertEqual(
            problems,
            [
                "Mod/About/About.xml:20: <loadBefore> names this mod itself",
                "Mod/About/About.xml:20: brrainz.harmony is in <incompatibleWith> and also needed or ordered against",
                "Mod/About/About.xml:20: brrainz.harmony is in both <loadBefore> and <loadAfter>",
            ],
        )

    def test_by_version(self):
        problems = self.about(
            "<description>",
            "<descriptionsByVersion><v1.7>For 1.7.</v1.7><v1.6/><v1.7>Again</v1.7><version>x</version></descriptionsByVersion>"
            "<loadAfterByVersion><v1.7><li>bad</li></v1.7></loadAfterByVersion><description>",
        )
        self.assertEqual(
            problems,
            [
                "Mod/About/About.xml:20: 'bad' in <v1.7> isn't a package ID the game takes",
                "Mod/About/About.xml:20: <descriptionsByVersion> holds <version>, not a version as <v1.6>",
                "Mod/About/About.xml:20: <v1.6> is empty",
                "Mod/About/About.xml:20: <v1.7> is given twice in <descriptionsByVersion>",
            ],
        )

    def test_lists_as_the_game_reads_them_for_a_version(self):
        # An entry for the version the game runs takes the plain list's place, so its contradictions are the
        # version's own.
        problems = self.about(
            "<description>",
            "<incompatibleWithByVersion><v1.7><li>brrainz.harmony</li></v1.7></incompatibleWithByVersion>"
            "<loadBeforeByVersion><v1.7><li>brrainz.harmony</li></v1.7></loadBeforeByVersion><description>",
        )
        self.assertEqual(
            problems,
            [
                (
                    "Mod/About/About.xml:20: brrainz.harmony is in <incompatibleWith> and also needed or ordered"
                    " against, for 1.7"
                ),
                "Mod/About/About.xml:20: brrainz.harmony is in both <loadBefore> and <loadAfter>, for 1.7",
            ],
        )  # fmt: skip
        # An empty entry takes its place too, and one marked IsNull doesn't.
        conflict = "<incompatibleWith><li>brrainz.harmony</li></incompatibleWith>"
        self.assertEqual(
            self.about(
                "<description>",
                conflict + "<incompatibleWithByVersion><v1.7 /></incompatibleWithByVersion><description>",
            ),
            [],
        )  # fmt: skip
        self.assertEqual(
            self.about(
                "<description>",
                conflict + '<incompatibleWithByVersion><v1.7 IsNull="true" /></incompatibleWithByVersion><description>',
            ),
            ["Mod/About/About.xml:20: brrainz.harmony is in <incompatibleWith> and also needed or ordered against"],
        )  # fmt: skip
        # Marked IsNull, the whole element is ignored, and the plain lists don't conflict.
        self.assertEqual(
            self.about(
                "<description>",
                '<loadBeforeByVersion IsNull="true"><v1.7><li>brrainz.harmony</li></v1.7></loadBeforeByVersion><description>',
            ),
            [],
        )  # fmt: skip

    def test_a_description_for_a_version(self):
        self.assertEqual(
            self.about("<description>", "<descriptionsByVersion><v1.7>For 1.7.</v1.7></descriptionsByVersion><description>"),
            [],
        )  # fmt: skip

    def test_a_dependency_for_a_version_read_by_its_package_id(self):
        problems = self.about(
            "<description>",
            "<modDependenciesByVersion>\n    <v1.7>\n      <li>\n        <packageId>someone.example</packageId>\n"
            "        <displayName>Example</displayName>\n      </li>\n    </v1.7>\n  </modDependenciesByVersion>\n"
            "  <description>",
        )  # fmt: skip
        self.assertEqual(
            problems,
            [
                "Mod/About/About.xml:22: the dependency someone.example has neither <downloadUrl> nor <steamWorkshopUrl>",
                "Mod/About/About.xml:22: the mod depends on itself",
            ],
        )  # fmt: skip

    def test_an_empty_list_of_authors(self):
        self.assertEqual(
            self.about("<author>Someone</author>", "<authors/>"),
            ["Mod/About/About.xml:4: <authors> lists no author"],
        )
        self.assertEqual(self.about("<author>Someone</author>", "<authors><li>Someone</li></authors>"), [])  # fmt: skip

    def test_empty_text_and_a_bad_url(self):
        problems = self.about(
            "<description>An example.</description>", "<description/><url>none</url>"
        )
        self.assertEqual(
            problems,
            [
                "Mod/About/About.xml:20: <description> is empty",
                "Mod/About/About.xml:20: <url> isn't a web address: 'none'",
            ],
        )


class Publication(Base):
    repository = "https://github.com/owner/example"
    manifest = (
        "https://raw.githubusercontent.com/owner/example/main/Mod/About/Manifest.xml"
    )
    metadata = xmlcheck.Metadata("Example", repository, manifest)
    about_path = "Mod/About/About.xml"
    manifest_path = "Mod/About/Manifest.xml"

    def setUp(self):
        super().setUp()
        self.reviewed = ABOUT.replace(
            "An example.", f"An example.\r\nSource: {self.repository}\r\nMore."
        ).replace("</ModMetaData>", f"<url>{self.repository}</url></ModMetaData>")
        self.links = MANIFEST.replace(
            "https://example.com/Manifest.xml", self.manifest
        ).replace(
            "</Manifest>", f"<downloadUri>{self.repository}</downloadUri></Manifest>"
        )
        self.mod(
            **{
                self.about_path: self.reviewed,
                self.manifest_path: self.links,
                "Tests/Harness/About/About.xml": ABOUT,
            }
        )

    def review(self, **options):
        return self.problems(mod="Mod", metadata=self.metadata, **options)

    def test_publication_is_scoped_to_the_shipped_mod_and_requested_paths(self):
        self.assertEqual(self.review(), [])
        self.write({self.about_path: ABOUT})
        self.assertEqual(self.review(paths=[self.manifest_path]), [])
        self.assertEqual(self.problems(mod="Mod"), [])
        self.assertEqual(len(self.review()), 2)

    def test_display_name_address_and_source_line_are_exact(self):
        for old, new, problem in (
            ("<name>Example", "<name>Example ", "<name>"),
            ("<url>" + self.repository, "<url>" + self.repository + "-wrong", "<url>"),
            ("Source: ", "Other Source: ", "Source:"),
            (
                "Source: " + self.repository,
                "Source: " + self.repository + "/wiki",
                "Source:",
            ),
            ("Source: ", "source: ", "Source:"),
        ):
            with self.subTest(new=new):
                self.write({self.about_path: self.reviewed.replace(old, new)})
                issues = self.review()
                self.assertEqual(len(issues), 1, issues)
                self.assertIn(problem, issues[0])

    def test_manifest_must_use_its_branch_and_repository(self):
        for old, new, tag in (
            ("/main/", "/master/", "manifestUri"),
            ("/Mod/", "/Another/", "manifestUri"),
            (self.repository, self.repository + "/releases", "downloadUri"),
            (f"<downloadUri>{self.repository}</downloadUri>", "", "downloadUri"),
            (f"<manifestUri>{self.manifest}</manifestUri>", "", "manifestUri"),
        ):
            with self.subTest(tag=tag, new=new):
                self.write({self.manifest_path: self.links.replace(old, new)})
                issues = self.review()
                self.assertEqual(len(issues), 1, issues)
                self.assertIn(f"<{tag}>", issues[0])
        (self.root / self.manifest_path).unlink()
        self.assertIn("About/Manifest.xml", self.review()[0])
        self.assertEqual(
            self.problems(
                mod="Mod", metadata=xmlcheck.Metadata("Example", self.repository)
            ),
            [],
        )


class WorkshopAssets(Base):
    preview = "Mod/About/Preview.png"
    icon = "Mod/About/ModIcon.png"
    about_path = "Mod/About/About.xml"

    @staticmethod
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    def png(
        self,
        width=1,
        height=1,
        *,
        size=None,
        depth=8,
        color=2,
        interlace=0,
        chunks=None,
    ):
        header = struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, interlace)
        start = b"\x89PNG\r\n\x1a\n" + self.chunk(b"IHDR", header)
        if chunks is None:
            chunks = [zlib.compress(bytes(4))]
        end = b"".join(self.chunk(b"IDAT", part) for part in chunks)
        end += self.chunk(b"IEND", b"")
        if size is not None:
            start += self.chunk(b"paDg", bytes(size - len(start) - len(end) - 12))
        return start + end

    def test_only_the_reviewed_preview_needs_the_requested_ratio(self):
        repository = "https://github.com/owner/mod"
        metadata = xmlcheck.Metadata("Example", repository, preview_ratio=(16, 9))
        about = ABOUT.replace("An example.", f"Source: {repository}").replace(
            "</ModMetaData>", f"<url>{repository}</url></ModMetaData>"
        )
        self.mod(
            **{
                self.about_path: about,
                self.icon: self.png(),
                "Fixture/About/About.xml": ABOUT,
                "Fixture/About/Preview.png": self.png(),
            }
        )
        messages = []

        def check():
            return self.problems(mod="Mod", metadata=metadata, report=messages.append)

        self.assertIn("missing", check()[0])
        data = self.png(32, 18, chunks=[zlib.compress(bytes((32 * 3 + 1) * 18))])
        self.write({self.preview: data})
        self.assertEqual(check(), [])
        self.assertEqual(
            messages,
            [
                f"PASSED Preview.png has 16:9 dimensions and is smaller than 1 MiB (32 x 18, {len(data)} bytes)"
            ],
        )
        messages.clear()
        for bad, expected in (
            (self.png(), "expected a 16:9"),
            (data[:32], "IHDR"),
            (self.png(16, 9), "too short"),
            (self.png(size=1_048_576), "1,048,576 bytes"),
        ):
            with self.subTest(problem=expected):
                self.write({self.preview: bad})
                self.assertIn(expected, check()[0])
                self.assertEqual(messages, [])

    def test_preview_size_limit_is_exclusive_and_icon_has_no_preview_limit(self):
        self.mod(
            **{
                self.preview: self.png(size=1_048_575),
                self.icon: self.png(size=1_048_576),
            }
        )
        self.assertEqual(self.problems(), [])
        for size in (1_048_576, 1_048_577):
            with self.subTest(size=size):
                self.write({self.preview: self.png(size=size)})
                self.assertEqual(
                    self.problems(),
                    [
                        f"{self.preview}:1: the Workshop preview is {size:,} bytes and must be smaller than 1 MiB (1,048,576 bytes)"
                    ],
                )

    def test_both_named_images_need_a_png_container(self):
        image = self.png()
        for data, issue in (
            (b"\xff\xd8\xff\xe0JFIF", "signature"),
            (image[:24], "IHDR"),
            (image.replace(b"IHDR", b"iHDR"), "IHDR"),
            (self.png(width=0), "dimensions"),
            (self.png(height=0), "dimensions"),
            (self.png(width=2**31), "dimensions"),
            (image[:32] + bytes([image[32] ^ 1]) + image[33:], "CRC"),
            (image[:33] + image[-12:], "IDAT"),
            (image[:-12], "IEND"),
            (image + b"junk", "IEND"),
        ):
            with self.subTest(issue=issue):
                self.mod(**{self.preview: data, self.icon: data})
                problems = self.problems(paths=[self.about_path])
                self.assertEqual(len(problems), 2, problems)
                for name in (self.preview, self.icon):
                    self.assertTrue(
                        any(
                            p.startswith(name + ":1:") and issue in p for p in problems
                        ),
                        problems,
                    )
                self.assertEqual(self.problems(paths=["Mod/About/Manifest.xml"]), [])

    def test_preview_and_icon_remain_optional_until_declared(self):
        self.mod()
        self.assertEqual(self.problems(), [])
        self.write({self.icon: self.png()})
        problems = self.problems(mod="Mod", approved_files=["About/Preview.png"])
        self.assertIn(f"{self.preview}:1: listed in mod.files but missing", problems)
        self.assertIn(f"{self.icon}:1: not listed in mod.files", problems)

    def test_png_with_valid_chunk_checksums_needs_a_complete_stream_and_rows(self):
        compressed = zlib.compress(bytes(4))
        for data, problem in (
            (b"bad stream", "compressed"),
            (compressed[:-1] + bytes([compressed[-1] ^ 1]), "compressed"),
            (compressed[:-1], "incomplete"),
            (zlib.compress(bytes(3)), "too short"),
            (zlib.compress(bytes(5)), "too long"),
            (zlib.compress(b"\x05abc"), "filter"),
            (zlib.compress(bytes(1_000_000)), "too long"),
        ):
            with self.subTest(problem=problem, length=len(data)):
                image = self.png(chunks=[data])
                self.mod(**{self.preview: image, self.icon: image})
                problems = self.problems(paths=[self.about_path])
                self.assertEqual(len(problems), 2, problems)
                for path in (self.preview, self.icon):
                    self.assertTrue(
                        any(
                            p.startswith(path + ":1:") and problem in p
                            for p in problems
                        ),
                        problems,
                    )

    def test_png_scanlines_can_cross_chunks_and_output_blocks(self):
        # Each RGB row spans more than 64 KiB. Nonzero pixels expose a
        # misplaced filter check, even across an empty image data chunk.
        width = 22_000
        pixels = b"\xff" * (width * 3)
        rows = b"".join(bytes([f]) + pixels for f in range(5))
        for last in (4, 5):
            stream = zlib.compress(rows + bytes([last]) + pixels)
            image = self.png(
                width, 6, chunks=[stream[:1], b"", stream[1:-2], stream[-2:]]
            )
            self.mod(**{self.preview: image})
            if last == 4:
                self.assertEqual(self.problems(), [])
            else:
                self.assertIn("filter", " ".join(self.problems()))

    def test_png_packed_pixels_and_interlaced_passes(self):
        # Nine one-bit pixels need two bytes per row. In a 3 by 3
        # interlaced image the second and third passes have no pixels.
        for width, height, depth, color, interlace, lengths in (
            (9, 2, 1, 0, 0, [2, 2]),
            (3, 3, 16, 6, 1, [8, 8, 16, 8, 8, 24]),
            (5, 5, 1, 0, 1, [1] * 11),
        ):
            with self.subTest(width=width):
                rows = b"".join(b"\x04" + b"\xff" * n for n in lengths)
                for data in (rows, rows[:-1], rows + b"\0"):
                    image = self.png(
                        width,
                        height,
                        depth=depth,
                        color=color,
                        interlace=interlace,
                        chunks=[zlib.compress(data)],
                    )
                    self.mod(**{self.icon: image})
                    self.assertEqual(bool(self.problems()), data != rows)

    def test_png_indexed_colors_need_a_palette(self):
        rows = zlib.compress(bytes(2))
        for depth, before, problem in (
            (1, [bytes(3)], ""),
            (1, [bytes(6)], ""),
            (8, [bytes(768)], ""),
            (8, [], "no PLTE"),
            (1, [bytes(9)], "invalid or repeated palette"),
            (8, [bytes(771)], "invalid or repeated palette"),
            (8, [b""], "invalid or repeated palette"),
            (8, [bytes(4)], "invalid or repeated palette"),
            (8, [bytes(3), bytes(3)], "invalid or repeated palette"),
        ):
            with self.subTest(depth=depth, palettes=[len(p) for p in before]):
                image = self.png(depth=depth, color=3, chunks=[rows])
                palettes = b"".join(self.chunk(b"PLTE", p) for p in before)
                self.mod(**{self.icon: image[:33] + palettes + image[33:]})
                problems = self.problems()
                self.assertEqual(len(problems), bool(problem), problems)
                self.assertIn(problem, " ".join(problems))
        # Only indexed colors need one. After the image data it is too late.
        self.write({self.icon: self.png().replace(self.chunk(b"IEND", b""), self.chunk(b"PLTE", b"x") + self.chunk(b"IEND", b""))})  # fmt: skip
        self.assertEqual(self.problems(), [])
        end = self.chunk(b"IEND", b"")
        late = self.png(color=3, chunks=[rows]).replace(end, self.chunk(b"PLTE", bytes(3)) + end)  # fmt: skip
        self.write({self.icon: late})
        self.assertIn("no PLTE", " ".join(self.problems()))

    def test_png_large_dimensions_do_not_require_a_full_row_in_memory(self):
        self.mod(**{self.icon: self.png(width=2**31 - 1, height=2**31 - 1)})
        self.assertIn("too short", " ".join(self.problems()))

    def test_png_requires_one_contiguous_stream(self):
        stream = zlib.compress(bytes(4))
        first = self.chunk(b"IDAT", stream[:2])
        split = self.png(chunks=[stream[:2], stream[2:]])
        self.mod(**{self.icon: split})
        self.assertEqual(self.problems(), [])
        gap = split.replace(first, first + self.chunk(b"tEXt", b"Key\0Value"))
        self.write({self.icon: gap})
        self.assertIn("consecutive", " ".join(self.problems()))
        self.write({self.icon: self.png(chunks=[stream, stream])})
        self.assertIn("extra PNG IDAT", " ".join(self.problems()))
        self.write({self.icon: self.png(chunks=[stream + bytes(3)])})
        self.assertEqual(self.problems(), [])

    def test_icon_key_requires_a_local_texture_for_every_version(self):
        metadata = ABOUT.replace(
            "<description>", "<modIconPath>UI/Badge</modIconPath><description>"
        ).replace("<li>1.7</li>", "<li>1.7</li><li>1.6</li>")
        texture = "Mod/1.7/Textures/UI/Badge.png"
        self.mod(
            **{
                self.about_path: metadata,
                texture: self.png(),
                "Mod/1.6/Textures/UI/badge.png": self.png(),
                "Other/Textures/UI/Badge.png": self.png(),
                self.icon: self.png(),
            }
        )
        problems = self.problems()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(
            "<modIconPath> 'UI/Badge' has no matching texture in this mod for 1.6",
            problems[0],
        )
        self.write({"Mod/Common/Textures/UI/Badge.PNG": self.png()})
        self.assertEqual(self.problems(), [])
        self.write({texture: b"not a PNG"})
        self.assertEqual(self.problems(), [f"{texture}:1: missing PNG signature"])

    def test_icon_key_uses_unconditional_load_folders_and_the_shipping_list(self):
        key = "<modIconPath>UI/Badge</modIconPath>"
        target = "Art/Textures/UI/Badge.png"
        folders = '<loadFolders><v1.7><li IfModActive="author.extra">Art</li><li>/</li></v1.7></loadFolders>'
        self.mod(
            **{
                self.about_path: ABOUT.replace("<description>", key + "<description>"),
                "Mod/LoadFolders.xml": folders,
                "Mod/" + target: self.png(),
            }
        )
        self.assertIn("no matching texture", " ".join(self.problems()))
        self.write(
            {"Mod/LoadFolders.xml": folders.replace(' IfModActive="author.extra"', "")}
        )
        self.assertEqual(self.problems(mod="Mod", approved_files=[target]), [])
        self.assertEqual(
            self.problems(mod="Mod", approved_files=[]),
            [f"Mod/{target}:1: not listed in mod.files"],
        )

    def test_description_counts_utf8_bytes_after_xml_parsing(self):
        for text in ("x" * 8000, "&#233;" * 4000, "<![CDATA[" + "x" * 8000 + "]]>"):
            self.assertEqual(self.about("An example.", text), [])
        self.assertIn(
            "8,001 UTF-8 bytes",
            " ".join(self.about("An example.", "&#233;" * 4000 + "x")),
        )
        self.assertIn(
            "8,001 UTF-8 bytes",
            " ".join(
                self.about(
                    "<description>",
                    "<descriptionsByVersion><v1.7>"
                    + "x" * 8001
                    + "</v1.7></descriptionsByVersion><description>",
                )
            ),
        )

    def test_workshop_line_breaks_count_as_one_crlf_each(self):
        # Literal line endings are normalized by the XML parser. Numeric
        # references can also supply a carriage return or a complete pair.
        for newline in ("\n", "\r", "\r\n", "&#13;", "&#10;", "&#13;&#10;"):
            with self.subTest(newline=newline):
                text = "&#233;" * 3999 + newline
                self.assertEqual(self.about("An example.", text), [])
                problems = self.about("An example.", text + " ")
                self.assertIn("<description> is 8,001 UTF-8 bytes", " ".join(problems))
        override = (
            "<descriptionsByVersion><v1.7>"
            + "x" * 7997
            + "\n\n</v1.7></descriptionsByVersion>"
        )
        problems = self.about("<description>", override + "<description>")
        self.assertIn("<v1.7> is 8,001 UTF-8 bytes", " ".join(problems))

    def test_conditional_icons_are_checked_alongside_the_required_base(self):
        key = "<modIconPath>UI/Badge</modIconPath>"
        base = "Textures/UI/Badge.png"
        replacement = "Overlay/Textures/UI/Badge.png"
        self.mod(
            **{
                self.about_path: ABOUT.replace("<description>", key + "<description>"),
                "Mod/" + base: self.png(),
                "Mod/" + replacement: self.png(chunks=[b"bad stream"]),
            }
        )
        for condition in ("IfModActive", "IfModNotActive", "IfModActiveAll"):
            with self.subTest(condition=condition):
                folders = f'<loadFolders><v1.7><li>/</li><li {condition}="author.extra">Overlay</li></v1.7></loadFolders>'
                self.write({"Mod/LoadFolders.xml": folders})
                problems = self.problems(mod="Mod", approved_files=[base, replacement])
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith("Mod/" + replacement + ":1:"))
                self.assertIn("compressed", problems[0])
                self.assertEqual(self.problems(paths=["Mod/LoadFolders.xml"]), problems)
        self.write({"Mod/" + replacement: self.png()})
        self.assertEqual(
            self.problems(mod="Mod", approved_files=[base]),
            [
                f"Mod/{replacement}:1: not listed in mod.files",
            ],
        )
        self.assertEqual(
            self.problems(mod="Mod", approved_files=[base, replacement]), []
        )


class Versions(Base):
    def test_manifest(self):
        self.mod(
            **{
                "Mod/About/Manifest.xml": "<Manifest><identifier/><version>1.2.3</version><manifestUri>none</manifestUri><dependencies><li/></dependencies><other/></Manifest>"
            }
        )
        self.assertEqual(
            self.problems(),
            [
                "Mod/About/Manifest.xml:1: <Manifest> has an element <other> it doesn't take",
                "Mod/About/Manifest.xml:1: <identifier> is missing or empty",
                "Mod/About/Manifest.xml:1: <manifestUri> isn't a web address",
                "Mod/About/Manifest.xml:1: an empty <li> in <dependencies>",
            ],
        )

    def test_a_version_bumped_in_one_place(self):
        self.mod(**{"Mod/About/Manifest.xml": MANIFEST.replace("1.2.3", "1.2.4")})
        self.assertEqual(
            self.problems(),
            [
                "Mod/About/About.xml:1: the version differs: About/About.xml <modVersion>: 1.2.3; About/Manifest.xml <version>: 1.2.4"
            ],
        )

    def test_a_project_file_s_version(self):
        self.mod(
            **{
                "Example.csproj": "<Project><PropertyGroup><Version>1.2.4</Version></PropertyGroup></Project>"
            }
        )
        self.assertEqual(
            self.problems(version_files=["Example.csproj"]),
            [
                "Mod/About/About.xml:1: the version differs: About/About.xml <modVersion>: 1.2.3; About/Manifest.xml <version>: 1.2.3; Example.csproj <Version>: 1.2.4"
            ],
        )
        self.write(
            {
                "Example.csproj": "<Project><PropertyGroup><Version>1.2.3</Version><Version>1.2.3</Version></PropertyGroup></Project>"
            }
        )
        self.assertEqual(
            self.problems(version_files=["Example.csproj"])[0],
            "Example.csproj:1: <Version> is given 2 times, not once",
        )

    def test_which_mod_the_versions_are(self):
        self.mod(
            **{
                "Tests/Helper/About/About.xml": ABOUT.replace(
                    "someone.example", "someone.helper"
                ).replace("<modVersion>1.2.3</modVersion>", ""),
                "Example.csproj": "<Project><Version>1.2.3</Version></Project>",
            }
        )
        with self.assertRaises(ValueError):
            self.problems(version_files=["Example.csproj"])
        self.assertEqual(self.problems(mod="Mod", version_files=["Example.csproj"]), [])


class Translations(Base):
    def test_unclosed_nested_argument_is_reported_once_at_its_key(self):
        path = "Mod/Languages/English/Keyed/Example.xml"
        for value in ("{PAWN_gender ? {NAME", "{lookup: {NAME"):
            with self.subTest(value=value):
                self.mod(**{path: KEYED.replace("{NAME}", value)})
                self.assertEqual(
                    self.problems(),
                    [f"{path}:2: Example.Hello: a {{ that isn't closed"],
                )

    def test_keys_twice_empty_or_holding_elements(self):
        self.mod(
            **{
                "Mod/Languages/English/Keyed/More.xml": "<LanguageData>\n<Example.Hello>Again</Example.Hello>\n<Example.Empty> </Example.Empty>\n<Example.Nested><li>x</li></Example.Nested>\n</LanguageData>"
            }
        )
        self.assertEqual(
            self.problems(),
            [
                "Mod/Languages/English/Keyed/More.xml:2: Example.Hello is given twice, first in Mod/Languages/English/Keyed/Example.xml:2",
                "Mod/Languages/English/Keyed/More.xml:3: Example.Empty is empty",
                "Mod/Languages/English/Keyed/More.xml:4: Example.Nested holds elements, not text",
            ],
        )

    def test_grammar(self):
        self.assertEqual(
            xmlcheck.grammar_problems(
                "{A} {B_definite} {C_x ? {C} hits : one hit} {lookup: {D}; x} {0}"
            ),
            [],
        )
        self.assertEqual(
            xmlcheck.grammar_problems("{A {} } {B_multiple ? yes} {} {two words} x}"),
            [
                "a { inside {A {}, where the game reads one only in a choice's options or a function's arguments",
                "a } with no { before it",
                "a } with no { before it",
                "{A {}: the game reads the argument's name with its spaces, as 'A '",
                "{B_multiple ? yes} has a ? with no : after it",
                "an empty {}",
                "{two words} isn't an argument, a choice or a function",
            ],
        )
        self.assertEqual(xmlcheck.grammar_problems("{A"), ["a { that isn't closed"])
        self.assertEqual(
            xmlcheck.arguments("{A} {B_definite} {C_x ? {D} : e} {lookup: {E}}"),
            {"A", "B", "C", "D", "E"},
        )

    def test_bad_expressions_identify_the_key_and_line_in_the_language_file(self):
        path = "Mod/Languages/English/Keyed/Example.xml"
        for text, reason in (
            ("{: text}", "gives a function no name"),
            ("{PAWN_bad symbol}", "isn't an argument, a choice or a function"),
            ("{PAWN_gender ? he}", "has a ? with no : after it"),
        ):
            with self.subTest(text=text):
                self.mod(**{path: KEYED.replace("{NAME}", text)})
                self.assertEqual(
                    self.problems(), [f"{path}:2: Example.Hello: {text} {reason}"]
                )

    def test_grammar_as_the_game_reads_it(self):
        # The game keeps the spaces in an argument's name and sub-symbol, and before a function's name, so these
        # resolve nothing; it trims a sub-symbol's spaces only before a ?.
        cases = {
            "{PAWN_definite }": ["{PAWN_definite }: the game reads the sub-symbol with its spaces, as 'definite '"],
            "{ PAWN }": ["{ PAWN }: the game reads the argument's name with its spaces, as ' PAWN '"],
            "{COUNT ? a : b}": ["{COUNT ? a : b}: the game reads the argument's name with its spaces, as 'COUNT '"],
            "{lookup : x}": ["{lookup : x}: the game reads a function only with the : right after its name"],
            "{ lookup: x}": ["{ lookup: x}: the game reads the function's name with the space before it"],
            "{PAWN_gender ? he : she : it : x}": [
                "{PAWN_gender ? he : she : it : x} gives 4 options, where gender takes 2 or 3"
            ],
            # What it reads: a number with spaces, a sub-symbol's spaces before a ?, its escape for a brace, and
            # options that aren't split at a :.
            "{ 0 } {PAWN_gender ? he : she} {COUNT_multiple  ? times : time}": [],
            "{{0}} and {{x} are escapes": [],
            '{1_replace ? "a"-"b"}': [],
        }  # fmt: skip
        for text, problems in cases.items():
            with self.subTest(text):
                self.assertEqual(xmlcheck.grammar_problems(text), problems)
        self.assertEqual(
            xmlcheck.arguments("{ 0 } {{1}} {PAWN_gender ? a : b}"), {"0", "PAWN"}
        )

    def test_a_translation_in_common_follows_english_in_a_version_folder(self):
        # The game loads 1.7/, Common/ and the top together for 1.7.
        french = "<LanguageData><Example.Hello>Bonjour, {NAME}.</Example.Hello></LanguageData>"
        self.mod(
            **{
                "Mod/Languages/English/Keyed/Example.xml": None,
                "Mod/1.7/Languages/English/Keyed/Example.xml": KEYED,
                "Mod/Common/Languages/French/Keyed/Example.xml": french,
            }
        )
        self.assertEqual(self.problems(), [])

    def test_the_older_form_of_def_injected(self):
        injected = (
            "<LanguageData>\n<rep><path>Thing.label</path><trans>chose</trans></rep>\n"
            "<rep><path>Thing.label</path><trans>encore</trans></rep>\n<rep><path>Thing.x</path></rep>\n"
            "<Quest.root.slateRef><li>a</li><node>b</node></Quest.root.slateRef>\n</LanguageData>"
        )
        self.mod(**{"Mod/Languages/French/DefInjected/ThingDef/Things.xml": injected})
        where = "Mod/Languages/French/DefInjected/ThingDef/Things.xml"
        self.assertEqual(
            self.problems(),
            [
                f"{where}:3: Thing.label is given twice, first in {where}:2",
                f"{where}:4: a <rep> without its <path> and <trans>",
            ],
        )

    def test_another_language(self):
        french = "<LanguageData>\n<Example.Hello>Bonjour, {NAME_definite}.</Example.Hello>\n<Example.Count>{COUNTS} fois</Example.Count>\n<Example.Gone>x</Example.Gone>\n</LanguageData>"
        self.mod(**{"Mod/Languages/French/Keyed/Example.xml": french})
        self.assertEqual(
            self.problems(),
            [
                "Mod/Languages/French/Keyed/Example.xml:3: Example.Count leaves out English's arguments: COUNT, PAWN",
                "Mod/Languages/French/Keyed/Example.xml:3: Example.Count uses arguments English doesn't: COUNTS",
                "Mod/Languages/French/Keyed/Example.xml:4: Example.Gone isn't an English key",
            ],
        )

    def test_a_translation_without_english(self):
        self.mod(
            **{
                "Mod/Languages/English/Keyed/Example.xml": None,
                "Mod/1.7/Languages/French/Keyed/Example.xml": KEYED,
            }
        )
        self.assertEqual(
            self.problems(),
            [
                "Mod/1.7/Languages/French/Keyed/Example.xml:2: a French translation with no English to follow"
            ],
        )

    def test_english_at_the_top_counts_for_a_version_folder(self):
        french = "<LanguageData><Example.Hello>Bonjour, {NAME}.</Example.Hello></LanguageData>"
        self.mod(
            **{
                "Mod/1.7/Languages/French/Keyed/Example.xml": french,
                "Mod/1.7/Languages/German/Keyed/Empty.xml": "<LanguageData/>",
            }
        )
        self.assertEqual(self.problems(), [])

    def test_every_language_without_english(self):
        self.mod(
            **{
                "Mod/Languages/English/Keyed/Example.xml": None,
                "Mod/Languages/French/Keyed/A.xml": KEYED,
                "Mod/Languages/German/Keyed/A.xml": KEYED,
            }
        )
        self.assertEqual(
            self.problems(),
            [
                "Mod/Languages/French/Keyed/A.xml:2: a French translation with no English to follow",
                "Mod/Languages/German/Keyed/A.xml:2: a German translation with no English to follow",
            ],
        )

    def test_def_injected(self):
        injected = "<LanguageData>\n<Thing.label>chose</Thing.label>\n<Thing.label>encore</Thing.label>\n<Thing.empty></Thing.empty>\n<Thing.rules><li>a</li><x>b</x></Thing.rules>\n</LanguageData>"
        self.mod(**{"Mod/Languages/French/DefInjected/ThingDef/Things.xml": injected})
        self.assertEqual(
            self.problems(),
            [
                "Mod/Languages/French/DefInjected/ThingDef/Things.xml:3: Thing.label is given twice, first in Mod/Languages/French/DefInjected/ThingDef/Things.xml:2",
                "Mod/Languages/French/DefInjected/ThingDef/Things.xml:4: Thing.empty is empty",
                "Mod/Languages/French/DefInjected/ThingDef/Things.xml:5: Thing.rules holds <x>, not <li>",
            ],
        )


class LanguageRules(Base):
    """Each rule on a mistake it reports and on what the game reads."""

    german = "Mod/Languages/German/Keyed/Example.xml"

    @staticmethod
    def texts(*rows):
        return "<LanguageData>\n" + "\n".join(rows) + "\n</LanguageData>"

    def files(self, files, **options):
        """The problems of the mod with these files too, given by their paths in its Languages folder."""
        self.mod(**{"Mod/Languages/" + path: text for path, text in files.items()})
        found = self.problems(**options)
        return [f.removeprefix("Mod/Languages/") for f in found]

    def test_language_folder_names(self):
        hello = self.texts("<Example.Hello>Hallo, {NAME}.</Example.Hello>")
        for name in ("German", "German (Deutsch)", "SpanishLatin", "Catalan (Català)"):
            with self.subTest(name):
                self.setUp()
                self.assertEqual(self.files({f"{name}/Keyed/A.xml": hello}), [])
        rename = "the game has no language named {}, so it adds one: rename the folder to {}"  # fmt: skip
        for name, problem in {
            "german": rename.format("german", "German"),
            "GERMAN (Deutsch)": rename.format("GERMAN (Deutsch)", "German"),
            "German (deutsch)": rename.format("German (deutsch)", "German"),
            "Deutsch": (
                "the game has no language named Deutsch, so it adds one: use the English name, as German, or add a"
                " LanguageInfo.xml for a new language"
            ),
        }.items():
            with self.subTest(name):
                self.setUp()
                # Once for the folder, at its first file.
                files = {
                    f"{name}/Keyed/A.xml": hello,
                    f"{name}/Keyed/B.xml": self.texts(),
                }
                self.assertEqual(
                    self.files(files), [f"{name}/Keyed/A.xml:1: {problem}"]
                )

    def test_a_language_the_mod_adds(self):
        # Its own language worker can have functions and plurals the game's don't.
        text = self.texts(
            "<Example.Hello>{NAME_numCase ? a : b} {shout: {NAME}}</Example.Hello>"
        )
        files = {"Klingon/Keyed/A.xml": text}
        self.assertEqual(len(self.files(files)), 3)
        files["Klingon/LanguageInfo.xml"] = "<LanguageInfo/>"
        self.assertEqual(self.files(files), [])

    def test_both_names_of_a_language(self):
        files = {
            "German/Keyed/A.xml": self.texts(),
            "German (Deutsch)/Keyed/A.xml": self.texts(),
        }
        self.assertEqual(
            self.files(files),
            [
                (
                    "German/Keyed/A.xml:1: the game skips the folder German, as the mod also has German (Deutsch): keep"
                    " one of them"
                )
            ],
        )
        # The game looks for them in each folder it loads by itself.
        self.setUp()
        self.mod(
            **{
                "Mod/Languages/German/Keyed/A.xml": self.texts(),
                "Mod/1.7/Languages/German (Deutsch)/Keyed/A.xml": self.texts(),
            }
        )
        self.assertEqual(self.problems(), [])

    def test_files_the_game_reads(self):
        self.assertEqual(
            self.files(
                {
                    "German/LanguageInfo.xml": "<LanguageInfo/>",
                    "German/LangIcon.png": b"",
                    "German/FriendlyName.txt": "Deutsch",
                    "German/.DS_Store": b"",
                    "German/Keyed/More/A.xml": self.texts(),
                    "German/DefInjected/ThingDef/More/A.xml": self.texts(),
                    "German/Strings/Names/More/A.txt": "",
                    "German/WordInfo/Gender/Male.txt": "",
                    "German/WordInfo/Gender/Female.txt": "",
                    "German/WordInfo/Gender/Neuter.txt": "",
                    "German/WordInfo/plural.txt": "",
                    "German/WordInfo/case/plural.txt": "",
                    "German/Backstories/Backstories.xml": "<BackstoryTranslations/>",
                    "French.tar": b"",
                }
            ),
            [],
        )

    def test_files_the_game_never_reads(self):
        old = "the game's old name for {0}, which it reports as an error, and it skips any {0} beside it: rename the folder to {0}"  # fmt: skip
        for path, problem in {
            "German/A.xml": "the game never reads A.xml here: texts go in Keyed or DefInjected",
            "German/languageinfo.xml": "the game reads it only as LanguageInfo.xml",
            "German/keyed/A.xml": "Linux finds the folder only as Keyed: rename it",
            "German/Texts/A.xml": "the game never reads a folder Texts here",
            "German/CodeLinked/A.xml": old.format("Keyed"),
            "German/DefLinked/ThingDef/A.xml": old.format("DefInjected"),
            "German/Keyed/A.txt": "the game reads only .xml files in Keyed",
            "German/Keyed/A.XML": "the game reads only .xml files in Keyed",
            "German/DefInjected/A.xml": (
                "the game reads it only in a folder named for the type of Def in DefInjected"
            ),
            "German/Strings/A.txt": "the game reads it only in a folder of its own in Strings",
            "German/Strings/Names/A.xml": "the game reads only .txt files in Strings",
            "German/WordInfo/Plural.txt": (
                "the game looks a table up by its name in lower case, so Linux doesn't find it: rename it to"
                " WordInfo/plural.txt"
            ),
            "German/WordInfo/gender/male.txt": "Linux finds it only as WordInfo/Gender/Male.txt",
            "German/WordInfo/Gender/New.txt": (
                "the game reads only Male.txt, Female.txt, Neuter.txt in WordInfo/Gender"
            ),
            "German/WordInfo/plural.csv": "the game reads only .txt files in WordInfo",
            "German/Backstories/More.xml": "the game reads only Backstories.xml in Backstories",
            "German.xml": "the game never reads a file here: put it in a language's folder",
        }.items():
            with self.subTest(path):
                self.setUp()
                self.assertEqual(
                    self.files({path: self.texts()}), [f"{path}:1: {problem}"]
                )

    def test_a_folder_is_reported_once_and_under_each_of_its_files(self):
        files = {f"German/keyed/{n}.xml": self.texts() for n in "AB"}
        self.assertEqual(len(self.files(files)), 1)
        self.assertEqual(
            len(self.problems(paths=["Mod/Languages/German/keyed/B.xml"])), 1
        )

    def test_languages_needs_the_right_case_in_each_load_folder(self):
        # Avoid creating two folders differing only in case on macOS.
        for root in ("Mod/languages", "Mod/1.7/LANGUAGES", "Mod/Common/LanGuages"):
            with self.subTest(root):
                self.setUp()
                self.mod(**{"Mod/Languages/English/Keyed/Example.xml": None})
                names = [f"{root}/German/Keyed/{name}.xml" for name in "AB"]
                self.write(dict.fromkeys(names, self.texts()))
                wanted = [
                    f"{names[0]}:1: Linux finds the folder only as Languages: rename it"
                ]
                self.assertEqual(self.problems(), wanted)
                self.assertEqual(self.problems(paths=[names[1]]), wanted)

    def test_def_injected_types(self):
        entry = self.texts("<First.label>gut</First.label>")
        # The game ignores the name's case and a plural's s, and finds another mod's type by its namespace.
        for name in ("ThingDef", "thingdef", "ThingDefs", "Other.EventDef", "EventDef"):
            with self.subTest(name):
                self.setUp()
                self.write(
                    {"Mod/Defs/A.xml": "<Defs><EventDef Abstract='True'/></Defs>"}
                )
                self.assertEqual(
                    self.files({f"German/DefInjected/{name}/A.xml": entry}), []
                )
        for name, problem in {
            "ThingDeff": (
                "the game reads ThingDeff as ThingDef only because it leaves off a last letter it can't use:"
                " rename the folder to ThingDef"
            ),
            "ThinDef": (
                "no type of Def is named ThinDef, so the game skips the folder; another mod's type needs its"
                " namespace, as Namespace.TypeDef"
            ),
        }.items():
            with self.subTest(name):
                self.setUp()
                path = f"German/DefInjected/{name}/A.xml"
                self.assertEqual(self.files({path: entry}), [f"{path}:1: {problem}"])

    def test_def_injected_keys_need_a_dot(self):
        path = "German/DefInjected/ThingDef/A.xml"
        text = self.texts(
            "<Firstlabel>gut</Firstlabel>",
            "<rep><path>Secondlabel</path><trans>gut</trans></rep>",
            "<rep><path>Third[0]</path><trans>gut</trans></rep>",
            "<Fourth.label>gut</Fourth.label>",
        )
        self.assertEqual(
            self.files({path: text}),
            [
                f"{path}:{line}: {key} has no dot, so the game skips it: name the Def and its field, as {key}.label"
                for line, key in ((2, "Firstlabel"), (3, "Secondlabel"))
            ],
        )

    def test_bracket_and_dot_indices_are_the_same_injection(self):
        base = "German/DefInjected/ThoughtDef/"
        legacy = self.texts(
            "<rep><path>Example.stages[0].label</path><trans>Alt</trans></rep>"
        )
        modern = self.texts(
            "<Example.stages.0.label>Neu</Example.stages.0.label>",
            "<Example.stages.1.label>Anders</Example.stages.1.label>",
        )
        for first, second in ((legacy, modern), (modern, legacy)):
            with self.subTest(first):
                found = self.files({base + "A.xml": first, base + "B.xml": second})
                self.assertEqual(
                    found,
                    [
                        f"{base}B.xml:2: Example.stages.0.label is given twice, first in Mod/Languages/{base}A.xml:2"
                    ],
                )

    def test_plain_slate_references_are_text_but_xml_references_are_not(self):
        path = "German/DefInjected/QuestScriptDef/Test.xml"
        text = self.texts(
            "<A.root.slateRef>TODO</A.root.slateRef>",
            "<B.root.slateRef><x>TODO</x></B.root.slateRef>",
            "<C.root.slateRef>Fertig</C.root.slateRef>",
        )
        found = self.files({path: text})
        self.assertEqual(len(found), 1, found)
        self.assertIn(f"{path}:2: A.root.slateRef is still TODO", found[0])

    def test_sub_symbols(self):
        known = "{PAWN_nameDef} {0_labelShort} {PAWN_gender ? er : sie} {HEDIFF_labelNoun} {{A_x}}"  # fmt: skip
        self.assertEqual(xmlcheck.symbol_problems(known, "German"), [])
        self.assertEqual(
            xmlcheck.symbol_problems(
                "{PAWN_bogus} {COUNT_numcase ? {0_x} : b}", "German"
            ),
            [
                f"{{{text}}}: the game knows no {name} for any argument, so it shows nothing there"
                for text, name in (
                    ("PAWN_bogus", "bogus"),
                    ("0_x", "x"),
                    ("COUNT_numcase ? {0_x} : b", "numcase"),
                )
            ],
        )
        # Badly written ones are left to `grammar_problems`, so that each is reported once.
        self.assertEqual(xmlcheck.symbol_problems("{PAWN_bad symbol}", "German"), [])

    def test_gender_arguments_with_an_underscore(self):
        text = "{LOVER_sex ? he : she} {OTHER_sex ? he : she}"
        self.assertEqual(len(xmlcheck.symbol_problems(text, "English")), 2)
        self.assertEqual(
            xmlcheck.symbol_problems(text, "English", ("LOVER_sex", "OTHER_sex")), []
        )
        self.assertEqual(
            len(xmlcheck.symbol_problems(text, "English", ("LOVER_sex",))), 1
        )

    def test_functions(self):
        for text in (
            "{lookup: {0}; plural}",
            "{lookup: {0}; plural; 2}",
            "{lookup: {0}; plural; {1}}",
            '{replace: {0}; "a"-"b"; "c"-""}',
            '{replace: {0}; "{1}"-"b"}',
            "{replace: {0}; {1}}",
            "{Key:Cancel}",
        ):
            with self.subTest(text):
                self.assertEqual(xmlcheck.symbol_problems(text, "German"), [])
        for text, problem in {
            "{replce: {0}}": ": the game has no function replce, so it shows nothing there",
            "{0:F1}": ": the game has no function 0, so it shows nothing there",
            "{lookup: {0}}": " gives 1 argument, where lookup takes 2 or 3",
            "{lookup: a; b; 1; 2}": " gives 4 arguments, where lookup takes 2 or 3",
            "{lookup: {0}; plural; two}": ": lookup's third argument is a whole number, not 'two'",
            "{lookup: {0}; plural; -1}": ": lookup's third argument is a whole number, not '-1'",
            "{replace: {0}; a-b}": (
                """: replace takes "old"-"new" after its first argument, not 'a-b'"""
            ),
            '{replace: {0}; "a"-"b"; {1}-c}': (
                """: replace takes "old"-"new" after its first argument, not '{...}-c'"""
            ),
        }.items():
            with self.subTest(text):
                self.assertEqual(
                    xmlcheck.symbol_problems(text, "German"), [text + problem]
                )

    def test_replace_never_searches_for_an_empty_string(self):
        for text in (
            '{replace: abc; ""-"test"}',
            '{replace: {0}; "a"-"b"; ""-""}',
            '{0_replace ? ""-"test"}',
        ):
            with self.subTest(text):
                self.assertEqual(
                    xmlcheck.symbol_problems(text, "English"),
                    [text + ": replace needs nonempty text to search for"],
                )
        for text in (
            '{replace: abc; "a"-""}',
            '{0_replace ? "{1}"-""}',
            "{0_replace ? {1}}",
        ):
            self.assertEqual(xmlcheck.symbol_problems(text, "German"), [])

    def test_plurals_by_number(self):
        three, two = "{0_numCase ? a : b : c}", "{0_numCase ? a : b}"
        for language in ("Russian", "Russian (Русский)"):
            self.assertEqual(xmlcheck.symbol_problems(three, language), [])
            self.assertEqual(
                xmlcheck.symbol_problems(two + "{PAWN_age_numCase}", language),
                [
                    f"{two} gives 2 forms, where numCase takes 3",
                    "{PAWN_age_numCase} gives 0 forms, where age_numCase takes 3",
                ],
            )
        for language in ("English", "Ukrainian"):
            self.assertEqual(
                xmlcheck.symbol_problems(three, language),
                [
                    f"{three}: the game has numCase only in Russian, so it shows nothing there"
                ],
            )

    def test_the_rules_reach_keyed_files_with_the_mod_s_settings(self):
        text = self.texts("<Example.Hello>{NAME_sex ? a : b}</Example.Hello>")
        for allowed, count in (((), 1), (("NAME_sex",), 0)):
            settings = SimpleNamespace(
                key_prefix="Example.",
                test_languages=None,
                def_fields={},
                gender_arguments=allowed,
            )
            found = self.files(
                {"English/Keyed/Example.xml": text, "German/Keyed/Example.xml": text},
                mod="Mod",
                translations_config=settings,
            )
            self.assertEqual(len(found), count * 2, found)

    def test_named_gender_arguments_keep_their_full_names_and_choice_counts(self):
        settings = SimpleNamespace(
            key_prefix="Example.",
            test_languages=None,
            def_fields={},
            gender_arguments=("LOVER_sex", "LOVER_other"),
        )
        for translated, expected in (
            ("{LOVER_sex ? er : sie}", []),
            ("{LOVER_sex ? er : sie : es}", []),
            ("{LOVER_sex}", []),
            ("{LOVER_sex ? er}", ["no : after it"]),
            ("{LOVER_sex ? a : b : c : d}", ["4 options, where gender takes 2 or 3"]),
            (
                "{LOVER}",
                [
                    "leaves out English's arguments: LOVER_sex",
                    "uses arguments English doesn't: LOVER",
                ],
            ),
            (
                "{LOVER_other ? er : sie}",
                [
                    "leaves out English's arguments: LOVER_sex",
                    "uses arguments English doesn't: LOVER_other",
                ],
            ),
        ):
            with self.subTest(translated):
                found = self.files(
                    {
                        "English/Keyed/Example.xml": self.texts(
                            "<Example.Hello>{LOVER_sex ? he : she}</Example.Hello>"
                        ),
                        "German/Keyed/Example.xml": self.texts(
                            f"<Example.Hello>{translated}</Example.Hello>"
                        ),
                    },
                    mod="Mod",
                    translations_config=settings,
                )
                self.assertEqual(len(found), len(expected), found)
                for message in expected:
                    self.assertTrue(any(f.endswith(message) for f in found), found)

    def test_texts_broken_over_lines(self):
        broken = "is broken over lines in the XML"
        for text in ("Eins\n  zwei", "Eins\n\tzwei", "\n  Eins", "Eins\n"):
            for path, open_, close in (
                ("German/Keyed/Example.xml", "<Example.Plain>", "</Example.Plain>"),
                ("German/DefInjected/ThingDef/A.xml", "<A.label>", "</A.label>"),
                ("German/DefInjected/ThingDef/A.xml", "<A.b><li>", "</li></A.b>"),
                ("German/DefInjected/ThingDef/A.xml", "<rep><path>A.b</path><trans>", "</trans></rep>"),
            ):  # fmt: skip
                with self.subTest(text=text, open=open_):
                    self.setUp()
                    self.write(
                        {
                            "Mod/Languages/English/Keyed/B.xml": self.texts(
                                "<Example.Plain>One</Example.Plain>"
                            )
                        }
                    )
                    found = self.files({path: self.texts(open_ + text + close)})
                    self.assertEqual(len(found), 1, found)
                    self.assertIn(broken, found[0])
        # A break alone may be meant, and a separator needs its spaces.
        for text in ("One\ntwo", " and ", r"One\n  two"):
            self.assertFalse(xmlcheck.broken_line(text))
        slate = self.texts("<A.root.slateRef>\n  <x>1</x>\n</A.root.slateRef>")
        self.setUp()
        self.assertEqual(
            self.files({"German/DefInjected/QuestScriptDef/A.xml": slate}), []
        )

    def test_untranslated_entries(self):
        todo = self.texts("<Example.Hello>TODO</Example.Hello>")
        path = "German/Keyed/Example.xml"
        self.assertEqual(
            self.files({path: todo}),
            [
                (
                    f"{path}:2: Example.Hello is still TODO: translate it, or remove it so that the game shows the"
                    " English text"
                )
            ],
        )
        # In English it is reported there alone, not as each translation's missing arguments.
        self.setUp()
        english = "English/Keyed/Example.xml"
        self.assertEqual(
            self.files(
                {
                    english: todo,
                    path: self.texts("<Example.Hello>{NAME}</Example.Hello>"),
                }
            ),
            [f"{english}:2: Example.Hello is still TODO: give it an English text"],
        )
        self.setUp()
        path = "German/DefInjected/ThingDef/A.xml"
        entries = self.texts(
            "<A.label>TODO</A.label>", "<A.tips><li>TODO</li></A.tips>"
        )
        kept = "is still TODO: translate it, or remove it so that the game keeps the Def's own text"
        self.assertEqual(
            self.files({path: entries}),
            [f"{path}:2: A.label {kept}", f"{path}:3: A.tips {kept}"],
        )

    def test_english_keys_start_with_the_prefix(self):
        settings = SimpleNamespace(
            key_prefix="Example.",
            test_languages=None,
            def_fields={},
            gender_arguments=(),
        )
        files = {"English/Keyed/B.xml": self.texts("<Settings>Settings</Settings>")}
        self.assertEqual(self.files(files), [])
        self.assertEqual(
            self.files(files, mod="Mod", translations_config=settings),
            [
                (
                    "English/Keyed/B.xml:2: Settings doesn't start with Example., the prefix in translations.key_prefix,"
                    " so it could replace a text of the game or another mod"
                )
            ],
        )


def installed_game():
    """The installed game's Data folder and `Assembly-CSharp.dll`, or None."""
    folder = Path(
        os.environ.get(
            "RIMWORLD_DIR",
            Path.home() / "Library/Application Support/Steam/steamapps/common/RimWorld",
        )
    )
    app = folder / "RimWorld.app"
    found = app / "Data", app / "Contents/MacOS/Assembly-CSharp.dll"
    return found if all(p.exists() for p in found) else None


GAME = installed_game()


@unittest.skipUnless(GAME, "needs the installed game")
class NamesInTheGame(unittest.TestCase):
    """The lists of the game's names, against the installed game, which an update can change."""

    def test_languages(self):
        languages = GAME[0] / "Core/Languages"
        self.assertEqual(
            sorted(xmlcheck.GAME_LANGUAGES),
            sorted(["English", *(p.stem for p in languages.glob("*.tar"))]),
        )

    def test_types_of_def(self):
        code = GAME[1].read_bytes()
        # .NET stores a name that ends another one only once, so what comes before it can be anything.
        gone = [t for t in xmlcheck.DEF_TYPES if t.encode() + b"\0" not in code]
        self.assertEqual(gone, [])
        # Any new type is likely to have Defs. The game's reader ignores the case of a type's name.
        known = {t.lower() for t in xmlcheck.DEF_TYPES}
        used = {
            node.tag
            for path in GAME[0].glob("*/Defs/**/*.xml")
            for node in xmlcheck.parse(path.read_bytes()).children
        }
        new = {t for t in used if t.lower() not in known}
        self.assertEqual(new - {"StructureStructureLayoutDef"}, set())  # its own typo

    def test_sub_symbols(self):
        # .NET keeps the strings in the code as UTF-16. A new name isn't found this way.
        code = GAME[1].read_bytes()
        gone = [s for s in xmlcheck.SUB_SYMBOLS if s.encode("utf-16-le") not in code]
        self.assertEqual(gone, [])


class LocalTranslations(Base):
    defs = "Mod/1.7/Defs/Events.xml"
    event = "<Defs><Demo.Event><defName>First</defName><label>first</label></Demo.Event></Defs>"
    injected = "Languages/German/DefInjected/Demo.Event/Example.xml"
    keyed = "Languages/German/Keyed/Example.xml"

    def local(self, *, tests=False, paths=None):
        return self.problems(
            mod="Mod",
            paths=paths,
            translations_config=SimpleNamespace(
                key_prefix="Example.",
                test_languages="Tests/Languages" if tests else None,
                def_fields={"Demo.Event": ("label", "description")},
                gender_arguments=(),
            ),
        )

    def test_fields_belong_to_the_named_local_def(self):
        where = "Mod/" + self.injected
        self.mod(
            **{
                self.defs: self.event,
                where: """<LanguageData>
<First.label>gut</First.label>
<First.labell>typo</First.labell>
<First.description>missing from the Def</First.description>
<Other.label>wrong name</Other.label>
<First.defName>identifier</First.defName>
</LanguageData>""",
            }
        )
        self.assertEqual(
            self.problems(), []
        )  # no restrictions on translation mods by default
        problems = self.local()
        self.assertEqual(len(problems), 4)
        self.assertIn("First.labell isn't a translated field", problems[0])
        self.assertIn("First.description has no <description>", problems[1])
        self.assertIn("Other.label refers to an unknown local Demo.Event", problems[2])
        self.assertIn("First.defName isn't a translated field", problems[3])
        self.assertEqual(
            self.local(paths=[self.defs]), [problems[0], problems[1], problems[3]]
        )

    def test_version_override_and_legacy_form(self):
        self.mod(
            **{
                "Mod/About/About.xml": ABOUT.replace("<li>1.7", "<li>1.6</li><li>1.7"),
                "Mod/1.6/Defs/Events.xml": self.event,
                self.defs: self.event.replace("First", "Second"),
                "Mod/"
                + self.injected: "<LanguageData><rep><path>First.label</path><trans>gut</trans></rep></LanguageData>",
            }
        )
        self.assertEqual(
            self.local(),
            [
                "Mod/"
                + self.injected
                + ":1: First.label refers to an unknown local Demo.Event, for 1.7"
            ],
        )

    def test_test_mods_are_independent(self):
        self.mod(
            **{
                "Other/About/About.xml": ABOUT,
                "Other/"
                + self.injected: "<LanguageData><Other.label>gut</Other.label></LanguageData>",
                "Mod/"
                + self.injected.replace(
                    "Demo.Event", "Event"
                ): "<LanguageData><First.label>gut</First.label></LanguageData>",
            }
        )
        self.assertEqual(len(self.local()), 1)
        self.assertIn("Event isn't a type", self.local()[0])

    def test_harness_overlay_does_not_hide_or_supply_mod_keys(self):
        translated = (
            "<LanguageData><Example.Hello>Hallo, {NAME}.</Example.Hello></LanguageData>"
        )
        self.mod(
            **{
                self.defs: self.event,
                "Mod/" + self.keyed: translated,
                "Tests/" + self.keyed: translated,
                "Tests/Languages/English/Keyed/Only.xml": "<LanguageData><Only>test</Only></LanguageData>",
                "Tests/"
                + self.injected: "<LanguageData><First.label>gut</First.label></LanguageData>",
            }
        )
        self.assertEqual(self.local(tests=True), [])
        self.write(
            {
                "Mod/" + self.keyed: translated.replace("NAME", "BAD"),
                "Tests/" + self.keyed: translated.replace("Example.Hello", "Only"),
                "Tests/"
                + self.injected: "<LanguageData><First.labell>gut</First.labell></LanguageData>",
            }
        )
        problems = self.local(tests=True)
        self.assertEqual(len(problems), 4)
        self.assertIn("leaves out English's arguments: NAME", problems[0])
        self.assertIn("uses arguments English doesn't: BAD", problems[1])
        self.assertIn("First.labell isn't a translated field", problems[2])
        self.assertIn("Only isn't an English key", problems[3])

    def test_missing_overlay(self):
        self.mod()
        with self.assertRaisesRegex(ValueError, "translations.test_languages"):
            self.local(tests=True)


class DefsAndPatches(Base):
    def test_empty_def_name_and_inherited_name_are_distinct(self):
        self.mod(
            **{
                "Mod/Defs/Names.xml": (
                    "<Defs>\n<ThingDef><defName> </defName></ThingDef>\n"
                    "<SongDef ParentName='BaseSong'/>\n</Defs>"
                )
            }
        )
        self.assertEqual(self.problems(), ["Mod/Defs/Names.xml:2: an empty <defName>"])

    def test_defs(self):
        defs = "<Defs>\n<ThingDef><defName>A</defName></ThingDef>\n<ThingDef><defName>A</defName></ThingDef>\n<ThingDef Name='Base' Abstract='True'/>\n<ThingDef/>\n<HediffDef><defName>A</defName></HediffDef>\n</Defs>"
        self.mod(
            **{
                "Mod/1.7/Defs/Things.xml": defs,
                "Mod/1.6/Defs/Things.xml": "<Defs><ThingDef><defName>A</defName></ThingDef></Defs>",
            }
        )
        self.assertEqual(
            self.problems(),
            [
                "Mod/1.7/Defs/Things.xml:3: the ThingDef A is defined twice, first in Mod/1.7/Defs/Things.xml:2",
                "Mod/1.7/Defs/Things.xml:5: a <ThingDef> with no <defName>, and not Abstract",
                "Mod/About/About.xml:7: the mod has a folder 1.6, a version <supportedVersions> doesn't list",
            ],
        )

    def test_patches(self):
        patch = "<Patch>\n<Operation Class='PatchOperationAdd'/>\n<Operation/>\n<Add/>\n</Patch>"
        self.mod(**{"Mod/Patches/P.xml": patch, "Mod/Defs/D.xml": "<Patch/>"})
        self.assertEqual(
            self.problems(),
            [
                "Mod/Defs/D.xml:1: the root is <Patch>, not <Defs>",
                "Mod/Patches/P.xml:3: an <Operation> with no Class",
                "Mod/Patches/P.xml:4: <Patch> holds <Add>, not <Operation>",
            ],
        )

    def test_load_folders(self):
        folders = "<loadFolders>\n<v1.7><li>/</li><li>1.7</li><li>Missing</li></v1.7>\n<v1.6><li>1.6</li></v1.6>\n<latest/>\n</loadFolders>"
        self.mod(
            **{"Mod/LoadFolders.xml": folders, "Mod/1.6/Assemblies/Example.dll": b"MZ"}
        )
        self.assertEqual(
            self.problems(),
            [
                "Mod/LoadFolders.xml:2: the folder 'Missing' isn't in the mod",
                "Mod/LoadFolders.xml:4: <latest> isn't a version, as <v1.6>, or <default>",
            ],
        )


class LoadedAsTheGameLoadsThem(Base):
    def test_load_folder_entries_must_be_list_items(self):
        self.mod(
            **{
                "Mod/LoadFolders.xml": "<loadFolders><v1.7><li>/</li>\n<folder>1.7</folder></v1.7></loadFolders>"
            }
        )
        self.assertIn(
            "Mod/LoadFolders.xml:2: <v1.7> holds <folder>, not <li>", self.problems()
        )

    """The files of Defs and translations count together as the game loads them for each supported version."""

    TWICE = "<Defs>\n<ThingDef><defName>Twice</defName></ThingDef>\n</Defs>"

    def test_a_def_at_the_top_and_in_a_version_folder_or_common(self):
        # The game reads the folder whose files win first, so the file at the top comes second.
        for other in ("Mod/1.7/Defs/B.xml", "Mod/Common/Defs/B.xml"):
            with self.subTest(other):
                self.setUp()
                self.mod(**{"Mod/Defs/A.xml": self.TWICE, other: self.TWICE})
                self.assertEqual(
                    self.problems(),
                    [
                        f"Mod/Defs/A.xml:2: the ThingDef Twice is defined twice, first in {other}:2"
                    ],
                )

    def test_files_in_one_folder_in_the_order_the_game_reads_them(self):
        # Files in fewer folders first, then by name, case ignored, a folder's name before what follows it.
        for first, second in (
            ("Mod/Defs/Z.xml", "Mod/Defs/Sub/A.xml"),
            ("Mod/Defs/a.xml", "Mod/Defs/B.xml"),
            ("Mod/Defs/A/Z.xml", "Mod/Defs/A-B/A.xml"),
        ):
            with self.subTest(first):
                self.setUp()
                self.mod(**{second: self.TWICE, first: self.TWICE})
                self.assertEqual(
                    self.problems(),
                    [
                        f"{second}:2: the ThingDef Twice is defined twice, first in {first}:2"
                    ],
                )

    def test_a_file_a_version_folder_gives_again_takes_the_place_of_the_top_s(self):
        self.mod(**{"Mod/Defs/A.xml": self.TWICE, "Mod/1.7/Defs/A.xml": self.TWICE})
        self.assertEqual(self.problems(), [])

    def test_a_problem_in_some_versions_names_them(self):
        about = ABOUT.replace("<li>1.7</li>", "<li>1.6</li><li>1.7</li>")
        self.mod(**{
            "Mod/About/About.xml": about,
            "Mod/1.6/Assemblies/Example.dll": b"MZ",
            "Mod/Defs/Z.xml": self.TWICE,
            "Mod/1.7/Defs/A.xml": self.TWICE,
        })  # fmt: skip
        self.assertEqual(
            self.problems(),
            ["Mod/Defs/Z.xml:2: the ThingDef Twice is defined twice, first in Mod/1.7/Defs/A.xml:2, for 1.7"],
        )  # fmt: skip

    def test_abstract_defs_and_defs_the_game_names(self):
        defs = (
            "<Defs>\n<PawnKindDef Name='Base' Abstract='True'><defName>Same</defName></PawnKindDef>\n"
            "<PawnKindDef ParentName='Base'><defName>Same</defName></PawnKindDef>\n"
            "<SongDef><clipPath>Songs/Some</clipPath></SongDef>\n<SongDef/>\n"
            "<ScatterableDef><texturePath>Things/Some</texturePath></ScatterableDef>\n"
            "<SongDef><defName>Some</defName></SongDef>\n</Defs>"
        )
        self.mod(**{"Mod/Defs/A.xml": defs})
        self.assertEqual(
            self.problems(),
            [
                "Mod/Defs/A.xml:5: a <SongDef> with no <defName>, and not Abstract, nor a <clipPath> the game names it from",
                "Mod/Defs/A.xml:7: the SongDef Some is defined twice, first in Mod/Defs/A.xml:4",
            ],
        )  # fmt: skip

    def test_load_folders_cannot_traverse_out_of_the_mod(self):
        for path in ("../Other", "1.7/../../Other"):
            with self.subTest(path=path):
                self.mod(
                    **{
                        "Mod/LoadFolders.xml": f"<loadFolders><v1.7><li>/</li><li>{path}</li></v1.7></loadFolders>"
                    }
                )
                self.assertEqual(
                    self.problems(),
                    [
                        f"Mod/LoadFolders.xml:1: the folder '{path}' leads out of the mod"
                    ],
                )

    def test_load_folders_as_the_game_reads_them(self):
        folders = (
            "<loadFolders>\n<v1.7>\n<li>/</li>\n<li>Mods/Biotech</li>\n<li>/Common</li>\n<li>Mods\\Odyssey</li>\n"
            "<li> 1.7</li>\n</v1.7>\n<v1.6/>\n</loadFolders>"
        )
        self.mod(**{
            "Mod/loadFolders.xml": folders,
            "Mod/1.6/Assemblies/Example.dll": b"MZ",
            "Mod/Mods/Biotech/Defs/D.xml": "<Patch/>",
            "Mod/Common/Defs/C.xml": "<Defs/>",
        })  # fmt: skip
        # Found whatever the case of its name, it picks the folders, so 1.6/ needn't be a supported version, and
        # the files of a folder it lists are checked as the game reads them.
        self.assertEqual(
            self.problems(),
            [
                "Mod/Mods/Biotech/Defs/D.xml:1: the root is <Patch>, not <Defs>",
                "Mod/loadFolders.xml:5: the folder '/Common' starts with /, so the game reads it from the disk's root, not the mod's",
                "Mod/loadFolders.xml:6: the folder 'Mods\\\\Odyssey' has a \\, which macOS and Linux read as part of a name: use /",
                "Mod/loadFolders.xml:7: the folder ' 1.7' has spaces or line breaks around it, which the game keeps in its name",
                "Mod/loadFolders.xml:9: <v1.6> lists no folder, so the game loads none of the mod's files for it",
            ],
        )  # fmt: skip

    def test_folders_loaded_only_with_other_mods(self):
        folders = (
            "<loadFolders><v1.7><li>/</li>"
            '<li IfModActive="other.mod">With</li><li IfModNotActive="other.mod">Without</li>'
            '<li IfModActive="third.mod">Third</li></v1.7></loadFolders>'
        )
        self.mod(**{
            "Mod/LoadFolders.xml": folders,
            "Mod/Defs/A.xml": "<Defs/>",
            "Mod/With/Defs/A.xml": self.TWICE,
            "Mod/Without/Defs/B.xml": self.TWICE,
            "Mod/Third/Defs/C.xml": self.TWICE.replace("Twice", "Third"),
            "Mod/Defs/T.xml": self.TWICE.replace("Twice", "Third"),
        })  # fmt: skip
        # Each such folder counts with those always loaded, not with another of them, which may never load with it.
        self.assertEqual(
            self.problems(),
            ["Mod/Defs/T.xml:2: the ThingDef Third is defined twice, first in Mod/Third/Defs/C.xml:2"],
        )  # fmt: skip

    def test_folders_for_a_version(self):
        listed = {
            "1.5": [("1.5", False)],
            "1.7": [("/", False), ("1.7", False)],
            "default": [("Old", False)],
        }
        self.assertEqual(
            xmlcheck.folders_for("1.7", set(), listed), [("1.7", False), ("", False)]
        )
        self.assertEqual(xmlcheck.folders_for("1.6", set(), listed), [("1.5", False)])
        self.assertEqual(xmlcheck.folders_for("1.4", set(), listed), [("Old", False)])
        # Without LoadFolders.xml: the version's folder, or the newest older one, then Common and the top.
        folders = {"1.4", "1.6", "Common", "Source"}
        # A list for a future version alone is no override. An explicit empty one is.
        self.assertEqual(
            xmlcheck.folders_for("1.6", folders, {"1.7": [("Future", False)]}),
            [("1.6", False), ("Common", False), ("", False)],
        )
        self.assertEqual(xmlcheck.folders_for("1.6", folders, {"1.6": []}), [])
        self.assertEqual(
            xmlcheck.folders_for("1.6", folders, {}),
            [("1.6", False), ("Common", False), ("", False)],
        )
        self.assertEqual(
            xmlcheck.folders_for("1.7", folders, {}),
            [("1.6", False), ("Common", False), ("", False)],
        )
        self.assertEqual(
            xmlcheck.folders_for("1.3", folders, {}),
            [("1.4", False), ("Common", False), ("", False)],
        )


class FilesAsTheGameReadsThem(Base):
    def test_encoding_without_a_byte_order_mark_in_either_byte_order(self):
        for name in ("UTF-16", "UTF-32"):
            for order in ("le", "be"):
                with self.subTest(name=name, order=order):
                    data = f'<?xml version="1.0" encoding="{name}"?><Defs/>'.encode(
                        f"{name}-{order}"
                    )
                    self.assertEqual(xmlcheck.encoding_of(data), name)
                    self.assertEqual(xmlcheck.declared_encoding(data), name)

    def test_defs_and_patches_in_utf_16(self):
        utf16 = '<?xml version="1.0" encoding="utf-16"?>\n<Defs/>\n'.encode("utf-16")
        self.mod(**{"Mod/Defs/A.xml": utf16, "Docs/notes.xml": utf16})
        # Outside a mod, only the encoding declared counts.
        self.assertEqual(
            self.problems(),
            [
                "Docs/notes.xml:1: the encoding is utf-16, not UTF-8 as the game reads it",
                "Mod/Defs/A.xml:1: the file is in UTF-16, not UTF-8 as the game reads it",
            ],
        )

    def test_an_encoding_declared_with_spaces(self):
        self.mod(
            **{
                "Mod/Defs/A.xml": "<?xml version='1.0' encoding = 'ISO-8859-1'?>\n<Defs/>"
            }
        )
        self.assertEqual(
            self.problems(),
            [
                "Mod/Defs/A.xml:1: the encoding is ISO-8859-1, not UTF-8 as the game reads it"
            ],
        )

    def test_a_doctype_in_defs_and_patches(self):
        doctype = '<?xml version="1.0"?>\n<!DOCTYPE Defs>\n<Defs/>\n'
        self.mod(**{"Mod/Defs/A.xml": doctype, "Mod/About/About.xml": ABOUT.replace("<ModMetaData>", "<!DOCTYPE ModMetaData>\n<ModMetaData>", 1)})  # fmt: skip
        self.assertEqual(
            self.problems(),
            ["Mod/Defs/A.xml:2: the file has a <!DOCTYPE>, which the game refuses in Defs and Patches, so it skips the file"],
        )  # fmt: skip

    def test_files_the_game_skips(self):
        self.mod(**{"Mod/Defs/._A.xml": b"\x00\x05\x16\x07\x00\x02Mac OS X"})
        self.assertEqual(self.problems(), [])

    def test_about_xml_s_name_in_another_case(self):
        self.mod(**{
            "Mod/About/About.xml": None,
            "Mod/About/about.xml": ABOUT.replace("someone.example", "some one"),
        })  # fmt: skip
        self.assertEqual(
            self.problems(),
            [
                "Mod/About/about.xml:5: the package ID 'some one' isn't one the game takes: letters, digits and dots, as Author.ModName"
            ],
        )  # fmt: skip

    def test_package_ids_with_spaces_around_them(self):
        about = (
            ABOUT.replace("<packageId>someone.example</packageId>", "<packageId>\n    someone.example\n  </packageId>")
            .replace("<packageId>brrainz.harmony</packageId>", "<packageId> brrainz.harmony</packageId>")
            .replace("<li>brrainz.harmony</li>", "<li>brrainz.harmony </li>")
        )  # fmt: skip
        self.mod(**{"Mod/About/About.xml": about})
        self.assertEqual(
            self.problems(),
            [
                "Mod/About/About.xml:5: the package ID has spaces or line breaks around it, which the game keeps, so it isn't one the game takes",
                "Mod/About/About.xml:14: 'brrainz.harmony' as a dependency has spaces or line breaks around it, which the game keeps, so it names no mod",
                "Mod/About/About.xml:20: 'brrainz.harmony' in <loadAfter> has spaces or line breaks around it, which the game keeps, so it names no mod",
            ],
        )  # fmt: skip

    def test_a_list_for_a_version_naming_the_mod_itself(self):
        self.assertEqual(
            self.about("<description>", "<loadAfterByVersion><v1.7><li>someone.example</li></v1.7></loadAfterByVersion><description>"),
            ["Mod/About/About.xml:20: <loadAfterByVersion> names this mod itself"],
        )  # fmt: skip


class CommandLine(Base):
    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        here = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status = xmlcheck.main(list(args))
        finally:
            os.chdir(here)
        return status, out.getvalue(), err.getvalue()

    def test_selected_directory_without_checkable_files_is_an_error(self):
        self.mod(**{"Docs/README.md": "No XML here"})
        status, _, error = self.run_main("Docs")
        self.assertEqual(status, 2)
        self.assertIn("Docs holds no file the check reads", error)

    def test_problems_exit_1_one_a_line(self):
        self.mod(**{"Docs/a.xml": "<a>"})
        self.assertEqual(
            self.run_main(),
            (
                1,
                "Docs/a.xml:1: not well-formed XML: no element found, column 4\n",
                "xmlcheck: 1 problem(s)\n",
            ),
        )

    def test_a_clean_repository_exits_0(self):
        self.mod()
        self.write({"Example.csproj": "<Project><Version>1.2.3</Version></Project>"})
        self.assertEqual(
            self.run_main("--version-file", "Example.csproj"),
            (0, "", "xmlcheck: 0 problem(s)\n"),
        )

    def test_a_version_file_named_either_way(self):
        # The review's case: the project's version differs, and only the project is named, with --version-file
        # absolute. The paths are read from the root whichever way they are given, --mod's too.
        self.mod()
        self.write({"Example.csproj": "<Project><Version>1.2.4</Version></Project>"})
        absolute = str(self.root.resolve() / "Example.csproj")
        line = (
            "Mod/About/About.xml:1: the version differs: About/About.xml <modVersion>: 1.2.3;"
            " About/Manifest.xml <version>: 1.2.3; Example.csproj <Version>: 1.2.4\n"
        )
        for selected, version_file in (
            ("Example.csproj", absolute),
            (absolute, "./Example.csproj"),
            ("Example.csproj", "Example.csproj"),
        ):
            with self.subTest(selected=selected, version_file=version_file):
                status, out, _ = self.run_main(
                    selected,
                    "--version-file",
                    version_file,
                    "--mod",
                    str(self.root / "Mod"),
                )
                self.assertEqual((status, out), (1, line))

    def test_a_selection_checks_its_files_with_the_rest_of_the_mod(self):
        # A key given twice in one translation file, found whichever way the file is named.
        twice = KEYED.replace(
            "</LanguageData>",
            "  <Example.Hello>Again.</Example.Hello>\n</LanguageData>",
        )
        self.mod(**{"Mod/Languages/English/Keyed/Example.xml": twice})
        line = (
            "Mod/Languages/English/Keyed/Example.xml:4: Example.Hello is given twice, first in"
            " Mod/Languages/English/Keyed/Example.xml:2"
        )
        for args in ((), ("Mod",), ("Mod/Languages",), ("Mod/Languages/English/Keyed/Example.xml",), (".",),
                     ("./Mod/",), (str(self.root.resolve() / "Mod"),)):  # fmt: skip
            with self.subTest(args):
                status, out, _ = self.run_main(*args)
                self.assertEqual((status, out), (1, line + "\n"))
        # Problems outside the selection aren't reported.
        self.assertEqual(self.run_main("Mod/About")[:2], (0, ""))

    def test_a_problem_across_files_under_each_of_them(self):
        keyed, defs = (
            "Mod/Languages/English/Keyed/",
            "<Defs>\n  <ThingDef><defName>Twice</defName></ThingDef>\n</Defs>\n",
        )
        self.mod(**{
            keyed + "A.xml": "<LanguageData>\n  <Example.Twice>One.</Example.Twice>\n</LanguageData>\n",
            keyed + "B.xml": "<LanguageData>\n  <Example.Twice>Two.</Example.Twice>\n</LanguageData>\n",
            "Mod/About/Manifest.xml": MANIFEST.replace("1.2.3", "1.2.4"),
            "Mod/Defs/A.xml": defs,
            "Mod/Defs/B.xml": defs,
            "Mod/Languages/French/Keyed/Example.xml": "<LanguageData>\n  <Example.Hello>Bonjour.</Example.Hello>\n</LanguageData>\n",
            "Mod/1.5/Defs/Other.xml": "<Defs/>\n",
        })  # fmt: skip
        cases = {
            "Example.Twice is given twice": [keyed + "A.xml", keyed + "B.xml"],
            "the version differs": ["Mod/About/Manifest.xml", "Mod/About/About.xml"],
            "the ThingDef Twice is defined twice": ["Mod/Defs/A.xml", "Mod/Defs/B.xml"],
            "Example.Hello leaves out English's arguments": [keyed + "Example.xml", "Mod/Languages/French"],
            "the mod has a folder 1.5": ["Mod/1.5/Defs/Other.xml", "Mod/About/About.xml"],
        }  # fmt: skip
        for problem, paths in cases.items():
            for path in paths:
                with self.subTest(problem=problem, path=path):
                    found = self.problems(paths=[path])
                    self.assertTrue(any(problem in p for p in found), found)
        self.assertEqual(self.problems(paths=["Mod/Defs/A.xml"]), [line for line in self.problems() if "ThingDef" in line])  # fmt: skip

    def test_a_path_that_isn_t_there_or_is_outside(self):
        self.mod()
        self.write({"README.md": "x"})
        for args, message in (
            (["Mdo"], "Mdo doesn't exist"),
            ([".."], "is outside"),
            (["README.md"], "README.md isn't a file the check reads"),
            (["--version-file", "Nope.csproj"], "Nope.csproj can't be read"),
            (["--mod", "Nope"], "Nope has no About/About.xml"),
        ):
            with self.subTest(args):
                status, out, err = self.run_main(*args)
                self.assertEqual((status, out), (2, ""))
                self.assertIn(message, err)

    def test_a_translation_without_english_under_each_of_its_files(self):
        french = (
            "<LanguageData>\n  <Example.{k}>Texte.</Example.{k}>\n</LanguageData>\n"
        )
        self.mod(**{
            "Mod/Languages/English/Keyed/Example.xml": None,
            "Mod/Languages/French/Keyed/A.xml": french.format(k="A"),
            "Mod/Languages/French/Keyed/B.xml": french.format(k="B"),
        })  # fmt: skip
        line = "Mod/Languages/French/Keyed/A.xml:2: a French translation with no English to follow\n"
        for path in (
            "Mod/Languages/French/Keyed/A.xml",
            "Mod/Languages/French/Keyed/B.xml",
        ):
            with self.subTest(path):
                self.assertEqual(self.run_main(path)[:2], (1, line))


if __name__ == "__main__":
    unittest.main()
