"""Regression checks for the shared Vale wrapper and the selected repository's own rules."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
COMMON = HERE.parents[1]
sys.path.insert(0, str(COMMON / "Tests/Release"))
import csharp_comments
import prose as lint

# Discovery checks `rimworld-common` itself. The `test-vale` command supplies a mod root.
MOD = __name__ == "__main__" and sys.argv[1:2] == ["--mod"]
if MOD:
    ROOT = Path(sys.argv[2]).resolve()
    del sys.argv[1:3]
    COMMAND = [sys.executable, "-IB", COMMON / "Tests/run.py", "--repo", ROOT, "vale"]
else:
    ROOT = COMMON
    COMMAND = [sys.executable, "-IB", COMMON / ".vale/lint.py"]

STYLE = lint.style_name(ROOT)
QUOTE_RULE = f"{STYLE}.StraightQuotes"
# The fixtures mark prose with `qq` words and code with `zz` words.
MUST = re.compile(r"\bqq[a-z]+")
MUST_NOT = re.compile(r"\bzz[a-z]+")
CSHARP = ["Comments.cs", "Strings.cs"]
ALL = CSHARP + ["Prose.md", "About.xml", "Keyed.xml", "Defs.xml"]


def words():
    rows = (FIXTURES / "spelling.tsv").read_text(encoding="utf-8").splitlines()
    return dict(row.split("\t") for row in rows)


class WrapperTests(unittest.TestCase):
    def test_selection_includes_new_files_and_skips_ignored_or_removed_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / ".gitignore").write_text("*.log\n")
            (root / "tracked.md").touch()
            (root / "deleted.md").touch()
            subprocess.run(
                ["git", "add", "tracked.md", "deleted.md"], cwd=root, check=True
            )
            (root / "deleted.md").unlink()
            (root / "new file.md").touch()
            (root / "New file.cs").touch()
            (root / "Notes.txt").touch()
            (root / "Sub").mkdir()
            (root / "Sub/New.xml").touch()
            for name in (
                "Languages/English/Keyed/Text.xml",
                "Languages/German (Deutsch)/Keyed/Text.xml",
                "Mod/Languages/French/Strings/Names.txt",
            ):
                (root / name).parent.mkdir(parents=True)
                (root / name).touch()
            (root / "ignored.log").touch()
            (root / "link").symlink_to("tracked.md")
            fixtures = root / ".vale/tests/fixtures"
            fixtures.mkdir(parents=True)
            (fixtures / "sample.md").touch()
            (fixtures.parent / "test_new.py").touch()
            self.assertEqual(
                lint.select_files(root, [], mod=True),
                sorted(
                    root / name
                    for name in (
                        ".gitignore",
                        ".vale/tests/test_new.py",
                        "Languages/English/Keyed/Text.xml",
                        "New file.cs",
                        "Notes.txt",
                        "Sub/New.xml",
                        "new file.md",
                        "tracked.md",
                    )
                ),
            )

    def test_binary_files_are_skipped(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "data"
            for prefix in (b"\0", b"\xff"):
                path.write_bytes(prefix + "\u2019".encode())
                self.assertEqual(list(lint.quote_alerts(path, QUOTE_RULE)), [])

    def test_missing_vale_reports_tool_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "sample.md").write_text("Sample.")
            result = subprocess.run(
                [*COMMAND, "sample.md"],
                env={**os.environ, "PATH": ""},
                cwd=folder,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 2)
        self.assertIn("Prose checks failed:", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_each_substitution_has_an_example(self):
        rule = ROOT / ".vale/styles" / STYLE / "AmericanSpelling.yml"
        swaps = rule.read_text(encoding="utf-8").split("\nswap:\n")[1]
        keys = re.findall(r"^  '?([^'#\n]+?)'?: \S", swaps, re.MULTILINE)
        self.assertGreater(len(keys), 50)
        examples = words()
        for key in keys:
            with self.subTest(key=key):
                self.assertTrue(
                    any(re.fullmatch(key, w, re.IGNORECASE) for w in examples)
                )

    def test_python_extraction_ignores_data_and_directives(self):
        source = (
            "#!/usr/bin/env python3\n"
            "def café(): 'Prose.'; x = 'data'  # Text.\n"
            "x = '# no comment'  # noqa: F401\n"
            "if True:\n"
            "    '''Not a docstring.'''\n"
            "class Example:\n"
            '    r"""Details.\n'
            "\n"
            "        example()\n"
            '    """\n'
        )
        text, offsets = lint.python_markdown(source)
        lines = text.splitlines()
        self.assertEqual(len(offsets), len(source.split("\n")))
        self.assertEqual(lines[1].split(), ["Prose.", "Text."])
        self.assertEqual(lines[6], "Details.")
        self.assertEqual(lines[8], "    example()")
        self.assertEqual([i for i, line in enumerate(lines) if line], [1, 6, 8])


