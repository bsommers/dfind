"""Core CLI and search engine for dfind."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

DEFAULT_TOP = 5
MAX_AGENTIC_CATALOG = 25
AGENTIC_TIMEOUT_SECONDS = 45
PROVIDER_ORDER = ("agy", "claude", "cursor-agent")
PROVIDER_ALIASES = {
    "agy": "agy",
    "claude": "claude",
    "cursor": "cursor-agent",
    "cursor-agent": "cursor-agent",
}

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
_SPLIT_RE = re.compile(r"[-_./]+")


@dataclass(frozen=True)
class SearchResult:
    """Ranked catalog match returned by deterministic or agentic search."""

    entry: dict[str, Any]
    score: float
    matched_fields: list[str]
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.entry.get("name", ""),
            "score": round(self.score, 2),
            "matched_fields": self.matched_fields,
            "path": self.entry.get("path", ""),
            "remote": self.entry.get("remote", ""),
            "owner": _entry_owner(self.entry),
            "category": self.entry.get("category", ""),
            "lifecycle_phases": _as_list(self.entry.get("lifecycle_phases")),
            "capabilities": _as_list(self.entry.get("capabilities")),
            "tags": _as_list(self.entry.get("tags")),
            "summary": self.entry.get("summary") or self.entry.get("description") or "",
        }
        if self.reason:
            payload["reason"] = self.reason
        return payload


def default_catalog_candidates() -> list[Path]:
    """Return ordered default catalog paths without hardcoded user directories."""
    home = Path.home()
    return [
        home / ".local" / "share" / "dboot" / "catalog.json",
        home / "src" / "swe-skills-2" / "docs" / "tool-registry.seed.json",
    ]


def resolve_catalog_path(explicit: str | Path | None = None) -> Path:
    """Resolve the catalog file from explicit arg, DFIND_CATALOG, or default paths."""
    if explicit is not None:
        path = Path(explicit).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Catalog not found: {path}")
        return path

    env_path = os.environ.get("DFIND_CATALOG")
    if env_path:
        path = Path(env_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"DFIND_CATALOG not found: {path}")
        return path

    candidates = default_catalog_candidates()
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    searched = ", ".join(str(p) for p in candidates)
    raise FileNotFoundError(f"No catalog found (checked: {searched})")


def load_catalog(path: Path) -> list[dict[str, Any]]:
    """Load catalog entries from JSON file (supports dict wrappers or bare lists)."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = None
        for key in ("tools", "repos", "entries", "items", "catalog"):
            val = raw.get(key)
            if isinstance(val, list):
                items = val
                break
        if items is None:
            raise ValueError(f"Unsupported catalog JSON object keys in {path}")
    else:
        raise ValueError(f"Unsupported catalog JSON root type in {path}")

    return [item for item in items if isinstance(item, dict) and item.get("name")]


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if str(v).strip()]
    return [str(value)]


def _entry_owner(entry: dict[str, Any]) -> str:
    owner = str(entry.get("owner") or "").strip()
    if owner:
        return owner
    remote = str(entry.get("remote") or "").strip()
    if not remote:
        return ""
    # Extract owner from remotes like github.com/<owner>/<repo> or git@host:<owner>/<repo>
    cleaned = remote.replace(":", "/").rstrip("/")
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) >= 2:
        # e.g., ["github.com", "bsommers", "cvm"] -> "bsommers"
        if "." in parts[0] and len(parts) >= 3:
            return parts[1]
        if len(parts) >= 2:
            return parts[-2]
    return ""


def tokenize(text: str) -> list[str]:
    """Tokenize query/field text into deduplicated lowercase terms and sub-tokens."""
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.findall(text.lower()):
        if match not in seen:
            seen.add(match)
            tokens.append(match)
        for sub in _SPLIT_RE.split(match):
            if sub and sub not in seen:
                seen.add(sub)
                tokens.append(sub)
    return tokens


