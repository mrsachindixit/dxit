"""First-version multi-repository facts for ``dx insights report --repo``.

Only verified ``dx link`` edges are followed. The current checkout and direct links may use their
normal writable caches; indirect checkouts are always read-only on disk and refresh cache misses (and
symbol indexes) in memory. Absolute roots and raw retained history stay in this module and never enter
the JSON document. Public paths remain ``<repo>:<path>``.
"""

from __future__ import annotations

import bisect
import itertools
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..common import DxError, git_dir
from .data import (
    DEFAULT_HISTORY_CAP,
    _now,
    _week_key,
    build_facts,
    load_history_snapshot,
    validate_since,
)

NETWORK_TEST_NOTE = "The repository network has not yet been tested on a real multi-repository setup."
NO_GRAPH_NOTE = "Code graph skipped with --no-graph; neither writable symbol index was opened or built."
TICKET = re.compile(r"[A-Z][A-Z0-9]+-\d+")
COUPLING_WINDOW = timedelta(days=7)
COUPLING_EVIDENCE_CAP = 40


def _skip(reason: str, kind: str = "unusable", name: str = "") -> dict:
    return {"name": name, "kind": kind, "reason": reason}


def _discovery(root: Path):
    """Use the same trusted, bounded link walk as the other network answers; never parse link output."""
    from ..links import artifact_id, repo_name
    from ..network import Member, Network, _walk_links

    net = Network(Path(root))
    net.members.append(Member(repo_name(root), "this", root=Path(root), artifact=artifact_id(root), writable=True))
    _walk_links(root, net.this, net)
    skipped = []
    for line in net.skipped:
        reason = line.removeprefix("skipped: ")
        kind = "missing" if "not a folder" in reason else "stale" if "not a repository root" in reason else "unusable"
        skipped.append(_skip(reason, kind))
    skipped += [_skip(note.removeprefix("note: "), "unverified") for note in net.notes]

    # Imported metadata is evidence for other dx answers, never a live checkout for this report.
    from ..imported import load_imported_checked

    imported, bad = load_imported_checked(root)
    for item in imported:
        skipped.append(_skip("imported metadata is not a live local checkout", "imported", item.name))
    for name, reason in bad:
        skipped.append(_skip(f"imported metadata is unusable: {reason}", "imported", name))
    return net, skipped


def _selected(net, value: str) -> list:
    from ..links import usable_name

    if value == "auto":
        return list(net.members) if len(net.members) > 1 else [net.this]
    if value == ".":
        return [net.this]
    if value == "all":
        return list(net.members)
    if not isinstance(value, str) or not value.strip():
        raise DxError("--repo must be 'all', '.', or a comma-separated list of repository names")
    chosen = []
    seen = set()
    for part in value.split(","):
        name = part.strip()
        if not name or name != part or not usable_name(name) or name == "all":
            raise DxError("--repo must be 'all', '.', or a comma-separated list of repository names")
        member = net.resolve(name)
        if member is None or not member.live:
            raise DxError(f"no live linked repository named '{name}'")
        if member.name not in seen:
            chosen.append(member)
            seen.add(member.name)
    if net.this.name not in seen:
        chosen.insert(0, net.this)
    return chosen


def _version_key(tag: str) -> tuple:
    """Natural version ordering: v1.10 follows v1.9; text breaks non-numeric ties."""
    return tuple((0, int(part), "") if part.isdigit() else (1, 0, part)
                 for part in re.split(r"(\d+)", tag) if part), tag


def latest_tag(root: Path) -> str | None:
    """The naturally greatest clean version tag in the repository, including tags behind HEAD.

    Decorations come from one allow-listed ``git log`` call over all tags, without reading file
    contents or running a tag/ref command.
    """
    from ..githistory import git
    from ..imported import TAG, is_clean

    code, out = git(root, "log", "--tags", "--no-walk", "--no-show-signature", "--decorate=short",
                    "--format=%H%x00%D", "--")
    if code != 0:
        return None
    tags = set()
    for line in out.splitlines():
        _commit, _nul, decoration = line.partition("\x00")
        for ref in decoration.split(", "):
            if ref.startswith("tag: "):
                tag = ref[len("tag: "):].strip()
                if TAG.fullmatch(tag) and is_clean(tag):
                    tags.add(tag)
    return max(tags, key=_version_key) if tags else None


