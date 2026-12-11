"""Small, durable helpers for application-owned persisted state."""

from __future__ import annotations

import codecs
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4


def _fsync_directory(path: Path) -> None:
    """Persist a replacement's directory entry where the platform supports it."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_destination(path: Path) -> Path:
    """Follow a symlink so the link itself is preserved.

    ``os.replace`` replaces the directory entry: writing through a symlink
    would turn it into a regular file and leave the real target untouched.
    """
    try:
        if path.is_symlink():
            return path.resolve()
    except OSError:
        pass
    return path


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Write *data* via a synced sibling temporary file and replace it atomically."""
    path = _write_destination(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temporary = Path(temporary_name)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        elif path.exists():
            os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
        os.replace(temporary, path)
        temporary = None
        _fsync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _atomic_temp_path(path: Path) -> tuple[int, Path]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    return fd, Path(temporary_name)


def _replace_temporary(path: Path, temporary: Path, *, mode: int | None = None) -> None:
    if mode is not None:
        os.chmod(temporary, mode)
    elif path.exists():
        os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
    os.replace(temporary, path)
    _fsync_directory(path.parent)


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8",
                      errors: str | None = None, prefix: bytes = b"",
                      return_size: bool = False) -> int | None:
    """Atomically write text without materializing an encoded byte copy.

    The old implementation called ``text.encode()`` first.  For a large open
    document that temporarily kept both the Python string and a second full
    bytes object alive.  Incremental encoding preserves the same atomicity while
    keeping peak memory close to the size of the text itself.
    """
    path = _write_destination(path)
    # Crea l'encoder PRIMA del file temporaneo: con un nome codec invalido
    # LookupError arrivava dopo il mkstemp e il fd non veniva mai chiuso.
    encode_errors = errors or "strict"
    encoder = codecs.getincrementalencoder(encoding)(errors=encode_errors)
    temporary: Path | None = None
    fd, temporary = _atomic_temp_path(path)
    try:
        written = len(prefix)
        with os.fdopen(fd, "wb") as output:
            if prefix:
                output.write(prefix)
            chunk_chars = 1024 * 1024
            for start in range(0, len(text), chunk_chars):
                encoded = encoder.encode(text[start:start + chunk_chars], final=False)
                output.write(encoded)
                written += len(encoded)
            encoded = encoder.encode("", final=True)
            output.write(encoded)
            written += len(encoded)
            output.flush()
            os.fsync(output.fileno())
        _replace_temporary(path, temporary)
        temporary = None
        return written if return_size else None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_copy_file(source: Path, destination: Path) -> None:
    """Copy a file atomically using bounded memory."""
    destination = _write_destination(destination)
    temporary: Path | None = None
    fd, temporary = _atomic_temp_path(destination)
    try:
        with source.open("rb") as input_file, os.fdopen(fd, "wb") as output:
            shutil.copyfileobj(input_file, output, length=1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        _replace_temporary(destination, temporary)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_write_json(path: Path, data: Any, *, indent: int = 2) -> None:
    """Serialize JSON and atomically replace its destination."""
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=indent) + "\n")


def archive_invalid_file(path: Path) -> Path | None:
    """Move an unreadable or invalid persisted file aside before it is replaced."""
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
    archived = path.with_name(f"{path.name}.invalid-{stamp}-{uuid4().hex[:8]}")
    try:
        os.replace(path, archived)
        _fsync_directory(path.parent)
        return archived
    except OSError:
        # A copy still preserves the diagnostic data if the original cannot be renamed.
        try:
            shutil.copy2(path, archived)
            return archived
        except OSError:
            return None


def load_json(path: Path, *, validate: Callable[[Any], bool] | None = None,
              default: Any = None) -> Any:
    """Load valid JSON, archiving malformed or schema-invalid prior state.

    Filesystem failures are left in place because they are not evidence that the
    file content is bad. Invalid content is never silently overwritten later.
    """
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        archive_invalid_file(path)
        return default
    except OSError:
        return default
    if validate is not None and not validate(data):
        archive_invalid_file(path)
        return default
    return data
