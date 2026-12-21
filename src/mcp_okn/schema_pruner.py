"""Question-aware schema pruning for :func:`mcp_okn.tools.schema_tools.get_schema`.

Large Proto-OKN schemas (up to 232K chars) exceed the 40K reply budget, forcing
:func:`mcp_okn.schema_view.fit_to_budget` to drop descriptions and tail rows.
When ``question`` is given and the compacted schema is at least
``MCP_OKN_PRUNER_MIN_CHARS`` chars, this module selects relevant schema items
via an env-configured HTTP LLM endpoint *before* budget truncation, applies
structural closure, and returns a filtered copy of the schema tables. Any
missing config, error, timeout, or empty selection falls back cleanly.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from .budget import reply_size
from .query_lint import SCAN_TIMEOUT, STANDARD_PREFIXES
from .sparql import named_graph, run_sparql

logger = logging.getLogger(__name__)

_META_CLASSES = frozenset(
    {
        "owl:Class",
        "owl:ObjectProperty",
        "owl:DatatypeProperty",
        "owl:AnnotationProperty",
        "owl:Ontology",
        "owl_https:Class",
        "owl_https:ObjectProperty",
        "owl_https:DatatypeProperty",
        "owl_https:AnnotationProperty",
        "owl_https:Ontology",
        "rdfs:Class",
        "rdf:Property",
        "http://www.w3.org/2002/07/owl#Class",
        "https://www.w3.org/2002/07/owl#Class",
        "http://www.w3.org/2002/07/owl#ObjectProperty",
        "https://www.w3.org/2002/07/owl#ObjectProperty",
        "http://www.w3.org/2002/07/owl#DatatypeProperty",
        "https://www.w3.org/2002/07/owl#DatatypeProperty",
        "http://www.w3.org/2002/07/owl#AnnotationProperty",
        "https://www.w3.org/2002/07/owl#AnnotationProperty",
        "http://www.w3.org/2002/07/owl#Ontology",
        "https://www.w3.org/2002/07/owl#Ontology",
        "http://www.w3.org/2000/01/rdf-schema#Class",
        "http://www.w3.org/1999/02/22-rdf-syntax-ns#Property",
    }
)
_LITERAL_PREFIXES = ("xsd:", "http://www.w3.org/2001/XMLSchema#")
_LITERAL_TYPES = frozenset(
    {"rdf:langString", "rdfs:Literal", "rdf:HTML", "rdf:XMLLiteral"}
)
_NAME_ATTRIBUTES = frozenset({"name", "label", "title", "preflabel", "altlabel"})

_MAX_QUESTION_CHARS = 2000
_MAX_PAIR_CACHE = 512

_PAIR_RE = re.compile(
    r"^(?P<source>.*?)\s*→\s*(?P<target>.*?)(?:\s*\((?P<count>[\d,]+)\))?$"
)
_MORE_RE = re.compile(r"^\+(\d[\d,]*) more$")
_PREFIX_DECL = re.compile(r"(?i)PREFIX\s+([\w.\-]*):\s*<([^>]+)>")
_JSON_FENCE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```")

#: Cached full class-pair breakdowns per ``(shortname, predicate_iri)``.
_PAIR_CACHE: dict[tuple[str, str], list[tuple[str, str | None, int | None]]] = {}

SELECTION_INSTRUCTIONS = """\
You select the relevant subset of a knowledge-graph schema for another agent
that will write a SPARQL query to answer a user question. Everything you omit
from both `needed` and `uncertain` is hidden from the agent.

The schema lists:
- classes (C ids), with instance counts;
- relations (R ids): properties linking instances (subject class -> object class,
  with triple counts);
- attributes (A ids): literal-valued properties (subject classes -> value type).

Return JSON with keys `reasoning`, `needed`, and `uncertain`:
- reasoning: 1-3 concise sentences mapping question concepts to schema ids.
- needed: ids very likely required — target classes, connecting relations
  (including intermediate hop classes/relations), attributes filtered/sorted/
  returned, and label/name/title attributes on those classes.
