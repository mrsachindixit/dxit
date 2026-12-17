"""Silent-when-clean intelligence hooks for agent hosts (Claude Code, OpenCode).

One resident loopback HTTP service per project answers these events:
- PostToolUse Edit/Write of a supported source file (silent when clean):
  1. tree-sitter syntax errors;
  2. changed public signature with impacted exact callers / local or cross-repo dependents;
  3. strong git change-coupling warning (>=60% co-change partner not yet edited, once per file per session).
- PreToolUse Bash (silent rewrite via updatedInput, NO deny, NO extra turn):
  allow-listed Maven, Gradle, and pytest commands are rewritten to save raw output under `.dixit/out/` and
  emit `dx digest --file ...` while preserving the exact exit code.
- PreToolUse Bash running an allow-listed `git diff` whose output is over the byte limit: deny once with
  a summary, the full diff saved under `.dixit/out/`.
- Opt-in only (off by default in `.dixit/hooks.json`):
  - `read_guard`: PreToolUse Read of large source/diff files;
  - `shell`: PreToolUse Bash whole-file shell reader (`cat`, `Get-Content`, etc.);
  - `grep`: PostToolUse Grep enclosing-member annotation.

Security: the service listens on 127.0.0.1 only, on a per-project port, and answers only requests that
carry the project's random token in the path, a loopback Host header and a JSON body. It reads only
files inside the project root it serves, and git runs strictly through `dxit.common.run_git` and its
allow-list. The token and port live in `.dixit/hooks.json` (git-ignored) and host settings are local files.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import socket
import sys
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .common import DxError, git_dir

DEFAULT_LIMIT = 400  # lines: a whole read of a larger source file is answered with its outline first
# bytes: a whole read of a larger file (by size, whatever its line count) is answered the same way.
# Reason for a size limit in addition to the line limit: a denied read costs the agent one more turn,
# which re-bills its context, so the hook pays only on large files.
DEFAULT_BYTES = 24_000
CONFIG = Path(".dixit") / "hooks.json"
GREP_LIMIT = 40
# The allow-listed forms of `git diff` (item 28.10 / h8-hooks brief part 4). A revision token may
# hold any of these and never start with `-`; the shell metacharacters are refused outright.
_REV = re.compile(r"^[A-Za-z0-9._/~^@{}-]+$")
_SHELL_META = "|;&<>$`'\"()\\\n\r"
# A whole-file read through the shell (item 28.1): these characters would combine commands, redirect,
# expand or escape. Quotes are not in it: shlex parses them, and the listed `sed -n 'p'` forms need them.
_READ_META = "|;&<>$`()\\\n\r"
DIFF_OUT = Path(".dixit") / "out"
DIFF_KEEP = 20
DIFF_SAFE_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-color")
_MVN_BINS = frozenset({"mvn", "./mvnw", "mvnw", "./mvnw.cmd", "mvnw.cmd"})
_MVN_GOALS = frozenset({"test", "verify", "compile", "test-compile", "package", "install", "check",
                        "surefire:test", "failsafe:integration-test"})
_GRADLE_BINS = frozenset({"gradle", "./gradlew", "gradlew", "./gradlew.bat", "gradlew.bat"})
_GRADLE_TASKS = frozenset({"test", "check", "build", "compileJava", "compileTestJava", "classes", "testClasses"})
_DIGEST_SKIP_FLAGS = frozenset({"--help", "-h", "--version", "-V", "--collect-only", "--co", "--fixtures", "--markers"})
# The services running in this process (the MCP server with --hooks serves the hooks too), so an MCP
# `outline`/`slice`/`at` call can tell the hook logic that the agent has asked dx about a file.
_LIVE: weakref.WeakSet = weakref.WeakSet()
_LIVE_LOCK = threading.Lock()


# --------------------------------------------------------------------------- project config

def load_config(root: Path) -> dict:
    path = root / CONFIG
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise DxError("no hook settings in this project; run dx hooks install --host claude|opencode first") from None
    except (OSError, ValueError):
        raise DxError(f"{CONFIG.as_posix()} cannot be read; run dx hooks install again") from None
    if not (isinstance(data, dict) and isinstance(data.get("port"), int) and 0 < data["port"] < 65536
            and isinstance(data.get("token"), str) and len(data["token"]) >= 32):
        raise DxError(f"{CONFIG.as_posix()} is not valid; run dx hooks install again")
    data.setdefault("limit", DEFAULT_LIMIT)
    data.setdefault("bytes", DEFAULT_BYTES)
    data.setdefault("read_guard", False)
    data.setdefault("edit_impact", True)
    data.setdefault("digest_rewrite", True)
    data.setdefault("grep", False)
    data.setdefault("shell", False)
    data.setdefault("budget", 0)
    data.setdefault("strict", False)
    return data


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def ensure_config(root: Path, grep: bool = False, *, read_guard: bool | None = None) -> dict:
    """Keep the port and token of an earlier install (so running hosts keep working); make them otherwise."""
    try:
        data = load_config(root)
    except DxError:
        data = {"port": _free_port(), "token": secrets.token_hex(24), "limit": DEFAULT_LIMIT, "bytes": DEFAULT_BYTES}
    data.setdefault("read_guard", False)
    data.setdefault("edit_impact", True)
    data.setdefault("digest_rewrite", True)
    data.setdefault("shell", False)
    data.setdefault("budget", 0)
    data.setdefault("strict", False)
    data["grep"] = bool(grep)
    if read_guard is not None:
        data["read_guard"] = bool(read_guard)
    from .common import dixit_folder, replace_file

    dixit_folder(root)  # with its .gitignore of "*": the token never shows up for git add
    try:
        replace_file(root / CONFIG, (json.dumps(data, indent=2) + "\n").encode("utf-8"))
    except OSError as e:
        raise DxError(f"{CONFIG.as_posix()}: cannot be written ({e.strerror or e}); remove its read-only "
                      "attribute (or close the program using it) and run dx hooks install again") from None
    return data


# --------------------------------------------------------------------------- the three answers

class Hooks:
    """The hook logic for one project root. Silent when clean; opt-in read/shell guards stay off by default."""

    def __init__(self, root: Path, limit: int = DEFAULT_LIMIT, grep: bool = False,
                 max_bytes: int = DEFAULT_BYTES, shell: bool = False, budget: int = 0,
                 strict: bool = False, read_guard: bool = False,
                 edit_impact: bool = True, digest_rewrite: bool = True):
        self.root = root.resolve()
        self.limit = limit
        self.max_bytes = max_bytes
        self.grep = grep
        self.shell = shell
        self.budget = budget
        self.strict = strict
        self.read_guard = read_guard
        self.edit_impact = edit_impact
        self.digest_rewrite = digest_rewrite
        self._asked: set[tuple[str, str]] = set()
        self._strict: dict[tuple[str, str], int] = {}
        self._dx: set[tuple[str, str]] = set()
        self._denials: dict[str, int] = {}
        self._sessions: set[str] = set()
        self._edited_files: dict[str, set[str]] = {}
        self._coupling_warned: set[tuple[str, str]] = set()
        self._reported_sigs: dict[tuple[str, str], set[tuple[str, str, str, str]]] = {}
        self._baseline_sigs: dict[tuple[str, str], dict[tuple[str, str, str], list[str]]] = {}
        self._history_cache: tuple[str, list[tuple[str, str, list[str]]]] | None = None
        self._lock = threading.Lock()
        self._call = threading.local()  # .started: when this thread's current answer started

    def _resolve(self, value, cwd=None) -> Path | None:
        """The file named by `value` (absolute, or relative to `cwd`/the root) inside the root; else None."""
        if not isinstance(value, str) or not value or "\x00" in value:
            return None
        path = Path(value)
        if not path.is_absolute():
            path = Path(cwd if isinstance(cwd, str) and cwd else self.root) / path
        try:
            path = path.resolve()
            path.relative_to(self.root)
        except (OSError, ValueError):
            return None
        return path

    def _inside(self, value, cwd=None) -> Path | None:
        """The supported source file named by `value` inside the root; else None (stay silent)."""
        path = self._resolve(value, cwd)
        if path is None:
            return None
        from .languages import OUTLINERS

        if path.suffix.lower() not in OUTLINERS or not path.is_file():
            return None
        return path

    def _record(self, command: str, text: str, stood: int) -> None:
        """One line of the savings meter (dxit.stats) for an answer that reaches the agent. Never raises."""
        from .stats import record

        record("hook", command, text, getattr(self._call, "started", time.perf_counter()),
               root=self.root, cwd=self.root, stood=stood)

    def _rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _deny_once(self, key: tuple[str, str], reason: str, one_line: str, command: str, stood: int) -> dict:
        """The deny answer: once normally; in strict mode once, again (one line) unless dx was asked, then pass."""
        with self._lock:
            if self.strict:
                step = self._strict.get(key, 0)
                if step >= 2:
                    self._strict.pop(key, None)
                    self._dx.discard(key)
                    return {}
                if step == 0:
                    self._strict[key] = 1
                    self._dx.discard(key)
                    text = reason
                else:
                    self._strict[key] = 2
                    asked = key in self._dx
                    self._dx.discard(key)
                    if asked:
                        return {}
                    text = one_line
            else:
                if key in self._asked:
                    self._asked.discard(key)
                    self._dx.discard(key)
                    return {}
                self._asked.add(key)
                text = reason
            self._denials[key[0]] = self._denials.get(key[0], 0) + 1
        self._record(command, text, stood)
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": text}}

    def _repo_rel(self, value, cwd=None) -> str | None:
        """`value` as a `/`-separated path relative to the root, when it resolves inside; else None."""
        if not isinstance(value, str) or not value or "\x00" in value:
            return None
        path = Path(value)
        if not path.is_absolute():
            path = Path(cwd if isinstance(cwd, str) and cwd else self.root) / path
        try:
            rel = path.resolve().relative_to(self.root)
        except (OSError, ValueError):
            return None
        return rel.as_posix()

    def _git_diff_command(self, command, cwd=None) -> list[str] | None:
        """The `run_git` args (after "diff") for an allow-listed `git diff` command, else None."""
        if not isinstance(command, str) or not command.strip() or any(c in command for c in _SHELL_META):
            return None
        tokens = command.split()
        if len(tokens) < 2 or tokens[0] != "git" or tokens[1] != "diff":
            return None
        rest = tokens[2:]
        args: list[str] = []
        if rest and rest[0] in ("--cached", "--staged"):
            args.append(rest[0])
            rest = rest[1:]
        elif rest and rest[0] != "--":
            head = rest[0]
            if _REV.fullmatch(head) and not head.startswith("-"):
                args.append(head)
                rest = rest[1:]
            else:
                return None
        if rest:
            if rest[0] != "--" or len(rest) == 1:
                return None
            rels = [self._repo_rel(p, cwd) for p in rest[1:]]
            if any(rel is None for rel in rels):
                return None
            args.append("--")
            args.extend(rels)
        return args

    def _answer_read(self, path: Path, payload: dict, data: bytes | None = None) -> dict:
        """The whole-file read answer for `path`: the outline (or diff summary) once, as Read would give it."""
        try:
            data = path.read_bytes() if data is None else data
        except OSError:
            return {}
        session = str(payload.get("session_id") or "")
        suffix = path.suffix.lower()
        if suffix in (".diff", ".patch"):
            if len(data) <= self.max_bytes:
                return {}
            from .diffsum import summary

            reason = (f"dx: {self._rel(path)} is a diff. Its summary is below; read only the hunks you "
                      f"need (offset and limit), or ask for the whole file again to read it all.\n"
                      + summary(self.root, data))
            one_line = (f"dx: {self._rel(path)} is a diff; read only the hunks you need, "
                        f"or ask dx outline for it.")
            return self._deny_once((session, str(path)), reason, one_line, "diff", len(data))
        from .languages import OUTLINERS

        if suffix not in OUTLINERS:
            return {}
        from .languages import parse_source
        from .render import render_outline

        outline = parse_source("x" + suffix, data)
        if outline.line_count <= self.limit and len(data) <= self.max_bytes:
            return {}
        reason = (f"dx: {self._rel(path)} has {outline.line_count} lines. Its outline is below; read only the "
                  f"lines you need (Read with offset and limit), or ask for the whole file again to read it all.\n"
                  + render_outline(self._rel(path), outline, "hook"))
        one_line = (f"dx: {self._rel(path)} has {outline.line_count} lines; read only the lines you need, "
                    f"or ask dx outline for it.")
        return self._deny_once((session, str(path)), reason, one_line, "read", len(data))

    def _note_dx(self, payload: dict, path: Path) -> None:
        with self._lock:
            self._dx.add((str(payload.get("session_id") or ""), str(path)))

    def _note_dx_all(self, path: Path) -> None:
        """An MCP call carries no session id: credit it to every session this service has seen."""
        with self._lock:
            for session in self._sessions:
                self._dx.add((session, str(path)))

    def _note_dx_command(self, command, payload: dict) -> None:
        """A `dx outline|slice|at <file>` shell command means the agent asked dx about that file."""
        if not isinstance(command, str):
            return
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            return
        for i, token in enumerate(tokens):
            if Path(token).name.lower() not in ("dx", "dx.exe") or i + 2 >= len(tokens):
                continue
            if tokens[i + 1] not in ("outline", "slice", "at"):
                continue
            if i and tokens[i - 1] not in ("&&", ";", "|", "||"):
                continue
            for value in tokens[i + 2:]:
                if value in ("&&", ";", "|", "||"):
                    break
                if value.startswith("-"):
                    continue
                path = self._resolve(re.sub(r":\d+$", "", value), payload.get("cwd"))
                if path is not None:
                    self._note_dx(payload, path)

    def pre_read(self, payload: dict) -> dict:
        if not self.read_guard:
            return {}
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        if _ranged(tool_input):
            path = self._resolve(tool_input.get("file_path"), payload.get("cwd"))
            if path is not None:
                self._note_dx(payload, path)
            return {}
        path = self._resolve(tool_input.get("file_path"), payload.get("cwd"))
        if path is None:
            return {}
        return self._answer_read(path, payload)

    def _shell_read_command(self, command, cwd=None) -> Path | None:
        """The one whole file a shell command reads (item 28.1), or None for every other command.

        Recognised: `cat F`, `type F`, `Get-Content F`/`gc F`, `head -n N F` and `head -N F` where N covers
        the whole file, `tail -n +1 F`, `sed -n 'p' F`, `sed -n '1,$p' F`, `less F`, `more F`. A pipe,
        `&&`, `;`, a redirection, a glob, several files or a ranged form is not recognised and passes.
        """
        if not isinstance(command, str) or not command.strip() or _has_unquoted_meta(command):
            return None
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            return None
        if not tokens:
            return None
        name = tokens[0].lower()
        target = None
        if name in ("cat", "type", "less", "more", "get-content", "gc"):
            if len(tokens) == 2:
                target = tokens[1]
        elif name == "head":
            need = -1
            if len(tokens) == 4 and tokens[1] == "-n" and tokens[2].isdigit():
                target, need = tokens[3], int(tokens[2])
            elif len(tokens) == 3 and tokens[1].startswith("-") and tokens[1][1:].isdigit():
                target, need = tokens[2], int(tokens[1][1:])
            if target is None:
                return None
            path = self._resolve(target, cwd)
            if path is None or not path.is_file():
                return None
            try:
                lines = len(path.read_bytes().splitlines())
            except OSError:
                return None
            return path if need >= lines else None
        elif name == "tail" and len(tokens) == 4 and tokens[1] == "-n" and tokens[2] == "+1":
            target = tokens[3]
        elif name == "sed" and len(tokens) == 4 and tokens[1] == "-n" and tokens[2] in ("p", "1,$p"):
            target = tokens[3]
        return self._resolve(target, cwd)

    def _digest_rewrite_command(self, command, cwd=None) -> str | None:
        """Silently rewrite allow-listed mvn/gradle/pytest commands to save raw logs and run ``dx digest``.

        Returns the rewritten command string, or None when the command should pass untouched.
        """
        if not isinstance(command, str) or not command.strip():
            return None
        # Reject shell metacharacters, comments (#), and brace tokens ({, }) that could break wrapping.
        if any(c in command for c in (_SHELL_META + "#{}")):
            return None
        # Only rewrite when Bash runs at the repository root so `.dixit/out/` is never created in a subdir.
        if isinstance(cwd, str) and cwd:
            try:
                if Path(cwd).resolve() != self.root:
                    return None
            except OSError:
                return None
        tokens = command.split()
        if not tokens or any(t in _DIGEST_SKIP_FLAGS for t in tokens[1:]):
            return None
        head = tokens[0].lower()
        rest = tokens[1:]
        matched = False
        if head in _MVN_BINS:
            matched = any(t in _MVN_GOALS for t in rest)
        elif head in _GRADLE_BINS:
            matched = any(t in _GRADLE_TASKS or t.endswith((":test", ":check")) for t in rest)
        elif head in ("pytest", "py.test"):
            matched = True
        elif head in ("python", "python3", "py") and len(tokens) >= 3 and tokens[1] == "-m" and tokens[2] == "pytest":
            matched = True
        elif head == "uv" and len(tokens) >= 3 and tokens[1] == "run":
            if tokens[2] == "pytest":
                matched = True
            elif len(tokens) >= 5 and tokens[2] in ("python", "python3") and tokens[3] == "-m" and tokens[4] == "pytest":
                matched = True
        if not matched:
            return None
        log_name = f"build-{int(time.time())}-{secrets.token_hex(4)}.log"
        rel_log = f"{DIFF_OUT.as_posix()}/{log_name}"
        return (f"mkdir -p {DIFF_OUT.as_posix()} && {{ {command.strip()}; }} > {rel_log} 2>&1; "
                f"_dx_rc=$?; if command -v dx >/dev/null 2>&1; then dx digest --file {rel_log}; else cat {rel_log}; fi; "
                f"exit $_dx_rc")

    def pre_bash(self, payload: dict) -> dict:
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        command = tool_input.get("command")
        self._note_dx_command(command, payload)
        if self.digest_rewrite:
            rewritten = self._digest_rewrite_command(command, payload.get("cwd"))
            if rewritten is not None:
                self._record("digest-rewrite", rewritten, 0)
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "updatedInput": {"command": rewritten},
                    }
                }
        if self.shell:
            path = self._shell_read_command(command, payload.get("cwd"))
            if path is not None:
                answer = self._answer_read(path, payload)
                if answer:
                    return answer
        args = self._git_diff_command(command, payload.get("cwd"))
        if args is None:
            return {}
        from .common import run_git

        try:
            # no external diff program and no textconv filter, both of which a repository's own config can name;
            # no colour, so the summary parser sees plain unified diff
            done = run_git(self.root, "diff", *DIFF_SAFE_OPTIONS, *args, timeout=30)
        except Exception:  # no git, or git failed: let the agent's own command run and fail as it would
            return {}
        if done.returncode != 0 or len(done.stdout) <= self.max_bytes:
            return {}
        data = done.stdout
        name = _save_diff(self.root, data)
        from .diffsum import summary

        reason = ("dx: git diff is over the size limit. Its summary is below.\n" + summary(self.root, data)
                  + f"full diff saved at {DIFF_OUT.as_posix()}/{name}: read the hunks you need with offset "
                    f"and limit, or run the same command again to see it all.\n")
        one_line = ("dx: git diff is over the size limit; read the saved diff in parts, "
                    "or ask dx outline for it.")
        return self._deny_once((str(payload.get("session_id") or ""), tool_input.get("command", "")),
                               reason, one_line, "gitdiff", len(data))

    def _baseline_signatures(self, session: str, rel: str) -> dict[tuple[str, str, str], list[str]]:
        """Public signatures of ``rel`` at HEAD (cached per session/file), or empty when unavailable."""
        key = (session, rel)
        with self._lock:
            cached = self._baseline_sigs.get(key)
        if cached is not None:
            return cached
        from .common import git_dir
        from .impact import _batch_cat_blobs, public_signatures_of
        from .worktree import head_files

        sigs: dict[tuple[str, str, str], list[str]] = {}
        if git_dir(self.root) is not None:
            try:
                blob = head_files(self.root).get(rel)
                if blob:
                    old_bytes = _batch_cat_blobs(self.root, [blob]).get(blob)
                    if old_bytes:
                        sigs = public_signatures_of(rel, old_bytes)
            except Exception:
                sigs = {}
        with self._lock:
            self._baseline_sigs[key] = sigs
        return sigs

    def _cached_history(self) -> list[tuple[str, str, list[str]]] | None:
        from .common import git_dir, run_git
        from .githistory import load_history

        if git_dir(self.root) is None:
            return None
        try:
            done = run_git(self.root, "rev-parse", "--verify", "HEAD", timeout=10)
        except Exception:
            return None
        if done.returncode != 0:
            return None
        head = done.stdout.decode("ascii", "replace").strip()
        with self._lock:
            if self._history_cache is not None and self._history_cache[0] == head:
                return self._history_cache[1]
        try:
            commits, _origin, _shallow = load_history(self.root)
        except Exception:
            return None
        with self._lock:
            self._history_cache = (head, commits)
        return commits

    def _post_edit_intelligence(self, session: str, rel: str, data: bytes) -> str:
        """Silent-when-clean semantic & evolutionary guardrails after a syntactically valid edit."""
        from .impact import (
            SignatureChange,
            _cross_repo_dependents_and_skew,
            _exact_bytecode_impact,
            _local_dependents,
            public_signatures_of,
            strong_coupling_missing,
        )

        with self._lock:
            edited = self._edited_files.setdefault(session, set())
            edited.add(rel)
            edited_snapshot = set(edited)
            already_coupling = (session, rel) in self._coupling_warned
            already_sigs = set(self._reported_sigs.get((session, rel), set()))

        notes: list[str] = []

        # 1. Changed public signatures -> impacted exact callers / local & cross-repo dependents.
        old_sigs = self._baseline_signatures(session, rel)
        if old_sigs:
            new_sigs = public_signatures_of(rel, data)
            fresh_changes: list[SignatureChange] = []
            for key in sorted(old_sigs):
                kind, container, name = key
                prev_list = old_sigs[key]
                curr_list = new_sigs.get(key)
                if curr_list is None:
                    for sig in prev_list:
                        sig_id = (kind, container, name, f"removed:{sig}")
                        if sig_id not in already_sigs:
                            fresh_changes.append(SignatureChange(rel, kind, container, name, "removed", sig, ""))
                elif prev_list != curr_list:
                    removed = [s for s in prev_list if s not in curr_list]
                    added = [s for s in curr_list if s not in prev_list]
                    if removed:
                        new_sig = added[0] if added else (curr_list[0] if curr_list else "")
                        sig_id = (kind, container, name, f"modified:{removed[0]}->{new_sig}")
                        if sig_id not in already_sigs:
                            fresh_changes.append(SignatureChange(rel, kind, container, name, "modified", removed[0], new_sig))
            if fresh_changes:
                local_deps, _edges, _dep_notes = _local_dependents(self.root, [rel], depth=1)
                java_rels = [rel] if rel.endswith(".java") else []
                cross_deps, _skew, _x_notes = _cross_repo_dependents_and_skew(self.root, java_rels, depth=1)
                callers: list[dict] = []
                if java_rels:
                    callers, _impls, _used_exact, _ex_note = _exact_bytecode_impact(self.root, java_rels, fresh_changes)
                if callers or cross_deps or local_deps:
                    with self._lock:
                        bucket = self._reported_sigs.setdefault((session, rel), set())
                        for ch in fresh_changes:
                            tag = f"removed:{ch.old_signature}" if ch.change == "removed" else f"modified:{ch.old_signature}->{ch.new_signature}"
                            bucket.add((ch.kind, ch.container, ch.name, tag))
                    sig_names = ", ".join(
                        f"{(ch.container + '.') if ch.container else ''}{ch.name} [{ch.change}]"
                        for ch in fresh_changes[:5]
                    )
                    notes.append(f"changed public signature in {rel}: {sig_names}")
                    if callers:
                        shown = ", ".join(c["caller"] for c in callers[:5])
                        more = f" (+{len(callers) - 5} more)" if len(callers) > 5 else ""
                        notes.append(f"  exact callers ({len(callers)}): {shown}{more}")
                    if cross_deps:
                        shown = ", ".join(d["path"] for d in cross_deps[:5])
                        more = f" (+{len(cross_deps) - 5} more)" if len(cross_deps) > 5 else ""
                        notes.append(f"  cross-repo dependents ({len(cross_deps)}): {shown}{more}")
                    if local_deps:
                        shown = ", ".join(d["path"] for d in local_deps[:5])
                        more = f" (+{len(local_deps) - 5} more)" if len(local_deps) > 5 else ""
                        notes.append(f"  local dependents ({len(local_deps)}): {shown}{more}")

        # 2. Strong git change-coupling warning (>=60% co-change, once per file per session).
        if not already_coupling:
            history = self._cached_history()
            if history:
                missing = [
                    row for row in strong_coupling_missing(self.root, [rel], history=history)
                    if row["partner"] not in edited_snapshot
                ]
                if missing:
                    with self._lock:
                        self._coupling_warned.add((session, rel))
                    parts = [
                        f"{row['partner']} ({round(row['degree'] * 100)}%, {row['shared']}/{row['source_commits']} commits)"
                        for row in missing[:5]
                    ]
                    notes.append(f"strong git coupling for {rel} (>=60%, not yet edited): " + ", ".join(parts))

        if not notes:
            return ""
        return "dx: post-edit impact notice:\n" + "\n".join(notes)

    def post_edit(self, payload: dict) -> str:
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        path = self._inside(tool_input.get("file_path"), payload.get("cwd"))
        if path is None:
            return ""
        try:
            data = path.read_bytes()
        except OSError:
            return ""
        from .languages import parse_source, syntax_tree

        suffix = "x" + path.suffix.lower()
        tree = syntax_tree(suffix, data)
        if tree is None:  # a language with no syntax tree (Markdown): skip silently
            return ""
        if tree.root_node.has_error:
            outline = parse_source(suffix, data)
            rows: list[str] = []
            stack = [tree.root_node]
            while stack and len(rows) < 10:
                node = stack.pop()
                if node.type == "ERROR" or node.is_missing:
                    line = node.start_point.row + 1
                    what = f"missing {node.type}" if node.is_missing else "unexpected " + (
                        data[node.start_byte:node.end_byte].decode("utf-8", "replace").split("\n", 1)[0].strip()[:60]
                        or "text")
                    rows.append(f"{self._rel(path)}:{line}  in {_member_at(outline, line)}  {what}")
                    continue
                stack.extend(reversed(node.children))
            rows = list(dict.fromkeys(rows)) or [f"{self._rel(path)}  syntax error"]
            return "dx: this edit left a syntax error (tree-sitter parse):\n" + "\n".join(rows)
        if not self.edit_impact:
            return ""
        session = str(payload.get("session_id") or "")
        return self._post_edit_intelligence(session, self._rel(path), data)

    def post_grep(self, payload: dict) -> str:
        if not self.grep:
            return ""
        response = payload.get("tool_response")
        text = response.get("content") if isinstance(response, dict) else response
        if not isinstance(text, str):
            return ""
        from .languages import parse_source

        outlines: dict[Path, object] = {}
        out: list[str] = []
        for line in text.splitlines():
            parts = line.split(":", 2)
            if len(parts) < 3 or not parts[1].isdigit():
                # Windows drive letter: C:\x\Y.java:12:text
                parts = line.split(":", 3)
                if len(parts) < 4 or not parts[2].isdigit():
                    continue
                parts = [parts[0] + ":" + parts[1], parts[2], parts[3]]
            path = self._inside(parts[0], payload.get("cwd"))
            if path is None:
                continue
            if path not in outlines:
                try:
                    outlines[path] = parse_source("x" + path.suffix.lower(), path.read_bytes())
                except OSError:
                    continue
            out.append(f"{self._rel(path)}:{parts[1]}  in {_member_at(outlines[path], int(parts[1]))}")
            if len(out) >= GREP_LIMIT:
                out.append(f"note: cut at {GREP_LIMIT} hits")
                break
        return "dx: enclosing members of the supported-source hits:\n" + "\n".join(out) if out else ""

    def _reset_session(self, session: str) -> None:
        """Compaction: reset per-session memory (asked-once, budget, coupling/signature notices)."""
        with self._lock:
            self._asked = {key for key in self._asked if key[0] != session}
            self._strict = {key: step for key, step in self._strict.items() if key[0] != session}
            self._dx = {key for key in self._dx if key[0] != session}
            self._denials.pop(session, None)
            self._edited_files.pop(session, None)
            self._coupling_warned = {key for key in self._coupling_warned if key[0] != session}
            self._reported_sigs = {key: val for key, val in self._reported_sigs.items() if key[0] != session}
            self._baseline_sigs = {key: val for key, val in self._baseline_sigs.items() if key[0] != session}

    def answer(self, payload: dict) -> dict:
        """The hook output for one Claude-shaped payload ({} when the hook has nothing to say)."""
        self._call.started = time.perf_counter()
        event, tool = payload.get("hook_event_name"), payload.get("tool_name")
        session = str(payload.get("session_id") or "")
        with self._lock:
            self._sessions.add(session)
        if event == "SessionStart":
            if payload.get("source") == "compact":
                self._reset_session(session)
            return {}
        if self.budget and session:
            with self._lock:
                spent = self._denials.get(session, 0)
            if spent >= self.budget:
                return {}
        if event == "PreToolUse" and tool == "Read":
            return self.pre_read(payload)
        if event == "PreToolUse" and tool in ("Bash", "bash"):
            return self.pre_bash(payload)
        if event == "PostToolUse":
            if tool in ("Edit", "Write", "MultiEdit"):
                text = self.post_edit(payload)
            elif tool == "Grep":
                text = self.post_grep(payload)
            else:
                text = ""
            if text:
                self._record(tool.lower(), text, 0)
                return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}
        return {}


def _has_unquoted_meta(command: str) -> bool:
    """A shell operator, expansion, escape or newline outside single quotes; quotes themselves are fine.

    Single quotes are literal in every shell in use, so `sed -n '1,$p'` passes; an unbalanced quote does not.
    """
    quote = ""
    for ch in command:
        if ch == "'" and quote != '"':
            quote = "" if quote == "'" else "'"
        elif ch == '"' and quote != "'":
            quote = "" if quote == '"' else '"'
        elif ch in "\n\r":
            return True
        elif ch in _READ_META and quote != "'":
            return True
    return bool(quote)


def _ranged(tool_input: dict) -> bool:
    """A read of part of a file: a limit, pages, or an offset past the first line."""
    if any(tool_input.get(k) not in (None, "", 0) for k in ("limit", "pages")):
        return True
    offset = tool_input.get("offset")
    try:
        return offset not in (None, "") and int(offset) > 1
    except (TypeError, ValueError):
        return True


def _member_at(outline, line: int) -> str:
    inside = [m for m in outline.members if m.start_line <= line <= m.end_line]
    if not inside:
        return "-"
    m = max(inside, key=lambda m: m.depth)  # the innermost member
    return m.signature or m.name


def _save_diff(root: Path, data: bytes) -> str:
    """Write the full diff to `.dixit/out/diff-<sha256 first 12>.patch` (git-ignored), keep the
    newest `DIFF_KEEP` files, and return the file name. Never raises."""
    folder = Path(root) / DIFF_OUT
    folder.mkdir(parents=True, exist_ok=True)
    name = "diff-" + hashlib.sha256(data).hexdigest()[:12] + ".patch"
    target = folder / name
    try:
        if not target.exists():
            from .common import replace_file

            replace_file(target, data)
    except OSError:
        pass
    try:
        patches = sorted(folder.glob("diff-*.patch"), key=lambda p: p.stat().st_mtime)
        for old in patches[:-DIFF_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return name


def note_dx_tool(name: str, arguments: dict, root: Path) -> None:
    """Tell the hook services of `root` that an MCP `outline`/`slice`/`at` call asked dx about a file."""
    if name not in ("outline", "slice", "at") or not isinstance(arguments, dict):
        return
    value = arguments.get("file")
    if not isinstance(value, str) or not value:
        return
    value = re.sub(r":\d+$", "", value)
    try:
        wanted = Path(root).resolve()
    except OSError:
        return
    with _LIVE_LOCK:
        live = list(_LIVE)
    for hooks in live:
        if hooks.root != wanted:
            continue
        path = hooks._resolve(value)
        if path is not None:
            hooks._note_dx_all(path)


# --------------------------------------------------------------------------- the service

def _handler(hooks: Hooks, port: int, token: str):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    wanted = f"/dx-hook/{token}"

    class Handler(BaseHTTPRequestHandler):
        server_version = "dx-hooks"
        sys_version = ""

        def _send(self, status: int, body: dict | None = None):
            data = json.dumps(body, separators=(",", ":")).encode("utf-8") if body else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _discard_body(self):
            # Read a refused request's body before answering: replying and closing while the client is still
            # sending makes it see a reset connection instead of the 403. Bounded like an accepted body.
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return
            if 0 < size <= 4_000_000:
                self.rfile.read(size)

        def do_GET(self):
            self._send(404)

        def do_POST(self):
            # A web page cannot pass these: its Host is its own name (DNS rebinding), it cannot know the
            # token, and a JSON content type from another origin needs a preflight this service never grants.
            if (self.headers.get("Host") not in allowed_hosts
                    or not hmac.compare_digest(self.path.encode(), wanted.encode())
                    or not (self.headers.get("Content-Type") or "").startswith("application/json")):
                self._discard_body()
                self.close_connection = True
                self._send(403)
                return
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 < size <= 4_000_000:
                    raise ValueError
                payload = json.loads(self.rfile.read(size).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError
            except (ValueError, UnicodeDecodeError):
                self._send(400)
                return
            try:
                answer = hooks.answer(payload)
            except Exception as e:  # a hook must never break the agent's tool call
                print(f"dx hooks: internal error: {type(e).__name__}: {e}", file=sys.stderr)
                answer = {}
            self._send(200, answer)

        def log_message(self, format, *args):
            return

    return Handler


def make_server(root: Path) -> ThreadingHTTPServer:
    config = load_config(root)
    hooks = Hooks(root, limit=int(config["limit"]), grep=bool(config["grep"]),
                  max_bytes=int(config.get("bytes", DEFAULT_BYTES)),
                  shell=bool(config.get("shell", False)),
                  budget=int(config.get("budget", 0)), strict=bool(config.get("strict", False)),
                  read_guard=bool(config.get("read_guard", False)),
                  edit_impact=bool(config.get("edit_impact", True)),
                  digest_rewrite=bool(config.get("digest_rewrite", True)))
    try:
        server = ThreadingHTTPServer(("127.0.0.1", config["port"]), _handler(hooks, config["port"], config["token"]))
    except OSError as e:
        raise DxError(f"cannot listen on 127.0.0.1:{config['port']}: {e.strerror or e} "
                      f"(another dx session of this project may already serve it)") from None
    server.daemon_threads = True
    with _LIVE_LOCK:
        _LIVE.add(hooks)
    return server


def serve(root: Path) -> None:
    server = make_server(root)
    print(f"dx hooks: serving {root.resolve().name} on 127.0.0.1:{server.server_port}; Ctrl+C stops",
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def start_in_background(root: Path) -> str:
    """For `dx mcp --hooks`: serve hooks from a thread of the MCP process. Returns a note for stderr."""
    try:
        server = make_server(root)
    except DxError as e:
        return f"dx mcp: hooks not served: {e}"
    threading.Thread(target=server.serve_forever, name="dx-hooks", daemon=True).start()
    return f"dx mcp: hooks served on 127.0.0.1:{server.server_port}"


# --------------------------------------------------------------------------- host settings

def claude_entries(config: dict) -> dict:
    url = f"http://127.0.0.1:{config['port']}/dx-hook/{config['token']}"
    hook = {"type": "http", "url": url, "timeout": 5}
    pre = [{"matcher": "Bash", "hooks": [dict(hook)]}]
    if config.get("read_guard"):
        pre.insert(0, {"matcher": "Read", "hooks": [dict(hook)]})
    entries = {
        "PreToolUse": pre,
        "PostToolUse": [{"matcher": "Edit|Write|MultiEdit", "hooks": [dict(hook)]}],
        "SessionStart": [{"matcher": "compact", "hooks": [dict(hook)]}],
    }
    if config.get("grep"):
        entries["PostToolUse"].append({"matcher": "Grep", "hooks": [dict(hook)]})
    return entries


_OUR_URL = re.compile(r"http://127\.0\.0\.1:\d{1,5}/dx-hook/[0-9a-f]{48}")


def _is_ours(entry) -> bool:
    return isinstance(entry, dict) and any(
        isinstance(h, dict) and isinstance(h.get("url"), str) and _OUR_URL.fullmatch(h["url"]) is not None
        for h in entry.get("hooks") or [])


OPENCODE_PLUGIN = """// dx hooks for OpenCode (written by `dx hooks install --host opencode`; safe to delete).
// Talks only to the local dx hook service; if it is not running, every tool call goes on unchanged.
import { readFileSync } from "node:fs"
import { join } from "node:path"

