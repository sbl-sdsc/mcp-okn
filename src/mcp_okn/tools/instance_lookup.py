"""Class-instance lookup tool: lookup_class_instances."""

from __future__ import annotations

from typing import Any, Literal

from ..app import mcp
from ..sparql import SparqlError, error_summary, named_graph
from ._explore_common import (
    PrefixCompactor,
    batch_fetch_labels,
    escape_sparql_string,
    is_safe_iri,
    label_predicates,
    resolve_iri,
    run_explore,
    trim_tables,
    truncate_literal,
)

#: Overly generic root classes whose scans read entire graphs and time out.
_ROOT_CLASSES = frozenset(
    {
        "http://www.w3.org/2002/07/owl#Thing",
        "http://www.w3.org/2002/07/owl#Class",
        "http://www.w3.org/2002/07/owl#NamedIndividual",
        "http://www.w3.org/2000/01/rdf-schema#Resource",
        "http://www.w3.org/2000/01/rdf-schema#Class",
        "http://schema.org/Thing",
        "https://schema.org/Thing",
        "https://w3id.org/biolink/vocab/NamedThing",
    }
)
_MAX_LIMIT = 50
_MAX_ATTR_LEN = 200
_TRIM_NOTE = (
    "Results trimmed to stay within the reply size budget; pass a smaller "
    "`limit` or a more specific `exact_term`."
)


def _match_expr(var: str, term_lower: str, *, exact: bool) -> str:
    """Build a case-insensitive exact or substring SPARQL FILTER expression."""
    esc = escape_sparql_string(term_lower)
    return (
        f'LCASE(STR(?{var})) = "{esc}"'
        if exact
        else f'CONTAINS(LCASE(STR(?{var})), "{esc}")'
    )


def _label_query(
    ng: str,
    class_iri: str,
    term_lower: str,
    limit: int,
    *,
    exact: bool,
    normalize_schema: bool,
) -> str:
    preds = " ".join(
        f"<{p}>" for p in label_predicates(normalize_schema=normalize_schema)
    )
    return (
        "SELECT DISTINCT ?entity ?label WHERE {\n"
        f"  GRAPH <{ng}> {{\n"
        f"    VALUES ?lp {{ {preds} }}\n"
        f"    ?entity a <{class_iri}> ; ?lp ?label .\n"
        f"    FILTER({_match_expr('label', term_lower, exact=exact)})\n"
        "  }\n"
        f"}}\nLIMIT {limit * 3}"
    )


def _uri_query(ng: str, class_iri: str, term_lower: str, limit: int) -> str:
    return (
        "SELECT DISTINCT ?entity WHERE {\n"
        f"  GRAPH <{ng}> {{\n"
        f"    ?entity a <{class_iri}> .\n"
        f"    FILTER({_match_expr('entity', term_lower, exact=False)})\n"
        "  }\n"
        f"}}\nLIMIT {limit}"
    )


def _attr_query(
    ng: str, class_iri: str, term_lower: str, limit: int, *, exact: bool
) -> str:
    return (
        "SELECT DISTINCT ?entity ?prop ?val WHERE {\n"
        f"  GRAPH <{ng}> {{\n"
        f"    ?entity a <{class_iri}> ; ?prop ?val .\n"
        f"    FILTER(isLiteral(?val) && STRLEN(STR(?val)) < {_MAX_ATTR_LEN}"
        f" && {_match_expr('val', term_lower, exact=exact)})\n"
        "  }\n"
        f"}}\nLIMIT {limit}"
    )


async def _pairs_from_entities(
    ng: str, rows: list[dict[str, Any]], limit: int, *, normalize_schema: bool
) -> list[tuple[str, str]]:
    """Deduplicate entity URIs from ``rows`` and attach batch-fetched labels."""
    entities = list(
        dict.fromkeys(r["entity"] for r in rows if isinstance(r.get("entity"), str))
    )[:limit]
    labels = await batch_fetch_labels(ng, entities, normalize_schema=normalize_schema)
    return [(e, labels.get(e, "")) for e in entities]