@unittest.skipUnless(shutil.which("vale"), "Vale is needed for the integration checks")
class ValeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def run_lint(self, *args, expected=0):
        result = subprocess.run(
            [*COMMAND, *args],
            check=False,
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return result.stdout

    def test_missing_rule_stops_the_check(self):
        (self.root / ".vale.ini").write_text(
            f"StylesPath = {ROOT / '.vale/styles'}\nVocab = {STYLE}\n"
            "[*.md]\nBasedOnStyles = Vale\nVale.MissingRule = YES\n"
        )
        (self.root / "sample.md").write_text("Sample.\n")
        result = subprocess.run(
            [sys.executable, "-IB", COMMON / "Tests/run.py", "vale", "sample.md"],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Vale.MissingRule", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_required_markdown_rules_and_vocabulary(self):
        name = "Example file.md"
        path = self.root / name
        terms = (
            "RimWorld and GitHub." if MOD else "RimWorld DLCs, DLLs, Defs and GitHub."
        )
        path.write_text(terms + "\n\n`colour`\n")
        self.assertEqual(self.run_lint("--only", "required", name), "")
        path.write_text("The the qqqwrongword in rimworld.\n")
        result = self.run_lint("--only", "required", name, expected=1)
        for rule in ("Repetition", "Spelling", "Terms"):
            self.assertIn(f"error: Vale.{rule}:", result)
        self.assertIn(name + ":1:", result)

    def test_quotes_in_prose_and_code_are_each_required_once(self):
        (self.root / "README.md").write_text("It\u2019s `\u2018`.\n")
        (self.root / "data.py").write_text("label = '\u201c'\n")
        (self.root / "run.sh").write_text("echo \u201d\n")
        result = self.run_lint("README.md", "data.py", "run.sh", expected=1)
        self.assertEqual(result.count(f"error: {QUOTE_RULE}:"), 4)
        for location in (
            "README.md:1:3",
            "README.md:1:7",
            "data.py:1:10",
            "run.sh:1:6",
        ):
            self.assertIn(location + ": error:", result)

    def test_editor_rule_flags_all_four_quotes_without_the_wrapper(self):
        path = self.root / "quotes.md"
        path.write_text(
            "Use \u201cstraight\u201d quotes and don\u2019t use \u2018these.\n",
            encoding="utf-8",
        )
        output = subprocess.check_output(
            ["vale", "--no-global", "--output=JSON", "--no-exit", path],
            cwd=ROOT,
        )
        alerts = json.loads(output)[str(path)]
        self.assertEqual(
            sorted(
                a["Span"][0]
                for a in alerts
                if a["Check"] == QUOTE_RULE and a["Severity"] == "error"
            ),
            [5, 14, 30, 37],
        )

    def test_python_is_advisory_with_original_positions(self):
        source = (
            '"""The colour."""\n'
            'label = "colour # colour"\n'
            "class Example:\n"
            "    '''The colour.'''\n"
            "    async def read(self):\n"
            '        """Details.\n'
            "\n"
            "        The colour.\n"
            "\n"
            "            colour\n"
            '        """\n'
            "        return 'é'  # The colour.\n"
            "# The colour is `colour`.\n"
        )
        (self.root / "example.py").write_text(source, encoding="utf-8")
        self.assertEqual(self.run_lint("--only", "required", "example.py"), "")
        info = self.run_lint("--only", "python", "example.py")
        self.assertEqual(self.run_lint("example.py"), "" if MOD else info)
        self.assertEqual(len(info.splitlines()), 5, info)
        for n in (1, 4, 8, 12, 13):
            col = source.splitlines()[n - 1].index("colour") + 1
            self.assertIn(
                f"example.py:{n}:{col}: info: {STYLE}.AmericanSpelling:", info
            )

    def test_invalid_python_is_informational_and_missing_file_is_an_error(self):
        (self.root / "bad.py").write_text("def broken(\n")
        self.assertIn("info: Python:", self.run_lint("--only", "python", "bad.py"))
        self.run_lint("missing.md", expected=2)

    def spelling_alerts(self, terms):
        path = self.root / "words.md"
        path.write_text("\n\n".join(terms) + "\n", encoding="utf-8")
        return [
            (line, col, level, message)
            for _, line, col, level, check, message in lint.vale(ROOT, [path])
            if check == f"{STYLE}.AmericanSpelling"
        ]

    def test_all_american_replacements(self):
        examples = words()
        expected = [
            (
                1 + 2 * i,
                1,
                "error",
                f"Use the American spelling '{us}' instead of '{uk}'.",
            )
            for i, (uk, us) in enumerate(examples.items())
        ]
        self.assertEqual(sorted(self.spelling_alerts(examples)), expected)

    def test_accepted_words_and_code(self):
        terms = (FIXTURES / "accepted.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(self.spelling_alerts(terms), [])


def read(name):
    return (FIXTURES / name).read_text(encoding="utf-8-sig")


def positions(text, pattern):
    """(line, column) of each match of pattern in text, both 1-based, as Vale counts them."""
    found = []
    for m in re.finditer(pattern, text):
        line = text.count("\n", 0, m.start()) + 1
        column = m.start() - text.rfind("\n", 0, m.start())
        found.append((line, column))
    return found


def expected_alerts(name):
    """Expect a finding at every `qq` word and curly quote."""
    text = read(name)
    expected = {
        (name, line, column, "Vale.Spelling") for line, column in positions(text, MUST)
    }
    expected |= {(name, *p, QUOTE_RULE) for p in positions(text, lint.QUOTES)}
    if name == "Prose.md":
        expected |= {
            (name, *p, f"{STYLE}.LovinApostrophe")
            for p in positions(text, r"lovin(?= and)")
        }
    return expected


class CommentExtractionTests(unittest.TestCase):
    """C# extraction runs without Vale."""

    def test_comment_words_keep_their_columns(self):
        for name in CSHARP:
            with self.subTest(name):
                markdown, offsets = csharp_comments.comment_markdown(FIXTURES / name)
                lines = markdown.split("\n")
                source = read(name)
                self.assertEqual(len(offsets), source.count("\n") + 1)
                for (line, column), word in zip(
                    positions(source, MUST), MUST.findall(source), strict=True
                ):
                    start = column - 1 - offsets[line - 1]
                    self.assertEqual(
                        lines[line - 1][start : start + len(word)],
                        word,
                        f"{word} at {line}:{column}",
                    )

    def test_no_code_or_string_text_outside_code_spans(self):
        for name in CSHARP:
            with self.subTest(name):
                markdown, _ = csharp_comments.comment_markdown(FIXTURES / name)
                prose = re.sub(r"`[^`\n]*`", "", markdown)
                self.assertEqual(MUST_NOT.findall(prose), [])

    def test_comment_text_blanks_code_and_markers(self):
        self.assertEqual(
            csharp_comments.comment_text("x = 1; // note\n"), " " * 9 + " note\n"
        )
        self.assertEqual(
            csharp_comments.comment_text("/* a\n * b\n */"), "   a\n   b\n   "
        )
        self.assertEqual(
            csharp_comments.comment_text('s = "// no"; /// yes'), " " * 16 + " yes"
        )
        self.assertEqual(
            csharp_comments.comment_text("c = '\"'; // yes"), " " * 11 + " yes"
        )

    def test_literal_ends(self):
        cases = [
            # an escaped quote; a verbatim string's doubled quote
            ('"a\\"b" + x', 6),
            ('@"a""b" + x', 7),
            # a verbatim string runs on over lines; a regular one that isn't closed ends
            # with its line
            ('@"line\nnext" + x', 12),
            ('"open\nnext"', 5),
            ('"""raw "quotes" inside""" + x', 25),
            ("'\\'' + x", 4),
            ("'\"' + x", 3),
            # a string inside a hole holds the hole's closing brace; an escaped brace opens
            # no hole; a format specifier; with $$, a single brace is text
            ('$"{"}"}" + x', 8),
            ('$"{{" + x', 5),
            ('$"{n:D2}" + x', 9),
            ('$$"""{"a"} {{"b"}}""" + x', 21),
            ("name", None),
            ("@name", None),
        ]
        for source, end in cases:
            with self.subTest(source):
                self.assertEqual(csharp_comments.end_of_literal(source, 0), end)

    def test_doc_markup_keeps_its_length(self):
        cases = [
            ('<paramref name="pawn"/>', "`pawn`"),
            ('<see cref="List{T}"/>', "`List{T}`"),
            ('<param name="x">text</param>', "`x`" + " " * 13 + "text" + " " * 8),
            ("<c>x</c>", "  `x`   "),
            ("a &lt; b", "a <    b"),
        ]
        for markup, text in cases:
            with self.subTest(markup):
                converted = csharp_comments.markdown_of_doc_text(markup)
                self.assertEqual(len(converted), len(markup))
                self.assertEqual(converted.rstrip(), text.rstrip())


class QuoteScanTests(unittest.TestCase):
    """The scan for curly quotes, which covers what Vale doesn't read. No Vale needed."""

    def test_each_curly_quote_at_its_line_and_column(self):
        with tempfile.TemporaryDirectory() as folder:
            files = {
                # A byte order mark doesn't count as a column.
                "Text.txt": "\ufeff\u201cx\u201d\nplain\n  it\u2019s \u2018a\u2019\n".encode(),
                # Not text: a NUL byte, and bytes that aren't UTF-8 (Windows-1252's curly quotes).
                "Binary.dll": b"\x00\xe2\x80\x9c",
                "Latin.txt": b"caf\xe9 \x93x\x94\n",
            }
            found = []
            for name, data in files.items():
                path = Path(folder) / name
                path.write_bytes(data)
                found.extend(
                    (name, *a[1:5]) for a in lint.quote_alerts(path, QUOTE_RULE)
                )
            check = QUOTE_RULE
            self.assertEqual(
                found,
                [
                    ("Text.txt", 1, 1, "error", check),
                    ("Text.txt", 1, 3, "error", check),
                    ("Text.txt", 3, 5, "error", check),
                    ("Text.txt", 3, 8, "error", check),
                    ("Text.txt", 3, 10, "error", check),
                ],
            )

    def test_a_script_is_scanned_without_vale(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "run.sh"), "w", encoding="utf-8") as f:
                f.write('#!/bin/bash\necho "\u201chi\u201d"\n')
            done = subprocess.run(
                [*COMMAND, "run.sh"],
                cwd=folder,
                capture_output=True,
                text=True,
                env={**os.environ, "PATH": ""},
                check=False,
            )
        message = "Use a straight quote or apostrophe instead of '{}'."
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(
            done.stdout.splitlines(),
            [
                f"run.sh:2:7: error: {QUOTE_RULE}: " + message.format("\u201c"),
                f"run.sh:2:10: error: {QUOTE_RULE}: " + message.format("\u201d"),
            ],
        )


if MOD:

    @unittest.skipUnless(shutil.which("vale"), "Vale isn't installed")
    class EndToEndTests(unittest.TestCase):
        """Run Vale against the mod's Markdown, XML and C# rules."""

        @staticmethod
        def run_lint(*args, cwd=FIXTURES):
            return subprocess.run(
                [*COMMAND, *args],
                capture_output=True,
                text=True,
                check=False,
                cwd=cwd,
            )

        @staticmethod
        def alerts(stdout):
            found = set()
            for line in stdout.splitlines():
                path, line_number, column, _level, check, _message = line.split(":", 5)
                found.add((path, int(line_number), int(column), check.strip()))
            return found

        def test_every_alert_where_expected_and_no_others(self):
            done = self.run_lint(*ALL)
            self.assertEqual(done.returncode, 1, done.stderr)
            expected = set().union(*(expected_alerts(name) for name in ALL))
            self.assertEqual(self.alerts(done.stdout), expected)
            # Each once: a curly quote both Vale and the scan find is reported once.
            self.assertEqual(len(done.stdout.splitlines()), len(expected))

        def test_clean_file(self):
            done = self.run_lint("Clean.md")
            self.assertEqual((done.returncode, done.stdout), (0, ""), done.stderr)

        def test_lovin_is_a_warning_only_in_prose_without_an_apostrophe(self):
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "Words.md"
                path.write_text("Lovin' and `Lovin` are fine.\n\nSome lovin here.\n")
                done = self.run_lint(path.name, cwd=folder)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(len(done.stdout.splitlines()), 1, done.stdout)
            self.assertIn(
                f"Words.md:3:6: warning: {STYLE}.LovinApostrophe:", done.stdout
            )

        def test_paths_are_relative_to_the_callers_folder(self):
            source = os.path.relpath(FIXTURES / "Strings.cs", ROOT)
            from_root = self.run_lint(source, cwd=ROOT)
            self.assertTrue(
                from_root.stdout.startswith(source + ":13:16: "),
                from_root.stdout,
            )
            from_subfolder = self.run_lint("fixtures/Strings.cs", cwd=HERE)
            self.assertTrue(
                from_subfolder.stdout.startswith("fixtures/Strings.cs:13:16: "),
                from_subfolder.stdout,
            )
            with tempfile.TemporaryDirectory() as outside:
                copy = os.path.join(outside, "Copy.cs")
                shutil.copy(os.path.join(FIXTURES, "Strings.cs"), copy)
                elsewhere = self.run_lint(copy, cwd=FIXTURES)
                shown = os.path.relpath(
                    os.path.realpath(copy), os.path.realpath(FIXTURES)
                )
                self.assertTrue(
                    elsewhere.stdout.startswith(shown + ":13:16: "), elsewhere.stdout
                )
                self.assertEqual(
                    len(elsewhere.stdout.splitlines()),
                    len(expected_alerts("Strings.cs")),
                )

        def test_only_english_language_files_are_checked(self):
            with tempfile.TemporaryDirectory() as folder:
                names = [
                    f"Languages/{n}/Keyed/Keyed.xml" for n in ("English", "French")
                ]
                for name in names:
                    os.makedirs(os.path.dirname(os.path.join(folder, name)))
                    shutil.copy(
                        os.path.join(FIXTURES, "Keyed.xml"), os.path.join(folder, name)
                    )
                english, french = names
                note = f"{french}: not checked, as the rules are for English\n"
                both = self.run_lint(*names, cwd=folder)
                self.assertEqual((both.returncode, both.stderr), (1, note))
                self.assertEqual(
                    self.alerts(both.stdout),
                    {(english, *alert[1:]) for alert in expected_alerts("Keyed.xml")},
                )
                # Alone, it must not turn into a run over the whole repository.
                alone = self.run_lint(french, cwd=folder)
                self.assertEqual(
                    (alone.returncode, alone.stdout, alone.stderr), (0, "", note)
                )
                # Plain vale, as an editor runs it, goes by .vale.ini.
                plain = subprocess.run(
                    [
                        "vale",
                        "--no-global",
                        f"--config={ROOT / '.vale.ini'}",
                        "--output=JSON",
                        *names,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    cwd=folder,
                )
                self.assertEqual(
                    list(json.loads(plain.stdout)), [english], plain.stderr
                )

        def test_missing_file(self):
            done = self.run_lint("Nope.cs")
            self.assertEqual(
                (done.returncode, done.stdout, done.stderr),
                (2, "", "Nope.cs: no such file\n"),
            )


if __name__ == "__main__":
    unittest.main()
