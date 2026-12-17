"""Shared semantic & evolutionary change-impact engine.

Powers ``dx impact``, ``dx brief``, ``dx insights review``, and the silent-when-clean post-edit
guardrail hook. Never runs a build or a test; git calls stay strictly inside ``dxit.common.run_git``
and its allow-list.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from .common import DxError, GitUnavailable, git_dir, run_git
from .languages import OUTLINERS, language_of, parse_source

_REV_RE = re.compile(r"^[A-Za-z0-9._/~^@{}-]+$")
_PRIVATE_JAVA_RE = re.compile(r"(?:^|\s)private(?:\s|$)")
_PUBLIC_RUST_RE = re.compile(r"(?:^|\s)pub(?:\s|\()")
_TYPE_KINDS = frozenset({"class", "interface", "enum", "record", "annotation", "struct", "trait", "object"})
_SIG_KINDS = _TYPE_KINDS | frozenset({"method", "constructor", "function"})
MAX_COUPLING_COMMIT_FILES = 30
DEFAULT_COUPLING_MIN_SHARED = 3
DEFAULT_COUPLING_MIN_DEGREE = 0.60


@dataclass(frozen=True)
class ChangedFile:
    rel: str
    old_blob: str | None
    old_bytes: bytes | None
    new_bytes: bytes | None
    is_new: bool = False
    is_deleted: bool = False


@dataclass(frozen=True)
class SignatureChange:
    rel: str
    kind: str
    container: str
    name: str
    change: str  # "modified" | "removed"
    old_signature: str
    new_signature: str = ""


def _batch_cat_blobs(root: Path, blob_ids: list[str]) -> dict[str, bytes]:
    """Read unique blob contents in one allow-listed ``git cat-file --batch`` call."""
    ordered = list(dict.fromkeys(b for b in blob_ids if b))
    if not ordered:
        return {}
    payload = "".join(f"{blob}\n" for blob in ordered).encode("ascii")
    try:
        done = run_git(root, "cat-file", "--batch", input=payload, timeout=60)
    except (GitUnavailable, OSError):
        return {}
    if done.returncode != 0:
        return {}
    raw = done.stdout
    offset = 0
    out: dict[str, bytes] = {}
    for blob_id in ordered:
        nl = raw.find(b"\n", offset)
        if nl < 0:
            break
        fields = raw[offset:nl].split(b" ")
        offset = nl + 1
        if len(fields) != 3 or fields[1] != b"blob":
            continue
        try:
            size = int(fields[2])
        except ValueError:
            continue
        end = offset + size
        if end > len(raw):
            break
        out[blob_id] = raw[offset:end]
        offset = end + 1 if end < len(raw) and raw[end:end + 1] == b"\n" else end
    return out


def _tree_blobs(root: Path, ref: str) -> dict[str, str]:
    try:
        done = run_git(root, "ls-tree", "-r", "-z", "--full-tree", ref, timeout=60)
    except (GitUnavailable, OSError):
        return {}
    if done.returncode != 0:
        return {}
    files: dict[str, str] = {}
    for entry in done.stdout.split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == b"blob":
            files[path.decode("utf-8", "replace")] = parts[2].decode("ascii")
    return files


def resolve_base_ref(root: Path, base: str) -> tuple[str, str]:
    """Validate and resolve ``(base_sha, head_sha)`` for ``<base>..HEAD`` comparisons."""
    if not base or base.startswith("-") or not _REV_RE.fullmatch(base):
        raise DxError(f"invalid --base revision: '{base}'")
    try:
        done_base = run_git(root, "rev-parse", "--verify", f"{base}^{{commit}}", timeout=15)
        done_head = run_git(root, "rev-parse", "--verify", "HEAD", timeout=15)
    except GitUnavailable as e:
        raise DxError(str(e)) from None
    except OSError as e:
        raise DxError(f"git failed: {e.strerror or e}") from None
    if done_base.returncode != 0:
        raise DxError(f"unknown --base revision: '{base}'")
    if done_head.returncode != 0:
        raise DxError("repository has no HEAD commit yet")
    return done_base.stdout.decode("ascii", "replace").strip(), done_head.stdout.decode("ascii", "replace").strip()


def diff_entries(
    root: Path, *, base: str | None = None, file_args: list[str] | None = None,
) -> tuple[list[ChangedFile], str]:
    """Return ``(changed_files, scope_label)`` from working tree, ``<base>..HEAD``, or explicit files."""
    from .worktree import changed_files, head_files

    root = Path(root).resolve()
    if file_args:
        head = head_files(root)
        rels: list[tuple[str, str | None]] = []
        for arg in file_args:
            p = Path(arg)
            if not p.is_absolute():
                cand = Path.cwd() / p
                p = cand if cand.exists() else (root / p)
            p = p.resolve()
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                raise DxError(f"not inside this repository: {arg}") from None
            if not p.is_file():
                raise DxError(f"file not found: {arg}")
            rels.append((rel, head.get(rel)))
        old_blobs = _batch_cat_blobs(root, [blob for _r, blob in rels if blob])
        entries = []
        for rel, blob in rels:
            try:
                new_bytes = (root / rel).read_bytes()
            except OSError:
                new_bytes = None
            entries.append(ChangedFile(rel, blob, old_blobs.get(blob) if blob else None, new_bytes, is_new=blob is None))
        return entries, f"{len(entries)} file(s)"

    if base is not None:
        base_sha, head_sha = resolve_base_ref(root, base)
        base_tree = _tree_blobs(root, base_sha)
        head_tree = _tree_blobs(root, head_sha)
        changed_pairs: list[tuple[str, str | None, str | None]] = []
        for rel in sorted(set(head_tree) | set(base_tree)):
            h_blob = head_tree.get(rel)
            b_blob = base_tree.get(rel)
            if b_blob != h_blob:
                changed_pairs.append((rel, b_blob, h_blob))
        needed = [b for _r, b, _h in changed_pairs if b] + [h for _r, _b, h in changed_pairs if h]
        blobs = _batch_cat_blobs(root, needed)
        entries = [
            ChangedFile(
                rel, b_blob,
                blobs.get(b_blob) if b_blob else None,
                blobs.get(h_blob) if h_blob else None,
                is_new=b_blob is None,
                is_deleted=h_blob is None,
            )
            for rel, b_blob, h_blob in changed_pairs
        ]
        return entries, f"{base}..HEAD"

    wt = changed_files(root)
    old_blobs = _batch_cat_blobs(root, [blob for _r, blob in wt if blob])
    entries = []
    for rel, blob in wt:
        try:
            new_bytes = (root / rel).read_bytes()
        except OSError:
            new_bytes = None
        entries.append(ChangedFile(rel, blob, old_blobs.get(blob) if blob else None, new_bytes, is_new=blob is None))
    return entries, "working tree"


def _is_public_member(lang: str, kind: str, name: str, signature: str) -> bool:
    if kind not in _SIG_KINDS:
        return False
    if lang in ("java", "csharp", "kotlin"):
        return _PRIVATE_JAVA_RE.search(signature) is None
    if lang == "python":
        return name == "__init__" or not name.startswith("_")
    if lang == "go":
        return bool(name) and name[0].isupper()
    if lang == "rust":
        return _PUBLIC_RUST_RE.search(signature) is not None
    return not name.startswith("_")


def public_signatures_of(rel: str, data: bytes) -> dict[tuple[str, str, str], list[str]]:
    """Map ``(kind, container, name)`` -> sorted list of public signatures for one supported source file."""
    lang = language_of(rel)
    if lang is None or Path(rel).suffix.lower() not in OUTLINERS:
        return {}
    try:
        outline = parse_source(rel, data)
    except Exception:
        return {}
    # Derive container stack from depth hierarchy.
    stack: list[tuple[int, str]] = []
    grouped: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for m in outline.members:
        while stack and stack[-1][0] >= m.depth:
            stack.pop()
        container = ".".join(name for _d, name in stack)
        sig = " ".join((m.signature or m.name).split())
        if _is_public_member(lang, m.kind, m.name, sig):
            grouped[(m.kind, container, m.name)].append(sig)
        if m.kind in _TYPE_KINDS:
            stack.append((m.depth, m.name))
    return {k: sorted(v) for k, v in grouped.items()}


def detect_signature_changes(rel: str, old_bytes: bytes | None, new_bytes: bytes | None) -> list[SignatureChange]:
    """Return modified or removed public signatures between ``old_bytes`` and ``new_bytes``."""
    if not old_bytes:
        return []
    old_map = public_signatures_of(rel, old_bytes)
    if not old_map:
        return []
    new_map = public_signatures_of(rel, new_bytes) if new_bytes else {}
    changes: list[SignatureChange] = []
    for key in sorted(old_map):
        kind, container, name = key
        old_sigs = old_map[key]
        new_sigs = new_map.get(key)
        if new_sigs is None:
            for sig in old_sigs:
                changes.append(SignatureChange(rel, kind, container, name, "removed", sig, ""))
            continue
        if old_sigs != new_sigs:
            removed = [s for s in old_sigs if s not in new_sigs]
            added = [s for s in new_sigs if s not in old_sigs]
            if removed:
                changes.append(SignatureChange(
                    rel, kind, container, name, "modified",
                    removed[0], added[0] if added else (new_sigs[0] if new_sigs else ""),
                ))
    return changes


def strong_coupling_missing(
    root: Path,
    changed_rels: list[str],
    *,
    min_shared: int = DEFAULT_COUPLING_MIN_SHARED,
    min_degree: float = DEFAULT_COUPLING_MIN_DEGREE,
    history: list[tuple[str, str, list[str]]] | None = None,
    known_edges: set[tuple[str, str]] | None = None,
) -> list[dict]:
    """Files with >= ``min_degree`` co-change and >= ``min_shared`` shared commits not in ``changed_rels``."""
    if not changed_rels:
        return []
    if history is None:
        if git_dir(root) is None:
            return []
        from .githistory import load_history

        try:
            history, _origin, _shallow = load_history(root)
        except DxError:
            return []
    changed_set = set(changed_rels)
    file_commits: Counter[str] = Counter()
    shared: dict[tuple[str, str], int] = defaultdict(int)
    for _author, _date, files in history:
        unique = list(dict.fromkeys(files))
        if len(unique) > MAX_COUPLING_COMMIT_FILES:
            continue
        present_changed = [p for p in unique if p in changed_set]
        if not present_changed:
            continue
        for p in present_changed:
            file_commits[p] += 1
        for src in present_changed:
            for other in unique:
                if other not in changed_set:
                    shared[(src, other)] += 1
    edges = known_edges or set()
    best_by_partner: dict[str, dict] = {}
    for (src, other), count in shared.items():
        total = file_commits[src]
        if count < min_shared or total <= 0:
            continue
        degree = count / total
        if degree < min_degree:
            continue
        if not (root / other).is_file():
            continue
        hidden = not any((c, other) in edges or (other, c) in edges for c in changed_set)
        row = {
            "source": src,
            "partner": other,
            "shared": count,
            "source_commits": total,
            "degree": round(degree, 4),
            "hidden": hidden,
        }
        prev = best_by_partner.get(other)
        if prev is None or (row["degree"], row["shared"], prev["source"]) > (prev["degree"], prev["shared"], row["source"]):
            best_by_partner[other] = row
    rows = sorted(best_by_partner.values(), key=lambda r: (-r["degree"], -r["shared"], r["partner"], r["source"]))
    return rows


def _local_dependents(root: Path, rels: list[str], depth: int) -> tuple[list[dict], set[tuple[str, str]], list[str]]:
    """Return ``(dependent_rows, edge_pairs, notes)`` across Java and Python files."""
    rows: dict[str, dict] = {}
    edges: set[tuple[str, str]] = set()
    notes: list[str] = []
    java_rels = [r for r in rels if r.endswith(".java")]
    py_rels = [r for r in rels if r.endswith(".py")]

    if java_rels:
        try:
            from .filedeps import DepGraph
            from .symindex import open_index

            with open_index(root) as index:
                index.refresh()
                graph = DepGraph(index, root)
                for rel in java_rels:
                    fid = graph.find(rel)
                    if fid is None:
                        continue
                    for dep in graph.dependents(fid, depth):
                        dep_path = graph.paths[dep.file_id]
                        edges.add((dep_path, rel))
                        if dep_path not in rows or dep.depth < rows[dep_path]["depth"]:
                            rows[dep_path] = {"path": dep_path, "depth": dep.depth, "via": graph.paths[dep.via],
                                              "language": "java"}
        except Exception as e:
            notes.append(f"Java dependents unavailable ({type(e).__name__})")

    if py_rels:
        try:
            from .pyindex import PyGraph, open_py_index

            with open_py_index(root) as index:
                index.refresh()
                graph = PyGraph(index)
                for rel in py_rels:
                    found = graph.find(rel)
                    if found is None:
                        continue
                    for dep_path, dep_depth, via in graph.dependents(found, depth):
                        edges.add((dep_path, rel))
                        if dep_path not in rows or dep_depth < rows[dep_path]["depth"]:
                            rows[dep_path] = {"path": dep_path, "depth": dep_depth, "via": via, "language": "python"}
        except Exception as e:
            notes.append(f"Python dependents unavailable ({type(e).__name__})")

    changed_set = set(rels)
    out = [row for path, row in sorted(rows.items(), key=lambda kv: (kv[1]["depth"], kv[0]))
           if path not in changed_set]
    return out, edges, notes


def _cross_repo_dependents_and_skew(
    root: Path, java_rels: list[str], depth: int,
) -> tuple[list[dict], list[dict], list[str]]:
    """Return ``(cross_repo_dependents, version_skew_edges, notes)`` when verified links or imports exist."""
    from .links import declarations, read_links
    from .imported import load_imported_checked

    links = read_links(root)
    imported, _bad = load_imported_checked(root)
    if not links and not imported:
        return [], [], []

    dependents: list[dict] = []
    skew_rows: list[dict] = []
    notes: list[str] = []

    if java_rels:
        try:
            from .network import Node, load_network
            from .symindex import open_index

            with open_index(root) as index:
                stats = index.refresh()
                with load_network(root, index, stats, "all") as net:
                    seen: set[str] = set()
                    for rel in java_rels:
                        for item in net.dependents(Node(net.this.name, rel), depth):
                            if item.node.repo == net.this.name:
                                continue
                            shown = net.show(item.node)
                            if shown in seen:
                                continue
                            seen.add(shown)
                            dependents.append({
                                "repo": item.node.repo,
                                "path": shown,
                                "depth": item.depth,
                                "via": net.show(item.via),
                            })
                    notes.extend(line.removeprefix("note: ") for line in net.lines() if line.startswith("note: "))
        except Exception as e:
            notes.append(f"cross-repo dependents unavailable ({type(e).__name__})")

    if links:
        try:
            from .coords import build_project
            from .insights.multi import _discovery, _version_comparison, latest_tag

            net, _skipped = _discovery(root)
            projects = {m.name: build_project(m.root) for m in net.members if m.live}
            tags = {m.name: latest_tag(m.root) for m in net.members if m.live}
            for src in net.members:
                if not src.live:
                    continue
                for tgt in net.members:
                    if not tgt.live or src.name == tgt.name:
                        continue
                    for dep, artifact in declarations(projects.get(src.name), projects.get(tgt.name)):
                        used = tags.get(tgt.name) or artifact.version
                        verdict = _version_comparison(dep.kind, dep.version, used)
                        if verdict == "skew":
                            skew_rows.append({
                                "source": src.name,
                                "target": tgt.name,
                                "artifact": dep.artifact,
                                "declared": dep.version,
                                "actual": used,
                            })
        except Exception as e:
            notes.append(f"version skew check unavailable ({type(e).__name__})")

    dependents.sort(key=lambda r: (r["depth"], r["path"]))
    skew_rows.sort(key=lambda r: (r["source"], r["target"], r["artifact"]))
    return dependents, skew_rows, notes


_JAVA_PKG_RE = re.compile(r"^\s*package\s+([A-Za-z_][\w.]*)\s*;", re.M)


def _java_package_of(root: Path, rel: str, fallback_bytes: bytes | None = None) -> str:
    data: bytes | None = fallback_bytes
    if data is None:
        p = root / rel
        if p.is_file():
            try:
                data = p.read_bytes()
            except OSError:
                data = None
    if not data:
        return ""
    m = _JAVA_PKG_RE.search(data[:4096].decode("utf-8", "replace"))
    return m.group(1) if m else ""


def _exact_bytecode_impact(
    root: Path,
    java_rels: list[str],
    sig_changes: list[SignatureChange],
    *,
    classes: list[str] | None = None,
    symbol: str | None = None,
    old_bytes_by_rel: dict[str, bytes | None] | None = None,
) -> tuple[list[dict], list[dict], bool, str | None]:
    """Look up exact Java callers and implementers from compiled classes when present.

    Returns ``(caller_rows, implementer_rows, used_exact, note)``. Never runs javac or fails if no build exists.
    """
    import argparse

    from . import bytecode
    from .bytecode import ACC_PRIVATE, ACC_STATIC, display_class, readable_params
    from .commands import exact as exact_cmd

    try:
        sources = exact_cmd._sources(root, classes)
    except DxError:
        return [], [], False, "no compiled Java classes found (compile once for exact bytecode callers/implementers)"
    try:
        loaded = bytecode.load_classes(root, sources, root / ".dixit")
    except DxError as e:
        return [], [], False, str(e)
    world = exact_cmd._World(loaded.classes)

    callers: list[dict] = []
    implementers: list[dict] = []

    type_names: list[str] = []
    method_targets: list[tuple[str, str]] = []  # (Class, method)
    pkg_cache: dict[str, str] = {}

    def qualify_java(rel: str, name: str) -> str:
        if rel not in pkg_cache:
            pkg_cache[rel] = _java_package_of(root, rel, (old_bytes_by_rel or {}).get(rel))
        pkg = pkg_cache[rel]
        return f"{pkg}.{name}" if pkg and not name.startswith(pkg + ".") else name

    if symbol:
        if "." in symbol or "#" in symbol:
            sep = "#" if "#" in symbol else "."
            owner, _, member = symbol.rpartition(sep)
            if owner and member:
                method_targets.append((owner, member))
                type_names.append(owner)
        else:
            type_names.append(symbol)
    else:
        for ch in sig_changes:
            if not ch.rel.endswith(".java"):
                continue
            if ch.kind in _TYPE_KINDS:
                fq = f"{ch.container}.{ch.name}" if ch.container else ch.name
                type_names.append(qualify_java(ch.rel, fq))
            elif ch.container:
                method_targets.append((qualify_java(ch.rel, ch.container), ch.name))
        for rel in java_rels:
            data = None
            p = root / rel
            if p.is_file():
                try:
                    data = p.read_bytes()
                except OSError:
                    data = None
            if data is None and old_bytes_by_rel:
                data = old_bytes_by_rel.get(rel)
            if not data:
                continue
            try:
                outline = parse_source(rel, data)
            except Exception:
                continue
            for m in outline.members:
                if m.depth == 0 and m.kind in _TYPE_KINDS:
                    type_names.append(qualify_java(rel, m.name))

    def _collect_callers(target_cls: str, tm: dict) -> None:
        key = (tm["name"], tm["desc"])
        exact_only = bool(tm["flags"] & ACC_PRIVATE) or tm["name"] in ("<init>", "<clinit>")
        is_static = bool(tm["flags"] & ACC_STATIC)
        bridge_descs = set() if exact_only or is_static else set(exact_cmd._bridges(world, target_cls, tm))

        def classify(kind: str, ref_kind: str, owner: str, name: str, desc: str) -> tuple[str, str] | None:
            same = (name, desc) == key
            erased = name == key[0] and desc in bridge_descs
            if not (same or erased):
                return None
            if same and owner == target_cls:
                return ("names-target", "")
            if exact_only:
                return None
            virtual = (kind in ("invokevirtual", "invokeinterface")
                       or (kind == "invokedynamic" and ref_kind in exact_cmd._VIRTUAL_REFS))
            if owner != target_cls and owner in world.ancestors(target_cls):
                if is_static or not virtual or not world.overridable_by(owner, (name, desc), target_cls):
                    return None
                return ("may-dispatch", owner)
            if not same:
                return ("may-dispatch", owner) if owner == target_cls and virtual else None
            if target_cls in world.ancestors(owner) and world.resolve_method(owner, key) == target_cls:
                return ("resolves-to-target", owner)
            return None

        groups: dict[tuple[str, str, str, str, str], int] = {}
        own_bridges = {(key[0], d) for d in bridge_descs}
        for cname, facts in world.classes.items():
            for m in facts["methods"]:
                if cname == target_cls and (m["name"], m["desc"]) in own_bridges:
                    continue
                for kind, owner, name, desc, ref_kind, _in_lambda in m["calls"]:
                    hit = classify(kind, ref_kind, owner, name, desc)
                    if hit is None or hit[1] == exact_cmd.OBJECT:
                        continue
                    g = (hit[0], cname, m["name"], m["desc"], hit[1])
                    groups[g] = groups.get(g, 0) + 1

        target_str = f"{display_class(target_cls)}.{tm['name']}{readable_params(tm['desc'])}"
        for (relation, cname, mname, mdesc, via), count in groups.items():
            caller_str = f"{display_class(cname)}.{mname}{readable_params(mdesc)}"
            seen_key = (target_str, caller_str, relation)
            if seen_key in seen_callers:
                continue
            seen_callers.add(seen_key)
            line = world.declared[cname][(mname, mdesc)]["line"]
            source = world.classes[cname]["source"]
            loc = ""
            if source and line is not None:
                pkg = cname.rsplit("/", 1)[0] + "/" if "/" in cname else ""
                loc = f"{pkg}{source}:{line}"
            callers.append({
                "target": target_str,
                "caller": caller_str,
                "calls": count,
                "relation": relation,
                "via": display_class(via) if via else "",
                "source": loc,
            })

    seen_callers: set[tuple[str, str, str]] = set()
    for cls_name, method_name in dict.fromkeys(method_targets):
        try:
            found, _notes = exact_cmd._pick_target(
                world, argparse.Namespace(target=f"{cls_name}.{method_name}", desc=None),
            )
        except DxError:
            continue
        for target_cls, tm in found[:exact_cmd.CALLERS_MAX_OVERLOADS]:
            _collect_callers(target_cls, tm)

    universe = set(world.classes)
    for name in world.classes:
        universe.update(world.supers(name))

    seen_impls: set[tuple[str, str]] = set()
    for tname in dict.fromkeys(type_names):
        matches = world.resolve(tname, universe)
        for target in matches:
            shown_target = display_class(target)
            for name in world.classes:
                if name == target or target not in world.ancestors(name):
                    continue
                shown_sub = display_class(name)
                if (shown_target, shown_sub) in seen_impls:
                    continue
                seen_impls.add((shown_target, shown_sub))
                direct = target in world.supers(name)
                via = ([] if direct else
                       sorted(display_class(s) for s in world.supers(name) if target in world.ancestors(s)))
                implementers.append({
                    "type": shown_target,
                    "implementer": shown_sub,
                    "via": ", ".join(via),
                })

    callers.sort(key=lambda r: (r["target"], r["relation"], r["caller"]))
    implementers.sort(key=lambda r: (r["type"], r["implementer"]))
    return callers, implementers, True, None


def _affected_tests_for(root: Path, rels: list[str], local_deps: list[dict]) -> list[dict]:
    """Return ``[{"path": ..., "how": ...}]`` reusing ``dx affected``'s rules."""
    from .commands.affected import _by_name, _looks_like_test, _python_test_files, _test_files

    tests = _test_files(root)
    if any(r.endswith(".py") for r in rels):
        tests += _python_test_files(root)
    rows: dict[str, str] = {}
    for rel in rels:
        if _looks_like_test(rel):
            rows.setdefault(rel, "changed")
        if rel.endswith((".java", ".py")):
            for t in _by_name(Path(rel).stem, tests):
                rows.setdefault(t, "convention")
    for dep in local_deps:
        if _looks_like_test(dep["path"]):
            rows.setdefault(dep["path"], "import-resolved")
    return [{"path": path, "how": how} for path, how in sorted(rows.items())]


