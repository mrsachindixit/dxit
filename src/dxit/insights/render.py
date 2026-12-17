"""Render the self-contained insights HTML report without a template dependency."""

from __future__ import annotations

import base64
import gzip
import html
import json
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

from ..common import DxError

ALLOWED_LINK_SCHEMES = frozenset({"http", "https", "vscode", "idea"})
PROJECT_URL = "https://github.com/mrsachindixit/dxit"
_FACTS_SCRIPT_RE = re.compile(
    r'<script\s+type="[^"]*"\s+id="facts"(?P<attrs>[^>]*)>(?P<body>.*?)</script>',
    re.DOTALL,
)


def validate_link_base(value: str | None) -> str | None:
    """Validate an explicit editor/web base URL before it can become an href."""
    if value is None:
        return None
    if not value or any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise DxError("--link-base must be a non-empty URL without whitespace or control characters")
    parsed = urlsplit(value)
    if parsed.scheme not in ALLOWED_LINK_SCHEMES:
        raise DxError("--link-base scheme must be http, https, vscode or idea")
    if parsed.scheme in ("http", "https") and not parsed.netloc:
        raise DxError("--link-base http(s) URL must include a host")
    if parsed.scheme in ("vscode", "idea") and not (parsed.netloc or parsed.path):
        raise DxError("--link-base editor URL must include a target")
    if parsed.query or parsed.fragment:
        raise DxError("--link-base must not include a query or fragment")
    return value.rstrip("/")


def safe_json(value) -> str:
    """JSON safe inside a script element, including hostile file names and commit subjects."""
    return (json.dumps(value, ensure_ascii=True, separators=(",", ":"))
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))


def _lean_repo_facts(repo_facts: dict) -> dict:
    """Produce a lean copy of one repository's facts (module/package-aggregated graph only)."""
    graph = repo_facts.get("graph")
    if not isinstance(graph, dict) or not graph.get("enabled"):
        return dict(repo_facts)
    lean_graph = dict(graph)
    lean_graph["mode"] = "aggregated"
    lean_graph["files"] = []
    lean_graph["edges"] = []
    out = dict(repo_facts)
    out["graph"] = lean_graph
    return out


def prepare_facts(facts: dict, *, full: bool = False) -> dict:
    """Return the facts payload for lean progressive mode (default) or ``--full`` bundle mode.

    Never mutates the caller's dictionary. In lean mode, enabled code graphs keep their pre-aggregated
    module/package ``levels``, analytics, and cycles while omitting heavy per-file drill-down arrays.
    """
    if full:
        return facts
    if facts.get("mode") == "multi" and isinstance(facts.get("repositories"), list):
        out = dict(facts)
        out["repositories"] = [
            _lean_repo_facts(item) if isinstance(item, dict) else item
            for item in facts["repositories"]
        ]
        return out
    return _lean_repo_facts(facts)


def encode_facts_gzip(value) -> str:
    """Deterministically gzip-compress and base64-encode a JSON payload for native DecompressionStream."""
    raw = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(gzip.compress(raw, compresslevel=6, mtime=0)).decode("ascii")


def decode_embedded_facts(document_html: str) -> dict:
    """Extract and decode the embedded ``id="facts"`` payload (plain JSON or ``gzip+base64``)."""
    match = _FACTS_SCRIPT_RE.search(document_html)
    if match is None:
        raise ValueError("no embedded facts script element found")
    attrs = match.group("attrs")
    body = match.group("body").strip()
    if 'data-encoding="gzip+base64"' in attrs:
        raw = gzip.decompress(base64.b64decode(body.encode("ascii")))
        return json.loads(raw.decode("utf-8"))
    return json.loads(body)


def _brand_mark() -> str:
    """Return the canonical mark with only its gradient id made report-local."""
    mark = Path(__file__).with_name("dxit-mark.svg").read_text(encoding="utf-8")
    return mark.replace('id="dxit-g"', 'id="dxit-insights-g"').replace("url(#dxit-g)", "url(#dxit-insights-g)")


def _generated_at(facts: dict) -> str:
    repository = facts.get("repository")
    if isinstance(repository, dict) and repository.get("generated_at"):
        return str(repository["generated_at"])
    repositories = facts.get("repositories")
    if isinstance(repositories, list):
        for item in repositories:
            if isinstance(item, dict) and isinstance(item.get("repository"), dict):
                stamp = item["repository"].get("generated_at")
                if stamp:
                    return str(stamp)
    return "unknown"


def render_report(
    facts: dict,
    *,
    link_base: str | None = None,
    remote_links: bool = False,
    full: bool = False,
    compress: bool = True,
) -> str:
    """Return one HTML document; no output file or browser is touched here.

    By default renders a lean progressive HTML report (module/package-aggregated graph + gzip-compressed
    embedded JSON decoded offline via native ``DecompressionStream``). Pass ``full=True`` to include all
    file-level drill-down data in one self-contained offline/emailable bundle.
    """
    from ..cli import _version

    link_base = validate_link_base(link_base)
    template = Path(__file__).with_name("report.html").read_text(encoding="utf-8")
    payload = prepare_facts(facts, full=full)
    config = {
        "linkBase": link_base,
        "remoteLinks": bool(remote_links),
        "bundle": "full" if full else "lean",
    }
    if compress:
        facts_type = "application/octet-stream"
        facts_attrs = ' data-encoding="gzip+base64"'
        facts_body = encode_facts_gzip(payload)
    else:
        facts_type = "application/json"
        facts_attrs = ""
        facts_body = safe_json(payload)
    mark = _brand_mark()
    replacements = {
        "__FACTS_TYPE__": facts_type,
        "__FACTS_ATTRS__": facts_attrs,
        "__FACTS_JSON__": facts_body,
        "__CONFIG_JSON__": safe_json(config),
        "__DXIT_MARK__": mark,
        "__DXIT_FAVICON__": quote(mark, safe=""),
        "__DX_VERSION__": html.escape(_version()),
        "__GENERATION_TIME__": html.escape(_generated_at(facts)),
    }
    pattern = "|".join(re.escape(marker) for marker in replacements)
    return re.sub(pattern, lambda match: replacements[match.group(0)], template)