export const DxHooks = async ({ directory }) => {
  let config
  try {
    config = JSON.parse(readFileSync(join(directory, ".dixit", "hooks.json"), "utf8"))
  } catch {
    return {}
  }
  const url = `http://127.0.0.1:${config.port}/dx-hook/${config.token}`
  const ask = async (payload) => {
    try {
      const response = await fetch(url, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ cwd: directory, ...payload }),
        signal: AbortSignal.timeout(5000),
      })
      if (!response.ok) return {}
      const text = await response.text()
      return text ? JSON.parse(text).hookSpecificOutput || {} : {}
    } catch {
      return {}
    }
  }
  const fileOf = (args) => (args && (args.filePath || args.file_path || args.path)) || ""
  const beforeWholeRead = async (input, args) => {
    const answer = await ask({
      hook_event_name: "PreToolUse", tool_name: "Read", session_id: input.sessionID,
      tool_input: { file_path: fileOf(args), offset: args.offset, limit: args.limit },
    })
    if (answer.permissionDecision === "deny") throw new Error(answer.permissionDecisionReason)
  }
  const beforeBash = async (input, args) => {
    const answer = await ask({
      hook_event_name: "PreToolUse", tool_name: "bash", session_id: input.sessionID,
      tool_input: { command: args.command },
    })
    if (answer.permissionDecision === "deny") throw new Error(answer.permissionDecisionReason)
    if (answer.updatedInput && typeof answer.updatedInput.command === "string") {
      args.command = answer.updatedInput.command
    }
  }
  return {
    "tool.execute.before": (input, output) => {
      if (input.tool === "bash") {
        const args = output.args || {}
        if (typeof args.command !== "string" || !args.command) return
        return beforeBash(input, args)
      }
      if (input.tool !== "read" || !config.read_guard) return
      const args = output.args || {}
      // A ranged read needs nothing from dx: return at once. OpenCode 1.18.3 can lose a tool call's
      // arguments (offset seen lost) when a before-hook awaits, so only whole reads wait for dx.
      if ((args.offset !== undefined && args.offset !== null && Number(args.offset) > 1) || args.limit) return
      return beforeWholeRead(input, args)
    },
    "tool.execute.after": async (input, output) => {
      const tool = { edit: "Edit", write: "Write", grep: "Grep" }[input.tool]
      if (!tool) return
      const answer = await ask({
        hook_event_name: "PostToolUse", tool_name: tool, session_id: input.sessionID,
        tool_input: { file_path: fileOf(input.args) },
        tool_response: tool === "Grep" ? { content: output.output } : undefined,
      })
      if (answer.additionalContext) output.output = `${output.output}\\n\\n${answer.additionalContext}`
    },
    // OpenCode 1.18.3 emits session.compacted (properties.sessionID); after a compaction the agent no longer
    // holds the outline it was shown, so the budget and the asked-once memory start over.
    event: async ({ event }) => {
      if (event.type !== "session.compacted") return
      await ask({
        hook_event_name: "SessionStart", source: "compact", session_id: event.properties.sessionID,
      })
    },
  }
}
"""


def config_summary(config: dict) -> str:
    """One header line naming the settings that change the hooks' behaviour (never the token)."""
    budget = int(config.get("budget", 0))
    fields = [f"read-guard {'on' if config.get('read_guard', False) else 'off'}",
              f"edit-impact {'on' if config.get('edit_impact', True) else 'off'}",
              f"digest-rewrite {'on' if config.get('digest_rewrite', True) else 'off'}",
              f"shell {'on' if config.get('shell', False) else 'off'}",
              f"budget {'unlimited' if not budget else budget}",
              f"strict {'on' if config.get('strict', False) else 'off'}",
              f"limit {config.get('limit', DEFAULT_LIMIT)} lines",
              f"bytes {config.get('bytes', DEFAULT_BYTES)}",
              f"grep {'on' if config.get('grep') else 'off'}"]
    return f"# dx hooks  {'  '.join(fields)}  detected  {CONFIG.as_posix()}"


