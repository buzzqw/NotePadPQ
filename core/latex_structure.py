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


__all__ = ["SECTION_LEVELS", "SectionEdit", "section_shift_edits"]
