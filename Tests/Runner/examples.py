"""Write the C# examples in a mod's Markdown as source files, for its Tests/Examples project to compile.

Every C# block is used, and a compiler error names the Markdown file and line.
"""

import argparse
import re
import sys
from pathlib import Path

FENCE = re.compile(r"\s*```\s*(\S*)")
LANGUAGES = {"csharp", "cs", "c#"}
# A method shown by its signature alone, as "public static bool Causes.TryGet(Hediff hediff)".
# The dot in the name keeps this from matching a real declaration.
SIGNATURE = re.compile(r"public static (.+?) ([\w.]+\.\w+)\((.*)\);?")
TYPE = re.compile(r'GetTypeInAnyAssembly\("([^"]+)"\)')
METHOD = re.compile(r'GetMethod\("([^"]+)"')


class Problem(Exception):
    """An example that can't be compiled as written."""


def blocks(text, name):
    """Each C# block's first line number and its lines."""
    language, start = None, 0
    lines = []
    for number, line in enumerate(text.splitlines(), 1):
        fence = FENCE.match(line)
        if language is None:
            if fence:
                language, start, lines = fence[1].lower(), number + 1, []
        elif fence and not fence[1]:
            if language in LANGUAGES:
                yield start, lines
            language = None
        else:
            lines.append(line)
    if language is not None:
        raise Problem(f"{name}:{start - 1}: this code block is never closed")


def source(path, start, lines, usings):
    """The C# file for one block. A block without using lines of its own gets the given ones."""
    text = "\n".join(lines)
    name = path.as_posix()
    parts = []
    if not re.search(r"^\s*using\s", text, re.MULTILINE):
        parts += [f"using {using};" for using in usings]
    signature = SIGNATURE.fullmatch(text.strip())
    if signature:
        returned, method, parameters = signature.groups()
        return "\n".join(
            [
                *parts,
                f"internal static class Signature{start}",
                "{",
                f'#line {start} "{name}"',
                f"internal delegate {returned} Shape({parameters});",
                f'#line {start} "{name}"',
                f"internal static readonly Shape Method = {method};",
                "}",
                "",
            ]
        )
    parts += [f'#line {start} "{name}"', text, "#line default"]
    # The compiler can't see a name that reflection looks up, so refer to it in code as well.
    methods = [
        (n, m) for n, line in enumerate(lines, start) for m in METHOD.findall(line)
    ]
    types = set(TYPE.findall(text))
    if methods or types:
        if len(types) != 1:
            raise Problem(
                f'{name}:{start}: expected one GetTypeInAnyAssembly("...") for this'
                f" block's reflection, found {len(types)}"
            )
        api = types.pop().replace("+", ".")
        parts += [
            f"internal static class Reflection{start}",
            "{",
            "internal static readonly string[] Names =",
            "{",
            f"nameof(global::{api}),",
        ]
        for number, method in methods:
            parts += [f'#line {number} "{name}"', f"nameof(global::{api}.{method}),"]
        parts += ["};", "}"]
    return "\n".join([*parts, ""])


def write(documents, folder, usings):
    """Write every example, removing any written before, and return how many each document has."""
    counts = {}
    files = {}
    for index, document in enumerate(documents):
        path = document.resolve()
        found = list(blocks(path.read_text(encoding="utf-8-sig"), path.as_posix()))
        if not found:
            raise Problem(f"{path.as_posix()}: no C# examples found")
        for start, lines in found:
            files[f"Example{index}_{start}.cs"] = source(path, start, lines, usings)
        counts[document] = len(found)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("Example*_*.cs"):
        old.unlink()
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="folder to write to")
    parser.add_argument(
        "--usings",
        default="",
        help="namespaces for blocks without any, split by commas",
    )
    parser.add_argument("documents", type=Path, nargs="+", help="Markdown files")
    args = parser.parse_args(argv)
    usings = [using.strip() for using in args.usings.split(",") if using.strip()]
    try:
        counts = write(args.documents, args.out, usings)
    except (Problem, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    for document, count in counts.items():
        print(f"{document.name}: {count} C# example(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
