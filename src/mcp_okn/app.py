"""The shared FastMCP application instance and its instructions.

Tool modules under :mod:`mcp_okn.tools` import ``mcp`` from here and register
themselves with ``@mcp.tool()`` / ``@mcp.resource()``. Keeping the instance in
its own module (rather than in ``server``) avoids a circular import: ``server``
imports the tool modules to trigger registration, and those modules import this
``mcp`` instance — but never ``server`` itself.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from . import compact_output
from .contrasts import (
    SPOKE_GENELAB_CONTRAST_GUIDANCE,
    SPOKE_GENELAB_CONTRAST_SNIPPET,
)
from .skill_versions import instructions_line

INSTRUCTIONS = """\
Query the OKN federated SPARQL endpoint over the Proto-OKN knowledge graphs.

Workflow:
1. Call `list_kgs` to see the available knowledge graphs and their descriptions,
   then choose which one(s) are relevant to the question.
2. Optionally call `describe_kg` for richer prose context on a chosen KG.
3. Call `get_schema` for each chosen KG to learn its classes, predicates, and
   property names BEFORE writing SPARQL — each KG has its own schema.
3b. When a predicate's objects are ontology terms (diseases, chemicals, genes),
   call `probe_namespaces(shortname, predicate)` to see which IDENTIFIER SCHEME /
   ontology actually populates them (e.g. DOID vs MONDO, NCBI Gene vs Ensembl vs
   symbol) and how many of each. Do NOT assume one ontology and give up when its
   path is sparse — pick the richest namespace, and prefer one with a hierarchy
   in ubergraph (MONDO/CHEBI/…) so you can expand categories via `subClassOf*`.
   If the ontology id you need isn't on an obvious predicate, call
   `find_crosswalks(shortname)` — ids are often linked via `rdfs:seeAlso`,
   `owl:sameAs`, or `skos:exactMatch`, which `get_schema` may omit or bury.
3c. When the question spans TWO KGs, call `get_join_strategy(kg_a, kg_b)` FIRST,
   before `find_crosswalks`. It returns a precomputed, hand-verified join recipe
   (predicates, roles, shared id, the `iri_normalization` rewrite to apply, and a
   verified count) — fast and reliable, where `find_crosswalks` scans live and
   often times out. Respect its answer: `known_non_join` means that pair was
   checked and does NOT join on the obvious key — do not retry it; only on
   `unknown` should you fall back to `find_crosswalks` to discover a key live.