def _numeric_version(value: str) -> tuple[int, ...] | None:
    match = re.fullmatch(r"v?(\d+(?:\.\d+)*)", value.strip())
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def _plain_versions_match(declared: str, actual: str) -> bool:
    left, right = _numeric_version(declared), _numeric_version(actual)
    if left is not None and right is not None:
        size = max(len(left), len(right))
        return left + (0,) * (size - len(left)) == right + (0,) * (size - len(right))
    return declared.strip().removeprefix("v") == actual.strip().removeprefix("v")


def _version_comparison(kind: str, declared: str, actual: str) -> str:
    """``matches``, ``skew``, or ``unknown``; an unevaluated range is never false skew."""
    from ..coords import in_range

    if not declared or not actual:
        return "unknown"
    verdict = in_range(kind, declared, actual)
    if verdict is True:
        return "matches"
    if verdict is False:
        return "skew"
    if verdict == "plain":
        return "matches" if _plain_versions_match(declared, actual) else "skew"
    return "unknown"


def _open_network_indexes(net, members, facts_by_name: dict, notes: list[str]) -> list:
    """Open Java indexes only when the code graph was requested, preserving every cache boundary."""
    from ..network import _vet
    from ..symindex import open_index
    from .graph import open_read_only_graph_index

    opened = []
    for member in members:
        facts = facts_by_name[member.name]
        if not any(row["name"] == "java" for row in facts["languages"]):
            continue
        try:
            if member.writable:
                index = open_index(member.root)
                index.refresh()
            else:
                index, _stats, _metadata = open_read_only_graph_index(member.root, "java")
            member.index = index
            _vet(member)
            opened.append(index)
        except (DxError, OSError, sqlite3.Error):
            if member.index is not None:
                member.index.close()
                member.index = None
            notes.append(f"{member.name}: Java code-use counts are unavailable; declarations remain included.")
    return opened


def _structured_edges(net, members, projects: dict, tags: dict, graph_enabled: bool, notes: list[str]) -> list[dict]:
    """Network uses edges plus structured coordinate/version evidence (never parsed display evidence)."""
    from ..links import declarations

    for member in members:
        net._projects[id(member)] = projects[member.name]
    opened = _open_network_indexes(net, members, {m.name: m.facts for m in members}, notes) if graph_enabled else []
    try:
        raw_edges = net.edges()
    finally:
        for index in opened:
            index.close()
        for member in members:
            member.index = None
    rows = []
    for edge in raw_edges:
        evidence = []
        for dependency, artifact in declarations(projects[edge.source], projects[edge.target]):
            used = tags[edge.target] or artifact.version
            source = "latest tag" if tags[edge.target] else "project version" if artifact.version else "unavailable"
            comparison = _version_comparison(dependency.kind, dependency.version, used)
            evidence.append({
                "kind": dependency.kind,
                "group": dependency.group,
                "artifact": dependency.artifact,
                "scope": dependency.scope,
                "declared_version": dependency.version,
                "project_version": artifact.version,
                "used_version": used,
                "version_source": source,
                "comparison": comparison,
                "skew": comparison == "skew",
            })
        rows.append({
            "source": edge.source,
            "target": edge.target,
            "relation": "uses",
            "files": edge.files,
            "code_use_checked": not edge.no_index,
            "declarations": evidence,
            "version_skew": any(row["skew"] for row in evidence),
        })
    rows.sort(key=lambda row: (row["source"], row["target"]))
    return rows


def _week_domain(snapshots: dict) -> list[str]:
    keys = [_week_key(commit["date"]) for snapshot in snapshots.values() for commit in snapshot[0]]
    if not keys:
        return []
    current = datetime.strptime(min(keys), "%Y-%m-%d").date()
    end = datetime.strptime(max(keys), "%Y-%m-%d").date()
    weeks = []
    while current <= end:
        weeks.append(current.isoformat())
        current += timedelta(days=7)
    return weeks


def _languages(facts: dict) -> list[dict]:
    names = facts["files"]["languages"]
    totals: dict[str, dict] = {}
    for raw in facts["files"]["rows"]:
        name = names[raw[1]] if 0 <= raw[1] < len(names) else "other"
        row = totals.setdefault(name, {"language": name, "files": 0, "lines": 0})
        row["files"] += 1
        row["lines"] += raw[3]
    return sorted(totals.values(), key=lambda row: (-row["lines"], row["language"]))


