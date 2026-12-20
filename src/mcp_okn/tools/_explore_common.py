"""Shared helpers for exploratory KG lookup tools."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from ..budget import REPLY_CHAR_BUDGET, cap_items, reply_size
from ..query_lint import STANDARD_PREFIXES
from ..sparql import SparqlError, canonicalize_schema_org_iri, run_sparql
from ._shared import _to_uri
from .query import _kg_prefixes

#: Max characters kept for long literal previews in exploratory tables.
MAX_LITERAL_PREVIEW = 200

_BASE_LABEL_PREDICATES: tuple[str, ...] = (
    "http://www.w3.org/2000/01/rdf-schema#label",
    "http://www.w3.org/2004/02/skos/core#prefLabel",
    "http://purl.org/dc/elements/1.1/title",
    "http://purl.org/dc/terms/title",
    "http://schema.org/name",
)
_LOCAL_NAME = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_.\-]*[A-Za-z0-9_\-])?$")
_UNSAFE_IRI_CHARS = re.compile(r'[\s<>"{}|^`\\]')
_LABEL_BATCH_SIZE = 100


def label_predicates(*, normalize_schema: bool = True) -> tuple[str, ...]:
    """Return label/title/name predicate IRIs matching the KG's schema.org scheme."""
    if normalize_schema:
        return _BASE_LABEL_PREDICATES
    return (*_BASE_LABEL_PREDICATES, "https://schema.org/name")


def escape_sparql_string(text: str) -> str:
    """Escape characters that break a double-quoted SPARQL string literal."""
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


def truncate_literal(value: Any, max_len: int = MAX_LITERAL_PREVIEW) -> str:
    """Return a compact string preview of a literal value."""
    text = str(value)
    return text if len(text) <= max_len else text[:max_len] + "…"


def is_safe_iri(iri: str) -> bool:
    """Return True if ``iri`` is an HTTP(S) IRI safe to place inside ``<...>``."""
    return iri.startswith(("http://", "https://")) and not _UNSAFE_IRI_CHARS.search(iri)


async def run_explore(
    query: str, *, normalize_schema: bool = True
) -> list[dict[str, Any]]:
    """Run an exploratory JSON SPARQL query using the server's default timeout."""
    result = await run_sparql(
        query,
        fmt="json",
        normalize_schema=normalize_schema,
    )
    return list(result.get("rows", []))


async def resolve_iri(
    shortname: str, term: str
) -> tuple[str | None, dict[str, str], bool]:
    """Resolve a full IRI, schema CURIE, or OBO CURIE for ``shortname``.

    Returns ``(iri_or_none, prefixes, normalize_schema)``; ``normalize_schema`` is
    False when the KG or caller uses ``https://schema.org/``.
    """
    raw_kg = await _kg_prefixes(shortname)
    kg_uses_https = "https://schema.org/" in raw_kg.values()
    prefixes: dict[str, str] = {
        **STANDARD_PREFIXES,
        "schema": "http://schema.org/",
        **({} if kg_uses_https else {"schema_https": "https://schema.org/"}),
        **raw_kg,
    }
    raw = term.strip()
    if raw.startswith("<") and raw.endswith(">"):
        raw = raw[1:-1].strip()
    if not raw:
        return None, prefixes, not kg_uses_https

    if raw.startswith(("http://", "https://")):
        if not is_safe_iri(raw):
            return None, prefixes, not kg_uses_https
        if raw.startswith("https://schema.org/") and not kg_uses_https:
            return canonicalize_schema_org_iri(raw), prefixes, True
        return raw, prefixes, not kg_uses_https

    if ":" in raw and not any(ch.isspace() for ch in raw):
        prefix, _, local = raw.partition(":")
        ns = prefixes.get(prefix) or (
            "https://schema.org/" if prefix == "schema_https" else None
        )
        if ns and local:
            expanded = ns + local
            if not is_safe_iri(expanded):
                return None, prefixes, not kg_uses_https
            normalize = not (
                kg_uses_https or expanded.startswith("https://schema.org/")
            )
            return expanded, prefixes, normalize
        obo_uri = _to_uri(raw)
        if obo_uri != raw and is_safe_iri(obo_uri):
            return obo_uri, prefixes, not kg_uses_https

    return None, prefixes, not kg_uses_https