- uncertain: any plausible alternative path, synonym, or candidate class. Err on
  the side of including plausible ids: keeping extra ids is cheap, omitting a
  needed id breaks the query.

CROSS-KG & IDENTIFIER RULE: The question may span multiple Proto-OKN graphs, so
this graph may answer only part of it. On relevant classes, ALWAYS keep
predicates and attributes carrying external/ontology identifiers or crosswalks
(such as skos:exactMatch, owl:sameAs, rdfs:seeAlso, oboInOwl:hasDbXref,
InChIKey, UniProt, Ensembl, NCBI Gene/Entrez, MONDO, DOID, HP, GO, UBERON, or
similar external IDs/accessions), even if the question does not name them.

Match by meaning, not exact spelling. Read descriptions as well as URIs."""

_TOOL_NAME = "submit_schema_selection"
_TOOL_DESC = "Submit schema item IDs needed or plausibly needed for the question."
_TOOL_PARAMS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "reasoning": {"type": "string"},
        "needed": {"type": "array", "items": {"type": "string"}},
        "uncertain": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["reasoning", "needed", "uncertain"],
}


@dataclass
class Pair:
    """One subject-class → object-class (or value-type) pair for a property."""

    source: str
    target: str
    count: int | None = None
    source_uri: str | None = None
    target_uri: str | None = None


@dataclass
class SchemaItem:
    """One class, relation, or attribute in a schema catalog."""

    id: str
    kind: str  # "class", "relation", or "attribute"
    uri: str
    description: str = ""
    count: int | None = None
    pairs: list[Pair] = field(default_factory=list)
    more_pairs: int = 0
    edge_props: list[str] = field(default_factory=list)

    def classes(self) -> set[str]:
        """Class URIs referenced by this property's pairs."""
        return {
            u for p in self.pairs for u in (p.source_uri, p.target_uri) if u is not None
        }


@dataclass
class SchemaCatalog:
    """Indexed catalog of a compacted ``get_schema`` reply."""

    items: list[SchemaItem]
    sparql_prefixes: str = ""
    by_id: dict[str, SchemaItem] = field(init=False)
    by_uri: dict[str, SchemaItem] = field(init=False)
    class_by_uri: dict[str, SchemaItem] = field(init=False)
    namespaces: dict[str, str] = field(init=False)

    def __post_init__(self) -> None:
        """Build lookup tables by short ID, compacted URI, and prefix namespace."""
        self.by_id = {item.id: item for item in self.items}
        self.by_uri = {item.uri: item for item in self.items}
        self.class_by_uri = {
            item.uri: item for item in self.items if item.kind == "class"
        }
        self.namespaces = {
            **STANDARD_PREFIXES,
            **dict(_PREFIX_DECL.findall(self.sparql_prefixes)),
        }

    def of_kind(self, kind: str) -> list[SchemaItem]:
        """Return items matching ``kind``."""
        return [item for item in self.items if item.kind == kind]

    def expand(self, name: str) -> str | None:
        """Expand a compacted ``prefix:local`` name to its full IRI."""
        if name.startswith(("http://", "https://")):
            return name
        prefix, sep, local = name.partition(":")
        return (
            self.namespaces[prefix] + local
            if sep and prefix in self.namespaces
            else None
        )


@dataclass
class SchemaSelection:
    """Parsed result of one selector call."""

    needed: set[str] = field(default_factory=set)
    uncertain: set[str] = field(default_factory=set)
    error: str | None = None


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return val if val >= minimum else default


def _env_float(name: str, default: float, minimum: float = 0.1) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return val if math.isfinite(val) and val >= minimum else default


def _is_anthropic_url(api_url: str) -> bool:
    return "/v1/messages" in api_url or "anthropic.com" in api_url


