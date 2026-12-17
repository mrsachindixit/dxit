"""Opt-in, read-only local LSP adapter over stdio (lazy-started with idle timeout).

Security: never reads server commands from a repository or from ``.dixit/``. Only a fixed
allow-list of standard language servers is considered, resolved strictly through
``dxit.common.find_program`` (absolute PATH entries only; executables inside the repo or
current directory are refused). Never edits files on disk and never conflicts with IDE state.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from .common import DxError, find_program, split_lines
from .languages import OUTLINERS, language_of, parse_source

DEFAULT_REQUEST_TIMEOUT = 15.0
DEFAULT_IDLE_TIMEOUT = 60.0

# Hardcoded allow-list of read-only stdio language servers per language (binary, args).
LANGUAGE_SERVERS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "python": (
        ("basedpyright-langserver", ("--stdio",)),
        ("pyright-langserver", ("--stdio",)),
        ("pylsp", ()),
    ),
    "typescript": (("typescript-language-server", ("--stdio",)),),
    "javascript": (("typescript-language-server", ("--stdio",)),),
    "go": (("gopls", ()),),
    "rust": (("rust-analyzer", ()),),
    "csharp": (("csharp-ls", ()),),
    "kotlin": (("kotlin-language-server", ()),),
    "java": (("jdtls", ()),),
}

_LANG_ID = {
    "python": "python",
    "typescript": "typescript",
    "javascript": "javascript",
    "go": "go",
    "rust": "rust",
    "csharp": "csharp",
    "kotlin": "kotlin",
    "java": "java",
}


def find_server(language: str, root: Path) -> tuple[str, tuple[str, ...]] | None:
    """Return ``(trusted_executable_path, args)`` for ``language``, or None if none is installed."""
    candidates = LANGUAGE_SERVERS.get(language, ())
    for binary, args in candidates:
        found = find_program(binary, root=root)
        if found:
            return found, args
    return None


def _path_to_uri(path: Path) -> str:
    return path.resolve().as_uri()


def _uri_to_rel(uri: str, root: Path) -> str | None:
    """Convert a local ``file://`` URI to a repository-relative POSIX path, or None if outside ``root``."""
    if not isinstance(uri, str) or not uri.startswith("file://"):
        return None
    parsed = urlparse(uri)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return None
    raw_path = unquote(parsed.path)
    if os.name == "nt" and len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    try:
        p = Path(raw_path).resolve()
        return p.relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _encode_message(payload: dict) -> bytes:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


def _read_message(stream) -> dict | None:
    """Read one JSON-RPC LSP message framed with ``Content-Length`` from ``stream``."""
    content_length: int | None = None
    while True:
        line = stream.readline()
        if not line:
            return None
        stripped = line.strip()
        if not stripped:
            break
        lower = stripped.lower()
        if lower.startswith(b"content-length:"):
            try:
                content_length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                return None
    if content_length is None or content_length <= 0 or content_length > 32 * 1024 * 1024:
        return None
    body = stream.read(content_length)
    if not body or len(body) < content_length:
        return None
    try:
        msg = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


@dataclass(frozen=True)
class LspLocation:
    rel: str
    line: int  # 1-based
    character: int  # 0-based