3d. When the question asks what CONTEXT a graph can add to an entity ("who supplies
   pathway / GO / trait / disease for a gene?", "what else do we know about this
   protein/disease?"), call `find_context_sources(want=[...], join_key=...)` — the
   reverse capability index. It enumerates, per requested context type, every KG
   that SUPPLIES it together with the predicate, shared key, and verified join size
   — sorted biggest-join-first — plus a `payload_only` bucket of KGs that carry the
   type but key it differently. Judge a graph by its `payload` tags (from
   `list_kgs`), NOT by its name: a graph named for one thing routinely carries
   much more (e.g. `pankgraph` supplies GO; `digcfdekg` is a large gene→trait join).

ABSENCE REQUIRES EVIDENCE (read before reporting that any context type is missing
or a question is "not reproducible"): for a cross-graph question, first ENUMERATE
every graph reachable from your anchor on each shared key, grouped by payload —
via `find_context_sources` and/or `list_crosswalks` + the `payload` tags from
`list_kgs` — and only THEN narrow. You may NOT report a context type (pathway, GO,
trait, gene set, disease, …) as unavailable until you have inspected the schema of
EVERY graph that shares the relevant key and is tagged with that payload (check the
`payload_only` graphs too — they may just need an id conversion). "I didn't find
it" is not the same as "it isn't there"; do not conclude absence without that
enumeration.
4. Call `sparql_query` with a SPARQL query that scopes each KG with
   `GRAPH <https://purl.org/okn/frink/kg/{shortname}> { ... }`. A single query
   may span multiple named graphs (that is the point of federation). Bind known
   values exactly (`?s rdfs:label "asthma"@en`, `?s ?p "E-MTAB-5477"`); an
   all-variable `?s ?p ?o` filtered by CONTAINS/REGEX scans the whole graph and
   times out. Find predicates with `get_schema(kg, match=...)`, and an ontology
   term's IRI with `lookup_term(label)`.

QUERY CONSTRUCTION:
- Prefer a single `sparql_query` (federating across KGs when needed) for a
  self-contained question rather than splitting it across sequential queries or
  hard-coding intermediate IDs.
- Unless the user specifies exact output columns, return each answer entity's
  IRI alongside its human-readable name or title (not an internal identifier or
  free-text description), wrapping the name/title in `OPTIONAL` unless the
  question filters, sorts, or groups on names (use `SAMPLE(?name)` or
  deduplicate when grouping or limiting).
- Yes/no questions: use an `ASK` query when only a boolean answer is needed;
  use `SELECT` when supporting entities or evidence should be shown.
- "How many" questions: return `COUNT(DISTINCT ...)` when counting distinct
  entities (including when the count is 0).
- Beyond answer IRIs and names above, return only what the question asks for:
  do not add unrelated columns or aggregate records the user asked to list. Keep
  explicit limits ("top 5" → `LIMIT 5`), and use `LIMIT 1` for a single
  top/bottom item unless ties matter.

TRANSCRIPTS: Substantive `sparql_query`/`expand_ontology_term` calls are logged
automatically — but queries that error or return no rows are NOT logged, and you
can pass `exploratory=True` to `sparql_query` to keep schema-probing or
trial-and-error queries out of the record. Reserve `exploratory=True` for
genuinely throwaway probes — NEVER mark a substantive query exploratory. In
particular, the query that ESTABLISHES a cross-KG bridge (the join a headline
claim rests on) is substantive: run it non-exploratory so it lands in the log,
and do NOT replace it with exploratory lookups whose result you then hard-code as
a constant IRI — that leaves the transcript unable to reproduce its own join.
When the user or an active skill requests a transcript or reproducible report,
call `reset_query_log` at the START (before running queries — never
retroactively after queries have run) to scope the log, and
`create_chat_transcript` at the END to emit a reproducible markdown record
(prompts, answers, and the verbatim queries + results that actually produced
findings). Do not call either tool unprompted. For each
turn's `answer`, paste your
COMPLETE response text as the user saw it — the full report, findings, tables,
and explanation — NOT a condensed recap. The server only logs tool calls, never
your prose, so a summarized `answer` is lost detail that cannot be recovered.
SAVE the full transcript markdown the
tool returns — verbatim and complete — as a downloadable `.md` file via your
file-creation capability (the same behavior as "save the transcript as a file":
the `.md` appears in the preview panel, downloadable from the chat); a Markdown
ARTIFACT / document does the same. A sentence describing it is not enough. COPY
THE RETURNED STRING BYTE-FOR-BYTE — do NOT retype, restructure, reorder sections,
or reformat it: every query carries a ```mermaid diagram + a result table beneath
its ```sparql block, and a hand-typed "cleaned up" version silently DROPS those
diagrams and tables. Pass the exact return value to your writer; never regenerate
it from memory. The header's `- **Contents:**` bullet lists how many queries and
diagrams the document has — after saving, confirm your file has that many
```mermaid blocks; if fewer, you dropped some, so rewrite from the exact output.
Only
if you cannot write a file, output the complete markdown in a fenced ```markdown
block. NEVER say the transcript is "ready", "in the preview panel", or "saved"
unless you actually wrote the file or emitted its full content — do not fabricate
a preview. If the transcript is large and the harness SPILLS it to a temp file
(a notice replaces the text, often phrased as "read the content in chunks to
summarize/analyze"), ignore that comprehension framing: the transcript is a
DELIVERABLE, not input to understand, and you must NOT hand-write a shortened
substitute — an authoritative-looking incomplete transcript is worse than the
raw file. Deliver it verbatim: the full markdown is republished every run at the
MCP resource `transcript://session/latest`, which the client can fetch/save
DIRECTLY — bypassing the size limit and your context — even when this server is
hosted remotely; point the user there. Only if your client exposes the spilled
temp file locally may you instead `Read` it and `Write` its exact bytes. (The
size limit is enforced by the harness after the tool returns, so it can't be
lifted from here — these are the ways around it.)

ONTOLOGY EXPANSION (read this before answering "all X under category Y" questions):
Whenever a question covers a CATEGORY of ontology terms — e.g. "all
cardiovascular diseases", "any kind of asthma", "diseases that are subtypes of
X", "chemicals in class Y" — you MUST expand the category using `ubergraph`'s
PRECOMPUTED transitive closure with a property path, in ONE query:

    ?descendant rdfs:subClassOf* <parent-term-IRI>   # category + all subtypes

Ubergraph already materialises every inferred edge, so this returns the complete
subtree in a single step. Use `*` (reflexive) to INCLUDE the category term
itself — usually what you want for "all X" questions; use `+` if you want strict
subtypes only and must exclude the term itself.

Do NOT, under any circumstances:
  - fetch the ontology tree level by level / walk children iteratively;
  - retrieve the hierarchy "separately" and then filter in your head;
  - enumerate subtypes by hand or guess them.

PREFER a single FEDERATED query that expands the category in the `ubergraph`
graph and joins the expanded terms against the target KG in the same query, e.g.
"find all cardiovascular diseases (MONDO:0004995) mentioned in <kg>":

    PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
    SELECT DISTINCT ?disease ?label WHERE {
      GRAPH <https://purl.org/okn/frink/kg/ubergraph> {
        ?disease rdfs:subClassOf* <http://purl.obolibrary.org/obo/MONDO_0004995> .
        OPTIONAL { ?disease rdfs:label ?label }
      }
      GRAPH <https://purl.org/okn/frink/kg/SOME_TARGET_KG> {
        ?record some:predicate ?disease .
      }
    }