def _local(name: str) -> str:
    for sep in ("#", "/", ":"):
        if sep in name:
            name = name.rsplit(sep, 1)[1]
    return name


def _is_meta(name: str | None) -> bool:
    return name is not None and name in _META_CLASSES


def _is_literal(name: str | None) -> bool:
    return name is not None and (
        name.startswith(_LITERAL_PREFIXES) or name in _LITERAL_TYPES
    )


def _parse_count(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and (clean := value.replace(",", "")).isdigit():
        return int(clean)
    return None


def _table_rows(table: Any) -> list[dict[str, Any]]:
    if not isinstance(table, dict):
        return []
    cols = table.get("columns") or []
    return [dict(zip(cols, row, strict=False)) for row in table.get("data") or []]


def _parse_pairs(
    row: dict[str, Any], resolve_cls: Any
) -> tuple[list[Pair], int, int | None]:
    """Parse primary pair + ``other_pairs`` column into ``(pairs, more, total)``."""
    source, target = (
        str(row.get("source_class") or ""),
        str(row.get("target_class") or ""),
    )
    total = _parse_count(row.get("triples"))
    pairs = [Pair(source, target, total, resolve_cls(source), resolve_cls(target))]
    more = 0
    for part in (p.strip() for p in str(row.get("other_pairs") or "").split(";")):
        if not part:
            continue
        if m := _MORE_RE.match(part):
            more += int(m.group(1).replace(",", ""))
        elif m := _PAIR_RE.match(part):
            s, t = m.group("source"), m.group("target")
            pairs.append(
                Pair(
                    s, t, _parse_count(m.group("count")), resolve_cls(s), resolve_cls(t)
                )
            )
    if len(pairs) > 1 or more:
        others = [p.count for p in pairs[1:]]
        if not more and total is not None and all(c is not None for c in others):
            rem = total - sum(c for c in others if c is not None)
            if rem >= 0:
                pairs[0].count = rem
        elif more:
            pairs[0].count = None
    return pairs, more, total


def _extract_edge_props(schema: dict[str, Any]) -> dict[str, list[str]]:
    """Map relation URI -> formatted edge-property labels from ``schema``."""
    raw_edges = schema.get("edge_properties")
    if not isinstance(raw_edges, dict):
        return {}
    raw_defs = schema.get("edge_property_defs")
    defs: dict[str, Any] = raw_defs if isinstance(raw_defs, dict) else {}
    out: dict[str, list[str]] = {}
    for entry in raw_edges.values():
        if not isinstance(entry, dict) or not isinstance(entry.get("uri"), str):
            continue
        bucket = out.setdefault(entry["uri"], [])
        for prop in entry.get("properties") or []:
            if isinstance(prop, str):
                prop_uri = prop
                info = defs.get(prop_uri)
                pdesc = (
                    str(info.get("description") or info.get("label") or "")
                    if isinstance(info, dict)
                    else ""
                )
            elif isinstance(prop, dict) and isinstance(prop.get("uri"), str):
                prop_uri = prop["uri"]
                pdesc = str(prop.get("description") or prop.get("label") or "")
            else:
                continue
            pdesc = " ".join(pdesc.split())
            if len(pdesc) > 80:
                pdesc = pdesc[:79].rstrip() + "…"
            name = _local(prop_uri)
            label = name
            if pdesc and pdesc.lower() != name.lower():
                label = f"{name} ({pdesc})"
            if label not in bucket:
                bucket.append(label)
    return out


def build_catalog(reply: dict[str, Any]) -> SchemaCatalog | None:
    """Build a :class:`SchemaCatalog` from a compacted ``get_schema`` reply."""
    schema = reply.get("schema")
    if not isinstance(schema, dict):
        return None

    class_rows = [r for r in _table_rows(schema.get("classes")) if r.get("uri")]
    class_set = {str(r["uri"]) for r in class_rows}
    by_local: dict[str, list[str]] = {}
    for uri in class_set:
        by_local.setdefault(_local(uri), []).append(uri)

    def resolve_cls(name: str) -> str | None:
        if name in class_set:
            return name
        hits = by_local.get(name) or by_local.get(_local(name)) or []
        return hits[0] if len(hits) == 1 else None

    by_kind: dict[str, list[SchemaItem]] = {
        "class": [],
        "relation": [],
        "attribute": [],
    }
    for r in class_rows:
        cls_uri = str(r["uri"])
        if not _is_meta(cls_uri):
            by_kind["class"].append(
                SchemaItem(
                    "",
                    "class",
                    cls_uri,
                    str(r.get("description") or r.get("label") or ""),
                    _parse_count(r.get("instances")),
                )
            )

    edge_props_by_uri = _extract_edge_props(schema)
    attrs_by_uri: dict[str, SchemaItem] = {}

    for row in _table_rows(schema.get("predicates")):
        pred_uri = row.get("uri")
        if not isinstance(pred_uri, str) or not pred_uri:
            continue
        pairs, more, total = _parse_pairs(row, resolve_cls)
        if not more and all(_is_meta(p.source_uri or p.source) for p in pairs):
            continue
        kind = "attribute" if _is_literal(pairs[0].target) else "relation"
        item = SchemaItem(
            "",
            kind,
            pred_uri,
            str(row.get("description") or row.get("label") or ""),
            total,
            pairs,
            more,
            list(edge_props_by_uri.get(pred_uri, ())) if kind == "relation" else [],
        )
        by_kind[kind].append(item)
        if kind == "attribute":
            attrs_by_uri.setdefault(pred_uri, item)

    for row in _table_rows(schema.get("node_properties")):
        node_uri, cls = row.get("uri"), str(row.get("class") or "")
        if not isinstance(node_uri, str) or not node_uri or _is_meta(cls):
            continue
        pair = Pair(cls, str(row.get("type") or "literal"), None, resolve_cls(cls))
        desc = str(row.get("description") or row.get("label") or "")
        existing = attrs_by_uri.get(node_uri)
        if existing is not None:
            seen_keys = {
                (p.source_uri or p.source, p.target_uri or p.target)
                for p in existing.pairs
            }
            if (pair.source_uri or pair.source, pair.target) not in seen_keys:
                existing.pairs.append(pair)
            if not existing.description and desc:
                existing.description = desc
        else:
            item = SchemaItem("", "attribute", node_uri, desc, pairs=[pair])
            by_kind["attribute"].append(item)
            attrs_by_uri[node_uri] = item

    items: list[SchemaItem] = []
    for kind, letter in (("class", "C"), ("relation", "R"), ("attribute", "A")):
        for idx, item in enumerate(sorted(by_kind[kind], key=lambda i: i.uri), start=1):
            item.id = f"{letter}{idx}"
            items.append(item)

    return SchemaCatalog(
        items=items, sparql_prefixes=str(reply.get("sparql_prefixes") or "")
    )


async def complete_pairs(catalog: SchemaCatalog, shortname: str) -> None:
    """Recover full class pairs for predicates whose VoID summary ended in ``+N more``."""
    targets = [
        (item, iri)
        for item in catalog.items
        if item.kind != "class"
        and item.more_pairs
        and (iri := catalog.expand(item.uri))
    ]
    if not targets:
        return
    class_by_iri = {
        iri: item.uri
        for item in catalog.of_kind("class")
        if (iri := catalog.expand(item.uri))
    }
    ng = named_graph(shortname)
    normalize_schema = "https://schema.org/" not in catalog.namespaces.values()
    sem = asyncio.Semaphore(5)

    async def _fetch(item: SchemaItem, iri: str) -> None:
        key = (shortname, iri)
        if key not in _PAIR_CACHE:
            is_attr = item.kind == "attribute"
            oc_var = "" if is_attr else " ?oc"
            oc_pat = "" if is_attr else " ?o a ?oc ."
            query = (
                f"SELECT ?sc{oc_var} (COUNT(*) AS ?n) WHERE {{ GRAPH <{ng}> "
                f"{{ ?s <{iri}> ?o . ?s a ?sc .{oc_pat} }} }} "
                f"GROUP BY ?sc{oc_var} ORDER BY DESC(?n) LIMIT 100"
            )
            async with sem:
                if key not in _PAIR_CACHE:
                    try:
                        res = await run_sparql(
                            query,
                            fmt="json",
                            timeout=SCAN_TIMEOUT,
                            normalize_schema=normalize_schema,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Pair completion failed for %s (%s): %s",
                            shortname,
                            iri,
                            exc,
                        )
                        return
                    parsed = [
                        (
                            str(r["sc"]),
                            None if is_attr else str(r["oc"]),
                            _parse_count(r.get("n")),
                        )
                        for r in res.get("rows", [])
                        if r.get("sc") and (is_attr or r.get("oc"))
                    ]
                    if parsed:
                        if len(_PAIR_CACHE) >= _MAX_PAIR_CACHE:
                            _PAIR_CACHE.pop(next(iter(_PAIR_CACHE)))
                        _PAIR_CACHE[key] = parsed
        found = _PAIR_CACHE.get(key)
        if not found:
            return
        val_type = item.pairs[0].target if item.pairs else "literal"
        recovered = [
            Pair(
                class_by_iri.get(s, _local(s)),
                val_type if t is None else class_by_iri.get(t, _local(t)),
                n,
                class_by_iri.get(s),
                None if t is None else class_by_iri.get(t),
            )
            for s, t, n in found
            if not (_is_meta(s) or _is_meta(t))
        ]
        if not recovered:
            return
        seen = {(p.source_uri or p.source, p.target_uri or p.target) for p in recovered}
        for orig in item.pairs:
            if (
                _is_meta(orig.source)
                or _is_meta(orig.source_uri)
                or _is_meta(orig.target)
                or _is_meta(orig.target_uri)
                or not (orig.source or orig.target)
            ):
                continue
            orig_key = (orig.source_uri or orig.source, orig.target_uri or orig.target)
            if orig_key not in seen:
                recovered.append(orig)
                seen.add(orig_key)
        item.pairs = recovered
        item.more_pairs = 0

    await asyncio.gather(*(_fetch(item, iri) for item, iri in targets))


def catalog_text(catalog: SchemaCatalog, description_chars: int = 200) -> str:
    """Render ``catalog`` as a compact one-line-per-item prompt block."""

    def _desc(item: SchemaItem) -> str:
        text = " ".join(item.description.split())
        if not text or description_chars <= 0:
            return ""
        if len(text) > description_chars:
            text = text[: description_chars - 1].rstrip() + "…"
        return f" — {text}"

    def _cnt(n: int | None) -> str:
        return "" if n is None else f" ({n:,})"

    lines = ["CLASSES (id class (instances))"] + [
        f"{i.id} {i.uri}{_cnt(i.count)}{_desc(i)}" for i in catalog.of_kind("class")
    ]
    lines += ["", "RELATIONS (id property: subject class → object class (triples))"]
    for i in catalog.of_kind("relation"):
        pairs = "; ".join(
            f"{_local(p.source)} → {_local(p.target)}{_cnt(p.count)}" for p in i.pairs
        )
        more = f"; +{i.more_pairs} more" if i.more_pairs else ""
        eprops = f" [edge props: {', '.join(i.edge_props)}]" if i.edge_props else ""
        lines.append(f"{i.id} {i.uri}: {pairs}{more}{eprops}{_desc(i)}")

    lines += ["", "ATTRIBUTES (id property: subject classes → value type)"]
    for i in catalog.of_kind("attribute"):
        subjs = ", ".join(f"{_local(p.source)}{_cnt(p.count)}" for p in i.pairs)
        more = f"; +{i.more_pairs} more" if i.more_pairs else ""
        val = _local(i.pairs[0].target) if i.pairs else "literal"
        lines.append(f"{i.id} {i.uri}: {subjs}{more} → {val}{_desc(i)}")
    return "\n".join(lines)


def _system_prompt(catalog: SchemaCatalog) -> str:
    return f"{SELECTION_INSTRUCTIONS}\n\n<schema>\n{catalog_text(catalog)}\n</schema>"


def _parse_selection(
    catalog: SchemaCatalog, payload: dict[str, Any]
) -> SchemaSelection:
    """Resolve model-returned IDs/URIs/local names against ``catalog``."""
    by_iri = {iri: i.id for i in catalog.items if (iri := catalog.expand(i.uri))}
    by_local: dict[str, list[str]] = {}
    for item in catalog.items:
        by_local.setdefault(_local(item.uri), []).append(item.id)

    def _resolve(raw: Any) -> str | None:
        val = str(raw).strip().strip("<>")
        if val in catalog.by_id:
            return val
        if val in catalog.by_uri:
            return catalog.by_uri[val].id
        if val in by_iri:
            return by_iri[val]
        hits = by_local.get(_local(val), [])
        return hits[0] if len(hits) == 1 else None

    def _ids(key: str) -> set[str]:
        vals = payload.get(key)
        return (
            {r for v in vals if (r := _resolve(v)) is not None}
            if isinstance(vals, list)
            else set()
        )

    needed = _ids("needed")
    return SchemaSelection(needed=needed, uncertain=_ids("uncertain") - needed)


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = m.group(1).strip() if (m := _JSON_FENCE.search(text)) else text.strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        raw = raw[start : end + 1]
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("selector reply was not a JSON object")
    return parsed


async def _call_http_selector(
    catalog: SchemaCatalog,
    question: str,
    api_url: str,
    api_key: str,
    model: str,
    timeout: float,
) -> SchemaSelection:
    """Call an OpenAI-compatible or Anthropic HTTP endpoint via ``httpx``."""
    sys_text = _system_prompt(catalog)
    trimmed_q = question.strip()[:_MAX_QUESTION_CHARS]
    user_msg = f"<question>\n{trimmed_q}\n</question>"
    is_anthropic = _is_anthropic_url(api_url)
    if is_anthropic:
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": 2048,
            "temperature": 0,
            "system": [
                {
                    "type": "text",
                    "text": sys_text,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": user_msg}],
            "tools": [
                {
                    "name": _TOOL_NAME,
                    "description": _TOOL_DESC,
                    "input_schema": _TOOL_PARAMS,
                }
            ],
            "tool_choice": {"type": "tool", "name": _TOOL_NAME},
        }
    else:
        headers = {"content-type": "application/json"}
        if api_key:
            headers["authorization"] = f"Bearer {api_key}"
        body = {
            "model": model,
            "max_tokens": 2048,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": sys_text},
                {"role": "user", "content": user_msg},
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": _TOOL_NAME,
                        "description": _TOOL_DESC,
                        "parameters": _TOOL_PARAMS,
                    },
                }
            ],
            "tool_choice": {"type": "function", "function": {"name": _TOOL_NAME}},
        }

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(api_url, headers=headers, json=body)
            resp.raise_for_status()
            data = resp.json()
    except httpx.TimeoutException as exc:
        logger.warning("Schema selector request timed out: %s", exc)
        return SchemaSelection(error="timeout")
    except httpx.HTTPStatusError as exc:
        logger.warning("Schema selector HTTP %s: %s", exc.response.status_code, exc)
        return SchemaSelection(error=f"http_{exc.response.status_code}")
    except httpx.RequestError as exc:
        logger.warning("Schema selector request failed: %s", exc)
        return SchemaSelection(error="request_error")
    except Exception as exc:
        logger.warning("Schema selector response decode error: %s", exc)
        return SchemaSelection(error="parse_error")

    try:
        if not isinstance(data, dict):
            return SchemaSelection(error="invalid_payload")
        payload: Any
        if is_anthropic:
            blocks = data.get("content")
            block_list = blocks if isinstance(blocks, list) else []
            tool_block = next(
                (
                    b
                    for b in block_list
                    if isinstance(b, dict) and b.get("type") == "tool_use"
                ),
                None,
            )
            if tool_block is not None:
                payload = tool_block.get("input")
            else:
                text_block = next(
                    (
                        b["text"]
                        for b in block_list
                        if isinstance(b, dict)
                        and b.get("type") == "text"
                        and isinstance(b.get("text"), str)
                    ),
                    None,
                )
                if not isinstance(text_block, str):
                    logger.warning(
                        "Anthropic selector reply had no tool_use or text block"
                    )
                    return SchemaSelection(error="invalid_payload")
                payload = _extract_json_object(text_block)
        else:
            msg = data["choices"][0]["message"]
            tcs = msg.get("tool_calls") or []
            if tcs:
                raw_args = tcs[0]["function"]["arguments"]
                payload = (
                    raw_args if isinstance(raw_args, dict) else json.loads(raw_args)
                )
            else:
                payload = _extract_json_object(str(msg.get("content") or ""))
        if not isinstance(payload, dict):
            logger.warning("Schema selector returned non-object payload")
            return SchemaSelection(error="invalid_payload")
        return _parse_selection(catalog, payload)
    except Exception as exc:
        logger.warning("Unparseable schema selector response: %s", exc)
        return SchemaSelection(error="parse_error")


