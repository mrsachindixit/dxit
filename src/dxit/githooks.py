"""Opt-in git hooks (post-commit, post-checkout, post-merge) for detached background cache refresh.

Nothing here runs an always-on daemon or timer. When the developer opts in via ``dx hooks git-install``,
git invokes ``dx hooks refresh --background``, which spawns a detached, lockfile-guarded child process
that incrementally refreshes ``.dixit/`` caches (symbol indexes, numstat history, and per-file insights
metrics). Query-time freshness checks remain authoritative.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .common import DxError, GitUnavailable, dixit_folder, git_dir, replace_file, run_git

GIT_HOOK_NAMES = ("post-commit", "post-checkout", "post-merge")
BLOCK_BEGIN = "# >>> dx-refresh >>>"
BLOCK_END = "# <<< dx-refresh <<<"
LOCK_FILE = "refresh.lock"
STATE_FILE = "refresh.json"
LOCK_STALE_SECONDS = 1800


def _hooks_dir(root: Path) -> Path:
    gdir = git_dir(root)
    if gdir is None:
        raise DxError(f"not a git repository: {root.name}")
    commondir = gdir / "commondir"
    if commondir.is_file():
        try:
            raw = commondir.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                target = Path(raw)
                resolved = (target if target.is_absolute() else gdir / target).resolve()
                gdir_res = gdir.resolve()
                # Security: only follow commondir for a real linked worktree/submodule whose
                # commondir is a strict ancestor `.git` directory containing `gdir`.
                if (resolved.is_dir() and resolved.name == ".git"
                        and gdir_res != resolved and gdir_res.is_relative_to(resolved)):
                    return resolved / "hooks"
        except (OSError, ValueError):
            pass
    return gdir / "hooks"


def _custom_hooks_path(root: Path) -> str | None:
    """Return configured core.hooksPath if set outside run_git's own `-c` override, without writing to it."""
    try:
        done = run_git(root, "config", "--show-scope", "--get-all", "core.hooksPath")
    except (GitUnavailable, OSError):
        return None
    if done.returncode != 0:
        return None
    found: str | None = None
    for line in done.stdout.decode("utf-8", errors="replace").splitlines():
        scope, sep, value = line.partition("\t")
        if not sep:
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            scope, value = parts
        if scope.strip() == "command":
            continue  # ignore run_git's own -c core.hooksPath=<no-hooks> safety override
        cleaned = value.strip()
        if cleaned:
            found = cleaned
    return found


def _managed_block(python_executable: str | None = None) -> str:
    exe = Path(python_executable or sys.executable).as_posix()
    quoted = shlex.quote(exe)
    return "\n".join([
        BLOCK_BEGIN,
        "# Opt-in background cache refresh installed by dx (never blocks git).",
        "if command -v dx >/dev/null 2>&1; then",
        "  dx hooks refresh --background >/dev/null 2>&1 || true",
        f"elif [ -x {quoted} ]; then",
        f"  {quoted} -m dixit hooks refresh --background >/dev/null 2>&1 || true",
        "fi",
        BLOCK_END,
    ])


def _merge_hook_text(existing: str, block: str, label: str) -> str:
    begin = existing.count(BLOCK_BEGIN)
    end = existing.count(BLOCK_END)
    if (begin, end) not in ((0, 0), (1, 1)) or (begin and existing.index(BLOCK_END) < existing.index(BLOCK_BEGIN)):
        raise DxError(f"{label}: malformed dx-refresh markers; fix the hook file first")
    if begin:
        start = existing.index(BLOCK_BEGIN)
        finish = existing.index(BLOCK_END, start) + len(BLOCK_END)
        rest = existing[finish:]
        return existing[:start] + block + (rest if rest.startswith("\n") else "\n" + rest)
    if not existing.strip():
        return f"#!/bin/sh\n\n{block}\n"
    text = existing if existing.endswith("\n") else existing + "\n"
    return f"{text}\n{block}\n"


def _strip_hook_text(existing: str, label: str) -> tuple[str, bool]:
    """Remove the managed block. Returns ``(new_text, changed)``."""
    begin = existing.count(BLOCK_BEGIN)
    end = existing.count(BLOCK_END)
    if (begin, end) == (0, 0):
        return existing, False
    if (begin, end) != (1, 1) or existing.index(BLOCK_END) < existing.index(BLOCK_BEGIN):
        raise DxError(f"{label}: malformed dx-refresh markers; fix the hook file first")
    start = existing.index(BLOCK_BEGIN)
    finish = existing.index(BLOCK_END, start) + len(BLOCK_END)
    before = existing[:start].rstrip("\n")
    after = existing[finish:].lstrip("\n")
    if before and after:
        return f"{before}\n\n{after}", True
    if before:
        return f"{before}\n", True
    if after:
        return after, True
    return "", True


