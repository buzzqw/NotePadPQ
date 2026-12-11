"""Dependency-free BibTeX entry scanning shared by core and the UI."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_ENTRY_HEADER_RE = re.compile(r"@([A-Za-z][\w-]*)\s*([{(])")


def _strip_bib_comments(text: str) -> str:
    """Rimuove i commenti '%' fuori da campi graffati e stringhe tra virgolette.

    La vecchia regex tagliava tutto fino a fine riga: un normale
    ``title={50% coverage}`` rendeva l'entry incompleta e il titolo spariva
    dai suggerimenti di citazione.
    """
    if not text:
        return ""
    out: list[str] = []
    depth = 0
    in_quote = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length:
            out.append(text[index:index + 2])
            index += 2
            continue
        if char == '"':
            in_quote = not in_quote
        elif not in_quote:
            if char == "{":
                depth += 1
            elif char == "}" and depth:
                depth -= 1
            elif char == "%" and depth == 0:
                newline = text.find("\n", index)
                index = length if newline < 0 else newline
                continue
        out.append(char)
        index += 1
    return "".join(out)


def split_bibtex_items(text: str) -> list[str]:
    """Split an entry body on top-level commas, respecting braces and quotes."""
    items: list[str] = []
    start = 0
    depth = 0
    quoted = False
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
        elif char == '"' and depth == 0:
            # Le virgolette dentro {…} sono testo, non delimitatori di stringa
            # (es. title={The 5" disk}).
            quoted = not quoted
        elif not quoted and char in "{(":
            depth += 1
        elif not quoted and char in "})":
            depth = max(0, depth - 1)
        elif char == "," and not quoted and depth == 0:
            items.append(text[start:index])
            start = index + 1
    items.append(text[start:])
    return items


def find_bibtex_entry_end(
    text: str,
    opening_index: int,
    opening: str,
) -> int | None:
    """Return the matching closing delimiter for a BibTeX entry.

    Le virgolette dentro un valore racchiuso tra graffe fanno parte del testo
    (``title={The 5" disk}``): vanno considerate solo al livello esterno
    dell'entry, altrimenti un apostrofo/accento sbilancia il conteggio e
    l'intera voce viene scartata. Anche la ``)`` di un entry parentesizzata
    non deve chiudere se si trova dentro graffe.
    """
    closing = "}" if opening == "{" else ")"
    depth = 0
    brace_depth = 0
    quote_depth = 1 if opening == "{" else 0
    quoted = False
    escaped = False
    for index in range(opening_index, len(text)):
        char = text[index]
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
        elif char == '"' and brace_depth <= quote_depth:
            quoted = not quoted
        elif not quoted:
            if char == "{":
                brace_depth += 1
            elif char == "}":
                brace_depth = max(0, brace_depth - 1)
            if char == opening:
                depth += 1
            elif char == closing:
                # Per un entry fra graffe il conteggio segue tutte le graffe;
                # per uno fra parentesi la ")" dentro {…} non chiude l'entry.
                if opening == "{" or brace_depth == 0:
                    depth -= 1
                    if depth == 0:
                        return index
    return None


def find_bibtex_keys(text: str) -> list[str]:
    """Extract ordinary entry keys, excluding comments and metadata entries."""
    uncommented = _strip_bib_comments(text)
    ignored = {"comment", "preamble", "string"}
    keys: list[str] = []
    # C-level ``search`` jumps straight to the next entry header instead of
    # issuing one regex call per byte.  Advancing past the whole entry (rather
    # than a plain ``finditer``) still avoids matching '@' inside field values.
    pos = 0
    while True:
        match = _ENTRY_HEADER_RE.search(uncommented, pos)
        if match is None:
            break
        end = find_bibtex_entry_end(uncommented, match.end() - 1, match.group(2))
        if end is None:
            # Entry sbilanciata: riscansionare da match.end() rifarebbe
            # scansioni a EOF per ogni '@' successivo (O(n·match)). Salta
            # alla prossima entry a inizio riga (formato .bib abituale).
            nxt = uncommented.find("\n@", match.end())
            if nxt == -1:
                break
            pos = nxt + 1
            continue
        parts = split_bibtex_items(uncommented[match.end():end])
        if match.group(1).lower() not in ignored and parts and parts[0].strip():
            keys.append(parts[0].strip())
        pos = end + 1
    return keys


def _clean_bib_value(value: str) -> str:
    value = value.strip().rstrip(",").strip()
    while len(value) >= 2 and (
        (value[0] == "{" and value[-1] == "}")
        or (value[0] == '"' and value[-1] == '"')
    ):
        value = value[1:-1].strip()
    return " ".join(value.split())


def _first_author_surname(author: str) -> str:
    first = author.split(" and ", 1)[0].strip()
    if not first:
        return ""
    if "," in first:
        return first.split(",", 1)[0].strip()
    parts = first.split()
    return parts[-1] if parts else ""


def parse_bibtex_entries(text: str) -> dict[str, dict[str, str]]:
    """Return ``{key: metadata}`` for ordinary BibTeX entries.

    Metadata contains the entry type plus the fields useful in a citation
    popup: first author surname, year and title.  The parser is deliberately
    forgiving; malformed entries are skipped instead of raising.
    """
    uncommented = _strip_bib_comments(text)
    ignored = {"comment", "preamble", "string"}
    entries: dict[str, dict[str, str]] = {}
    pos = 0
    while True:
        match = _ENTRY_HEADER_RE.search(uncommented, pos)
        if match is None:
            break
        end = find_bibtex_entry_end(
            uncommented, match.end() - 1, match.group(2)
        )
        if end is None:
            nxt = uncommented.find("\n@", match.end())
            if nxt == -1:
                break
            pos = nxt + 1
            continue
        entry_type = match.group(1).lower()
        parts = split_bibtex_items(uncommented[match.end():end])
        pos = end + 1
        if entry_type in ignored or not parts:
            continue
        key = parts[0].strip()
        if not key:
            continue
        fields: dict[str, str] = {}
        for part in parts[1:]:
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip().casefold()
            if name:
                fields[name] = _clean_bib_value(value)
        author = fields.get("author", "")
        year = fields.get("year", "")
        if not year:
            date = fields.get("date", "")
            if date:
                year = date[:4]
        entries[key] = {
            "type": entry_type,
            "author": _first_author_surname(author),
            "year": year,
            "title": fields.get("title", ""),
        }
    return entries




# ─── Editor: parsing completo con span roundtrip ─────────────────────────────



def _blank_bib_comments(text: str) -> str:
    """Come _strip_bib_comments ma sostituisce i commenti con spazi.

    Stessa lunghezza dell'originale: gli span delle entry nel testo
    "blankato" sono validi anche nell'originale (commenti preservati)."""
    if not text:
        return ""
    out: list[str] = []
    depth = 0
    in_quote = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\\" and index + 1 < length:
            out.append(text[index:index + 2])
            index += 2
            continue
        if char == '"':
            in_quote = not in_quote
        elif not in_quote:
            if char == "{":
                depth += 1
            elif char == "}" and depth:
                depth -= 1
            elif char == "%" and depth == 0:
                newline = text.find("\n", index)
                end = length if newline < 0 else newline
                out.append(" " * (end - index))
                index = end
                continue
        out.append(char)
        index += 1
    return "".join(out)


@dataclass
class BibEntry:
    """Una voce BibTeX con span nel testo sorgente (per salvataggi mirati)."""

    key: str
    entry_type: str
    fields: dict[str, str] = field(default_factory=dict)
    start: int = -1   # offset in text (blankato == originale)
    end: int = -1     # offset fine (dopo la graffa di chiusura)

    @property
    def venue(self) -> str:
        for name in ("journal", "booktitle", "publisher"):
            if self.fields.get(name):
                return self.fields[name]
        return ""

    def serialize(self) -> str:
        lines = [f"@{self.entry_type}{{{self.key},"]
        for name, value in self.fields.items():
            if value:
                lines.append(f"  {name} = {{{value}}},")
        lines.append("}")
        return "\n".join(lines)


def parse_bibtex_entries_full(text: str) -> list[BibEntry]:
    """Tutte le voci (tipi non commento/preamble/string) con campi e span."""
    blanked = _blank_bib_comments(text)
    ignored = {"comment", "preamble", "string"}
    entries: list[BibEntry] = []
    pos = 0
    while True:
        match = _ENTRY_HEADER_RE.search(blanked, pos)
        if match is None:
            break
        end = find_bibtex_entry_end(blanked, match.end() - 1, match.group(2))
        if end is None:
            nxt = blanked.find("\n@", match.end())
            if nxt == -1:
                break
            pos = nxt + 1
            continue
        entry_type = match.group(1).casefold()
        parts = split_bibtex_items(blanked[match.end():end])
        span_end = end + 1
        if entry_type not in ignored and parts and parts[0].strip():
            fields: dict[str, str] = {}
            for part in parts[1:]:
                if "=" not in part:
                    continue
                name, value = part.split("=", 1)
                name = name.strip().casefold()
                if name:
                    fields[name] = _clean_bib_value(value)
            entries.append(BibEntry(
                key=parts[0].strip().rstrip(","),
                entry_type=entry_type,
                fields=fields,
                start=match.start(),
                end=span_end,
            ))
        pos = span_end
    return entries


def replace_bib_entries(text: str, entries: list[BibEntry],
                        deleted_spans: list[tuple[int, int]] | None = None) -> str:
    """Ricostruisce il testo sostituendo gli span delle voci serializzate.

    Gli span si riferiscono al testo originale (i commenti sono blankati
    solo per il parsing, mai rimossi): testo fuori dalle voci (commenti,
    @string, spaziature) resta intatto. Le voci con start=-1 (nuove)
    vengono accodate in fondo."""
    result = text
    spans: list[tuple[int, int, str]] = []
    for e in entries:
        if e.start >= 0:
            spans.append((e.start, e.end, e.serialize()))
    for s, e_ in (deleted_spans or []):
        spans.append((s, e_, ""))
    for s, e_, replacement in sorted(spans, key=lambda x: x[0], reverse=True):
        result = result[:s] + replacement + result[e_:]
    new_entries = [e for e in entries if e.start < 0]
    if new_entries:
        if not result.endswith("\n"):
            result += "\n"
        for e in new_entries:
            result += "\n" + e.serialize() + "\n"
    return result


__all__ = [
    "BibEntry",
    "find_bibtex_entry_end",
    "find_bibtex_keys",
    "parse_bibtex_entries",
    "parse_bibtex_entries_full",
    "replace_bib_entries",
    "split_bibtex_items",
]
