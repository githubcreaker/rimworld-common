"""Check Markdown and straight quotes, and report Python prose for review.

Run python3 -I .vale/lint.py [--only required|python] [file ...].
The default selection includes tracked and new files that Git doesn't ignore.
"""

import argparse
import ast
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUOTES = re.compile("[\u2018\u2019\u201c\u201d]")
QUOTE_RULE = "RimWorldCommon.StraightQuotes"


def repository_files(root=ROOT):
    names = subprocess.check_output(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            ":(exclude).vale/tests/fixtures/",
        ],
        cwd=root,
    )
    paths = {root / os.fsdecode(name) for name in names.split(b"\0") if name}
    return sorted(p for p in paths if not p.is_symlink() and p.is_file())


def quote_alerts(path):
    """Check every text file, including code spans and string literals Vale skips."""
    try:
        source = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return
    if "\0" in source:
        return
    for number, line in enumerate(source.split("\n"), 1):
        for match in QUOTES.finditer(line):
            yield (
                path,
                number,
                match.start() + 1,
                "error",
                QUOTE_RULE,
                f"Use a straight quote or apostrophe instead of '{match[0]}'.",
            )


def python_markdown(source):
    """Keep comment and docstring tokens at their original source positions."""
    lines = source.split("\n")
    docs = {}
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            )
            and ast.get_docstring(node, clean=False) is not None
        ):
            expr = node.body[0]
            assert expr.end_lineno is not None and expr.end_col_offset is not None
            start = expr.lineno, expr.col_offset
            end = expr.end_lineno, expr.end_col_offset
            for line in range(expr.lineno, expr.end_lineno + 1):
                docs[line] = start, end

    prose = [""] * len(lines)
    indents = [0] * len(lines)
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        line, col = tok.start
        if tok.type == tokenize.COMMENT:
            if re.match(r"#(!|\s*(?:ruff:|fmt:|noqa\b|type:|ty:))", tok.string):
                continue
            text = tok.string[1:]
            col += 1
        elif tok.type == tokenize.STRING and line in docs:
            # AST columns count UTF-8 bytes. Token columns count characters.
            start, end = docs[line]
            pos = line, len(lines[line - 1][:col].encode())
            if not start <= pos < end:
                continue
            opening = re.match(r"""[ruRU]*('{3}|"{3}|'|")""", tok.string)
            assert opening
            text = tok.string[opening.end() : -len(opening[1])]
            # Preserve Markdown code blocks in multiline docstrings, including
            # command examples. Strip only the indentation of the Python code.
            for i in range(line, tok.end[0] - 1):
                indents[i] = max(
                    0, len(lines[i]) - len(lines[i].lstrip()) - tok.start[1]
                )
            col += opening.end()
        else:
            continue
        for i, part in enumerate(text.split("\n"), line - 1):
            prose[i] = prose[i].ljust(col) + part
            col = 0

    offsets = [
        max(0, len(s) - len(s.lstrip()) - indent)
        for s, indent in zip(prose, indents, strict=True)
    ]
    return "\n".join(
        s[offset:].rstrip() for s, offset in zip(prose, offsets, strict=True)
    ), offsets


def vale(paths):
    if not paths:
        return
    # Decide severity here so an advisory spelling finding cannot block CI.
    output = subprocess.check_output(
        [
            "vale",
            "--no-global",
            f"--config={ROOT / '.vale.ini'}",
            "--no-exit",
            "--output=JSON",
            *paths,
        ],
        cwd=ROOT,
    )
    for name, alerts in json.loads(output).items():
        for alert in alerts:
            # The full-text scan reports each quote once.
            if alert["Check"] != QUOTE_RULE:
                yield (
                    Path(name),
                    alert["Line"],
                    alert["Span"][0],
                    alert["Severity"],
                    alert["Check"],
                    alert["Message"],
                )


def python_alerts(paths):
    """Use the Markdown rules without downloading a Python grammar."""
    with tempfile.TemporaryDirectory(prefix="rimworld-vale-") as folder:
        copies = {}
        for path in paths:
            if path.suffix != ".py":
                continue
            try:
                text, offsets = python_markdown(path.read_text(encoding="utf-8-sig"))
            except (SyntaxError, UnicodeDecodeError, tokenize.TokenError) as exc:
                yield (
                    path,
                    1,
                    1,
                    "info",
                    "Python",
                    f"Could not read Python prose: {exc}",
                )
                continue
            if text.strip():
                copy = Path(folder).resolve() / f"{len(copies)}.md"
                copy.write_text(text, encoding="utf-8")
                copies[copy] = path, offsets
        for copy, line, col, _, rule, message in vale(list(copies)):
            path, offsets = copies[copy]
            yield path, line, col + offsets[line - 1], "info", rule, message


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=("required", "python"))
    parser.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args(argv)
    try:
        for path in args.files:
            if not path.is_file():
                parser.error(f"{path}: no such file")
        paths = (
            sorted({p.resolve() for p in args.files})
            if args.files
            else repository_files()
        )
        alerts = []
        if args.only != "python":
            alerts.extend(vale([p for p in paths if p.suffix == ".md"]))
            for path in paths:
                alerts.extend(quote_alerts(path))
        if args.only != "required":
            alerts.extend(python_alerts(paths))
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        print(f"Prose checks failed: {exc}", file=sys.stderr)
        return 2
    for path, line, col, level, rule, message in sorted(alerts):
        print(f"{os.path.relpath(path)}:{line}:{col}: {level}: {rule}: {message}")
    return int(any(level == "error" for _, _, _, level, _, _ in alerts))


if __name__ == "__main__":
    sys.exit(main())
