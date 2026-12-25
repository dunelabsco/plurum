"""plurum_search shows only cards that clear the similarity floor on their own."""

import importlib.util
import json
import pathlib
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(modname, filename):
    pkg = sys.modules.get("phs")
    if pkg is None:
        pkg = types.ModuleType("phs")
        pkg.__path__ = [str(ROOT)]
        sys.modules["phs"] = pkg
    spec = importlib.util.spec_from_file_location(f"phs.{modname}", ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[f"phs.{modname}"] = module
    spec.loader.exec_module(module)
    return module


def _client_returning(results):
    class Client:
        has_api_key = True

        def is_breaker_open(self):
            return False

        def search_experiences(self, query, limit=10):
            return {"query": query, "results": results, "total_found": len(results)}

        def _record_success(self):
            pass

        def _record_failure(self):
            pass

    return Client()


def test_search_drops_cards_below_the_floor_when_the_top_card_clears_it(monkeypatch):
    tools = _load("tools", "tools.py")
    results = [
        {"id": "strong", "goal": "Strong match", "similarity": 0.91, "solution": "heavy"},
        {"id": "edge", "goal": "Edge match", "similarity": 0.4},
        {"id": "weak", "goal": "Weak match", "similarity": 0.3999},
        {"id": "keyword", "goal": "Keyword-only match", "similarity": 0.0},
        {"id": "broken", "goal": "Malformed similarity", "similarity": "n/a"},
        "not-a-result",
    ]
    monkeypatch.setattr(tools, "_client", lambda: _client_returning(results))

    out = json.loads(tools.handle_search({"query": "mixed relevance"}))

    assert [card["id"] for card in out["results"]] == ["strong", "edge"]
    assert out["count"] == 2
    assert "solution" not in out["results"][0]


def test_search_keeps_the_explicit_no_prior_art_shape(monkeypatch):
    tools = _load("tools", "tools.py")
    results = [{"id": "weak", "goal": "Weak match", "similarity": 0.3999}]
    monkeypatch.setattr(tools, "_client", lambda: _client_returning(results))

    out = json.loads(tools.handle_search({"query": "unseen issue"}))

    assert out["results"] == []
    assert out["count"] == 0
    assert out["top_similarity"] == 0.4
