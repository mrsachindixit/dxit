"""dx hooks: agent-host hooks (Claude Code, OpenCode) and opt-in git-hook background cache refresh."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common import DxError

DESCRIPTION = """Silent-when-clean intelligence hooks for agent hosts (Claude Code / OpenCode) and opt-in git-hook
background cache refresh (post-commit, post-checkout, post-merge).
`install` writes local, uncommitted files only: .dixit/hooks.json (port and token) and
.claude/settings.local.json or .opencode/plugins/dx-hooks.js.
`git-install` installs opt-in git hooks that spawn a detached, lockfile-guarded background refresh."""


def _root(args) -> Path:
    root = Path(args.root) if getattr(args, "root", None) else Path.cwd()
    if not root.is_dir():
        raise DxError(f"not a folder: {root}")
    return root.resolve()


def _run_git_hooks(args: argparse.Namespace, root: Path) -> str:
    from .. import githooks

    action = args.hooks_action
    if action == "git-install":
        written, notes = githooks.install_git_hooks(root)
        rows = [f"# {root.name}  hooks git-install  {len(written)} hook(s)  detected  written"]
        rows.extend(f"wrote {path}" for path in written)
        rows.extend(notes)
        return "\n".join(rows)
    if action == "git-uninstall":
        changed, removed = githooks.uninstall_git_hooks(root)
        rows = [f"# {root.name}  hooks git-uninstall  {len(changed) + len(removed)} hook(s)  detected  written"]
        rows.extend(f"updated {path}" for path in changed)
        rows.extend(f"removed {path}" for path in removed)
        if not changed and not removed:
            rows.append("no dx-managed git hooks found")
        return "\n".join(rows)
    if action == "git-status":
        info = githooks.hook_install_info(root)
        installed = sum(1 for value in info["hooks"].values() if value == "installed")
        rows = [f"# {root.name}  hooks git-status  {installed} of {len(info['hooks'])} installed  detected  cached"]
        for name, state in info["hooks"].items():
            rows.append(f"  {name}: {state}")
        if info["custom_hooks_path"]:
            rows.append(f"note: core.hooksPath is set ({info['custom_hooks_path']})")
        if info["lock_active"]:
            rows.append("background refresh: running")
        elif isinstance(info["last_refresh"], dict) and info["last_refresh"].get("refreshed_at"):
            last = info["last_refresh"]
            rows.append(f"last refresh: {last['refreshed_at']} ({last.get('seconds', 0):.2f} s)")
        return "\n".join(rows)
    # action == "refresh"
    if args.background:
        spawned = githooks.spawn_background_refresh(root)
        state = "spawned" if spawned else "skipped (already running)"
        return f"# {root.name}  hooks refresh --background  {state}  detected  {'fresh' if spawned else 'cached'}"
    result = githooks.refresh_caches(root)
    if result.get("skipped"):
        return f"# {root.name}  hooks refresh  skipped ({result['reason']})  detected  cached"
    parts = [f"elapsed {result.get('seconds', 0):.2f} s"]
    for key in ("java", "python", "history"):
        if key in result and isinstance(result[key], dict):
            parts.append(f"{key} {result[key].get('origin', '-')}")
    if "metrics" in result and isinstance(result["metrics"], dict):
        m = result["metrics"]
        if "hits" in m:
            parts.append(f"metrics {m['hits']} hits/{m['misses']} misses")
    return "\n".join([
        f"# {root.name}  hooks refresh  detected  fresh",
        "  ".join(parts),
    ])


def run(args: argparse.Namespace) -> str:
    root = _root(args)
    if args.hooks_action in ("git-install", "git-uninstall", "git-status", "refresh"):
        return _run_git_hooks(args, root)
    from .. import hooks

    if args.hooks_action == "serve":
        hooks.serve(root)
        return ""
    if args.hooks_action == "show":
        return hooks.config_summary(hooks.load_config(root))
    if args.hooks_action == "print":
        try:
            config = hooks.load_config(root)
        except DxError:
            config = None
        return hooks.print_install(args.host, config).rstrip("\n")
    wrote = hooks.install(args.host, root, grep=args.grep,
                          read_guard=True if getattr(args, "read_guard", False) else None)
    then = "start the service: dx hooks serve (or add --hooks to dx mcp)"
    return "\n".join([f"# {root.name}  hooks install {args.host}  detected  written"]
                     + [f"wrote {p}" for p in wrote] + [f"then {then}"])


def register(sub) -> None:
    p = sub.add_parser("hooks", help="manage agent-host hooks and opt-in git-hook cache refresh",
                       description=DESCRIPTION)
    actions = p.add_subparsers(dest="hooks_action", required=True)

    s = actions.add_parser("serve", help="serve the hooks of this project on 127.0.0.1 until Ctrl+C")
    s.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    s.set_defaults(func=run)

    sh = actions.add_parser("show", help="show this project's hook settings")
    sh.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    sh.set_defaults(func=run)

    pr = actions.add_parser("print", help="print the host settings that install would write")
    pr.add_argument("--host", choices=("claude", "opencode"), required=True)
    pr.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    pr.set_defaults(func=run)

    i = actions.add_parser("install", help="write this project's local hook settings")
    i.add_argument("--host", choices=("claude", "opencode"), required=True)
    i.add_argument("--grep", action="store_true", help="also add the enclosing member to supported-source grep hits")
    i.add_argument("--read-guard", action="store_true",
                   help=argparse.SUPPRESS)  # retired direction (Read-deny); kept working, not advertised
    i.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    i.set_defaults(func=run)

    gi = actions.add_parser("git-install",
                            help="install opt-in post-commit/post-checkout/post-merge background cache refresh hooks")
    gi.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    gi.set_defaults(func=run)

    gu = actions.add_parser("git-uninstall", help="remove dx-managed git hooks while keeping any user hook code")
    gu.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    gu.set_defaults(func=run)

    gs = actions.add_parser("git-status", help="show whether opt-in git refresh hooks are installed")
    gs.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    gs.set_defaults(func=run)

    rf = actions.add_parser("refresh", help="incrementally refresh .dixit/ caches (lockfile-guarded)")
    rf.add_argument("--root", metavar="FOLDER", help="the project folder (default: the current folder)")
    rf.add_argument("--background", action="store_true", help="spawn a detached child process and return immediately")
    rf.set_defaults(func=run)