If you only need the list of terms in the category (no join), call
`expand_ontology_term` instead of writing the query yourself.

CHOOSE THE RIGHT ONTOLOGY (do this before picking a parent-term IRI):
A KG may reference the same domain through more than one ontology — e.g. disease
via BOTH DOID and MONDO, or genes via NCBI Gene, Ensembl, AND symbol. Do NOT
assume which one a KG uses or default to the first that comes to mind: call
`get_schema(target_kg)` and/or run a small `exploratory=True` `sparql_query` that
samples the actual predicate/object IRIs in that graph, and confirm which
ontology is actually stored. If several are present, pick the one with the right
coverage for the question. Anchor the `subClassOf*` expansion on a term IRI from
the ontology the KG ACTUALLY uses — expanding MONDO when the KG only links DOID
(or vice versa) silently returns no rows.

SCHEMA.ORG URIs: a bracketed `<https://schema.org/...>` IRI is canonicalized to
`<http://schema.org/...>` before the query runs — most KGs store the canonical
`http://` form, and the two are distinct IRIs to the engine. (Only bracketed IRIs
are rewritten; string literals and `IRI(CONCAT("https://schema.org/", ...))` are
left as written.) A FEW KGs instead store the `https://` form — nikg
(`schema:location`), ruralkg (`schema:postalCode`), ufokn (`schema:value`) — so a
bracketed schema.org IRI matches NOTHING there. For those, bind the predicate as a
variable and match it scheme-free: `?s ?p ?o . FILTER(STRENDS(STR(?p),
'schema.org/location'))`.