async def _search_labels(
    ng: str,
    class_iri: str,
    exact: str,
    fallback: str,
    limit: int,
    *,
    normalize_schema: bool,
) -> tuple[str, list[tuple[str, str]]]:
    """Run exact-label → substring-label → URI-substring → fallback cascade."""
    lo = exact.lower()
    stages: list[tuple[str, str, bool]] = [
        (
            "exact_label",
            _label_query(
                ng, class_iri, lo, limit, exact=True, normalize_schema=normalize_schema
            ),
            False,
        ),
        (
            "substring_label",
            _label_query(
                ng, class_iri, lo, limit, exact=False, normalize_schema=normalize_schema
            ),
            False,
        ),
        ("uri_substring", _uri_query(ng, class_iri, lo, limit), True),
    ]
    if fallback:
        fb = fallback.lower()
        stages += [
            (
                "fallback_label",
                _label_query(
                    ng,
                    class_iri,
                    fb,
                    limit,
                    exact=False,
                    normalize_schema=normalize_schema,
                ),
                False,
            ),
            ("fallback_uri", _uri_query(ng, class_iri, fb, limit), True),
        ]

    for stage, query, uri_only in stages:
        rows = await run_explore(query, normalize_schema=normalize_schema)
        if not rows:
            continue
        if uri_only:
            return stage, await _pairs_from_entities(
                ng, rows, limit, normalize_schema=normalize_schema
            )
        seen: dict[str, str] = {}
        for row in rows:
            ent = row.get("entity")
            if isinstance(ent, str) and ent not in seen:
                lbl = row.get("label")
                seen[ent] = "" if lbl is None else truncate_literal(lbl)
                if len(seen) >= limit:
                    break
        return stage, list(seen.items())
    return "none", []


async def _search_attributes(
    ng: str,
    class_iri: str,
    exact: str,
    fallback: str,
    limit: int,
    *,
    normalize_schema: bool,
) -> tuple[str, list[tuple[str, str, str]]]:
    """Run exact-attribute → substring-attribute → fallback-attribute cascade."""
    lo = exact.lower()
    stages: list[tuple[str, str, bool]] = [
        ("exact_attribute", lo, True),
        ("substring_attribute", lo, False),
    ]
    if fallback:
        stages.append(("fallback_attribute", fallback.lower(), False))

    for stage, term, is_exact in stages:
        rows = await run_explore(
            _attr_query(ng, class_iri, term, limit, exact=is_exact),
            normalize_schema=normalize_schema,
        )
        if not rows:
            continue
        seen: list[tuple[str, str, str]] = []
        seen_set: set[tuple[str, str, str]] = set()
        for row in rows:
            ent, prop, val = row.get("entity"), row.get("prop"), row.get("val")
            if not isinstance(ent, str) or not isinstance(prop, str):
                continue
            key = (ent, prop, "" if val is None else truncate_literal(val))
            if key not in seen_set:
                seen_set.add(key)
                seen.append(key)
                if len(seen) >= limit:
                    break
        return stage, seen
    return "none", []


