"""Unit tests for mcp_okn.tools.entity_relations."""

from __future__ import annotations

import pytest

import mcp_okn.server as srv
from mcp_okn import session
from mcp_okn.app import INSTRUCTIONS
from mcp_okn.budget import reply_size
from mcp_okn.sparql import SparqlError
from mcp_okn.tools import _explore_common
from mcp_okn.tools.entity_relations import _format_literal


def _patch(monkeypatch, prefixes, runner):
    async def fake_prefixes(_kg: str) -> dict[str, str]:
        return prefixes

    monkeypatch.setattr(_explore_common, "_kg_prefixes", fake_prefixes)
    monkeypatch.setattr(_explore_common, "run_sparql", runner)


async def test_explore_normal_entity_splits_and_filters(monkeypatch):
    async def fake_run(query: str, fmt: str = "json", **kw):
        if "COUNT(*) AS ?n" in query:
            return {"vars": ["n"], "rows": [{"n": 5}], "row_count": 1}
        if "VALUES ?uri" in query:
            rows = [{"uri": "http://ex.org/cm/CESM2", "label": "CESM2", "lang": "en"}]
            return {"vars": ["uri", "label", "lang"], "rows": rows, "row_count": 1}
        rows = [
            {
                "property": "http://www.w3.org/2000/01/rdf-schema#label",
                "neighbor": "Land",
                "direction": "outgoing",
                "isLiteral": True,
            },
            {
                "property": "http://ex.org/cm/description",
                "neighbor": "x" * 250,
                "direction": "outgoing",
                "isLiteral": True,
            },
            {
                "property": "http://ex.org/cm/hasRealm",
                "neighbor": "http://ex.org/cm/CESM2",
                "direction": "incoming",
                "isLiteral": False,
            },
            {
                "property": "http://ex.org/cm/hasRealm",
                "neighbor": "http://ex.org/cm/CESM2",
                "direction": "incoming",
                "isLiteral": False,
            },
        ]
        return {
            "vars": ["property", "neighbor", "direction", "isLiteral"],
            "rows": rows,
            "row_count": 4,
        }

    _patch(monkeypatch, {"cm": "http://ex.org/cm/", "r": "http://ex.org/r/"}, fake_run)

    res = await srv.explore_entity_relations("climatemodelskg", "r:Land")
    assert res["target"] == "r:Land" and res["hub_mode"] is False
    assert res["attributes"]["count"] == 2
    desc = next(r for r in res["attributes"]["data"] if r[0] == "cm:description")
    assert len(desc[2][0]) == 201 and desc[2][0].endswith("…")
    assert res["relations"]["data"] == [
        ["cm:hasRealm", "incoming", ["cm:CESM2"], ["CESM2"]]
    ]

    filtered = await srv.explore_entity_relations(
        "climatemodelskg", "r:Land", property_filter="hasrealm"
    )
    assert filtered["attributes"]["count"] == 0 and filtered["relations"]["count"] == 1


