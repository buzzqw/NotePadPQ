"""
editor/lsp_client.py — Client LSP opzionale
NotePadPQ

Integrazione con Language Server Protocol via subprocess.
Supporta: pylsp (Python), clangd (C/C++), rust-analyzer (Rust),
          typescript-language-server (JS/TS), texlab (LaTeX).

Attivato solo se il server è installato e LSP è abilitato nelle preferenze.
Non blocca mai l'UI — tutte le comunicazioni sono asincrone via QThread.
"""

from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, pyqtSignal

from core.qt_thread import SafeQThread

if TYPE_CHECKING:
    pass

# Worker LSP che non rispondono alla terminazione: restano referenziati finché
# il QThread non finisce, evitando di distruggerlo mentre è ancora in esecuzione.
_ORPHANED_WORKERS: set = set()

# ─── Server predefiniti per linguaggio ───────────────────────────────────────

LSP_SERVERS: dict[str, dict] = {
    "python":     {"cmd": ["pylsp"],              "available": None},
    "c/c++":      {"cmd": ["clangd"],             "available": None},
    "rust":       {"cmd": ["rust-analyzer"],      "available": None},
    "javascript": {"cmd": ["typescript-language-server", "--stdio"], "available": None},
    "typescript": {"cmd": ["typescript-language-server", "--stdio"], "available": None},
    "latex":      {"cmd": ["texlab"],             "available": None},
    "go":         {"cmd": ["gopls"],              "available": None},
}

LANG_ID_MAP: dict[str, str] = {
    "python":     "python",
    "c/c++":      "cpp",
    "rust":       "rust",
    "javascript": "javascript",
    "typescript": "typescript",
    "latex":      "latex",
    "go":         "go",
}


def _path_to_uri(path: str | Path) -> str:
    """Return an absolute, percent-encoded file URI for an LSP path."""
    return Path(path).expanduser().resolve().as_uri()


def is_server_available(language: str) -> bool:
    import shutil
    entry = LSP_SERVERS.get(language.lower())
    if not entry:
        return False
    if entry["available"] is None:
        cmd = entry["cmd"][0]
        entry["available"] = shutil.which(cmd) is not None
    return entry["available"]


def get_available_servers() -> dict[str, bool]:
    return {lang: is_server_available(lang) for lang in LSP_SERVERS}


def lang_to_id(language: str) -> str:
    return LANG_ID_MAP.get(language.lower(), language.lower())


def _completion_documentation(value) -> str:
    """Converte Documentation/MarkupContent LSP in testo semplice."""
    if isinstance(value, dict):
        return str(value.get("value", ""))
    if isinstance(value, list):
        return "\n".join(
            _completion_documentation(part) if isinstance(part, (dict, list))
            else str(part)
            for part in value
        )
    return str(value or "")


def normalize_completion_item(item: dict) -> dict | None:
    """Normalizza un CompletionItem LSP per il popup dell'editor."""
    if not isinstance(item, dict):
        return None
    label = str(item.get("label", "")).strip()
    if not label:
        return None

    raw_edit = item.get("textEdit")
    text_edit = dict(raw_edit) if isinstance(raw_edit, dict) else None
    edit_text = text_edit.get("newText") if text_edit else None
    insert_text = item.get("insertText")
    if not isinstance(insert_text, str) or not insert_text:
        insert_text = edit_text if isinstance(edit_text, str) and edit_text else label

    return {
        "label": label,
        "detail": str(item.get("detail") or ""),
        "documentation": _completion_documentation(item.get("documentation")),
        "insertText": insert_text,
        "textEdit": text_edit,
        "kind": item.get("kind", 0),
    }


def normalize_completion_items(items) -> list[dict]:
    """Normalizza una risposta CompletionList o una lista di CompletionItem."""
    if isinstance(items, dict):
        items = items.get("items", [])
    if not isinstance(items, list):
        return []
    normalized = []
    for item in items[:50]:
        item = normalize_completion_item(item)
        if item is not None:
            normalized.append(item)
    return normalized