@mcp.tool()
async def lookup_class_instances(
    shortname: str,
    class_uri: str,
    exact_term: str | None = None,
    fallback_term: str | None = None,
    limit: int = 10,
    mode: Literal["labels_only", "all_attributes"] = "labels_only",
) -> dict[str, Any]:
    """Find instances of a class inside a specific KG, optionally matched by name.

    Use this instead of `FILTER(CONTAINS/REGEX)` probes in `sparql_query` when
    the question names a specific entity (a model, study, key event, site,
    treatment, …) that lives inside a KG rather than in `ubergraph`.
    Exploratory — not logged to the session transcript.

    Args:
        shortname: KG shortname from `list_kgs` (e.g. `climatemodelskg`).
        class_uri: Class IRI or prefixed name from `get_schema` (never a broad
            root class such as `owl:Thing`).
        exact_term: Optional entity name or literal value to match. Omit to
            sample instances of the class.
        fallback_term: Optional shorter or broader term tried if `exact_term`
            returns no matches (e.g. `exact_term="Farm Land Erosion"`,
            `fallback_term="Erosion"`).
        limit: Max instances to return (default 10, capped at 50).
        mode: `'labels_only'` (default) searches label/title/name predicates
            (falling back to URI substring); `'all_attributes'` searches any
            literal property (<200 chars) on instances of the class.

    Returns:
        `{"shortname", "class_uri", "match_stage", "instances": {"columns",
        "data", "count"}, "sparql_prefixes"}`.
    """
    kg = shortname.strip()
    if not kg:
        return {"error": "shortname must be a non-empty KG shortname from list_kgs."}
    if mode not in ("labels_only", "all_attributes"):
        return {
            "error": f"Invalid mode {mode!r}; use 'labels_only' or 'all_attributes'."
        }

    ng = named_graph(kg)
    if not is_safe_iri(ng):
        return {
            "error": f"Invalid KG shortname {kg!r}; could not form a safe graph IRI."
        }

    compact_class = class_uri.strip()
    try:
        class_iri, prefixes, normalize_schema = await resolve_iri(kg, class_uri)
        if class_iri is None:
            return {
                "error": (
                    f"Could not resolve class_uri {class_uri!r} for {kg!r}. Pass a "
                    "full IRI or a prefixed name from get_schema(shortname)."
                )
            }
        if class_iri in _ROOT_CLASSES:
            return {
                "error": (
                    f"Refusing to scan generic root class {class_uri!r}; pass a "
                    f"specific class from get_schema({kg!r})."
                )
            }

        capped = max(1, min(int(limit), _MAX_LIMIT))
        comp = PrefixCompactor(prefixes)
        compact_class = str(comp.compact(class_iri))
        exact = exact_term.strip() if exact_term else ""
        fallback = fallback_term.strip() if fallback_term else ""
        if fallback.lower() == exact.lower():
            fallback = ""

        if not exact:
            sample_q = (
                "SELECT DISTINCT ?entity WHERE {\n"
                f"  GRAPH <{ng}> {{ ?entity a <{class_iri}> . }}\n"
                f"}}\nLIMIT {capped}"
            )
            rows = await run_explore(sample_q, normalize_schema=normalize_schema)
            pairs = await _pairs_from_entities(
                ng, rows, capped, normalize_schema=normalize_schema
            )
            stage, cols = "sample", ["entity", "label"]
            data: list[list[Any]] = [[comp.compact(e), lbl] for e, lbl in pairs]
        elif mode == "labels_only":
            stage, pairs = await _search_labels(
                ng,
                class_iri,
                exact,
                fallback,
                capped,
                normalize_schema=normalize_schema,
            )
            cols = ["entity", "label"]
            data = [[comp.compact(e), lbl] for e, lbl in pairs]
        else:
            stage, attr_rows = await _search_attributes(
                ng,
                class_iri,
                exact,
                fallback,
                capped,
                normalize_schema=normalize_schema,
            )
            labels = await batch_fetch_labels(
                ng, (r[0] for r in attr_rows), normalize_schema=normalize_schema
            )
            cols = ["entity", "label", "property", "value"]
            data = [
                [comp.compact(e), labels.get(e, ""), comp.compact(p), v]
                for e, p, v in attr_rows
            ]
    except SparqlError as exc:
        return {
            "error": error_summary(exc),
            "shortname": kg,
            "class_uri": compact_class,
        }

    reply: dict[str, Any] = {
        "shortname": kg,
        "class_uri": compact_class,
        "match_stage": stage,
        "instances": {"columns": cols, "data": data, "count": len(data)},
    }
    if header := comp.sparql_prefixes():
        reply["sparql_prefixes"] = header
    return trim_tables(reply, ("instances",), _TRIM_NOTE)