async def test_explore_hub_mode_summary_and_filtered(monkeypatch):
    queries: list[str] = []

    async def fake_run(query: str, fmt: str = "json", **kw):
        queries.append(query)
        if "COUNT(*) AS ?n" in query:
            return {"vars": ["n"], "rows": [{"n": 25_000}], "row_count": 1}
        if "GROUP BY ?property ?direction ?isLiteral" in query:
            rows = [
                {
                    "property": "https://w3id.org/biolink/vocab/associated_with",
                    "direction": "incoming",
                    "isLiteral": False,
                    "count": 18_000,
                    "sample": "http://ex.org/gene/1",
                }
            ]
            return {
                "vars": ["property", "direction", "isLiteral", "count", "sample"],
                "rows": rows,
                "row_count": 1,
            }
        if "VALUES ?uri" in query:
            rows = [{"uri": "http://ex.org/gene/1", "label": "IL13", "lang": "en"}]
            return {"vars": ["uri", "label", "lang"], "rows": rows, "row_count": 1}
        rows = [
            {
                "property": "https://w3id.org/biolink/vocab/associated_with",
                "neighbor": "http://ex.org/gene/1",
                "direction": "incoming",
                "isLiteral": False,
            }
        ]
        return {
            "vars": ["property", "neighbor", "direction", "isLiteral"],
            "rows": rows,
            "row_count": 1,
        }

    _patch(monkeypatch, {"biolink": "https://w3id.org/biolink/vocab/"}, fake_run)

    summary = await srv.explore_entity_relations(
        "spoke-okn", "http://purl.obolibrary.org/obo/DOID_4159"
    )
    assert summary["hub_mode"] is True and "25,000" in summary["note"]
    assert summary["relations"]["data"] == [
        [
            "biolink:associated_with",
            "incoming",
            18_000,
            ["http://ex.org/gene/1"],
            ["IL13"],
        ]
    ]
    assert any("GROUP BY ?property ?direction ?isLiteral" in q for q in queries)
    hub_summary_q = next(q for q in queries if "GROUP BY" in q)
    assert (
        'BIND("outgoing" AS ?direction) BIND(isLiteral(?neighbor) AS ?isLiteral)'
        in hub_summary_q
    )
    assert 'BIND("incoming" AS ?direction) BIND(false AS ?isLiteral)' in hub_summary_q

    queries.clear()
    drilled = await srv.explore_entity_relations(
        "spoke-okn", "DOID:4159", property_filter="biolink:associated_with"
    )
    assert drilled["hub_mode"] is True
    assert drilled["relations"]["count"] == 1
    drilled_q = next(q for q in queries if "UNION" in q and "COUNT" not in q)
    expected_flt = (
        "FILTER(CONTAINS(LCASE(STR(?property)), "
        '"https://w3id.org/biolink/vocab/associated_with"))'
    )
    assert drilled_q.count(expected_flt) == 2
    assert 'BIND("incoming" AS ?direction) BIND(false AS ?isLiteral)' in drilled_q

    queries.clear()
    ns_drilled = await srv.explore_entity_relations(
        "spoke-okn", "DOID:4159", property_filter="biolink:"
    )
    assert ns_drilled["relations"]["count"] == 1
    ns_q = next(q for q in queries if "UNION" in q and "COUNT" not in q)
    ns_flt = (
        'FILTER(CONTAINS(LCASE(STR(?property)), "https://w3id.org/biolink/vocab/"))'
    )
    assert ns_q.count(ns_flt) == 2


async def test_explore_hub_filtered_notes_sampling_at_limit(monkeypatch):
    async def fake_run(query: str, fmt: str = "json", **kw):
        if "COUNT(*) AS ?n" in query:
            return {"vars": ["n"], "rows": [{"n": 50_000}], "row_count": 1}
        if "VALUES ?uri" in query:
            return {"vars": ["uri", "lp", "label", "lang"], "rows": [], "row_count": 0}
        rows = [
            {
                "property": "https://w3id.org/biolink/vocab/associated_with",
                "neighbor": f"http://ex.org/gene/{i}",
                "direction": "incoming",
                "isLiteral": False,
            }
            for i in range(500)
        ]
        return {
            "vars": ["property", "neighbor", "direction", "isLiteral"],
            "rows": rows,
            "row_count": len(rows),
        }

    _patch(monkeypatch, {"biolink": "https://w3id.org/biolink/vocab/"}, fake_run)
    res = await srv.explore_entity_relations(
        "spoke-okn", "DOID:4159", property_filter="biolink:associated_with"
    )
    assert "sampled from the first 500 matching triples" in res["note"]


@pytest.mark.parametrize(
    ("raw_input", "expected_literal"),
    [
        ("E-MTAB-5477", '"E-MTAB-5477"'),
        ('"asthma"@en', '"asthma"@en'),
        (
            '"2020"^^xsd:gYear',
            '"2020"^^<http://www.w3.org/2001/XMLSchema#gYear>',
        ),
        (
            '"<b>hi</b>"^^rdf:HTML',
            '"<b>hi</b>"^^<http://www.w3.org/1999/02/22-rdf-syntax-ns#HTML>',
        ),
        (
            '"POINT(0 0)"^^geo:wktLiteral',
            '"POINT(0 0)"^^<http://www.opengis.net/ont/geosparql#wktLiteral>',
        ),
    ],
)
async def test_explore_literal_reverse_lookup(monkeypatch, raw_input, expected_literal):
    captured: list[str] = []

    async def fake_run(query: str, fmt: str = "json", **kw):
        captured.append(query)
        if "VALUES ?uri" in query:
            rows = [{"uri": "http://ex.org/gxa/exp1", "label": "Exp 1", "lang": "en"}]
            return {"vars": ["uri", "label", "lang"], "rows": rows, "row_count": 1}
        rows = [
            {
                "property": "http://schema.org/identifier",
                "neighbor": "http://ex.org/gxa/exp1",
            }
        ]
        return {"vars": ["property", "neighbor"], "rows": rows, "row_count": 1}

    _patch(
        monkeypatch,
        {
            "gxa": "http://ex.org/gxa/",
            "geo": "http://www.opengis.net/ont/geosparql#",
        },
        fake_run,
    )

    res = await srv.explore_entity_relations("gene-expression-atlas-okn", raw_input)
    assert res["target"] == expected_literal and res["hub_mode"] is False
    assert res["relations"]["data"] == [
        ["schema:identifier", "incoming", ["gxa:exp1"], ["Exp 1"]]
    ]
    assert f"?neighbor ?property {expected_literal} ." in captured[0]


