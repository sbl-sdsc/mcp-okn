"""Unit tests for question-aware schema pruning (mcp_okn.schema_pruner)."""

from __future__ import annotations

import json
from typing import Any

import httpx

import mcp_okn.server as srv
from mcp_okn import schema, schema_pruner
from mcp_okn.budget import reply_size
from mcp_okn.sparql import SparqlError

_PROKN_NS = "https://purl.org/okn/frink/kg/prokn/schema/"


def _make_schema_reply(
    *, extra_filler: int = 0, more_pairs: str = "", raw: bool = False
) -> dict[str, Any]:
    classes = [
        ["kg:Chemical", "Small molecule chemical entity", 1000],
        ["kg:Protein", "Protein entity", 2000],
        ["kg:Pathway", "Biological pathway", 500],
    ]
    predicates = [
        [
            "kg:binds",
            "Chemical binds protein",
            "kg:Chemical",
            "kg:Protein",
            4000,
            more_pairs,
        ],
        [
            "obo:MI_2025",
            "Molecular weight of a chemical compound in daltons",
            "kg:Chemical",
            "xsd:float",
            900,
            "",
        ],
        [
            "rdfs:label",
            "Human-readable label",
            "kg:Chemical",
            "xsd:string",
            3000,
            "Protein → xsd:string (2000)",
        ],
        [
            "kg:formula",
            "Chemical molecular formula",
            "kg:Chemical",
            "xsd:string",
            950,
            "",
        ],
        [
            "kg:inPathway",
            "Protein participates in pathway",
            "kg:Protein",
            "kg:Pathway",
            1500,
            "",
        ],
    ]
    for i in range(extra_filler):
        classes.append([f"kg:NoiseClass{i}", f"Unrelated filler {i} " + "x" * 120, 10])
        predicates.append(
            [
                f"kg:noisePred{i}",
                f"Unrelated pred {i} " + "y" * 120,
                f"kg:NoiseClass{i}",
                "xsd:string",
                5,
                "",
            ]
        )

    sch: dict[str, Any] = {
        "classes": {
            "columns": ["uri", "description", "instances"],
            "data": classes,
            "count": len(classes),
        },
        "predicates": {
            "columns": [
                "uri",
                "description",
                "source_class",
                "target_class",
                "triples",
                "other_pairs",
            ],
            "data": predicates,
            "count": len(predicates),
        },
    }
    if raw:
        sch["edge_properties"] = {
            "binds": {
                "uri": f"{_PROKN_NS}binds",
                "properties": [
                    {
                        "uri": f"{_PROKN_NS}score",
                        "type": "EdgeProperty",
                        "description": "Binding confidence score",
                    }
                ],
            },
            "inPathway": {
                "uri": f"{_PROKN_NS}inPathway",
                "properties": [
                    {
                        "uri": f"{_PROKN_NS}evidence",
                        "type": "EdgeProperty",
                        "description": "Evidence",
                    }
                ],
            },
        }
    else:
        sch["edge_properties"] = {
            "binds": {"uri": "kg:binds", "properties": ["kg:score"]},
            "inPathway": {"uri": "kg:inPathway", "properties": ["kg:evidence"]},
        }
        sch["edge_property_defs"] = {
            "kg:score": {"description": "Binding confidence score"},
            "kg:evidence": {"description": "Evidence"},
        }
    return {
        "shortname": "prokn",
        "schema": sch,
        "sparql_prefixes": f"PREFIX kg: <{_PROKN_NS}>\nPREFIX obo: <http://purl.obolibrary.org/obo/>",
    }


def _fake_http(captured: dict[str, Any], payload: dict[str, Any], status: int = 200):
    class FakeClient:
        def __init__(self, timeout: float = 20.0) -> None:
            captured["timeout"] = timeout

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]):
            captured.update(url=url, headers=headers, body=json)
            return httpx.Response(
                status, json=payload, request=httpx.Request("POST", url)
            )

    return FakeClient


async def test_small_schema_bypasses_selector(monkeypatch):
    monkeypatch.setenv(
        "MCP_OKN_PRUNER_API_URL", "https://api.example/v1/chat/completions"
    )
    monkeypatch.setenv("MCP_OKN_PRUNER_MODEL", "fast-mini")
    called = False

    async def fail_selector(*_a, **_kw):
        nonlocal called
        called = True
        return schema_pruner.SchemaSelection()

    monkeypatch.setattr(schema_pruner, "_call_http_selector", fail_selector)
    small = _make_schema_reply()
    assert reply_size(small) < 15_000
    assert (
        await schema_pruner.maybe_prune_schema(
            small, shortname="prokn", question="weight"
        )
        == small
    )
    assert not called


