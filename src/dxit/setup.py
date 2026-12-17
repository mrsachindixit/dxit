"""`dx setup`: configure an agent host for dx in this project (zero default MCP schema tax).

By default, `dx setup` installs:
- Lightweight on-demand slash commands / prompt files (`/dx-impact`, `/dx-brief`) with zero idle per-turn schema tax;
- A short 5-line `<!-- dx:begin -->` note in `CLAUDE.md` (Claude Code) or `AGENTS.md` (OpenCode / Copilot CLI) so the
  agent knows `dx` is installed (skip with `--no-note`);
- Silent-when-clean local hooks for Claude Code and OpenCode (syntax errors, changed public signature blast radius,
  >=60% hidden git coupling, and silent Bash `dx digest` rewrite for allow-listed build/test commands; `Read` and
  shell-reader guards stay off by default).

Always-on MCP server configuration (`.mcp.json` / `opencode.json`) is intentionally OFF by default so idle turns
pay zero MCP tool-schema overhead; pass `--mcp` to opt in.

Every JSON/markdown file is merged, never replaced: other servers, settings and text stay. Invalid JSON is refused
before anything is written. `--dry-run` prints what would change and writes nothing.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .common import DxError

NOTE_BEGIN = "<!-- dx:begin -->"
NOTE_END = "<!-- dx:end -->"
NOTE = """`dx` provides local semantic and evolutionary codebase intelligence where plain text search is blind:
run `dx impact` / `dx brief` for blast radius (changed public signatures, exact bytecode callers and implementers,
local and cross-repo dependents, version skew, >=60% hidden git coupling, affected tests), `dx insights review`
or `dx insights coupling FILE` for history/co-change risk, and `dx callers` / `dx implementers` / `dx dependents --classes`
for exact graph queries. Every answer starts with a `#` header stating its precision (`exact`, `import-resolved`, `syntax`, `git`)."""
COPILOT_NOTE = NOTE

MCP_OFF_NOTE = ("note: dx mcp is intentionally off by default (zero idle per-turn schema tax); "
                "pass --mcp if you want always-on MCP tools.")

IMPACT_SKILL = """---
description: Run dx impact to check blast radius (callers, implementers, cross-repo dependents, >=60% git coupling, affected tests)
---

Run `dx impact $ARGUMENTS` in the repository root and summarize the semantic and evolutionary blast radius:
- Changed public signatures and exact bytecode callers / implementers (when compiled classes exist)
- Local and cross-repo downstream dependents and any version skew
- Strongly coupled files (>=60% co-change) missing from the diff
- Affected tests to run first
"""

BRIEF_SKILL = """---
description: Run dx brief for a compact semantic and evolutionary change-impact brief
---

