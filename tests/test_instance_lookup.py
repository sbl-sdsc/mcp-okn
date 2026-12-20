"""Unit tests for mcp_okn.tools.instance_lookup."""

from __future__ import annotations

import pytest

import mcp_okn.server as srv
from mcp_okn import session
from mcp_okn.sparql import SparqlError
from mcp_okn.tools import _explore_common


def _patch(monkeypatch, prefixes, runner):
    async def fake_prefixes(kg: str) -> dict[str, str]:
        return prefixes(kg) if callable(prefixes) else prefixes

    monkeypatch.setattr(_explore_common, "_kg_prefixes", fake_prefixes)
    monkeypatch.setattr(_explore_common, "run_sparql", runner)


async def test_lookup_sample_mode_prefers_english_labels(monkeypatch):
    queries: list[str] = []

    async def fake_run(query: str, fmt: str = "json", **kw):
        queries.append(query)
        if "VALUES ?uri" in query:
            rows = [
                {"uri": "http://ex.org/r/Land", "label": "Terre", "lang": "fr"},
                {"uri": "http://ex.org/r/Land", "label": "Land", "lang": "en"},
                {"uri": "http://ex.org/r/Ocean", "label": "Ocean", "lang": ""},
            ]
            return {"vars": ["uri", "label", "lang"], "rows": rows, "row_count": 3}
        rows = [{"entity": "http://ex.org/r/Land"}, {"entity": "http://ex.org/r/Ocean"}]
        return {"vars": ["entity"], "rows": rows, "row_count": 2}

    _patch(monkeypatch, {"cm": "http://ex.org/cm/", "r": "http://ex.org/r/"}, fake_run)

    res = await srv.lookup_class_instances("climatemodelskg", "cm:Realm", limit=5)
    assert res["match_stage"] == "sample"
    assert res["class_uri"] == "cm:Realm"
    assert res["instances"]["data"] == [["r:Land", "Land"], ["r:Ocean", "Ocean"]]
    assert "PREFIX cm: <http://ex.org/cm/>" in res["sparql_prefixes"]
    assert "https://purl.org/okn/frink/kg/climatemodelskg" in queries[0]


async def test_lookup_exact_then_substring_then_uri_then_fallback(monkeypatch):
    queries: list[str] = []

    async def fake_run(query: str, fmt: str = "json", **kw):
        queries.append(query)
        if 'CONTAINS(LCASE(STR(?label)), "mesenchymal")' in query:
            rows = [
                {
                    "entity": "http://aopwiki.org/ontology/KE_1458",
                    "label": "Epithelial-Mesenchymal Transition",
                }
            ]
            return {"vars": ["entity", "label"], "rows": rows, "row_count": 1}
        return {"vars": ["entity", "label"], "rows": [], "row_count": 0}

    _patch(monkeypatch, {"aop": "http://aopwiki.org/ontology/"}, fake_run)

    res = await srv.lookup_class_instances(
        "biobricks-aopwiki",
        "aop:KeyEvent",
        exact_term="Epithelial Mesenchymal Transition",
        fallback_term="Mesenchymal",
    )
    assert res["match_stage"] == "fallback_label"
    assert res["instances"]["data"] == [
        ["aop:KE_1458", "Epithelial-Mesenchymal Transition"]
    ]
    assert len(queries) == 4
    assert 'LCASE(STR(?label)) = "epithelial mesenchymal transition"' in queries[0]
    assert (
        'CONTAINS(LCASE(STR(?entity)), "epithelial mesenchymal transition")'
        in queries[2]
    )


@pytest.mark.parametrize(
    "class_uri",
    [
        "owl:Thing",
        "http://www.w3.org/2002/07/owl#Thing",
        "owl:Class",
        "owl:NamedIndividual",
        "rdfs:Resource",
        "schema:Thing",
        "https://schema.org/Thing",
        "biolink:NamedThing",
    ],
)
async def test_lookup_rejects_root_classes_without_querying(monkeypatch, class_uri):
    called = False

    async def fake_run(*_args, **_kwargs):
        nonlocal called
        called = True
        return {"vars": [], "rows": [], "row_count": 0}

    _patch(monkeypatch, {"biolink": "https://w3id.org/biolink/vocab/"}, fake_run)
    res = await srv.lookup_class_instances("sockg", class_uri, exact_term="soil")
    assert "root class" in res["error"].lower()
    assert not called