def filter_entries(
    entries: list[dict[str, Any]],
    caps: list[str] | None = None,
    phases: list[str] | None = None,
    owner: str | None = None,
) -> list[dict[str, Any]]:
    """Filter catalog entries by capability/tag, lifecycle phase, and owner."""
    req_caps = [c.strip().lower() for c in (caps or []) if c and c.strip()]
    req_phases = [p.strip().lower() for p in (phases or []) if p and p.strip()]
    req_owner = owner.strip().lower() if owner and owner.strip() else None

    filtered: list[dict[str, Any]] = []
    for entry in entries:
        if req_caps:
            entry_caps = {
                v.lower()
                for v in (
                    _as_list(entry.get("capabilities"))
                    + _as_list(entry.get("tags"))
                    + _as_list(entry.get("category"))
                )
            }
            if not all(c in entry_caps for c in req_caps):
                continue

        if req_phases:
            entry_phases = {
                v.lower()
                for v in (_as_list(entry.get("lifecycle_phases")) + _as_list(entry.get("phases")))
            }
            if not all(p in entry_phases for p in req_phases):
                continue

        if req_owner:
            explicit_owner = str(entry.get("owner") or "").strip().lower()
            derived_owner = _entry_owner(entry).lower()
            remote = str(entry.get("remote") or "").strip().lower()
            if req_owner not in {explicit_owner, derived_owner} and f"/{req_owner}/" not in remote:
                continue

        filtered.append(entry)
    return filtered


def _score_list_field(
    query_norm: str,
    query_tokens: list[str],
    values: list[str],
    exact_weight: float,
    token_weight: float,
) -> tuple[float, set[str]]:
    if not values:
        return 0.0, set()
    lowered = [v.lower() for v in values]
    field_tokens: set[str] = set()
    for val in lowered:
        field_tokens.update(tokenize(val))

    score = 0.0
    matched: set[str] = set()
    if query_norm in lowered:
        score += exact_weight
    for tok in query_tokens:
        if tok in lowered:
            score += exact_weight
            matched.add(tok)
        elif tok in field_tokens or any(tok in val for val in lowered):
            score += token_weight
            matched.add(tok)
    return score, matched


def score_entry(entry: dict[str, Any], query: str, query_tokens: list[str]) -> SearchResult | None:
    """Deterministically score an entry against the query."""
    query_norm = query.strip().lower()
    if not query_tokens:
        return None

    total_score = 0.0
    matched_fields: list[str] = []
    matched_tokens: set[str] = set()

    # 1. Name
    name = str(entry.get("name") or "").strip()
    name_lower = name.lower()
    name_tokens = set(tokenize(name_lower))
    name_score = 0.0
    if query_norm == name_lower:
        name_score += 12.0
        matched_tokens.update(query_tokens)
    else:
        for tok in query_tokens:
            if tok == name_lower:
                name_score += 8.0
                matched_tokens.add(tok)
            elif tok in name_tokens:
                name_score += 5.0
                matched_tokens.add(tok)
            elif len(tok) >= 2 and tok in name_lower:
                name_score += 2.5
                matched_tokens.add(tok)
    if name_score > 0:
        total_score += name_score
        matched_fields.append("name")

    # 2. Capabilities
    cap_score, cap_hits = _score_list_field(
        query_norm, query_tokens, _as_list(entry.get("capabilities")), 5.0, 3.0
    )
    if cap_score > 0:
        total_score += cap_score
        matched_tokens.update(cap_hits)
        matched_fields.append("capabilities")

    # 3. Tags
    tag_score, tag_hits = _score_list_field(
        query_norm, query_tokens, _as_list(entry.get("tags")), 4.0, 2.5
    )
    if tag_score > 0:
        total_score += tag_score
        matched_tokens.update(tag_hits)
        matched_fields.append("tags")

    # 4. Lifecycle phases
    phase_values = _as_list(entry.get("lifecycle_phases")) + _as_list(entry.get("phases"))
    phase_score, phase_hits = _score_list_field(query_norm, query_tokens, phase_values, 2.5, 1.5)
    if phase_score > 0:
        total_score += phase_score
        matched_tokens.update(phase_hits)
        matched_fields.append("lifecycle_phases")

    # 5. Owner / Remote
    owner_val = _entry_owner(entry)
    remote_val = str(entry.get("remote") or "").strip()
    if owner_val:
        own_score, own_hits = _score_list_field(query_norm, query_tokens, [owner_val], 3.0, 1.5)
        if own_score > 0:
            total_score += own_score
            matched_tokens.update(own_hits)
            matched_fields.append("owner")
    if remote_val:
        rem_score, rem_hits = _score_list_field(query_norm, query_tokens, [remote_val], 3.0, 1.5)
        if rem_score > 0:
            total_score += rem_score
            matched_tokens.update(rem_hits)
            matched_fields.append("remote")

    # 6. Category / Platforms (auxiliary metadata)
    cat_vals = _as_list(entry.get("category")) + _as_list(entry.get("platforms"))
    cat_score, cat_hits = _score_list_field(query_norm, query_tokens, cat_vals, 2.0, 1.2)
    if cat_score > 0:
        total_score += cat_score
        matched_tokens.update(cat_hits)
        matched_fields.append("category")

    # 7. Summary / Description
    summary = str(entry.get("summary") or entry.get("description") or "").strip()
    if summary:
        summary_lower = summary.lower()
        summary_tokens = set(tokenize(summary_lower))
        sum_score = 0.0
        if len(query_norm) >= 4 and query_norm in summary_lower:
            sum_score += 4.0
        for tok in query_tokens:
            if tok in summary_tokens:
                sum_score += 1.5
                matched_tokens.add(tok)
            elif len(tok) >= 4 and tok in summary_lower:
                sum_score += 0.75
                matched_tokens.add(tok)
        if sum_score > 0:
            total_score += sum_score
            matched_fields.append("summary")

    if total_score <= 0:
        return None

    # Multi-token coverage bonus so entries matching all terms outrank partial hits.
    if len(query_tokens) > 1:
        coverage = len(matched_tokens) / len(query_tokens)
        total_score += coverage * 4.0
        if len(matched_tokens) == len(query_tokens):
            total_score += 3.0

    return SearchResult(entry=entry, score=total_score, matched_fields=matched_fields)


