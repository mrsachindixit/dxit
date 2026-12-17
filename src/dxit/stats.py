"""The local savings meter: one JSON line per dx answer in `<repo>/.dixit/stats.jsonl`.

Each line: time (UTC), surface (cli, mcp or hook), command, the bytes of the answer, the bytes of the
files the answer stands in for, and the milliseconds the answer took. Nothing leaves the machine.
`DXIT_STATS=0` switches it off (the older name `DIXIT_STATS` still works). Recording never fails a command and never prints anything: every
error is swallowed. The file is rotated to `stats.jsonl.1` when it reaches MAX_BYTES, so the meter
holds at most two files of that size.

What an answer stands in for:
- outline, slice, where, at: the size of the file asked about;
- def, refs, deps, dependents, callers, implementers: the sizes of the distinct repository files the
  answer names (at most MAX_FILES of them);
- a denied whole read (hook): the size of the file;
- everything else: 0.
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from pathlib import Path

ENV = "DXIT_STATS"
OLD_ENV = "DIXIT_STATS"  # earlier name, still honoured
FILE = "stats.jsonl"
MAX_BYTES = 5_000_000
MAX_FILES = 20
FILE_COMMANDS = frozenset({"outline", "slice", "where", "at"})
NAMED_COMMANDS = frozenset({"def", "refs", "deps", "dependents", "callers", "implementers"})
NOT_RECORDED = frozenset({"stats", "mcp", "hooks", "setup"})  # the meter itself and set-up commands

_LOCK = threading.Lock()
# A repository path as dx prints it: relative, '/'-separated, ending in .java; not `<repo>:<path>`.
_PATH = re.compile(r"(?<![\w:/.\\-])((?:[\w.$-]+/)*[\w.$-]+\.(?:java|py))(?![\w])")


def enabled() -> bool:
    value = os.environ.get(ENV, os.environ.get(OLD_ENV, ""))
    return value.strip() != "0"


def stats_root(start: Path) -> Path | None:
    """Where the meter is kept: the git root above `start`, else the nearest folder above it that
    already has a `.dixit/` folder; None outside both (then nothing is recorded, as for the outline cache)."""
    start = Path(os.path.abspath(start))
    first_dixit = None
    for folder in (start, *start.parents):
        if os.path.exists(folder / ".git"):
            return folder
        if first_dixit is None and os.path.isdir(folder / ".dixit"):
            first_dixit = folder
    return first_dixit


def _size(path: Path) -> int:
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return 0
    return st.st_size if stat.S_ISREG(st.st_mode) else 0


def file_argument(command: str, file_arg) -> str | None:
    """The file of an outline, slice, where or at call (`at` also takes FILE:LINE)."""
    if command not in FILE_COMMANDS or not isinstance(file_arg, str) or not file_arg:
        return None
    if command == "at" and not Path(file_arg).is_file():
        match = re.fullmatch(r"(.+):\s*\d+", file_arg)
        if match:
            return match.group(1)
    return file_arg


def stood_in(command: str, text: str, root: Path, cwd: Path, file_arg: str | None = None) -> int:
    """The bytes of the files that `text`, the answer of `command`, stands in for (see the module text)."""
    if command in FILE_COMMANDS:
        name = file_argument(command, file_arg)
        return _size(cwd / name) if name else 0
    if command in NAMED_COMMANDS:
        seen: set[str] = set()
        total = 0
        for match in _PATH.finditer(text):
            rel = match.group(1)
            if rel in seen or rel.startswith("../"):
                continue
            seen.add(rel)
            total += _size(root / rel)
            if len(seen) >= MAX_FILES:
                break
        return total
    return 0


def _append(root: Path, line: bytes) -> None:
    folder = Path(root) / ".dixit"
    path = folder / FILE
    with _LOCK:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            from .common import dixit_folder

            dixit_folder(root)  # only when the file is missing: the folder with its .gitignore of "*"
            st = None
        if st is not None:
            if not stat.S_ISREG(st.st_mode):
                return  # a link or a folder: never written through
            if st.st_size >= MAX_BYTES:
                os.replace(path, folder / (FILE + ".1"))
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)


def record(surface: str, command: str, text: str, started: float, *, root: Path | None = None,
           cwd: Path | None = None, file_arg: str | None = None, stood: int | None = None) -> None:
    """Record one answer. `started` is a time.perf_counter() value. Never raises.

    On the command line the line is written before the process ends. In a resident process (the MCP
    server, the hook service: surfaces other than `cli`) it is written by a background thread, so that
    the answer is not held up by the file system; `flush()` waits for it (it also runs at exit)."""
    try:
        if not enabled() or command in NOT_RECORDED:
            return
        ms = round((time.perf_counter() - started) * 1000, 1)
        job = (surface, command, text, ms, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               root, Path.cwd() if cwd is None else Path(cwd), file_arg, stood)
        if surface == "cli":
            _write(*job)
        else:
            _queue().put(job)
    except Exception:
        pass


def _write(surface, command, text, ms, when, root, cwd, file_arg, stood) -> None:
    root = stats_root(cwd) if root is None else Path(root)
    if root is None:
        return
    if stood is None:
        stood = stood_in(command, text, root, cwd, file_arg)
    entry = {"time": when, "surface": surface, "command": command,
             "answer_bytes": len(text.encode("utf-8", "replace")), "stood_in_bytes": int(stood), "ms": ms}
    _append(root, (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8"))


_JOBS = None  # queue.Queue of the background writer, made on first use
_JOBS_LOCK = threading.Lock()


def _queue():
    global _JOBS
    with _JOBS_LOCK:
        if _JOBS is None:
            import atexit
            import queue

            _JOBS = queue.Queue()
            threading.Thread(target=_writer, args=(_JOBS,), name="dx-stats", daemon=True).start()
            atexit.register(flush)
        return _JOBS


def _writer(jobs) -> None:
    while True:
        job = jobs.get()
        try:
            _write(*job)
        except Exception:
            pass
        finally:
            jobs.task_done()


def flush(timeout: float = 2.0) -> None:
    """Wait (at most `timeout` seconds) until the background writer has written what it was given."""
    jobs = _JOBS
    deadline = time.monotonic() + timeout
    while jobs is not None and jobs.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.005)


def record_args(surface: str, args, text: str, started: float) -> None:
    """`record` for a parsed command line (CLI and MCP calls). Never raises."""
    try:
        command = getattr(args, "command", None)
        if isinstance(command, str):
            record(surface, command, text, started, file_arg=getattr(args, "file", None))
    except Exception:
        pass


def read_entries(root: Path) -> tuple[list[dict], int]:
    """The recorded entries (older file first) and the number of lines that were not valid entries."""
    entries: list[dict] = []
    bad = 0
    folder = Path(root) / ".dixit"
    for name in (FILE + ".1", FILE):
        try:
            data = (folder / name).read_bytes()
        except OSError:
            continue
        for raw in data.splitlines():
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw.decode("utf-8"))
            except ValueError:
                bad += 1
                continue
            if not (isinstance(entry, dict) and isinstance(entry.get("time"), str)
                    and isinstance(entry.get("surface"), str) and isinstance(entry.get("command"), str)
                    and all(isinstance(entry.get(k), (int, float)) and not isinstance(entry.get(k), bool)
                            for k in ("answer_bytes", "stood_in_bytes", "ms"))):
                bad += 1
                continue
            entries.append(entry)
    return entries, bad