def apply_closure(catalog: SchemaCatalog, selection: SchemaSelection) -> set[str]:
    """Expand ``needed | uncertain`` with four structural closure rules.

    1. Single-pair property pulls in its endpoint class(es).
    2. Relation bridging two distinct ``needed`` classes stays shown.
    3. Shown classes pull in their name/label attributes.
    4. Class-specific attributes (sole subject class in shown, or <=2 touching
       a ``needed`` class) stay shown.
    """
    needed = {i for i in selection.needed if i in catalog.by_id}
    uncertain = {i for i in selection.uncertain if i in catalog.by_id}
    shown = needed | uncertain
    for item_id in list(shown):
        item = catalog.by_id[item_id]
        if item.kind != "class" and len(item.pairs) == 1 and not item.more_pairs:
            shown.update(
                catalog.class_by_uri[u].id
                for u in item.classes()
                if u in catalog.class_by_uri
            )

    needed_classes = {
        catalog.by_id[i].uri for i in needed if catalog.by_id[i].kind == "class"
    }
    if len(needed_classes) >= 2:
        for item in catalog.of_kind("relation"):
            if any(
                p.source_uri in needed_classes
                and p.target_uri in needed_classes
                and p.source_uri != p.target_uri
                for p in item.pairs
            ):
                shown.add(item.id)

    shown_classes = {
        catalog.by_id[i].uri for i in shown if catalog.by_id[i].kind == "class"
    }
    for item in catalog.of_kind("attribute"):
        cs = item.classes()
        is_name = (
            bool(shown_classes)
            and _local(item.uri).lower() in _NAME_ATTRIBUTES
            and bool(item.more_pairs or cs & shown_classes)
        )
        is_scoped = not item.more_pairs and bool(
            (len(cs) == 1 and cs <= shown_classes)
            or (1 <= len(cs) <= 2 and (cs & needed_classes))
        )
        if is_name or is_scoped:
            shown.add(item.id)
    return shown


