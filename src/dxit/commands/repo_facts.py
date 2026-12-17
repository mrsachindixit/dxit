"""`dx commands` and `dx modules`: facts read from a repo's build files."""

from __future__ import annotations

from pathlib import Path

from ..common import find_root


def register(sub) -> None:
    p = sub.add_parser("commands", help="how to build, test and lint this repo")
    p.add_argument("path", nargs="?")
    p.add_argument("--json", action="store_true", help="print the facts as one JSON object")
    p.add_argument("--versions", action="store_true", help="also print each found tool's version")
    p.set_defaults(func=run_commands)

    p = sub.add_parser("modules", help="the repo's modules and what depends on what")
    p.add_argument("path", nargs="?")
    p.add_argument("--dependents", metavar="MODULE", help="modules that depend on MODULE, with the chain")
    p.add_argument("--json", action="store_true", help="print the facts as one JSON object")
    p.set_defaults(func=run_modules)


def _root_of(path: str | None) -> Path:
    return find_root(path, explicit=True)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def run_commands(args) -> str:
    from .. import buildinfo

    root = _root_of(args.path)
    problems: list[str] = []
    systems = buildinfo.detect_systems(root, problems)
    extra = buildinfo.also_found(root)
    ci = buildinfo.ci_commands(root, systems)
    wanted = []
    for s in systems:
        for t in s.tools:
            if t not in wanted:
                wanted.append(t)
    if "git" not in wanted:
        wanted.append("git")
    tools = buildinfo.tool_status(wanted, args.versions, root)

    if args.json:
        import json

        return (
            json.dumps(
                {
                    "root": root.name,
                    "systems": [
                        {"name": s.name, "files": s.files, "actions": [a.as_dict() for a in s.actions], "notes": s.notes}
                        for s in systems
                    ],
                    "also_found": extra,
                    "ci": [{"file": f, "line": n, "run": c} for f, n, c in ci],
                    "tools": tools,
                    "unreadable": problems,
                    "precision": "detected",
                },
                indent=2,
            )
            + "\n"
        )

    out = [f"# {root.name}  commands  {_plural(len(systems), 'build system', 'build systems')}  detected  fresh"]
    for s in systems:
        out.append(f"{s.name}  {', '.join(s.files)}")
        order = {a: i for i, a in enumerate(buildinfo.ACTIONS)}
        for a in sorted(s.actions, key=lambda a: order[a.action]):
            out.append(f"  {a.action}  {a.command}  [{a.evidence}, {a.precision}]")
            for note in a.notes:
                out.append(f"    note: {note}")
        for note in s.notes:
            out.append(f"  note: {note}")
    out += problems
    if extra:
        shown = extra[:10]
        more = f", +{len(extra) - 10} more" if len(extra) > 10 else ""
        out.append(f"also found: {', '.join(shown)}{more}")
    if ci:
        out.append("ci:")
        out += [f"  {f}:{n}  run: {c[:200]}" for f, n, c in ci]
    out.append("tools:")
    for t in tools:
        line = f"  {t['tool']}  {t['status']}" + (f"  {t['path']}" if t["path"] else "")
        if t.get("version"):
            line += f"  {t['version']}"
        out.append(line)
    return "\n".join(x.rstrip() for x in out) + "\n"


def run_modules(args) -> str:
    from .. import buildinfo

    root = _root_of(args.path)
    problems: list[str] = []
    modules = buildinfo.detect_modules(root, problems)
    target = None
    chains: list[tuple[str, list[str]]] = []
    if args.dependents:
        target = next((m for m in modules if args.dependents in (m.name, m.path)), None)
        if target is not None:
            chains = buildinfo.dependents(modules, target.name)

    if args.json:
        import json

        doc: dict = {
            "root": root.name,
            "modules": [
                {"path": m.path, "name": m.name, "depends_on": m.depends_on, "pattern": m.pattern} for m in modules
            ],
            "unreadable": problems,
            "precision": "detected",
        }
        if args.dependents:
            doc["dependents_of"] = args.dependents
            doc["dependents"] = [{"name": n, "chain": c} for n, c in chains]
        return json.dumps(doc, indent=2) + "\n"

    if args.dependents:
        out = [f"# {root.name}  dependents of {args.dependents}  {_plural(len(chains), 'module', 'modules')}  detected  fresh"]
        if target is None:
            known = ", ".join(m.name for m in modules) or "none"
            out.append(f"note: no module named '{args.dependents}' (known: {known})")
        out += [f"{n}  via: {' -> '.join(c)}" for n, c in chains]
    else:
        out = [f"# {root.name}  modules  {_plural(len(modules), 'module', 'modules')}  detected  fresh"]
        for m in modules:
            deps = ", ".join(m.depends_on) if m.depends_on else "-"
            tag = "  (pattern)" if m.pattern and m.depends_on else ""
            out.append(f"{m.path}  {m.name}  depends on: {deps}{tag}")
    out += problems
    return "\n".join(x.rstrip() for x in out) + "\n"
