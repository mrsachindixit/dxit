"""Text rendering for insights views that do not have a legacy command."""

from __future__ import annotations

from pathlib import Path

from ..common import DxError, find_root
from .data import build_facts, relative_path


def _root_and_scope(path: str | None, *, must_exist: bool = True) -> tuple[Path, str]:
    root = find_root(path, explicit=True, must_exist=must_exist)
    if path is None:
        return root, ""
    resolved = Path(path).resolve()
    try:
        rel = resolved.relative_to(root).as_posix()
    except ValueError:
        raise DxError(f"not inside the repository {root.name}: {path}") from None
    if must_exist and not resolved.exists():
        raise DxError(f"no such path in the repository: {path}")
    return root, "" if rel == "." else rel


def _notes(facts: dict) -> list[str]:
    return [f"note: {note}" for note in facts["notes"]]


def coupling_text(
    path: str | None, *, top: int = 50, since: str | None = None
) -> str:
    root, scope = _root_and_scope(path, must_exist=False) if path else (find_root(None), "")
    if scope and Path(path).is_dir():  # type: ignore[arg-type]
        raise DxError(f"{scope} is a folder; dx insights coupling takes a file")
    facts = build_facts(root, since=since, top=None)
    rows = facts["coupling"]
    if scope:
        rows = [row for row in rows if scope in (relative_path(facts, row["a"]), relative_path(facts, row["b"]))]
    origin = facts["history"]["origin"]
    git = "git shallow" if facts["history"]["shallow"] else "git"
    suffix = f" for {scope}" if scope else ""
    out = [f"# {root.name}  coupling  top {min(top, len(rows))} of {len(rows)} pair(s){suffix}  {git}  {origin}"]
    out += _notes(facts)
    for row in rows[:top]:
        a = relative_path(facts, row["a"])
        b = relative_path(facts, row["b"])
        out.append(f"{row['shared']}  {row['degree']:.0%}  {a}  {b}  {row['label']}")
    return "\n".join(out) + "\n"


def knowledge_text(
    path: str | None,
    *,
    top: int = 50,
    since: str | None = None,
    no_names: bool = False,
    inactive_days: int = 180,
) -> str:
    root, scope = _root_and_scope(path) if path else (find_root(None), "")
    facts = build_facts(root, since=since, top=None, no_names=no_names, inactive_days=inactive_days)
    rows = facts["knowledge"]["files"]
    is_file = bool(scope and (root / scope).is_file())
    if is_file:
        rows = [row for row in rows if relative_path(facts, row["path"]) == scope]
    elif scope:
        rows = [row for row in rows if relative_path(facts, row["path"]).startswith(scope.rstrip("/") + "/")]
    rows.sort(key=lambda row: (not row["knowledge_loss"], row["path"]))
    loss = sum(row["knowledge_loss"] for row in rows)
    origin = facts["history"]["origin"]
    git = "git shallow" if facts["history"]["shallow"] else "git"
    suffix = f" under {scope}" if scope and not is_file else (f" for {scope}" if scope else "")
    out = [f"# {root.name}  knowledge  top {min(top, len(rows))} of {len(rows)} file(s){suffix}  "
           f"{loss} knowledge loss  {git}  {origin}"]
    out += _notes(facts)
    if not is_file:
        for folder in facts["knowledge"]["folders"]:
            rel = relative_path(facts, folder["path"])
            if scope and rel != scope and not rel.startswith(scope.rstrip("/") + "/"):
                continue
            label = folder.get("label", rel)
            out.append(f"folder  {label}  {folder['files']} file(s)  {folder['main_author']}  "
                       f"{folder['share']:.0%}  bus factor {folder['bus_factor']}  "
                       f"knowledge loss {folder['knowledge_loss_files']} file(s)")
    for row in rows[:top]:
        rel = relative_path(facts, row["path"])
        status = "knowledge loss" if row["knowledge_loss"] else "active"
        out.append(f"{rel}  {row['main_author']}  {row['share']:.0%}  {status}")
    return "\n".join(out) + "\n"
