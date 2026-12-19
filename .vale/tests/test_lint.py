"""Regression checks for the repository's Vale rules and Python wrapper."""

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
sys.path.insert(0, str(HERE.parent))
import lint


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
            (root / "ignored.log").touch()
            (root / "link").symlink_to("tracked.md")
            fixtures = root / ".vale/tests/fixtures"
            fixtures.mkdir(parents=True)
            (fixtures / "sample.md").touch()
            self.assertEqual(
                lint.repository_files(root),
                [root / ".gitignore", root / "new file.md", root / "tracked.md"],
            )

    def test_binary_files_are_skipped(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "data"
            for prefix in (b"\0", b"\xff"):
                path.write_bytes(prefix + "\u2019".encode())
                self.assertEqual(list(lint.quote_alerts(path)), [])

    def test_missing_vale_reports_tool_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "sample.md").write_text("Sample.")
            result = subprocess.run(
                [sys.executable, "-I", lint.__file__, "sample.md"],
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
        rule = HERE.parent / "styles/RimWorldCommon/AmericanSpelling.yml"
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
            [sys.executable, "-I", lint.__file__, *args],
            check=False,
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return result.stdout

    def test_required_markdown_rules_and_vocabulary(self):
        name = "Example file.md"
        path = self.root / name
        path.write_text("RimWorld DLCs, DLLs, Defs and GitHub.\n\n`colour`\n")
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
        self.assertEqual(result.count("error: RimWorldCommon.StraightQuotes:"), 4)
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
            cwd=lint.ROOT,
        )
        alerts = json.loads(output)[str(path)]
        self.assertEqual(
            sorted(
                a["Span"][0]
                for a in alerts
                if a["Check"] == lint.QUOTE_RULE and a["Severity"] == "error"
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
        self.assertEqual(self.run_lint("example.py"), info)
        self.assertEqual(len(info.splitlines()), 5, info)
        for n in (1, 4, 8, 12, 13):
            col = source.splitlines()[n - 1].index("colour") + 1
            self.assertIn(
                f"example.py:{n}:{col}: info: RimWorldCommon.AmericanSpelling:", info
            )

    def test_invalid_python_is_informational_and_missing_file_is_an_error(self):
        (self.root / "bad.py").write_text("def broken(\n")
        self.assertIn("info: Python:", self.run_lint("bad.py"))
        self.run_lint("missing.md", expected=2)

    def spelling_alerts(self, terms):
        path = self.root / "words.md"
        path.write_text("\n\n".join(terms) + "\n", encoding="utf-8")
        return [
            (line, col, level, message)
            for _, line, col, level, check, message in lint.vale([path])
            if check == "RimWorldCommon.AmericanSpelling"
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


if __name__ == "__main__":
    unittest.main()
