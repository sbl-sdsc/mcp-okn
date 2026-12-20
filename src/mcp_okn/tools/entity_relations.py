"""Entity neighborhood exploration tool: explore_entity_relations."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from ..app import mcp
from ..sparql import SparqlError, error_summary, named_graph
from ._explore_common import (
    PrefixCompactor,
    batch_fetch_labels,
    escape_sparql_string,
    is_safe_iri,
    resolve_iri,
    run_explore,
    trim_tables,
    truncate_literal,
)

#: Above this triple count, summarize on QLever instead of fetching all triples.
HUB_THRESHOLD = 10_000

_MAX_NUM_ENTS = 10
_HUB_SUMMARY_LIMIT = 50
_LITERAL_LOOKUP_LIMIT = 500
_DIR_ORDER = {"outgoing": 0, "incoming": 1}
_QUOTED_LITERAL = re.compile(
    r"""^(?P<lex>"(?:[^"\\\r\n]|\\[tbnrf"'\\])*"|'(?:[^'\\\r\n]|\\[tbnrf"'\\])*')"""
    r"""(?:(?P<lang>@[A-Za-z]+(?:-[A-Za-z0-9]+)*)"""
    r"""|\^\^(?:<(?P<dt_iri>[^<>\s"{}|^`\\]+)>"""
    r"""|(?P<dt_prefix>[A-Za-z][\w-]*):(?P<dt_local>[A-Za-z0-9_.-]+)))?\Z"""
)
_TRIM_NOTE = (
    "Reply trimmed to stay within the size budget; pass `property_filter` "
    "or a smaller `num_ents` to inspect specific predicates."
)

#: Normalized predicate group: ``(prop_iri, direction, is_literal, count_or_none, neighbors)``.
_Group = tuple[str, str, bool, int | None, list[str]]


def _format_literal(raw: str, prefixes: Mapping[str, str]) -> str:
    """Preserve valid SPARQL literals (expanding datatypes); quote bare text."""
    text = raw.strip()
    match = _QUOTED_LITERAL.match(text)
    if not match:
        return f'"{escape_sparql_string(text)}"'
    dt_prefix = match.group("dt_prefix")
    dt_local = match.group("dt_local")
    if isinstance(dt_prefix, str) and isinstance(dt_local, str):
        ns = prefixes.get(dt_prefix) or (
            "https://schema.org/" if dt_prefix == "schema_https" else None
        )
        if not ns:
            return f'"{escape_sparql_string(text)}"'
        expanded = ns + dt_local
        if not is_safe_iri(expanded):
            return f'"{escape_sparql_string(text)}"'
        return f"{match.group('lex')}^^<{expanded}>"
    return text


def _to_bool(value: Any) -> bool:
    return value if isinstance(value, bool) else str(value).lower() in ("true", "1")


def _neighbors_union(iri: str, prop_filter: str | None = None) -> str:
    flt = ""
    if prop_filter:
        esc = escape_sparql_string(prop_filter.lower())
        flt = f' FILTER(CONTAINS(LCASE(STR(?property)), "{esc}"))'
    return (
        f"    {{ <{iri}> ?property ?neighbor .{flt}"
        ' BIND("outgoing" AS ?direction)'
        " BIND(isLiteral(?neighbor) AS ?isLiteral) }\n"
        "    UNION\n"
        f"    {{ ?neighbor ?property <{iri}> .{flt}"
        ' BIND("incoming" AS ?direction)'
        " BIND(false AS ?isLiteral) }"
    )


async def _expand_property_filter(
    shortname: str, raw_filter: str, prefixes: Mapping[str, str]
) -> str:
    """Expand a prefixed or IRI ``property_filter`` against ``prefixes``."""
    resolved, _, _ = await resolve_iri(shortname, raw_filter)
    if resolved:
        return resolved
    if raw_filter.endswith(":") and not any(ch.isspace() for ch in raw_filter):
        prefix = raw_filter[:-1]
        ns = prefixes.get(prefix) or (
            "https://schema.org/" if prefix == "schema_https" else None
        )
        if ns:
            return ns
    return raw_filter


def _group_rows(rows: list[dict[str, Any]], num_ents: int) -> list[_Group]:
    """Group triple rows by ``(property, direction, isLiteral)`` keeping ``num_ents``."""
    buckets: dict[tuple[str, str, bool], list[str]] = defaultdict(list)
    seen: dict[tuple[str, str, bool], set[str]] = defaultdict(set)
    for row in rows:
        prop, neighbor = row.get("property"), row.get("neighbor")
        if not isinstance(prop, str) or neighbor is None:
            continue
        key = (
            prop,
            str(row.get("direction") or "outgoing"),
            _to_bool(row.get("isLiteral")),
        )
        n_str = str(neighbor)
        if len(buckets[key]) < num_ents and n_str not in seen[key]:
            seen[key].add(n_str)
            buckets[key].append(n_str)
    return [(p, d, lit, None, ns) for (p, d, lit), ns in buckets.items()]


