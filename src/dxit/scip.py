"""Pure-Python reader and local cache for SCIP (``index.scip``) semantic indexes.

Zero external dependencies: decodes standard Sourcegraph SCIP protobuf wire format
directly with strict size limits and relative-path sanitization. Provides language-agnostic
``exact`` callers and implementers across TypeScript, Python, Go, Rust, C#, Kotlin, Java,
and read-only linked repositories that ship an ``index.scip``. Never executes any tool.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .common import DxError, dixit_folder, replace_file

MAX_SCIP_BYTES = 256 * 1024 * 1024  # 256 MB hard safety limit
DEFAULT_SCIP_NAMES = ("index.scip", ".dixit/index.scip")
SCHEMA_VERSION = 1
_SOURCE_HASH = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_KEY8 = _SOURCE_HASH[:8]
_SCHEMA = f"{SCHEMA_VERSION}:{_SOURCE_HASH}"

# SCIP SymbolRole bitmask values (scip.proto)
ROLE_DEFINITION = 0x1
ROLE_IMPORT = 0x2
ROLE_WRITE_ACCESS = 0x4
ROLE_READ_ACCESS = 0x8
ROLE_GENERATED = 0x10
ROLE_TEST = 0x20
ROLE_FORWARD_DEFINITION = 0x40

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


# --------------------------------------------------------------------------- protobuf wire decoder


def _read_varint(buf: bytes | memoryview, pos: int, end: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while pos < end:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            raise DxError("corrupt SCIP file: varint overflow")
    raise DxError("corrupt SCIP file: truncated varint")


def _iter_fields(buf: memoryview, start: int = 0, end: int | None = None):
    """Yield ``(field_number, wire_type, value)`` from a protobuf message slice."""
    pos = start
    limit = len(buf) if end is None else end
    while pos < limit:
        tag, pos = _read_varint(buf, pos, limit)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise DxError("corrupt SCIP file: zero field number")
        if wire_type == 0:  # varint
            val, pos = _read_varint(buf, pos, limit)
            yield field_num, wire_type, val
        elif wire_type == 1:  # 64-bit
            if pos + 8 > limit:
                raise DxError("corrupt SCIP file: truncated 64-bit field")
            yield field_num, wire_type, buf[pos:pos + 8]
            pos += 8
        elif wire_type == 2:  # length-delimited
            length, pos = _read_varint(buf, pos, limit)
            if pos + length > limit:
                raise DxError("corrupt SCIP file: truncated length-delimited field")
            yield field_num, wire_type, buf[pos:pos + length]
            pos += length
        elif wire_type == 5:  # 32-bit
            if pos + 4 > limit:
                raise DxError("corrupt SCIP file: truncated 32-bit field")
            yield field_num, wire_type, buf[pos:pos + 4]
            pos += 4
        else:
            raise DxError(f"corrupt SCIP file: unsupported wire type {wire_type}")


def _decode_packed_ints(chunk: memoryview) -> list[int]:
    out: list[int] = []
    pos, end = 0, len(chunk)
    while pos < end:
        val, pos = _read_varint(chunk, pos, end)
        # Signed 32-bit two's complement normalization
        if val >= (1 << 63):
            val -= 1 << 64
        out.append(val)
    return out


def _decode_str(chunk: memoryview) -> str:
    return bytes(chunk).decode("utf-8", "replace")


def _sanitize_rel(raw: str) -> str | None:
    if not raw or _CTRL_RE.search(raw):
        return None
    rel = raw.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/") or (len(rel) >= 2 and rel[1] == ":"):
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return "/".join(parts)


# --------------------------------------------------------------------------- SCIP symbol parsing


def _descriptor_part(symbol: str) -> str:
    """Return the descriptor suffix of a SCIP symbol after its 4 space-separated package tokens."""
    if not symbol or symbol.startswith("local "):
        return ""
    # Package header has 4 tokens separated by spaces; descriptors may contain backtick-quoted spaces.
    pos = 0
    n = len(symbol)
    for _ in range(4):
        while pos < n and symbol[pos] != " ":
            if symbol[pos] == "`":
                pos += 1
                while pos < n:
                    if symbol[pos] == "`":
                        pos += 1
                        if pos < n and symbol[pos] == "`":
                            pos += 1
                            continue
                        break
                    pos += 1
            else:
                pos += 1
        if pos >= n:
            return ""
        pos += 1  # skip space
    return symbol[pos:]


def _tokenize_descriptors(desc: str) -> list[tuple[str, str]]:
    """Parse SCIP descriptor suffix into ``[(name, suffix), ...]`` where suffix is `/`, `#`, `.`, `().`, etc."""
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(desc)
    while i < n:
        if desc[i] == "[":
            end = desc.find("]", i + 1)
            if end < 0:
                break
            tokens.append((desc[i + 1:end], "[]"))
            i = end + 1
            continue
        if desc[i] == "(":
            end = desc.find(")", i + 1)
            if end < 0:
                break
            tokens.append((desc[i + 1:end], "()param"))
            i = end + 1
            continue
        if desc[i] == "`":
            i += 1
            chars: list[str] = []
            while i < n:
                if desc[i] == "`":
                    if i + 1 < n and desc[i + 1] == "`":
                        chars.append("`")
                        i += 2
                        continue
                    i += 1
                    break
                chars.append(desc[i])
                i += 1
            name = "".join(chars)
        else:
            start = i
            while i < n and desc[i] not in "/#.(:![":
                i += 1
            name = desc[start:i]
        if i >= n:
            if name:
                tokens.append((name, ""))
            break
        ch = desc[i]
        if ch == "(":
            close = desc.find(")", i + 1)
            if close >= 0 and close + 1 < n and desc[close + 1] == ".":
                tokens.append((name, "()."))
                i = close + 2
                continue
        if ch in "/#.:!":
            tokens.append((name, ch))
            i += 1
        else:
            if name:
                tokens.append((name, ""))
            i += 1
    return tokens


def display_symbol(symbol: str) -> tuple[str, str, str]:
    """Return ``(qualified_name, simple_name, kind_hint)`` from a SCIP symbol string.

    ``kind_hint`` is one of ``"method"``, ``"type"``, ``"term"``, ``"namespace"``, ``"local"``.
    """
    if not symbol or symbol.startswith("local "):
        return "", "", "local"
    desc = _descriptor_part(symbol)
    if not desc:
        return "", "", "local"
    tokens = _tokenize_descriptors(desc)
    # Ignore parameter / type-parameter descriptors for top-level matching.
    if not tokens or tokens[-1][1] in ("[]", "()param"):
        return "", "", "local"
    last_name, last_suffix = tokens[-1]
    kind = {"().": "method", "#": "type", ".": "term", "/": "namespace"}.get(last_suffix, "term")
    parts: list[str] = []
    for name, suffix in tokens:
        if suffix in ("[]", "()param"):
            continue
        cleaned = name.strip("/")
        # Strip file extensions from module/file descriptors like `utils.ts` or `core.py`
        if suffix == "/" and "." in cleaned:
            cleaned = cleaned.rsplit(".", 1)[0]
        if cleaned:
            parts.append(cleaned)
    qualified = ".".join(parts)
    if kind == "method" and qualified:
        qualified += "()"
    return qualified, last_name, kind


def _matches_query(qualified: str, simple: str, query: str) -> bool:
    """Match ``query`` (e.g. ``Shape.area``, ``com.acme.Shape.area``, ``Shape``, ``compute``) against a SCIP symbol."""
    q = query.strip().rstrip("()")
    if not q or not qualified:
        return False
    norm = qualified.rstrip("()")
    if "#" in q:
        q = q.replace("#", ".")
    if "." not in q:
        return simple == q or norm == q
    return norm == q or norm.endswith("." + q)


# --------------------------------------------------------------------------- data structures & parser


@dataclass(frozen=True)
class ScipIndex:
    path: Path
    tool_name: str
    tool_version: str
    origin: str  # "fresh" | "cached"
    stale_files: int
    documents: dict[str, dict]  # rel -> {"language": str, "defs": [...], "refs": [...]}
    symbols: dict[str, dict]    # scip_sym -> {"qualified": str, "simple": str, "kind": str, "display": str, "implements": [...], "defs": [...]}

    def stale_note(self) -> str | None:
        if self.stale_files <= 0:
            return None
        return (f"note: {self.path.name} is stale ({self.stale_files} indexed file(s) modified since it was written); "
                f"regenerate it for fresh exact answers")


def _parse_scip_bytes(raw: bytes) -> tuple[str, str, dict[str, dict], dict[str, dict]]:
    view = memoryview(raw)
    tool_name = ""
    tool_version = ""
    documents: dict[str, dict] = {}
    symbols: dict[str, dict] = {}

    def ensure_sym(sym: str) -> dict | None:
        if not sym or sym.startswith("local "):
            return None
        entry = symbols.get(sym)
        if entry is None:
            qualified, simple, kind = display_symbol(sym)
            if not qualified:
                return None
            entry = {
                "qualified": qualified,
                "simple": simple,
                "kind": kind,
                "display": "",
                "implements": [],
                "defs": [],
            }
            symbols[sym] = entry
        return entry

    def parse_symbol_info(chunk: memoryview) -> None:
        sym = ""
        display = ""
        implements: list[str] = []
        for fnum, wtype, val in _iter_fields(chunk):
            if fnum == 1 and wtype == 2:
                sym = _decode_str(val)
            elif fnum == 5 and wtype == 2:
                display = _decode_str(val)
            elif fnum == 3 and wtype == 2:  # Relationship
                target = ""
                is_impl = False
                for rf, rw, rv in _iter_fields(val):
                    if rf == 1 and rw == 2:
                        target = _decode_str(rv)
                    elif rf == 3 and rw == 0:
                        is_impl = bool(rv)
                if target and is_impl:
                    implements.append(target)
        entry = ensure_sym(sym)
        if entry is None:
            return
        if display and not entry["display"]:
            entry["display"] = display
        for t in implements:
            if t not in entry["implements"]:
                entry["implements"].append(t)

    def parse_occurrence(chunk: memoryview) -> tuple[str, int, int, int, int, int]:
        """Return ``(symbol, start_line, end_line, enc_start, enc_end, roles)`` (1-based lines)."""
        rng: list[int] = []
        enc: list[int] = []
        sym = ""
        roles = 0
        for fnum, wtype, val in _iter_fields(chunk):
            if fnum == 1:
                if wtype == 2:
                    rng.extend(_decode_packed_ints(val))
                elif wtype == 0:
                    rng.append(val)
            elif fnum == 2 and wtype == 2:
                sym = _decode_str(val)
            elif fnum == 3 and wtype == 0:
                roles = val
            elif fnum == 7:
                if wtype == 2:
                    enc.extend(_decode_packed_ints(val))
                elif wtype == 0:
                    enc.append(val)
        start_line = (rng[0] + 1) if len(rng) >= 1 else 0
        end_line = (rng[2] + 1) if len(rng) >= 4 else start_line
        enc_start = (enc[0] + 1) if len(enc) >= 1 else start_line
        enc_end = (enc[2] + 1) if len(enc) >= 4 else (enc_start if enc else end_line)
        return sym, start_line, end_line, enc_start, enc_end, roles

    for fnum, wtype, val in _iter_fields(view):
        if fnum == 1 and wtype == 2:  # Metadata
            for mf, mw, mv in _iter_fields(val):
                if mf == 2 and mw == 2:  # ToolInfo
                    for tf, tw, tv in _iter_fields(mv):
                        if tf == 1 and tw == 2:
                            tool_name = _decode_str(tv)
                        elif tf == 2 and tw == 2:
                            tool_version = _decode_str(tv)
        elif fnum == 2 and wtype == 2:  # Document
            rel = None
            lang = ""
            raw_occs: list[tuple[str, int, int, int, int, int]] = []
            for df, dw, dv in _iter_fields(val):
                if df == 1 and dw == 2:
                    rel = _sanitize_rel(_decode_str(dv))
                elif df == 4 and dw == 2:
                    lang = _decode_str(dv)
                elif df == 2 and dw == 2:
                    raw_occs.append(parse_occurrence(dv))
                elif df == 3 and dw == 2:
                    parse_symbol_info(dv)
            if rel is None:
                continue
            defs: list[dict] = []
            refs: list[dict] = []
            for sym, sline, eline, es, ee, roles in raw_occs:
                entry = ensure_sym(sym)
                if entry is None:
                    continue
                if roles & ROLE_DEFINITION:
                    defs.append({
                        "symbol": sym,
                        "line": sline,
                        "end_line": max(eline, ee),
                        "start_enc": min(sline, es) if es else sline,
                        "end_enc": max(eline, ee),
                    })
                    loc = [rel, sline]
                    if loc not in entry["defs"]:
                        entry["defs"].append(loc)
                elif not (roles & ROLE_IMPORT):
                    refs.append({"symbol": sym, "line": sline})
            documents[rel] = {"language": lang, "defs": defs, "refs": refs}
        elif fnum == 3 and wtype == 2:  # external_symbols
            parse_symbol_info(val)

    return tool_name, tool_version, documents, symbols


# --------------------------------------------------------------------------- discovery, staleness & cache


def find_scip_file(root: Path, explicit: str | None = None) -> Path | None:
    """Locate ``index.scip`` (explicit ``--scip`` path or default locations under ``root``)."""
    if explicit:
        p = Path(explicit)
        if not p.is_absolute():
            cand = Path.cwd() / p
            p = cand if cand.is_file() else (root / p)
        if not p.is_file():
            raise DxError(f"--scip file not found: {explicit}")
        return p.resolve()
    for rel in DEFAULT_SCIP_NAMES:
        cand = root / rel
        if cand.is_file():
            return cand.resolve()
    return None


def _count_stale_files(root: Path, scip_mtime: float, doc_rels: list[str]) -> int:
    stale = 0
    for rel in doc_rels[:5000]:
        p = root / rel
        try:
            if p.is_file() and p.stat().st_mtime > scip_mtime + 1.0:
                stale += 1
        except OSError:
            continue
    return stale


def _cache_db_path(cache_dir: Path) -> Path:
    return cache_dir / f"scip.{_KEY8}.sqlite"


def load_scip(root: Path, scip_path: Path, *, writable: bool = True, cache_dir: Path | None = None) -> ScipIndex:
    """Load and cache a SCIP index from ``scip_path``. Raises ``DxError`` on unreadable/corrupt input."""
    root = Path(root).resolve()
    scip_path = Path(scip_path).resolve()
    try:
        st = scip_path.stat()
    except OSError as e:
        raise DxError(f"cannot read {scip_path.name}: {e.strerror or e}") from None
    if st.st_size > MAX_SCIP_BYTES:
        raise DxError(f"{scip_path.name} exceeds {MAX_SCIP_BYTES // (1024 * 1024)} MB limit")

    key = f"{scip_path.as_posix()}:{st.st_size}:{st.st_mtime_ns}"
    target_cache = cache_dir if cache_dir is not None else (root / ".dixit")
    db = _cache_db_path(target_cache)
    if db.is_file():
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as con:
                row = con.execute(
                    "SELECT payload FROM scip_cache WHERE cache_key = ? AND schema = ?",
                    (key, _SCHEMA),
                ).fetchone()
            if row:
                data = json.loads(row[0])
                stale = _count_stale_files(root, st.st_mtime, list(data["documents"]))
                return ScipIndex(
                    path=scip_path,
                    tool_name=data["tool_name"],
                    tool_version=data["tool_version"],
                    origin="cached",
                    stale_files=stale,
                    documents=data["documents"],
                    symbols=data["symbols"],
                )
        except (OSError, ValueError, KeyError, sqlite3.Error):
            pass

    try:
        raw = scip_path.read_bytes()
    except OSError as e:
        raise DxError(f"cannot read {scip_path.name}: {e.strerror or e}") from None
    tool_name, tool_version, documents, symbols = _parse_scip_bytes(raw)
    stale = _count_stale_files(root, st.st_mtime, list(documents))

    if writable:
        try:
            if cache_dir is not None:
                target_cache.mkdir(parents=True, exist_ok=True)
            else:
                dixit_folder(root)
            payload = json.dumps({
                "tool_name": tool_name,
                "tool_version": tool_version,
                "documents": documents,
                "symbols": symbols,
            }, separators=(",", ":"))
            with closing(sqlite3.connect(db, timeout=2)) as con:
                con.execute("CREATE TABLE IF NOT EXISTS scip_cache (cache_key TEXT PRIMARY KEY, schema TEXT, payload TEXT)")
                con.execute("DELETE FROM scip_cache WHERE schema != ?", (_SCHEMA,))
                con.execute(
                    "INSERT OR REPLACE INTO scip_cache (cache_key, schema, payload) VALUES (?, ?, ?)",
                    (key, _SCHEMA, payload),
                )
                con.commit()
        except (OSError, sqlite3.Error):
            pass

    return ScipIndex(
        path=scip_path,
        tool_name=tool_name,
        tool_version=tool_version,
        origin="fresh",
        stale_files=stale,
        documents=documents,
        symbols=symbols,
    )


# --------------------------------------------------------------------------- queries


def _enclosing_definition(doc: dict, line: int) -> str | None:
    """Return the innermost definition SCIP symbol containing ``line`` in ``doc``, or None."""
    best_span: int | None = None
    best_sym: str | None = None
    for d in doc["defs"]:
        start = d["start_enc"]
        end = d["end_enc"]
        if start <= line <= end:
            span = end - start
            if best_span is None or span < best_span:
                best_span = span
                best_sym = d["symbol"]
    if best_sym is not None:
        return best_sym
    # Fallback: closest preceding definition on or before `line` if enclosing_range wasn't populated
    preceding = [d for d in doc["defs"] if d["line"] <= line]
    if preceding:
        return max(preceding, key=lambda d: d["line"])["symbol"]
    return None


def find_callers(index: ScipIndex, target_query: str) -> tuple[list[dict], list[str]]:
    """Find exact references/callers for ``target_query`` in ``index``.

    Returns ``(caller_rows, matched_targets)``.
    """
    matched_syms = [
        sym for sym, info in index.symbols.items()
        if _matches_query(info["qualified"], info["simple"], target_query)
    ]
    if not matched_syms:
        return [], []

    matched_set = set(matched_syms)
    groups: dict[tuple[str, str, str], list[int]] = defaultdict(list)  # (target_q, caller_q, rel) -> [lines]
    for rel, doc in index.documents.items():
        for ref in doc["refs"]:
            sym = ref["symbol"]
            if sym not in matched_set:
                continue
            line = ref["line"]
            target_q = index.symbols[sym]["qualified"]
            enclosing = _enclosing_definition(doc, line)
            if enclosing and enclosing in index.symbols and enclosing != sym:
                caller_q = index.symbols[enclosing]["qualified"]
            else:
                caller_q = f"{rel}:<module>"
            groups[(target_q, caller_q, rel)].append(line)

    rows: list[dict] = []
    for (target_q, caller_q, rel), lines in sorted(groups.items()):
        first_line = min(lines)
        rows.append({
            "target": target_q,
            "caller": caller_q,
            "calls": len(lines),
            "relation": "scip-ref",
            "via": "",
            "source": f"{rel}:{first_line}" if first_line else rel,
        })
    rows.sort(key=lambda r: (r["target"], r["caller"], r["source"]))
    targets_shown = sorted({index.symbols[s]["qualified"] for s in matched_syms})
    return rows, targets_shown


def find_implementers(index: ScipIndex, type_query: str, *, direct: bool = False) -> tuple[list[dict], list[str]]:
    """Find implementing / extending types for ``type_query`` using SCIP ``is_implementation`` relationships."""
    # Reverse map: supertype_sym -> direct implementing subtypes
    subtypes_of: dict[str, set[str]] = defaultdict(set)
    all_known: set[str] = set(index.symbols)
    for sym, info in index.symbols.items():
        for base in info["implements"]:
            subtypes_of[base].add(sym)
            all_known.add(base)

    matched_targets: list[str] = []
    for sym in sorted(all_known):
        info = index.symbols.get(sym)
        if info:
            qual, simple = info["qualified"], info["simple"]
        else:
            qual, simple, _k = display_symbol(sym)
        if _matches_query(qual, simple, type_query):
            matched_targets.append(sym)
    if not matched_targets:
        return [], []

    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    targets_shown: list[str] = []
    for target in matched_targets:
        t_qual = (index.symbols[target]["qualified"] if target in index.symbols else display_symbol(target)[0])
        targets_shown.append(t_qual)
        # BFS over subtypes_of
        queue: list[tuple[str, str]] = [(sub, "") for sub in sorted(subtypes_of.get(target, ()))]
        visited: set[str] = {target}
        while queue:
            cur, via = queue.pop(0)
            if cur in visited:
                continue
            visited.add(cur)
            cur_info = index.symbols.get(cur)
            cur_qual = cur_info["qualified"] if cur_info else display_symbol(cur)[0]
            if not cur_qual:
                continue
            if (t_qual, cur_qual) not in seen:
                seen.add((t_qual, cur_qual))
                loc = ""
                if cur_info and cur_info["defs"]:
                    rel, line = cur_info["defs"][0]
                    loc = f"{rel}:{line}" if line else rel
                rows.append({
                    "type": t_qual,
                    "implementer": cur_qual,
                    "via": via,
                    "source": loc,
                })
            if not direct:
                for nxt in sorted(subtypes_of.get(cur, ())):
                    if nxt not in visited:
                        queue.append((nxt, cur_qual))
    rows.sort(key=lambda r: (r["type"], r["implementer"]))
    return rows, sorted(set(targets_shown))


def _tool_label(index: ScipIndex) -> str:
    parts = [p for p in (index.tool_name.strip(), index.tool_version.strip()) if p]
    return f" ({' '.join(parts)})" if parts else ""


def format_callers_output(index: ScipIndex, query: str, *, limit: int | None = None) -> str:
    rows, targets = find_callers(index, query)
    if not targets:
        raise DxError(f"no symbol matching '{query}' in {index.path.name}")
    shown = rows if limit is None else rows[:limit]
    total_calls = sum(r["calls"] for r in rows)
    title = targets[0] if len(targets) == 1 else query
    out = [f"# callers {title}  {total_calls} call site(s) in {len(rows)} caller(s)  exact  {index.origin}"]
    out.append(f"note: answered from SCIP index {index.path.name}{_tool_label(index)}")
    stale = index.stale_note()
    if stale:
        out.append(stale)
    for r in shown:
        src = f"  {r['source']}" if r["source"] else ""
        out.append(f"{r['caller']}  {r['calls']} call(s)  {r['relation']}{src}")
    if len(shown) < len(rows):
        out.append(f"... {len(rows) - len(shown)} more row(s); raise --limit to see them")
    return "\n".join(out) + "\n"


def format_implementers_output(index: ScipIndex, query: str, *, direct: bool = False) -> str:
    rows, targets = find_implementers(index, query, direct=direct)
    if not targets:
        raise DxError(f"no type matching '{query}' in {index.path.name}")
    title = targets[0] if len(targets) == 1 else query
    out = [f"# implementers {title}  {len(rows)} type(s)  exact  {index.origin}"]
    out.append(f"note: answered from SCIP index {index.path.name}{_tool_label(index)}")
    stale = index.stale_note()
    if stale:
        out.append(stale)
    for r in rows:
        via = f"  via {r['via']}" if r["via"] else ""
        src = f"  {r['source']}" if r["source"] else ""
        out.append(f"{r['implementer']}{via}{src}")
    return "\n".join(out) + "\n"
