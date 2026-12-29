"""How much each model provider account has used, and when it resets (usage_status).

Design: artifacts/aitelier/usage-status-20261120/design-usage-status.md (r3, owner
decisions 2026-11-20; drivers may read it too, owner 2026-12-14).

- The ENTRIES come from the provider registry (`core.model_registry._providers()`, re-read
  on every poll): whatever accounts it lists are read, a new one needs no code change.
- The OUTBOUND targets come only from `_ADAPTERS` below: an entry is recognised by its
  base_url (https, exact host, path prefix) and its key name must fit the kind's family,
  so a key is only ever sent to its own kind's fixed URL. An entry no adapter recognises is
  listed as not queried: its key is never read and nothing is sent.
- Only the poll job (`poll`, every 300 s on the main scheduler) talks to providers; the
  API and the tools read `snapshot()`, the last complete result.
- Nothing from a provider leaves an adapter except the whitelisted fields (percent, reset
  time, balances); no key, no raw body, no exception text is kept or logged.
- A weekly or monthly window at 80% or more is told to the steward once per reset period:
  again only after the reset time told last has passed and a later one is reported
  (`usage_alerts_sent` dedupe, delivered in the same transaction). 5h windows reset within
  hours and the routes fail over on their own, so they are shown, never alerted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("aitelier.usage_status")

# kind, display name, https host (exact), base_url path prefix, key-name family (fullmatch), outbound URL (fixed)
_ADAPTERS = (
    ("ollama", "Ollama", "ollama.com", "", r"OLLAMA[0-9]*_API_KEY", "https://ollama.com/api/balance"),
    ("go", "Go", "opencode.ai", "/zen/go/", r"GO[0-9]*_API_KEY", "https://opencode.ai/zen/go/v1/usage"),
    ("deepseek", "DeepSeek", "api.deepseek.com", "", r"DEEPSEEK[0-9]*_API_KEY", "https://api.deepseek.com/user/balance"),
    ("vercel", "Vercel", "ai-gateway.vercel.sh", "/v1", r"(?:VERCEL[0-9]*|AI_GATEWAY)_API_KEY",
     "https://ai-gateway.vercel.sh/v1/credits"),
)
_KIND_ORDER = {a[0]: i for i, a in enumerate(_ADAPTERS)}
_DISPLAY = {a[0]: a[1] for a in _ADAPTERS}

POLL_SECONDS = 300
ALERT_PERCENT = 80.0


def _now() -> datetime:
    return datetime.now(timezone.utc)
MAX_ENTRIES = 64
MAX_BODY = 64 * 1024
_TIMEOUT = 8.0
_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")   # core.model_registry._NAME_RE
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

_EMPTY = {"checked_at": None, "tz": None, "providers": [], "lines_zh": [],
          "summary_zh": "额度尚未检查，几分钟后再问。"}
_SNAPSHOT: dict = dict(_EMPTY)


def snapshot() -> dict:
    """The last complete snapshot (never triggers a provider request)."""
    return _SNAPSHOT


def owner_tz() -> str:
    from core.state_steward import default_tz
    return default_tz()


# ── recognising an entry ─────────────────────────────────────────────────────

def match_kind(base_url):
    """The adapter row that recognises `base_url`, or None."""
    if not isinstance(base_url, str):
        return None
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return None
    if port not in (None, 443):
        return None
    for row in _ADAPTERS:
        if parts.hostname == row[2] and parts.path.startswith(row[3]):
            return row
    return None


def _number(n):
    """Trailing account number of a registry id (opencodego3 -> 3), 1 when none."""
    m = re.search(r"([0-9]+)$", n)
    return int(m.group(1)) if m else 1


# ── sanitising what a provider says ──────────────────────────────────────────

def _pct(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        v = float(value)
    except (OverflowError, ValueError, InvalidOperation):
        return None
    if not math.isfinite(v) or v < 0 or v > 1000:
        return None
    return round(v, 1)


def _ts(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _money(value):
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            if len(value) > 40:
                return None
            d = Decimal(value)
        elif isinstance(value, int):
            d = Decimal(value)
        elif isinstance(value, Decimal):
            d = value
        else:
            return None
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d.as_tuple().exponent < -40 or d.copy_abs() > Decimal(10) ** 9:
        return None
    return format(d, "f")


def _num(value):
    """Ollama's amounts are JSON numbers: anything else (a string, a bool) counts as missing."""
    return value if isinstance(value, (int, Decimal)) and not isinstance(value, bool) else None