def deterministic_search(
    entries: list[dict[str, Any]],
    query: str,
    top: int = DEFAULT_TOP,
) -> list[SearchResult]:
    """Run deterministic search across already-filtered entries."""
    query_tokens = tokenize(query)
    if not query_tokens:
        return [
            SearchResult(entry=e, score=1.0, matched_fields=["filter"])
            for e in entries[:top]
        ]

    results: list[SearchResult] = []
    for entry in entries:
        scored = score_entry(entry, query, query_tokens)
        if scored is not None:
            results.append(scored)

    results.sort(key=lambda r: (-r.score, str(r.entry.get("name", "")).lower()))
    return results[:top]


def resolve_provider(requested: str = "auto") -> str | None:
    """Resolve CLI provider binary name ('agy', 'claude', 'cursor-agent')."""
    if requested != "auto":
        binary = PROVIDER_ALIASES.get(requested)
        if binary is None:
            raise ValueError(f"Unknown provider: {requested}")
        return binary if shutil.which(binary) else None

    for candidate in PROVIDER_ORDER:
        if shutil.which(candidate):
            return candidate
    return None


def build_compact_catalog(entries: list[dict[str, Any]], limit: int = MAX_AGENTIC_CATALOG) -> list[dict[str, Any]]:
    """Produce a compact grounded summary of up to `limit` catalog entries."""
    compact: list[dict[str, Any]] = []
    for entry in entries[:limit]:
        summary = str(entry.get("summary") or entry.get("description") or "").strip()
        if len(summary) > 160:
            summary = summary[:157].rstrip() + "..."
        item: dict[str, Any] = {
            "name": entry.get("name", ""),
            "summary": summary,
        }
        caps = _as_list(entry.get("capabilities"))
        if caps:
            item["capabilities"] = caps[:8]
        tags = _as_list(entry.get("tags"))
        if tags:
            item["tags"] = tags[:10]
        phases = _as_list(entry.get("lifecycle_phases"))
        if phases:
            item["lifecycle_phases"] = phases
        owner = _entry_owner(entry)
        if owner:
            item["owner"] = owner
        remote = entry.get("remote")
        if remote:
            item["remote"] = remote
        compact.append(item)
    return compact


