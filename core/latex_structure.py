"""Section-level refactoring for LaTeX documents.

Promote/demote shifts a sectioning command and its whole subtree by one
level.  Edits are expressed per line so the UI can apply them through the
editor's undo stack without replacing the whole document.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass

from core.latex_parser import mask_latex_comments
from core.latex_tokenizer import is_latex_escaped

SECTION_LEVELS = (
    "part", "chapter", "section", "subsection",
    "subsubsection", "paragraph", "subparagraph",
)
_SECTION_RE = re.compile(
    r"\\(part|chapter|section|subsection|subsubsection|paragraph|subparagraph)"
    r"(\*?)"
)


@dataclass(frozen=True, slots=True)
class SectionEdit:
    """Replace ``line[start_column:end_column]`` with ``replacement``."""

    line: int
    start_column: int
    end_column: int
    replacement: str


@dataclass(frozen=True, slots=True)
class SelectionEdit:
    """Replace a possibly multi-line selection with ``replacement``."""

    start_line: int
    start_column: int
    end_line: int
    end_column: int
    replacement: str


_MATH_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$", re.DOTALL), "dollar2"),
    (re.compile(r"\\\[(.*?)\\\]", re.DOTALL), "bracket"),
    (re.compile(r"\\\((.*?)\\\)", re.DOTALL), "paren"),
    (
        re.compile(r"\\begin\{(equation|align)(\*?)\}(.*?)\\end\{\1\2\}",
                   re.DOTALL),
        "env",
    ),
    (
        re.compile(r"(?<!\$)(?<!\\)\$([^$\n]+?)(?<!\\)\$(?!\$)"),
        "inline",
    ),
)


def wrap_with_environment(selected: str, environment: str,
                          options: str = "") -> str:
    """Wrap ``selected`` in ``\\begin{environment}`` / ``\\end``."""
    opening = f"\\begin{{{environment}}}"
    if options:
        opening += f"[{options}]"
    body = selected.rstrip("\n")
    return f"{opening}\n{body}\n\\end{{{environment}}}"


def _line_and_column(newlines: list[int], offset: int) -> tuple[int, int]:
    line = bisect.bisect_left(newlines, offset)
    line_start = newlines[line - 1] + 1 if line > 0 else 0
    return line, offset - line_start


def toggle_math_delimiters(text: str, line_index: int,
                           column: int) -> SelectionEdit | None:
    """Cycle the math delimiters around the cursor.

    ``$...$`` ↔ ``\\(...\\)``, ``$$...$$`` → ``\\[...\\]``,
    ``\\[...\\]`` → ``equation*`` → ``align*`` → ``\\[...\\]``.  Converting
    ``align*`` back to ``\\[...\\]`` is refused when the body contains ``&``,
    because brackets cannot contain alignment tabs.
    """
    if not text:
        return None
    newlines = [match.start() for match in re.finditer("\n", text)]
    if line_index < 0 or line_index >= len(newlines) + 1:
        return None
    line_start = newlines[line_index - 1] + 1 if line_index > 0 else 0
    offset = line_start + max(0, column)
    masked = mask_latex_comments(text)

    best: tuple[int, int, str, re.Match] | None = None
    for pattern, kind in _MATH_PATTERNS:
        for match in pattern.finditer(masked):
            if not (match.start() <= offset <= match.end()):
                continue
            if best is None or (match.end() - match.start()) < (best[1] - best[0]):
                best = (match.start(), match.end(), kind, match)
    if best is None:
        return None

    start, end, kind, match = best
    replacement: str | None = None
    if kind == "inline":
        inner = text[match.start(1):match.end(1)]
        replacement = f"\\({inner}\\)"
    elif kind == "paren":
        inner = text[match.start(1):match.end(1)]
        replacement = f"${inner}$"
    elif kind == "dollar2":
        inner = text[match.start(1):match.end(1)]
        replacement = f"\\[{inner}\\]"
    elif kind == "bracket":
        inner = text[match.start(1):match.end(1)]
        replacement = f"\\begin{{equation*}}{inner}\\end{{equation*}}"
    elif kind == "env":
        environment = match.group(1)
        starred = match.group(2) == "*"
        inner = text[match.start(3):match.end(3)]
        if not starred:
            return None
        if environment == "equation":
            replacement = f"\\begin{{align*}}{inner}\\end{{align*}}"
        elif "&" in inner:
            return None
        else:
            replacement = f"\\[{inner}\\]"
    if replacement is None:
        return None

    start_line, start_column = _line_and_column(newlines, start)
    end_line, end_column = _line_and_column(newlines, end)
    return SelectionEdit(
        start_line, start_column, end_line, end_column, replacement)


def _section_spans(text: str):
    """Yield ``(start, end, level, starred)`` for real section commands."""
    masked = mask_latex_comments(text)
    spans = []
    for match in _SECTION_RE.finditer(masked):
        if is_latex_escaped(masked, match.start()):
            continue
        cursor = match.end()
        while cursor < len(masked) and masked[cursor] in " \t":
            cursor += 1
        # \sectioning{...} or \sectionfoo must not be treated as a section.
        if cursor >= len(masked) or masked[cursor] not in "[{":
            continue
        spans.append((
            match.start(),
            match.end(),
            SECTION_LEVELS.index(match.group(1)),
            bool(match.group(2)),
        ))
    return spans


def section_shift_edits(text: str, line_index: int, delta: int) -> list[SectionEdit]:
    """Return the edits that promote/demote the section at ``line_index``.

    The whole subtree (until the next section at the same or a higher level)
    is shifted.  An empty list means the operation is not possible: no
    section, or the target level is outside the supported range.
    """
    if not text or delta == 0 or line_index < 0:
        return []
    spans = _section_spans(text)
    if not spans:
        return []
    newlines = [match.start() for match in re.finditer("\n", text)]

    def line_of(offset: int) -> int:
        return bisect.bisect_left(newlines, offset)

    with_lines = [(span, line_of(span[0])) for span in spans]
    current = -1
    for index, (_span, line) in enumerate(with_lines):
        if line <= line_index:
            current = index
        else:
            break
    if current < 0:
        return []

    current_level = with_lines[current][0][2]
    end = len(with_lines)
    for index in range(current + 1, len(with_lines)):
        if with_lines[index][0][2] <= current_level:
            end = index
            break
    subtree = with_lines[current:end]
    for span, _line in subtree:
        target = span[2] + delta
        if target < 0 or target >= len(SECTION_LEVELS):
            return []

    edits: list[SectionEdit] = []
    for span, line in reversed(subtree):
        start, stop, level, starred = span
        line_start = newlines[line - 1] + 1 if line > 0 else 0
        edits.append(SectionEdit(
            line=line,
            start_column=start - line_start,
            end_column=stop - line_start,
            replacement=(
                "\\" + SECTION_LEVELS[level + delta] + ("*" if starred else "")
            ),
        ))
    return edits


__all__ = [
    "SECTION_LEVELS",
    "SectionEdit",
    "SelectionEdit",
    "section_shift_edits",
    "toggle_math_delimiters",
    "wrap_with_environment",
]