def _merge_rows(base: list[dict], extra: list[dict], key_fields: tuple[str, ...]) -> list[dict]:
    seen = {tuple(r.get(f, "") for f in key_fields) for r in base}
    out = list(base)
    for row in extra:
        k = tuple(row.get(f, "") for f in key_fields)
        if k not in seen:
            seen.add(k)
            out.append(row)
    return out


def _scip_exact_impact(
    root: Path,
    rels: list[str],
    sig_changes: list[SignatureChange],
    *,
    scip_file: str | None = None,
    symbol: str | None = None,
) -> tuple[list[dict], list[dict], bool, list[str]]:
    """Query exact callers/implementers from a local ``index.scip`` when present."""
    from . import scip

    scip_path = scip.find_scip_file(root, scip_file)
    if scip_path is None:
        return [], [], False, []
    index = scip.load_scip(root, scip_path)
    notes: list[str] = []
    stale = index.stale_note()
    if stale:
        notes.append(stale.removeprefix("note: "))

    caller_queries: list[str] = []
    type_queries: list[str] = []
    if symbol:
        caller_queries.append(symbol)
        type_queries.append(symbol.rpartition(".")[0] if "." in symbol else symbol)
    else:
        for ch in sig_changes:
            fq = f"{ch.container}.{ch.name}" if ch.container else ch.name
            if ch.kind in _TYPE_KINDS:
                type_queries.append(fq)
            else:
                caller_queries.append(fq)
        for rel in rels:
            if Path(rel).suffix.lower() not in OUTLINERS:
                continue
            try:
                outline = parse_source(rel, (root / rel).read_bytes())
            except Exception:
                continue
            for m in outline.members:
                if m.depth == 0 and m.kind in _TYPE_KINDS:
                    type_queries.append(m.name)

    callers: list[dict] = []
    seen_c: set[tuple[str, str, str]] = set()
    for q in dict.fromkeys(caller_queries):
        rows, _targets = scip.find_callers(index, q)
        for r in rows:
            k = (r["target"], r["caller"], r["source"])
            if k not in seen_c:
                seen_c.add(k)
                callers.append(r)

    implementers: list[dict] = []
    seen_i: set[tuple[str, str]] = set()
    for q in dict.fromkeys(type_queries):
        rows, _targets = scip.find_implementers(index, q)
        for r in rows:
            k = (r["type"], r["implementer"])
            if k not in seen_i:
                seen_i.add(k)
                implementers.append(r)

    callers.sort(key=lambda r: (r["target"], r["caller"], r["source"]))
    implementers.sort(key=lambda r: (r["type"], r["implementer"]))
    return callers, implementers, True, notes