async def _render_reply(
    shortname: str,
    ng: str,
    target: str,
    groups: list[_Group],
    comp: PrefixCompactor,
    *,
    hub_mode: bool,
    with_counts: bool,
    needle: str | None,
    normalize_schema: bool,
    note: str | None = None,
) -> dict[str, Any]:
    """Filter groups, batch-fetch neighbor labels, compact IRIs, and cap size."""
    kept: list[tuple[str, str, bool, int | None, list[str]]] = []
    uri_neighbors: list[str] = []
    for prop, direction, is_lit, count, neighbors in groups:
        preview = str(comp.compact(prop, record=False))
        if needle and needle not in prop.lower() and needle not in preview.lower():
            continue
        kept.append((str(comp.compact(prop)), direction, is_lit, count, neighbors))
        if not is_lit:
            uri_neighbors.extend(n for n in neighbors if is_safe_iri(n))

    labels = await batch_fetch_labels(
        ng, uri_neighbors, normalize_schema=normalize_schema
    )
    kept.sort(
        key=lambda g: (
            _DIR_ORDER.get(g[1], 2),
            -(g[3] or 0) if with_counts else 0,
            g[0],
        )
    )

    attr_data: list[list[Any]] = []
    rel_data: list[list[Any]] = []
    for prop_c, direction, is_lit, count, neighbors in kept:
        head: list[Any] = (
            [prop_c, direction, count] if with_counts else [prop_c, direction]
        )
        if is_lit:
            attr_data.append([*head, [truncate_literal(n) for n in neighbors]])
        else:
            rel_data.append(
                [
                    *head,
                    [comp.compact(n) for n in neighbors],
                    [labels.get(n, "") for n in neighbors],
                ]
            )

    base_cols = (
        ["property", "direction", "count"] if with_counts else ["property", "direction"]
    )
    reply: dict[str, Any] = {
        "shortname": shortname,
        "target": target,
        "hub_mode": hub_mode,
        "attributes": {
            "columns": [*base_cols, "examples"],
            "data": attr_data,
            "count": len(attr_data),
        },
        "relations": {
            "columns": [*base_cols, "example_neighbors", "example_labels"],
            "data": rel_data,
            "count": len(rel_data),
        },
    }
    if note:
        reply["note"] = note
    if header := comp.sparql_prefixes():
        reply["sparql_prefixes"] = header
    return trim_tables(reply, ("relations", "attributes"), _TRIM_NOTE)


