"""Parsing of LaTeX build artifacts: ``.fls`` and ``.aux``.

These files are the only reliable record of what TeX actually read and
produced.  They reveal files included through custom macros, local classes,
generated images and the real bibliography, which a static scanner cannot
see.  The parsers here are pure and UI-free so they can run in a thread.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from core.latex_checks import read_group

_FLS_INPUT = "INPUT "
_FLS_OUTPUT = "OUTPUT "
_NEWLABEL_RE = re.compile(r"\\newlabel\{")
_AUX_INPUT_RE = re.compile(r"\\@input\{([^{}]+)\}")

@dataclass(frozen=True, slots=True)
class FlsArtifacts:
    """Files read (``INPUT``) and written (``OUTPUT``) by a TeX run."""

    inputs: tuple[Path, ...] = ()
    outputs: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class AuxLabel:
    """A ``\\newlabel`` entry from a compiled ``.aux`` file."""

    key: str
    number: str = ""
    page: str = ""
    title: str = ""


@dataclass(frozen=True, slots=True)
class _AuxFileData:
    labels: dict[str, AuxLabel]
    inputs: tuple[str, ...]


_AUX_CACHE_MAX = 32
_AUX_CACHE: dict[tuple[str, int, int], _AuxFileData] = {}


def _read_text(path: Path) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace")


def parse_fls(path: str | Path,
              base_dir: str | Path | None = None) -> FlsArtifacts:
    """Parse a ``.fls`` recorder file.

    Paths are returned in the order they appear.  Relative entries are
    resolved against ``base_dir`` when provided (the build working directory),
    otherwise they are left as written.  Duplicates are removed.
    """
    path = Path(path)
    base = Path(base_dir) if base_dir is not None else None
    inputs: list[Path] = []
    outputs: list[Path] = []
    seen_inputs: set[str] = set()
    seen_outputs: set[str] = set()
    try:
        lines = _read_text(path).splitlines()
    except OSError:
        return FlsArtifacts()

    for raw in lines:
        line = raw.rstrip("\r")
        if line.startswith(_FLS_INPUT):
            value = line[len(_FLS_INPUT):].strip()
            target, seen = inputs, seen_inputs
        elif line.startswith(_FLS_OUTPUT):
            value = line[len(_FLS_OUTPUT):].strip()
            target, seen = outputs, seen_outputs
        else:
            continue
        if not value:
            continue
        candidate = Path(value)
        if base is not None and not candidate.is_absolute():
            candidate = base / candidate
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        target.append(candidate)
    return FlsArtifacts(tuple(inputs), tuple(outputs))


def _split_groups(value: str) -> list[str]:
    """Split ``{a}{b}{c}`` into ``["a", "b", "c"]``."""
    groups: list[str] = []
    index = 0
    while index < len(value):
        if value[index] == "{":
            group = read_group(value, index)
            if group is None:
                break
            groups.append(group[0])
            index = group[1]
        else:
            index += 1
    return groups


def _parse_aux_text(text: str) -> dict[str, AuxLabel]:
    labels: dict[str, AuxLabel] = {}
    for match in _NEWLABEL_RE.finditer(text):
        key_group = read_group(text, match.end() - 1)
        if key_group is None:
            continue
        key, after_key = key_group
        value_group = read_group(text, after_key)
        if value_group is None:
            continue
        fields = _split_groups(value_group[0])
        labels[key] = AuxLabel(
            key=key,
            number=fields[0] if len(fields) > 0 else "",
            page=fields[1] if len(fields) > 1 else "",
            title=fields[2] if len(fields) > 2 else "",
        )
    return labels


def _read_aux_file(path: Path) -> _AuxFileData | None:
    """Parse and cache labels plus ``\\@input`` children for one ``.aux``."""
    try:
        stat = path.stat()
        cache_key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None
    cached = _AUX_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        text = _read_text(path)
    except OSError:
        return None
    data = _AuxFileData(
        labels=_parse_aux_text(text),
        inputs=tuple(
            match.group(1).strip()
            for match in _AUX_INPUT_RE.finditer(text)
            if match.group(1).strip()
        ),
    )
    if len(_AUX_CACHE) >= _AUX_CACHE_MAX:
        _AUX_CACHE.clear()
    _AUX_CACHE[cache_key] = data
    return data


def parse_aux_newlabels(path: str | Path) -> dict[str, AuxLabel]:
    """Parse the ``\\newlabel`` entries of a single ``.aux`` file.

    The result is cached by path, mtime and size.  A copy is returned so
    callers cannot mutate the cache.
    """
    data = _read_aux_file(Path(path))
    return dict(data.labels) if data is not None else {}


def collect_aux_newlabels(root_aux: str | Path,
                          max_depth: int = 5) -> dict[str, AuxLabel]:
    """Collect labels from a root ``.aux`` and its ``\\@input`` children.

    The root file wins over included files when a key is defined twice.
    Missing children are ignored: a partially written build must not make
    the hover fail.
    """
    labels: dict[str, AuxLabel] = {}
    visited: set[str] = set()

    def collect(path: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            canonical = str(path.resolve())
        except OSError:
            canonical = str(path)
        if canonical in visited:
            return
        visited.add(canonical)
        data = _read_aux_file(path)
        if data is None:
            return
        for key, label in data.labels.items():
            labels.setdefault(key, label)
        for reference in data.inputs:
            child = path.parent / reference
            if child.suffix.lower() != ".aux":
                child = child.with_suffix(".aux")
            collect(child, depth + 1)

    collect(Path(root_aux), 0)
    return labels


def find_project_aux(root_file: str | Path,
                     output_dir: str | Path | None = None) -> Path | None:
    """Locate the compiled ``.aux`` for a root file.

    Checks the configured output directory, the source directory and, when
    available, the build profile's output directory.  Returns ``None`` if no
    artifact exists yet.
    """
    root = Path(root_file)
    candidates: list[Path] = []
    if output_dir is not None:
        try:
            from core.latex_project import get_output_directory
            candidates.append(
                get_output_directory(root, output_dir) / f"{root.stem}.aux")
        except Exception:
            pass
    candidates.append(root.with_suffix(".aux"))
    try:
        from core.build_manager import BuildManager
        from core.latex_project import expected_pdf_path
        manager = BuildManager.instance()
        profile_name = manager.get_profile_for_file(root)
        profile: dict = {}
        if profile_name:
            profile = (
                manager.get_project_profiles(root).get(profile_name, {})
                or manager.get_profiles().get(profile_name, {})
            )
        profile_output = (
            profile.get("output_directory") or profile.get("output_dir")
        )
        if profile_output:
            candidates.insert(
                0,
                expected_pdf_path(root, profile_output).with_suffix(".aux"),
            )
    except Exception:
        pass
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


_PROJECT_SOURCE_SUFFIXES = frozenset({
    ".tex", ".ltx", ".latex", ".bib", ".sty", ".cls", ".bst",
    ".def", ".cfg", ".png", ".jpg", ".jpeg", ".pdf", ".eps", ".svg",
})


def find_project_fls(root_file: str | Path,
                     output_dir: str | Path | None = None) -> Path | None:
    """Locate the ``.fls`` recorder file for a root, if it exists."""
    root = Path(root_file)
    candidates: list[Path] = []
    aux = find_project_aux(root, output_dir)
    if aux is not None:
        candidates.append(aux.with_suffix(".fls"))
    if output_dir is not None:
        try:
            from core.latex_project import get_output_directory
            candidates.append(
                get_output_directory(root, output_dir) / f"{root.stem}.fls")
        except Exception:
            pass
    candidates.append(root.with_suffix(".fls"))
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def project_inputs_from_fls(
        root_file: str | Path, fls_path: str | Path,
        suffixes=None) -> list[Path]:
    """Return the project sources actually read by the last TeX run.

    System TeX files (``/usr/share/texlive/...``), generated outputs and
    anything outside the project directory are excluded.  Relative ``INPUT``
    entries are resolved against the project root, which is the build cwd.
    """
    root = Path(root_file)
    project_dir = root.parent
    allowed = (
        frozenset(suffixes) if suffixes is not None
        else _PROJECT_SOURCE_SUFFIXES
    )
    seen: set[Path] = set()
    result: list[Path] = []
    for path in parse_fls(fls_path, base_dir=project_dir).inputs:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved.suffix.lower() not in allowed:
            continue
        try:
            resolved.relative_to(project_dir)
        except ValueError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(resolved)
    return result


__all__ = [
    "AuxLabel",
    "FlsArtifacts",
    "collect_aux_newlabels",
    "find_project_aux",
    "find_project_fls",
    "parse_aux_newlabels",
    "parse_fls",
    "project_inputs_from_fls",
]
