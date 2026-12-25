"""Tokens per day (core.token_usage): what a call adds, and what the averages divide by."""
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core import datadir, token_usage


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AITELIER_HOME", str(tmp_path))
    monkeypatch.setenv("AITELIER_OWNER_TZ", "Europe/Paris")
    return tmp_path


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def call(when, prompt, completion=0, hit=None, miss=None):
    token_usage.record({"prompt_tokens": prompt, "completion_tokens": completion,
                        "cache_hit_tokens": hit, "cache_miss_tokens": miss}, now=at(when))


def test_nothing_recorded_is_none():
    assert token_usage.summary() is None


def test_calls_of_one_owner_day_add_up():
    call("2026-12-24T23:30:00", 100, 10, 80, 20)    # already the 25th in Paris
    call("2026-12-25T10:00:00", 300, 5, 0, 300)
    s = token_usage.summary(now=at("2026-12-25T12:00:00"))
    assert s["today"] == {"input": 400, "output": 15, "cache_ratio": 0.2}
    assert s["month"] == s["today"]
    # The record started today: no day and no month has finished.
    assert (s["daily_avg"], s["monthly_avg"], s["days"], s["months"]) == (None, None, 0, 0)


def test_a_provider_silent_about_caching_stays_out_of_the_ratio():
    call("2026-12-25T10:00:00", 1000)
    assert token_usage.summary(now=at("2026-12-25T12:00:00"))["today"]["cache_ratio"] is None
    call("2026-12-25T10:00:00", 100, 0, 90, 10)
    assert token_usage.summary(now=at("2026-12-25T12:00:00"))["today"] == {
        "input": 1100, "output": 0, "cache_ratio": 0.9}


def test_the_daily_average_counts_idle_days_and_leaves_today_out():
    call("2026-12-21T10:00:00", 400, 40)
    call("2026-12-25T10:00:00", 9999, 9999)
    s = token_usage.summary(now=at("2026-12-25T12:00:00"))
    assert s["days"] == 4 and s["daily_avg"]["input"] == 100 and s["daily_avg"]["output"] == 10


def test_the_daily_average_covers_the_last_thirty_days_only():
    call("2026-11-24T10:00:00", 900_000)            # 31 days before
    call("2026-11-25T10:00:00", 300)                # 30 days before
    s = token_usage.summary(now=at("2026-12-25T12:00:00"))
    assert s["days"] == 30 and s["daily_avg"]["input"] == 10


def test_the_monthly_average_takes_whole_months_only():
    call("2026-09-15T10:00:00", 5000)               # the record starts mid-month: not a whole one
    call("2026-10-02T10:00:00", 100)
    call("2026-11-30T10:00:00", 300)
    call("2026-12-25T10:00:00", 9999)
    s = token_usage.summary(now=at("2026-12-25T12:00:00"))
    assert s["months"] == 2 and s["monthly_avg"]["input"] == 200


def test_a_record_starting_on_the_first_has_that_month_whole_across_a_new_year():
    call("2026-11-01T10:00:00", 100)
    call("2026-12-31T10:00:00", 500)
    s = token_usage.summary(now=at("2027-01-02T12:00:00"))
    assert s["months"] == 2 and s["monthly_avg"]["input"] == 300


def test_backfilled_rows_count_with_live_ones():
    call("2026-12-25T10:00:00", 100)
    with sqlite3.connect(datadir.token_usage_db_path()) as conn:
        conn.execute("INSERT INTO token_usage_daily VALUES ('2026-12-25','backfill','x',1,50,0,0,0)")
    assert token_usage.summary(now=at("2026-12-25T12:00:00"))["today"]["input"] == 150


def test_a_broken_ledger_costs_neither_the_call_nor_the_panel(home):
    datadir.token_usage_db_path().write_bytes(b"not a database" * 100)
    call("2026-12-25T10:00:00", 100)
    assert token_usage.summary() is None


def test_the_gateway_records_each_completion(monkeypatch):
    from core import ai_router
    monkeypatch.setattr(ai_router.AIGateway, "_call_llm", lambda self, *a, **kw: SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=70, completion_tokens=7, prompt_cache_hit_tokens=60,
                              prompt_cache_miss_tokens=10)))
    gateway = ai_router.AIGateway("deepseek/deepseek-flash")
    gateway._complete_prebuilt({"messages": [{"role": "user", "content": "x"}]})
    gateway._complete_prebuilt({"messages": [{"role": "user", "content": "x"}]})
    assert token_usage.summary()["today"] == {"input": 140, "output": 14, "cache_ratio": round(120 / 140, 4)}