@mcp.tool()
async def explore_entity_relations(
    shortname: str,
    entity_uri_or_literal: str,
    num_ents: int = 3,
    property_filter: str | None = None,
) -> dict[str, Any]:
    """List incoming and outgoing predicates with sample neighbors for an entity.

    Use this instead of `SELECT ?p ?o` probes when you have an entity IRI and
    want its actual populated attributes and relations in one call — or pass an
    exact literal string (e.g. `"E-MTAB-5477"`, `"asthma"@en`) to find entities
    carrying that value. Exploratory — not logged to the session transcript.

    Args:
        shortname: KG shortname from `list_kgs` (e.g. `climatemodelskg`).
        entity_uri_or_literal: Full IRI, prefixed name from `get_schema`, OBO
            CURIE, or exact literal string to reverse-lookup.
        num_ents: Sample neighbors per predicate (default 3, capped at 10).
        property_filter: Optional case-insensitive substring filter on
            predicate IRIs or compacted names.

    Returns:
        `{"shortname", "target", "hub_mode", "attributes": {"columns", "data",
        "count"}, "relations": {"columns", "data", "count"}, "sparql_prefixes"}`.
    """
    kg = shortname.strip()
    if not kg:
        return {"error": "shortname must be a non-empty KG shortname from list_kgs."}
    raw_target = entity_uri_or_literal.strip()
    if not raw_target:
        return {"error": "entity_uri_or_literal must be non-empty."}

    capped = max(1, min(int(num_ents), _MAX_NUM_ENTS))
    raw_filter = property_filter.strip() if property_filter else None
    ng = named_graph(kg)
    if not is_safe_iri(ng):
        return {
            "error": f"Invalid KG shortname {kg!r}; could not form a safe graph IRI."
        }

    try:
        entity_iri, prefixes, normalize_schema = await resolve_iri(kg, raw_target)
        comp = PrefixCompactor(prefixes)
        expanded_filter = (
            await _expand_property_filter(kg, raw_filter, prefixes)
            if raw_filter
            else None
        )
        needle = expanded_filter.lower() if expanded_filter else None

        if entity_iri is None:
            if raw_target.strip("<>").strip().startswith(("http://", "https://")):
                return {
                    "error": (
                        f"Malformed IRI {raw_target!r}; IRIs must not contain "
                        "whitespace or unsafe characters."
                    ),
                    "shortname": kg,
                    "target": raw_target,
                }
            safe_lit = _format_literal(raw_target, prefixes)
            q = (
                "SELECT ?property ?neighbor WHERE {\n"
                f"  GRAPH <{ng}> {{ ?neighbor ?property {safe_lit} . }}\n"
                f"}}\nLIMIT {_LITERAL_LOOKUP_LIMIT}"
            )
            lit_rows = [
                {
                    "property": r.get("property"),
                    "neighbor": r.get("neighbor"),
                    "direction": "incoming",
                    "isLiteral": False,
                }
                for r in await run_explore(q, normalize_schema=normalize_schema)
            ]
            return await _render_reply(
                kg,
                ng,
                safe_lit,
                _group_rows(lit_rows, capped),
                comp,
                hub_mode=False,
                with_counts=False,
                needle=needle,
                normalize_schema=normalize_schema,
            )

        target = str(comp.compact(entity_iri))
        count_q = (
            "SELECT (COUNT(*) AS ?n) WHERE {\n"
            f"  GRAPH <{ng}> {{\n"
            f"    {{ <{entity_iri}> ?p ?o . }} UNION {{ ?s ?p <{entity_iri}> . }}\n"
            "  }\n}"
        )
        count_rows = await run_explore(count_q, normalize_schema=normalize_schema)
        size = (
            int(count_rows[0]["n"])
            if count_rows and count_rows[0].get("n") is not None
            else 0
        )

        if size == 0:
            groups: list[_Group] = []
            hub_mode, with_counts, note = False, False, None
        elif size > HUB_THRESHOLD and not raw_filter:
            hub_q = (
                "SELECT ?property ?direction ?isLiteral (COUNT(*) AS ?count) "
                "(SAMPLE(?neighbor) AS ?sample) WHERE {\n"
                f"  GRAPH <{ng}> {{\n{_neighbors_union(entity_iri)}\n"
                "  }\n}\n"
                "GROUP BY ?property ?direction ?isLiteral\n"
                "ORDER BY DESC(?count)\n"
                f"LIMIT {_HUB_SUMMARY_LIMIT}"
            )
            rows = await run_explore(hub_q, normalize_schema=normalize_schema)
            groups = [
                (
                    r["property"],
                    str(r.get("direction") or "outgoing"),
                    _to_bool(r.get("isLiteral")),
                    int(r.get("count") or 0),
                    [] if r.get("sample") is None else [str(r["sample"])],
                )
                for r in rows
                if isinstance(r.get("property"), str)
            ]
            hub_mode, with_counts = True, True
            note = (
                f"Hub entity ({size:,} triples). Showing top predicates with "
                "triple counts and one sample neighbor each; pass "
                "`property_filter` to inspect more examples of a specific relation."
            )
        else:
            hub_mode = size > HUB_THRESHOLD
            with_counts = False
            sample_limit = max(500, capped * 100)
            limit_clause = f"\nLIMIT {sample_limit}" if hub_mode else ""
            sparql_filter = expanded_filter if hub_mode and expanded_filter else None
            q = (
                "SELECT ?property ?neighbor ?direction ?isLiteral WHERE {\n"
                f"  GRAPH <{ng}> {{\n{_neighbors_union(entity_iri, sparql_filter)}\n"
                "  }\n}" + limit_clause
            )
            rows = await run_explore(q, normalize_schema=normalize_schema)
            groups = _group_rows(rows, capped)
            if hub_mode and raw_filter:
                note = (
                    f"Hub entity ({size:,} triples). Showing up to {capped} examples "
                    f"per predicate matching {raw_filter!r}."
                )
                if len(rows) >= sample_limit:
                    note += (
                        f" Results were sampled from the first {sample_limit:,} "
                        "matching triples."
                    )
            else:
                note = None

        return await _render_reply(
            kg,
            ng,
            target,
            groups,
            comp,
            hub_mode=hub_mode,
            with_counts=with_counts,
            needle=needle,
            normalize_schema=normalize_schema,
            note=note,
        )
    except SparqlError as exc:
        return {"error": error_summary(exc), "shortname": kg, "target": raw_target}