def _lsp_exact_impact(
    root: Path,
    rels: list[str],
    sig_changes: list[SignatureChange],
    *,
    symbol: str | None = None,
) -> tuple[list[dict], list[dict], bool, list[str]]:
    """Query exact callers/implementers via opt-in local LSP servers (read-only over stdio)."""
    from . import lsp

    callers: list[dict] = []
    implementers: list[dict] = []
    notes: list[str] = []
    servers_used: set[str] = set()
    used_any = False

    targets_c: list[tuple[str, str, str]] = []  # (rel, name, container)
    targets_t: list[tuple[str, str]] = []       # (rel, type_name)

    if symbol and rels:
        if "#" in symbol:
            cont, _, name = symbol.rpartition("#")
        elif "." in symbol:
            cont, _, name = symbol.rpartition(".")
        else:
            cont, name = "", symbol
        for rel in rels:
            targets_c.append((rel, name, cont))
            if not cont:
                targets_t.append((rel, name))
            else:
                targets_t.append((rel, cont.rsplit(".", 1)[-1]))
    else:
        for ch in sig_changes:
            if ch.kind in _TYPE_KINDS:
                targets_t.append((ch.rel, ch.name))
            else:
                targets_c.append((ch.rel, ch.name, ch.container))
        for rel in rels:
            if Path(rel).suffix.lower() not in OUTLINERS:
                continue
            try:
                outline = parse_source(rel, (root / rel).read_bytes())
            except Exception:
                continue
            for m in outline.members:
                if m.depth == 0 and m.kind in _TYPE_KINDS:
                    targets_t.append((rel, m.name))

    seen_c: set[tuple[str, str, str]] = set()
    for rel, name, cont in dict.fromkeys(targets_c):
        try:
            rows, srv = lsp.query_callers(root, rel, name, container=cont)
            used_any = True
            servers_used.add(srv)
            for r in rows:
                k = (r["target"], r["caller"], r["source"])
                if k not in seen_c:
                    seen_c.add(k)
                    callers.append(r)
        except DxError as e:
            notes.append(str(e))

    seen_i: set[tuple[str, str]] = set()
    for rel, tname in dict.fromkeys(targets_t):
        try:
            rows, srv = lsp.query_implementers(root, rel, tname)
            used_any = True
            servers_used.add(srv)
            for r in rows:
                k = (r["type"], r["implementer"])
                if k not in seen_i:
                    seen_i.add(k)
                    implementers.append(r)
        except DxError as e:
            notes.append(str(e))

    if servers_used:
        notes.insert(0, f"exact callers/implementers queried via opt-in local LSP ({', '.join(sorted(servers_used))})")
    callers.sort(key=lambda r: (r["target"], r["caller"], r["source"]))
    implementers.sort(key=lambda r: (r["type"], r["implementer"]))
    return callers, implementers, used_any, list(dict.fromkeys(notes))