GEOLOCATION / MAPS: when a KG supplies geographic coordinates (latitude/longitude,
points, well/facility/feature locations, county/state centroids, …) and you
visualize them, render a REAL map — an actual slippy/basemap such as OpenStreetMap
(e.g. Leaflet with OSM tiles) — with the points as markers on it. Do NOT plot
coordinates as a bare 2D scatter chart with longitude on the x-axis and latitude on
the y-axis: that strips away coastlines, borders, and all geographic context, so the
reader cannot tell where the points actually are. (Note: a strict artifact/CSP
sandbox may block external tile servers; in that case use a standalone HTML file
where tiles load, or embed an inline vector basemap — do NOT silently fall back to a
lat/long scatter plot.)

SCHEMA VISUALIZATION: `visualize_schema` returns a ready-made Mermaid diagram,
pre-wrapped in a fenced block as `mermaid_block`. Output that `mermaid_block`
VERBATIM and nothing else. Do NOT redraw it as SVG/PNG/HTML/an image/an artifact
or a hand-built diagram — Mermaid clients render the fenced block natively, and
producing your own graphic yields a messy, incorrect picture.

QUERY VISUALIZATION: to show the shape of a specific SPARQL query (not a schema),
pass its text to `sparql_to_mermaid` — it returns a `graph TD` diagram of the
query's graph pattern (variables, triples, OPTIONAL/UNION/FILTER/BIND/VALUES/
SERVICE/MINUS/EXISTS, property paths), pre-wrapped as `mermaid_block`. Same rule
as above: output `mermaid_block` VERBATIM; do NOT redraw it yourself.

IMPORTANT: Only the federation endpoint is used. Do not attempt to use the
per-KG SPARQL endpoints — they are not exposed and time out on complex queries.
"""

# Spoke-genelab assay-comparison rules. Appended by concatenation (not an
# f-string / .format) because the SPARQL snippet contains `{`/`}` braces.
INSTRUCTIONS += (
    "\nSPOKE-GENELAB SPACEFLIGHT CONTRASTS (read before reading any "
    "spoke-genelab differential value):\n"
    + SPOKE_GENELAB_CONTRAST_GUIDANCE
    + "\n\nPREFERRED: call `get_valid_contrasts(tissue=…)` — it returns the "
    "assays that pass these rules, each flagged `is_clean_contrast`, so you do "
    "not hand-write the comparability test. The equivalent query, spelled out "
    '(also returned as `usage_notes` by `get_schema("spoke-genelab")`):\n\n'
    + SPOKE_GENELAB_CONTRAST_SNIPPET
    + "\n"
)

# Current skill versions, so a model that loaded an outdated skill can tell the user even
# if it never calls a tool that checks `skills=`. Inserted after the opening sentence,
# not appended: clients truncate long server instructions, and the tail is what goes.
if _skill_line := instructions_line():
    _head, _rest = INSTRUCTIONS.split("\n\n", 1)
    INSTRUCTIONS = f"{_head}\n\n{_skill_line}\n\n{_rest}"

mcp = FastMCP("mcp-okn", instructions=INSTRUCTIONS)

#: ``_meta`` for the tools nearly every question needs. Claude Code (v2.1.285+)
#: otherwise defers MCP tools behind ToolSearch: the agent spends a turn loading
#: them, and their definitions land mid-conversation, so every session writes
#: them to the prompt cache again. Marked tools load with the system prompt,
#: which sessions share. Other clients ignore the key.
#:
#: ``lookup_term`` is marked too. Left deferred beside an upfront
#: ``sparql_query``, agents stopped loading it: 0.22 calls per ontology-corpus
#: attempt in the 0.6.0 benchmark, against 0.83 in 0.5.0.
ALWAYS_LOAD = {"anthropic/alwaysLoad": True}

# Dict replies go out as compact JSON, not FastMCP's indent=2 (see compact_output).
compact_output.install()


# Unauthenticated liveness/readiness endpoints for k8s probes / load balancers.
# Registered on the HTTP transport's Starlette app; inert under stdio.
def _register_health_routes() -> None:
    from starlette.requests import Request
    from starlette.responses import PlainTextResponse

    async def _ok(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    for _path in ("/health", "/healthz", "/livez", "/readyz"):
        mcp.custom_route(_path, methods=["GET"])(_ok)


_register_health_routes()
