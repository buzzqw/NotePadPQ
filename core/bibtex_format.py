"""Formatting and sorting for BibTeX files.

The functions are deliberately conservative: field values are preserved
verbatim, only indentation/alignment and entry order change.  Non-entry text
(comments, ``@string``, ``@preamble``) is not discarded.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from core.bibtex_parser import find_bibtex_entry_end, split_bibtex_items

_HEADER_RE = re.compile(r"@([A-Za-z][\w-]*)\s*([{(])")
_IGNORED_KINDS = frozenset({"comment", "preamble", "string"})
_YEAR_RE = re.compile(r"\d{4}")


@dataclass(frozen=True, slots=True)
class BibEntry:
    kind: str
    key: str
    fields: tuple[tuple[str, str], ...]
    start: int
    end: int


def parse_bib_entries(text: str) -> list[BibEntry]:
    """Return the ordinary entries with their source spans."""
    entries: list[BibEntry] = []
    position = 0
    while True:
        match = _HEADER_RE.search(text, position)
        if match is None:
            break
        end = find_bibtex_entry_end(
            text, match.end() - 1, match.group(2))
        if end is None:
            position = match.end()
            continue
        kind = match.group(1).lower()
        if kind not in _IGNORED_KINDS:
            parts = split_bibtex_items(text[match.end():end])
            if parts and parts[0].strip():
                fields: list[tuple[str, str]] = []
                for part in parts[1:]:
                    if "=" not in part:
                        continue
                    name, value = part.split("=", 1)
                    name = name.strip()
                    if name:
                        fields.append((name, value.strip()))
                entries.append(BibEntry(
                    kind=kind,
                    key=parts[0].strip(),
                    fields=tuple(fields),
                    start=match.start(),
                    end=end + 1,
                ))
        position = end + 1
    return entries


def format_entry(entry: BibEntry, *, indent: str = "  ",
                 align: bool = True,
                 trailing_comma: bool = True) -> str:
    """Reformat a single entry, preserving field values verbatim."""
    if not entry.fields:
        return f"@{entry.kind}{{{entry.key}}}"
    width = max(len(name) for name, _value in entry.fields)
    lines = [f"@{entry.kind}{{{entry.key},"]
    for index, (name, value) in enumerate(entry.fields):
        padding = " " * (width - len(name)) if align else ""
        comma = "," if trailing_comma or index < len(entry.fields) - 1 else ""
        lines.append(f"{indent}{name}{padding} = {value}{comma}")
    lines.append("}")
    return "\n".join(lines)


def format_bibtex(text: str, *, indent: str = "  ", align: bool = True,
                  trailing_comma: bool = True) -> str:
    """Format all ordinary entries in place, preserving everything else."""
    entries = parse_bib_entries(text)
    if not entries:
        return text
    result = text
    for entry in reversed(entries):
        result = (
            result[:entry.start]
            + format_entry(
                entry, indent=indent, align=align,
                trailing_comma=trailing_comma)
            + result[entry.end:]
        )
    return result


def _field(entry: BibEntry, name: str) -> str:
    for field_name, value in entry.fields:
        if field_name.casefold() == name:
            return value.strip().strip("{}").strip('"').strip()
    return ""


def _entry_year(entry: BibEntry) -> str:
    year = _field(entry, "year")
    if year:
        match = _YEAR_RE.search(year)
        return match.group(0) if match else ""
    date = _field(entry, "date")
    match = _YEAR_RE.search(date)
    return match.group(0) if match else ""


def _entry_author(entry: BibEntry) -> str:
    author = _field(entry, "author")
    return author.split(" and ", 1)[0].casefold()


def _sort_key(entry: BibEntry, by: str):
    key = entry.key.casefold()
    if by in {"year", "year-desc"}:
        year = _entry_year(entry)
        year_value = -int(year) if year.isdigit() else 9999
        return (year_value, key)
    if by == "author":
        return (_entry_author(entry), _entry_year(entry), key)
    return (key,)


def sort_bibtex(text: str, *, by: str = "key") -> str:
    """Reorder entries by ``key``, ``year-desc`` or ``author``.

    Non-entry text (comments, ``@string``, ``@preamble``) is kept at the top
    in its original order; entries are separated by a blank line.
    """
    entries = parse_bib_entries(text)
    if len(entries) < 2:
        return text
    non_entry: list[str] = []
    position = 0
    for entry in entries:
        non_entry.append(text[position:entry.start])
        position = entry.end
    non_entry.append(text[position:])
    preamble = "".join(non_entry)
    preamble = re.sub(r"\n{3,}", "\n\n", preamble).strip()
    ordered = sorted(entries, key=lambda entry: _sort_key(entry, by))
    body = "\n\n".join(
        text[entry.start:entry.end].strip() for entry in ordered)
    if preamble:
        return f"{preamble}\n\n{body}\n"
    return f"{body}\n"


def find_duplicate_keys(text: str) -> dict[str, int]:
    """Return ``{key: count}`` for keys defined more than once."""
    counts: dict[str, int] = {}
    for entry in parse_bib_entries(text):
        counts[entry.key] = counts.get(entry.key, 0) + 1
    return {
        key: count for key, count in counts.items() if count > 1
    }


__all__ = [
    "BibEntry",
    "find_duplicate_keys",
    "format_bibtex",
    "format_entry",
    "parse_bib_entries",
    "sort_bibtex",
]