def _resolve_symbol_files(root: Path, symbol: str, *, scip_file: str | None = None) -> list[str]:
    """Find defining files of ``symbol`` (``Type`` or ``Type.member``) across Java, Python, and SCIP indexes."""
    from .commands.symbols import _parse_query, _qualified, _owner

    qualifier, simple, member_only = _parse_query(symbol)
    found: set[str] = set()
    try:
        from .symindex import open_index

        with open_index(root) as idx:
            idx.refresh()
            for d in idx.definitions(simple):
                if _qualified(_owner(d), qualifier) and not (member_only and d.kind in _TYPE_KINDS):
                    found.add(d.path)
    except Exception:
        pass
    try:
        from .pyindex import open_py_index, with_modules

        with open_py_index(root) as py:
            st = py.refresh()
            if st.files:
                for d in with_modules(py.definitions(simple), set(py.files())):
                    if _qualified(_owner(d), qualifier) and not (member_only and d.kind in _TYPE_KINDS):
                        found.add(d.path)
    except Exception:
        pass
    if not found:
        try:
            from . import scip

            sp = scip.find_scip_file(root, scip_file)
            if sp is not None:
                sidx = scip.load_scip(root, sp)
                for _sym, info in sidx.symbols.items():
                    if scip._matches_query(info["qualified"], info["simple"], symbol):
                        for rel, _line in info["defs"]:
                            if (root / rel).is_file():
                                found.add(rel)
        except Exception:
            pass
    return sorted(found)


