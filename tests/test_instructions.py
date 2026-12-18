"""Tests for server-level MCP INSTRUCTIONS prompt guidance."""

from mcp_okn.app import INSTRUCTIONS


def test_query_construction_rules_present() -> None:
    assert "QUERY CONSTRUCTION:" in INSTRUCTIONS
    assert "single federated `sparql_query`" in INSTRUCTIONS
    assert "Unless the user specifies exact output columns" in INSTRUCTIONS
    assert "`OPTIONAL`" in INSTRUCTIONS
    assert "use an `ASK` query" in INSTRUCTIONS
    assert "return `COUNT(...)`" in INSTRUCTIONS
    assert "use `LIMIT 1`" in INSTRUCTIONS


def test_transcripts_opt_in_and_delivery_guardrails_preserved() -> None:
    normalized = " ".join(INSTRUCTIONS.split())
    assert (
        "When the user (or an active skill) asks for a transcript or reproducible"
        in normalized
    )
    assert "do not call them unprompted on simple one-off questions" in normalized
    assert "COPY THE RETURNED STRING BYTE-FOR-BYTE" in normalized
    assert "transcript://session/latest" in normalized


def test_no_benchmark_only_overrides_in_instructions() -> None:
    lowered = INSTRUCTIONS.lower()
    assert "do not ask for clarification" not in lowered
    assert "submit it with answer()" not in lowered