def build_agentic_prompt(query: str, compact_catalog: list[dict[str, Any]], top: int) -> str:
    """Build grounded prompt instructing the local CLI to return matching repo names."""
    catalog_json = json.dumps(compact_catalog, ensure_ascii=False, separators=(",", ":"))
    return (
        "You are a deterministic tool-catalog matcher. "
        "Select ONLY matching entries from the provided catalog JSON below. "
        "Do NOT invent names or return entries outside the catalog. "
        f"Return at most {top} matches as strict JSON with no extra prose:\n"
        '{"matches":[{"name":"<exact catalog name>","reason":"<concise reason>"}]}\n\n'
        f"Query: {query}\n"
        f"Catalog: {catalog_json}"
    )


def _extract_json_payload(raw_text: str) -> Any:
    """Extract JSON object/array from raw CLI text output (handling code fences)."""
    text = raw_text.strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    for start_char, end_char in (("{", "}"), ("[", "]")):
        start = text.find(start_char)
        end = text.rfind(end_char)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def agentic_search(
    entries: list[dict[str, Any]],
    query: str,
    provider: str = "auto",
    top: int = DEFAULT_TOP,
    timeout: int = AGENTIC_TIMEOUT_SECONDS,
) -> tuple[list[SearchResult], str]:
    """Invoke a local subscription CLI with grounded top-25 catalog context."""
    binary = resolve_provider(provider)
    if binary is None:
        if provider == "auto":
            raise RuntimeError(
                f"No agentic CLI provider found on PATH (tried: {', '.join(PROVIDER_ORDER)})"
            )
        raise RuntimeError(f"Requested provider '{provider}' not found on PATH")

    compact = build_compact_catalog(entries, limit=MAX_AGENTIC_CATALOG)
    prompt = build_agentic_prompt(query, compact, top=top)
    cmd = [binary, "-p", prompt, "--output-format", "text"]

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"{binary} exited with status {proc.returncode}: {err[:200]}")

    parsed = _extract_json_payload(proc.stdout)
    raw_matches: list[Any] = []
    if isinstance(parsed, dict) and isinstance(parsed.get("matches"), list):
        raw_matches = parsed["matches"]
    elif isinstance(parsed, list):
        raw_matches = parsed

    by_name: dict[str, dict[str, Any]] = {}
    for entry in entries:
        key = str(entry.get("name", "")).strip().lower()
        if key and key not in by_name:
            by_name[key] = entry

    results: list[SearchResult] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(raw_matches):
        if isinstance(item, str):
            name = item.strip()
            reason = "Matched by agentic search"
        elif isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            reason = str(item.get("reason") or "Matched by agentic search").strip()
        else:
            continue

        key = name.lower()
        # Grounding guard: discard anything not in the catalog
        if not key or key in seen_names or key not in by_name:
            continue
        seen_names.add(key)
        score = max(1.0, float(top - idx))
        results.append(
            SearchResult(
                entry=by_name[key],
                score=score,
                matched_fields=["agentic"],
                reason=reason,
            )
        )
        if len(results) >= top:
            break

    provider_label = "cursor" if binary == "cursor-agent" else binary
    return results, provider_label


