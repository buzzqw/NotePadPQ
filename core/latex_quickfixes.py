"""Deterministic Quick Fixes for ChkTeX diagnostics.

Each fix is a set of text edits on one source line.  The caller applies them
through the editor's undo stack; keeping the logic pure makes the mappings
easy to test and safe to reuse from a future background linter.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_REF_COMMANDS_RE = re.compile(
    r"\\(?:ref|eqref|pageref|autoref|cref|Cref|cite|citep|citet|parencite|"
    r"textcite|vref|vpageref|labelcref)\b"
)
_COMMAND_SPACE_RE = re.compile(r"\\[A-Za-z@]+\*?(\s)")
_INLINE_MATH_RE = re.compile(
    r"(?<!\$)(?<!\\)\$([^$\n]+?)(?<!\\)\$(?!\$)")
_DISPLAY_MATH_RE = re.compile(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$")
_DOTS_RE = re.compile(r"\.\.\.")


@dataclass(frozen=True, slots=True)
class TextEdit:
    """Replace ``line[start:end]`` with ``text`` (zero-based columns)."""

    start: int
    end: int
    text: str


@dataclass(frozen=True, slots=True)
class QuickFix:
    """A user-visible fix made of one or more edits."""

    title: str
    edits: tuple[TextEdit, ...]

    def apply(self, line: str) -> str:
        result = line
        for edit in sorted(
                self.edits, key=lambda item: item.start, reverse=True):
            result = result[:edit.start] + edit.text + result[edit.end:]
        return result


def _closest(positions: list[int], index: int, limit: int = 2) -> int | None:
    if not positions:
        return None
    best = min(positions, key=lambda position: abs(position - index))
    return best if abs(best - index) <= limit else None


def _fix_command_space(line: str, index: int) -> QuickFix | None:
    spaces = [match.start(1) for match in _COMMAND_SPACE_RE.finditer(line)]
    position = _closest(spaces, index)
    if position is None:
        return None
    return QuickFix(
        "Inserisci {} dopo il comando",
        (TextEdit(position, position, "{}"),),
    )


def _fix_nonbreaking_space(line: str, index: int) -> QuickFix | None:
    starts = [match.start() for match in _REF_COMMANDS_RE.finditer(line)]
    position = _closest(starts, index)
    if position is None:
        return None
    if position == 0 or line[position - 1] != " ":
        return None
    return QuickFix(
        "Usa uno spazio non separabile (~)",
        (TextEdit(position - 1, position, "~"),),
    )


def _fix_dots(line: str, index: int) -> QuickFix | None:
    starts = [
        match.start() for match in _DOTS_RE.finditer(line)
        if match.start() == 0 or line[match.start() - 1] != "\\"
    ]
    position = _closest(starts, index)
    if position is None:
        return None
    return QuickFix(
        "Sostituisci ... con \\dots",
        (TextEdit(position, position + 3, "\\dots"),),
    )


def _fix_inline_math(line: str, index: int) -> QuickFix | None:
    for match in _INLINE_MATH_RE.finditer(line):
        if match.start() <= index <= match.end():
            return QuickFix(
                "Usa \\(...\\) invece di $...$",
                (
                    TextEdit(match.start(), match.start() + 1, "\\("),
                    TextEdit(match.end() - 1, match.end(), "\\)"),
                ),
            )
    return None


def _fix_display_math(line: str, index: int) -> QuickFix | None:
    for match in _DISPLAY_MATH_RE.finditer(line):
        if match.start() <= index <= match.end():
            return QuickFix(
                "Usa \\[...\\] invece di $$...$$",
                (
                    TextEdit(match.start(), match.start() + 2, "\\["),
                    TextEdit(match.end() - 2, match.end(), "\\]"),
                ),
            )
    return None


def _fix_quote(line: str, index: int) -> QuickFix | None:
    position = index
    if position >= len(line) or line[position] != '"':
        position = line.find('"', max(0, index - 1))
    if position < 0 or position >= len(line) or line[position] != '"':
        return None
    prefix = line[:position]
    before = prefix.rstrip()
    had_space = len(before) != len(prefix)
    opening = (
        not before
        or had_space
        or before[-1] in "([{-—"
    )
    replacement = "``" if opening else "''"
    return QuickFix(
        "Usa le virgolette tipografiche",
        (TextEdit(position, position + 1, replacement),),
    )


_FIXES = {
    "1": _fix_command_space,
    "2": _fix_nonbreaking_space,
    "11": _fix_dots,
    "18": _fix_quote,
    "32": _fix_quote,
    "33": _fix_quote,
    "34": _fix_quote,
    "45": _fix_inline_math,
    "46": _fix_display_math,
}


def quick_fix_for(diagnostic, line: str) -> QuickFix | None:
    """Return the deterministic fix for a ChkTeX diagnostic, if any.

    ``diagnostic`` is a ``LatexDiagnostic``-like object with ``code`` and
    ``column`` attributes.  Only ChkTeX diagnostics are handled.
    """
    if getattr(diagnostic, "source", "") != "chktex":
        return None
    code = str(getattr(diagnostic, "code", "") or "")
    handler = _FIXES.get(code)
    if handler is None:
        return None
    column = getattr(diagnostic, "column", None)
    if column is None:
        return None
    index = max(0, min(len(line), int(column) - 1))
    return handler(line, index)


__all__ = ["QuickFix", "TextEdit", "quick_fix_for"]
