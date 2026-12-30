"""Extract C# comments as Markdown while preserving line and column positions."""

import re

# Doc-comment markup, replaced by text of the same length so that columns still match the C# file.
REFERENCE = re.compile(
    r'<(?:see|seealso|paramref|typeparamref)\s+(?:cref|name|langword)="([^"]*)"\s*/>'
)
NAMED_BLOCK = re.compile(r'<(?:param|typeparam)\s+name="([^"]*)"\s*>')
CODE_OPEN, CODE_CLOSE = re.compile(r"<c>"), re.compile(r"</c>")
OTHER_TAG = re.compile(r"</?[A-Za-z][^>]*>")
ENTITY = re.compile(r"&(lt|gt|amp|quot|apos);")
ENTITY_TEXT = {"lt": "<", "gt": ">", "amp": "&", "quot": '"', "apos": "'"}


def padded(text, length):
    return text + " " * (length - len(text)) if len(text) <= length else text[:length]


def markdown_of_doc_text(text):
    """Turns doc-comment markup into Markdown of the same length."""
    text = REFERENCE.sub(
        lambda m: padded("`" + m.group(1) + "`", len(m.group(0))), text
    )
    text = NAMED_BLOCK.sub(
        lambda m: padded("`" + m.group(1) + "`", len(m.group(0))), text
    )
    text = CODE_OPEN.sub("  `", text)
    text = CODE_CLOSE.sub("`   ", text)
    text = OTHER_TAG.sub(lambda m: " " * len(m.group(0)), text)
    return ENTITY.sub(lambda m: padded(ENTITY_TEXT[m.group(1)], len(m.group(0))), text)


def end_of_literal(source, i):
    """Where the string or char literal starting at i ends (just past it), or None if none starts there.

    Knows "...", @"..." and C# 11's raw strings (three or more quotes), each with or without $ for interpolation.
    Verbatim and raw strings can span lines; a regular string or char literal that isn't closed ends with its line.
    An interpolated string's holes ({...}) are skipped as code, so the literals inside them don't end it.
    """
    j = i
    while source.startswith(("$", "@"), j):
        j += 1
    if source.startswith('"', j):
        prefix = source[i:j]
        verbatim, dollars = "@" in prefix, prefix.count("$")
        k = j
        while source.startswith('"', k):
            k += 1
        quotes = k - j
        if quotes >= 3 and not verbatim:
            close = '"' * quotes
            k = j + quotes
            while k < len(source) and not source.startswith(close, k):
                if dollars and source.startswith("{" * dollars, k):
                    # In a run of braces the last `dollars` open the hole; any before them are text.
                    while source.startswith("{", k + dollars):
                        k += 1
                    k = end_of_hole(source, k + dollars, dollars)
                else:
                    k += 1
            return min(k + quotes, len(source))
        k = j + 1
        while k < len(source):
            ch = source[k]
            if ch == '"':
                if verbatim and source.startswith('""', k):
                    k += 2
                    continue
                return k + 1
            if ch == "{" and dollars:
                k = (
                    k + 2
                    if source.startswith("{{", k)
                    else end_of_hole(source, k + 1, 1)
                )
                continue
            if ch == "\n" and not verbatim:
                return k
            k += 2 if ch == "\\" and not verbatim else 1
        return len(source)
    if j == i and source.startswith("'", i):
        k = i + 1
        while k < len(source) and source[k] not in "'\n":
            k += 2 if source[k] == "\\" else 1
        return k + 1 if source.startswith("'", k) else min(k, len(source))
    return None


def end_of_hole(source, k, braces):
    """Where the interpolation hole whose code starts at k ends: just past its `braces` closing braces.

    Brackets are counted and literals skipped, so only the hole's own closing braces end it. A format specifier
    (after a ':' outside brackets) is text up to them. Comments inside a hole are skipped, not checked.
    """
    close = "}" * braces
    depth = 0
    while k < len(source):
        if depth == 0 and source.startswith(close, k):
            return k + braces
        ch = source[k]
        if ch == ":" and depth == 0:
            end = source.find(close, k)
            return len(source) if end < 0 else end + braces
        if source.startswith("//", k):
            end = source.find("\n", k)
            k = len(source) if end < 0 else end
            continue
        if source.startswith("/*", k):
            end = source.find("*/", k + 2)
            k = len(source) if end < 0 else end + 2
            continue
        end = end_of_literal(source, k)
        if end is not None:
            k = end
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(depth - 1, 0)
        k += 1
    return len(source)


def comment_text(source):
    """The C# source with everything but its comments' text blanked to spaces, so lines and columns still match.

    The comment markers go too (//, ///, /* and */), and so does the '*' that starts a block comment's later lines.
    """
    text = [ch if ch == "\n" else " " for ch in source]
    i = 0
    while i < len(source):
        if source.startswith("//", i):
            start = i + (3 if source.startswith("///", i) else 2)
            end = source.find("\n", start)
            end = len(source) if end < 0 else end
            text[start:end] = source[start:end]
            i = end
        elif source.startswith("/*", i):
            start = i + 2
            end = source.find("*/", start)
            end = len(source) if end < 0 else end
            text[start:end] = source[start:end]
            for line in re.finditer(r"\n[ \t]*\*(?!/)", source[start:end]):
                text[start + line.end() - 1] = " "
            i = end + 2
        else:
            end = end_of_literal(source, i)
            i = i + 1 if end is None else end
    return "".join(text)


def comment_markdown(path):
    """The comments of a C# file as Markdown, one line per source line, and each line's column offset."""
    with open(path, encoding="utf-8-sig") as f:
        lines = comment_text(f.read()).split("\n")
    markdown, offsets = [], []
    for line in lines:
        text = markdown_of_doc_text(line)
        # Leading spaces would make an indented code block, which Vale skips.
        indent = len(text) - len(text.lstrip())
        markdown.append(text.strip())
        offsets.append(indent)
    return "\n".join(markdown) + "\n", offsets