def _knowledge_risk(facts: dict) -> dict:
    rows = facts["files"]["rows"]
    owned = sum(1 for raw in rows if raw[10] >= 0)
    loss = sum(1 for raw in rows if raw[12])
    return {
        "measured_files": len(rows),
        "files_with_main_author": owned,
        "files_without_main_author": len(rows) - owned,
        "knowledge_loss_files": loss,
        "knowledge_loss_share_of_owned": round(loss / owned, 4) if owned else None,
        "inactive_days": facts["knowledge"]["inactive_days"],
    }


def _portfolio_bus_factor(facts: dict) -> int | None:
    ownership: Counter[int] = Counter()
    for _path, author, weight in facts["files"]["ownership"]:
        ownership[author] += weight
    total = sum(ownership.values())
    if not total:
        return None
    covered = 0
    for factor, (_author, weight) in enumerate(sorted(ownership.items(), key=lambda row: (-row[1], row[0])), 1):
        covered += weight
        if covered >= total / 2:
            return factor
    return None


def _repository_row(member, facts: dict, snapshot, weeks: list[str], tag: str | None, project) -> dict:
    counts = Counter(_week_key(commit["date"]) for commit in snapshot[0])
    artifacts = [] if project is None else [{
        "kind": artifact.kind,
        "group": artifact.group,
        "artifact": artifact.artifact,
        "version": artifact.version,
    } for artifact in project.artifacts]
    return {
        "name": member.name,
        "kind": member.kind,
        "label": member.label,
        "depth": member.depth,
        "cache_writable": member.writable,
        "files": facts["totals"]["files"],
        "lines": facts["totals"]["lines"],
        "commits": len(snapshot[0]),
        "active_developers_30": facts["totals"]["active_developers_30"],
        "active_developers_90": facts["totals"]["active_developers_90"],
        "languages": _languages(facts),
        "weeks": [{"week": week, "commits": counts[week]} for week in weeks],
        "top_hotspot": dict(facts["hotspots"][0]) if facts["hotspots"] else None,
        "knowledge": _knowledge_risk(facts),
        "bus_factor": _portfolio_bus_factor(facts),
        "last_commit": facts["repository"]["last_commit"],
        "index_freshness": facts["index"]["freshness"],
        "index_status": facts["index"]["status"],
        "latest_tag": tag,
        "project_artifacts": artifacts,
    }


def _people(snapshots: dict, order: list[str], labels: dict, now: datetime) -> list[dict]:
    by_author: dict[str, dict[str, dict]] = defaultdict(dict)
    cut30, cut90 = (now - timedelta(days=30)).date().isoformat(), (now - timedelta(days=90)).date().isoformat()
    for name in order:
        commits = snapshots[name][0]
        grouped: dict[str, list[dict]] = defaultdict(list)
        for commit in commits:
            grouped[commit["author"]].append(commit)
        for author, rows in grouped.items():
            dates = [commit["date"] for commit in rows]
            by_author[author][name] = {
                "repository": name,
                "commits": len(rows),
                "lines_changed": sum((entry["added"] or 0) + (entry["deleted"] or 0)
                                     for commit in rows for entry in commit["files"]),
                "first_commit": min(date[:10] for date in dates),
                "last_commit": max(date[:10] for date in dates),
                "active_30": any(commit["date"][:10] >= cut30 for commit in rows),
                "active_90": any(commit["date"][:10] >= cut90 for commit in rows),
            }
    people = []
    for raw_name, repositories in by_author.items():
        if len(repositories) < 2:
            continue
        shown = labels.get(raw_name, raw_name)
        evidence = [repositories[name] for name in order if name in repositories]
        people.append({
            "author": shown,
            "repository_count": len(evidence),
            "commits": sum(row["commits"] for row in evidence),
            "repositories": evidence,
        })
    people.sort(key=lambda row: (-row["repository_count"], -row["commits"], row["author"]))
    return people


def _ticket_events(snapshots: dict):
    tickets: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for repo, snapshot in snapshots.items():
        for commit in snapshot[0]:
            found = sorted(set(TICKET.findall(commit["subject"])))
            if not found:
                continue
            stamp = datetime.fromisoformat(commit["date"]).astimezone(timezone.utc)
            from ..languages import language_of

            event = {
                "repository": repo,
                "hash": commit["hash"],
                "date": commit["date"],
                "subject": commit["subject"][:100],
                "tickets": found,
                "languages": sorted({language_of(entry["path"]) or "other" for entry in commit["files"]}),
                "timestamp": stamp.timestamp(),
            }
            for ticket in found:
                tickets[ticket][repo].append(event)
    for repositories in tickets.values():
        for events in repositories.values():
            events.sort(key=lambda event: (event["timestamp"], event["hash"]))
    return tickets


