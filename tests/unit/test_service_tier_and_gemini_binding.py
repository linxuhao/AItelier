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
from core.ai_router import (AIGateway, EmptyProviderResponse,
                            ProviderRefusal, reset_endpoint_cooldowns)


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


# ── flex falls back to the standard tier before leaving the endpoint ──
# Owner ruling 2026-12-26: "flex出问题就fallback到标准档". The live neon route
# bound gemini/gemini-4-neon at service_tier=flex with no other candidate; a
# Vertex 503 high-demand answer was retried at flex three times and killed the
# novel-chapter-neon tool step instead of trying the same endpoint at standard.

class _UsageResp:
    def __init__(self):
        self.choices = [type("C", (), {
            "message": type("M", (), {
                "content": "ok", "tool_calls": None, "reasoning_content": ""})(),
            "finish_reason": "stop"})()]
        self.usage = type("U", (), {
            "prompt_tokens": 100, "completion_tokens": 10,
            "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20,
            "completion_tokens_details": None})()


def _transient(exc_cls=litellm.exceptions.ServiceUnavailableError):
    return exc_cls("This model is currently experiencing high demand.",
                   model="gemini-4-neon", llm_provider="gemini")


def _tighten_routes(wiring, body):
    from pathlib import Path
    Path(wiring[1]).write_text(json.dumps({"neon": body}), encoding="utf-8")
    model_routes.reset_cache()


@pytest.mark.parametrize("exc_cls", [
    litellm.exceptions.ServiceUnavailableError,
    litellm.exceptions.MidStreamFallbackError,
], ids=["service-unavailable", "mid-stream-fallback"])
def test_a_flex_failure_retries_the_same_endpoint_at_the_standard_tier(
        wiring, monkeypatch, capsys, exc_cls):
    g = _gw(wiring, enable_thinking=True)
    seen = []

    def bounded(kwargs):
        seen.append((g.active_model, kwargs.get("service_tier")))
        if len(seen) == 1:
            raise _transient(exc_cls)
        return _UsageResp()

    monkeypatch.setattr(g, "_completion_bounded", bounded)
    response = g._complete_prebuilt(
        g._build_kwargs([{"role": "user", "content": "x"}]))
    assert response.choices[0].message.content == "ok"
    assert seen == [("gemini/gemini-4-neon", "flex"),
                    ("gemini/gemini-4-neon", None)]
    assert g.active_model == "gemini/gemini-4-neon"
    assert g._failovers == []
    assert g.last_usage["served_by"] == "gemini/gemini-4-neon"
    assert g.last_usage["service_tier_fallback"] == "flex->standard"
    assert capsys.readouterr().out.count("flex fallback") == 1


def test_the_standard_tier_sticks_for_later_calls_on_the_same_gateway(
        wiring, monkeypatch, capsys):
    g = _gw(wiring, enable_thinking=True)
    seen = []

    def bounded(kwargs):
        seen.append((g.active_model, kwargs.get("service_tier")))
        if len(seen) == 1:
            raise _transient()
        return _UsageResp()

    monkeypatch.setattr(g, "_completion_bounded", bounded)
    g._complete_prebuilt(g._build_kwargs([{"role": "user", "content": "x"}]))
    g._complete_prebuilt(g._build_kwargs([{"role": "user", "content": "y"}]))
    assert seen == [("gemini/gemini-4-neon", "flex"),
                    ("gemini/gemini-4-neon", None),
                    ("gemini/gemini-4-neon", None)]
    assert capsys.readouterr().out.count("flex fallback") == 1


def test_a_failed_standard_retry_follows_the_normal_candidate_failover(
        wiring, monkeypatch, capsys):
    g = _gw(wiring, enable_thinking=True)
    seen = []

    def bounded(kwargs):
        seen.append((g.active_model, kwargs.get("service_tier")))
        if len(seen) <= 2:
            raise _transient()
        return _UsageResp()

    monkeypatch.setattr(g, "_completion_bounded", bounded)
    g._complete_prebuilt(g._build_kwargs([{"role": "user", "content": "x"}]))
    assert seen == [("gemini/gemini-4-neon", "flex"),
                    ("gemini/gemini-4-neon", None),
                    ("beta/m-1", None)]
    assert g.active_model == "beta/m-1"
    assert [f for f, _ in g._failovers] == ["gemini/gemini-4-neon"]
    assert g.last_usage["served_by"] == "beta/m-1"
    assert "service_tier_fallback" not in g.last_usage
    assert capsys.readouterr().out.count("flex fallback") == 1


def test_a_single_candidate_flex_route_raises_after_one_standard_attempt(
        wiring, monkeypatch, capsys):
    _tighten_routes(wiring, {
        "rotate": ["gemini/gemini-4-neon"], "fallback": [],
        "effort": {"gemini/gemini-4-neon": "medium"},
        "service_tier": {"gemini/gemini-4-neon": "flex"}})
    g = _gw(wiring, enable_thinking=True)
    seen = []

    def bounded(kwargs):
        seen.append((g.active_model, kwargs.get("service_tier")))
        raise _transient()

    monkeypatch.setattr(g, "_completion_bounded", bounded)
    with pytest.raises(litellm.exceptions.ServiceUnavailableError,
                       match="high demand"):
        g._complete_prebuilt(
            g._build_kwargs([{"role": "user", "content": "x"}]))
    assert seen == [("gemini/gemini-4-neon", "flex"),
                    ("gemini/gemini-4-neon", None)]
    assert g.active_model == "gemini/gemini-4-neon"
    assert capsys.readouterr().out.count("flex fallback") == 1


def test_a_route_without_flex_never_retries_the_same_endpoint(
        wiring, monkeypatch, capsys):
    _tighten_routes(wiring, {"rotate": ["gemini/gemini-4-neon"],
                             "fallback": ["beta/m-1"]})
    g = _gw(wiring, enable_thinking=True)
    seen = []

    def bounded(kwargs):
        seen.append((g.active_model, kwargs.get("service_tier")))
        if len(seen) == 1:
            raise _transient()
        return _UsageResp()

    monkeypatch.setattr(g, "_completion_bounded", bounded)
    g._complete_prebuilt(g._build_kwargs([{"role": "user", "content": "x"}]))
    assert seen == [("gemini/gemini-4-neon", None), ("beta/m-1", None)]
    assert "flex fallback" not in capsys.readouterr().out


@pytest.mark.parametrize("exc_factory", [
    lambda: litellm.exceptions.AuthenticationError(
        "bad key", model="gemini-4-neon", llm_provider="gemini"),
    lambda: litellm.exceptions.NotFoundError(
        "missing", model="gemini-4-neon", llm_provider="gemini"),
    lambda: ProviderRefusal("declined"),
    lambda: EmptyProviderResponse("empty"),
], ids=["auth", "not-found", "refusal", "empty"])
def test_non_transient_flex_failures_do_not_try_the_standard_tier(
        wiring, monkeypatch, capsys, exc_factory):
    g = _gw(wiring, enable_thinking=True)
    seen = []

    def bounded(kwargs):
        seen.append((g.active_model, kwargs.get("service_tier")))
        if len(seen) == 1:
            raise exc_factory()
        return _UsageResp()

    monkeypatch.setattr(g, "_completion_bounded", bounded)
    g._complete_prebuilt(g._build_kwargs([{"role": "user", "content": "x"}]))
    assert seen == [("gemini/gemini-4-neon", "flex"), ("beta/m-1", None)]
    assert "flex fallback" not in capsys.readouterr().out
