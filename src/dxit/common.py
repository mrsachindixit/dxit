"""Helpers shared by dx command modules."""

from __future__ import annotations

import os
from pathlib import Path

from .model import Outline


class DxError(Exception):
    """A user-facing error: the CLI prints it as `dx: <message>` and exits 1."""


# --- programs dx runs -------------------------------------------------------
#
# A repository must never decide which program dx runs or with which options. Every program
# is looked up here: only absolute PATH entries are searched (never the current folder, which
# Windows would otherwise search first), and a file inside the repository root or inside the
# folder dx was started in is refused wherever it was found.

# Options for every git call: no fsmonitor hook and no signature check (gpg), whatever the
# repository's own .git/config says, and no bare repository found by looking around (a folder
# whose own files are HEAD, config, objects/ and refs/ is not taken for a repository).
# No transport either: dx needs no network, and a fetch (such as a partial clone's lazy fetch of a
# missing object) would run programs the repository's config names (uploadpack, sshCommand, ...).
GIT_SAFE_OPTIONS = ("-c", "core.fsmonitor=false", "-c", "log.showSignature=false",
                    "-c", "safe.bareRepository=explicit", "-c", "protocol.allow=never")


class GitUnavailable(Exception):
    """git was not started: the root has no `.git`, or no git that dx may run was found."""


def _has_git_dir(root: Path) -> bool:
    """`<root>/.git` is a folder, or a `.git` file whose `gitdir:` points outside the root to a
    folder under `.git/worktrees/` or `.git/modules/` (the shapes git creates for a linked worktree
    and a submodule). Any other `.git` file (pointing into the tree, or to a sibling folder, as an
    archive could deliver one) counts as no git at all."""
    return git_dir(Path(root)) is not None


def git_dir(root: Path) -> Path | None:
    """The git directory of `root` under the rule of `_has_git_dir`: `<root>/.git` when it is a
    folder, the folder a linked worktree's or submodule's `.git` file names, else None."""
    dot = Path(root) / ".git"
    if dot.is_dir():
        return dot
    if not dot.is_file():
        return None
    try:
        first = (dot.read_text(encoding="utf-8", errors="replace").splitlines() or [""])[0]
    except OSError:
        return None
    if not first.startswith("gitdir:"):
        return None
    written = first[len("gitdir:"):].strip()
    if not written:
        return None
    target = Path(written)
    try:
        target = (target if target.is_absolute() else Path(root) / target).resolve()
        if target.is_relative_to(Path(root).resolve()):
            return None
    except (OSError, ValueError):
        return None
    parts = [p.lower() if os.name == "nt" else p for p in target.parts]
    if any(parts[i] == ".git" and parts[i + 1] in ("worktrees", "modules") and i + 2 < len(parts)
           for i in range(len(parts) - 1)):
        return target
    return None


def _no_hooks_folder() -> Path:
    """An empty folder in dx's per-user cache, given to git as core.hooksPath so no hook runs."""
    folder = user_cache_dir() / "no-hooks"
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # a folder that does not exist holds no hooks either
    return folder


ALLOWED_GIT_SUBCOMMANDS = frozenset({
    "rev-parse", "ls-files", "ls-tree", "log", "cat-file", "config", "diff",
})


def _git_subcommand(args: tuple[str, ...]) -> str | None:
    """Return the git subcommand from `args`, skipping leading `-c <k=v>` option pairs."""
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "-c":
            i += 2
            continue
        if tok.startswith("-"):
            return None
        return tok
    return None


def run_git(root: Path, *args: str, timeout: float | None = None, input: bytes | None = None):
    """Run git in `root` and return the subprocess.CompletedProcess (stdout and stderr as bytes).

    The one place dx starts git. It runs only when `_has_git_dir(root)`, with the git that
    `find_program` accepts, a runtime-enforced subcommand allow-list (`ALLOWED_GIT_SUBCOMMANDS`),
    `--no-optional-locks`, GIT_SAFE_OPTIONS and an empty core.hooksPath, GIT_NO_LAZY_FETCH=1,
    no shell and no prompt. Raises GitUnavailable otherwise; OSError and subprocess errors pass
    through. Callers run only commands that read no working-tree content through git and write no
    index (see tests/test_git_guard.py for the static audit too); the one exception is the
    `git diff` hook, which runs `diff` with an allow-listed command and validated arguments
    (see dxit.hooks)."""
    import subprocess

    root = Path(root)
    if not _has_git_dir(root):
        raise GitUnavailable(f"not a git repository: {root.name}")
    exe = find_program("git", root)
    if exe is None:
        raise GitUnavailable("git not found on PATH")
    sub = _git_subcommand(args)
    if sub not in ALLOWED_GIT_SUBCOMMANDS:
        raise GitUnavailable(f"disallowed git subcommand: {sub!r}")
    command = [exe, "--no-optional-locks", *GIT_SAFE_OPTIONS, "-c", f"core.hooksPath={_no_hooks_folder()}", *args]
    # GIT_NO_LAZY_FETCH: a missing object in a partial clone is an error, never a fetch.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}
    if input is None:
        return subprocess.run(command, cwd=root, capture_output=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, env=env)
    return subprocess.run(command, cwd=root, capture_output=True, timeout=timeout,
                          input=input, env=env)