def _balance(currency, total, granted=None, topped_up=None):
    if not isinstance(currency, str) or not _CURRENCY_RE.match(currency):
        return None
    return {"currency": currency, "total": _money(total), "granted": _money(granted),
            "topped_up": _money(topped_up)}


# ── provider parsers (dict in, whitelisted fields out; None = shape) ──

def _parse_go(text):
    body = json.loads(text)
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return None
    windows = []
    for src, name in (("rolling", "5h"), ("weekly", "weekly"), ("monthly", "monthly")):
        w = usage.get(src)
        if isinstance(w, dict):
            windows.append({"name": name, "used_percent": _pct(w.get("percent")), "resets_at": _ts(w.get("resetsAt"))})
    if not windows:
        return None
    return {"windows": windows, "balances": [], "available": None}


def _parse_ollama(text):
    body = json.loads(text, parse_float=Decimal)
    included = body.get("included") if isinstance(body, dict) else None
    windows = []
    if isinstance(included, dict):
        for src, name in (("session", "5h"), ("weekly", "weekly")):
            w = included.get(src)
            if isinstance(w, dict):
                raw = w.get("remaining_percent")
                used = _pct(100 - float(raw)) if _pct(raw) is not None else None
                windows.append({"name": name, "used_percent": used, "resets_at": _ts(w.get("resets_at"))})
        if "allowance_usd" in included or "balance_usd" in included:
            allowance, balance = _money(_num(included.get("allowance_usd"))), _money(_num(included.get("balance_usd")))
            used = None
            if allowance is not None and balance is not None and Decimal(allowance) > 0:
                used = _pct(float(100 * (1 - Decimal(balance) / Decimal(allowance))))
            period = included.get("period")
            until = period.get("until") if isinstance(period, dict) else None
            windows.append({"name": "monthly", "used_percent": used, "resets_at": _ts(until)})
    balances = []
    purchased = body.get("purchased") if isinstance(body, dict) else None
    if isinstance(purchased, dict) and "balance_usd" in purchased:
        balances.append(_balance("USD", _num(purchased.get("balance_usd"))))
    if not windows and not balances:
        return None
    return {"windows": windows, "balances": [b for b in balances if b], "available": None}


def _parse_deepseek(text):
    body = json.loads(text)
    if not isinstance(body, dict) or not isinstance(body.get("balance_infos"), list):
        return None
    balances = []
    for info in body["balance_infos"][:8]:
        if isinstance(info, dict):
            b = _balance(info.get("currency"), info.get("total_balance"), info.get("granted_balance"),
                         info.get("topped_up_balance"))
            if b:
                balances.append(b)
    available = body.get("is_available")
    return {"windows": [], "balances": balances, "available": available if isinstance(available, bool) else None}


def _parse_vercel(text):
    body = json.loads(text, parse_float=Decimal)
    if not isinstance(body, dict):
        return None

    credit = _money(body.get("balance"))
    balances = [_balance("USD", credit)] if credit is not None else []
    token_pass = body.get("token_pass")
    windows = []
    if isinstance(token_pass, dict):
        rolling = token_pass.get("window")
        if isinstance(rolling, dict):
            window = _vercel_window("5h", rolling, "limit", "used")
            if window is not None:
                windows.append(window)
        window = _vercel_window("monthly", token_pass, "granted", "remaining")
        if window is not None:
            windows.append(window)
    if not windows and not balances:
        return None
    return {"windows": windows, "balances": balances, "available": None}


def _vercel_window(name, data, limit_key, amount_key):
    limit = _money(data.get(limit_key))
    if limit is None or Decimal(limit) <= 0:
        return None
    allowance = Decimal(limit)
    amount = _money(data.get(amount_key))
    used_percent = None
    if amount is not None:
        used = Decimal(amount)
        if amount_key == "remaining":
            used = allowance - used
        used_percent = _pct(100 * max(Decimal(0), used) / allowance)
    return {"name": name, "used_percent": used_percent, "resets_at": _ts(data.get("resets_at"))}