async def test_large_over_40k_schema_pruned_before_fit_to_budget(monkeypatch):
    large = _make_schema_reply(extra_filler=180, raw=True)
    assert reply_size(large) > 40_000

    captured: dict[str, Any] = {}
    args = json.dumps(
        {
            "reasoning": "chem + weight",
            "needed": ["kg:Chemical", "obo:MI_2025"],
            "uncertain": ["kg:binds"],
        }
    )
    openai_reply = {
        "choices": [{"message": {"tool_calls": [{"function": {"arguments": args}}]}}]
    }
    monkeypatch.setenv(
        "MCP_OKN_PRUNER_API_URL", "https://api.example/v1/chat/completions"
    )
    monkeypatch.setenv("MCP_OKN_PRUNER_API_KEY", "test-key")
    monkeypatch.setenv("MCP_OKN_PRUNER_MODEL", "gpt-4.1-mini")
    monkeypatch.setattr(
        schema_pruner.httpx, "AsyncClient", _fake_http(captured, openai_reply)
    )

    async def fake_get_schema(shortname: str, compact: bool = True):
        return large

    monkeypatch.setattr(schema, "get_schema", fake_get_schema)
    monkeypatch.setattr(schema, "usage_notes", lambda _kg: None)

    out = await srv.get_schema("prokn", question="molecular weight of chemicals")
    assert (
        "Molecular weight of a chemical compound in daltons"
        in captured["body"]["messages"][0]["content"]
    )
    assert reply_size(out) < 10_000
    assert out["schema_view"]["mode"] == "question_pruned"
    mi_row = next(
        r for r in out["schema"]["predicates"]["data"] if r[0] == "obo:MI_2025"
    )
    assert "Molecular weight" in mi_row[1]
    assert set(out["schema"]["edge_properties"]) == {"binds"}
    assert set(out["schema"]["edge_property_defs"]) == {"kg:score"}


def test_apply_closure_four_rules():
    cat = schema_pruner.build_catalog(_make_schema_reply())
    assert cat is not None
    sel = schema_pruner.SchemaSelection(
        needed={cat.by_uri["kg:Chemical"].id, cat.by_uri["kg:Protein"].id},
        uncertain={cat.by_uri["kg:inPathway"].id},
    )
    shown = {cat.by_id[i].uri for i in schema_pruner.apply_closure(cat, sel)}
    assert {
        "kg:Chemical",
        "kg:Protein",
        "kg:Pathway",
        "kg:binds",
        "rdfs:label",
        "kg:formula",
        "obo:MI_2025",
    } <= shown


def test_edge_properties_rendered_in_catalog_text():
    cat = schema_pruner.build_catalog(_make_schema_reply())
    assert cat is not None
    text = schema_pruner.catalog_text(cat)
    assert "[edge props: score (Binding confidence score)]" in text
    assert "[edge props: evidence]" in text


def test_node_properties_grouped_and_class_filtered():
    reply = _make_schema_reply()
    reply["schema"]["node_properties"] = {
        "columns": ["uri", "class", "type", "description"],
        "data": [
            ["kg:accession", "kg:Chemical", "xsd:string", "External accession ID"],
            ["kg:accession", "kg:Pathway", "xsd:string", "External accession ID"],
        ],
        "count": 2,
    }
    cat = schema_pruner.build_catalog(reply)
    assert cat is not None
    acc_items = [i for i in cat.items if i.uri == "kg:accession"]
    assert len(acc_items) == 1
    assert {p.source_uri for p in acc_items[0].pairs} == {"kg:Chemical", "kg:Pathway"}
    text = schema_pruner.catalog_text(cat)
    assert text.count("kg:accession:") == 1

    shown_ids = {cat.class_by_uri["kg:Chemical"].id, acc_items[0].id}
    filtered = schema_pruner.filter_reply_to_selection(reply, cat, shown_ids, "prokn")
    np_data = filtered["schema"]["node_properties"]["data"]
    assert np_data == [
        ["kg:accession", "kg:Chemical", "xsd:string", "External accession ID"]
    ]
    assert filtered["schema"]["node_properties"]["count"] == 1