def filter_reply_to_selection(
    compacted: dict[str, Any],
    catalog: SchemaCatalog,
    shown_ids: set[str],
    shortname: str,
) -> dict[str, Any]:
    """Return a filtered copy of ``compacted`` keeping only ``shown_ids``."""
    out = copy.deepcopy(compacted)
    schema = out["schema"]
    valid_ids = {i for i in shown_ids if i in catalog.by_id}
    shown_classes = {
        catalog.by_id[i].uri for i in valid_ids if catalog.by_id[i].kind == "class"
    }
    shown_props = {
        catalog.by_id[i].uri for i in valid_ids if catalog.by_id[i].kind != "class"
    }

    def _filter_table(name: str, keep_uris: set[str]) -> tuple[int, int]:
        table = schema.get(name)
        if not isinstance(table, dict) or "uri" not in (table.get("columns") or []):
            return 0, 0
        uri_idx = table["columns"].index("uri")
        rows = table.get("data") or []
        kept = [r for r in rows if r[uri_idx] in keep_uris]
        table["data"], table["count"] = kept, len(kept)
        return len(kept), len(rows)

    kept_c, total_c = _filter_table("classes", shown_classes)
    kept_p, total_p = _filter_table("predicates", shown_props)

    node_table = schema.get("node_properties")
    if isinstance(node_table, dict) and "uri" in (node_table.get("columns") or []):
        cols = node_table["columns"]
        uri_idx = cols.index("uri")
        cls_idx = cols.index("class") if "class" in cols else None
        rows = node_table.get("data") or []
        kept = [
            r
            for r in rows
            if r[uri_idx] in shown_props
            and (cls_idx is None or not r[cls_idx] or r[cls_idx] in shown_classes)
        ]
        node_table["data"], node_table["count"] = kept, len(kept)

    edges = schema.get("edge_properties")
    if isinstance(edges, dict):
        kept_edges = {
            k: v
            for k, v in edges.items()
            if isinstance(v, dict) and v.get("uri") in shown_props
        }
        schema["edge_properties"] = kept_edges
        if isinstance(defs := schema.get("edge_property_defs"), dict):
            used = {
                p
                for e in kept_edges.values()
                for p in e.get("properties", [])
                if isinstance(p, str)
            }
            schema["edge_property_defs"] = {k: v for k, v in defs.items() if k in used}

    out["schema_view"] = {
        "mode": "question_pruned",
        "classes_shown": f"{kept_c}/{total_c}",
        "predicates_shown": f"{kept_p}/{total_p}",
        "hint": (
            f"Call get_schema({shortname!r}, match='<term>') for hidden items, "
            f"or get_schema({shortname!r}) without question for the full overview."
        ),
    }
    return out


