"""Project-wide LaTeX references analysis.

The scanner in this module is deliberately independent from widgets and editor
instances.  It accepts a file path plus an optional in-memory snapshot, which
makes it suitable for a QThread, a command-line caller, or a future service.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from core.bibtex_parser import find_bibtex_keys
from core.latex_citations import extract_latex_citation_occurrences
from core.latex_parser import (
    extract_label_reference_occurrences,
    extract_sections,
    mask_latex_comments,
    strip_latex_comments,
)
from core.latex_project import (
    collect_included_files,
    read_cached_text,
)
from core.latex_tokenizer import iter_command_calls

_BIBITEM_RE = re.compile(r"\\bibitem(?:\[[^]]*\])?\s*\{([^}]+)\}")
_COMMAND_RE = re.compile(r"\\([A-Za-z@]+)")
_TEX_EXTENSIONS = (".tex", ".ltx", ".latex")
_BIB_EXTENSIONS = (".bib",)
_IMAGE_EXTENSIONS = (
    ".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg", ".webp",
    ".bmp", ".gif", ".tif", ".tiff",
)
_SOURCE_COMMANDS = frozenset({
    "input", "include", "subfile", "import", "subimport", "includefrom",
    "subinputfrom",
})
_ASSET_COMMANDS = frozenset({
    "includegraphics", "includesvg", "includepdf", "inputminted",
    "lstinputlisting", "verbatiminput",
})
_BIB_COMMANDS = frozenset({"bibliography", "addbibresource"})


@dataclass(frozen=True, slots=True)
class LatexLocation:
    """A source location. Lines are one-based; columns are zero-based."""

    file: Path
    line: int
    column: int = 0
    end_column: int | None = None


@dataclass(frozen=True, slots=True)
class LatexReference:
    """A label definition, label reference, or citation occurrence."""

    key: str
    location: LatexLocation
    kind: str
    command: str = ""

    @property
    def file(self) -> Path:
        return self.location.file

    @property
    def line(self) -> int:
        return self.location.line

    @property
    def column(self) -> int:
        return self.location.column


@dataclass(frozen=True, slots=True)
class LatexInclude:
    """A source, bibliography, or asset path used by a LaTeX command."""

    requested: str
    kind: str
    location: LatexLocation
    resolved: Path | None = None

    @property
    def file(self) -> Path:
        return self.location.file

    @property
    def line(self) -> int:
        return self.location.line

    @property
    def missing(self) -> bool:
        return self.resolved is None


@dataclass(frozen=True, slots=True)
class LatexSection:
    """A section heading collected from one source file."""

    title: str
    kind: str
    depth: int
    location: LatexLocation


@dataclass(frozen=True, slots=True)
class LatexReferencesAnalysis:
    """Immutable result returned by :func:`analyze_latex_project`."""

    root: Path | None
    files: tuple[Path, ...]
    definitions: tuple[LatexReference, ...] = ()
    references: tuple[LatexReference, ...] = ()
    citations: tuple[LatexReference, ...] = ()
    undefined: tuple[LatexReference, ...] = ()
    undefined_citations: tuple[LatexReference, ...] = ()
    duplicates: tuple[LatexReference, ...] = ()
    unused: tuple[LatexReference, ...] = ()
    includes: tuple[LatexInclude, ...] = ()
    assets: tuple[LatexInclude, ...] = ()
    missing_includes: tuple[LatexInclude, ...] = ()
    missing_assets: tuple[LatexInclude, ...] = ()
    bibliography_files: tuple[Path, ...] = ()
    bibliography_keys: tuple[str, ...] = ()
    unused_citations: tuple[str, ...] = ()
    sections: tuple[LatexSection, ...] = ()

    @property
    def duplicate(self) -> tuple[LatexReference, ...]:
        """Singular compatibility spelling for consumers displaying a list."""
        return self.duplicates


def _command_name(text: str, position: int) -> str:
    match = _COMMAND_RE.match(text, position)
    return "" if match is None else match.group(1)


def _line_column(text: str, position: int) -> tuple[int, int]:
    line_start = text.rfind("\n", 0, position) + 1
    return text.count("\n", 0, position) + 1, position - line_start


def _line_starts(text: str) -> list[int]:
    """Indici di inizio riga, calcolati una volta per documento.

    ``_line_column`` riscansiona il prefisso a ogni chiamata (count/rfind):
    con molte occorrenze l'analisi diventa O(n·occorrenze). Con gli start
    precalcolati ogni lookup è un bisect O(log n)."""
    return [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]


def _line_column_from_starts(starts: list[int], position: int) -> tuple[int, int]:
    line = bisect.bisect_right(starts, position) - 1
    return line + 1, position - starts[line]


_masked_comments = mask_latex_comments


def _source_texts(
    current_file: str | Path | None,
    content: str | None,
    max_depth: int,
) -> tuple[Path | None, list[tuple[Path, str]]]:
    if current_file is None:
        return None, [(Path("<memory>"), content or "")]

    current = Path(current_file).expanduser().resolve()
    root = current
    try:
        from core.latex_project import resolve_project_root

        root = resolve_project_root(current, content)
    except (OSError, RuntimeError, ValueError):
        pass

    paths = collect_included_files(root, max_depth=max_depth)
    # Il file corrente può non essere (ancora) incluso nella root, oppure
    # contenere modifiche non salvate: va sempre analizzato per primo.
    if current.is_file() or content is not None:
        if not any(path.resolve() == current for path in paths):
            paths = [current, *paths]

    sources: list[tuple[Path, str]] = []
    for path in paths:
        try:
            # Use the shared mtime-keyed LRU like the rest of core: repeated
            # project-wide analyses no longer re-read and re-decode unchanged
            # files from disk on every debounced tick.
            source = content if path == current and content is not None else read_cached_text(path)
        except OSError:
            continue
        sources.append((path.resolve(), source))
    if not sources and content is not None:
        sources.append((current, content))
    return root, sources


def _iter_group_commands(code: str, names: Iterable[str]):
    """Yield ``(command, argument, argument_start)`` for simple group commands.

    ``code`` must already be comment-masked so the reported offsets stay valid.
    """
    for command, _start, _optionals, mandatories in iter_command_calls(
            code, names, n_optional=0, n_mandatory=1):
        if mandatories:
            content_start, content_end = mandatories[0]
            yield command, code[content_start:content_end], content_start


def _iter_command_groups(code: str, names: Iterable[str], max_groups: int = 2):
    """Yield command arguments while accepting optional and multiple groups.

    ``code`` must already be comment-masked so the reported offsets stay valid.
    """
    for command, _start, optionals, mandatories in iter_command_calls(
            code, names, n_optional=1, n_mandatory=max_groups):
        groups = (list(optionals) + list(mandatories))[:max_groups]
        if groups:
            yield command, [(code[start:end], start) for start, end in groups]


def _graphicspath_dirs_from_code(code: str) -> list[str]:
    """Estrae le directory da un sorgente già mascherato nei commenti."""
    dirs: list[str] = []
    for _, argument, _ in _iter_group_commands(code, {"graphicspath"}):
        for item in re.findall(r"\{([^{}]+)\}", argument):
            item = item.strip()
            if item and item not in dirs:
                dirs.append(item)
    return dirs


def graphicspath_dirs(content: str | None) -> list[str]:
    """Restituisce le directory dichiarate da ``\\graphicspath{{a/}{b/}}``.

    I valori sono restituiti così come scritti nel documento (di norma
    relativi alla radice); la risoluzione spetta al chiamante.  È usata dal
    completamento dei percorsi e dall'hover delle immagini, che altrimenti
    vedrebbero solo la directory del file corrente.
    """
    if not content:
        return []
    return _graphicspath_dirs_from_code(mask_latex_comments(content))


def _resolve_candidates(base: Path, requested: str, extensions: tuple[str, ...]) -> Path | None:
    path = (base / requested.strip()).expanduser().resolve()
    candidates = [path]
    if path.suffix == "":
        candidates.extend(path.with_suffix(extension) for extension in extensions)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _resolve_source(base: Path, requested: str) -> Path | None:
    return _resolve_candidates(base, requested, _TEX_EXTENSIONS)


def _parse_include_entries(path: Path, text: str) -> tuple[list[LatexInclude], list[LatexInclude]]:
    includes: list[LatexInclude] = []
    assets: list[LatexInclude] = []
    code = _masked_comments(text)
    starts = _line_starts(text)

    for command, groups in _iter_command_groups(code, _SOURCE_COMMANDS | _BIB_COMMANDS):
        argument, argument_start = groups[-1]
        line, column = _line_column_from_starts(starts, argument_start)
        location = LatexLocation(path, line, column, column + len(argument))
        if command in _SOURCE_COMMANDS:
            requested = argument.strip()
            base = path.parent
            if command in {"import", "subimport", "includefrom", "subinputfrom"} and len(groups) >= 2:
                prefix, _ = groups[-2]
                base = (base / prefix.strip()).resolve()
            includes.append(LatexInclude(
                requested, command, location, _resolve_source(base, requested),
            ))
        else:
            for requested in argument.split(","):
                requested = requested.strip()
                if not requested:
                    continue
                includes.append(LatexInclude(
                    requested, command, location,
                    _resolve_candidates(path.parent, requested, _BIB_EXTENSIONS),
                ))

    graphics_dirs = [path.parent]
    graphics_dirs.extend(
        (path.parent / item).resolve()
        for item in _graphicspath_dirs_from_code(code)
    )

    for command, groups in _iter_command_groups(code, _ASSET_COMMANDS):
        argument, argument_start = groups[-1]
        line, column = _line_column_from_starts(starts, argument_start)
        location = LatexLocation(path, line, column, column + len(argument))
        requested = argument.strip()
        extensions = (".svg",) if command == "includesvg" else _IMAGE_EXTENSIONS
        resolved = next(
            (candidate for directory in graphics_dirs
             if (candidate := _resolve_candidates(directory, requested, extensions)) is not None),
            None,
        )
        assets.append(LatexInclude(requested, command, location, resolved))
    return includes, assets


def _bib_keys(path: Path) -> set[str]:
    try:
        text = read_cached_text(path)
    except OSError:
        return set()
    return set(find_bibtex_keys(text))


def analyze_latex_project(
    current_file: str | Path | None,
    content: str | None = None,
    *,
    max_depth: int = 5,
) -> LatexReferencesAnalysis:
    """Scan the resolved project containing ``current_file``.

    ``content`` replaces the on-disk text for ``current_file`` and is useful
    for unsaved editor state. The function performs no UI or network work.
    """
    root, sources = _source_texts(current_file, content, max_depth)
    definitions: list[LatexReference] = []
    references: list[LatexReference] = []
    citations: list[LatexReference] = []
    includes: list[LatexInclude] = []
    assets: list[LatexInclude] = []
    bibliography_files: set[Path] = set()
    sections: list[LatexSection] = []
    nocite_all = False

    for path, text in sources:
        for kind, title, line in extract_sections(text):
            sections.append(LatexSection(
                title=title.strip(),
                kind=kind,
                depth={
                    "part": 0, "chapter": 1, "section": 2,
                    "subsection": 3, "subsubsection": 4,
                    "paragraph": 5, "subparagraph": 6,
                }.get(kind, 0),
                location=LatexLocation(path, line + 1, 0),
            ))
        for occurrence in extract_label_reference_occurrences(text):
            location = LatexLocation(
                path, occurrence["line"] + 1, occurrence["column"],
                occurrence["column"] + len(occurrence["key"]),
            )
            item = LatexReference(
                occurrence["key"], location, occurrence["kind"],
                _command_name(text, occurrence["command_start"]),
            )
            (definitions if item.kind == "label" else references).append(item)

        for occurrence in extract_latex_citation_occurrences(text):
            if occurrence["key"] == "*":
                # ``\nocite{*}`` cita l'intera bibliografia: nessuna voce
                # può essere considerata "non citata".
                nocite_all = True
                continue
            location = LatexLocation(
                path, occurrence["line"] + 1, occurrence["column"],
                occurrence["column"] + len(occurrence["key"]),
            )
            citations.append(LatexReference(
                occurrence["key"], location, "citation",
                _command_name(text, occurrence["command_start"]),
            ))
        file_includes, file_assets = _parse_include_entries(path, text)
        includes.extend(file_includes)
        assets.extend(file_assets)
        bibliography_files.update(
            entry.resolved for entry in file_includes
            if entry.kind in _BIB_COMMANDS and entry.resolved is not None
        )

    definitions_by_key: dict[str, list[LatexReference]] = {}
    for item in definitions:
        definitions_by_key.setdefault(item.key, []).append(item)
    defined = set(definitions_by_key)
    referenced = {item.key for item in references}
    duplicates = [item for values in definitions_by_key.values() for item in values[1:]]
    unused = [values[0] for key, values in definitions_by_key.items() if key not in referenced]
    undefined = [item for item in references if item.key not in defined]

    bibliography_keys = set().union(*(_bib_keys(path) for path in bibliography_files)) if bibliography_files else set()
    # ``\\bibitem`` is valid in a source file and supplies data without a .bib.
    for _path, text in sources:
        bibliography_keys.update(_BIBITEM_RE.findall(strip_latex_comments(text)))
    undefined_citations = [item for item in citations if bibliography_keys and item.key not in bibliography_keys]
    cited_keys = {item.key for item in citations}
    unused_citations = (
        tuple(sorted(bibliography_keys - cited_keys))
        if bibliography_keys and not nocite_all else ()
    )

    return LatexReferencesAnalysis(
        root, tuple(path for path, _ in sources), tuple(definitions), tuple(references),
        tuple(citations), tuple(undefined), tuple(undefined_citations),
        tuple(duplicates), tuple(unused), tuple(includes), tuple(assets),
        tuple(item for item in includes if item.missing),
        tuple(item for item in assets if item.missing),
        tuple(sorted(bibliography_files)), tuple(sorted(bibliography_keys)),
        unused_citations, tuple(sections),
    )


# Short aliases are useful to non-UI callers and keep the public entry point
# independent from the implementation's historical project terminology.
scan_latex_project = analyze_latex_project
analyze_project = analyze_latex_project


__all__ = [
    "LatexInclude", "LatexLocation", "LatexReference", "LatexSection",
    "LatexReferencesAnalysis",
    "analyze_latex_project", "analyze_project", "scan_latex_project",
    "graphicspath_dirs",
]