async def test_lookup_all_attributes_and_schema_org_schemes(monkeypatch):
    calls: list[tuple[str, bool]] = []

    async def fake_run(query: str, fmt: str = "json", **kw):
        calls.append((query, kw.get("normalize_schema", True)))
        if "VALUES ?uri" in query:
            rows = [
                {"uri": "http://nde.org/ds1", "label": "Asthma Study", "lang": "en"}
            ]
            return {"vars": ["uri", "label", "lang"], "rows": rows, "row_count": 1}
        rows = [
            {
                "entity": "http://nde.org/ds1",
                "prop": "http://schema.org/identifier",
                "val": "E-MTAB-5477",
            }
        ]
        return {"vars": ["entity", "prop", "val"], "rows": rows, "row_count": 1}

    _patch(
        monkeypatch,
        lambda kg: (
            {"schema_https": "https://schema.org/"}
            if kg == "sockg"
            else {"nde": "http://nde.org/"}
        ),
        fake_run,
    )

    res_http = await srv.lookup_class_instances(
        "nde",
        "https://schema.org/Dataset",
        exact_term="E-MTAB-5477",
        mode="all_attributes",
    )
    assert res_http["match_stage"] == "exact_attribute"
    assert res_http["class_uri"] == "schema:Dataset"
    assert res_http["instances"]["data"] == [
        ["nde:ds1", "Asthma Study", "schema:identifier", "E-MTAB-5477"]
    ]
    assert "<http://schema.org/Dataset>" in calls[0][0] and calls[0][1] is True

    calls.clear()
    res_https = await srv.lookup_class_instances(
        "sockg", "schema_https:Dataset", exact_term="E-MTAB-5477", mode="all_attributes"
    )
    assert res_https["class_uri"] == "schema_https:Dataset"
    assert "<https://schema.org/Dataset>" in calls[0][0] and calls[0][1] is False


async def test_lookup_errors_registration_and_no_session_logging(monkeypatch):
    session.reset()

    async def failing_run(*_args, **_kwargs):
        raise SparqlError("SPARQL request timed out after 15s.\nQuery:\nSELECT ...")

    _patch(monkeypatch, {}, failing_run)

    assert "error" in await srv.lookup_class_instances("nde", "unknown:Class")
    timed_out = await srv.lookup_class_instances("nde", "schema:Dataset")
    assert "error" in timed_out and "Query:" not in timed_out["error"]
    assert session.entries() == []
    assert "lookup_class_instances" in srv.__all__
    assert "lookup_class_instances" in {t.name for t in await srv.mcp.list_tools()}
    assert "error" in await srv.lookup_class_instances("bad kg", "schema:Dataset")


async def test_batch_fetch_labels_inside_graph_and_schema_name_fallback(monkeypatch):
    captured: list[str] = []

    async def fake_run(query: str, fmt: str = "json", **kw):
        captured.append(query)
        rows = [
            {
                "uri": "http://ex.org/a",
                "lp": "http://schema.org/name",
                "label": "Alpha Name",
                "lang": "",
            },
            {
                "uri": "http://ex.org/b",
                "lp": "http://schema.org/name",
                "label": "Beta Name",
                "lang": "en",
            },
            {
                "uri": "http://ex.org/b",
                "lp": "http://www.w3.org/2000/01/rdf-schema#label",
                "label": "Beta Label",
                "lang": "en",
            },
            {
                "uri": "http://ex.org/c",
                "lp": "http://schema.org/name",
                "label": "z" * 250,
                "lang": "en",
            },
        ]
        return {"vars": ["uri", "lp", "label", "lang"], "rows": rows, "row_count": 4}

    _patch(monkeypatch, {}, fake_run)
    labels = await _explore_common.batch_fetch_labels(
        "https://purl.org/okn/frink/kg/nde",
        ["http://ex.org/a", "http://ex.org/b", "http://ex.org/c"],
    )
    assert labels["http://ex.org/a"] == "Alpha Name"
    assert labels["http://ex.org/b"] == "Beta Label"
    long_lbl = labels["http://ex.org/c"]
    assert len(long_lbl) == 201 and long_lbl.endswith("…")
    q = captured[0]
    assert q.index("GRAPH <https://purl.org/okn/frink/kg/nde>") < q.index("VALUES ?uri")
    assert "VALUES ?lp" in q and "<http://schema.org/name>" in q


async def test_resolve_iri_preserves_kg_https_schema_prefix(monkeypatch):
    _patch(monkeypatch, {"sdo": "https://schema.org/"}, lambda *_a, **_kw: None)
    iri, prefixes, normalize = await _explore_common.resolve_iri(
        "sockg", "schema_https:Dataset"
    )
    assert iri == "https://schema.org/Dataset"
    assert normalize is False
    assert "schema_https" not in prefixes
    assert _explore_common.PrefixCompactor(prefixes).compact(iri) == "sdo:Dataset"


async def test_lookup_label_query_overfetches_for_dedup(monkeypatch):
    captured: list[str] = []

    async def fake_run(query: str, fmt: str = "json", **kw):
        captured.append(query)
        rows = [
            {"entity": "http://ex.org/e1", "label": "One A"},
            {"entity": "http://ex.org/e1", "label": "One B"},
            {"entity": "http://ex.org/e2", "label": "Two"},
        ]
        return {"vars": ["entity", "label"], "rows": rows, "row_count": 3}

    _patch(monkeypatch, {"ex": "http://ex.org/"}, fake_run)
    res = await srv.lookup_class_instances("nde", "ex:Thing", exact_term="o", limit=2)
    assert "LIMIT 6" in captured[0]
    assert res["instances"]["count"] == 2
