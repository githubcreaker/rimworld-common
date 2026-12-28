"""Tests of examples.py. The mods' own builds compile what it writes."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "examples.py"


class Examples(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.out = self.root / "obj/examples"
        self.document = self.root / "GUIDE.md"

    def run_on(self, text, code=0, usings="System,Verse"):
        """Extract from this text, and return the files written and the command's output."""
        self.document.write_text(text, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--out", str(self.out)]
            + ["--usings", usings, str(self.document)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        files = {p.name: p.read_text(encoding="utf-8") for p in self.out.glob("*")}
        return files, result.stdout + result.stderr

    def test_every_block_is_written_with_its_line(self):
        files, output = self.run_on(
            "Text\n```csharp\nclass A {}\n```\n```bash\nls\n```\n1. x\n   ```cs\n   class B {}\n   ```\n"
        )
        self.assertEqual(set(files), {"Example0_3.cs", "Example0_10.cs"})
        name = self.document.as_posix()
        self.assertIn(f'#line 3 "{name}"\nclass A {{}}', files["Example0_3.cs"])
        self.assertIn(f'#line 10 "{name}"\n   class B {{}}', files["Example0_10.cs"])
        self.assertIn("GUIDE.md: 2 C# example(s)", output)

    def test_only_a_block_without_usings_gets_them(self):
        files, _ = self.run_on(
            "```csharp\nclass A {}\n```\n```csharp\nusing System.Text;\nclass B {}\n```\n"
        )
        self.assertTrue(
            files["Example0_2.cs"].startswith("using System;\nusing Verse;\n")
        )
        self.assertNotIn("using Verse;", files["Example0_5.cs"])

    def test_a_signature_becomes_a_delegate(self):
        files, _ = self.run_on(
            "```csharp\npublic static bool Causes.TryGet(Hediff hediff, out Cause cause)\n```\n"
        )
        text = files["Example0_2.cs"]
        self.assertIn("delegate bool Shape(Hediff hediff, out Cause cause);", text)
        self.assertIn("Shape Method = Causes.TryGet;", text)

    def test_a_declaration_is_not_a_signature(self):
        files, _ = self.run_on("```csharp\npublic static bool TryGet(int id)\n```\n")
        self.assertNotIn("delegate", files["Example0_2.cs"])

    def test_names_found_by_reflection_are_referred_to(self):
        files, _ = self.run_on(
            '```csharp\nvar api = GenTypes.GetTypeInAnyAssembly("Mod.Api");\n'
            'api.GetMethod("Add").Invoke(null, null);\napi.GetMethod("End");\n```\n'
        )
        text = files["Example0_2.cs"]
        name = self.document.as_posix()
        self.assertIn(f'#line 3 "{name}"\nnameof(global::Mod.Api.Add),', text)
        self.assertIn(f'#line 4 "{name}"\nnameof(global::Mod.Api.End),', text)

    def test_reflection_without_a_known_type_fails(self):
        files, output = self.run_on('```csharp\napi.GetMethod("Add");\n```\n', code=1)
        self.assertIn("GUIDE.md:2: expected one GetTypeInAnyAssembly", output)
        self.assertEqual(files, {})

    def test_examples_no_longer_in_the_document_are_removed(self):
        self.run_on("```csharp\nclass A {}\n```\n")
        files, _ = self.run_on("\n\n```csharp\nclass A {}\n```\n")
        self.assertEqual(set(files), {"Example0_4.cs"})

    def test_a_document_without_examples_fails(self):
        self.assertIn("no C# examples found", self.run_on("Text\n", code=1)[1])

    def test_an_unclosed_block_fails(self):
        output = self.run_on("\n```csharp\nclass A {}\n", code=1)[1]
        self.assertIn("GUIDE.md:2: this code block is never closed", output)

    def test_a_missing_document_fails(self):
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--out", str(self.out)]
            + [str(self.root / "absent.md")],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("absent.md", result.stderr)


if __name__ == "__main__":
    unittest.main()