def analyze_impact(
    root: Path,
    *,
    targets: list[str] | None = None,
    base: str | None = None,
    depth: int = 1,
    include_repos: bool = True,
    classes: list[str] | None = None,
    scip_file: str | None = None,
    use_lsp: bool = False,
    history: list[tuple[str, str, list[str]]] | None = None,
) -> dict:
    """Compute unified semantic & evolutionary impact for files, ``<base>..HEAD``, working tree, or a symbol."""
    root = Path(root).resolve()
    if depth < 1 or depth > 5:
        raise DxError("--depth must be between 1 and 5")

    symbol_query: str | None = None
    file_args: list[str] | None = None
    if targets:
        # Distinguish file path(s) from a single symbol query (e.g. Shape.area or Shape).
        if len(targets) == 1 and not (Path(targets[0]).is_file() or (root / targets[0]).is_file()):
            symbol_query = targets[0].strip()
        else:
            file_args = list(targets)

    notes: list[str] = []
    if symbol_query is not None:
        defining = _resolve_symbol_files(root, symbol_query, scip_file=scip_file)
        if not defining and not classes and not scip_file:
            from . import scip as _scip_mod

            if _scip_mod.find_scip_file(root) is None:
                raise DxError(f"no file or symbol found for '{symbol_query}'")
        entries, scope = (diff_entries(root, file_args=defining) if defining else ([], symbol_query))
        scope = symbol_query
    else:
        entries, scope = diff_entries(root, base=base, file_args=file_args)

    rels = [e.rel for e in entries]
    sig_changes: list[SignatureChange] = []
    for e in entries:
        sig_changes.extend(detect_signature_changes(e.rel, e.old_bytes, e.new_bytes))

    local_deps, known_edges, dep_notes = _local_dependents(root, rels, depth)
    notes.extend(dep_notes)

    java_rels = [r for r in rels if r.endswith(".java")]
    cross_deps: list[dict] = []
    skew_rows: list[dict] = []
    if include_repos:
        cross_deps, skew_rows, x_notes = _cross_repo_dependents_and_skew(root, java_rels, depth)
        notes.extend(x_notes)

    callers: list[dict] = []
    implementers: list[dict] = []
    used_exact = False

    # Tier 1: compiled Java bytecode (when classes exist or --classes passed, unless explicit --scip overrides).
    old_by_rel = {e.rel: e.old_bytes for e in entries}
    if (java_rels or classes or (symbol_query and not scip_file and not use_lsp)) and not scip_file:
        callers, implementers, used_exact, exact_note = _exact_bytecode_impact(
            root, java_rels, sig_changes, classes=classes, symbol=symbol_query, old_bytes_by_rel=old_by_rel,
        )
        if exact_note and not use_lsp:
            from . import scip as _scip_check

            if _scip_check.find_scip_file(root) is None:
                notes.append(exact_note)

    # Tier 2: opt-in local LSP (explicit --lsp).
    if use_lsp and (not used_exact or any(not r.endswith(".java") for r in rels)):
        lsp_c, lsp_i, lsp_used, lsp_notes = _lsp_exact_impact(root, rels, sig_changes, symbol=symbol_query)
        if lsp_used:
            used_exact = True
            callers = _merge_rows(callers, lsp_c, ("target", "caller", "source"))
            implementers = _merge_rows(implementers, lsp_i, ("type", "implementer"))
        notes.extend(lsp_notes)

    # Tier 3: local SCIP index (explicit --scip or auto-detected index.scip when not already exact).
    if scip_file or not used_exact:
        scip_c, scip_i, scip_used, scip_notes = _scip_exact_impact(
            root, rels, sig_changes, scip_file=scip_file, symbol=symbol_query,
        )
        if scip_used:
            used_exact = True
            callers = _merge_rows(callers, scip_c, ("target", "caller", "source"))
            implementers = _merge_rows(implementers, scip_i, ("type", "implementer"))
            notes.extend(scip_notes)

    missing_coupling = strong_coupling_missing(root, rels, history=history, known_edges=known_edges)
    affected_tests = _affected_tests_for(root, rels, local_deps)

    if used_exact and (callers or implementers):
        precision = "exact"
    elif local_deps or cross_deps or any(t["how"] == "import-resolved" for t in affected_tests):
        precision = "import-resolved"
    elif sig_changes or entries:
        precision = "syntax"
    else:
        precision = "git"

    return {
        "repository": root.name,
        "scope": scope,
        "precision": precision,
        "origin": "fresh",
        "files": rels,
        "signature_changes": [
            {
                "file": c.rel, "kind": c.kind, "container": c.container, "name": c.name,
                "change": c.change, "old_signature": c.old_signature, "new_signature": c.new_signature,
            }
            for c in sig_changes
        ],
        "callers": callers,
        "implementers": implementers,
        "dependents": local_deps,
        "cross_repo_dependents": cross_deps,
        "version_skew": skew_rows,
        "missing_coupling": missing_coupling,
        "affected_tests": affected_tests,
        "notes": list(dict.fromkeys(notes)),
    }