def print_install(host: str, config: dict | None = None) -> str:
    shown = config or {"port": "<port>", "token": "<token>", "grep": False}
    if host == "claude":
        return (".claude/settings.local.json (local, not committed), the \"hooks\" key:\n"
                + json.dumps({"hooks": claude_entries(shown)}, indent=2) + "\n")
    if host == "opencode":
        return ".opencode/plugins/dx-hooks.js:\n" + OPENCODE_PLUGIN
    raise DxError("host must be claude or opencode")


def _exclude_locally(root: Path, rel: str) -> None:
    """Keep a file with the token out of git, without changing any committed file (.git/info/exclude)."""
    gdir = git_dir(root)
    if gdir is None:
        return
    base = gdir
    commondir = gdir / "commondir"
    if commondir.is_file():
        try:
            raw = commondir.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                target = Path(raw)
                resolved = (target if target.is_absolute() else gdir / target).resolve()
                gdir_res = gdir.resolve()
                if (resolved.is_dir() and resolved.name == ".git"
                        and gdir_res != resolved and gdir_res.is_relative_to(resolved)):
                    base = resolved
        except (OSError, ValueError):
            pass
    exclude = base / "info" / "exclude"
    try:
        current = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
    except OSError:
        return
    if rel not in current.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8", newline="\n") as f:
            f.write(("" if current.endswith("\n") or not current else "\n") + rel + "\n")