async def test_complete_pairs_fetches_and_caches(monkeypatch):
    schema_pruner._PAIR_CACHE.clear()
    calls = 0

    async def fake_run(query: str, fmt: str = "json", **kw):
        nonlocal calls
        calls += 1
        rows = [
            {"sc": f"{_PROKN_NS}Chemical", "oc": f"{_PROKN_NS}Protein", "n": 4000},
            {"sc": f"{_PROKN_NS}Chemical", "oc": f"{_PROKN_NS}Pathway", "n": 120},
        ]
        return {"vars": ["sc", "oc", "n"], "rows": rows, "row_count": 2}

    monkeypatch.setattr(schema_pruner, "run_sparql", fake_run)
    cat1 = schema_pruner.build_catalog(_make_schema_reply(more_pairs="+3 more"))
    cat2 = schema_pruner.build_catalog(_make_schema_reply(more_pairs="+3 more"))
    assert cat1 is not None and cat2 is not None
    await schema_pruner.complete_pairs(cat1, "prokn")
    await schema_pruner.complete_pairs(cat2, "prokn")
    assert (
        calls == 1
        and cat1.by_uri["kg:binds"].more_pairs == 0
        and len(cat1.by_uri["kg:binds"].pairs) == 2
    )


async def test_complete_pairs_no_cache_on_error_and_preserves_on_meta_only(monkeypatch):
    schema_pruner._PAIR_CACHE.clear()
    calls = 0

    async def flaky_run(query: str, fmt: str = "json", **kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SparqlError("transient 503")
        return {
            "vars": ["sc", "oc", "n"],
            "rows": [
                {
                    "sc": "http://www.w3.org/2002/07/owl#Class",
                    "oc": "http://www.w3.org/2000/01/rdf-schema#Class",
                    "n": 10,
                }
            ],
            "row_count": 1,
        }

    monkeypatch.setattr(schema_pruner, "run_sparql", flaky_run)
    cat1 = schema_pruner.build_catalog(_make_schema_reply(more_pairs="+3 more"))
    cat2 = schema_pruner.build_catalog(_make_schema_reply(more_pairs="+3 more"))
    assert cat1 is not None and cat2 is not None

    # First call fails transiently -> error is not cached, original pairs kept.
    await schema_pruner.complete_pairs(cat1, "prokn")
    assert calls == 1
    assert ("prokn", f"{_PROKN_NS}binds") not in schema_pruner._PAIR_CACHE
    assert len(cat1.by_uri["kg:binds"].pairs) == 1
    assert cat1.by_uri["kg:binds"].more_pairs == 3

    # Second call retries and gets only meta rows -> existing VoID pairs not wiped.
    await schema_pruner.complete_pairs(cat2, "prokn")
    assert calls == 2
    assert len(cat2.by_uri["kg:binds"].pairs) == 1
    assert cat2.by_uri["kg:binds"].pairs[0].source == "kg:Chemical"
    assert cat2.by_uri["kg:binds"].more_pairs == 3


def test_cross_kg_join_key_prompt_present():
    for token in ("skos:exactMatch", "InChIKey", "UniProt", "Ensembl", "MONDO", "DOID"):
        assert token in schema_pruner.SELECTION_INSTRUCTIONS


async def test_invalid_env_vars_fall_back_safely(monkeypatch):
    monkeypatch.setenv("MCP_OKN_PRUNER_MIN_CHARS", "")
    monkeypatch.setenv("MCP_OKN_PRUNER_TIMEOUT", "abc")
    assert schema_pruner._env_int("MCP_OKN_PRUNER_MIN_CHARS", 15_000) == 15_000
    assert schema_pruner._env_float("MCP_OKN_PRUNER_TIMEOUT", 20.0) == 20.0

    monkeypatch.setenv("MCP_OKN_PRUNER_TIMEOUT", "nan")
    assert schema_pruner._env_float("MCP_OKN_PRUNER_TIMEOUT", 20.0) == 20.0

    # End-to-end: invalid timeout falls back to 20.0 without crashing.
    captured: dict[str, Any] = {}
    args = {"reasoning": "ok", "needed": ["kg:Chemical"], "uncertain": []}
    openai_reply = {
        "choices": [{"message": {"tool_calls": [{"function": {"arguments": args}}]}}]
    }
    monkeypatch.setenv("MCP_OKN_PRUNER_MIN_CHARS", "100")
    monkeypatch.setenv("MCP_OKN_PRUNER_TIMEOUT", "abc")
    monkeypatch.setenv(
        "MCP_OKN_PRUNER_API_URL", "https://api.example/v1/chat/completions"
    )
    monkeypatch.setenv("MCP_OKN_PRUNER_MODEL", "gpt-4.1-mini")
    monkeypatch.setattr(
        schema_pruner.httpx, "AsyncClient", _fake_http(captured, openai_reply)
    )
    out = await schema_pruner.maybe_prune_schema(
        _make_schema_reply(), shortname="prokn", question="chemicals"
    )
    assert out["schema_view"]["mode"] == "question_pruned"
    assert captured["timeout"] == 20.0


async def test_question_truncated_and_framed(monkeypatch):
    captured: dict[str, Any] = {}
    args = json.dumps({"reasoning": "ok", "needed": ["kg:Chemical"], "uncertain": []})
    openai_reply = {
        "choices": [{"message": {"tool_calls": [{"function": {"arguments": args}}]}}]
    }
    monkeypatch.setenv("MCP_OKN_PRUNER_MIN_CHARS", "100")
    monkeypatch.setenv(
        "MCP_OKN_PRUNER_API_URL", "https://api.example/v1/chat/completions"
    )
    monkeypatch.setenv("MCP_OKN_PRUNER_MODEL", "gpt-4.1-mini")
    monkeypatch.setattr(
        schema_pruner.httpx, "AsyncClient", _fake_http(captured, openai_reply)
    )

    long_q = "q" * 5000
    await schema_pruner.maybe_prune_schema(
        _make_schema_reply(), shortname="prokn", question=long_q
    )
    user_content = captured["body"]["messages"][1]["content"]
    assert user_content.startswith("<question>\n")
    assert user_content.endswith("\n</question>")
    inner = user_content.removeprefix("<question>\n").removesuffix("\n</question>")
    assert len(inner) == 2000


async def test_anthropic_backend_and_fallbacks(monkeypatch):
    monkeypatch.setenv("MCP_OKN_PRUNER_MIN_CHARS", "100")
    reply = _make_schema_reply()

    # Anthropic Messages API with ephemeral prompt caching on <schema>.
    captured: dict[str, Any] = {}
    ant_resp = {
        "content": [
            {"type": "tool_use", "input": {"needed": ["kg:Chemical"], "uncertain": []}}
        ]
    }
    monkeypatch.setenv(
        "MCP_OKN_PRUNER_API_URL",
        "https://api.anthropic.com/v1/messages?api_key=SECRET_TOKEN",
    )
    monkeypatch.setenv("MCP_OKN_PRUNER_API_KEY", "sk-ant-test")
    monkeypatch.setenv("MCP_OKN_PRUNER_MODEL", "claude-haiku-4-5")
    monkeypatch.setattr(
        schema_pruner.httpx, "AsyncClient", _fake_http(captured, ant_resp)
    )
    pruned_ant = await schema_pruner.maybe_prune_schema(
        reply, shortname="prokn", question="chemicals"
    )
    assert pruned_ant["schema_view"]["mode"] == "question_pruned"
    assert captured["body"]["system"][0]["cache_control"] == {"type": "ephemeral"}

    # HTTP 500 -> sanitized fallback code without leaking URL or API key.
    monkeypatch.setattr(
        schema_pruner.httpx, "AsyncClient", _fake_http(captured, {}, status=500)
    )
    err_out = await schema_pruner.maybe_prune_schema(
        reply, shortname="prokn", question="chemicals"
    )
    assert err_out["schema_view"]["pruning"] == "fallback (http_500)"
    assert "SECRET_TOKEN" not in err_out["schema_view"]["pruning"]
    assert err_out["schema"]["classes"]["count"] == 3

    # Anthropic missing API key -> skipped silently without metadata noise.
    monkeypatch.delenv("MCP_OKN_PRUNER_API_KEY", raising=False)
    no_key = await schema_pruner.maybe_prune_schema(
        reply, shortname="prokn", question="chemicals"
    )
    assert no_key == reply and "schema_view" not in no_key

    # Unconfigured env -> returned unchanged with no schema_view["pruning"].
    monkeypatch.delenv("MCP_OKN_PRUNER_API_URL", raising=False)
    monkeypatch.delenv("MCP_OKN_PRUNER_MODEL", raising=False)
    skipped = await schema_pruner.maybe_prune_schema(
        reply, shortname="prokn", question="proteins"
    )
    assert skipped == reply and "schema_view" not in skipped


async def test_get_schema_without_question_unchanged():
    tools = {t.name: t for t in await srv.mcp.list_tools()}
    assert "question" in tools["get_schema"].inputSchema["properties"]
    res = await srv.get_schema("sockg")
    assert "schema" in res and "schema_view" not in res