class PrefixCompactor:
    """Shorten IRIs to ``prefix:local`` and track only the prefixes used."""

    def __init__(self, prefixes: Mapping[str, str]) -> None:
        """Pre-sort ``prefixes`` longest-namespace-first (preferring ``dcterms``)."""
        self._ordered = sorted(
            prefixes.items(), key=lambda kv: (-len(kv[1]), kv[0] == "dct", kv[0])
        )
        self.used: dict[str, str] = {}

    def compact(self, value: Any, *, record: bool = True) -> Any:
        """Compact an HTTP(S) IRI string when a prefix matches a valid local name."""
        if not isinstance(value, str) or not value.startswith(("http://", "https://")):
            return value
        for prefix, ns in self._ordered:
            if value.startswith(ns) and _LOCAL_NAME.match(value[len(ns) :]):
                if record:
                    self.used[prefix] = ns
                return f"{prefix}:{value[len(ns) :]}"
        return value

    def sparql_prefixes(self) -> str:
        """Format recorded prefixes as sorted ``PREFIX`` declarations."""
        return "\n".join(f"PREFIX {p}: <{ns}>" for p, ns in sorted(self.used.items()))


async def batch_fetch_labels(
    ng: str, uris: Iterable[str], *, normalize_schema: bool = True
) -> dict[str, str]:
    """Fetch one label/title/name per URI inside ``ng``, preferring English labels."""
    unique = list(dict.fromkeys(u for u in uris if is_safe_iri(u)))
    if not unique or not is_safe_iri(ng):
        return {}

    preds = label_predicates(normalize_schema=normalize_schema)
    pred_rank = {p: i for i, p in enumerate(preds)}
    pred_values = " ".join(f"<{p}>" for p in preds)
    lang_rank = {"en": 0, "": 1}
    best: dict[str, tuple[tuple[int, int], str]] = {}
    for start in range(0, len(unique), _LABEL_BATCH_SIZE):
        values = " ".join(f"<{u}>" for u in unique[start : start + _LABEL_BATCH_SIZE])
        query = (
            "SELECT ?uri ?lp ?label (LANG(?label) AS ?lang) WHERE {\n"
            f"  GRAPH <{ng}> {{\n"
            f"    VALUES ?uri {{ {values} }}\n"
            f"    VALUES ?lp {{ {pred_values} }}\n"
            "    ?uri ?lp ?label .\n"
            "  }\n"
            "}"
        )
        try:
            rows = await run_explore(query, normalize_schema=normalize_schema)
        except SparqlError:
            continue
        for row in rows:
            uri, label = row.get("uri"), row.get("label")
            if not isinstance(uri, str) or label is None or not str(label):
                continue
            lang = str(row.get("lang") or "").lower()
            lp = str(row.get("lp") or "")
            score = (
                lang_rank.get(lang, 0 if lang.startswith("en-") else 2),
                pred_rank.get(lp, len(preds)),
            )
            if uri not in best or score < best[uri][0]:
                best[uri] = (score, str(label))
    return {uri: truncate_literal(lbl) for uri, (_, lbl) in best.items()}


def trim_tables(
    reply: dict[str, Any],
    table_keys: tuple[str, ...],
    note: str,
    *,
    budget: int = REPLY_CHAR_BUDGET,
) -> dict[str, Any]:
    """Trim columnar tables in ``reply`` fairly to stay under ``budget``."""
    if reply_size(reply) <= budget:
        return reply
    tables: list[tuple[dict[str, Any], list[Any]]] = [
        (tbl, list(tbl.get("data") or []))
        for key in table_keys
        if isinstance(tbl := reply.get(key), dict) and tbl.get("data")
    ]
    if not tables:
        return reply

    reply["truncated"] = True
    reply["note"] = f"{reply['note']} {note}" if reply.get("note") else note
    trimmed_ids: set[int] = set()

    def _set_rows(idx: int, kept: list[Any]) -> None:
        tbl, orig = tables[idx]
        tbl["data"] = kept
        tbl["count"] = len(kept)
        if len(kept) < len(orig):
            tbl["total"] = len(orig)
        else:
            tbl.pop("total", None)

    while reply_size(reply) > budget:
        non_empty = [i for i, (tbl, _) in enumerate(tables) if tbl["data"]]
        if not non_empty:
            break
        idx = max(non_empty, key=lambda i: reply_size(tables[i][0]["data"]))
        _set_rows(idx, tables[idx][0]["data"][: len(tables[idx][0]["data"]) // 2])
        trimmed_ids.add(idx)

    def _refill(idx: int) -> None:
        orig = tables[idx][1]
        floor = len(tables[idx][0]["data"])
        _set_rows(idx, orig)
        cap_items(
            reply,
            lambda: orig,
            lambda kept: _set_rows(idx, kept),
            budget=budget,
            floor=floor,
        )

    for idx in sorted(trimmed_ids, key=lambda i: reply_size(tables[i][0]["data"])):
        _refill(idx)
    return reply
