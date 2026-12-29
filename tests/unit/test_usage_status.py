"""Provider quota (core.usage_status, api/usage_routers.py): design usage-status r3.

Every provider is an httpx.MockTransport; `_read_secret` is a stub that records each
key name asked for and answers a sentinel. A request to a host outside the adapter
table fails the test. The registry is the argument each case passes: the collector
has no other source of ids.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import usage_status as us

SENTINEL = "sk-test-SENTINEL-0000"
NOW = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)

REGISTRY = {
    "deepseek": {"base_url": "https://api.deepseek.com/", "api_key_env": "DEEPSEEK_API_KEY"},
    "ollamacloud": {"base_url": "https://ollama.com/v1", "api_key_env": "OLLAMA_API_KEY"},
    "managedvision": {"base_url": "http://100.104.11.4:9041/engines/translator/v1", "api_key_env": "MANAGED_VISION_API_KEY"},
    "anthropic": {"base_url": "https://api.anthropic.com", "api_key_env": "ANT_API_KEY"},
    "opencodego": {"base_url": "https://opencode.ai/zen/go/v1", "api_key_env": "GO_API_KEY"},
    "opencodego2": {"base_url": "https://opencode.ai/zen/go/v1", "api_key_env": "GO2_API_KEY"},
    "opencodego3": {"base_url": "https://opencode.ai/zen/go/v1", "api_key_env": "GO3_API_KEY"},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta", "api_key_env": "GEMINI_API_KEY"},
}
ADAPTER_HOSTS = {a[2] for a in us._ADAPTERS}


def go_body(rolling=10, weekly=48, monthly=71, **over):
    usage = {"rolling": {"status": "ok", "percent": rolling, "resetsAt": "2026-12-14T17:02:00.000Z"},
             "weekly": {"status": "ok", "percent": weekly, "resetsAt": "2026-12-21T00:00:00.000Z"},
             "monthly": {"status": "ok", "percent": monthly, "resetsAt": "2027-01-02T23:27:33.000Z"}}
    usage.update(over)
    return {"usage": usage}


OLLAMA_OLD = {"included": {"session": {"remaining_percent": 90.46, "resets_at": "2026-12-14T16:00:00Z"},
                           "weekly": {"remaining_percent": 38, "resets_at": "2026-12-21T00:00:00Z"}},
              "purchased": {"balance_usd": 0}, "email": "x@y"}
DEEPSEEK = {"is_available": True, "balance_infos": [
    {"currency": "USD", "total_balance": "13.47", "granted_balance": "0.00", "topped_up_balance": "13.47"}]}


class World:
    """The mock providers: per-key-name answers, every request recorded."""

    def __init__(self, monkeypatch, *, keys=None):
        self.asked: list[str] = []
        self.requests: list[httpx.Request] = []
        self.answers: dict = {}    # key name -> (status, json body | bytes | exception | callable)
        self.keys = keys
        self.delay = 0.0

        def read_secret(name):
            self.asked.append(name)
            if self.keys is not None and name not in self.keys:
                return None
            return f"{SENTINEL}-{name}"
        import core.ai_router
        monkeypatch.setattr(core.ai_router, "_read_secret", read_secret)
        self.transport = httpx.MockTransport(self.handle)

    async def handle(self, request: httpx.Request):
        self.requests.append(request)
        assert request.url.host in ADAPTER_HOSTS, f"request to a host outside the adapter table: {request.url.host}"
        if self.delay:
            await asyncio.sleep(self.delay)
        name = request.headers["authorization"].removeprefix(f"Bearer {SENTINEL}-")
        status, body = self.answers.get(name, (None, None))
        if status is None:
            kind = "ollama" if name.startswith("OLLAMA") else "deepseek" if name.startswith("DEEPSEEK") else "go"
            status, body = 200, {"go": go_body(), "ollama": OLLAMA_OLD, "deepseek": DEEPSEEK}[kind]
        if isinstance(body, BaseException):
            raise body
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        if status in (301, 302):
            return httpx.Response(status, headers={"location": "https://evil.example/"})
        return httpx.Response(status, json=body)

    def collect(self, registry=REGISTRY, now=NOW):
        return asyncio.run(us.collect(registry, transport=self.transport, now=now))

    def hosts(self):
        return [r.url.host for r in self.requests]


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("AITELIER_OWNER_TZ", "Europe/Paris")
    monkeypatch.setattr(us, "_SNAPSHOT", dict(us._EMPTY))
    return World(monkeypatch)


def by_id(snap):
    return {p["id"]: p for p in snap["providers"]}


VERCEL = {"base_url": "https://ai-gateway.vercel.sh/v1", "api_key_env": "VERCEL_API_KEY"}


def test_vercel_credits_and_token_pass_use_existing_panel_fields(world):
    world.answers["VERCEL_API_KEY"] = (200, {
        "balance": "2.75",
        "total_used": "12.25",
        "token_pass": {
            "granted": "150",
            "remaining": "30",
            "resets_at": "2027-01-02T00:00:00Z",
            "window": {"limit": "10", "used": "2.5", "resets_at": "2026-12-14T17:02:00Z"},
        },
    })
    snap = world.collect({"vercel": VERCEL})
    assert world.asked == ["VERCEL_API_KEY"]
    request, = world.requests
    assert (request.method, str(request.url)) == ("GET", "https://ai-gateway.vercel.sh/v1/credits")
    assert request.headers["authorization"] == f"Bearer {SENTINEL}-VERCEL_API_KEY"
    assert by_id(snap)["vercel"] == {
        "id": "vercel", "kind": "vercel", "label": "Vercel",
        "status": "ok", "reason": None, "available": None,
        "balances": [{"currency": "USD", "total": "2.75", "granted": None, "topped_up": None}],
        "windows": [
            {"name": "5h", "used_percent": 25.0, "resets_at": "2026-12-14T17:02:00Z"},
            {"name": "monthly", "used_percent": 80.0, "resets_at": "2027-01-02T00:00:00Z"},
        ],
    }
    assert "余额 $2.75" in snap["lines_zh"][0]


def test_vercel_balance_only_and_invalid_amounts(world):
    world.answers["VERCEL_API_KEY"] = (200, {"balance": "0", "token_pass": None})
    p = by_id(world.collect({"vercel": VERCEL}))["vercel"]
    assert p["status"] == "ok" and p["balances"][0]["total"] == "0" and p["windows"] == []

    world.answers["VERCEL_API_KEY"] = (200, {"balance": "1e-100000000", "token_pass": {"granted": "0"}})
    p = by_id(world.collect({"vercel": VERCEL}))["vercel"]
    assert (p["status"], p["reason"], p["balances"]) == ("unavailable", "shape", [])


def test_vercel_does_not_read_keys_for_another_host_or_key_family(world):
    snap = by_id(world.collect({
        "impostor": {**VERCEL, "base_url": "https://ai-gateway.vercel.sh.example.com/v1"},
        "mismatch": {**VERCEL, "api_key_env": "DEEPSEEK_API_KEY"},
    }))
    assert snap["impostor"]["status"] == "not_queried"
    assert snap["mismatch"]["status"] == "config_mismatch"
    assert not world.asked and not world.requests


# ── T1-T8: adapters and statuses ────────────────────────────────────────────

def test_t1_go_windows_and_ordering(world):
    snap = world.collect()
    go = by_id(snap)["opencodego2"]
    assert go["kind"] == "go" and go["status"] == "ok" and go["label"] == "Go 账号2"
    assert go["windows"] == [
        {"name": "5h", "used_percent": 10.0, "resets_at": "2026-12-14T17:02:00Z"},
        {"name": "weekly", "used_percent": 48.0, "resets_at": "2026-12-21T00:00:00Z"},
        {"name": "monthly", "used_percent": 71.0, "resets_at": "2027-01-02T23:27:33Z"}]
    # adapter order (Ollama, Go, DeepSeek), accounts ascending, the unqueried last by id
    assert [p["id"] for p in snap["providers"]] == ["ollamacloud", "opencodego", "opencodego2", "opencodego3",
                                                     "deepseek", "anthropic", "gemini", "managedvision"]
    assert by_id(snap)["opencodego"]["label"] == "Go 账号1"
    assert json.dumps(snap)   # JSON-native values only, no default=


def test_t2_missing_fields_are_unknown_never_zero(world):
    world.answers["GO_API_KEY"] = (200, {"usage": {"rolling": {"status": "ok", "percent": 0},
                                                    "weekly": {"status": "ok", "resetsAt": "2026-12-21T00:00:00Z"}}})
    snap = world.collect()
    w = {x["name"]: x for x in by_id(snap)["opencodego"]["windows"]}
    assert w["5h"] == {"name": "5h", "used_percent": 0.0, "resets_at": None}
    assert w["weekly"]["used_percent"] is None
    line = next(l for l in snap["lines_zh"] if l.startswith("Go 账号1"))
    assert "本周 未知" in line and "本周 0%" not in line


def test_t3_one_account_failing_leaves_the_others(world):
    world.answers["GO2_API_KEY"] = (401, {"error": "bad"})
    snap = world.collect()
    assert by_id(snap)["opencodego2"]["status"] == "unavailable"
    assert by_id(snap)["opencodego2"]["reason"] == "http_401"
    assert by_id(snap)["opencodego"]["status"] == "ok" and by_id(snap)["opencodego3"]["status"] == "ok"
    assert "Go 账号2：查询失败（密钥无效或套餐过期）" in snap["lines_zh"]
    assert "Go 账号2 读不到" in snap["summary_zh"]


def test_t4_ollama_old_plan_remaining_becomes_used(world):
    snap = world.collect()
    o = by_id(snap)["ollamacloud"]
    assert o["label"] == "Ollama"
    assert [(w["name"], w["used_percent"]) for w in o["windows"]] == [("5h", 9.5), ("weekly", 62.0)]
    assert o["balances"] == [{"currency": "USD", "total": "0", "granted": None, "topped_up": None}]
    assert "x@y" not in json.dumps(snap)


def test_t5_ollama_new_plan_usd_pool(world):
    world.answers["OLLAMA_API_KEY"] = (200, {"included": {"balance_usd": 4.5, "allowance_usd": 20,
                                                          "period": {"from": "2026-12-01T00:00:00Z", "until": "2027-01-01T00:00:00Z"}},
                                             "purchased": {"balance_usd": 1.25}})
    o = by_id(world.collect())["ollamacloud"]
    assert o["windows"] == [{"name": "monthly", "used_percent": 77.5, "resets_at": "2027-01-01T00:00:00Z"}]
    assert o["balances"][0]["total"] == "1.25"
    world.answers["OLLAMA_API_KEY"] = (200, {"included": {"balance_usd": 4.5, "allowance_usd": 0, "period": {}}})
    o = by_id(world.collect())["ollamacloud"]
    assert o["status"] == "ok" and o["windows"][0]["used_percent"] is None


def test_t6_deepseek_balances_and_unavailable(world):
    world.answers["DEEPSEEK_API_KEY"] = (200, {"is_available": False, "balance_infos": [
        {"currency": "CNY", "total_balance": "45.20", "granted_balance": "0.00", "topped_up_balance": "45.20"},
        {"currency": "USD", "total_balance": "1.00", "granted_balance": "1.00", "topped_up_balance": "0.00"}]})
    snap = world.collect()
    d = by_id(snap)["deepseek"]
    assert d["available"] is False and [b["total"] for b in d["balances"]] == ["45.20", "1.00"]
    assert "DeepSeek：余额 ¥45.20，余额 $1.00，不可用" in snap["lines_zh"]
    assert "DeepSeek 余额不可用，付费兜底失效" in snap["summary_zh"]
    assert "https://api.deepseek.com/user/balance" in [str(r.url) for r in world.requests]


def test_t7_t21_unrecognised_entries_never_get_a_key(world):
    registry = {**REGISTRY,
                "ark": {"base_url": "https://ark.cn-beijing.volces.com/api/coding/v3", "api_key_env": "ARK_API_KEY"},
                "newvendor": {"base_url": "https://api.newvendor.example/v1", "api_key_env": "NEWVENDOR_API_KEY"}}
    snap = world.collect(registry)
    for pid in ("anthropic", "managedvision", "gemini", "ark", "newvendor"):
        p = by_id(snap)[pid]
        assert (p["status"], p["reason"], p["kind"]) == ("not_queried", "no_quota_api", None)
    for name in ("ANT_API_KEY", "MANAGED_VISION_API_KEY", "GEMINI_API_KEY", "ARK_API_KEY", "NEWVENDOR_API_KEY"):
        assert name not in world.asked
    assert set(world.hosts()) <= ADAPTER_HOSTS
    assert snap["lines_zh"][-1].startswith("未查询（没有额度接口）：anthropic、")
    assert "anthropic" not in snap["summary_zh"]


def test_t8_no_key_sends_nothing(world):
    world.keys = {"GO_API_KEY"}
    snap = world.collect()
    assert by_id(snap)["ollamacloud"]["status"] == "no_key"
    assert by_id(snap)["opencodego"]["status"] == "ok"
    assert world.hosts() == ["opencode.ai"]
    assert "Ollama：没有密钥" in snap["lines_zh"]


# ── T9-T11: only the poll asks; parallel; nothing leaks ──────────────────────

def test_t9_reads_never_reach_a_provider(world, monkeypatch):
    from api import usage_routers
    app = FastAPI()
    app.include_router(usage_routers.router)
    app.state._test_mode = True
    with TestClient(app) as client:
        before = client.get("/api/usage/status").json()
        assert before["checked_at"] is None and before["summary_zh"] == "额度尚未检查，几分钟后再问。"
        for _ in range(20):
            client.get("/api/usage/status")
            client.post("/api/usage/status")
        assert world.requests == []
        asyncio.run(us.poll(None, transport=world.transport, registry=REGISTRY))
        per_poll = len(world.requests)
        assert per_poll == 5    # one per recognised entry
        after = client.get("/api/usage/status")
        assert after.json()["checked_at"] is not None
        assert after.headers["cache-control"] == "private, no-store"
        for _ in range(20):
            client.get("/api/usage/status")
        assert len(world.requests) == per_poll


def test_t10_a_timeout_costs_one_timeout_not_the_sum(world):
    world.answers["GO2_API_KEY"] = (200, httpx.ReadTimeout("slow"))
    world.answers["DEEPSEEK_API_KEY"] = (200, httpx.ConnectError("refused"))
    world.delay = 0.3
    start = time.monotonic()
    snap = world.collect()
    assert time.monotonic() - start < 0.3 * 3
    assert by_id(snap)["opencodego2"]["reason"] == "timeout"
    assert by_id(snap)["deepseek"]["reason"] == "network"
    assert by_id(snap)["opencodego"]["status"] == "ok"


def test_t11_no_key_material_anywhere(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.answers["GO2_API_KEY"] = (200, httpx.ReadTimeout("slow"))
    world.answers["GO3_API_KEY"] = (200, httpx.ConnectError("refused"))
    world.answers["OLLAMA_API_KEY"] = (200, {**OLLAMA_OLD, "email": "x@y"})
    snap = world.collect()
    text = json.dumps(snap, ensure_ascii=False) + "\n".join(snap["lines_zh"]) + caplog.text
    for bad in ("SENTINEL", "Bearer", "_API_KEY", "x@y"):
        assert bad not in text, bad
    subject, body = us._alert_text([(by_id(snap)["opencodego"], by_id(snap)["opencodego"]["windows"][0])], NOW, "Europe/Paris")
    assert "SENTINEL" not in subject + body and "_API_KEY" not in subject + body


# ── T17-T18: changed config and hostile answers ─────────────────────────────

@pytest.mark.parametrize("base_url", [
    "http://opencode.ai/zen/go/v1", "https://opencode.ai.evil.tld/zen/go/v1", "https://opencode.ai@evil.tld/zen/go/",
    "https://user@opencode.ai/zen/go/v1", "https://opencode.ai:8443/zen/go/v1", "https://opencode.ai/zen/v1", [], None])
def test_t17_changed_base_url_is_not_queried(world, base_url):
    registry = {**REGISTRY, "opencodego": {"base_url": base_url, "api_key_env": "GO_API_KEY"}}
    snap = world.collect(registry)
    assert by_id(snap)["opencodego"]["status"] == "not_queried"
    assert "GO_API_KEY" not in world.asked
    assert by_id(snap)["opencodego2"]["status"] == "ok"
    assert set(world.hosts()) <= ADAPTER_HOSTS


@pytest.mark.parametrize("entry,key_env", [("deepseek", "GO_API_KEY"), ("opencodego", "../etc/passwd"),
                                           ("opencodego", "OLLAMA_API_KEY"), ("opencodego", 123), ("opencodego", None)])
def test_t17_key_outside_the_family_is_config_mismatch(world, entry, key_env):
    registry = {**REGISTRY, entry: {**REGISTRY[entry], "api_key_env": key_env}}
    snap = world.collect(registry)
    assert by_id(snap)[entry]["status"] == "config_mismatch"
    if isinstance(key_env, str):
        # only the entry that legitimately owns that key name asked for it
        assert world.asked.count(key_env) == sum(1 for k, v in REGISTRY.items() if k != entry and v["api_key_env"] == key_env)
    family = {"go": "GO", "ollama": "OLLAMA", "deepseek": "DEEPSEEK"}
    for r in world.requests:
        name = r.headers["authorization"].removeprefix(f"Bearer {SENTINEL}-")
        kind = next(a[0] for a in us._ADAPTERS if a[2] == r.url.host)
        assert name.startswith(family[kind]), (name, r.url.host)
    assert len(world.requests) == 4
    assert "Ollama" in [p["label"] for p in snap["providers"]]


@pytest.mark.parametrize("body,check", [
    (go_body(weekly=-5), lambda p: p["windows"][1]["used_percent"] is None),
    (go_body(weekly=5000), lambda p: p["windows"][1]["used_percent"] is None),
    (go_body(weekly=101), lambda p: p["windows"][1]["used_percent"] == 101.0),
    (go_body(weekly={"x": 1}), lambda p: p["windows"][1]["used_percent"] is None),
    ({"usage": {"rolling": {"percent": 3, "resetsAt": "<script>"}}}, lambda p: p["windows"][0]["resets_at"] is None),
    ({"usage": {"rolling": {"percent": 3, "resetsAt": "2026-12-14T17:02:00"}}}, lambda p: p["windows"][0]["resets_at"] is None),
])
def test_t18_hostile_go_values(world, body, check):
    world.answers["GO_API_KEY"] = (200, body)
    assert check(by_id(world.collect())["opencodego"])


def test_t18_infinite_percent(world):
    for number in (b"1e999", b"NaN", b"Infinity"):
        world.answers["GO_API_KEY"] = (200, b'{"usage":{"weekly":{"percent":' + number + b',"resetsAt":"2026-12-21T00:00:00Z"}}}')
        assert by_id(world.collect())["opencodego"]["windows"] == [
            {"name": "weekly", "used_percent": None, "resets_at": "2026-12-21T00:00:00Z"}]


def test_t18_hostile_bodies(world):
    world.answers["DEEPSEEK_API_KEY"] = (200, {"is_available": "yes", "balance_infos": [
        {"currency": "<b>", "total_balance": "1"}, {"currency": "USD", "total_balance": "Infinity"},
        {"currency": "CNY", "total_balance": "1E+999999"}]})
    world.answers["GO_API_KEY"] = (200, b"x" * (70 * 1024))
    world.answers["GO2_API_KEY"] = (302, None)
    world.answers["GO3_API_KEY"] = (200, b"<html>not json</html>")
    world.answers["OLLAMA_API_KEY"] = (200, {"included": {"session": {"remaining_percent": "38"}}, "purchased": {"balance_usd": "5"}})
    snap = world.collect()
    d = by_id(snap)["deepseek"]
    assert d["available"] is None and [b["currency"] for b in d["balances"]] == ["USD", "CNY"]
    assert [b["total"] for b in d["balances"]] == [None, None]
    assert by_id(snap)["opencodego"]["reason"] == "shape"
    assert by_id(snap)["opencodego2"]["reason"] == "http_3xx"
    assert by_id(snap)["opencodego3"]["reason"] == "shape"
    o = by_id(snap)["ollamacloud"]
    assert o["windows"][0]["used_percent"] is None and o["balances"][0]["total"] is None
    assert [h for h in world.hosts() if h == "evil.example"] == []


# ── T20: the registry decides the entries, without code changes ─────────────

def test_t20_new_accounts_appear_and_vanish(world, caplog):
    first = world.collect()
    assert len(first["providers"]) == len(REGISTRY)
    grown = {**REGISTRY,
             "opencodego4": {"base_url": "https://opencode.ai/zen/go/v1", "api_key_env": "GO4_API_KEY"},
             "deepseek2": {"base_url": "https://api.deepseek.com/", "api_key_env": "DEEPSEEK2_API_KEY"}}
    world.requests.clear()
    second = world.collect(grown)
    assert by_id(second)["opencodego4"]["label"] == "Go 账号4" and by_id(second)["opencodego4"]["status"] == "ok"
    assert {by_id(second)["deepseek"]["label"], by_id(second)["deepseek2"]["label"]} == {"DeepSeek 账号1", "DeepSeek 账号2"}
    assert f"Bearer {SENTINEL}-GO4_API_KEY" in [r.headers["authorization"] for r in world.requests]
    third = world.collect({k: v for k, v in grown.items() if k != "opencodego4"})
    assert "opencodego4" not in by_id(third)
    clash = world.collect({**REGISTRY, "opencodego1": {"base_url": "https://opencode.ai/zen/go/v1", "api_key_env": "GO1_API_KEY"}})
    assert by_id(clash)["opencodego"]["label"] == "Go opencodego" and by_id(clash)["opencodego1"]["label"] == "Go opencodego1"
    caplog.set_level(logging.INFO, logger="aitelier.usage_status")
    bad = world.collect({**REGISTRY, "../x": REGISTRY["opencodego"], "a" * 33: REGISTRY["opencodego"]})
    assert "../x" not in by_id(bad) and "a" * 33 not in by_id(bad)
    assert "skipped invalid entry" in caplog.text and "../x" not in caplog.text


def test_shared_key_is_requested_once(world):
    registry = {**REGISTRY, "opencodego_alias": {"base_url": "https://opencode.ai/zen/go/v1", "api_key_env": "GO_API_KEY"}}
    snap = world.collect(registry)
    auth = [r.headers["authorization"] for r in world.requests]
    assert auth.count(f"Bearer {SENTINEL}-GO_API_KEY") == 1
    assert by_id(snap)["opencodego_alias"]["status"] == "ok"


# ── T15: the text ───────────────────────────────────────────────────────────

def test_t15_summary_rules(world):
    snap = world.collect()
    assert snap["summary_zh"] == "总括：各窗口都在 80% 以下，最高是 Go 账号1 本月 71%。"
    world.answers["GO2_API_KEY"] = (200, go_body(weekly=83))
    world.answers["GO3_API_KEY"] = (200, go_body(monthly=100))
    snap = world.collect()
    # the tightest window first, its reset time in the owner's zone; the others counted
    assert snap["summary_zh"].startswith("总括：最紧的是 Go 账号3 本月 100%，01/03重置；另有 1 个窗口超过 80%")
    line = next(l for l in snap["lines_zh"] if l.startswith("Go 账号2"))
    assert "本周 83%（偏高，周一 01:00重置）" in line
    assert "本月 100%（用完，01/03重置）" in next(l for l in snap["lines_zh"] if l.startswith("Go 账号3"))
    # nothing readable
    world.keys = set()
    snap = world.collect()
    assert snap["summary_zh"].startswith("总括：没有读到任何百分比；Ollama、Go 账号1、Go 账号2等 5 个 读不到")
    assert "总体" not in snap["summary_zh"]


def test_t15_lengths(world):
    many = {**REGISTRY, **{f"opencodego{n}": {"base_url": "https://opencode.ai/zen/go/v1", "api_key_env": f"GO{n}_API_KEY"}
                           for n in range(4, 9)},
            **{f"vendor{n}": {"base_url": f"https://v{n}.example/v1", "api_key_env": "X"} for n in range(12)}}
    world.keys = {"GO_API_KEY"}
    snap = world.collect(many)
    assert len(snap["summary_zh"]) <= 90
    assert len(snap["lines_zh"][-1]) <= 50 and "等" in snap["lines_zh"][-1]


# ── T12: alerts ─────────────────────────────────────────────────────────────

@pytest.fixture
def alert_db(tmp_path, state_db_copy):
    from core.drivers import DriverRegistry
    from core.state_database import StateDatabase
    from core.state_steward import steward_project
    from tests.support import state_template
    db = StateDatabase(state_db_copy(state_template.state_registry_dsh, tmp_path / "state.sqlite"))
    reg = DriverRegistry(db, "usage-status-test-pepper-" * 3)
    reg.seed("usage-status-test-cli-token")
    reg.register("drv-steward", "Steward", actor="driver:owner-cli",
                 capabilities={"role": "steward", "project_id": steward_project()})
    with db.get_connection() as conn:
        conn.execute("INSERT INTO dsh_drivers(project_id,driver_id,enabled,phase,provider,model,session_id,updated_at) "
                     "VALUES(?,?,1,'running','aitelier','','session-steward','t')", (steward_project(), "drv-steward"))
        conn.commit()
    return db


def notes(db):
    with db.get_connection() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT m.subject, m.body FROM driver_inbox_messages m JOIN driver_inbox_deliveries d USING(message_id) "
            "WHERE d.target_driver_id='drv-steward' ORDER BY d.seq")]


def poll(world, db, registry=REGISTRY):
    asyncio.run(us.poll(db, transport=world.transport, registry=registry))


def test_t12_alert_once_per_reset_period(world, alert_db, monkeypatch):
    world.answers["GO2_API_KEY"] = (200, go_body(weekly=81))
    poll(world, alert_db)
    sent = notes(alert_db)
    assert len(sent) == 1 and sent[0][0] == "额度提醒：Go 账号2 本周已用 81%"
    assert "Go 账号2：本周已用 81%" in sent[0][1] and "usage_status" in sent[0][1]
    poll(world, alert_db)
    assert len(notes(alert_db)) == 1, "same period: no second alert"
    # a new collector instance (a restart) on the same database: still none
    us._SNAPSHOT = dict(us._EMPTY)
    poll(world, alert_db)
    assert len(notes(alert_db)) == 1
    # reset only 10 minutes later: jitter, not a new period
    late = go_body(weekly=81)
    late["usage"]["weekly"]["resetsAt"] = "2026-12-21T00:10:00Z"
    world.answers["GO2_API_KEY"] = (200, late)
    poll(world, alert_db)
    assert len(notes(alert_db)) == 1
    # a later reset reported before the one told has passed (a sliding window): still none
    nxt = go_body(weekly=81)
    nxt["usage"]["weekly"]["resetsAt"] = "2026-12-28T00:00:00Z"
    world.answers["GO2_API_KEY"] = (200, nxt)
    monkeypatch.setattr(us, "_now", lambda: datetime(2026, 12, 20, 23, 0, tzinfo=timezone.utc))
    poll(world, alert_db)
    assert len(notes(alert_db)) == 1, "the told reset has not passed yet"
    # the next week, once the told reset has passed: alerts again
    monkeypatch.setattr(us, "_now", lambda: datetime(2026, 12, 21, 0, 15, tzinfo=timezone.utc))
    poll(world, alert_db)
    assert len(notes(alert_db)) == 2


def test_t12_new_account_5h_and_merged(world, alert_db):
    registry = {**REGISTRY, "opencodego4": {"base_url": "https://opencode.ai/zen/go/v1", "api_key_env": "GO4_API_KEY"}}
    world.answers["GO4_API_KEY"] = (200, go_body(rolling=95, weekly=81))
    no_reset = go_body(weekly=90)
    no_reset["usage"]["rolling"] = {"status": "ok", "percent": 99}    # no resetsAt (before first use)
    world.answers["GO_API_KEY"] = (200, no_reset)
    poll(world, alert_db, registry)
    sent = notes(alert_db)
    assert len(sent) == 1, "one notice per poll"
    body = sent[0][1]
    assert "Go 账号4：本周已用 81%" in body and "Go 账号1：本周已用 90%" in body
    assert "5小时" not in body, "5h windows are shown, never alerted"
    with alert_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_alerts_sent").fetchone()[0] == 2


def test_t12_no_steward_retries_next_poll(world, alert_db):
    from core.state_steward import steward_project
    with alert_db.get_connection() as conn:
        conn.execute("DELETE FROM dsh_drivers WHERE project_id=?", (steward_project(),))
        conn.commit()
    world.answers["GO2_API_KEY"] = (200, go_body(weekly=81))
    poll(world, alert_db)
    with alert_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_alerts_sent").fetchone()[0] == 0
        conn.execute("INSERT INTO dsh_drivers(project_id,driver_id,enabled,phase,provider,model,session_id,updated_at) "
                     "VALUES(?,?,1,'running','aitelier','','session-steward','t')", (steward_project(), "drv-steward"))
        conn.commit()
    poll(world, alert_db)
    assert len(notes(alert_db)) == 1


def test_t12_guard_refusal_sends_the_fixed_text(world, alert_db, monkeypatch):
    import core.driver_inbox as inbox
    from core.state_graph import StateGraphError
    real, calls = inbox.deliver_notice, []

    def refusing(conn, message):
        calls.append(message["body"])
        if len(calls) == 1:
            raise StateGraphError("invalid_request: credential")
        return real(conn, message)
    monkeypatch.setattr(inbox, "deliver_notice", refusing)
    world.answers["GO2_API_KEY"] = (200, go_body(weekly=81))
    poll(world, alert_db)
    assert notes(alert_db)[0][1] == us._FALLBACK_ALERT
    with alert_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_alerts_sent").fetchone()[0] == 1


# ── T13: who may read ───────────────────────────────────────────────────────

def test_t13_readers_only(tmp_path, state_db_copy, monkeypatch):
    from api import authz, usage_routers
    from core.drivers import DriverRegistry
    from core.state_database import StateDatabase
    from tests.support import state_template
    db = StateDatabase(state_db_copy(state_template.state_registry, tmp_path / "state.sqlite"))
    reg = DriverRegistry(db, "usage-status-test-pepper-" * 3)
    reg.seed("usage-status-test-cli-token")
    director = reg.register("drv-director", "Director", actor="driver:owner-cli")["token"]
    steward = reg.register("drv-steward", "Steward", actor="driver:owner-cli",
                           capabilities={"role": "steward", "project_id": "aitelier-home"})["token"]
    monkeypatch.setattr(authz, "driver_registry", lambda: reg)
    monkeypatch.setattr(authz, "gate_enabled", lambda: True)
    email = {"value": None}
    monkeypatch.setattr(authz.cf_access, "email_from_request_headers", lambda *a: email["value"])
    monkeypatch.setattr(authz, "WRITERS", {"owner@example.test"})
    app = FastAPI()
    app.include_router(usage_routers.router)
    assert any(d.call is authz.require_reader for d in usage_routers.router.routes[0].dependant.dependencies)
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/api/usage/status").status_code == 403
        for token in (director, steward):
            r = client.get("/api/usage/status", headers={"X-AItelier-Driver-Token": token})
            assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
        email["value"] = "owner@example.test"
        assert client.get("/api/usage/status").status_code == 200


# ── T19: the poll job is mounted on the scheduler once ──────────────────────

def test_t19_scheduler_mount(monkeypatch):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    import core.scheduler as sc

    def ids():
        s = AsyncIOScheduler()
        sc._add_scheduler_job(s, {"scheduler_type": "interval", "scheduler_interval": 5})
        return s, [j.id for j in s.get_jobs()]

    async def run():
        s, got = ids()
        assert got.count("usage_status_poll") == 1
        job = s.get_job("usage_status_poll")
        assert job.max_instances == 1 and job.trigger.interval == timedelta(seconds=300)
        s.start(paused=True)
        sc.reschedule_scheduler(s, {"scheduler_type": "interval", "scheduler_interval": 5})
        assert [j.id for j in s.get_jobs()].count("usage_status_poll") == 1
        s.shutdown(wait=False)
    asyncio.run(run())