def _is_empty_shell_stub(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return not lines or lines == ["#!/bin/sh"]


def _display_hook_path(root: Path, hook: Path) -> str:
    try:
        return hook.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return f".git/hooks/{hook.name}"


def install_git_hooks(root: Path, *, python_executable: str | None = None) -> tuple[list[str], list[str]]:
    """Install opt-in refresh hooks; preserves existing user hooks. Returns ``(written, notes)``."""
    root = Path(root).resolve()
    hooks = _hooks_dir(root)
    hooks.mkdir(parents=True, exist_ok=True)
    block = _managed_block(python_executable)
    written: list[str] = []
    for name in GIT_HOOK_NAMES:
        target = hooks / name
        label = _display_hook_path(root, target)
        existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
        updated = _merge_hook_text(existing, block, label)
        replace_file(target, updated.encode("utf-8"))
        try:
            mode = target.stat().st_mode
            target.chmod(mode | 0o755)
        except OSError:
            pass
        written.append(label)
    notes: list[str] = []
    custom = _custom_hooks_path(root)
    if custom:
        notes.append(
            f"note: core.hooksPath is set ({custom}); git ignores .git/hooks unless your hooks invoke "
            "'dx hooks refresh --background'"
        )
    return written, notes


def uninstall_git_hooks(root: Path) -> tuple[list[str], list[str]]:
    """Remove dx-managed blocks from git hooks. Returns ``(changed_files, removed_files)``."""
    root = Path(root).resolve()
    hooks = _hooks_dir(root)
    changed: list[str] = []
    removed: list[str] = []
    for name in GIT_HOOK_NAMES:
        target = hooks / name
        if not target.is_file():
            continue
        label = _display_hook_path(root, target)
        existing = target.read_text(encoding="utf-8", errors="replace")
        updated, modified = _strip_hook_text(existing, label)
        if not modified:
            continue
        if _is_empty_shell_stub(updated):
            target.unlink(missing_ok=True)
            removed.append(label)
        else:
            replace_file(target, updated.encode("utf-8"))
            changed.append(label)
    return changed, removed


def hook_install_info(root: Path) -> dict:
    """Inspect opt-in hook installation and latest background refresh state."""
    root = Path(root).resolve()
    hooks = _hooks_dir(root)
    entries: dict[str, str] = {}
    for name in GIT_HOOK_NAMES:
        target = hooks / name
        if not target.is_file():
            entries[name] = "not installed"
            continue
        text = target.read_text(encoding="utf-8", errors="replace")
        entries[name] = "installed" if BLOCK_BEGIN in text and BLOCK_END in text else "other hook (dx not installed)"
    lock = root / ".dixit" / LOCK_FILE
    lock_active = lock.is_file() and not _is_lock_stale(lock)
    last_refresh = None
    state_path = root / ".dixit" / STATE_FILE
    if state_path.is_file():
        try:
            last_refresh = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last_refresh = None
    return {
        "hooks": entries,
        "custom_hooks_path": _custom_hooks_path(root),
        "lock_active": lock_active,
        "last_refresh": last_refresh,
    }


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_lock_stale(lock_path: Path, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    try:
        stat = lock_path.stat()
    except OSError:
        return True
    if now - stat.st_mtime > LOCK_STALE_SECONDS:
        return True
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
        pid = payload.get("pid")
    except (OSError, ValueError):
        return (now - stat.st_mtime) > 30
    if isinstance(pid, int):
        return not _pid_alive(pid)
    return True


def _acquire_lock(lock_path: Path) -> bool:
    """Acquire an exclusive lockfile atomically; reclaims stale locks left by dead processes."""
    payload = (json.dumps({"pid": os.getpid(), "started": time.time()}) + "\n").encode("utf-8")
    for _attempt in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if not _is_lock_stale(lock_path):
                return False
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                return False
            continue
        except OSError:
            return False
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        return True
    return False


def spawn_background_refresh(root: Path) -> bool:
    """Spawn a detached child process to refresh ``.dixit/`` caches. Returns False if already locked."""
    root = Path(root).resolve()
    folder = dixit_folder(root)
    lock_path = folder / LOCK_FILE
    if lock_path.is_file() and not _is_lock_stale(lock_path):
        return False
    cmd = [sys.executable, "-m", "dxit", "hooks", "refresh", "--root", str(root)]
    kwargs: dict = {
        "cwd": str(root),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)
    return True


def refresh_caches(root: Path) -> dict:
    """Incrementally refresh ``.dixit/`` caches under an exclusive lockfile. Never raises on misses."""
    root = Path(root).resolve()
    started = time.perf_counter()
    folder = dixit_folder(root)
    lock_path = folder / LOCK_FILE
    if not _acquire_lock(lock_path):
        return {"skipped": True, "reason": "already running", "seconds": 0.0}
    summary: dict = {"skipped": False}
    try:
        from .githistory import load_numstat_history
        from .insights.data import _source_metrics, list_repository_files
        from .pyindex import db_path as py_db_path, open_py_index
        from .symindex import db_path as java_db_path, open_index

        paths = list_repository_files(root)
        has_java = any(p.endswith(".java") for p in paths) or java_db_path(root).is_file()
        has_python = any(p.endswith(".py") for p in paths) or py_db_path(root).is_file()

        if has_java:
            try:
                with open_index(root) as idx:
                    st = idx.refresh()
                summary["java"] = {"origin": st.origin, "files": st.files, "changed": st.changed}
            except Exception:
                summary["java"] = {"origin": "error"}

        if has_python:
            try:
                with open_py_index(root) as idx:
                    st = idx.refresh()
                summary["python"] = {"origin": st.origin, "files": st.files, "changed": st.changed}
            except Exception:
                summary["python"] = {"origin": "error"}

        if git_dir(root) is not None:
            try:
                commits, origin, _shallow, _capped = load_numstat_history(root)
                summary["history"] = {"origin": origin, "commits": len(commits)}
            except Exception:
                summary["history"] = {"origin": "error"}

        try:
            cache_stats: dict = {}
            _source_metrics(root, paths, writable=True, cache_stats=cache_stats)
            summary["metrics"] = {"hits": cache_stats.get("hits", 0), "misses": cache_stats.get("misses", 0)}
        except Exception:
            summary["metrics"] = {"origin": "error"}

        elapsed = round(time.perf_counter() - started, 3)
        summary["seconds"] = elapsed
        summary["refreshed_at"] = datetime.now(timezone.utc).isoformat()
        try:
            replace_file(folder / STATE_FILE, (json.dumps(summary, indent=2) + "\n").encode("utf-8"))
        except OSError:
            pass
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
    return summary