def test_format_literal_validation_and_datatype_expansion():
    prefixes = {
        "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
        "geo": "http://www.opengis.net/ont/geosparql#",
    }
    assert (
        _format_literal('"POINT(0 0)"^^geo:wktLiteral', prefixes)
        == '"POINT(0 0)"^^<http://www.opengis.net/ont/geosparql#wktLiteral>'
    )
    assert (
        _format_literal('"<b>x</b>"^^rdf:HTML', prefixes)
        == '"<b>x</b>"^^<http://www.w3.org/1999/02/22-rdf-syntax-ns#HTML>'
    )
    # Raw newlines inside quotes must be escaped, not passed through raw.
    nl = _format_literal('"line1\nline2"', prefixes)
    assert "\n" not in nl and nl == r'"\"line1\nline2\""'
    # Invalid SPARQL escape and unknown datatype prefix fall back to plain string.
    assert _format_literal(r'"bad\q"', prefixes) == r'"\"bad\\q\""'
    assert _format_literal('"2020"^^nope:foo', prefixes) == r'"\"2020\"^^nope:foo"'
    assert (
        _format_literal('"x"^^<http://bad"iri>', prefixes)
        == r'"\"x\"^^<http://bad\"iri>"'
    )


def test_trim_tables_fair_multi_table_and_counts():
    reply = {
        "shortname": "kg",
        "relations": {
            "columns": ["property", "direction", "example_neighbors", "example_labels"],
            "data": [
                [f"p:rel_{i}", "outgoing", [f"e:{i}"], ["R" * 40]] for i in range(15)
            ],
            "count": 15,
        },
        "attributes": {
            "columns": ["property", "direction", "examples"],
            "data": [[f"p:attr_{i}", "outgoing", ["A" * 200]] for i in range(50)],
            "count": 50,
        },
    }
    out = _explore_common.trim_tables(
        reply, ("relations", "attributes"), "Trimmed.", budget=3_000
    )
    assert out["truncated"] is True
    assert "Trimmed." in out["note"]
    assert reply_size(out) <= 3_000
    assert out["relations"]["count"] == len(out["relations"]["data"])
    assert out["attributes"]["count"] == len(out["attributes"]["data"])
    # Relations must not be starved while attributes is huge.
    assert out["relations"]["count"] > 0
    assert out["attributes"]["count"] < 50
    assert out["attributes"]["total"] == 50


async def test_explore_empty_errors_and_no_session_logging(monkeypatch):
    session.reset()
    calls = 0

    async def zero_run(query: str, fmt: str = "json", **kw):
        nonlocal calls
        calls += 1
        return {"vars": ["n"], "rows": [{"n": 0}], "row_count": 1}

    _patch(monkeypatch, {}, zero_run)
    empty = await srv.explore_entity_relations("climatemodelskg", "http://ex.org/none")
    assert (
        calls == 1
        and empty["attributes"]["count"] == 0
        and empty["relations"]["count"] == 0
    )

    async def failing_run(*_args, **_kwargs):
        raise SparqlError("SPARQL endpoint returned HTTP 503\nQuery:\nSELECT ...")

    _patch(monkeypatch, {}, failing_run)
    assert "error" in await srv.explore_entity_relations("nde", "   ")
    assert "error" in await srv.explore_entity_relations("bad kg", "http://ex.org/x")
    bad_iri = await srv.explore_entity_relations("nde", "http://bad iri")
    assert "error" in bad_iri and "malformed" in bad_iri["error"].lower()
    err = await srv.explore_entity_relations("nde", "http://ex.org/x")
    assert "error" in err and "Query:" not in err["error"]

    assert session.entries() == []
    assert "explore_entity_relations" in srv.__all__
    assert "explore_entity_relations" in {t.name for t in await srv.mcp.list_tools()}
    assert (
        "lookup_class_instances" in INSTRUCTIONS
        and "explore_entity_relations" in INSTRUCTIONS
    )