Run `dx brief $ARGUMENTS` in the repository root (or `dx insights review` for hotspot and ownership risk) and highlight
only actionable blast-radius risks, missing coupled files, and tests to run.
"""

SKILL_FILES = {
    "claude": (
        (".claude/commands/dx-impact.md", IMPACT_SKILL),
        (".claude/commands/dx-brief.md", BRIEF_SKILL),
    ),
    "opencode": (
        (".opencode/commands/dx-impact.md", IMPACT_SKILL),
        (".opencode/commands/dx-brief.md", BRIEF_SKILL),
    ),
    "copilot": (
        (".github/prompts/dx-impact.prompt.md", IMPACT_SKILL),
        (".github/prompts/dx-brief.prompt.md", BRIEF_SKILL),
    ),
}

CLAUDE_SERVER = {"type": "stdio", "command": "dx", "args": ["mcp", "--hooks", "--root", "${CLAUDE_PROJECT_DIR:-.}"],
                 "alwaysLoad": True}
OPENCODE_SERVER = {"type": "local", "command": ["dx", "mcp", "--hooks"], "enabled": True}
COPILOT_SERVER = {"type": "local", "command": "dx", "args": ["mcp", "--tools", "small"],
                  "tools": ["brief", "callers", "implementers", "digest"]}


def _read_json(path: Path, label: str) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise DxError(f"{label} is not valid JSON; fix it first, nothing was changed") from None
    if not isinstance(data, dict):
        raise DxError(f"{label} has an unexpected shape; nothing was changed")
    return data


def _json_text(data: dict) -> str:
    return json.dumps(data, indent=2) + "\n"


def _with_note(text: str, name: str, note: str = NOTE) -> str:
    block = f"{NOTE_BEGIN}\n{note}\n{NOTE_END}\n"
    begin, finish = text.count(NOTE_BEGIN), text.count(NOTE_END)
    if (begin, finish) not in ((0, 0), (1, 1)) or (begin and text.index(NOTE_END) < text.index(NOTE_BEGIN)):
        raise DxError(f"{name}: the dx note markers are not one begin followed by one end; fix them, nothing was changed")
    if begin:
        start = text.index(NOTE_BEGIN)
        end = text.index(NOTE_END, start) + len(NOTE_END)
        rest = text[end:]
        return text[:start] + block.rstrip("\n") + (rest if rest.startswith("\n") else "\n" + rest)
    if text and not text.endswith("\n"):
        text += "\n"
    return text + ("\n" if text else "") + block


def _refuse_unwritable(root: Path, rels) -> None:
    """Refuse before any write when a file setup would replace is read-only or cannot be opened for
    writing (a lock). The file is never changed, and nothing is written first."""
    for rel in dict.fromkeys(rels):
        path = root / rel
        if not path.is_file():
            continue
        if not os.access(path, os.W_OK):
            raise DxError(f"{rel}: cannot be written; remove its read-only attribute (or close the program "
                          "using it) and run dx setup again; nothing was changed")
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError as e:
            raise DxError(f"{rel}: cannot be written ({e.strerror or e}); close the program using it and run "
                          "dx setup again; nothing was changed") from None
        else:
            os.close(fd)


def _write_file(root: Path, rel: str, data: bytes) -> None:
    """Write one planned file, naming it in a one-line DxError when it cannot be replaced."""
    from .common import replace_file

    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        replace_file(path, data)
    except OSError as e:
        raise DxError(f"{rel}: cannot be written ({e.strerror or e}); remove its read-only attribute (or close "
                      "the program using it) and run dx setup again") from None


def _snapshot(root: Path, rels) -> dict[str, bytes | None]:
    """The current bytes of each file setup may write (None: the file does not exist yet)."""
    saved: dict[str, bytes | None] = {}
    for rel in dict.fromkeys(rels):
        path = root / rel
        try:
            saved[rel] = path.read_bytes() if path.is_file() else None
        except OSError:
            continue  # unreadable: never touched on the way back (it was refused before any write anyway)
    return saved


def _restore(root: Path, saved: dict[str, bytes | None]) -> list[str]:
    """Put every file back as it was before setup started; returns those that could not be restored."""
    from .common import replace_file

    failed = []
    for rel, data in saved.items():
        path = root / rel
        try:
            if data is None:
                path.unlink(missing_ok=True)
            elif not path.is_file() or path.read_bytes() != data:
                replace_file(path, data)
        except OSError:
            failed.append(rel)
    return failed


def plan(host: str, root: Path, hooks: bool, note: bool, *, mcp: bool = False,
         skills: bool = True) -> list[tuple[str, str]]:
    """The files setup writes, as (path relative to root, new text). Raises DxError before any write."""
    root = root.resolve()
    changes: list[tuple[str, str]] = []
    if host == "claude":
        if mcp:
            mcp_doc = _read_json(root / ".mcp.json", ".mcp.json")
            servers = mcp_doc.setdefault("mcpServers", {})
            if not isinstance(servers, dict):
                raise DxError(".mcp.json: mcpServers is not an object; nothing was changed")
            if servers.get("dx") == COPILOT_SERVER:
                raise DxError(".mcp.json has the dx server for Copilot CLI; Copilot and Claude Code both read this file, "
                              "so keep one: remove that entry and rerun; nothing was changed")
            servers["dx"] = dict(CLAUDE_SERVER, args=list(CLAUDE_SERVER["args"]))
            changes.append((".mcp.json", _json_text(mcp_doc)))
        if skills:
            changes.extend(SKILL_FILES["claude"])
        if note:
            path = root / "CLAUDE.md"
            changes.append(("CLAUDE.md", _with_note(path.read_text(encoding="utf-8") if path.is_file() else "", "CLAUDE.md")))
    elif host == "opencode":
        if mcp:
            if (root / "opencode.jsonc").is_file():
                raise DxError("opencode.jsonc exists; add the dx server to it by hand (dx setup --host opencode --mcp --dry-run "
                              "shows the entry); nothing was changed")
            config = _read_json(root / "opencode.json", "opencode.json")
            config.setdefault("$schema", "https://opencode.ai/config.json")
            servers = config.setdefault("mcp", {})
            if not isinstance(servers, dict):
                raise DxError("opencode.json: mcp is not an object; nothing was changed")
            servers["dx"] = dict(OPENCODE_SERVER, command=list(OPENCODE_SERVER["command"]))
            changes.append(("opencode.json", _json_text(config)))
        if skills:
            changes.extend(SKILL_FILES["opencode"])
        if note:
            path = root / "AGENTS.md"
            changes.append(("AGENTS.md", _with_note(path.read_text(encoding="utf-8") if path.is_file() else "", "AGENTS.md")))
    elif host == "copilot":
        if mcp:
            mcp_doc = _read_json(root / ".mcp.json", ".mcp.json")
            servers = mcp_doc.setdefault("mcpServers", {})
            if not isinstance(servers, dict):
                raise DxError(".mcp.json: mcpServers is not an object; nothing was changed")
            if servers.get("dx") is not None and servers["dx"] != COPILOT_SERVER:
                raise DxError(".mcp.json already has a dx server for another host; Copilot and Claude Code both read "
                              "this file, so keep one: use `dx setup --host claude --mcp` (Copilot then needs "
                              "--additional-mcp-config) or remove the entry and rerun; nothing was changed")
            servers["dx"] = dict(COPILOT_SERVER, args=list(COPILOT_SERVER["args"]), tools=list(COPILOT_SERVER["tools"]))
            changes.append((".mcp.json", _json_text(mcp_doc)))
        if skills:
            changes.extend(SKILL_FILES["copilot"])
        if note:
            path = root / "AGENTS.md"
            changes.append(("AGENTS.md", _with_note(path.read_text(encoding="utf-8") if path.is_file() else "",
                                                    "AGENTS.md", COPILOT_NOTE)))
    else:
        raise DxError("host must be claude, opencode or copilot")
    return changes


def _approve_claude_server(root: Path) -> str:
    """enabledMcpjsonServers in the local, untracked settings file, so dx is not held at an approval prompt."""
    path = root / ".claude" / "settings.local.json"
    data = _read_json(path, ".claude/settings.local.json")
    approved = data.setdefault("enabledMcpjsonServers", [])
    if not isinstance(approved, list):
        raise DxError(".claude/settings.local.json: enabledMcpjsonServers is not a list; nothing was changed")
    if "dx" not in approved:
        approved.append("dx")
    _write_file(root, ".claude/settings.local.json", _json_text(data).encode("utf-8"))
    return ".claude/settings.local.json"


def run_setup(host: str, root: Path, hooks: bool = True, note: bool = True, grep: bool = False,
              dry_run: bool = False, *, mcp: bool = False, skills: bool = True) -> str:
    from . import hooks as hooks_module

    root = root.resolve()
    if host == "copilot":  # Copilot CLI has no hooks; --no-hooks is implied
        hooks = False
    changes = plan(host, root, hooks, note, mcp=mcp, skills=skills)
    if host == "claude" and (hooks or mcp):
        local_data = _read_json(root / ".claude" / "settings.local.json", ".claude/settings.local.json")
        if hooks:
            hooks_module.check_claude_settings(local_data)
        if mcp and not isinstance(local_data.get("enabledMcpjsonServers", []), list):
            raise DxError(".claude/settings.local.json: enabledMcpjsonServers is not a list; nothing was changed")
    lines = [f"# {root.name}  setup {host}  detected  {'dry run' if dry_run else 'written'}"]
    if dry_run:
        for rel, text in changes:
            lines.append(f"would write {rel}:")
            lines.extend("  " + line for line in text.rstrip("\n").splitlines())
        if hooks:
            lines.append(f"would install silent-when-clean hooks (dx hooks install --host {host}{' --grep' if grep else ''})")
        if host == "claude" and mcp:
            lines.append("would approve the dx server in .claude/settings.local.json (enabledMcpjsonServers)")
        if not mcp:
            lines.append(MCP_OFF_NOTE)
        return "\n".join(lines)

    targets = [rel for rel, _text in changes]
    if host == "claude" and mcp:
        targets.append(".claude/settings.local.json")
    if hooks:
        targets.append(".dixit/hooks.json")
        targets.append(".claude/settings.local.json" if host == "claude" else ".opencode/plugins/dx-hooks.js")
    _refuse_unwritable(root, targets)

    originals = _snapshot(root, targets)
    try:
        for rel, text in changes:
            _write_file(root, rel, text.encode("utf-8"))
            lines.append(f"wrote {rel}")
        if hooks:
            try:
                installed = hooks_module.install(host, root, grep=grep)
            except OSError as e:
                raise DxError(f"cannot write the hook files ({e.strerror or e}); fix their permissions and run "
                              "dx setup again") from None
            for rel in installed:
                lines.append(f"wrote {rel}")
        if host == "claude" and mcp:
            rel = _approve_claude_server(root)
            if f"wrote {rel}" not in lines:
                lines.append(f"wrote {rel}")
            hooks_module._exclude_locally(root, ".claude/settings.local.json")
    except BaseException as e:
        failed = _restore(root, originals)
        if isinstance(e, DxError):
            suffix = ("; the files written before it were put back" if not failed else
                      "; could not put back " + ", ".join(failed) + " (restore them from git or a backup)")
            raise DxError(str(e).removesuffix("; nothing was changed") + suffix) from None
        raise
    if not mcp:
        lines.append(MCP_OFF_NOTE)
    if shutil.which("dx") is None:
        lines.append("note: dx is not on PATH, and the host starts it by that name; install it with "
                     "uv tool install --editable <dxit checkout>")
    if host == "copilot":
        if mcp:
            lines.append("then start copilot in this folder and trust it when asked (or add the folder to \"trustedFolders\" in "
                         "~/.copilot/config.json); Copilot skips .mcp.json in a folder it does not trust")
            lines.append("undo: remove the dx entry from .mcp.json, the dx note from AGENTS.md, and .github/prompts/dx-*.prompt.md")
        else:
            lines.append("then run `dx impact` / `dx brief` / `dx insights review` or invoke the dx prompt files in Copilot")
            lines.append("undo: remove the dx note from AGENTS.md and .github/prompts/dx-*.prompt.md")
    else:
        host_label = "Claude Code" if host == "claude" else "OpenCode"
        if mcp:
            lines.append(f"then restart {host_label} in this folder; the dx MCP server and hooks load with it")
        elif hooks:
            lines.append(f"then start `dx hooks serve` and restart {host_label} in this folder; "
                         "silent-when-clean hooks and /dx-impact, /dx-brief commands are ready")
        else:
            lines.append(f"then restart {host_label} in this folder; /dx-impact and /dx-brief commands are ready")
        lines.append("undo: remove the dx entries from the files above" + (", and .dixit/hooks.json" if hooks else ""))
    return "\n".join(lines)