class LspClient:
    """Minimal read-only LSP JSON-RPC 2.0 client over stdio."""

    def __init__(self, root: Path, language: str, command: list[str], *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT):
        self.root = Path(root).resolve()
        self.language = language
        self.command = list(command)
        self.server_name = Path(command[0]).stem
        self.request_timeout = request_timeout
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, list]] = {}
        self._opened: set[str] = set()
        self._last_used = time.monotonic()
        self._closed = False
        self._reader: threading.Thread | None = None

    def start(self) -> None:
        try:
            self._proc = subprocess.Popen(
                self.command,
                cwd=self.root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as e:
            raise DxError(f"could not start LSP server '{self.server_name}': {e.strerror or e}") from None
        self._reader = threading.Thread(target=self._read_loop, name=f"dx-lsp-{self.server_name}", daemon=True)
        self._reader.start()
        try:
            self.request("initialize", {
                "processId": os.getpid(),
                "rootUri": _path_to_uri(self.root),
                "workspaceFolders": [{"uri": _path_to_uri(self.root), "name": self.root.name}],
                "capabilities": {
                    "textDocument": {
                        "references": {"dynamicRegistration": False},
                        "implementation": {"dynamicRegistration": False},
                    }
                },
            })
            self.notify("initialized", {})
        except BaseException:
            self.close()
            raise

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        while not self._closed:
            msg = _read_message(self._proc.stdout)
            if msg is None:
                break
            req_id = msg.get("id")
            if isinstance(req_id, int) and ("result" in msg or "error" in msg):
                with self._lock:
                    waiter = self._pending.pop(req_id, None)
                if waiter is not None:
                    ev, box = waiter
                    box.append(msg)
                    ev.set()
            elif req_id is not None and "method" in msg:
                # Server-to-client request (e.g. client/registerCapability): answer cleanly with null.
                try:
                    with self._lock:
                        self._send({"jsonrpc": "2.0", "id": req_id, "result": None})
                except Exception:
                    pass
        # Wake any waiting callers if the server exited early.
        with self._lock:
            for ev, box in self._pending.values():
                box.append({"error": {"message": "LSP server closed unexpectedly"}})
                ev.set()
            self._pending.clear()

    def _send(self, payload: dict) -> None:
        if self._proc is None or self._proc.stdin is None or self._proc.poll() is not None:
            raise DxError(f"LSP server '{self.server_name}' is not running")
        data = _encode_message(payload)
        try:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()
        except OSError as e:
            raise DxError(f"LSP server '{self.server_name}' write failed: {e.strerror or e}") from None

    def notify(self, method: str, params: dict) -> None:
        with self._lock:
            self._last_used = time.monotonic()
            self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: dict):
        ev = threading.Event()
        box: list[dict] = []
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = (ev, box)
            self._last_used = time.monotonic()
            self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        if not ev.wait(self.request_timeout):
            with self._lock:
                self._pending.pop(req_id, None)
            raise DxError(f"LSP server '{self.server_name}' timed out on {method}")
        msg = box[0]
        if "error" in msg and msg["error"] is not None:
            err_msg = msg["error"].get("message", "unknown error") if isinstance(msg["error"], dict) else str(msg["error"])
            raise DxError(f"LSP {method} failed ({self.server_name}): {err_msg}")
        return msg.get("result")

    def open_document(self, rel: str) -> str:
        full = (self.root / rel).resolve()
        if not full.is_relative_to(self.root):
            raise DxError(f"path escapes repository root: {rel}")
        uri = _path_to_uri(full)
        if uri not in self._opened:
            try:
                text = full.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                raise DxError(f"cannot read {rel}: {e.strerror or e}") from None
            self.notify("textDocument/didOpen", {
                "textDocument": {
                    "uri": uri,
                    "languageId": _LANG_ID.get(self.language, "plaintext"),
                    "version": 1,
                    "text": text,
                }
            })
            self._opened.add(uri)
        return uri

    def references(self, rel: str, line_0: int, char_0: int) -> list[LspLocation]:
        uri = self.open_document(rel)
        res = self.request("textDocument/references", {
            "textDocument": {"uri": uri},
            "position": {"line": line_0, "character": char_0},
            "context": {"includeDeclaration": False},
        })
        return _parse_locations(res, self.root)

    def implementations(self, rel: str, line_0: int, char_0: int) -> list[LspLocation]:
        uri = self.open_document(rel)
        res = self.request("textDocument/implementation", {
            "textDocument": {"uri": uri},
            "position": {"line": line_0, "character": char_0},
        })
        return _parse_locations(res, self.root)

    def is_alive(self) -> bool:
        return not self._closed and self._proc is not None and self._proc.poll() is None

    def idle_seconds(self) -> float:
        return time.monotonic() - self._last_used

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        if proc.poll() is None:
            try:
                self._send({"jsonrpc": "2.0", "id": 999_999, "method": "shutdown", "params": None})
                self._send({"jsonrpc": "2.0", "method": "exit", "params": None})
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _parse_locations(result, root: Path) -> list[LspLocation]:
    if not result:
        return []
    items = result if isinstance(result, list) else [result]
    out: list[LspLocation] = []
    seen: set[tuple[str, int, int]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri") or item.get("targetUri")
        rng = item.get("range") or item.get("targetSelectionRange") or item.get("targetRange")
        if not isinstance(uri, str) or not isinstance(rng, dict):
            continue
        start = rng.get("start")
        if not isinstance(start, dict):
            continue
        line_0 = start.get("line")
        char_0 = start.get("character", 0)
        if not isinstance(line_0, int) or not isinstance(char_0, int):
            continue
        rel = _uri_to_rel(uri, root)
        if rel is None:
            continue
        key = (rel, line_0 + 1, char_0)
        if key not in seen:
            seen.add(key)
            out.append(LspLocation(rel=rel, line=line_0 + 1, character=char_0))
    out.sort(key=lambda loc: (loc.rel, loc.line, loc.character))
    return out


class LspSessionPool:
    """Lazy-started LSP session cache with automatic idle-timeout shutdown."""

    def __init__(self, idle_timeout: float = DEFAULT_IDLE_TIMEOUT):
        self.idle_timeout = idle_timeout
        self._lock = threading.Lock()
        self._clients: dict[tuple[Path, str], LspClient] = {}

    def reap_idle(self) -> int:
        closed = 0
        with self._lock:
            stale_keys = [
                k for k, c in self._clients.items()
                if not c.is_alive() or c.idle_seconds() >= self.idle_timeout
            ]
            for k in stale_keys:
                client = self._clients.pop(k)
                client.close()
                closed += 1
        return closed

    def acquire(self, root: Path, language: str, *, command: list[str] | None = None) -> LspClient:
        self.reap_idle()
        root_res = Path(root).resolve()
        key = (root_res, language)
        with self._lock:
            existing = self._clients.get(key)
            if existing is not None and existing.is_alive():
                return existing
        if command is None:
            found = find_server(language, root_res)
            if found is None:
                names = ", ".join(b for b, _a in LANGUAGE_SERVERS.get(language, ())) or "none"
                raise DxError(f"no allow-listed local LSP server found on PATH for {language} (install one of: {names})")
            command = [found[0], *found[1]]
        client = LspClient(root_res, language, command)
        client.start()
        with self._lock:
            self._clients[key] = client
        return client

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for c in clients:
            c.close()


_POOL = LspSessionPool()
atexit.register(_POOL.close_all)


# --------------------------------------------------------------------------- high-level symbol queries


def _enclosing_member_name(root: Path, rel: str, line_1: int, cache: dict[str, object]) -> str:
    if rel not in cache:
        if Path(rel).suffix.lower() not in OUTLINERS:
            cache[rel] = None
        else:
            try:
                cache[rel] = parse_source(rel, (root / rel).read_bytes())
            except Exception:
                cache[rel] = None
    outline = cache[rel]
    if outline is None:
        return f"{rel}:{line_1}"
    inside = [m for m in outline.members if m.start_line <= line_1 <= m.end_line]
    if not inside:
        return f"{rel}:<module>"
    innermost = max(inside, key=lambda m: m.depth)
    return f"{rel}::{innermost.name}"


def _symbol_position(root: Path, rel: str, symbol_name: str, *, container: str = "") -> tuple[int, int] | None:
    """Return 0-based ``(line, character)`` of ``symbol_name`` declaration in ``rel``, or None."""
    p = root / rel
    if not p.is_file() or p.suffix.lower() not in OUTLINERS:
        return None
    try:
        data = p.read_bytes()
        outline = parse_source(rel, data)
    except Exception:
        return None
    lines = split_lines(data)
    stack: list[tuple[int, str]] = []
    target_line: int | None = None
    target_end: int | None = None
    for m in outline.members:
        while stack and stack[-1][0] >= m.depth:
            stack.pop()
        owner = ".".join(n for _d, n in stack)
        if m.name == symbol_name and (not container or owner == container or owner.endswith("." + container)):
            target_line = m.start_line
            target_end = m.end_line
            break
        if m.kind in ("class", "interface", "enum", "record", "annotation", "struct", "trait", "object"):
            stack.append((m.depth, m.name))
    if target_line is None:
        return None
    # Scan from start_line across the member header (handles arbitrary decorator/annotation counts).
    ident_re = re.compile(rf"\b{re.escape(symbol_name)}\b")
    scan_limit = min(len(lines), max(target_line + 15, (target_end or target_line)))
    for idx in range(target_line - 1, scan_limit):
        m = ident_re.search(lines[idx])
        if m:
            return idx, m.start()
    return target_line - 1, 0


def query_callers(
    root: Path,
    rel: str,
    symbol_name: str,
    *,
    container: str = "",
    pool: LspSessionPool | None = None,
    command: list[str] | None = None,
) -> tuple[list[dict], str]:
    """Ask a local LSP server for exact references/callers of ``symbol_name`` in ``rel``.

    Returns ``(caller_rows, server_name)``.
    """
    root = Path(root).resolve()
    lang = language_of(rel)
    if lang is None:
        raise DxError(f"unsupported language for LSP query: {rel}")
    pos = _symbol_position(root, rel, symbol_name, container=container)
    if pos is None:
        raise DxError(f"symbol '{symbol_name}' not found in {rel}")
    active_pool = pool or _POOL
    client = active_pool.acquire(root, lang, command=command)
    locs = client.references(rel, pos[0], pos[1])
    outline_cache: dict[str, object] = {}
    grouped: dict[tuple[str, str], list[int]] = {}
    target_label = f"{container}.{symbol_name}" if container else symbol_name
    for loc in locs:
        if loc.rel == rel and loc.line == pos[0] + 1:
            continue  # exclude declaration site itself if server included it
        enclosing = _enclosing_member_name(root, loc.rel, loc.line, outline_cache)
        grouped.setdefault((enclosing, loc.rel), []).append(loc.line)
    rows = [
        {
            "target": target_label,
            "caller": caller,
            "calls": len(lines),
            "relation": "lsp-ref",
            "via": "",
            "source": f"{r}:{min(lines)}",
        }
        for (caller, r), lines in sorted(grouped.items())
    ]
    return rows, client.server_name


def query_implementers(
    root: Path,
    rel: str,
    type_name: str,
    *,
    pool: LspSessionPool | None = None,
    command: list[str] | None = None,
) -> tuple[list[dict], str]:
    """Ask a local LSP server for exact implementations of ``type_name`` in ``rel``.

    Returns ``(implementer_rows, server_name)``.
    """
    root = Path(root).resolve()
    lang = language_of(rel)
    if lang is None:
        raise DxError(f"unsupported language for LSP query: {rel}")
    pos = _symbol_position(root, rel, type_name)
    if pos is None:
        raise DxError(f"type '{type_name}' not found in {rel}")
    active_pool = pool or _POOL
    client = active_pool.acquire(root, lang, command=command)
    locs = client.implementations(rel, pos[0], pos[1])
    outline_cache: dict[str, object] = {}
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for loc in locs:
        if loc.rel == rel and loc.line == pos[0] + 1:
            continue
        impl_name = _enclosing_member_name(root, loc.rel, loc.line, outline_cache)
        key = (type_name, impl_name)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "type": type_name,
            "implementer": impl_name,
            "via": "",
            "source": f"{loc.rel}:{loc.line}",
        })
    rows.sort(key=lambda r: (r["type"], r["implementer"]))
    return rows, client.server_name


def format_callers_output(query: str, rows: list[dict], server_name: str, *, limit: int | None = None) -> str:
    shown = rows if limit is None else rows[:limit]
    total_calls = sum(r["calls"] for r in rows)
    out = [
        f"# callers {query}  {total_calls} call site(s) in {len(rows)} caller(s)  exact  fresh",
        f"note: answered via opt-in local LSP ({server_name})",
    ]
    for r in shown:
        src = f"  {r['source']}" if r["source"] else ""
        out.append(f"{r['caller']}  {r['calls']} call(s)  {r['relation']}{src}")
    if len(shown) < len(rows):
        out.append(f"... {len(rows) - len(shown)} more row(s); raise --limit to see them")
    return "\n".join(out) + "\n"


def format_implementers_output(query: str, rows: list[dict], server_name: str) -> str:
    out = [
        f"# implementers {query}  {len(rows)} type(s)  exact  fresh",
        f"note: answered via opt-in local LSP ({server_name})",
    ]
    for r in rows:
        src = f"  {r['source']}" if r["source"] else ""
        out.append(f"{r['implementer']}{src}")
    return "\n".join(out) + "\n"