# ─── Protocollo LSP (JSON-RPC su stdio) ──────────────────────────────────────

class LSPProtocol:

    def __init__(self):
        self._id = 0

    def next_id(self) -> int:
        self._id += 1
        return self._id

    def encode(self, msg: dict) -> bytes:
        body = json.dumps(msg, ensure_ascii=False)
        header = f"Content-Length: {len(body.encode())}\r\n\r\n"
        return (header + body).encode("utf-8")

    def request(self, method: str, params: dict,
                req_id: int | None = None) -> dict:
        msg: dict = {"jsonrpc": "2.0", "method": method, "params": params}
        if req_id is not None:
            msg["id"] = req_id
        return msg

    def notification(self, method: str, params: dict) -> dict:
        return {"jsonrpc": "2.0", "method": method, "params": params}


# ─── LSPWorker — thread di comunicazione ─────────────────────────────────────

class LSPWorker(SafeQThread):
    """Thread che legge stdout del server LSP con parser corretto (Content-Length)."""

    response_received = pyqtSignal(dict)
    server_error      = pyqtSignal(str)

    def __init__(self, cmd: list[str], workspace: str):
        super().__init__()
        self._cmd       = cmd
        self._workspace = workspace
        self._proc: subprocess.Popen | None = None
        self._proto     = LSPProtocol()
        self._running   = False
        self._send_lock = threading.RLock()
        self._startup_lock = threading.Lock()
        self._stop_requested = threading.Event()
        self._shutdown_id: int | None = None
        self._exit_msg: dict | None = None

    def run(self) -> None:
        error_reported = False
        try:
            with self._startup_lock:
                if self._stop_requested.is_set():
                    return
                self._proc = subprocess.Popen(
                    self._cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                if self._stop_requested.is_set():
                    self._terminate_process(self._proc)
                    return
                self._running = True

            self._send(self._proto.request("initialize", {
                "processId": None,
                "rootUri": _path_to_uri(self._workspace),
                "capabilities": {
                    "textDocument": {
                        "completion": {
                            "completionItem": {
                                "snippetSupport": False,
                                "documentationFormat": ["plaintext"],
                            }
                        },
                        "hover":            {"contentFormat": ["plaintext"]},
                        "definition":       {},
                        "references":       {"includeDeclaration": True},
                        "formatting":       {},
                        "rename":           {},
                        "signatureHelp":    {
                            "signatureInformation": {
                                "documentationFormat": ["plaintext"]
                            }
                        },
                        "publishDiagnostics": {},
                    }
                },
                "initializationOptions": {},
            }, req_id=self._proto.next_id()))

            stdout = self._proc.stdout
            while not self._stop_requested.is_set() and self._proc.poll() is None:
                # Read header byte-by-byte until \r\n\r\n
                header_bytes = b""
                while True:
                    ch = stdout.read(1)
                    if not ch:
                        return
                    header_bytes += ch
                    if header_bytes.endswith(b"\r\n\r\n"):
                        break

                # Parse Content-Length
                length = 0
                for raw_line in header_bytes.split(b"\r\n"):
                    if raw_line.lower().startswith(b"content-length:"):
                        try:
                            length = int(raw_line.split(b":", 1)[1].strip())
                        except ValueError:
                            pass
                        break

                if length == 0:
                    continue

                # Read exactly `length` bytes for the body
                body = b""
                while len(body) < length:
                    chunk = stdout.read(length - len(body))
                    if not chunk:
                        return
                    body += chunk

                try:
                    msg = json.loads(body)
                    self.response_received.emit(msg)
                    if msg.get("id") == self._shutdown_id and self._exit_msg:
                        self._send(self._exit_msg)
                        self._shutdown_id = None
                        self._exit_msg = None
                except Exception:
                    pass

        except Exception as e:
            error_reported = True
            self.server_error.emit(str(e))
        finally:
            self._running = False
            if not self._stop_requested.is_set() and not error_reported:
                self.server_error.emit("LSP server exited unexpectedly")

    def send(self, msg: dict) -> None:
        with self._send_lock:
            self._send(msg)

    def _send(self, msg: dict) -> None:
        # Lock qui, unica porta di scrittura: anche il thread reader (che
        # invia "exit" dopo la risposta a shutdown) deve passare di qui,
        # altrimenti due write concorrenti sullo stesso BufferedWriter
        # possono interleave i chunk e corrompere il framing JSON-RPC.
        with self._send_lock:
            if self._proc and self._proc.stdin:
                try:
                    self._proc.stdin.write(self._proto.encode(msg))
                    self._proc.stdin.flush()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop_requested.set()
        with self._startup_lock:
            self._running = False
            proc = self._proc
        self._terminate_process(proc)

    def kill_process(self) -> None:
        """Forza la chiusura dopo un terminate che non si è concluso."""
        self._stop_requested.set()
        with self._startup_lock:
            self._running = False
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    @staticmethod
    def _terminate_process(proc: subprocess.Popen | None) -> None:
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def shutdown(self, shutdown_msg: dict, exit_msg: dict) -> None:
        """Invia shutdown; il reader invierà exit dopo la relativa risposta."""
        with self._send_lock:
            self._shutdown_id = shutdown_msg.get("id")
            self._exit_msg = exit_msg
            self._send(shutdown_msg)


# ─── LSPClient — interfaccia pubblica ────────────────────────────────────────

class LSPClient(QObject):
    """Client LSP per un linguaggio. Un'istanza per linguaggio+workspace."""

    completions_ready = pyqtSignal(list)
    completion_response = pyqtSignal(int, str, list)  # request id, uri, items
    diagnostics_ready = pyqtSignal(str, list)   # uri, lista diagnostics
    hover_ready       = pyqtSignal(str)
    definition_ready  = pyqtSignal(str, int, int)  # uri, line, col (0-based)
    references_ready  = pyqtSignal(list)            # [{uri, line, col}]
    formatting_ready  = pyqtSignal(list)            # list of TextEdit dicts
    rename_ready      = pyqtSignal(dict)            # WorkspaceEdit
    signature_ready   = pyqtSignal(str)             # label testo

    _instances: dict[str, LSPClient] = {}
    _instances_lock = threading.Lock()

    def __init__(self, language: str, workspace: str):
        super().__init__()
        self._language    = language
        self._workspace   = workspace
        self._worker: LSPWorker | None = None
        self._proto       = LSPProtocol()
        self._pending: dict[int, str] = {}
        self._completion_uris: dict[int, str] = {}
        self._initialized = False
        # uri -> [numero tab, contenuto iniziale, language id]. Conservare le
        # aperture prima di initialize evita di perdere didOpen sui server lenti.
        self._open_files: dict[str, list] = {}
        self._document_versions: dict[str, int] = {}
        self._incremental_sync = False
        self._stopped = False

    @classmethod
    def get(cls, language: str, workspace: str = "") -> LSPClient | None:
        if not is_server_available(language):
            return None
        key = f"{language}:{workspace}"
        with cls._instances_lock:
            if key not in cls._instances:
                client = cls(language, workspace or str(Path.home()))
                client._start()
                cls._instances[key] = client
            return cls._instances[key]

    @classmethod
    def shutdown_all(cls) -> None:
        """Rimuove e arresta tutti i client; sicuro anche se chiamato più volte."""
        with cls._instances_lock:
            clients = list(cls._instances.values())
            cls._instances.clear()
        for client in clients:
            client.stop()

    def _release_if_unused(self) -> None:
        if self._open_files:
            return
        cls = type(self)
        with cls._instances_lock:
            for key, client in list(cls._instances.items()):
                if client is self:
                    cls._instances.pop(key, None)
        self.stop()

    def _start(self) -> None:
        cmd = LSP_SERVERS[self._language]["cmd"]
        self._worker = LSPWorker(cmd, self._workspace)
        self._worker.response_received.connect(self._handle_response)
        self._worker.server_error.connect(self._handle_server_error)
        self._worker.start()

    def _handle_server_error(self, error: str) -> None:
        print(f"[LSP:{self._language}] {error}")
        self._initialized = False
        self._stopped = True
        with type(self)._instances_lock:
            for key, client in list(type(self)._instances.items()):
                if client is self:
                    type(self)._instances.pop(key, None)
        self._worker = None
        # Lascia che il popup abbandoni una richiesta rimasta senza risposta.
        for req_id, req_type in list(self._pending.items()):
            if req_type != "completion":
                continue
            self._pending.pop(req_id, None)
            uri = self._completion_uris.pop(req_id, "")
            self.completions_ready.emit([])
            self.completion_response.emit(req_id, uri, [])
        self._pending.clear()

    _MAX_PENDING = 256

    def _track_pending(self, req_id, kind: str) -> None:
        """Registra una richiesta in attesa con tetto massimo.

        Un server che droppa le risposte lascerebbe altrimenti crescere
        _pending (e _completion_uris) a ogni hover/completion, per sempre.
        Le voci più vecchie vengono scartate (le loro risposte, se mai
        arrivassero, sono già stantie per i consumatori)."""
        self._pending[req_id] = kind
        while len(self._pending) > self._MAX_PENDING:
            oldest = next(iter(self._pending))
            del self._pending[oldest]
            self._completion_uris.pop(oldest, None)

    def _handle_response(self, msg: dict) -> None:
        if self._stopped:
            return
        method = msg.get("method", "")
        msg_id = msg.get("id")

        if method == "textDocument/publishDiagnostics":
            params = msg.get("params", {})
            self.diagnostics_ready.emit(params.get("uri", ""), params.get("diagnostics", []))
            return

        if msg_id is not None and msg_id in self._pending:
            req_type = self._pending.pop(msg_id)
            result   = msg.get("result")

            if req_type == "completion":
                items = normalize_completion_items(result)
                uri = self._completion_uris.pop(msg_id, "")
                self.completions_ready.emit(items)
                self.completion_response.emit(msg_id, uri, items)

            elif req_type == "hover":
                contents = (result or {}).get("contents", "") if result else ""
                if isinstance(contents, dict):
                    contents = contents.get("value", "")
                elif isinstance(contents, list):
                    contents = "\n".join(
                        c.get("value", c) if isinstance(c, dict) else str(c)
                        for c in contents
                    )
                self.hover_ready.emit(str(contents))

            elif req_type == "definition":
                locs = result if isinstance(result, list) else ([result] if result else [])
                if locs:
                    first = locs[0]
                    uri   = first.get("uri", "")
                    start = first.get("range", {}).get("start", {})
                    self.definition_ready.emit(uri, start.get("line", 0), start.get("character", 0))

            elif req_type == "references":
                refs = []
                for r in (result or []):
                    start = r.get("range", {}).get("start", {})
                    refs.append({"uri": r.get("uri", ""), "line": start.get("line", 0), "col": start.get("character", 0)})
                self.references_ready.emit(refs)

            elif req_type == "formatting":
                self.formatting_ready.emit(result or [])

            elif req_type == "rename":
                self.rename_ready.emit(result or {})

            elif req_type == "signature":
                sigs  = (result or {}).get("signatures", [])
                label = sigs[0].get("label", "") if sigs else ""
                self.signature_ready.emit(label)

            elif req_type == "shutdown":
                return

        elif msg_id == 1:
            capabilities = (msg.get("result") or {}).get("capabilities", {})
            sync = capabilities.get("textDocumentSync", 0)
            if isinstance(sync, dict):
                sync = sync.get("change", 0)
            self._incremental_sync = sync == 2  # TextDocumentSyncKind.Incremental
            self._initialized = True
            if self._worker:
                self._worker.send(self._proto.notification("initialized", {}))
                for uri, (_count, content, language_id) in self._open_files.items():
                    self._send_did_open(uri, content, language_id)

    # ── API pubblica ──────────────────────────────────────────────────────────

    def open_file(self, path: Path, content: str, language_id: str) -> None:
        if self._stopped:
            return
        uri = _path_to_uri(path)
        self._document_versions.setdefault(uri, 1)
        if uri in self._open_files:
            self._open_files[uri][0] += 1
            return
        self._open_files[uri] = [1, content, language_id]
        if self._initialized and self._worker:
            self._send_did_open(uri, content, language_id)

    def _send_did_open(self, uri: str, content: str, language_id: str) -> None:
        if not self._worker:
            return
        self._worker.send(self._proto.notification("textDocument/didOpen", {
            "textDocument": {"uri": uri, "languageId": language_id, "version": 1, "text": content}
        }))

    def update_file(self, path: Path, content: str, version: int) -> None:
        uri = _path_to_uri(path)
        opened = self._open_files.get(uri)
        if not self._initialized or not self._worker:
            if opened is not None:
                # Conserva l'ultimo snapshot anche se il server non ha ancora
                # completato initialize: sarà usato dal didOpen differito.
                opened[1] = content
            return
        previous = opened[1] if opened is not None else None
        if previous == content:
            return
        changes = [{"text": content}]
        if self._incremental_sync and isinstance(previous, str):
            changes = [self._incremental_change(previous, content)]
        if opened is not None:
            opened[1] = content
        self._worker.send(self._proto.notification("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": version},
            "contentChanges": changes,
        }))

    @staticmethod
    def _incremental_change(previous: str, content: str) -> dict:
        """Restituisce il singolo intervallo LSP che trasforma previous in content."""
        start = 0
        common_end = min(len(previous), len(content))
        while start < common_end and previous[start] == content[start]:
            start += 1
        old_end, new_end = len(previous), len(content)
        while old_end > start and new_end > start and previous[old_end - 1] == content[new_end - 1]:
            old_end -= 1
            new_end -= 1
        return {
            "range": {
                "start": LSPClient._offset_to_position(previous, start),
                "end": LSPClient._offset_to_position(previous, old_end),
            },
            "text": content[start:new_end],
        }

    @staticmethod
    def _offset_to_position(text: str, offset: int) -> dict[str, int]:
        # ``text[:offset]`` + ``rsplit`` copied up to the whole document at
        # every didChange (twice per keystroke).  Count and locate in place.
        offset = max(0, min(offset, len(text)))
        line_start = text.rfind("\n", 0, offset) + 1
        line = text.count("\n", 0, offset)
        column = text[line_start:offset]
        return {"line": line, "character": len(column.encode("utf-16-le")) // 2}

    @property
    def uses_incremental_sync(self) -> bool:
        return self._incremental_sync

    def _lsp_position(self, path: Path, line: int, col: int) -> dict[str, int]:
        """Convert QScintilla's Python-character column to LSP UTF-16 units."""
        uri = _path_to_uri(path)
        opened = self._open_files.get(uri)
        content = opened[1] if opened is not None else None
        character = max(0, col)
        if isinstance(content, str) and line >= 0:
            # ``content.split("\n")`` allocated a list of every line of the
            # document just to read one prefix.  Walk only to the target line.
            line_start = 0
            found = True
            for _ in range(line):
                newline = content.find("\n", line_start)
                if newline < 0:
                    found = False
                    break
                line_start = newline + 1
            if found:
                line_end = content.find("\n", line_start)
                if line_end < 0:
                    line_end = len(content)
                prefix = content[line_start:min(line_start + character, line_end)]
                character = len(prefix.encode("utf-16-le")) // 2
        return {"line": line, "character": character}

    def close_file(self, path: Path) -> None:
        uri = _path_to_uri(path)
        opened = self._open_files.get(uri)
        if opened is None:
            return
        opened[0] -= 1
        if opened[0] > 0:
            return
        self._open_files.pop(uri, None)
        self._document_versions.pop(uri, None)
        if self._initialized and self._worker:
            self._worker.send(self._proto.notification(
                "textDocument/didClose", {"textDocument": {"uri": uri}}
            ))
        self._release_if_unused()

    def next_document_version(self, path: Path) -> int:
        """Genera una versione monotona condivisa tra i tab dello stesso file."""
        uri = _path_to_uri(path)
        version = self._document_versions.get(uri, 1) + 1
        self._document_versions[uri] = version
        return version

    def request_completions(self, path: Path, line: int, col: int) -> int | None:
        if not self._initialized or not self._worker:
            return None
        req_id = self._proto.next_id()
        self._track_pending(req_id, "completion")
        uri = _path_to_uri(path)
        self._completion_uris[req_id] = uri
        self._worker.send(self._proto.request("textDocument/completion", {
            "textDocument": {"uri": uri},
            "position":     self._lsp_position(path, line, col),
        }, req_id=req_id))
        return req_id

    def request_hover(self, path: Path, line: int, col: int) -> None:
        if not self._initialized or not self._worker:
            return
        req_id = self._proto.next_id()
        self._track_pending(req_id, "hover")
        self._worker.send(self._proto.request("textDocument/hover", {
            "textDocument": {"uri": _path_to_uri(path)},
            "position":     self._lsp_position(path, line, col),
        }, req_id=req_id))

    def request_definition(self, path: Path, line: int, col: int) -> None:
        if not self._initialized or not self._worker:
            return
        req_id = self._proto.next_id()
        self._track_pending(req_id, "definition")
        self._worker.send(self._proto.request("textDocument/definition", {
            "textDocument": {"uri": _path_to_uri(path)},
            "position":     self._lsp_position(path, line, col),
        }, req_id=req_id))

    def request_references(self, path: Path, line: int, col: int) -> None:
        if not self._initialized or not self._worker:
            return
        req_id = self._proto.next_id()
        self._track_pending(req_id, "references")
        self._worker.send(self._proto.request("textDocument/references", {
            "textDocument": {"uri": _path_to_uri(path)},
            "position":     self._lsp_position(path, line, col),
            "context":      {"includeDeclaration": True},
        }, req_id=req_id))

    def request_formatting(self, path: Path, tab_size: int = 4, insert_spaces: bool = True) -> None:
        if not self._initialized or not self._worker:
            return
        req_id = self._proto.next_id()
        self._track_pending(req_id, "formatting")
        self._worker.send(self._proto.request("textDocument/formatting", {
            "textDocument": {"uri": _path_to_uri(path)},
            "options":      {"tabSize": tab_size, "insertSpaces": insert_spaces},
        }, req_id=req_id))

    def request_rename(self, path: Path, line: int, col: int, new_name: str) -> None:
        if not self._initialized or not self._worker:
            return
        req_id = self._proto.next_id()
        self._track_pending(req_id, "rename")
        self._worker.send(self._proto.request("textDocument/rename", {
            "textDocument": {"uri": _path_to_uri(path)},
            "position":     self._lsp_position(path, line, col),
            "newName":      new_name,
        }, req_id=req_id))

    def request_signature(self, path: Path, line: int, col: int) -> None:
        if not self._initialized or not self._worker:
            return
        req_id = self._proto.next_id()
        self._track_pending(req_id, "signature")
        self._worker.send(self._proto.request("textDocument/signatureHelp", {
            "textDocument": {"uri": _path_to_uri(path)},
            "position":     self._lsp_position(path, line, col),
        }, req_id=req_id))

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        worker = self._worker
        was_initialized = self._initialized
        self._worker = None
        self._initialized = False
        self._open_files.clear()
        self._pending.clear()
        self._completion_uris.clear()
        if worker:
            if was_initialized and worker.isRunning():
                req_id = self._proto.next_id()
                worker.shutdown(
                    self._proto.request("shutdown", {}, req_id=req_id),
                    self._proto.notification("exit", {}),
                )
                worker.wait(1000)
            worker.stop()
            if not worker.wait(2000):
                worker.kill_process()
                if not worker.wait(1000):
                    # Non bloccare la chiusura dell'app su un server che ignora
                    # SIGTERM/SIGKILL: il worker resta vivo fino a finished.
                    _ORPHANED_WORKERS.add(worker)
                    worker.finished.connect(
                        lambda w=worker: _ORPHANED_WORKERS.discard(w)
                    )