def run_search(
    query: str,
    *,
    catalog_path: str | Path | None = None,
    caps: list[str] | None = None,
    phases: list[str] | None = None,
    owner: str | None = None,
    agentic: bool = False,
    no_agentic: bool = False,
    provider: str = "auto",
    top: int = DEFAULT_TOP,
) -> dict[str, Any]:
    """Execute deterministic-first search with optional or zero-hit agentic fallback."""
    t0 = time.perf_counter()
    resolved_catalog = resolve_catalog_path(catalog_path)
    entries = load_catalog(resolved_catalog)
    filtered = filter_entries(entries, caps=caps, phases=phases, owner=owner)

    mode = "deterministic"
    used_provider: str | None = None
    warning: str | None = None
    results: list[SearchResult] = []

    if not agentic:
        results = deterministic_search(filtered, query, top=top)

    top_score = results[0].score if results else 0.0
    should_fallback = bool(query.strip()) and (
        agentic or (top_score == 0.0 and not no_agentic)
    )

    if should_fallback and filtered:
        try:
            results, used_provider = agentic_search(
                filtered, query, provider=provider, top=top
            )
            mode = "agentic"
        except Exception as exc:
            if agentic:
                raise
            warning = f"Agentic fallback unavailable: {exc}"

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    payload: dict[str, Any] = {
        "query": query,
        "mode": mode,
        "provider": used_provider,
        "catalog_path": str(resolved_catalog),
        "total_catalog": len(entries),
        "filtered_count": len(filtered),
        "elapsed_ms": elapsed_ms,
        "matches": [r.to_dict() for r in results],
    }
    if warning:
        payload["warning"] = warning
    return payload


def format_text_output(payload: dict[str, Any]) -> str:
    """Format search payload as concise human-readable text."""
    matches = payload.get("matches", [])
    if not matches:
        msg = f"No matches for {payload.get('query', '')!r}."
        if payload.get("warning"):
            msg += f" ({payload['warning']})"
        return msg

    lines: list[str] = []
    for idx, m in enumerate(matches, start=1):
        meta_parts: list[str] = [f"score={m['score']}"]
        if m.get("category"):
            meta_parts.append(m["category"])
        if m.get("lifecycle_phases"):
            meta_parts.append("phases=" + ",".join(m["lifecycle_phases"]))
        lines.append(f"{idx}. {m['name']} [{'; '.join(meta_parts)}]")
        if m.get("path"):
            lines.append(f"   path: {m['path']}")
        if m.get("remote"):
            lines.append(f"   remote: {m['remote']}")
        if m.get("reason"):
            lines.append(f"   reason: {m['reason']}")
        elif m.get("summary"):
            lines.append(f"   {m['summary']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="dfind",
        description="Deterministic-first, agentic-fallback local tool & repository finder.",
    )
    parser.add_argument(
        "query",
        nargs="*",
        help="Search query (space-separated words or quoted string).",
    )
    parser.add_argument("--json", action="store_true", help="Output JSON.")
    parser.add_argument(
        "--cap",
        action="append",
        default=[],
        metavar="CAP",
        help="Filter by capability, tag, or category (repeatable).",
    )
    parser.add_argument(
        "--phase",
        action="append",
        default=[],
        metavar="PHASE",
        help="Filter by lifecycle phase (repeatable).",
    )
    parser.add_argument("--owner", metavar="OWNER", help="Filter by owner or remote org.")
    parser.add_argument(
        "--agentic",
        action="store_true",
        help="Force agentic CLI search over top-25 catalog summary.",
    )
    parser.add_argument(
        "--no-agentic",
        action="store_true",
        help="Disable agentic fallback when deterministic search returns no hits.",
    )
    parser.add_argument(
        "--provider",
        choices=("auto", "claude", "agy", "cursor"),
        default="auto",
        help="Agentic CLI provider (default: auto).",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=DEFAULT_TOP,
        metavar="N",
        help=f"Maximum matches to return (default: {DEFAULT_TOP}).",
    )
    parser.add_argument(
        "--catalog",
        metavar="PATH",
        help="Override catalog JSON path (defaults to ~/.local/share/dboot/catalog.json or seed).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    query = " ".join(args.query).strip()

    if not query and not (args.cap or args.phase or args.owner):
        parser.print_usage(sys.stderr)
        return 2

    if args.top < 1:
        print("dfind: --top must be >= 1", file=sys.stderr)
        return 2

    try:
        payload = run_search(
            query,
            catalog_path=args.catalog,
            caps=args.cap,
            phases=args.phase,
            owner=args.owner,
            agentic=args.agentic,
            no_agentic=args.no_agentic,
            provider=args.provider,
            top=args.top,
        )
    except Exception as exc:
        print(f"dfind: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(format_text_output(payload))
    return 0
