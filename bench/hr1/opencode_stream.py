"""Helpers the HR1 runner needs for OpenCode and npm-installed CLIs.

``parse_stream`` reads the stdout of one ``opencode run --format json`` call: one JSON event per line. A model turn
ends in a ``step-finish`` part (its tokens and cost); tool calls are ``tool`` parts (name and input); the final answer
is the concatenation of the ``text`` parts. ``npm_program`` builds the argv start for an npm-installed CLI, and
``outside_paths`` lists absolute paths in tool inputs that are outside the checkout.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

TOKEN_KINDS = ("input", "output", "reasoning", "cache_read", "cache_write")
_HOOK_REASON = re.compile(r"^\s*(?:Error:\s*)?dx:")
_ABS_PATH = re.compile(r"^([A-Za-z]:[\\/]|/)")


def npm_program(name: str, inner: str) -> list[str]:
    """argv start for an npm-installed CLI. On Windows the `.cmd` shim cuts an argument at its first newline, so the
    program behind it is called directly (`inner`, relative to the shim's node_modules)."""
    shim = shutil.which(name) or name
    if os.name == "nt":
        target = Path(shim).parent / "node_modules" / inner
        if target.is_file():
            return [str(target)] if target.suffix == ".exe" else [shutil.which("node") or "node", str(target)]
    return [shim]


def outside_paths(tool_inputs: list[object], checkout: Path) -> list[str]:
    """Absolute paths in tool inputs that are not inside the checkout (the outside-access check)."""
    root = str(Path(checkout).resolve()).replace("\\", "/").lower()
    found = []
    for inputs in tool_inputs:
        if not isinstance(inputs, dict):
            continue
        for value in inputs.values():
            if isinstance(value, str) and _ABS_PATH.match(value):
                path = value.replace("\\", "/").lower()
                if not path.startswith(root):
                    found.append(value)
    return sorted(set(found))


def _part(event: dict) -> dict:
    part = event.get("part")
    return part if isinstance(part, dict) else {}


def _input(part: dict) -> dict:
    state = part.get("state")
    if isinstance(state, dict):
        value = state.get("input")
        if isinstance(value, dict):
            return value
    value = part.get("input")
    return value if isinstance(value, dict) else {}


def _error_text(state: dict) -> str | None:
    value = state.get("error")
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("message", "error", "text"):
            if isinstance(value.get(key), str):
                return value[key]
    value = state.get("output")
    return value if isinstance(value, str) else None


def _tool_name(part: dict) -> str:
    value = part.get("tool")
    return value if isinstance(value, str) else "?"


def dx_answered(part: dict) -> bool:
    """True when this tool call was answered by dx: an MCP tool (``dx_*``), or a hook answer (a read or bash call
    whose error message starts with ``dx:``)."""
    tool = _tool_name(part).lower()
    if tool.startswith(("dx_", "dx-")) or tool == "dx":
        return True
    if tool not in ("read", "bash"):
        return False
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    text = _error_text(state)
    return bool(text and _HOOK_REASON.match(text))


def _file_of(tool: str, inp: dict) -> str | None:
    if tool.lower().startswith(("dx_", "dx-")) or tool.lower() == "dx":
        keys = ("file", "path")
    elif tool.lower() == "read":
        keys = ("filePath", "file_path", "path", "file")
    else:
        return None
    for key in keys:
        value = inp.get(key)
        if isinstance(value, str) and value:
            return re.sub(r":\d+$", "", value)
    return None


def relativize(value: str, checkout: Path | None) -> str:
    """A path as the record keeps it: relative to the checkout with ``/`` separators when it is inside it."""
    text = value.replace("\\", "/")
    if checkout is not None and _ABS_PATH.match(value):
        try:
            return Path(value).resolve().relative_to(Path(checkout).resolve()).as_posix()
        except (OSError, ValueError):
            return text
    return text


def tool_call(part: dict, checkout: Path | None = None) -> dict:
    """One tool call as the record keeps it."""
    tool = _tool_name(part)
    inp = _input(part)
    call = {"tool": tool}
    file = _file_of(tool, inp)
    if file is not None:
        call["file"] = relativize(file, checkout)
    for key in ("offset", "limit"):
        if inp.get(key) not in (None, ""):
            call[key] = inp[key]
    command = inp.get("command") if isinstance(inp.get("command"), str) else inp.get("cmd")
    if isinstance(command, str) and command:
        call["command"] = command
    if dx_answered(part):
        call["dx"] = True
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    status = state.get("status")
    if isinstance(status, str):
        call["status"] = status
    return call


def _is_compact(value: object) -> bool:
    return isinstance(value, str) and "compact" in value.lower()


def parse_stream(text: str, checkout: Path | None = None) -> dict:
    """Parse the stdout of one ``opencode run --format json`` call. Never raises on a malformed line."""
    session_id = None
    chunks: list[str] = []
    tokens = dict.fromkeys(TOKEN_KINDS, 0)
    turns: list[dict] = []
    calls: list[dict] = []
    inputs: list[object] = []
    errors: list[str] = []
    compactions = 0
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        part = _part(event)
        if session_id is None:
            for holder in (event, part):
                value = holder.get("sessionID") or holder.get("sessionId") or holder.get("session_id")
                if isinstance(value, str) and value:
                    session_id = value
                    break
        kind, part_type = event.get("type"), part.get("type")
        if kind == "error" or part_type == "error":
            errors.append(json.dumps(event, separators=(",", ":"))[:300])
        if _is_compact(kind) or _is_compact(part_type):
            compactions += 1
        if part_type == "step-finish":
            raw = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            cache = raw.get("cache") if isinstance(raw.get("cache"), dict) else {}
            turns.append({
                "prompt_tokens": (raw.get("input") or 0) + (cache.get("read") or 0) + (cache.get("write") or 0),
                "output": raw.get("output") or 0,
                "cost": part.get("cost") or 0,
            })
            tokens["input"] += raw.get("input") or 0
            tokens["output"] += raw.get("output") or 0
            tokens["reasoning"] += raw.get("reasoning") or 0
            tokens["cache_read"] += cache.get("read") or 0
            tokens["cache_write"] += cache.get("write") or 0
        elif part_type == "text":
            chunks.append(part.get("text") or "")
        elif part_type == "tool":
            calls.append(tool_call(part, checkout))
            inputs.append(_input(part))
    return {
        "session_id": session_id,
        "text": "\n".join(chunks),
        "tokens": tokens,
        "cost_usd": round(sum(t.get("cost") or 0 for t in turns), 6),
        "turns": turns,
        "tool_calls": calls,
        "outside": outside_paths(inputs, checkout) if checkout is not None else [],
        "errors": errors[:3],
        "compactions": compactions,
    }
