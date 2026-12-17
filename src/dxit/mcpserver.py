"""The MCP server behind `dx mcp`: JSON-RPC 2.0 over standard input and output, written by hand.

One JSON object per line, UTF-8, requests answered one at a time in order. Nothing but protocol
messages is ever written to the output stream: while a command runs, `sys.stdout` points at a buffer
that is thrown away. The tools are the lookup commands, and a call goes through the CLI's own parser
and `run()` in this process. Each tool's input schema is derived from the command's parser.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

LATEST_VERSION = "2025-11-25"
KNOWN_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MAX_ANSWER = 16_000  # characters: Copilot CLI hides a tool answer over about 20 KB behind a 500-character preview

CORE_TOOL_NAMES = ("brief", "callers", "implementers", "dependents", "affected", "digest")
ALL_TOOL_NAMES = ("brief", "impact", "callers", "implementers", "dependents", "affected", "digest",
                  "deps", "repos", "outline", "slice", "where", "at", "def", "refs",
                  "commands", "modules", "history", "hotspots", "map")
SMALL_TOOL_NAMES = ("brief", "callers", "implementers", "digest")
TOOL_NAMES = ALL_TOOL_NAMES

DESCRIPTIONS = {
    "brief": "Compact change-impact summary: changed public signatures, exact callers and implementers, "
             "local and cross-repo dependents, version skew, strong hidden git coupling, and affected tests.",
    "impact": "Full semantic and evolutionary change-impact report for the working tree, --base REF, "
              "file paths, or a symbol (Class.method / Type).",
    "outline": "Structure of one supported source file: every class, function, field and method with its line range, no bodies.",
    "slice": "Source of one member of a supported source file (method, function, field, nested type). `name:line` picks an overload.",
    "where": "Line range of one member of a supported source file, without its body.",
    "at": "The members that contain a given line of a supported source file. `file` may also be given as `FILE:LINE`.",
    "def": "Where a type or member is defined in this repository (`Name` or `Type.member`).",
    "refs": "Where a name is used across the repository, outside comments and strings, with the enclosing member of each use.",
    "deps": "The repository files that one Java or Python file depends on, with the names it uses from each.",
    "dependents": "The files that depend on one Java or Python file, locally (--classes for bytecode) or across linked repositories (--repo all).",
    "digest": "Reduce build or test output to failing tests, assertion text and repository stack frames.",
    "affected": "List likely test files affected by changed Java or Python files; use after an edit.",
    "implementers": "The types that implement or extend a type, read from compiled classes, SCIP, or --lsp.",
    "callers": "The methods that call `Class.method`, read from compiled classes, SCIP, or --lsp, including calls through subtypes and supertypes. "
               "A bare name with up to 8 overloads is answered for all of them in one call.",
    "commands": "How to build, test, run one test and lint this repository, detected from its build files.",
    "modules": "The repository's modules and the dependencies between them.",
    "history": "A file's commits and authors, and the files that change together with it.",
    "hotspots": "The files that change most often, optionally under one path.",
    "repos": "Other repositories linked to or imported into this workspace, including version skew.",
    "map": "A map of the repository in a token budget: the most used files (PageRank over the dependency graph), "
           "each with its top-level types and public member signatures.",
}

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603


class _Unknown(Exception):
    pass


def instructions_text(tools: tuple[str, ...] = CORE_TOOL_NAMES) -> str:
    """The usage text for one offer: the agreed wording; for a subset offer, only the bullets whose
    tools are all offered."""
    lines = Path(__file__).with_name("mcp_instructions.txt").read_text(encoding="utf-8").strip("\n").splitlines()
    if tools == CORE_TOOL_NAMES:
        return "\n".join(lines)
    offered = set(tools)
    if tools != ALL_TOOL_NAMES:
        lines = [lines[0], *(l for l in lines[1:-1] if _named_tools(l) <= offered), lines[-1]]
    if tools == SMALL_TOOL_NAMES:  # the offer names no other tools, so neither does the text
        return "\n".join(lines)
    extra_names = ", ".join(t for t in ALL_TOOL_NAMES if t not in CORE_TOOL_NAMES and t in offered)
    if not extra_names:
        return "\n".join(lines)
    extra = f"- additional lookup tools: {extra_names}"
    return "\n".join(lines) + "\n" + extra


def _named_tools(line: str) -> set[str]:
    """The tool names a usage bullet lists after its colon (its description may say `where`)."""
    listed = line.split(": ", 1)[1] if ": " in line else ""
    return {word for word in re.findall(r"\w+", listed) if word in ALL_TOOL_NAMES}


# --------------------------------------------------------------------------- schemas


def _flag(action) -> str:
    """The long flag of an option (the first `--x`), else its first flag."""
    return ([o for o in action.option_strings if o.startswith("--")] or action.option_strings)[0]


def _entries(command_parser) -> list[tuple[str, object]]:
    """(property name, argparse action) for every argument a tool offers: a positional is named by its
    dest, an option by its long flag without the leading dashes. `--help` is left out."""
    out = []
    for action in command_parser._actions:
        if "--help" in action.option_strings:
            continue
        out.append((_flag(action).lstrip("-") if action.option_strings else action.dest, action))
    return out


def _kind(action) -> str:
    if action.option_strings and action.nargs == 0:
        return "boolean"
    if action.nargs in ("*", "+") or type(action).__name__ == "_AppendAction":
        return "array"
    if getattr(action, "type", None) is int:
        return "integer"
    return "string"


def _is_required(action) -> bool:
    return not action.option_strings and action.nargs in (None, "+")


def _schema(command_parser) -> dict:
    properties, required = {}, []
    for key, action in _entries(command_parser):
        kind = _kind(action)
        prop: dict = {"type": kind}
        if kind == "array":
            prop["items"] = {"type": "string"}
        if action.choices and kind == "string":
            prop["enum"] = list(action.choices)
        if action.help:
            prop["description"] = action.help
        properties[key] = prop
        if _is_required(action):
            required.append(key)
    return {"type": "object", "properties": properties, "required": required}


def tool_list(tools: tuple[str, ...] = CORE_TOOL_NAMES) -> list[dict]:
    from .cli import build_parser

    _parser, sub, _failures = build_parser()
    return [{"name": n, "description": DESCRIPTIONS[n], "inputSchema": _schema(sub.choices[n])}
            for n in tools if n in sub.choices]


def tool_list_characters(tools: tuple[str, ...] = CORE_TOOL_NAMES) -> int:
    """Characters in the compact JSON of one MCP tools/list payload."""
    return len(json.dumps({"tools": tool_list(tools)}, ensure_ascii=False, separators=(",", ":")))


# --------------------------------------------------------------------------- a call


def cut_answer(text: str) -> str:
    """The text itself, or its first lines (up to MAX_ANSWER characters) and a note that says what was cut."""
    if len(text) <= MAX_ANSWER:
        return text
    lines = text.splitlines(keepends=True)
    kept, size = [], 0
    for line in lines:
        if size + len(line) > MAX_ANSWER:
            break
        kept.append(line)
        size += len(line)
    head = "".join(kept) if kept else lines[0][:MAX_ANSWER]
    if not head.endswith("\n"):
        head += "\n"
    return (f"{head}note: answer cut at {len(kept)} of {len(lines)} lines; narrow the question "
            "(pass a specific file, symbol, or --limit)\n")


_WORDS = {"boolean": "true or false", "integer": "an integer", "string": "a string", "array": "a list of strings"}


def _valid(kind: str, value) -> bool:
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str)
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _argv(name: str, command_parser, arguments: dict) -> list[str]:
    """The command line for a call, or a ValueError carrying the one-line message."""
    usage = f" (see: dx {name} --help)"
    entries = dict(_entries(command_parser))
    unknown = [k for k in arguments if k not in entries]
    if unknown:
        raise ValueError(f"dx: unrecognized arguments: {' '.join(unknown)}{usage}")
    missing = [k for k, a in entries.items() if _is_required(a) and k not in arguments]
    if missing:
        raise ValueError(f"dx: the following arguments are required: {', '.join(missing)}{usage}")
    options: list[str] = []
    positionals: list[str] = []
    gap = None  # an optional positional that was left out
    for key, action in entries.items():
        if key not in arguments:
            if not action.option_strings:
                gap = gap or key
            continue
        value, kind = arguments[key], _kind(action)
        if not _valid(kind, value):
            raise ValueError(f"dx: argument {key} must be {_WORDS[kind]}{usage}")
        if not action.option_strings:
            if gap:
                raise ValueError(f"dx: argument {key} needs {gap} too{usage}")
            positionals.extend(value if kind == "array" else [value])
            continue
        flag = _flag(action)
        if kind == "boolean":
            if value:
                options.append(flag)
        elif kind == "array":
            options.extend(f"{flag}={v}" for v in value)
        elif action.nargs == "?" and value == "":
            options.append(flag)
        else:
            options.append(f"{flag}={value}")
    # `--` keeps a value that starts with a dash from being taken for an option
    separator = ["--"] if any(p.startswith("-") for p in positionals) else []
    return [name, *options, *separator, *positionals]


def _reset_process_caches() -> None:
    """Forget what dx remembers in a short-lived process, so that a call sees the machine as it is now.

    Two caches hold state that a new CLI process would not have: the javap looked for per launcher
    (`bytecode._probed_in_process`) and the git listings prefetched for a multi-repository answer
    (`symindex._PREFETCHED`). The parser and schema-version caches hold only content hashes, so they
    stay valid for the life of the server."""
    bytecode = sys.modules.get("dxit.bytecode")
    if bytecode is not None:
        getattr(bytecode, "_probed_in_process", {}).clear()  # a javap not found before may exist now
    symindex = sys.modules.get("dxit.symindex")
    if symindex is not None:
        getattr(symindex, "_PREFETCHED", {}).clear()  # a listing taken for an earlier call is stale


def call_tool(name: str, arguments: dict,
              tools: tuple[str, ...] = CORE_TOOL_NAMES) -> tuple[str, bool]:
    """Run one tool as the CLI would: (text, is_error). Raises _Unknown for a name that is not a tool.
    Never raises anything else."""
    if name not in tools:
        raise _Unknown(name)
    from .cli import _UsageError, build_parser, limit_error, run_parsed, usage_line
    from .common import DxError

    started = time.perf_counter()
    _reset_process_caches()
    saved = sys.stdout, sys.stdin
    sys.stdout, sys.stdin = io.StringIO(), io.StringIO("")  # a command's own prints never reach the protocol
    try:
        try:
            parser, sub, _failures = build_parser()  # fresh per call: nothing carries over
            if name not in sub.choices:
                raise _Unknown(name)
            args = parser.parse_args(_argv(name, sub.choices[name], arguments))
            problem = limit_error(args)
            if problem:
                return problem, True
            text = cut_answer(run_parsed(args))
            from .stats import record_args

            record_args("mcp", args, text, started)
            if name in ("outline", "slice", "at"):  # strict hook mode: the agent has now asked dx about it
                from .hooks import note_dx_tool

                note_dx_tool(name, arguments, Path.cwd())
            return text, False
        except _Unknown:
            raise
        except ValueError as e:
            return str(e), True
        except _UsageError as e:
            return usage_line(e), True
        except DxError as e:
            return f"dx: {e}", True
        except SystemExit as e:
            return f"dx: {name} stopped (exit {e.code})", True
        except OSError as e:
            return f"dx: {e.strerror or e}", True
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            return f"dx: internal error: {type(e).__name__}: {' '.join(str(e).split())}", True
    finally:
        sys.stdout, sys.stdin = saved


# --------------------------------------------------------------------------- the protocol


def _error(id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}}


def _dx_version() -> str:
    from .cli import _version

    return _version()


def handle(message, instructions: bool = True,
           tools: tuple[str, ...] = CORE_TOOL_NAMES) -> dict | None:
    """The answer to one decoded message, or None when none is due."""
    if isinstance(message, list):
        return _error(None, INVALID_REQUEST, "batches are not supported")
    if not isinstance(message, dict):
        return _error(None, INVALID_REQUEST, "a request is a JSON object")
    has_id = "id" in message
    id = message.get("id")
    if id is not None and (isinstance(id, bool) or not isinstance(id, (str, int))):
        return _error(None, INVALID_REQUEST, "id must be a string or a number")
    method = message.get("method")
    if not isinstance(method, str):
        return _error(id, INVALID_REQUEST, "no method")
    if not has_id:
        return None  # a notification
    params = message.get("params")
    if params is not None and not isinstance(params, dict):
        return _error(id, INVALID_PARAMS, "params must be an object")
    params = params or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {"protocolVersion": asked if asked in KNOWN_VERSIONS else LATEST_VERSION,
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": "dx", "version": _dx_version()}}
        if instructions:
            result["instructions"] = instructions_text(tools)
        return {"jsonrpc": "2.0", "id": id, "result": result}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": id, "result": {"tools": tool_list(tools)}}
    if method == "tools/call":
        name, arguments = params.get("name"), params.get("arguments")
        if not isinstance(name, str):
            return _error(id, INVALID_PARAMS, "tools/call needs a tool name")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error(id, INVALID_PARAMS, "arguments must be an object")
        started = time.perf_counter()
        try:
            text, is_error = call_tool(name, arguments, tools)
        except _Unknown:
            return _error(id, INVALID_PARAMS, f"Unknown tool: {name}")
        finally:
            if sys.stderr is not None and (os.environ.get("DXIT_TIMING") or os.environ.get("DIXIT_TIMING")) == "1":
                elapsed = time.perf_counter() - started
                sys.stderr.write(f"dx mcp {name} {elapsed:.6f} s\n")
                sys.stderr.flush()
        return {"jsonrpc": "2.0", "id": id,
                "result": {"content": [{"type": "text", "text": text}], "isError": is_error}}
    return _error(id, METHOD_NOT_FOUND, f"Method not found: {method}")


def _answer_line(line: bytes, instructions: bool,
                 tools: tuple[str, ...]) -> dict | None:
    try:
        message = json.loads(line.decode("utf-8"))
    except ValueError:  # includes UnicodeDecodeError
        return _error(None, PARSE_ERROR, "not valid JSON")
    try:
        return handle(message, instructions, tools)
    except Exception as e:  # a bug here must not end the server
        traceback.print_exc(file=sys.stderr)
        id = message.get("id") if isinstance(message, dict) else None
        if isinstance(id, bool) or not isinstance(id, (str, int)):
            id = None
        return _error(id, INTERNAL_ERROR, f"internal error: {type(e).__name__}")


def serve(stdin, stdout, instructions: bool = True,
          tools: str | tuple[str, ...] = "core") -> None:
    """Answer the messages on `stdin` (a binary stream) on `stdout` until `stdin` ends."""
    tool_names = {"core": CORE_TOOL_NAMES, "all": ALL_TOOL_NAMES, "small": SMALL_TOOL_NAMES}.get(tools, CORE_TOOL_NAMES)
    if isinstance(tools, tuple):
        tool_names = tools
    first = True
    while True:
        try:
            line = stdin.readline()
        except (OSError, ValueError):
            return
        if not line:
            return
        if first:
            first = False
            if line.startswith(b"\xef\xbb\xbf"):
                line = line[3:]
        if not line.strip():
            continue
        reply = _answer_line(line, instructions, tool_names)
        if reply is None:
            continue
        data = json.dumps(reply, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            stdout.write(data)
            stdout.flush()
        except (OSError, ValueError):
            return  # the client went away