def format_impact(report: dict, *, command: str = "impact", brief: bool = False) -> str:
    """Format an impact dictionary into concise, header-compliant terminal output."""
    from .commands.affected import CAVEAT

    cap = 10 if brief else 50
    files = report["files"]
    header = (f"# {report['repository']}  {command}  {report['scope']}  "
              f"{len(files)} file(s)  {report['precision']}  {report['origin']}")
    lines = [header]

    if not files and not report["callers"] and not report["implementers"]:
        lines.append("no changed files found")
        for note in report["notes"]:
            lines.append(f"note: {note}")
        return "\n".join(lines) + "\n"

    if files:
        shown_files = files[:cap]
        lines.append(f"files ({len(files)}): " + ", ".join(shown_files)
                     + (f" (+{len(files) - cap} more)" if len(files) > cap else ""))

    sigs = report["signature_changes"]
    if sigs:
        lines.append(f"changed public signatures ({len(sigs)}):")
        for c in sigs[:cap]:
            owner = f"{c['container']}." if c["container"] else ""
            detail = f"{c['old_signature']} -> {c['new_signature']}" if c["change"] == "modified" else c["old_signature"]
            lines.append(f"  {c['file']}  [{c['change']}]  {owner}{c['name']}: {detail}")
        if len(sigs) > cap:
            lines.append(f"  +{len(sigs) - cap} more signature change(s)")

    callers = report["callers"]
    if callers:
        lines.append(f"exact callers ({len(callers)}):")
        for row in callers[:cap]:
            via = f" via {row['via']}" if row["via"] else ""
            src = f"  {row['source']}" if row["source"] else ""
            lines.append(f"  {row['caller']} -> {row['target']}  ({row['calls']}x, {row['relation']}{via}){src}")
        if len(callers) > cap:
            lines.append(f"  +{len(callers) - cap} more caller(s)")

    impls = report["implementers"]
    if impls:
        lines.append(f"exact implementers ({len(impls)}):")
        for row in impls[:cap]:
            via = f" via {row['via']}" if row["via"] else ""
            lines.append(f"  {row['implementer']} implements {row['type']}{via}")
        if len(impls) > cap:
            lines.append(f"  +{len(impls) - cap} more implementer(s)")

    deps = report["dependents"]
    if deps:
        lines.append(f"local dependents ({len(deps)}):")
        for row in deps[:cap]:
            lines.append(f"  {row['path']}  (depth {row['depth']}, via {row['via']})")
        if len(deps) > cap:
            lines.append(f"  +{len(deps) - cap} more dependent(s)")

    xdeps = report["cross_repo_dependents"]
    if xdeps:
        lines.append(f"cross-repo dependents ({len(xdeps)}):")
        for row in xdeps[:cap]:
            lines.append(f"  {row['path']}  (depth {row['depth']}, via {row['via']})")
        if len(xdeps) > cap:
            lines.append(f"  +{len(xdeps) - cap} more cross-repo dependent(s)")

    skew = report["version_skew"]
    if skew:
        lines.append(f"version skew ({len(skew)}):")
        for row in skew[:cap]:
            lines.append(f"  {row['source']} -> {row['target']}  {row['artifact']}: "
                         f"declared {row['declared']} vs {row['actual']}")

    coupling = report["missing_coupling"]
    if coupling:
        lines.append(f"strong git coupling missing from change (>=60%, {len(coupling)}):")
        for row in coupling[:cap]:
            pct = round(row["degree"] * 100)
            tag = "hidden" if row["hidden"] else "coupled"
            lines.append(f"  {row['partner']}  ({pct}%, {row['shared']}/{row['source_commits']} commits with "
                         f"{row['source']}, {tag})")
        if len(coupling) > cap:
            lines.append(f"  +{len(coupling) - cap} more coupled file(s)")

    tests = report["affected_tests"]
    if tests:
        lines.append(f"affected tests ({len(tests)}):")
        for row in tests[:cap]:
            lines.append(f"  {row['path']}  {row['how']}")
        if len(tests) > cap:
            lines.append(f"  +{len(tests) - cap} more test(s)")
        lines.append(f"note: {CAVEAT}")

    for note in report["notes"]:
        lines.append(f"note: {note}")
    return "\n".join(lines) + "\n"
