"""Math block extraction and light macro expansion for the hover preview.

matplotlib's mathtext is used by the existing renderer, so the goal here is
not full TeX fidelity: extract the whole construct (including across lines),
expand simple user macros, and leave the rest to the renderer.  The functions
are pure and UI-free so they can be unit-tested.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from core.latex_checks import read_group
from core.latex_parser import mask_latex_comments
from core.latex_project import (
    collect_included_files,
    read_cached_text,
    resolve_project_root,
)

_BLOCK_ENVIRONMENTS = (
    "equation*?", "displaymath", "align*?", "gather*?", "multline*?",
    "alignat*?", "flalign*?", "eqnarray*?",
)
_MULTILINE_PATTERNS: tuple[tuple[re.Pattern, int], ...] = (
    (
        re.compile(
            r"\\begin\{(" + "|".join(_BLOCK_ENVIRONMENTS) + r")\}"
            r"(.*?)\\end\{\1\}",
            re.DOTALL,
        ),
        2,
    ),
    (re.compile(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$", re.DOTALL), 1),
    (re.compile(r"\\\[(.*?)\\\]", re.DOTALL), 1),
    (re.compile(r"\\\((.*?)\\\)", re.DOTALL), 1),
)
_SINGLE_LINE_PATTERNS: tuple[tuple[re.Pattern, int], ...] = (
    (re.compile(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$"), 1),
    (re.compile(r"\\\[(.*?)\\\]"), 1),
    (re.compile(r"\\\((.*?)\\\)"), 1),
    (re.compile(r"(?<!\$)(?<!\\)\$([^$\n]+?)(?<!\\)\$(?!\$)"), 1),
)
_COMMAND_RE = re.compile(r"\\[A-Za-z@]+")
_NEWCOMMAND_RE = re.compile(
    r"\\(?:(?:re)?newcommand|providecommand)\*?\s*\{?\s*"
    r"(?P<name>\\[A-Za-z@]+)\s*\}?"
    r"\s*(?:\[(?P<args>\d+)\])?\s*\{"
)
_DECLARE_OP_RE = re.compile(
    r"\\DeclareMathOperator\*?\s*\{\s*(?P<name>\\[A-Za-z@]+)\s*\}\s*\{"
)

_MACRO_CACHE_MAX = 32
_MACRO_CACHE: dict[tuple[str, int, int], dict[str, str]] = {}


@dataclass(frozen=True, slots=True)
class MathBlock:
    """A math construct found around a cursor position."""

    formula: str
    start_line: int
    end_line: int


def _block_from_line(line: str, line_index: int, column: int) -> MathBlock | None:
    for pattern, group in _SINGLE_LINE_PATTERNS:
        for match in pattern.finditer(line):
            if match.start(group) <= column <= match.end(group):
                formula = match.group(group).strip()
                if formula:
                    return MathBlock(formula, line_index, line_index)
    return None


def extract_math_block(lines: list[str], line_index: int, column: int,
                       max_lines: int = 30) -> MathBlock | None:
    """Return the math construct containing ``(line_index, column)``.

    Display constructs (``\\[...\\]``, ``$$...$$``, equation/align families)
    may span several lines, up to ``max_lines``; inline ``$...$`` is limited
    to the cursor line to avoid pairing unrelated formulas.
    """
    if not lines or line_index < 0 or line_index >= len(lines):
        return None
    start = max(0, line_index - max_lines)
    end = min(len(lines), line_index + max_lines + 1)
    window_lines = lines[start:end]
    window = "\n".join(window_lines)
    local_line = line_index - start
    local_column = max(0, min(column, len(window_lines[local_line])))
    offset = (
        sum(len(text) + 1 for text in window_lines[:local_line])
        + local_column
    )
    masked = mask_latex_comments(window)
    for pattern, group in _MULTILINE_PATTERNS:
        for match in pattern.finditer(masked):
            if not (match.start(group) <= offset <= match.end(group)):
                continue
            formula = window[match.start(group):match.end(group)].strip()
            if not formula:
                continue
            block_start = window.count("\n", 0, match.start(group))
            block_end = window.count("\n", 0, match.end(group))
            if block_end - block_start > max_lines:
                return None
            return MathBlock(
                formula,
                start + block_start,
                start + block_end,
            )
    masked_line = masked.split("\n")[local_line]
    return _block_from_line(masked_line, line_index, local_column)


def collect_math_macros(text: str | None) -> dict[str, str]:
    """Collect zero-argument ``\\newcommand`` and ``\\DeclareMathOperator``."""
    if not text:
        return {}
    code = mask_latex_comments(text)
    macros: dict[str, str] = {}
    for match in _NEWCOMMAND_RE.finditer(code):
        arguments = match.group("args")
        if arguments and arguments != "0":
            continue
        body = read_group(code, match.end() - 1)
        if body is None:
            continue
        name = match.group("name")
        replacement = body[0].strip()
        if name and replacement:
            macros[name] = replacement
    for match in _DECLARE_OP_RE.finditer(code):
        body = read_group(code, match.end() - 1)
        if body is None:
            continue
        name = match.group("name")
        replacement = body[0].strip()
        if name and replacement:
            macros[name] = f"\\mathrm{{{replacement}}}"
    return macros


def _macros_for_source(path: Path) -> dict[str, str]:
    """Parse one project source, cached by path, mtime and size."""
    try:
        stat = path.stat()
        key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    cached = _MACRO_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        data = collect_math_macros(read_cached_text(path))
    except (OSError, UnicodeError):
        return {}
    if len(_MACRO_CACHE) >= _MACRO_CACHE_MAX:
        _MACRO_CACHE.clear()
    _MACRO_CACHE[key] = data
    return data


def collect_project_math_macros(tex_path: str | Path | None,
                                current_text: str = "") -> dict[str, str]:
    """Collect macros from the project sources plus the live buffer."""
    if not tex_path:
        return collect_math_macros(current_text)
    path = Path(tex_path)
    try:
        root = resolve_project_root(path)
    except (OSError, RuntimeError, ValueError):
        root = path
    try:
        sources = collect_included_files(root)
    except (OSError, RuntimeError, ValueError):
        sources = [path]
    macros: dict[str, str] = {}
    for source in sources:
        macros.update(_macros_for_source(source))
    # Il buffer può contenere definizioni non ancora salvate.
    macros.update(collect_math_macros(current_text))
    return macros


def normalize_math_for_mathtext(formula: str | None,
                                macros: dict[str, str] | None = None) -> str:
    """Prepare a formula for matplotlib mathtext.

    Expands simple user macros, strips ``\\label``/``\\tag`` and reduces
    multi-row constructs to the first row, since mathtext does not support
    alignment tabs or ``\\\\`` row separators.
    """
    text = formula or ""
    if macros:
        for _ in range(3):
            changed = False

            def replace(match):
                nonlocal changed
                replacement = macros.get(match.group(0))
                if replacement is None:
                    return match.group(0)
                changed = True
                return replacement

            text = _COMMAND_RE.sub(replace, text)
            if not changed:
                break
    text = re.sub(r"\\(?:label|tag)\*?\{[^{}]*\}", "", text)
    text = text.replace("&", "")
    text = text.split(r"\\", 1)[0]
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


__all__ = [
    "MathBlock",
    "collect_math_macros",
    "collect_project_math_macros",
    "extract_math_block",
    "normalize_math_for_mathtext",
]