def user_cache_dir() -> Path:
    """dx's per-user cache folder: %LOCALAPPDATA%\\dixit on Windows, $XDG_CACHE_HOME/dixit or
    ~/.cache/dixit elsewhere."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "")
        if not base or not Path(base).is_absolute():
            base = str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_CACHE_HOME", "")
        if not base or not Path(base).is_absolute():
            base = str(Path.home() / ".cache")
    return Path(base) / "dixit"


def _inside(path: Path, folder: Path) -> bool:
    try:
        return path.is_relative_to(folder)
    except (OSError, ValueError):
        return False


def _same_name(a: str, b: str) -> bool:
    return a.lower() == b.lower() if os.name == "nt" else a == b


def trusted_program(path: str | Path, names: tuple[str, ...], root: Path | None = None) -> bool:
    """Whether dx may run `path`: an absolute path whose file name is one of `names`, an existing
    file, and not inside `root` or the current folder (also after following links)."""
    p = Path(path)
    if not p.is_absolute() or not any(_same_name(p.name, n) for n in names):
        return False
    try:
        if not p.is_file():
            return False
        resolved = p.resolve()
        folders = [Path.cwd().resolve()] + ([Path(root).resolve()] if root is not None else [])
    except OSError:
        return False
    return not any(_inside(p, f) or _inside(resolved, f) for f in folders)


def program_names(name: str) -> tuple[str, ...]:
    """The file names `name` may have on PATH: with each PATHEXT extension on Windows."""
    if os.name != "nt":
        return (name,)
    exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e.startswith(".")]
    return tuple(name + e.lower() for e in exts)


def path_candidates(names: tuple[str, ...]) -> list[Path]:
    """Existing files with one of `names` in the absolute PATH entries, in PATH order. Relative
    entries (such as `.`) are never searched."""
    out = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or not Path(entry).is_absolute():
            continue
        for file_name in names:
            candidate = Path(entry) / file_name
            try:
                if not candidate.is_file():
                    continue
            except OSError:
                continue
            if os.name != "nt" and not os.access(candidate, os.X_OK):
                continue
            out.append(candidate)
    return out


def find_program(name: str, root: Path | None = None, names: tuple[str, ...] | None = None) -> str | None:
    """Absolute path of program `name` on PATH that `trusted_program` accepts, or None.
    `names` limits the file names accepted (default: `program_names(name)`)."""
    names = names or program_names(name)
    for candidate in path_candidates(names):
        if trusted_program(candidate, names, root):
            return str(candidate)
    return None


# --- files dx writes ---------------------------------------------------------

STALE_SECONDS = 3600  # a temporary file this old was left by a process that was killed


def dixit_folder(root: Path) -> Path:
    """`<root>/.dixit`, created with a `.gitignore` of `*` when missing. Raises OSError."""
    folder = Path(root) / ".dixit"
    folder.mkdir(exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_bytes(b"*\n")
    return folder


def _remove_stale(folder: Path, name: str) -> None:
    import glob
    import time

    try:
        for p in folder.glob(f"{glob.escape(name)}.*.tmp"):
            try:
                if time.time() - p.stat().st_mtime > STALE_SECONDS:
                    p.unlink()
            except OSError:
                pass
    except OSError:
        pass


def replace_file(target: Path, data: bytes) -> None:
    """Write `data` to `target` through `<target>.<process id>.<thread id>.tmp` in the same folder, created with
    open(..., "xb") and then moved into place. A move that Windows refuses while a reader has the
    target open is retried briefly; any other OSError is raised after the temporary file is removed.
    Temporary files of this name older than STALE_SECONDS are removed first.
    (The tempfile functions are not used: on Windows they retry without end in a folder that denies
    writing.)"""
    import threading
    import time

    target = Path(target)
    _remove_stale(target.parent, target.name)
    # The process id alone is not unique: two threads of one process (two builders) would collide.
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "xb") as f:
            f.write(data)
        for attempt in range(10):
            try:
                os.replace(tmp, target)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.02 * (attempt + 1))  # Windows says no while a reader still has it open
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def neutral_folder() -> str:
    """A folder to start a version probe in, so that no project file of the current folder (such
    as Maven's .mvn/jvm.config or a rust-toolchain file) is read by the program."""
    import tempfile

    return tempfile.gettempdir()


def find_repo_root(start: Path) -> Path | None:
    """The git root containing `start` (a file or a folder), or None.

    A path that does not exist is accepted: it is resolved against its existing ancestors.
    """
    start = start.resolve()
    for parent in (start, *start.parents):
        if (parent / ".git").exists():
            return parent
    return None


BUILD_FILES = ("pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
               "package.json", "pyproject.toml", "Cargo.toml", "go.mod")


def find_root(path: str | None = None, *, explicit: bool = False, must_exist: bool = True) -> Path:
    """The root folder of a repository-scoped command, resolved.

    Looking from `path` (a file or folder the user gave) or else from the current folder: the git
    root; otherwise the nearest folder, going up, that holds a build file (BUILD_FILES) or an
    existing `.dixit/`; otherwise, when `explicit` (the command takes a folder argument and the user
    gave one), that folder; otherwise DxError (which suggests passing a folder only when `explicit`). A `path` that does not exist is an error when
    `must_exist`, else it is looked up from its nearest existing folder (a deleted file's history)."""
    if path is None:
        start = Path.cwd().resolve()
    else:
        given = Path(path)
        if must_exist and not given.exists():
            raise DxError(f"path not found: {path}")
        start = given.resolve()
        while not start.exists() and start != start.parent:
            start = start.parent
        if start.is_file():
            start = start.parent
    git = find_repo_root(start)
    if git is not None:
        return git
    for folder in (start, *start.parents):
        if (folder / ".dixit").is_dir() or any((folder / name).is_file() for name in BUILD_FILES):
            return folder
    if explicit and path is not None:
        return start
    advice = "run it from a project folder" + (" or pass the folder" if explicit else "")
    raise DxError(f"not inside a repository (no .git and no build file above {start.as_posix()}); {advice}")


def read_inside(root: Path, rel: str) -> bytes:
    """The bytes of `root/rel`, only when that resolves to a place inside `root` (a stored path may
    hold `..`, a drive or a root, or name a link that leaves the repository); OSError otherwise."""
    path = (Path(root) / rel).resolve()
    if not path.is_relative_to(Path(root).resolve()):
        raise OSError("outside the repository")
    return path.read_bytes()


def count(n: int, word: str, plural: str | None = None) -> str:
    """`1 commit`, `3 commits`: a number with its noun in the right form."""
    return f"{n} {word if n == 1 else plural or word + 's'}"


def repo_path(root: Path, arg: str) -> str:
    """A path argument, relative to the current folder (or absolute), as a path relative to `root`
    with '/' ("" for the root itself). DxError when it lies outside the root or names nothing."""
    path = Path(arg).resolve()
    if not path.is_relative_to(root):
        raise DxError(f"not inside the repository {root.name}: {arg}")
    if not path.exists():
        raise DxError(f"no such path in the repository: {arg}")
    rel = path.relative_to(root).as_posix()
    return "" if rel == "." else rel


def under(path: str, prefix: str) -> bool:
    """Whether the repository path `path` is `prefix` or inside it ("" holds everything)."""
    return not prefix or path == prefix or path.startswith(prefix + "/")


def display_path(file: Path, given: str) -> str:
    root = find_repo_root(file)
    if root is not None:
        try:
            return file.resolve().relative_to(root).as_posix()
        except ValueError:
            pass
    return given.replace("\\", "/")


def split_lines(data: bytes) -> list[str]:
    text = data.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = [line.removesuffix("\r") for line in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def open_source(file_arg: str) -> tuple[Path, str, bytes, Outline, str]:
    """Check, read and outline a supported source file. Returns (file, shown, data, outline, origin)."""
    from .cache import load_outline  # cache imports this module, so import it late
    from .languages import language_of, supported

    file = Path(file_arg)
    shown = display_path(file, file_arg)
    if language_of(file) is None:
        raise DxError(f"unsupported file type '{file.suffix}' (only {supported()}): {shown}")
    if not file.is_file():
        raise DxError(f"file not found: {shown}")
    try:
        data = file.read_bytes()
    except OSError as e:
        raise DxError(f"cannot read {shown}: {e.strerror or e}") from None
    try:
        outline, origin = load_outline(file, data)
    except Exception as e:  # the parser or the cache failed on this file
        raise DxError(f"cannot parse {shown}: {e}") from None
    return file, shown, data, outline, origin


open_java = open_source  # the name before Python support