def _matching_events(events: list[dict], other: list[dict]) -> list[dict]:
    """Events with at least one counterpart in the inclusive seven-day window, in O(n log m)."""
    times = [event["timestamp"] for event in other]
    window = COUPLING_WINDOW.total_seconds()
    matched = []
    for event in events:
        left = bisect.bisect_left(times, event["timestamp"] - window)
        right = bisect.bisect_right(times, event["timestamp"] + window)
        if left < right:
            matched.append(event)
    return matched


def _public_event(event: dict) -> dict:
    return {key: event[key] for key in ("repository", "hash", "date", "subject", "tickets", "languages")}


def _coupling_languages(events: list[dict], a: str, b: str) -> dict:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for event in events:
        for language in event["languages"]:
            grouped[language].append(event)
    result = {}
    for language, selected in grouped.items():
        repositories = {event["repository"] for event in selected}
        if a not in repositories or b not in repositories:
            continue
        result[language] = {
            "tickets": sorted({ticket for event in selected for ticket in event["tickets"]}),
            "first_date": min(event["date"][:10] for event in selected),
            "last_date": max(event["date"][:10] for event in selected),
            "matching_commits": len(selected),
        }
    return result


def _cross_repository_coupling(snapshots: dict, order: list[str]) -> list[dict]:
    pairs: dict[tuple[str, str], dict] = {}
    for ticket, repositories in sorted(_ticket_events(snapshots).items()):
        present = [name for name in order if name in repositories]
        for a, b in itertools.combinations(present, 2):
            left = _matching_events(repositories[a], repositories[b])
            right = _matching_events(repositories[b], repositories[a])
            if not left or not right:
                continue
            pair = pairs.setdefault((a, b), {"tickets": set(), "events": {}})
            pair["tickets"].add(ticket)
            for event in [*left, *right]:
                pair["events"][(event["repository"], event["hash"])] = event
    rows = []
    for (a, b), pair in pairs.items():
        events = sorted(pair["events"].values(), key=lambda event: (event["timestamp"], event["repository"], event["hash"]))
        tickets = sorted(pair["tickets"])
        rows.append({
            "a": a,
            "b": b,
            "label": "inferred",
            "precision": "inferred",
            "window_days": 7,
            "tickets": tickets,
            "first_date": events[0]["date"][:10],
            "last_date": events[-1]["date"][:10],
            "matching_commits": len(events),
            "languages": _coupling_languages(events, a, b),
            "evidence": [_public_event(event) for event in events[:COUPLING_EVIDENCE_CAP]],
            "evidence_omitted": max(0, len(events) - COUPLING_EVIDENCE_CAP),
        })
    rows.sort(key=lambda row: (row["a"], row["b"], row["tickets"]))
    return rows


