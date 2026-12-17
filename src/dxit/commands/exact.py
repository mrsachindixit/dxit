"""dx callers and dx implementers: exact links read from compiled classes (see dxit.bytecode).

Names in output: classes are fully qualified with nested classes joined by `.` (`a.Outer.Inner`);
anonymous and local classes keep javac's `$` name (`a.Outer$1`). Parameters are shown with simple
type names (`(String, int[])`); `--desc` takes the raw JVM descriptor.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from ..common import DxError, find_root

DEFAULT_CLASS_DIRS = (
    "target/classes",
    "target/test-classes",
    "build/classes/java/main",
    "build/classes/java/test",
)
IDEA_OUTPUT = "out/production"  # holds one folder per module
OBJECT = "java/lang/Object"

CALLERS_NOTE = (
    "note: call instructions in the scanned classes only. Not seen: reflection and method handles, calls from"
    " code outside the scanned classes (JDK and framework callbacks), implicit calls such as string"
    " concatenation calling toString, types outside the scan in the hierarchy (calls through types above"
    " them are not linked; an interface outside the scan can change which method a call resolves to)."
)
IMPLEMENTERS_NOTE = (
    "note: scanned classes only. Not seen: lambdas and method references that implement the type, classes"
    " that reach it only through classes outside the scan."
)
IMPLEMENTERS_NOTE_CLASS = (
    "note: scanned classes only. Not seen: classes that reach it only through classes outside the scan."
)
OBJECT_NOTE = (
    "note: java.lang.Object: only scanned classes whose superclass chain within the scan reaches it;"
    " interfaces are not listed."
)

RELATIONS = ("names-target", "resolves-to-target", "may-dispatch")
CALLERS_MAX_OVERLOADS = 8  # a bare name with at most this many overloads is answered for all of them
RELATION_ARGS = {  # the words as printed, and `resolves` kept as a short form
    "names-target": "names-target", "resolves-to-target": "resolves-to-target", "resolves": "resolves-to-target",
    "may-dispatch": "may-dispatch",
}

CALLERS_HELP = """\
List the methods whose bytecode calls one method. Each row carries one relation:

  names-target        the call instruction's owner is the target's class.
  resolves-to-target  via <subtype>: the owner is a subtype that does not declare
                      the method, and JVM method resolution from that owner
                      selects the target (superclass chain first, then the one
                      maximally specific interface default).
  may-dispatch        via <supertype>: an invokevirtual or invokeinterface (or a
                      method reference that dispatches the same way) whose owner
                      is a supertype, class or interface, of the target's class,
                      and whose method there the target really overrides (not
                      private or static; with package access only in the
                      target's package); at run time it reaches the target when
                      the receiver is the target's class or a subclass that does
                      not override it.

A call to the target's compiler-made bridge, or to the erased descriptor on a
supertype (a call through a generic interface such as Comparator.compare), is a
may-dispatch call marked `(bridge)`. Calls whose owner is java.lang.Object are
summed up in one line unless --via-object is given. A call made inside a lambda
is reported for the method that contains the lambda, marked `(lambda)`; a method
reference counts as an `invokedynamic` call. Private methods, constructors and
static initializers match names-target only; static methods are never
may-dispatch.

The target is <Class>.<method>; a constructor is <Class>.<init> or
<Class>.<Class's simple name>. A method the class inherits is answered for the
class that declares it. Up to 8 overloads of one name are answered together,
one block per overload with its own header; more, or a --desc, answers for
one; --desc also takes the erased descriptor of a bridge.

Known miss: a package-access method that is overridden in another package through a
public override in its own package is not seen as overridden there (JVMS 5.4.5).
An abstract target gets a note line under the header.

Output: a header, a line with the call sites per relation, a note on what
bytecode cannot show, then rows
`<class>.<method>(<params>)  <n> call(s)  <kind>  <relation>[ via <owner>][  (bridge)][  (lambda)][  <source>:<first line>]`
sorted by relation (in the order above), class, method name, parameters, kind,
via owner; a bare name with several overloads repeats that block once per
overload. Classes come from --classes, else from target/classes,
target/test-classes, build/classes/java/main, build/classes/java/test and
out/production/* under the repo root."""

IMPLEMENTERS_HELP = """\
List every scanned class that has the type among its superclasses or interfaces,
directly or through other scanned types (--direct: directly only), sorted by
name. The type may be outside the scan (java.io.Serializable) as long as a
scanned class names it.
Rows: `<class>[  interface|abstract][  via <direct scanned supertype(s) leading to it>]`."""


def register(sub) -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--classes", action="append", metavar="PATH", help="a class folder or jar (repeatable); default: the build output folders"
    )
    common.add_argument(
        "--scip", metavar="FILE", help="read exact callers/implementers from a SCIP index (index.scip)"
    )
    common.add_argument(
        "--lsp", action="store_true", help="opt in to querying an installed local LSP server (read-only over stdio)"
    )
    p = sub.add_parser(
        "callers",
        parents=[common],
        help="exact call sites of one method (bytecode, SCIP, or --lsp)",
        description=CALLERS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("target", metavar="Class.method", help="a simple or fully qualified class name, a dot, a method name")
    p.add_argument("--desc", help="pick an overload: a JVM descriptor, its parameter part such as (I), or (int, String)")
    p.add_argument("--relation", choices=list(RELATION_ARGS), help="print only the rows of one relation")
    p.add_argument("--via-object", action="store_true", help="list the may-dispatch calls through java.lang.Object")
    p.add_argument("--limit", type=int, metavar="N", help="print at most N rows (default: all)")
    p.set_defaults(func=run)
    p = sub.add_parser(
        "implementers",
        parents=[common],
        help="exact classes implementing or extending a type (bytecode, SCIP, or --lsp)",
        description=IMPLEMENTERS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("type", help="a simple or fully qualified type name")
    p.add_argument("--direct", action="store_true", help="only classes that name the type themselves")
    p.set_defaults(func=run)


def _locate_for_lsp(root: Path, query: str, *, is_type: bool) -> tuple[str, str, str]:
    """Return ``(rel, symbol_name, container)`` for an opt-in LSP query across supported source files."""
    from ..impact import _resolve_symbol_files
    from ..insights.data import list_repository_files
    from ..languages import OUTLINERS, parse_source

    if "#" in query:
        container, _, name = query.rpartition("#")
    elif "." in query:
        container, _, name = query.rpartition(".")
    else:
        container, name = "", query
    # Try fast Java/Python symbol indexes first.
    candidates = _resolve_symbol_files(root, query)
    for rel in candidates:
        return rel, name, container
    # Fallback: scan supported non-Java/Python source files (TS, JS, Go, Rust, C#, Kotlin).
    for rel in list_repository_files(root):
        if Path(rel).suffix.lower() not in OUTLINERS:
            continue
        p = root / rel
        try:
            data = p.read_bytes()
            if name.encode("utf-8") not in data:
                continue
            outline = parse_source(rel, data)
        except Exception:
            continue
        stack: list[tuple[int, str]] = []
        for m in outline.members:
            while stack and stack[-1][0] >= m.depth:
                stack.pop()
            owner = ".".join(n for _d, n in stack)
            if m.name == name and (not container or owner == container or owner.endswith("." + container)):
                return rel, name, container
            if m.kind in ("class", "interface", "enum", "record", "annotation", "struct", "trait", "object"):
                stack.append((m.depth, m.name))
    kind_label = "type" if is_type else "symbol"
    raise DxError(f"no defining file found for {kind_label} '{query}'")


def _run_scip(args: argparse.Namespace, root: Path, scip_path: Path, *, cache_dir: Path | None = None) -> str:
    from .. import scip

    index = scip.load_scip(root, scip_path, cache_dir=cache_dir)
    if args.command == "callers":
        return scip.format_callers_output(index, args.target, limit=args.limit)
    return scip.format_implementers_output(index, args.type, direct=args.direct)


def _run_lsp(args: argparse.Namespace, root: Path) -> str:
    from .. import lsp

    if args.command == "callers":
        rel, name, container = _locate_for_lsp(root, args.target, is_type=False)
        rows, server = lsp.query_callers(root, rel, name, container=container)
        return lsp.format_callers_output(args.target, rows, server, limit=args.limit)
    rel, name, _container = _locate_for_lsp(root, args.type, is_type=True)
    rows, server = lsp.query_implementers(root, rel, name)
    return lsp.format_implementers_output(args.type, rows, server)


def run(args: argparse.Namespace) -> str:
    from .. import bytecode, scip

    scip_arg = getattr(args, "scip", None)
    use_lsp = bool(getattr(args, "lsp", False))
    if scip_arg and use_lsp:
        raise DxError("--scip and --lsp cannot be combined; pick one backend")
    if scip_arg:
        cache_dir: Path | None = None
        try:
            root = find_root()
        except DxError:
            import hashlib
            from ..common import user_cache_dir

            p = Path(scip_arg)
            if not p.is_file():
                raise DxError(f"--scip file not found: {scip_arg}") from None
            root = p.resolve().parent
            cache_dir = user_cache_dir() / "scip" / hashlib.sha256(str(p.resolve()).encode("utf-8")).hexdigest()[:16]
        scip_path = scip.find_scip_file(root, scip_arg)
        assert scip_path is not None
        return _run_scip(args, root, scip_path, cache_dir=cache_dir)
    if use_lsp:
        root = find_root()
        return _run_lsp(args, root)

    try:
        root = find_root()
        cache = root / ".dixit"
    except DxError:
        if not args.classes:
            raise
        root, cache = None, _user_cache_for(args.classes)  # the jar or folder is the only input

    # Tier 1: compiled Java bytecode; Tier 3 auto-fallback: local index.scip when no classes exist.
    try:
        sources = _sources(root, args.classes)
    except DxError:
        if not args.classes and root is not None:
            auto_scip = scip.find_scip_file(root)
            if auto_scip is not None:
                return _run_scip(args, root, auto_scip)
        if args.command == "callers" and "." not in args.target.strip("."):
            raise DxError(f"expected <Class>.<method>, got '{args.target}'") from None
        raise

    if args.command == "callers" and "." not in args.target.strip("."):
        raise DxError(f"expected <Class>.<method>, got '{args.target}'")
    loaded = bytecode.load_classes(root, sources, cache)
    world = _World(loaded.classes)
    try:
        if args.command == "callers":
            rows = _callers(world, args, loaded.origin)
        else:
            rows = _implementers(world, args, loaded.origin)
    except DxError as e:
        if loaded.skipped:
            raise DxError(f"{e}; {loaded.skipped} class(es) could not be read by javap") from None
        raise
    if loaded.skipped:
        rows.append(f"skipped: {loaded.skipped} class(es)")
    if loaded.duplicates:
        rows.append(f"duplicates: {loaded.duplicates} class(es), first source used")
    return "\n".join(rows) + "\n"


def _user_cache_for(given: list[str]) -> Path:
    """Outside a repository: a bytecode cache folder in dx's per-user cache, one per set of --classes."""
    import hashlib

    from ..common import user_cache_dir

    key = "\0".join(str(Path(g).resolve()) for g in given)
    return user_cache_dir() / "bytecode" / hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _sources(root: Path | None, given: list[str] | None) -> list[Path]:
    if given:
        out = []
        for g in given:
            p = Path(g)
            if not p.exists():
                raise DxError(f"--classes not found: {g}")
            out.append(p.resolve())
        return out
    out = [root / d for d in DEFAULT_CLASS_DIRS if (root / d).is_dir()]
    idea = root / IDEA_OUTPUT
    if idea.is_dir():
        out += sorted(d for d in idea.iterdir() if d.is_dir())
    if not out:
        raise DxError(f"no compiled classes found under {root.name}; build the project first or pass --classes")
    return out


def _package(internal: str) -> str:
    return internal.rsplit("/", 1)[0] if "/" in internal else ""


# Methods of java.lang.Object as (name, descriptor), for resolution that reaches it.
_OBJECT_METHODS = {
    ("toString", "()Ljava/lang/String;"), ("equals", "(Ljava/lang/Object;)Z"), ("hashCode", "()I"),
    ("getClass", "()Ljava/lang/Class;"), ("clone", "()Ljava/lang/Object;"), ("finalize", "()V"),
    ("notify", "()V"), ("notifyAll", "()V"), ("wait", "()V"), ("wait", "(J)V"), ("wait", "(JI)V"),
}  # fmt: skip


class _World:
    """The class hierarchy and declared methods of the scanned classes."""

    def __init__(self, classes: dict[str, dict]):
        self.classes = classes
        self._ancestors: dict[str, frozenset[str]] = {}
        self.declared = {
            name: {(m["name"], m["desc"]): m for m in facts["methods"]} for name, facts in classes.items()
        }

    def supers(self, name: str) -> list[str]:
        """Direct supertypes. An interface's class-file superclass (java.lang.Object) is not an edge."""
        from ..bytecode import ACC_INTERFACE

        facts = self.classes.get(name)
        if facts is None:
            return []
        if facts["flags"] & ACC_INTERFACE:
            return list(facts["interfaces"])
        return ([facts["super"]] if facts["super"] else []) + facts["interfaces"]

    def overridable_by(self, owner: str, key: tuple[str, str], target: str) -> bool:
        """Whether the method `key` named on `owner` is one that a method in `target` overrides.

        The method resolution selects from `owner` must not be private or static, and when it has
        package access it must be declared in the target's package. When the method is not among the
        scanned classes (it is on a type outside the scan, or resolution is ambiguous), it is taken to be
        overridable."""
        from ..bytecode import ACC_PRIVATE, ACC_PROTECTED, ACC_PUBLIC, ACC_STATIC

        decl = self.resolve_method(owner, key)
        if decl is None or decl == OBJECT or decl not in self.classes:
            return True
        flags = self.declared[decl][key]["flags"]
        if flags & (ACC_PRIVATE | ACC_STATIC):
            return False
        if flags & (ACC_PUBLIC | ACC_PROTECTED) or self.is_interface(decl):
            return True
        return _package(decl) == _package(target)

    def ancestors(self, name: str) -> frozenset[str]:
        """`name` and every type above it that the scanned classes reveal."""
        if name not in self._ancestors:
            seen, todo = {name}, [name]
            while todo:
                for s in self.supers(todo.pop()):
                    if s not in seen:
                        seen.add(s)
                        todo.append(s)
            self._ancestors[name] = frozenset(seen)
        return self._ancestors[name]

    def declares(self, name: str, key: tuple[str, str]) -> bool:
        return key in self.declared.get(name, {})

    def is_interface(self, name: str) -> bool:
        from ..bytecode import ACC_INTERFACE

        facts = self.classes.get(name)
        return facts is not None and bool(facts["flags"] & ACC_INTERFACE)

    def resolve_method(self, owner: str, key: tuple[str, str]) -> str | None:
        """The class whose method JVM resolution (JVMS 5.4.3.3, 5.4.3.4) selects for `key` named on `owner`.

        None when it is not found, is ambiguous, or depends on a superclass outside the scan.
        Interfaces outside the scan are taken not to declare it."""
        from ..bytecode import ACC_PRIVATE, ACC_STATIC

        if owner not in self.classes:
            return None
        if self.is_interface(owner):
            if self.declares(owner, key):
                return owner
            if key in _OBJECT_METHODS:
                return OBJECT
        else:
            c: str | None = owner
            while c is not None:
                if c == OBJECT:
                    if key in _OBJECT_METHODS:
                        return OBJECT
                    break
                if c not in self.classes:
                    return None  # a superclass outside the scan may declare it
                if self.declares(c, key):
                    return c
                c = self.classes[c]["super"]
        candidates = [
            i
            for i in self.ancestors(owner)
            if i != owner
            and self.is_interface(i)
            and self.declares(i, key)
            and not self.declared[i][key]["flags"] & (ACC_PRIVATE | ACC_STATIC)
        ]
        maximal = [i for i in candidates if not any(j != i and i in self.ancestors(j) for j in candidates)]
        return maximal[0] if len(maximal) == 1 else None

    def resolve(self, query: str, universe) -> list[str]:
        from ..bytecode import display_class

        q = display_class(query.replace(".", "/"))
        return sorted(n for n in universe if (d := display_class(n)) == q or d.endswith("." + q))

    def unknown(self, query: str, universe, why: str = "") -> DxError:
        import difflib

        from ..bytecode import display_class

        full = sorted({display_class(n) for n in universe})
        if "." in query:
            similar = difflib.get_close_matches(query, full, n=5)
        else:
            by_simple: dict[str, list[str]] = {}
            for d in full:
                by_simple.setdefault(d.rsplit(".", 1)[-1], []).append(d)
            similar = [d for s in difflib.get_close_matches(query, list(by_simple), n=5) for d in by_simple[s]][:5]
        hint = f" (similar: {', '.join(similar)})" if similar else ""
        return DxError(f"unknown type '{query}'{why}{hint}")


# --------------------------------------------------------------------------- callers

_VIRTUAL_REFS = ("REF_invokeVirtual", "REF_invokeInterface")


def _desc_matches(desc: str, wanted: str) -> bool:
    from ..bytecode import readable_params

    wanted = wanted.strip()
    if desc == wanted or (wanted.endswith(")") and desc.startswith(wanted)):
        return True
    return wanted.replace(" ", "") == readable_params(desc).replace(" ", "")


def _bridges(world: _World, cls: str, real: dict) -> dict[str, dict]:
    """The compiler-made bridges in `cls` that forward to its method `real`, by descriptor."""
    from ..bytecode import ACC_BRIDGE

    out = {}
    for m in world.classes[cls]["methods"]:
        if m["flags"] & ACC_BRIDGE and m["name"] == real["name"] and m["desc"] != real["desc"]:
            if any(c[1] == cls and c[2] == real["name"] and c[3] == real["desc"] for c in m["calls"]):
                out[m["desc"]] = m
    return out


def _pick_target(world: _World, args: argparse.Namespace) -> tuple[list[tuple[str, dict]], list[str]]:
    """The (declaring class, method) pairs the selector names, and lines that explain the choice."""
    from ..bytecode import ACC_BRIDGE, ACC_SYNTHETIC, display_class, readable_params

    class_query, method = args.target.rsplit(".", 1)
    owners = world.resolve(class_query, world.classes)
    if not owners:
        raise world.unknown(class_query, world.classes)

    def named(cls: str, name: str) -> list[dict]:
        return [m for m in world.classes[cls]["methods"] if m["name"] == name and not m["flags"] & ACC_SYNTHETIC]

    found: list[tuple[str, dict]] = []
    notes: list[str] = []
    for owner in owners:
        name = method
        if not named(owner, name) and name == display_class(owner).rsplit(".", 1)[-1]:
            name = "<init>"  # Class.Class means the constructor
        own = named(owner, name)
        found += [(owner, m) for m in own]
        if own or name in ("<init>", "<clinit>"):
            continue
        keys = {(m["name"], m["desc"]) for a in world.ancestors(owner) if a in world.classes for m in named(a, name)}
        for key in sorted(keys):
            decl = world.resolve_method(owner, key)
            if decl is not None and decl in world.classes and decl != owner:
                found.append((decl, world.declared[decl][key]))
                sig = f"{name}{readable_params(key[1])}"
                notes.append(f"inherited: {display_class(owner)}.{sig} is declared in {display_class(decl)}")
    found = list({(c, m["desc"]): (c, m) for c, m in found}.values())
    if not found:
        raise DxError(f"no method '{method}' in {', '.join(display_class(o) for o in owners)}")

    if args.desc is not None:
        picked = [(c, m) for c, m in found if _desc_matches(m["desc"], args.desc)]
        if not picked:  # perhaps the erased descriptor of a bridge
            for c, real in found:
                for desc, bridge in _bridges(world, c, real).items():
                    if bridge["flags"] & ACC_BRIDGE and _desc_matches(desc, args.desc):
                        picked.append((c, real))
                        notes.append(
                            f"bridge: --desc {args.desc} is the compiler-made bridge {display_class(c)}."
                            f"{real['name']}{readable_params(desc)}; answering for {display_class(c)}."
                            f"{real['name']}{readable_params(real['desc'])}"
                        )
        if not picked:
            shown = ", ".join(display_class(o) for o in owners)
            raise DxError(f"no method {shown}.{method} matches --desc {args.desc}")
        found = picked
        notes = [n for n in notes if not n.startswith("inherited: ") or any(n.endswith(display_class(c)) for c, _ in found)]
    return found, sorted(set(notes))


def _callers(world: _World, args: argparse.Namespace, origin: str) -> list[str]:
    """A bare name with 2 to 8 overloads is answered for all of them, one block per overload exactly as
    the `--desc` answer prints it; more than 8 lists the candidates and asks for `--desc`."""
    from ..bytecode import display_class, readable_params, readable_return

    found, notes = _pick_target(world, args)
    if len(found) > CALLERS_MAX_OVERLOADS:
        rows = [f"# callers {args.target}  {len(found)} candidates  exact  {origin}"]
        cand = sorted(
            (f"{display_class(o)}.{m['name']}{readable_params(m['desc'])}", readable_return(m["desc"]), m["desc"])
            for o, m in found
        )
        return rows + [f"{sig}  {ret}  --desc {desc}" for sig, ret, desc in cand]
    if len(found) > 1:
        blocks = []
        for target, tm in sorted(found, key=lambda t: (display_class(t[0]), t[1]["desc"])):
            mine = [n for n in notes if not n.startswith("inherited: ") or n.endswith(display_class(target))]
            blocks.append(_callers_block(world, args, origin, target, tm, mine))
        return [line for block in blocks for line in block]
    target, tm = found[0]
    return _callers_block(world, args, origin, target, tm, notes)


def _callers_block(world: _World, args: argparse.Namespace, origin: str,
                   target: str, tm: dict, notes: list[str]) -> list[str]:
    """The answer for one target method, as `--desc` prints it."""
    from ..bytecode import ACC_ABSTRACT, ACC_PRIVATE, ACC_STATIC, display_class, readable_params, readable_return

    key = (tm["name"], tm["desc"])
    exact_only = bool(tm["flags"] & ACC_PRIVATE) or tm["name"] in ("<init>", "<clinit>")
    is_static = bool(tm["flags"] & ACC_STATIC)
    bridge_descs = set() if exact_only or is_static else set(_bridges(world, target, tm))

    def classify(kind: str, ref_kind: str, owner: str, name: str, desc: str) -> tuple[str, str, bool] | None:
        """(relation, via owner or '', through a bridge) for one call instruction, or None."""
        same = (name, desc) == key
        erased = name == key[0] and desc in bridge_descs
        if not (same or erased):
            return None
        if same and owner == target:
            return ("names-target", "", False)
        if exact_only:
            return None
        virtual = kind in ("invokevirtual", "invokeinterface") or (kind == "invokedynamic" and ref_kind in _VIRTUAL_REFS)
        if owner != target and owner in world.ancestors(target):  # a supertype
            if is_static or not virtual or not world.overridable_by(owner, (name, desc), target):
                return None
            return ("may-dispatch", owner, not same)
        if not same:  # the target's own bridge, called directly
            return ("may-dispatch", owner, True) if owner == target and virtual else None
        if target in world.ancestors(owner) and world.resolve_method(owner, key) == target:
            return ("resolves-to-target", owner, False)
        return None

    groups: dict[tuple, int] = {}
    own_bridges = {(key[0], d) for d in bridge_descs}
    for cname, facts in world.classes.items():
        for m in facts["methods"]:
            if cname == target and (m["name"], m["desc"]) in own_bridges:
                continue  # the bridge forwarding to the target; its callers are listed instead
            for kind, owner, name, desc, ref_kind, in_lambda in m["calls"]:
                hit = classify(kind, ref_kind, owner, name, desc)
                if hit is not None:
                    g = (hit[0], cname, m["name"], m["desc"], kind, hit[1], hit[2], in_lambda)
                    groups[g] = groups.get(g, 0) + 1

    per_relation = {r: 0 for r in RELATIONS}
    for g, count in groups.items():
        per_relation[g[0]] += count
    wanted = RELATIONS if args.relation is None else (RELATION_ARGS[args.relation],)

    lines = []
    object_sites, object_methods = 0, set()
    for g, count in groups.items():
        relation, cname, mname, mdesc, kind, via, bridge, in_lambda = g
        if relation not in wanted:
            continue
        if via == OBJECT and not args.via_object:
            object_sites += count
            object_methods.add((cname, mname, mdesc))
            continue
        text = f"{display_class(cname)}.{mname}{readable_params(mdesc)}  {count} call(s)  {kind}  {relation}"
        if via:
            text += f" via {display_class(via)}"
        if bridge:
            text += "  (bridge)"
        if in_lambda:
            text += "  (lambda)"
        line = world.declared[cname][(mname, mdesc)]["line"]
        source = world.classes[cname]["source"]
        if source and line is not None:
            package = cname.rsplit("/", 1)[0] + "/" if "/" in cname else ""
            text += f"  {package}{source}:{line}"
        sort_key = (
            RELATIONS.index(relation), display_class(cname), mname, readable_params(mdesc), mdesc,
            kind, display_class(via), bridge, in_lambda,
        )  # fmt: skip
        lines.append((sort_key, relation, text))
    lines.sort()

    calls = sum(groups.values())
    methods = len({g[1:4] for g in groups})
    title = f"{display_class(target)}.{tm['name']}{readable_params(tm['desc'])}"
    abstract_note = (
        [f"note: {display_class(target)}.{tm['name']} is abstract; it runs only through overrides"]
        if tm["flags"] & ACC_ABSTRACT else []
    )
    rows = [
        f"# callers {title}  {calls} call site(s) in {methods} method(s)  exact  {origin}",
        *abstract_note,
        "relations: " + "  ".join(f"{r} {per_relation[r]}" for r in RELATIONS),
        CALLERS_NOTE,
        *notes,
    ]
    shown = lines if args.limit is None else lines[: args.limit]
    rows += [text for _key, _rel, text in shown]
    if object_sites:
        rows.append(
            f"may-dispatch via java.lang.Object: {object_sites} call site(s) in {len(object_methods)} method(s)"
            " (list with --via-object)"
        )
    if len(shown) < len(lines):
        left = {r: 0 for r in RELATIONS}
        for _key, rel, _text in lines[len(shown) :]:
            left[rel] += 1
        counts = ", ".join(f"{r} {left[r]}" for r in RELATIONS)
        rows.append(f"... {len(lines) - len(shown)} more row(s) ({counts}); raise --limit to see them")
    return rows

# --------------------------------------------------------------------------- implementers


def _implementers_note(world: _World, target: str) -> str:
    """The lambda and method-reference limit only when the target is an interface: a class cannot be
    implemented by either. A type outside the scan is an interface exactly when a scanned class or
    interface names it among its own interfaces; one that no scanned type names that way is a class
    (every answered outside target is named as somebody's direct superclass or interface)."""
    if target in world.classes:
        return IMPLEMENTERS_NOTE if world.is_interface(target) else IMPLEMENTERS_NOTE_CLASS
    if any(target in facts["interfaces"] for facts in world.classes.values()):
        return IMPLEMENTERS_NOTE
    return IMPLEMENTERS_NOTE_CLASS


def _implementers(world: _World, args: argparse.Namespace, origin: str) -> list[str]:
    from ..bytecode import ACC_ABSTRACT, ACC_INTERFACE, display_class

    universe = set(world.classes)
    for name in world.classes:
        universe.update(world.supers(name))
    matches = world.resolve(args.type, universe)
    if not matches:
        raise world.unknown(args.type, universe, ": no scanned class is it or names it as a superclass or interface")
    if len(matches) > 1:
        rows = [f"# implementers {args.type}  {len(matches)} candidates  exact  {origin}"]
        return rows + sorted(display_class(m) for m in matches)
    target = matches[0]

    found = []
    for name, facts in world.classes.items():
        if name == target or target not in world.ancestors(name):
            continue
        direct = target in world.supers(name)
        if args.direct and not direct:
            continue
        text = display_class(name)
        if facts["flags"] & ACC_INTERFACE:
            text += "  interface"
        elif facts["flags"] & ACC_ABSTRACT:
            text += "  abstract"
        if not direct:
            through = sorted(display_class(s) for s in world.supers(name) if target in world.ancestors(s))
            text += "  via " + ", ".join(through)
        found.append((display_class(name), text))
    found.sort()
    rows = [
        f"# implementers {display_class(target)}  {len(found)} class(es)  exact  {origin}",
        _implementers_note(world, target),
    ]
    if target == OBJECT:
        rows.append(OBJECT_NOTE)
    return rows + [text for _key, text in found]


# --------------------------------------------------------------------------- dependents --classes

DEPENDENTS_NOTE = (
    "note: class references in the scanned class files (constant pool, descriptors, generic signatures)."
    " Not seen: constants javac copies into the user (static final primitives and strings), annotations"
    " kept only in source, reflection, and source changed since the last build."
)
DEPENDENTS_MAX_TYPES = 5
_MODULE_OUTPUTS = (*DEFAULT_CLASS_DIRS, "bin", "classes")


class _SourceMap:
    """Class name -> the repository file it was compiled from: `<package path>/<SourceFile>` matched
    against the ends of the repository's Java file paths. When several files match, the ones under
    the module of the class folder (the folder above target/classes and the like; src/ for a class
    folder at the root) are kept; a class whose file is still not one file is unmapped."""

    def __init__(self, root: Path, files: list[str], loaded):
        self.root = root
        self.loaded = loaded
        self.by_name: dict[str, list[str]] = {}
        for f in files:
            self.by_name.setdefault(f.rsplit("/", 1)[-1], []).append(f)
        self._memo: dict[str, str | None] = {}

    def _module(self, name: str) -> str | None:
        source = self.loaded.where.get(name)
        if source is None:
            return None
        try:
            rel = Path(source).resolve().relative_to(self.root).as_posix()
        except (OSError, ValueError):
            return None
        for d in _MODULE_OUTPUTS:
            if rel == d:
                return ""
            if rel.endswith("/" + d):
                return rel[: -len(d) - 1]
        return None

    def file_of(self, name: str) -> str | None:
        if name in self._memo:
            return self._memo[name]
        facts = self.loaded.classes.get(name)
        source = facts.get("source") if facts else None
        found = None
        if source and "/" not in source and "\\" not in source:
            package = name.rsplit("/", 1)[0] if "/" in name else ""
            suffix = f"{package}/{source}" if package else source
            candidates = [f for f in self.by_name.get(source, []) if f == suffix or f.endswith("/" + suffix)]
            if len(candidates) > 1:
                module = self._module(name)
                if module is not None:  # the root module's sources are under src/ (Maven, Gradle)
                    prefix = module + "/" if module else "src/"
                    candidates = [f for f in candidates if f.startswith(prefix)]
            if len(candidates) == 1:
                found = candidates[0]
        self._memo[name] = found
        return found


def run_dependents(args: argparse.Namespace) -> str:
    """dx dependents FILE --classes [FOLDER]: the files whose compiled classes refer to FILE's classes."""
    from .. import bytecode
    from ..bytecode import display_class
    from ..symindex import list_java_files
    from .deps import _locate

    if getattr(args, "repo", None):
        raise DxError("--classes cannot be combined with --repo")
    if args.depth != 1:
        raise DxError("--classes answers depth 1 only")
    root, rel = _locate(args.file)
    given = [g for g in args.classes if g]
    loaded = bytecode.load_classes(root, _sources(root, given or None), root / ".dixit")
    files = list_java_files(root)
    if rel not in files:
        files.append(rel)
    sources = _SourceMap(root, files, loaded)
    targets = {name for name in loaded.classes if sources.file_of(name) == rel}
    if not targets:
        raise DxError(f"no compiled class of {rel} among the scanned classes; build the project first or pass --classes")

    found: dict[str, set[str]] = {}
    unmapped = 0
    for name, facts in loaded.classes.items():
        hits = targets.intersection(facts.get("refs", ()))
        if not hits:
            continue
        path = sources.file_of(name)
        if path is None:
            unmapped += 1
        elif path != rel:
            found.setdefault(path, set()).update(hits)

    def local(name: str) -> str:
        return display_class(name.rsplit("/", 1)[-1])

    ordered = sorted(found)
    shown = ordered[: args.limit]
    if args.json:
        import json

        return json.dumps({
            "file": rel, "command": "dependents", "precision": "exact", "origin": loaded.origin,
            "note": DEPENDENTS_NOTE.removeprefix("note: "), "depth": 1, "count": len(ordered),
            "dependents": [{"path": p, "types": sorted(local(n) for n in found[p])} for p in shown],
            "more": len(ordered) - len(shown), "unmapped": unmapped,
            "skipped": loaded.skipped, "duplicates": loaded.duplicates,
        }, indent=2) + "\n"
    rows = [f"# {rel}  dependents  {len(ordered)} file(s)  exact  {loaded.origin}", DEPENDENTS_NOTE]
    for p in shown:
        names = sorted(local(n) for n in found[p])
        if len(names) > DEPENDENTS_MAX_TYPES:
            names = [*names[:DEPENDENTS_MAX_TYPES], f"+{len(names) - DEPENDENTS_MAX_TYPES} more"]
        rows.append(f"{p}  {', '.join(names)}")
    if len(shown) < len(ordered):
        rows.append(f"{len(ordered) - len(shown)} more file(s)")
    if unmapped:
        rows.append(f"unmapped: {unmapped} class(es) refer to it from a source file that is not one file of this repo")
    if loaded.skipped:
        rows.append(f"skipped: {loaded.skipped} class(es)")
    if loaded.duplicates:
        rows.append(f"duplicates: {loaded.duplicates} class(es), first source used")
    return "\n".join(rows) + "\n"
