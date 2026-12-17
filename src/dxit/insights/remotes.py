"""Sanitized, opt-in links from local Git origins to their browse hosts.

Raw origin URLs never enter facts, notes, or HTML. Only reconstructed HTTPS browse bases and a
validated HEAD object name are returned. These URLs are data for anchors, never fetched or executed.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from ..common import DxError, run_git

HOST = re.compile(r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\Z")
SCP = re.compile(r"git@([A-Za-z0-9.-]+):(.+)\Z")
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
FORBIDDEN = frozenset("'\"<>\\`")


def _note(message: str) -> tuple[None, str]:
    return None, message


def _valid_host(value: str | None) -> str | None:
    if not value:
        return None
    host = value.rstrip(".").lower()
    if not HOST.fullmatch(host):
        return None
    labels = host.split(".")
    return host if all(label and not label.startswith("-") and not label.endswith("-") for label in labels) else None


def _path_segments(value: str) -> list[str] | None:
    segments = []
    for raw in value.split("/"):
        if not raw:
            continue
        try:
            segment = unquote(raw, encoding="utf-8", errors="strict")
        except (UnicodeError, ValueError):
            return None
        if segment in (".", "..") or any(ord(char) < 33 or ord(char) == 127 or char in FORBIDDEN for char in segment):
            return None
        segments.append(segment)
    if segments and segments[-1].endswith(".git"):
        segments[-1] = segments[-1][:-4]
    return segments if segments and segments[-1] else None


def _base(host: str, segments: list[str], port: int | None = None) -> str:
    shown_port = f":{port}" if port and port != 443 else ""
    path = "/".join(quote(segment, safe="-._~") for segment in segments)
    return f"https://{host}{shown_port}/{path}"


def _browse(raw: str) -> tuple[dict | None, str | None]:
    if not raw or len(raw) > 4096 or any(ord(char) < 33 or ord(char) == 127 or char in FORBIDDEN for char in raw):
        return _note("remote.origin.url is not a supported safe URL; repository-derived links are disabled")
    scheme, host, port, path = "", None, None, ""
    if raw.startswith(("https://", "ssh://")):
        try:
            parsed = urlsplit(raw)
            if parsed.scheme not in ("https", "ssh") or parsed.query or parsed.fragment:
                return _note("remote.origin.url is not a supported safe URL; repository-derived links are disabled")
            host, port, path = _valid_host(parsed.hostname), parsed.port, parsed.path
        except ValueError:
            return _note("remote.origin.url is not a supported safe URL; repository-derived links are disabled")
        scheme = parsed.scheme
    else:
        match = SCP.fullmatch(raw)
        if not match:
            return _note("remote.origin.url is not a supported safe URL; repository-derived links are disabled")
        scheme, host, path = "scp", _valid_host(match.group(1)), match.group(2)
    if host is None:
        return _note("remote.origin.url has no valid host; repository-derived links are disabled")
    segments = _path_segments(path)
    if segments is None:
        return _note(f"remote path on {host} is unsupported; repository-derived links are disabled")
    web_port = port if scheme == "https" else None

    provider = ""
    base = ""
    if host == "github.com":
        provider, base = "github", _base(host, segments, web_port)
    elif host == "bitbucket.org":
        provider, base = "bitbucket", _base(host, segments, web_port)
    elif host == "dev.azure.com":
        if len(segments) == 4 and segments[2] == "_git":
            provider, base = "azure", _base(host, segments, web_port)
    elif host == "ssh.dev.azure.com" and len(segments) == 4 and segments[0] == "v3":
        provider, base = "azure", _base("dev.azure.com", [segments[1], segments[2], "_git", segments[3]])
    elif host.endswith(".visualstudio.com") and "_git" in segments:
        provider, base = "azure", _base(host, segments, web_port)
    elif "gitlab" in host or "-" in segments:
        cut = segments.index("-") if "-" in segments else len(segments)
        if cut:
            provider, base = "gitlab", _base(host, segments[:cut], web_port)
    elif host.startswith(("bitbucket.", "stash.")) or port == 7999 or segments[0].lower() == "scm":
        project_repo = segments[1:] if segments[0].lower() == "scm" else segments
        if len(project_repo) == 2:
            project, repository = project_repo
            provider = "bitbucket"
            base = _base(host, ["projects", project, "repos", repository], web_port)
    if not provider or not base:
        return _note(f"remote host {host} is not a recognized git host or repository path; links are disabled")
    return {"provider": provider, "host": host, "base": base}, None


def parse_remote_url(raw: str) -> tuple[dict | None, str | None]:
    """Return a sanitized ``provider/host/base`` descriptor or a raw-URL-free note."""
    return _browse(raw)


def complete_remote(descriptor: dict, head: str) -> dict | None:
    """Add immutable revision link prefixes only for a validated Git object name."""
    if not SHA.fullmatch(head):
        return None
    provider, base, sha = descriptor["provider"], descriptor["base"], head.lower()
    if provider == "github":
        prefix, suffix, line_style = f"{base}/blob/{sha}/", "", "github"
        commit_prefix = f"{base}/commit/"
    elif provider == "gitlab":
        prefix, suffix, line_style = f"{base}/-/blob/{sha}/", "", "gitlab"
        commit_prefix = f"{base}/-/commit/"
    elif provider == "bitbucket":
        prefix, suffix, line_style = f"{base}/src/{sha}/", "", "bitbucket"
        commit_prefix = f"{base}/commit/"
    elif provider == "azure":
        prefix, suffix, line_style = f"{base}?path=/", f"&version=GC{sha}", "azure"
        commit_prefix = f"{base}/commit/"
    else:
        return None
    return {**descriptor, "head": sha, "file_prefix": prefix, "file_suffix": suffix,
            "line_style": line_style, "commit_prefix": commit_prefix}


def remote_facts(root: Path) -> tuple[dict | None, str | None]:
    """Read origin and HEAD through the hardened allow-listed Git entry point."""
    try:
        origin = run_git(root, "config", "--get", "remote.origin.url", timeout=10)
        if origin.returncode != 0:
            return None, None
        raw = origin.stdout.decode("utf-8", errors="strict").strip()
        descriptor, note = _browse(raw)
        if descriptor is None:
            return None, note
        revision = run_git(root, "rev-parse", "HEAD", timeout=10)
        head = revision.stdout.decode("ascii", errors="strict").strip() if revision.returncode == 0 else ""
        completed = complete_remote(descriptor, head)
        if completed is None:
            return _note(f"remote links for {descriptor['host']} are disabled because HEAD is unavailable")
        return completed, None
    except (DxError, OSError, UnicodeError, ValueError, subprocess.SubprocessError):
        return _note("remote repository links are unavailable; no remote URL was retained")