def build_multi_facts(
    root: Path,
    *,
    selection: str = "auto",
    now: datetime | str | None = None,
    since: str | None = None,
    top: int | None = 50,
    no_names: bool = False,
    inactive_days: int = 180,
    cap: int = DEFAULT_HISTORY_CAP,
    graph: bool = False,
    remote_links: bool = False,
) -> dict:
    """Build a complete multi-repository wrapper from live, trusted local checkouts only."""
    root = Path(root).resolve()
    now = _now(now)
    since = validate_since(since)
    if inactive_days < 1:
        raise DxError("--inactive-days must be 1 or more")
    if top is not None and top < 1:
        raise DxError("--top must be 1 or more")
    net, skipped = _discovery(root)
    selected = _selected(net, selection)

    snapshots = {}
    members = []
    for member in selected:
        if member.kind != "this" and git_dir(member.root) is None:
            skipped.append(_skip(f"{member.name}: not a usable git checkout", "stale", member.name))
            continue
        try:
            snapshot = load_history_snapshot(
                member.root, since=since, cap=cap, writable=member.writable,
            )
        except DxError as error:
            if member.kind == "this":
                raise
            skipped.append(_skip(f"{member.name}: {error}", "unusable", member.name))
            continue
        # Runtime-only attributes: roots, facts, and snapshots never enter Network's public rows.
        member.snapshot = snapshot
        snapshots[member.name] = snapshot
        members.append(member)

    counts = Counter(commit["author"] for snapshot in snapshots.values() for commit in snapshot[0])
    ordered_authors = sorted(counts, key=lambda name: (-counts[name], name))
    labels = ({name: f"dev {index}" for index, name in enumerate(ordered_authors, 1)}
              if no_names else {})
    facts_by_name = {}
    live_members = []
    projects = {}
    tags = {}
    remote_notes = []
    blob_budget = {}
    from ..coords import build_project

    for member in members:
        try:
            facts = build_facts(
                member.root,
                now=now,
                since=since,
                top=top,
                no_names=no_names,
                inactive_days=inactive_days,
                cap=cap,
                graph=graph,
                history_snapshot=member.snapshot,
                labels=labels,
                cache_writable=member.writable,
                repository_name=member.name,
                trends=True,
                blob_budget=blob_budget,
            )
        except (DxError, OSError, sqlite3.Error):
            if member.kind == "this":
                raise
            # Errors from another checkout can contain local paths. Keep the public report path-free.
            skipped.append(_skip(f"{member.name}: facts could not be read", "unusable", member.name))
            continue
        if not graph:
            facts["notes"].append(NO_GRAPH_NOTE)
        if remote_links:
            from .remotes import remote_facts

            remote, note = remote_facts(member.root)
            if remote is not None:
                facts["repository"]["remote"] = remote
            if note:
                facts["notes"].append(note)
                remote_notes.append(f"{member.name}: {note}")
        member.facts = facts
        facts_by_name[member.name] = facts
        live_members.append(member)
        projects[member.name] = build_project(member.root)
        tags[member.name] = latest_tag(member.root)

    net.selected = live_members
    order = [member.name for member in live_members]
    weeks = _week_domain({name: snapshots[name] for name in order})
    notes = [NETWORK_TEST_NOTE]
    if not graph:
        notes.append(NO_GRAPH_NOTE)
        notes.append("With --no-graph, repository-map uses edges include build declarations only; code-use counts were not checked.")
    if any(not member.writable for member in live_members):
        notes.append("Indirect repositories used read-only history, outline, and index caches; misses and refreshes stayed in memory and no cache files were written.")
    notes.extend(remote_notes)
    edges = _structured_edges(net, live_members, projects, tags, graph, notes)
    repositories = [_repository_row(member, facts_by_name[member.name], snapshots[member.name], weeks,
                                    tags[member.name], projects[member.name])
                    for member in live_members]
    coupling = _cross_repository_coupling({name: snapshots[name] for name in order}, order)
    from .behaviour import collaboration_network

    collaboration = collaboration_network(facts_by_name, order, node_cap=40, edge_cap=100)
    if any(row["evidence_omitted"] for row in coupling):
        notes.append(f"Cross-repository coupling detection used all retained commits; each pair embeds at most {COUPLING_EVIDENCE_CAP} commit-evidence rows and reports the omitted count.")
    notes += [f"Skipped {row['kind']}: {row['reason']}" for row in skipped]
    notes += [note.removeprefix("note: ") for note in net.notes if f"Skipped unverified: {note.removeprefix('note: ')}" not in notes]
    network = {
        "schema": 1,
        "repositories": repositories,
        "edges": edges,
        "time_domain": {"weeks": weeks, "zero_filled": True},
        "people": _people({name: snapshots[name] for name in order}, order, labels, now),
        "cross_repository_coupling": coupling,
        "collaboration": collaboration,
        "knowledge_risk": [{"repository": row["name"], **row["knowledge"]} for row in repositories],
        "skipped": skipped,
        "notes": notes,
        "no_names": no_names,
    }
    document = {
        "schema": 1,
        "mode": "multi",
        "current": net.this.name,
        "selection": ("all" if len(order) > 1 and selection in ("auto", "all") else
                      "one" if len(order) == 1 else "selected"),
        "requested_repositories": selection,
        "initial_view": "all" if len(order) > 1 else "repository",
        "repository_order": order,
        "repositories": [facts_by_name[name] for name in order],
        "network": network,
        "no_names": no_names,
    }
    json.dumps(document, ensure_ascii=True)
    return document
