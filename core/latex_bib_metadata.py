"""BibTeX metadata for hover/completion, with a per-file cache.

Only ``.bib`` resources referenced by the project are parsed.  The expensive
part (parsing each ``.bib``) is cached by path, mtime and size, so repeated
hovers do not re-scan the bibliography.
"""

from __future__ import annotations

from pathlib import Path

from core.bibtex_parser import parse_bibtex_entries
from core.latex_project import (
    collect_included_files,
    read_cached_text,
    read_cached_text_stripped,
    resolve_project_root,
)
from core.latex_tokenizer import scan_bibliography_references

_CACHE_MAX = 32
_CACHE: dict[tuple[str, int, int], dict[str, dict[str, str]]] = {}


def _parse_bib_cached(path: Path) -> dict[str, dict[str, str]]:
    try:
        stat = path.stat()
        key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    try:
        data = parse_bibtex_entries(read_cached_text(path))
    except OSError:
        return {}
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = data
    return data


def _candidate_bib_paths(base: Path, reference: str) -> list[Path]:
    candidate = base / reference
    paths = [candidate]
    if candidate.suffix.lower() != ".bib":
        paths.append(candidate.with_suffix(candidate.suffix + ".bib"))
        paths.append(candidate.with_suffix(".bib"))
    return paths


def collect_bib_files(tex_path: str | Path | None) -> list[Path]:
    """Return the existing ``.bib`` files referenced by a project."""
    if not tex_path:
        return []
    path = Path(tex_path)
    try:
        root = resolve_project_root(path)
    except (OSError, RuntimeError, ValueError):
        root = path
    files: list[Path] = []
    seen: set[Path] = set()
    try:
        sources = collect_included_files(root)
    except (OSError, RuntimeError, ValueError):
        sources = [root]
    for source in sources:
        try:
            code = read_cached_text_stripped(source)
        except (OSError, UnicodeError):
            continue
        for reference in scan_bibliography_references(code):
            for candidate in _candidate_bib_paths(source.parent, reference):
                if not candidate.is_file():
                    continue
                try:
                    resolved = candidate.resolve()
                except OSError:
                    resolved = candidate
                if resolved not in seen:
                    seen.add(resolved)
                    files.append(resolved)
                break
    return files


def bibtex_metadata_for(tex_path: str | Path | None) -> dict[str, dict[str, str]]:
    """Return ``{key: {author, year, title, ...}}`` for a project."""
    metadata: dict[str, dict[str, str]] = {}
    for bib_path in collect_bib_files(tex_path):
        metadata.update(_parse_bib_cached(bib_path))
    return metadata


__all__ = ["bibtex_metadata_for", "collect_bib_files"]