_PARSERS = {"go": _parse_go, "ollama": _parse_ollama, "deepseek": _parse_deepseek,
            "vercel": _parse_vercel}


def _http_reason(code: int) -> str:
    if 300 <= code < 400:
        return "http_3xx"
    if code in (401, 403, 404, 429):
        return f"http_{code}"
    if 400 <= code < 500:
        return "http_4xx"
    return "http_5xx"


async def _fetch(client: httpx.AsyncClient, kind: str, url: str, key: str, entry_id: str) -> dict:
    """One provider request. Returns {"status": ..., "reason": ..., fields} and never
    raises; nothing of the exception (its request carries the Authorization header) is kept."""
    try:
        async with client.stream("GET", url, headers={"Authorization": "Bearer " + key,
                                                      "Accept": "application/json"}) as r:
            code = r.status_code
            if code != 200:
                logger.info("usage_status: fetched %s %s", entry_id, code)
                return {"status": "unavailable", "reason": _http_reason(code)}
            chunks, size = [], 0
            async for chunk in r.aiter_bytes():
                size += len(chunk)
                if size > MAX_BODY:
                    logger.info("usage_status: fetched %s %s shape", entry_id, code)
                    return {"status": "unavailable", "reason": "shape"}
                chunks.append(chunk)
        logger.info("usage_status: fetched %s %s", entry_id, code)
        try:
            parsed = _PARSERS[kind](b"".join(chunks).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, TypeError, AttributeError, ArithmeticError):
            parsed = None
        if parsed is None:
            return {"status": "unavailable", "reason": "shape"}
        return {"status": "ok", "reason": None, **parsed}
    except httpx.TimeoutException:
        logger.info("usage_status: %s unavailable timeout", entry_id)
        return {"status": "unavailable", "reason": "timeout"}
    except httpx.HTTPError:
        logger.info("usage_status: %s unavailable network", entry_id)
        return {"status": "unavailable", "reason": "network"}
    except Exception as e:  # noqa: BLE001 - the class name only, never the text
        logger.warning("usage_status: %s unavailable internal %s", entry_id, type(e).__name__)
        return {"status": "unavailable", "reason": "internal"}


# ── one poll: registry -> entries -> requests -> snapshot ────────────────────

def _entries(registry: dict) -> list[dict]:
    """The registry's entries, classified; no secret read, no request."""
    out = []
    for n, (entry_id, cfg) in enumerate(registry.items()):
        if not isinstance(entry_id, str) or len(entry_id) > 32 or not _ID_RE.match(entry_id):
            logger.info("usage_status: skipped invalid entry")
            continue
        cfg = cfg if isinstance(cfg, dict) else {}
        row = match_kind(cfg.get("base_url"))
        e = {"id": entry_id, "kind": None, "key_env": None, "status": "not_queried", "reason": "no_quota_api"}
        if row is not None and n < MAX_ENTRIES:
            e["kind"] = row[0]
            key_env = cfg.get("api_key_env")
            if isinstance(key_env, str) and re.fullmatch(row[4], key_env):
                e.update(key_env=key_env, status=None, reason=None)
            else:
                logger.info("usage_status: %s config_mismatch", entry_id)
                e.update(status="config_mismatch", reason=None)
        out.append(e)
    if len(registry) > MAX_ENTRIES:
        logger.info("usage_status: %d entries over the cap left unqueried", len(registry) - MAX_ENTRIES)
    return out


def _labels(entries: list[dict]) -> None:
    by_kind: dict[str, list[dict]] = {}
    for e in entries:
        if e["kind"] is None or e["status"] == "not_queried":
            e["label"] = e["id"]
        else:
            by_kind.setdefault(e["kind"], []).append(e)
    for kind, group in by_kind.items():
        name = _DISPLAY[kind]
        if len(group) == 1:
            group[0]["label"] = name
            continue
        numbers = [_number(e["id"]) for e in group]
        for e, n in zip(group, numbers):
            e["label"] = f"{name} {e['id']}" if numbers.count(n) > 1 else f"{name} 账号{n}"


def _sort_key(e):
    if e["kind"] is None or e["status"] == "not_queried":
        return (1, 0, 0, e["id"])
    return (0, _KIND_ORDER[e["kind"]], _number(e["id"]), e["id"])


