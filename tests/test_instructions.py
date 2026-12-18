"""Tests for server-level MCP INSTRUCTIONS prompt guidance."""

from mcp_okn.app import INSTRUCTIONS


def test_query_construction_rules_present() -> None:
    normalized = " ".join(INSTRUCTIONS.split())
    assert "QUERY CONSTRUCTION:" in normalized
    assert (
        "Prefer a single `sparql_query` (federating across KGs when needed)"
        in normalized
    )
    assert "Unless the user specifies exact output columns" in normalized
    assert "`OPTIONAL`" in normalized
    assert "`SAMPLE(?name)` or deduplicate when grouping or limiting" in normalized
    assert "use an `ASK` query when only a boolean answer is needed;" in normalized
    assert (
        "use `SELECT` when supporting entities or evidence should be shown"
        in normalized
    )
    assert "return `COUNT(DISTINCT ...)`" in normalized
    assert "use `LIMIT 1` for a single top/bottom item unless ties matter" in normalized


def test_transcripts_opt_in_and_delivery_guardrails_preserved() -> None:
    normalized = " ".join(INSTRUCTIONS.split())
    assert (
        "When the user or an active skill requests a transcript or reproducible report"
        in normalized
    )
    assert "call `reset_query_log` at the START" in normalized
    assert (
        "before running queries — never retroactively after queries have run"
        in normalized
    )
    assert "Do not call either tool unprompted." in normalized
    assert "COPY THE RETURNED STRING BYTE-FOR-BYTE" in normalized
    assert "transcript://session/latest" in normalized