def _with_status(reply: dict[str, Any], status: str) -> dict[str, Any]:
    view = dict(reply.get("schema_view") or {})
    view["pruning"] = status
    return {**reply, "schema_view": view}


async def maybe_prune_schema(
    compacted: dict[str, Any],
    *,
    shortname: str,
    question: str,
) -> dict[str, Any]:
    """Prune ``compacted`` for ``question`` when large enough and configured."""
    if "schema" not in compacted:
        return compacted

    api_url = os.environ.get("MCP_OKN_PRUNER_API_URL", "").strip()
    api_key = os.environ.get("MCP_OKN_PRUNER_API_KEY", "").strip()
    model = os.environ.get("MCP_OKN_PRUNER_MODEL", "").strip()
    if not (api_url and model) or (_is_anthropic_url(api_url) and not api_key):
        return compacted

    min_chars = _env_int("MCP_OKN_PRUNER_MIN_CHARS", 15_000, minimum=0)
    if reply_size(compacted) < min_chars:
        return compacted

    timeout = _env_float("MCP_OKN_PRUNER_TIMEOUT", 20.0, minimum=0.1)

    catalog = build_catalog(compacted)
    if catalog is None or not catalog.items:
        return compacted
    await complete_pairs(catalog, shortname)

    selection = await _call_http_selector(
        catalog, question, api_url, api_key, model, timeout
    )
    if selection.error:
        return _with_status(compacted, f"fallback ({selection.error})")
    shown_ids = apply_closure(catalog, selection)
    if not shown_ids:
        return _with_status(compacted, "fallback (empty selection)")
    return filter_reply_to_selection(compacted, catalog, shown_ids, shortname)