def check_claude_settings(current) -> None:
    """Refuse a settings shape dx would have to guess about, before anything is written."""
    if not isinstance(current, dict):
        raise DxError(".claude/settings.local.json is not a JSON object; nothing was changed")
    hooks = current.get("hooks", {})
    if not isinstance(hooks, dict):
        raise DxError(".claude/settings.local.json: hooks is not an object; nothing was changed")
    for event in ("PreToolUse", "PostToolUse", "SessionStart"):
        if not isinstance(hooks.get(event, []), list):
            raise DxError(f".claude/settings.local.json: hooks.{event} is not a list; nothing was changed")


def install(host: str, root: Path, grep: bool = False, *, read_guard: bool | None = None) -> list[str]:
    root = root.resolve()
    if host not in ("claude", "opencode"):
        raise DxError("host must be claude or opencode")
    if host == "claude":
        settings = root / ".claude" / "settings.local.json"
        current: dict = {}
        if settings.is_file():
            try:
                current = json.loads(settings.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise DxError(".claude/settings.local.json is not valid JSON; fix it first, nothing was changed") from None
            check_claude_settings(current)
    target = (root / ".claude" / "settings.local.json" if host == "claude"
              else root / ".opencode" / "plugins" / "dx-hooks.js")
    if target.is_file() and not os.access(target, os.W_OK):  # before the token in .dixit/hooks.json changes
        raise DxError(f"{target.relative_to(root).as_posix()}: cannot be written; remove its read-only attribute "
                      "(or close the program using it) and run dx hooks install again; nothing was changed")
    config = ensure_config(root, grep, read_guard=read_guard)
    wrote = [CONFIG.as_posix()]
    if host == "claude":
        hooks = current.setdefault("hooks", {})
        for event in ("PreToolUse", "PostToolUse", "SessionStart"):
            kept = [e for e in hooks.get(event) or [] if not _is_ours(e)]
            hooks[event] = kept + claude_entries(config)[event]
        settings.parent.mkdir(parents=True, exist_ok=True)
        from .common import replace_file

        try:
            replace_file(settings, (json.dumps(current, indent=2) + "\n").encode("utf-8"))
        except OSError as e:
            raise DxError(f".claude/settings.local.json: cannot be written ({e.strerror or e}); remove its "
                          "read-only attribute (or close the program using it) and run dx hooks install again") from None
        _exclude_locally(root, ".claude/settings.local.json")
        wrote.append(".claude/settings.local.json")
    else:
        plugin = root / ".opencode" / "plugins" / "dx-hooks.js"
        plugin.parent.mkdir(parents=True, exist_ok=True)
        from .common import replace_file

        try:
            replace_file(plugin, OPENCODE_PLUGIN.encode("utf-8"))
        except OSError as e:
            raise DxError(f".opencode/plugins/dx-hooks.js: cannot be written ({e.strerror or e}); remove its "
                          "read-only attribute (or close the program using it) and run dx hooks install again") from None
        wrote.append(".opencode/plugins/dx-hooks.js")
    return wrote