async def collect(registry: dict | None = None, *, transport: httpx.AsyncBaseTransport | None = None,
                  now: datetime | None = None) -> dict:
    """Read every registry entry once and return a new snapshot (does not install it)."""
    if registry is None:
        from core.model_registry import _providers
        registry = _providers()
    from core.ai_router import _read_secret
    entries = _entries(registry)
    _labels(entries)
    pending: dict[tuple, list[dict]] = {}
    for e in entries:
        if e["status"] is None:
            pending.setdefault((e["kind"], e["key_env"]), []).append(e)
    jobs, keys = [], []
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TIMEOUT), follow_redirects=False,
                                 transport=transport) as client:
        for (kind, key_env), group in pending.items():
            key = _read_secret(key_env)
            if not key:
                for e in group:
                    e.update(status="no_key", reason=None)
                continue
            url = next(a[5] for a in _ADAPTERS if a[0] == kind)
            jobs.append(_fetch(client, kind, url, key, group[0]["id"]))
            keys.append((kind, key_env))
        results = await asyncio.gather(*jobs, return_exceptions=True)
    for k, result in zip(keys, results):
        if not isinstance(result, dict):
            result = {"status": "unavailable", "reason": "internal"}
        for e in pending[k]:
            e.update(result)
    providers = []
    for e in sorted(entries, key=_sort_key):
        providers.append({
            "id": e["id"], "kind": e["kind"] if e["status"] != "not_queried" else None, "label": e["label"],
            "status": e["status"], "reason": e.get("reason"),
            "windows": list(e.get("windows") or []), "balances": list(e.get("balances") or []),
            "available": e.get("available"),
        })
    now = now or datetime.now(timezone.utc)
    snap = {"checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "tz": owner_tz(), "providers": providers}
    snap["lines_zh"], snap["summary_zh"] = render_zh(snap, now=now)
    return snap


# ── text (the steward's and drivers' answer; the panel shows the summary) ────

_WINDOW_ZH = {"5h": "5小时", "weekly": "本周", "monthly": "本月"}
_REASON_ZH = {
    "http_3xx": "被重定向，已拒绝", "http_401": "密钥无效或套餐过期", "http_403": "账号无权限或被停用",
    "http_404": "查询接口不存在", "http_429": "查询太频繁", "http_4xx": "请求被拒", "http_5xx": "对方服务暂不可用",
    "timeout": "超时", "network": "连不上", "shape": "返回格式变了", "internal": "内部错误",
}
_WEEKDAY_ZH = "一二三四五六日"
_SYMBOL = {"CNY": "¥", "USD": "$", "EUR": "€"}


def _when(iso, now: datetime, tz: str) -> str | None:
    if not iso:
        return None
    try:
        zone = ZoneInfo(tz)
    except Exception:  # noqa: BLE001 - a bad zone name falls back to UTC
        zone = timezone.utc
    at = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    local = at.astimezone(zone)
    delta = at - now
    if delta <= timedelta(hours=24):
        return local.strftime("%H:%M")
    if delta <= timedelta(days=7):
        return f"周{_WEEKDAY_ZH[local.weekday()]} {local.strftime('%H:%M')}"
    return local.strftime("%m/%d")


def _money_text(b) -> str:
    total = b.get("total")
    if total is None:
        return "未知"
    symbol = _SYMBOL.get(b["currency"])
    return f"{symbol}{total}" if symbol else f"{total} {b['currency']}"


def _window_text(w, now, tz) -> str:
    name = _WINDOW_ZH.get(w["name"], w["name"])
    p = w["used_percent"]
    if p is None:
        return f"{name} 未知"
    text = f"{name} {p:g}%"
    if p >= ALERT_PERCENT:
        reset = _when(w["resets_at"], now, tz)
        word = "用完" if p >= 100 else "偏高"
        text += f"（{word}，{reset}重置）" if reset else f"（{word}，重置时间未知）"
    return text


def _provider_line(p, now, tz) -> str:
    label = p["label"]
    if p["status"] == "no_key":
        return f"{label}：没有密钥"
    if p["status"] == "config_mismatch":
        return f"{label}：密钥名与类型不符，未查询"
    if p["status"] != "ok":
        return f"{label}：查询失败（{_REASON_ZH.get(p['reason'], p['reason'])}）"
    parts = [_window_text(w, now, tz) for w in p["windows"]]
    word = "加购余额" if p["kind"] == "ollama" else "余额"
    parts += [f"{word} {_money_text(b)}" for b in p["balances"]]
    if p["available"] is True:
        parts.append("可用")
    elif p["available"] is False:
        parts.append("不可用")
    return f"{label}：" + ("，".join(parts) if parts else "未知")


def _joined(prefix: str, names: list[str], limit: int) -> str:
    """`prefix` + names joined by 、, ending in 等 N 个 when the whole would exceed `limit`."""
    for k in range(len(names), 0, -1):
        text = prefix + "、".join(names[:k]) + (f"等 {len(names) - k} 个" if k < len(names) else "")
        if len(text) <= limit:
            return text
    return prefix + f"{len(names)} 个"


def render_zh(snap: dict, *, now: datetime | None = None) -> tuple[list[str], str]:
    """One line per recognised entry, one shared line for the unqueried, one summary."""
    now = now or datetime.now(timezone.utc)
    tz = snap.get("tz") or owner_tz()
    providers = snap["providers"]
    queried = [p for p in providers if p["status"] != "not_queried"]
    unqueried = [p["id"] for p in providers if p["status"] == "not_queried"]
    lines = [_provider_line(p, now, tz) for p in queried]
    if unqueried:
        lines.append(_joined("未查询（没有额度接口）：", unqueried, 50))
    # The summary: deterministic rules (design section 8).
    windows = [(p, w) for p in queried if p["status"] == "ok" for w in p["windows"] if w["used_percent"] is not None]
    parts = []
    if not windows:
        parts.append("没有读到任何百分比")
    else:
        top_p, top_w = max(windows, key=lambda pw: pw[1]["used_percent"])   # max() keeps the first of equals
        name = _WINDOW_ZH.get(top_w["name"], top_w["name"])
        pct = top_w["used_percent"]
        if pct >= ALERT_PERCENT:
            reset = _when(top_w["resets_at"], now, tz)
            parts.append(f"最紧的是 {top_p['label']} {name} {pct:g}%，" + (f"{reset}重置" if reset else "重置时间未知"))
            others = sum(1 for _, w in windows if w["used_percent"] >= ALERT_PERCENT) - 1
            if others:
                parts.append(f"另有 {others} 个窗口超过 80%")
        else:
            parts.append(f"各窗口都在 80% 以下，最高是 {top_p['label']} {name} {pct:g}%")
    unreadable = [p["label"] for p in queried if p["status"] in ("unavailable", "no_key", "config_mismatch")]
    if unreadable:
        shown = unreadable[:3]
        parts.append("、".join(shown) + (f"等 {len(unreadable)} 个" if len(unreadable) > 3 else "") + " 读不到")
    for p in queried:
        if p["kind"] == "deepseek" and p["available"] is False:
            parts.append(f"{p['label']} 余额不可用，付费兜底失效")
    return lines, "总括：" + "；".join(parts) + "。"


# ── 80% alerts to the steward ────────────────────────────────────────────────

_ALERTS_DDL = """
CREATE TABLE IF NOT EXISTS usage_alerts_sent (
  provider_id TEXT NOT NULL,
  window_name TEXT NOT NULL,
  resets_epoch INTEGER NOT NULL,
  used_percent REAL NOT NULL,
  sent_at TEXT NOT NULL,
  PRIMARY KEY (provider_id, window_name)
)"""
_ALERT_UPSERT = """
INSERT INTO usage_alerts_sent(provider_id, window_name, resets_epoch, used_percent, sent_at)
VALUES (?, ?, ?, ?, ?)
ON CONFLICT(provider_id, window_name) DO UPDATE SET
  resets_epoch = excluded.resets_epoch, used_percent = excluded.used_percent, sent_at = excluded.sent_at
WHERE excluded.resets_epoch > usage_alerts_sent.resets_epoch + 3600 AND ? >= usage_alerts_sent.resets_epoch"""
_FALLBACK_ALERT = "额度提醒：有额度窗口超过 80%，请用 usage_status 查看。"


ALERT_WINDOWS = ("weekly", "monthly")


def over_threshold(snap: dict) -> list[tuple[dict, dict]]:
    return [(p, w) for p in snap["providers"] if p["status"] == "ok" for w in p["windows"]
            if w["name"] in ALERT_WINDOWS and w["used_percent"] is not None and w["resets_at"]
            and w["used_percent"] >= ALERT_PERCENT]


def _alert_text(hits, now, tz) -> tuple[str, str]:
    try:
        zone = ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        zone = timezone.utc
    items = [f"{p['label']}：{_WINDOW_ZH[w['name']]}已用 {w['used_percent']:g}%，{_when(w['resets_at'], now, tz)} 重置"
             for p, w in hits]
    first = hits[0]
    subject = f"额度提醒：{first[0]['label']} {_WINDOW_ZH[first[1]['name']]}已用 {first[1]['used_percent']:g}%"
    shown = items[:5]
    body = (f"额度提醒（平台自动检查，{now.astimezone(zone).strftime('%m/%d %H:%M')}）：\n"
            + "\n".join("- " + i for i in shown)
            + (f"\n- 另有 {len(items) - len(shown)} 个窗口" if len(items) > len(shown) else "")
            + "\n请把这件事简短告诉业主：哪个额度快用完、什么时候重置。路由会自动换到其他账号，业主不需要操作，除非他想加购或调整。"
            + "\n完整情况可用 usage_status 查看。")
    return subject, body


def _alert_transaction(db, hits, now, tz) -> dict:
    """Dedupe rows and the steward notice in ONE transaction (sync; run off the loop)."""
    from core.driver_inbox import deliver_notice
    from core.state_graph import StateGraphError, _begin_write
    from core.state_steward import _has_drivers, steward_project
    with db.get_connection() as conn:
        conn.execute(_ALERTS_DDL)
        conn.commit()
        _begin_write(conn)
        try:
            fresh = []
            sent_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            for p, w in hits:
                epoch = int(datetime.strptime(w["resets_at"], "%Y-%m-%dT%H:%M:%SZ")
                            .replace(tzinfo=timezone.utc).timestamp())
                cur = conn.execute(_ALERT_UPSERT, (p["id"], w["name"], epoch, w["used_percent"], sent_at,
                                                   int(now.timestamp())))
                if cur.rowcount == 1:
                    fresh.append((p, w))
            if not fresh:
                conn.commit()
                return {"sent": 0}
            target = conn.execute("SELECT driver_id FROM dsh_drivers WHERE project_id=?",
                                  (steward_project(),)).fetchone() if _has_drivers(conn) else None
            if target is None:
                conn.rollback()
                return {"skipped": "no_steward"}
            subject, body = _alert_text(fresh, now, tz)
            message = {"target_driver_id": target[0], "sender_driver_id": None, "project_id": steward_project(),
                       "kind": "note", "subject": subject, "body": body, "refs": {}}
            try:
                delivered = deliver_notice(conn, message)
            except StateGraphError:
                delivered = deliver_notice(conn, {**message, "subject": "额度提醒", "body": _FALLBACK_ALERT})
            if "skipped" in delivered:
                conn.rollback()
                return {"skipped": delivered["skipped"]}
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    from core.state_changes import notify
    notify(db.db_path)
    return {"sent": len(fresh)}


async def poll(db=None, *, transport=None, registry=None) -> None:
    """The poll job: a new snapshot, then the alerts. Each step fails on its own."""
    global _SNAPSHOT
    try:
        _SNAPSHOT = await collect(registry, transport=transport)
    except Exception as e:  # noqa: BLE001 - keep the previous snapshot
        logger.warning("usage_status: collect failed %s", type(e).__name__)
        return
    if db is None:
        return
    snap = _SNAPSHOT
    hits = over_threshold(snap)
    if not hits:
        return
    try:
        await asyncio.to_thread(_alert_transaction, db, hits, _now(), snap["tz"] or owner_tz())
    except Exception as e:  # noqa: BLE001 - retried at the next poll
        logger.warning("usage_status: alert failed %s", type(e).__name__)


async def poll_job() -> None:
    """The scheduler's entry point (main scheduler only, job id usage_status_poll)."""
    from api.dependencies import get_db_manager
    await poll(get_db_manager())
