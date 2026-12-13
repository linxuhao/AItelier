"""Per-endpoint service tier in model_routes.json, and the native-Gemini binding.

Measured 2026-12-13 (litellm 1.105.7, gemini-4-neon): a TOP-LEVEL
reasoning_effort becomes thinkingConfig.thinkingLevel and service_tier becomes
the body's serviceTier. The extra_body form other providers get would reach
Gemini as unknown body fields, so the gemini branch must not send it.
"""

import json

import litellm
import pytest

from core import model_routes
from core.ai_router import AIGateway, reset_endpoint_cooldowns


@pytest.fixture
def wiring(tmp_path, monkeypatch):
    providers = tmp_path / "llm_providers.json"
    providers.write_text(json.dumps({
        "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta",
                   "api_key_env": "GEM_KEY"},
        "beta": {"base_url": "https://beta.example/v1", "api_key_env": "BETA_KEY"},
    }), encoding="utf-8")
    routes = tmp_path / "model_routes.json"
    routes.write_text(json.dumps({
        "neon": {"rotate": ["gemini/gemini-4-neon"], "fallback": ["beta/m-1"],
                 "effort": {"gemini/gemini-4-neon": "medium", "beta/m-1": "high"},
                 "service_tier": {"gemini/gemini-4-neon": "flex"}},
    }), encoding="utf-8")
    monkeypatch.setenv("GEM_KEY", "g")
    monkeypatch.setenv("BETA_KEY", "b")
    model_routes.reset_cache()
    reset_endpoint_cooldowns()
    yield str(providers), str(routes)
    model_routes.reset_cache()
    reset_endpoint_cooldowns()


def _gw(wiring, **kw):
    return AIGateway("neon", config_path=wiring[0], routes_path=wiring[1], **kw)


def test_gemini_gets_top_level_effort_and_its_tier(wiring):
    kwargs = _gw(wiring, enable_thinking=True)._apply_binding({"temperature": 0.2})
    assert kwargs["model"] == "gemini/gemini-4-neon"
    assert kwargs["reasoning_effort"] == "medium"
    assert kwargs["service_tier"] == "flex"
    assert "extra_body" not in kwargs and "thinking" not in kwargs
    assert "temperature" not in kwargs


def test_gemini_without_thinking_sends_no_thinking_keys(wiring):
    kwargs = _gw(wiring)._apply_binding({})
    for key in ("reasoning_effort", "extra_body", "thinking"):
        assert key not in kwargs
    assert kwargs["service_tier"] == "flex"


def test_a_failover_drops_the_tier_the_new_endpoint_never_declared(wiring):
    g = _gw(wiring, enable_thinking=True)
    kwargs = g._apply_binding({})
    assert g._failover(litellm.exceptions.ServiceUnavailableError(
        "down", model="gemini-4-neon", llm_provider="gemini"))
    kwargs = g._apply_binding(kwargs)
    assert g.active_model == "beta/m-1"
    assert "service_tier" not in kwargs
    assert kwargs["extra_body"]["reasoning_effort"] == "high"


@pytest.mark.parametrize("bad", [{"gemini/gemini-4-neon": 1}, {"gemini/gemini-4-neon": ""}, ["flex"]])
def test_service_tier_must_map_endpoint_to_a_string(tmp_path, bad):
    routes = tmp_path / "model_routes.json"
    routes.write_text(json.dumps({"neon": {"rotate": ["gemini/gemini-4-neon"],
                                           "service_tier": bad}}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="'service_tier' must map"):
        model_routes.ModelRoutes(str(routes))


def test_the_tracked_example_routes_neon_to_gemini_flex():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    r = model_routes.ModelRoutes(root / "model_routes.example.json")
    assert r.resolve("neon") == ["gemini/gemini-4-neon"]
    assert r.service_tier_for("neon", "gemini/gemini-4-neon") == "flex"
    providers = json.loads((root / "llm_providers.example.json").read_text(encoding="utf-8"))
    assert providers["gemini"]["api_key_env"] == "GEMINI_API_KEY"
