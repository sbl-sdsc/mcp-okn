"""FastMCP server exposing the OKN federated SPARQL endpoint.

All queries go to the single federation endpoint
(https://apps.okn.us/federation/sparql) and are scoped to named graphs
of the form https://purl.org/okn/frink/kg/{shortname}. The per-KG endpoints in
the registry are never used.

This module is the assembly point. The ``mcp`` application instance lives in
:mod:`mcp_okn.app`; the tools themselves are grouped by concern under
:mod:`mcp_okn.tools`. Importing those modules here triggers their ``@mcp.tool()``
registration, and their public symbols are re-exported below so existing
``from mcp_okn.server import ...`` imports (and the ``srv.<name>`` access tests
rely on) keep working.
"""

from __future__ import annotations

import inspect

from . import registry, schema, session
from .app import INSTRUCTIONS, mcp
from .sparql import SparqlError
from .taxon import TAXON_HUB_KGS, _taxon_source
from .tools._shared import _OBO_PREFIXES, _to_uri
from .tools.contrasts_tools import get_valid_contrasts
from .tools.discovery import describe_kg, get_kg_version, get_server_info, list_kgs
from .tools.entity_relations import explore_entity_relations
from .tools.instance_lookup import lookup_class_instances
from .tools.joins import (
    _complementary_note,
    find_context_sources,
    get_join_strategy,
    list_crosswalks,
    taxon_overlap,
)
from .tools.mermaid_tools import sparql_to_mermaid
from .tools.notebook_tools import create_jupyter_notebook, enable_local_writes
from .tools.probe import (
    _CROSSWALK_PREDICATES,
    _NODE_ID_IRI_PREFIXES,
    _crosswalk_query,
    _namespace_query,
    _ontology_id_query,
    _predicate_to_iri,
    _split_predicate_note,
    _undercount_note,
    find_crosswalks,
    probe_namespaces,
)
from .tools.query import expand_ontology_term, sparql_query
from .tools.s2_bridge import (
    point_to_s2,
    spatial_bridge,
    sudokn_spatial_join,
)
from .tools.schema_tools import get_schema, visualize_schema
from .tools.transcript import (
    _clean_description,
    _rows_to_table,
    create_chat_transcript,
    get_query_log,
    get_skipped_queries,
    latest_transcript_html_resource,
    latest_transcript_pdf_resource,
    latest_transcript_resource,
    reset_query_log,
)

# Re-exported public surface (and a few tested private helpers / shared modules).
# Listing them in __all__ keeps the re-exports from being flagged as unused.
__all__ = [
    "INSTRUCTIONS",
    "TAXON_HUB_KGS",
    "_CROSSWALK_PREDICATES",
    "_NODE_ID_IRI_PREFIXES",
    "_OBO_PREFIXES",
    "SparqlError",
    "_clean_description",
    "_complementary_note",
    "_crosswalk_query",
    "_namespace_query",
    "_ontology_id_query",
    "_predicate_to_iri",
    "_rows_to_table",
    "_split_predicate_note",
    "_taxon_source",
    "_to_uri",
    "_undercount_note",
    "create_chat_transcript",
    "create_jupyter_notebook",
    "describe_kg",
    "expand_ontology_term",
    "explore_entity_relations",
    "find_context_sources",
    "find_crosswalks",
    "get_join_strategy",
    "get_kg_version",
    "get_query_log",
    "get_schema",
    "get_server_info",
    "get_skipped_queries",
    "get_valid_contrasts",
    "latest_transcript_html_resource",
    "latest_transcript_pdf_resource",
    "latest_transcript_resource",
    "list_crosswalks",
    "list_kgs",
    "lookup_class_instances",
    "main",
    "mcp",
    "point_to_s2",
    "probe_namespaces",
    "registry",
    "reset_query_log",
    "schema",
    "session",
    "sparql_query",
    "sparql_to_mermaid",
    "spatial_bridge",
    "sudokn_spatial_join",
    "taxon_overlap",
    "visualize_schema",
]


def _dedent_tool_descriptions() -> None:
    """Strip docstring indentation from every tool description.

    FastMCP sends each tool's docstring as written, with four spaces on every
    line after the first. Clients load those descriptions into the model's
    context, where the indentation is paid for in tokens and says nothing.
    """
    manager = getattr(mcp, "_tool_manager", None)
    for tool in manager.list_tools() if manager is not None else []:
        if tool.description:
            tool.description = inspect.cleandoc(tool.description)


_dedent_tool_descriptions()


def main() -> None:
    """Console entry point: run the server over stdio."""
    # Over stdio the server runs on the user's machine, so create_jupyter_notebook
    # may write its folder to a caller-chosen output_dir. A hosted server may not.
    enable_local_writes()
    mcp.run()


if __name__ == "__main__":
    main()
