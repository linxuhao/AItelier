
import sys as _bench_identity_sys
__bench_implementation_code__ = _bench_identity_sys._getframe().f_code
# core/ai_router.py
# 引入本地 Provider 注册表。通过拦截自定义前缀并强制转译为 openai/ 协议，彻底接管网关路由。
# v2: 新增 native tool calling 支持 (generate_native)。

import os
import re
import json
import hashlib
import uuid
import threading
from dataclasses import dataclass, field
from typing import Optional
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout
import litellm


# Keyless-skip lines already printed, per (candidate, key_env).
_warned_keyless: set = set()


def _read_secret(name: str) -> str | None:
    """Resolve a secret value WITHOUT relying on the environment.

    Order: a mounted secret file (/run/secrets/<name> or
    $AITELIER_SECRETS_DIR/<name>) → then os.getenv as a local-dev fallback.
    Keeping LLM keys in a file (not env) stops every test/build subprocess that
    inherits os.environ from accidentally receiving them. (Same-uid code in this
    container can still read /run/secrets — full isolation needs a separate
    execution sandbox.)
    """
    candidates = [os.path.join("/run/secrets", name)]
    secrets_dir = os.getenv("AITELIER_SECRETS_DIR")
    if secrets_dir:
        candidates.append(os.path.join(secrets_dir, name))
    for path in candidates:
        try:
            if os.path.isfile(path):
                val = open(path, encoding="utf-8").read().strip()
                if val:
                    return val
        except OSError:
            pass
    return os.getenv(name)


from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception
)

RETRYABLE_EXCEPTIONS = (
    litellm.exceptions.RateLimitError,
    litellm.exceptions.ServiceUnavailableError,
    litellm.exceptions.Timeout,
    litellm.exceptions.APIConnectionError
)

# Errors that another endpoint serving the SAME model might not have. A token
# plan's failure modes live here: 401/403 (key dead or plan lapsed), 429 (quota
# or rate limit), 5xx, connection loss.
#
# Deliberately EXCLUDED: ContextWindowExceededError and BadRequestError. Those
# are properties of the request, not the endpoint — failing over just replays
# the same doomed call against every provider in the list, turning one clear
# error into N confusing ones and burning the quota we are trying to conserve.
class ProviderRefusal(Exception):
    """The endpoint declined to answer this call.

    finish_reason `content_filter` (Anthropic's stop_reason `refusal`) with no
    content and no tool calls. Returned as is, it is an empty turn, and the
    native loop reads "no tool calls" as the agent saying it is done — the step
    ends early and fails later with no word of why. Measured 2026-10-09:
    claude-sonnet-5-5 answered this way to 340 of 349 prompts that quoted
    another agent's reasoning. Like a request error it belongs to THIS content,
    so it never parks the endpoint; unlike one, another model may well answer,
    so it fails over.
    """


class EmptyProviderResponse(Exception):
    """A completion cannot supply usable output to its caller."""


def _raise_if_empty_native(response, endpoint: str) -> None:
    choice = response.choices[0]
    msg = choice.message
    # Length/reasoning starvation already has bounded recovery in the native
    # loop. Do not turn that policy into endpoint failover.
    if ((getattr(choice, "finish_reason", "") or "") == "length"
            or (getattr(msg, "content", None) or "").strip()
            or getattr(msg, "tool_calls", None)
            or (getattr(msg, "reasoning_content", None) or "").strip()):
        return
    usage = getattr(response, "usage", None)
    details = getattr(usage, "completion_tokens_details", None)
    observed = (getattr(usage, "completion_tokens", None),
                getattr(details, "reasoning_tokens", None))
    if any(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
           for v in observed):
        return
    # Missing/zero observed usage is not a claim about provider billing.
    raise EmptyProviderResponse(
        f"{endpoint}: empty native response (no text, tool calls or reasoning; "
        "no positive observed output usage)")


def _raise_if_refused(response, endpoint: str) -> None:
    try:
        choice = response.choices[0]
    except (AttributeError, IndexError, TypeError):
        return
    if (getattr(choice, "finish_reason", "") or "") != "content_filter":
        return
    msg = getattr(choice, "message", None)
    if (getattr(msg, "content", None) or "").strip() or getattr(msg, "tool_calls", None):
        return
    raise ProviderRefusal(
        f"{endpoint} declined to answer (finish_reason content_filter, "
        f"no content, no tool calls)")


FAILOVER_EXCEPTIONS = (
    litellm.exceptions.AuthenticationError,
    litellm.exceptions.PermissionDeniedError,
    litellm.exceptions.RateLimitError,
    litellm.exceptions.ServiceUnavailableError,
    litellm.exceptions.InternalServerError,
    litellm.exceptions.APIConnectionError,
    litellm.exceptions.Timeout,
    litellm.exceptions.NotFoundError,
    ProviderRefusal,
    EmptyProviderResponse,
)
# A best-effort flex request can hit capacity/throttle errors that the standard
# service tier may still answer (owner ruling 2026-12-26: "flex出问题就fallback
# 到标准档", after gemini-4-neon flex returned Vertex 503 high-demand while
# standard remained untried). Authentication/permission/not-found and model
# refusals are not tier failures, so they do not trigger this retry.
_FLEX_STANDARD_FALLBACK_ERRORS = (
    litellm.exceptions.ServiceUnavailableError,   # includes MidStreamFallbackError
    litellm.exceptions.InternalServerError,
    litellm.exceptions.RateLimitError,
    litellm.exceptions.Timeout,
    litellm.exceptions.APIConnectionError,
)
# ContextWindowExceededError is deliberately NOT here. It is not an endpoint
# outage, so walking the list blindly would replay a doomed request at every
# provider. But it is not purely request-shaped either: a prompt that overflows
# a 131k local endpoint fits the cloud candidates queued behind it. It gets its
# own narrow walk (`_failover_context`) that only advances to a BIGGER window.


def _endpoint_window(concrete: str, provs: dict | None) -> int | None:
    """Declared input-token ceiling for `provider/model`, or None if unbounded.

    Declared, never probed: the only honest source is the operator's own
    registry. A missing key means "no declared ceiling", which is treated as
    unbounded — the failure mode of guessing too small (refusing to walk to a
    candidate that would have served the request) is worse than of guessing too
    large (one wasted call that raises the same error again).
    """
    if not provs:
        return None
    prov = concrete.split("/", 1)[0]
    v = (provs.get(prov) or {}).get("max_input_tokens")
    try:
        return int(v) if v else None
    except (TypeError, ValueError):
        return None



# A 429 is two different failures wearing one exception class, and treating them
# alike is what killed the 2026-08-26 game run:
#
#   BURST      per-minute/per-second throttling. Clears in seconds; backing off
#              three times with a 10s cap is exactly right.
#   QUOTA      a usage window is spent ("You have exceeded the 5-hour usage
#              quota. It will reset at 2026-08-26 09:18:28 +0800 CST"). NOTHING
#              clears it but the clock. Retrying inside 20 seconds cannot
#              succeed, and every wasted attempt still spends a step retry, so
#              the run burned max_retries in 15 minutes and was marked `failed`
#              — 18 minutes before the quota came back on its own.
#
# So quota exhaustion is NOT retried here. It is raised immediately and the
# scheduler holds every tick until the reset instant (see _quota_hold).
# The burst-vs-spent-window test lives in core.llm_quota: the scheduler asks
# the same questions on a path that must not import litellm.
from core.llm_quota import (is_quota_exhausted, is_spend_limit_refusal,
                            quota_reset_at)
from core import token_usage


def _canonical_request_value(value) -> str:
    """Stable JSON for request-prefix telemetry."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=repr)


def _request_prefix(messages: list[dict], tools: list[dict] | None) -> list[str]:
    """One digest per provider-visible prefix layer, in wire order."""
    def digest(value) -> str:
        return hashlib.sha256(
            _canonical_request_value(value).encode("utf-8")).hexdigest()

    return [digest(tools or [])] + [digest(m) for m in messages]


def _observe_request_prefix(messages: list[dict], tools: list[dict] | None,
                            previous: dict | None = None,
                            endpoint: str | None = None) -> dict:
    """Locate the first changed wire layer relative to the previous request."""
    current = _request_prefix(messages, tools)
    old = list((previous or {}).get("prefix") or [])
    first = next((i for i, pair in enumerate(zip(old, current))
                  if pair[0] != pair[1]), min(len(old), len(current)))
    same_endpoint = bool(endpoint) and (previous or {}).get("served_by") == endpoint
    append_only = (bool(old) and same_endpoint and len(current) >= len(old)
                   and current[:len(old)] == old)
    if old and not same_endpoint:
        first = 0
    return {
        "fingerprint": hashlib.sha256(
            _canonical_request_value(current).encode("utf-8")).hexdigest(),
        "prefix": current,
        "first_changed_position": first,
        "append_only": append_only,
        "message_count": len(messages),
        "served_by": endpoint,
    }


def _retry_llm_error(exc: BaseException) -> bool:
    """tenacity predicate: retry transient provider errors, never a spent quota."""
    if not isinstance(exc, RETRYABLE_EXCEPTIONS):
        return False
    return not is_quota_exhausted(exc)


# ── Spent-window cooldown, per ENDPOINT ──────────────────────────────────────
# A spent quota is the one failure that is both certain to clear and certain not
# to clear soon, so re-electing that endpoint on the next step means paying one
# doomed call per step for hours. Skipping it until the provider's own reset
# instant costs one call, once.
#
# Keyed on the CONCRETE `provider/model`, not the provider. The blast radius of
# being wrong is asymmetric: too narrow costs at most one wasted call per model
# per window; too broad silently retires every model behind one key because a
# single one ran out. Ark bills a per-model window, so the narrow key is also
# the accurate one.
#
# In-process and unpersisted, on purpose — the same reasoning as the scheduler's
# hold: a restart during an outage costs one call to re-establish, which is
# cheaper than a durable record that can outlive the condition it describes.
_ENDPOINT_COOLDOWN: dict[str, float] = {}
_COOLDOWN_MAX_S = 6 * 3600      # never trust one report further than this
_COOLDOWN_FALLBACK_S = 300      # provider named no reset instant
# A long-lived gateway (one DSH session) that failed over stays on the later
# candidate for the rest of its life unless something moves it back. Measured
# 2026-11-07: a 429 burst at 09:16Z left the aitelier director on the paid
# deepseek fallback for hours while both OpenCode Go plans were serving again.
# return_to_earlier() probes an earlier candidate at most this often.
_RETURN_PROBE_EVERY_S = 600
# In-place retries of a burst 429 before it is allowed to cost us the preferred
# endpoint. tenacity gives 3 attempts, so 2 leaves one for the failover itself.
_BURST_TOLERANCE = 2

# Sentinel: "no per-invocation capture supplied" for AIGateway._call_llm.
_UNSET_CAPTURE = object()


def endpoint_cooldowns() -> dict[str, float]:
    """Live view of `provider/model` → epoch seconds it becomes usable again."""
    import time as _t
    now = _t.time()
    return {k: v for k, v in _ENDPOINT_COOLDOWN.items() if v > now}


def reset_endpoint_cooldowns() -> None:
    """Test hook: forget every cooldown."""
    _ENDPOINT_COOLDOWN.clear()


def _is_spent_credit(err) -> bool:
    """Known account-credit / entitlement refusals.

    A spent Vercel Token Pass is returned as a bare LiteLLM APIError on the
    OpenAI-compatible endpoint, not necessarily BadRequestError or a 429.
    Recognise its exact provider refusal, rather than treating every APIError
    as a provider failure: malformed requests must not traverse the route.
    """
    message = str(err).lower()
    if (isinstance(err, litellm.exceptions.APIError)
            and str(getattr(err, "llm_provider", "") or "").lower() in ("openai", "vercel")
            and "your vercel token pass credits are used up until your next billing cycle" in message
            and "token pass requests fail rather than falling back to ai gateway credits" in message):
        return True
    if not isinstance(err, litellm.exceptions.BadRequestError):
        return False
    return ("credit balance is too low" in message
            or "does not have a valid codingplan subscription, "
               "or your subscription has expired" in message)


def _is_retired_model(err) -> bool:
    """The provider took this endpoint's model out of service.

    OpenCode Go answers `Model <id> has been deprecated. Use <id> instead.`,
    which litellm raises as a bare APIError: in no failover class, so every
    call that drew the endpoint died with healthy candidates still queued
    (hy4-flash-free 2026-11-30; muse-ember-1.1-free 2026-12-16, 56 calls).
    """
    return (isinstance(err, (litellm.exceptions.APIError,
                             litellm.exceptions.BadRequestError))
            and re.search(r"\bmodel \S+ has been deprecated\b", str(err), re.I) is not None)


def is_provider_failure(error: BaseException) -> bool:
    """An endpoint failure escaping a public gateway call is not model output.

    The gateway already owns transport retries and candidate failover. Preserve
    its typed failures, including an authentication explanation's explicit cause,
    without treating unsupported-native BadRequest errors as endpoint failures.
    """
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if (isinstance(error, FAILOVER_EXCEPTIONS)
                or is_quota_exhausted(error) or _is_spent_credit(error)
                or _is_retired_model(error)):
            return True
        error = error.__cause__
    return False


def _endpoint_available(name: str) -> bool:
    import time as _t
    return _ENDPOINT_COOLDOWN.get(name, 0.0) <= _t.time()


def _note_endpoint_spent(name: str, err) -> float:
    """Park ONE endpoint until the provider says its window reopens."""
    import time as _t
    reset = quota_reset_at(err)
    # Spent credit names no reset instant and does not come back on its own
    # (a new grant or a top-up does), nor does a retired model, so they get the
    # longest hold we allow.
    hold = (_COOLDOWN_MAX_S if _is_spent_credit(err) or _is_retired_model(err)
            else _COOLDOWN_FALLBACK_S)
    until = (reset.timestamp() if reset is not None
             else _t.time() + hold)
    # A past instant means the window already reopened — nothing to park.
    until = min(until, _t.time() + _COOLDOWN_MAX_S)
    if until <= _t.time():
        return 0.0
    _ENDPOINT_COOLDOWN[name] = max(_ENDPOINT_COOLDOWN.get(name, 0.0), until)
    return _ENDPOINT_COOLDOWN[name]


# Some providers (notably DeepSeek) intermittently emit their tool calls as
# *content* using an Anthropic-style markup wrapped in "｜｜DSML｜｜" markers
# (｜ = U+FF5C fullwidth pipe) instead of returning structured `tool_calls`.
# When that happens LiteLLM hands us plain text and `msg.tool_calls` is empty,
# so the call is silently dropped (the agent's file writes / reads vanish and
# the step later fails validation). We salvage these by parsing the markup.
# We key on the `invoke name=` / `parameter name=` tokens and ignore the
# surrounding pipe/DSML noise so the parser is robust to encoding variants.
_DSML_INVOKE_RE = re.compile(
    r"invoke\s+name=\"([^\"]+)\"\s*>(.*?)</[^>]*invoke\s*>", re.DOTALL)
_DSML_PARAM_RE = re.compile(
    r"parameter\s+name=\"([^\"]+)\"(?:\s+string=\"(true|false)\")?[^>]*>"
    r"(.*?)</[^>]*parameter\s*>", re.DOTALL)


def parse_dsml_tool_calls(content: str) -> list[dict]:
    """Extract tool calls from DeepSeek 'DSML' markup leaked into content.

    Returns a list of OpenAI-format tool_call dicts. Empty if no markup found.
    """
    if not content or "invoke name=" not in content:
        return []
    tool_calls: list[dict] = []
    for name, body in _DSML_INVOKE_RE.findall(content):
        args: dict = {}
        for pname, is_string, pval in _DSML_PARAM_RE.findall(body):
            val = pval.strip()
            if is_string == "false":
                # non-string params: bool / number / json
                try:
                    val = json.loads(val)
                except (ValueError, TypeError):
                    pass  # keep raw string if it doesn't parse
            args[pname] = val
        tool_calls.append({
            "id": f"dsml_{uuid.uuid4().hex[:8]}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        })
    return tool_calls


def strip_dsml_markup(content: str) -> str:
    """Remove leaked DSML tool-call markup from content, leaving clean prose."""
    if not content or "DSML" not in content:
        return content
    # Drop everything from the first DSML tool_calls/invoke marker onward.
    cut = re.search(r"<[^>]*DSML[^>]*>|<[^>]*invoke\s+name=", content)
    return content[:cut.start()].rstrip() if cut else content


@dataclass
class NativeTurn:
    """Result of a native tool-calling completion turn.

    Attributes:
        text: Model's free-text content (thoughts / reasoning).
        tool_calls: List of structured tool calls, each with
                    ``{id, function: {name, arguments}}``.
                    Empty list means the model has finished.
        reasoning_content: DeepSeek-style chain-of-thought content.
            Must be passed back on subsequent turns when thinking + tools
            are used together, otherwise the API returns a 400 error.
        truncated: finish_reason was "length" — the turn was cut off by
            max_output_tokens. On DeepSeek that cap covers reasoning AND
            visible output together, so a long chain of thought can consume
            the whole budget and leave text/tool_calls empty; without this
            flag such a turn is indistinguishable from a deliberate no-op.
    """
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    reasoning_content: str = ""
    truncated: bool = False
    # The adapter choice's finish_reason exactly as observed. None means the
    # adapter supplied none (explicitly unknown) — never inferred from token
    # counts or empty arguments. Tool-call argument strings are as parsed at
    # the SDK/adapter boundary, not original wire/stream bytes.
    finish_reason: str | None = None
    # True when tool_calls were recovered from DSML markup in content rather
    # than returned as structured adapter tool calls.
    tool_calls_salvaged: bool = False


# Hard ceiling for output-cap escalation (see AIGateway.escalate_output_cap).
# DeepSeek documents 64K as the maximum `max_tokens`, inside a 128K context
# window that the request's prompt also has to fit in. Doubling past this turns
# a starved turn into an outright API error, which is strictly worse than the
# starve it was trying to fix — so escalation clamps here and then stops.
OUTPUT_CAP_CEILING = 65536


def _rejects_thinking_disabled(model: str) -> bool:
    """Withhold `thinking: {"type": "disabled"}` from the GLM family.

    It is not a clean family property, and this is deliberately BROADER than
    the measurement:

        ark/glm-5.3            400   (2026-08-26, TestThinkingDialect)
        ark/glm-5.3-flash      400   (2026-08-30)
        opencodego/glm-5.3…    400   (2026-08-30)
        qwen/glm-5.2           honoured (2026-08-26)

    So the true rule is per provider AND model — the "matrix that goes stale
    every time a vendor ships" that TestThinkingDialect argues against. The two
    directions of error are not symmetric: withholding it costs nothing but a
    model that keeps thinking, while sending it where it is refused is a 400,
    and a 400 is neither failed over nor retried. Withholding from the whole
    family is therefore the safe error, and it is free today — `qwen/glm-5.2`
    is the only endpoint it gives up on, and no role pairs `glm` with thinking
    off. `_complete_prebuilt`'s one-shot downgrade catches whatever this misses.

    Matched on the model string, not the provider: a provider entry is a
    (base_url, key) pair and one vendor may be registered under several names
    (an API-key pool), so the model is what identifies the family.
    """
    return "glm" in model.lower()


#: The generation parameters `_apply_binding` injects on AItelier's own
#: initiative — the caller never asked for any of them. They live in two
#: places: TOP-LEVEL (`thinking` / `reasoning_effort` for native Anthropic,
#: whose own dialect has no `extra_body`) and INSIDE `extra_body`, which is
#: forwarded verbatim to every other provider (`thinking`, `reasoning_effort`,
#: `reasoning_split` on minimax, `chat_template_kwargs`).
#:
#: Order is load-bearing: a message that names the NESTED key is answered by
#: dropping just that key, and only a message that names `extra_body` itself is
#: answered by dropping the whole envelope.
_INJECTED_GENERATION_PARAMS = (
    "chat_template_kwargs",
    "reasoning_split",
    "reasoning_effort",
    "thinking",
    "extra_body",
)


def _is_request_shaped(exc: BaseException) -> bool:
    """A 400: the request is wrong in a way every endpoint would repeat.

    That is exactly why both the failover walk and the retry decorator refuse
    them — and exactly why a 400 is fatal to the step unless we can fix the
    request ourselves.
    """
    return (isinstance(exc, litellm.exceptions.BadRequestError)
            or getattr(exc, "status_code", None) == 400)


#: How these endpoints mark the token that follows as the ARGUMENT they refuse.
#: Attribution is a MARKED-SLOT test, never a substring one: a 400 whose prose
#: merely contains the name is not a refusal of it, and answering it as one
#: drops a key the request was never wrong about (see
#: `_named_injected_param`).
_REFUSAL_MARKER = (
    r"(?:unexpected|unrecognized|unrecognised|unsupported|unknown|invalid"
    r"|extra|illegal)"
)

_INJECTED_NAME_ALT = "|".join(re.escape(n) for n in _INJECTED_GENERATION_PARAMS)

#: Marker FIRST, then the argument: "Unrecognized request argument supplied:
#: thinking", "Unexpected keyword argument 'thinking'". `:`/`=` is what
#: separates the clause from the slot, and `[^.;:]` keeps the search inside ONE
#: clause, so a marker in one sentence cannot claim a token in the next.
_MARKER_THEN_ARG = re.compile(
    r"\b" + _REFUSAL_MARKER + r"\b[^.;:]{0,60}?[:=]\s*[\"'`\[]?"
    r"(?:extra_body\.)?(?P<name>" + _INJECTED_NAME_ALT + r")\b",
    re.IGNORECASE)

#: Marker FIRST, the argument right behind it with no separators at all:
#: "unknown field chat_template_kwargs", "unsupported parameter thinking".
#: The noun slot is a short PHRASE, because the shape litellm/openai raise on a
#: bad kwarg puts the word in between and then drops the name behind the last
#: noun with no colon at all: "unexpected keyword argument thinking",
#: "got an unexpected keyword argument reasoning_effort". The noun between them
#: is STILL required, which is what keeps this from matching a sentence that
#: merely mentions the key after an unrelated "invalid".
_MARKER_SPACE_ARG = re.compile(
    r"\b" + _REFUSAL_MARKER + r"\s+(?:request\s+)?"
    r"(?:keywords?\s+)?"
    r"(?:arguments?|parameters?|fields?|keywords?|keys?|options?|properties"
    r"|inputs?)s?\s*[\"'`\[]?(?:extra_body\.)?(?P<name>"
    + _INJECTED_NAME_ALT + r")\b",
    re.IGNORECASE)

#: Argument FIRST, then the refusal about it: "extra_body: Extra inputs are not
#: permitted" (native Anthropic, see `_apply_binding`), "thinking: Unexpected
#: value 'adaptive'". The marker has to sit in the slot right after the name —
#: passed an `is`/`are`/article at most — so prose that keeps talking after the
#: name ("thinking blocks are not allowed when tools are present") does not
#: qualify.
_ARG_THEN_MARKER = re.compile(
    r"\b(?:extra_body\.)?(?P<name>" + _INJECTED_NAME_ALT + r")\b"
    r"\s*[:=]?\s*(?:is|are|was|were)?\s*(?:an?\s+)?"
    # OpenCode's gateway in front of its Responses-API models (muse-ember,
    # iceman, subq, 2026-12-11): "extra_body: cannot be represented by
    # openai-responses; use scoped provider_options ...".
    r"(?:" + _REFUSAL_MARKER + r"|cannot\s+be\s+represented\b)",
    re.IGNORECASE)

#: OpenAI-shaped error bodies carry the offending argument in their own `param`
#: field: {"error": {"message": ..., "param": "thinking", "code": ...}}.
_PARAM_FIELD_NAMED = re.compile(
    r"[\"']?\bparam(?:eter)?[\"']?\s*[:=]\s*[\"']?(?:extra_body\.)?"
    r"(?P<name>" + _INJECTED_NAME_ALT + r")\b",
    re.IGNORECASE)


def _named_injected_param(text: str) -> str | None:
    """The first generation parameter WE injected that `text` REFUSES, if any.

    The refusal has to name the key as an ARGUMENT or PARAMETER — one of the
    shapes above — because the mere presence of the token says nothing
    about the request being wrong about it. Both directions are recorded in this
    module and in the field:

        Unrecognized request argument supplied: thinking      (a refusal)
        extra_body: Extra inputs are not permitted            (a refusal)
        messages.2: thinking blocks are not allowed when
        tools are present                                     (NOT one)

    The last one was the measured defect: `thinking` was dropped, the reasoning
    role degraded for the rest of the session, and the error it was actually
    complaining about — the MESSAGES — survived untouched, because a bare
    substring answers for any text that contains the name.

    Order still decides a NESTED key before the envelope it lives in
    (`_INJECTED_GENERATION_PARAMS`), so a message naming `extra_body.thinking`
    drops just that key and keeps the envelope's other members.
    """
    text = text or ""
    named: set[str] = set()
    for pattern in (_MARKER_THEN_ARG, _MARKER_SPACE_ARG, _ARG_THEN_MARKER,
                    _PARAM_FIELD_NAMED):
        for match in pattern.finditer(text):
            named.add(match.group("name").lower())
    for name in _INJECTED_GENERATION_PARAMS:
        if name in named:
            return name
    return None


def _drop_injected_param(kwargs: dict, name: str) -> str:
    """Delete `name` from wherever `_apply_binding` put it.

    Returns a short description of what was removed ("extra_body.thinking"), or
    "" when this request does not carry the key at all — in which case there is
    nothing to fix and the caller must raise instead of retrying blind.

    `extra_body` is popped as a whole only when it EMPTIES, so dropping one
    nested key (the common case) keeps the rest of the envelope. An
    ENVELOPE-naming refusal pops it outright, and the description then names
    every nested parameter that went with it: the refusal was about the
    envelope, so it says nothing about those members, and a withdrawal that
    silently took them along is exactly the kind of degradation this module
    prints about elsewhere (see `_drop_refused_param`).
    """
    dropped: list[str] = []
    if name != "extra_body":
        if name in kwargs:
            kwargs.pop(name, None)
            dropped.append(name)
        extra_body = kwargs.get("extra_body")
        if isinstance(extra_body, dict) and name in extra_body:
            extra_body.pop(name, None)
            dropped.append(f"extra_body.{name}")
            if not extra_body:
                kwargs.pop("extra_body", None)
    elif "extra_body" in kwargs:
        envelope = kwargs.pop("extra_body", None)
        dropped.append("extra_body")
        if isinstance(envelope, dict):
            dropped.extend(f"extra_body.{member}" for member in envelope)
    return ", ".join(dropped)


def _refused_names(record: str) -> tuple[str, ...]:
    """The generation parameters one endpoint's refusal RECORD holds.

    The record is one string per endpoint (`AIGateway._refused_params`), the
    refused names comma-joined in refusal order: an endpoint is sticky for a
    whole step, so it can refuse more than one of the parameters
    `_apply_binding` injects (a pool endpoint answered "Unrecognized request
    argument … thinking" on one turn and the same about `reasoning_effort` on a
    later one). Every one of them has to be stripped from later requests, or
    each refusal is re-learned at the price of another 400.
    """
    return tuple(part.strip() for part in (record or "").split(",") if part.strip())


def _record_refused(record: str, name: str) -> str:
    """`record` with `name` added, refusal order kept, idempotent."""
    names = list(_refused_names(record))
    if name not in names:
        names.append(name)
    return ", ".join(names)


def resolve_agent_model(model_name: str) -> str:
    """Apply the single-model pin, if one is set, to an already-resolved model.

    Benchmark / ablation escape hatch. The production DPE mix deliberately puts
    a few roles (architect, pm, final_verifier) on a stronger model than the
    rest, which makes a benchmark number unattributable: a reviewer can always
    say the stronger model produced the win, not the harness. Setting
    AITELIER_FORCE_ALL_AGENT_MODELS forces *every* agent onto one model, so a
    harness-vs-harness comparison holds the model fixed — and running the same
    benchmark with and without it measures the Pro-vs-Flash delta instead. The
    production config stays the default; nothing is edited to run a benchmark.

    Distinct from AITELIER_HOST_AGENT_MODEL (core/agents.py), which only says
    what the skillflow "host"/"default" sentinel means: this one overrides
    explicit per-role models too. Unset (the normal case) is a no-op.
    """
    return os.getenv("AITELIER_FORCE_ALL_AGENT_MODELS") or model_name


def _tool_arguments_json(arguments) -> str:
    """A tool call's arguments as a JSON object string every provider accepts.

    A model sometimes emits arguments that are not one JSON object (an extra
    closing brace, a truncated string). The call failed when it ran, but it stays
    in the history, and ollamacloud /v1 rejects the WHOLE request for it with
    400 "invalid tool call arguments" - while deepseek and opencodego accept it.
    A 400 is not failed over, so one such turn stalled a director on every later
    completion (2026-11-05). Valid text passes through byte-for-byte (the cached
    prefix is unchanged); anything else keeps the original text under
    `unparsed_arguments`, so the model still sees exactly what it emitted.
    """
    if arguments is None:
        return "{}"
    if isinstance(arguments, dict):
        return json.dumps(arguments, ensure_ascii=False)
    if isinstance(arguments, str):
        if not arguments.strip():
            return "{}"
        try:
            if isinstance(json.loads(arguments), dict):
                return arguments
        except ValueError:
            pass
    return json.dumps({"unparsed_arguments": arguments if isinstance(arguments, str) else repr(arguments)},
                      ensure_ascii=False)


def _normalized_tool_call(tool_call):
    """`tool_call` with its function.arguments made a JSON object string (a copy; never mutated)."""
    if not isinstance(tool_call, dict) or not isinstance(tool_call.get("function"), dict):
        return tool_call
    function = tool_call["function"]
    arguments = _tool_arguments_json(function.get("arguments"))
    if arguments is function.get("arguments"):
        return tool_call
    return {**tool_call, "function": {**function, "arguments": arguments}}


# ── Outgoing request body: measured, and bounded before it is sent ───────────
#
# MEASURED OCCURRENCE, 2026-11-18T11:49:47Z. The director's turn built a
# completion request — a large tool result plus the transcript around it — and
# this backend forwarded it unexamined. The upstream gateway refused it:
#
#   litellm.BadRequestError: OpenAIException - Upstream request failed:
#   [invalid_request_error] decoded body exceeds 50331648 bytes
#   (request_id: gw-2a538a5c39f0-1af3c80)
#
# The turn died with NO result and NO attributable log line: the exception
# arrived at the driver shaped like a provider's complaint about its own
# parameters, carrying no byte count, no limit, no culprit and no way to know
# this backend could have measured the same number for free before dispatch.
# Nothing in the system could answer "how big was the body, and what made it
# big", so nothing could be dropped and retried.
#
# Two facts make this measurable on our side instead of the gateway's:
#   1. Every AIGateway completion is assembled right here from one kwargs dict
#      and handed to `_complete_prebuilt` (see the funnel note there), so the
#      body is available, whole, before anything is sent.
#   2. 48 MiB is not a tight budget for a chat request — a request that crosses
#      it is carrying something pathological (a spilled-file read, a giant tool
#      result), which is exactly the case a caller can fix once it is told.
#
# GATEWAY_BODY_LIMIT_BYTES is the upstream's published ceiling: 50331648 bytes
# is 48 MiB exactly, which is why the refusal above says 50331648.
GATEWAY_BODY_LIMIT_BYTES = 48 * 1024 * 1024        # 50,331,648

# OUTGOING_BODY_BOUND_BYTES is OUR bound, deliberately below the gateway's, and
# it is a module-level constant so a test can inject a small one instead of
# building 48 MiB of payload. The measurement below covers the payload-bearing
# kwargs; it does NOT see everything the transport eventually writes — the JSON
# separators between array elements, the `stream` / `stream_options` keys
# `_call_llm` adds after assembly, and the provider-quirk keys `_apply_binding`
# rewrites on a failover (which is measured once, see below, not per attempt).
# Those are all small and BOUNDED, so a flat margin covers them with room to
# spare; the point of the margin is that a request we let through must never be
# refused upstream, not that the number be exact to the byte.
OUTGOING_BODY_BOUND_BYTES = GATEWAY_BODY_LIMIT_BYTES - 4 * 1024 * 1024  # 46,137,344

# kwargs that never reach the request body: credentials/base URL/timeout are
# consumed by the transport, and extra_headers become HTTP headers. Counting
# them would report size the body does not have — the number has to be about
# what the gateway decodes or it cannot be compared to 50331648.
_BODY_TRANSPORT_ONLY = frozenset({"api_key", "api_base", "timeout", "extra_headers"})


def _json_bytes(value) -> int:
    """Bytes this value contributes to the request body, as JSON.

    Encoded the way httpx encodes a `json=` body — UTF-8, non-ASCII characters
    left literal (`ensure_ascii=False`) — because that, not a Python repr, is
    what a byte limit upstream is counting. `default=str` is a guard, not a
    convention: a body we cannot serialize is a bug this measurement must not
    turn into a crash of its own.
    """
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                          default=str).encode("utf-8"))


def _message_label(message) -> str:
    role = message.get("role") if isinstance(message, dict) else None
    return f"role={role}" if role else "message"


def _tool_label(tool) -> str:
    try:
        name = tool["function"]["name"]
    except (KeyError, TypeError):
        return "tool"
    return f"name={name}"


def measure_outgoing_body(kwargs: dict) -> tuple[int, list[dict]]:
    """(total bytes, per-part breakdown) of the body `kwargs` becomes.

    Called ONCE per completion by `refuse_if_body_too_large` (the funnel
    `_complete_prebuilt` goes through it, as did both direct
    `litellm.acompletion` sites in the retired core/meta_agent.py), never per
    candidate attempt and never twice in one call. Cost: one JSON encoding of
    the payload the transport is about to encode anyway — a second pass over
    bytes that then go out over a network call costing seconds to minutes, so
    it is a rounding error against the call it protects. It is also why this
    walks messages/tools individually: the walk is what makes the culprit
    nameable, and summing the parts costs the same single pass as encoding the
    whole list.

    The total is the sum of each part's own JSON, i.e. the body minus its
    structural punctuation (a handful of bytes per part). Exactness is not the
    job — the bound's margin is (see OUTGOING_BODY_BOUND_BYTES).
    """
    parts: list[dict] = []
    total = 0
    for key, value in kwargs.items():
        if key in _BODY_TRANSPORT_ONLY or value is None:
            continue
        if key in ("messages", "tools") and isinstance(value, list):
            for i, item in enumerate(value):
                n = _json_bytes(item)
                total += n
                part = {"part": f"{key}[{i}]",
                        "kind": "message" if key == "messages" else "tool",
                        "index": i, "bytes": n}
                part["detail"] = (_message_label(item) if key == "messages"
                                  else _tool_label(item))
                parts.append(part)
            continue
        n = _json_bytes(value)
        total += n
        parts.append({"part": key, "kind": "field", "bytes": n})
    return total, parts


class OutgoingBodyTooLarge(Exception):
    """This backend refused a request it built, before anything was sent.

    Deliberately NOT a `litellm` exception, and deliberately absent from
    FAILOVER_EXCEPTIONS and RETRYABLE_EXCEPTIONS: no endpoint was called, no
    other candidate can accept a smaller body than the one the route's own first
    candidate refused to (the body is identical for all of them), and retrying
    re-measures the same bytes to learn the same fact. What the driver needs is a
    statement about THIS backend's limit, with the numbers and the culprit that
    make it act — not a provider-shaped 400 that names neither.

    Carries, for callers that want to branch instead of read prose:
      measured_bytes       what the outgoing body weighs (this backend's count)
      bound_bytes          the bound it crossed (OUTGOING_BODY_BOUND_BYTES)
      gateway_limit_bytes  the upstream ceiling the bound leaves margin under
      largest              {"part", "kind", "bytes", "detail"} — the one part to
                           drop first (the biggest single contributor)
      parts                every part, unsorted, as measured
      identity             session/model identity the gateway knows
    """

    def __init__(self, *, measured_bytes: int, bound_bytes: int,
                 gateway_limit_bytes: int, parts: list[dict],
                 identity: dict, largest: dict | None = None):
        self.measured_bytes = measured_bytes
        self.bound_bytes = bound_bytes
        self.gateway_limit_bytes = gateway_limit_bytes
        self.parts = parts
        self.largest = largest
        self.identity = identity
        super().__init__(self._describe())

    def _describe(self) -> str:
        mib = 1024 * 1024
        margin = max(0, self.gateway_limit_bytes - self.bound_bytes)
        biggest = self.largest or {"part": "?", "kind": "?", "bytes": 0}
        share = (100.0 * biggest["bytes"] / self.measured_bytes
                 if self.measured_bytes else 0.0)
        runner_up = sorted((p for p in self.parts if p is not biggest),
                           key=lambda p: p["bytes"], reverse=True)[:2]
        next_big = "".join(
            f"\n  next: {p['part']} {p.get('detail', '')} — "
            f"{p['bytes']:,} bytes ({100.0 * p['bytes'] / self.measured_bytes:.0f}%)"
            for p in runner_up if self.measured_bytes)
        where = ", ".join(f"{k}={v}" for k, v in (self.identity or {}).items())
        return (
            f"AItelier refused this call before sending it, because the request "
            f"body this backend built is larger than it will deliver.\n"
            f"\n"
            f"  measured: {self.measured_bytes:,} bytes "
            f"({self.measured_bytes / mib:.2f} MiB)\n"
            f"  bound:    {self.bound_bytes:,} bytes "
            f"({self.bound_bytes / mib:.2f} MiB) — AItelier's own limit\n"
            f"  upstream: {self.gateway_limit_bytes:,} bytes "
            f"({self.gateway_limit_bytes / mib:.2f} MiB), so the bound keeps a "
            f"{margin:,}-byte margin under it\n"
            f"\n"
            f"Nothing was sent upstream; this is not a provider error. The one "
            f"part to shrink first is {biggest['part']} "
            f"({biggest.get('detail') or biggest['kind']}, "
            f"{biggest['bytes']:,} bytes = {share:.0f}% of the body).{next_big}\n"
            f"\n"
            f"Drop or spill that content — write the tool result to a file and "
            f"read a slice of it, summarise or drop older tool results, or "
            f"compact the transcript — then retry.\n"
            f"\n"
            f"Where: {where}"
        )


def body_identity(kwargs: dict, **fields) -> dict:
    """The handles that make a refusal attributable, from whatever layer has them.

    The payload contributes the shape (`messages` / `tools` counts); the caller
    contributes what it knows about WHICH call this is — the internal route name,
    the endpoint it is bound to, the session, and which writer assembled the
    body. One constructor on purpose: the 2026-11-18 refusal could be tied to no
    session, role or route, and three writers producing three identity shapes
    would put that hole back in a different form.
    """
    return {**fields,
            "messages": len(kwargs.get("messages") or []),
            "tools": len(kwargs.get("tools") or [])}


def refuse_if_body_too_large(kwargs: dict, *, identity: dict | None = None) -> None:
    """Measure the outgoing body once; refuse locally if it is over OUR bound.

    THE ONE GUARD for every writer that assembles a provider request itself.
    There were three, and before this was lifted out of `AIGateway` only the
    first was covered:

      1. `AIGateway._complete_prebuilt` — the gateway funnel (both public
         completions enter there).
      2. `_summarize_chunk` (was in the retired core/meta_agent.py) — the
         compacter, which called `litellm.acompletion` directly and swallowed
         every failure into None.
      3. `_stream_llm` (was in the retired core/meta_agent.py) — the butler's
         streaming turn, through its `_open_stream` attempt.

    Sites 2 and 3 bypassed the gateway entirely, so a body over the bound there
    was forwarded unexamined and died upstream with the same unattributable
    `decoded body exceeds 50331648 bytes` the guard exists to replace. They
    went with the butler; only site 1 remains today, and any new direct
    `litellm.acompletion` caller must call this guard itself. The
    bound, the error type and this message shape live HERE and nowhere else; an
    imported guard keeps them one policy, a second copy in a bypass path drifts.

    The refusal happens before dispatch and before the candidate walk: nothing
    is sent, no endpoint is parked, no retry budget is spent and no failover is
    attempted, because the body is a property of what the caller assembled and
    is identical for every candidate on the route. See OUTGOING_BODY_BOUND_BYTES
    for the measured basis and the margin.
    """
    measured, parts = measure_outgoing_body(kwargs)
    bound = OUTGOING_BODY_BOUND_BYTES
    if measured <= bound:
        return
    identity = dict(identity or body_identity(kwargs))
    largest = max(parts, key=lambda p: p["bytes"]) if parts else None
    error = OutgoingBodyTooLarge(
        measured_bytes=measured, bound_bytes=bound,
        gateway_limit_bytes=GATEWAY_BODY_LIMIT_BYTES,
        parts=parts, identity=identity, largest=largest)
    # Loud on purpose, and one line: the refusal has to be visible in a log that
    # is read after a turn died, which is the half of the 2026-11-18 occurrence
    # that was missing entirely. `caller` names the writer that was refused, so
    # a bypass path's refusal is not attributed to the gateway.
    route, endpoint = identity.get("model_route"), identity.get("endpoint")
    where = " -> ".join(str(x) for x in (route, endpoint) if x)
    print(f"[ai_router] refused outgoing body "
          f"({identity.get('caller') or 'gateway'}"
          f"{f', {where}' if where else ''}, session "
          f"{identity.get('session')}): {measured:,} bytes > {bound:,} bound, "
          f"largest {largest['part'] if largest else '?'} "
          f"({largest['bytes'] if largest else 0:,} bytes)", flush=True)
    raise error


def _carries_image(messages) -> bool:
    """Whether any message in the request has an image_url content block."""
    return any(isinstance(m, dict) and isinstance(m.get("content"), list)
               and any(isinstance(b, dict) and b.get("type") == "image_url" for b in m["content"])
               for m in messages or ())


class AIGateway:
    """
    AItelier 统一模型路由网关
    拦截本地 JSON 配置中的自定义 Provider，并自动降级为 OpenAI 兼容协议发起请求。
    """

    def __init__(self, model_name: str, config_path: str | None = None,
                 enable_thinking: bool = False, thinking_effort: str | None = None,
                 temperature: float = 0.2, max_output_tokens: int = 8192,
                 routes_path: str | None = None):
        model_name = resolve_agent_model(model_name)
        self.enable_thinking = enable_thinking
        self.thinking_effort = thinking_effort
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        # Phase 0 cache telemetry: usage of the most recent completion.
        self.last_usage: dict = {}
        # Fingerprint the sanitized request at the final adapter boundary. The
        # DPE trace pairs this with provider cache usage for the same request.
        self.last_outbound: dict | None = None
        # One gateway owns one conversation; retain routing identity across turns
        # and endpoint failovers, never share it between independent gateways.
        self._opencode_session_id = uuid.uuid4().hex
        # Optional liveness hook, set by the host after construction: called
        # with {"chars", "elapsed", "served_by"} every ~_PROGRESS_EVERY_S
        # while a completion streams (see _call_llm). Runs on the LLM worker
        # thread; exceptions are swallowed there.
        self.on_progress = None
        # Low-frequency invocation boundaries, persisted by the host trace.
        # Unlike streaming progress, these run on the waiting controller.
        self.on_completion = None
        from core.model_routes import config_or_example
        self._config_path = config_path or config_or_example("llm_providers.json")

        # An agent_config may name an INTERNAL model ("flash"); resolve it to
        # the ordered list of concrete provider/model endpoints that can serve
        # it. A concrete name resolves to itself, so this is a no-op for every
        # config that has not opted in. See core/model_routes.py.
        from core.model_routes import get_routes
        self.internal_model = model_name
        self._routes_path = routes_path
        self._candidates = get_routes(routes_path).resolve(model_name, rotate=True)
        self._failovers: list[tuple[str, str]] = []   # (from_model, why)
        # Epoch seconds after which return_to_earlier() may move this gateway
        # back up its candidate list; None while it has nothing to return to.
        self._return_after: float | None = None
        self._context_failed_over = False
        # Cleared for good the first time an endpoint rejects the thinking-off
        # keys — see `_apply_binding`'s else branch and `_complete_prebuilt`.
        self._suppress_thinking = True
        # Set once a 400 named an injected generation parameter and that key
        # was dropped for the retry. Bounds the self-correction to ONE extra
        # call per CALL: a second refusal is a real request-shaped failure.
        self._dropped_injected_param: str | None = None
        # ... and the refusals are REMEMBERED PER ENDPOINT, because
        # `_apply_binding` writes those keys afresh on every turn of the
        # session. A gateway that only budgeted the drop per call would send the
        # refused key again on the next turn, be refused again, and — the drop
        # already spent — die there. Measured 2026-11-22 on the worker route:
        # every native child that drew an `opencodego*/beam-free` candidate
        # answered one turn after dropping `extra_body.thinking` and then ended
        # with `Unexpected end of JSON input` (the SSE body truncated by the
        # 400). Keyed by `active_model`, so a failover onto an endpoint that
        # never refused anything still gets the key.
        #
        # The value is that endpoint's refused names, comma-joined — ALL of
        # them, not the first one: an endpoint is sticky for the whole step, so
        # a second refusal there would otherwise cost a second 400 every time
        # the session reached it again. Read it through `_refused_names`.
        self._refused_params: dict[str, str] = {}
        # Endpoints whose flex binding failed and fell back to the standard
        # service tier for this gateway. Sticky so tenacity's retries and later
        # turns do not re-probe the failing flex tier.
        self._flex_fallback_endpoints: set[str] = set()
        self._burst_hits = 0
        # Start at the first candidate whose usage window is not already known
        # to be spent, so a fresh gateway does not re-discover the same
        # exhausted plan once per step.
        self._candidate_ix = self._next_usable(0)
        self._bind(self._candidates[self._candidate_ix])

        # Process-wide litellm settings. They live at the END of __init__ so
        # every gateway re-asserts them; a refactor once orphaned them past a
        # `return` and they silently stopped running (caught in review
        # 2026-08-26). `drop_params` matters more than it looks: with it False,
        # an unrecognised TOP-LEVEL param raises UnsupportedParamsError instead
        # of being dropped — which is how the qwen `reasoning_effort` failure
        # surfaced as a loud crash. Restoring it does NOT make the extra_body
        # routing in _build_kwargs unnecessary: dropping the effort silently is
        # worse than raising, and extra_body is the only path that actually
        # delivers it.
        litellm.telemetry = False
        litellm.drop_params = True

    def _next_usable(self, start: int) -> int:
        """First candidate index >= start that is not cooling down.

        Falls back to `start` when every remaining candidate is parked. Degrading
        to "try it anyway" rather than "refuse" is deliberate: a mis-parsed reset
        timestamp must never be able to make the system unrunnable, and the
        provider is the authority on its own quota — let it answer.
        """
        try:
            with open(self._config_path, "r", encoding="utf-8") as f:
                provs = json.load(f)
        except (OSError, ValueError):
            provs = None    # no registry to check against — let everything try
        first_keyed = None
        for i in range(start, len(self._candidates)):
            c = self._candidates[i]
            if provs is not None and c.split("/", 1)[0] not in provs:
                # Unregistered: handing it to litellm raises a client-side
                # BadRequestError that deliberately does NOT fail over, so the
                # gateway would die with healthy candidates still queued.
                # (provs=None — unreadable registry — falls open: let it try.)
                continue
            # Skip a candidate whose provider declares a key that has no
            # value. Before rotation this could not happen on a correctly
            # provisioned install (the FIRST candidate's key is the required
            # one); with rotation, a pool member becomes the first bound
            # endpoint on ~1/n of steps, and binding a keyless one buys a
            # guaranteed AuthenticationError + failover on every such step —
            # paid latency and trace noise for a call that cannot succeed.
            # Missing key file = "this provider is unused"; honor it here too.
            # LOUDLY: the old path failed over with a printed line and a
            # failed_over_from trace mark, and a silent skip reads as "the
            # cheap provider is fine" while the fallback quietly pays.
            if provs is not None:
                key_env = (provs.get(c.split("/", 1)[0]) or {}).get("api_key_env")
                if key_env and not _read_secret(key_env):
                    # Once per (candidate, key) per process: _next_usable runs
                    # per step + per failover, and a permanently keyless pool
                    # member would otherwise print the identical line on every
                    # step of every run — spam that drowns the failover print
                    # this is meant to match. (Keyless is never a degrade
                    # fallback either: it cannot serve.)
                    if (c, key_env) not in _warned_keyless:
                        _warned_keyless.add((c, key_env))
                        print(f"[ai_router] skip {c}: no key — create "
                              f"~/.aitelier-secrets/{key_env} to enable it")
                    continue
            if first_keyed is None:
                first_keyed = i      # registered + keyed, maybe parked
            if _endpoint_available(c):
                return i
        # Everything usable is parked (or nothing is usable). Degrade to "try
        # it anyway" — but prefer the first candidate that at least HAS a key:
        # a parked endpoint might answer (parking is prose-parsed guesswork),
        # a keyless one cannot.
        return first_keyed if first_keyed is not None else start


    def _bind(self, concrete_model: str) -> None:
        """Point this gateway at ONE concrete provider/model.

        Every provider-specific behaviour downstream (`_cache_control_points`,
        the minimax/deepseek branches in `_build_kwargs`, `_explain_auth`) reads
        the attributes set here, so re-binding mid-life switches all of them
        together and `_build_kwargs` needs no failover awareness.
        """
        self.active_model = concrete_model
        self._burst_hits = 0        # a new endpoint starts with a clean count
        self.api_base = None
        self.api_key = None
        # Set to the key's NAME when a provider wants one and it is
        # absent, so the failure can say what to configure.
        self.missing_key_env = None
        self.litellm_model = concrete_model
        self.provider = None

        # 读取本地 Provider 注册表
        if os.path.exists(self._config_path) and '/' in concrete_model:
            provider, actual_model = concrete_model.split('/', 1)
            self.provider = provider

            with open(self._config_path, "r", encoding="utf-8") as f:
                providers = json.load(f)

            if provider in providers:
                cfg = providers[provider]
                self.api_base = cfg.get("base_url")

                # 动态提取环境变量中的 API Key
                key_env = cfg.get("api_key_env")
                if key_env:
                    self.api_key = _read_secret(key_env)
                    # Remember WHICH key was wanted. Without this, a missing key
                    # surfaces as the provider's own 401 several layers away —
                    # a true sentence about authentication that never names the
                    # secret file the deployment forgot to create.
                    self.missing_key_env = None if self.api_key else key_env

                # Use LiteLLM's native provider when available (minimax, etc.).
                try:
                    _, native_provider, _, _ = litellm.get_llm_provider(concrete_model)
                    if native_provider and native_provider != "openai":
                        self.litellm_model = concrete_model
                    else:
                        self.litellm_model = f"openai/{actual_model}"
                except Exception:
                    self.litellm_model = f"openai/{actual_model}"

    # ── cache telemetry ──────────────────────────────────────────────

    @staticmethod
    def _extract_usage(response) -> dict:
        """Pull token + prompt-cache stats from a completion response.

        Normalizes across providers:
          - DeepSeek: usage.prompt_cache_hit_tokens / prompt_cache_miss_tokens
          - OpenAI-style: usage.prompt_tokens_details.cached_tokens
          - neither (Ollama Cloud): cache fields are None = UNKNOWN, not zero
        Cache-hit tokens on DeepSeek bill at ~1/10th, so hit_ratio is the
        key cost lever this telemetry measures. Returns {} if no usage.
        """
        usage = getattr(response, "usage", None)
        if not usage:
            return {}

        def _num(v):
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        try:
            prompt_tokens = _num(getattr(usage, "prompt_tokens", None)) or 0
            completion_tokens = _num(getattr(usage, "completion_tokens", None)) or 0
            # completion_tokens INCLUDES reasoning_tokens on DeepSeek (verified
            # against the live API: a capped turn reports completion_tokens ==
            # max_tokens == reasoning_tokens with empty content). Recording the
            # split is what makes "reasoning ate the whole budget" visible in a
            # trace instead of looking like an ordinary short answer.
            completion_details = getattr(usage, "completion_tokens_details", None)
            reasoning_tokens = (_num(getattr(completion_details, "reasoning_tokens", None))
                                if completion_details else None)

            # DeepSeek exposes explicit hit/miss split.
            hit = _num(getattr(usage, "prompt_cache_hit_tokens", None))
            miss = _num(getattr(usage, "prompt_cache_miss_tokens", None))
            # OpenAI-style nests cached count under prompt_tokens_details.
            if hit is None:
                details = getattr(usage, "prompt_tokens_details", None)
                cached = _num(getattr(details, "cached_tokens", None)) if details else None
                if cached is not None:
                    hit = cached
                    miss = prompt_tokens - cached

            if not prompt_tokens and hit is None:
                return {}

            if hit is None and miss is None:
                # The provider said NOTHING about caching. `hit = 0, miss =
                # prompt_tokens` would record that as "the entire prompt missed
                # cache" — a positive claim, and a measurably false one: on
                # 2026-09-01 Ollama Cloud (ollamacloud/* in model_routes) was
                # observed returning a usage object holding only prompt/
                # completion/total tokens — no details object under any name —
                # while a controlled warm/cold latency A/B showed it genuinely
                # does prefix-cache (~2x prefill speedup). Silence is UNKNOWN,
                # so it is recorded as None: an unknown turn must stay out of
                # BOTH sides of every aggregate ratio rather than being summed
                # in as a miss and dragging the ratio down. None is the
                # vocabulary the aggregation sites already use for an undefined
                # ratio, so it carries all the way to the UI.
                hit_ratio = None
            else:
                hit = hit or 0
                miss = miss if miss is not None else (prompt_tokens - hit)
                miss = max(miss, 0)
                hit_ratio = round((hit / prompt_tokens) if prompt_tokens else 0.0, 4)
            out = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cache_hit_tokens": hit,
                "cache_miss_tokens": miss,
                "hit_ratio": hit_ratio,
            }
            if reasoning_tokens is not None:
                out["reasoning_tokens"] = reasoning_tokens
            return out
        except (TypeError, ValueError):
            return {}

    # ── shared kwargs builder ────────────────────────────────────────

    @staticmethod
    def _sanitize_messages(messages: list[dict]) -> list[dict]:
        """P1-1: guard against empty/whitespace message content.

        Some providers (notably Deepseek) reject a request with
        `BadRequestError: Prompt must contain ...` when any turn has empty
        content. Rather than drop turns (which can break role alternation),
        replace empty content with a single-space sentinel. Messages that carry
        tool_calls / tool results legitimately may have empty content and are
        left untouched.
        """
        cleaned: list[dict] = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            has_tools = bool(m.get("tool_calls")) or m.get("role") == "tool"
            if not has_tools and (content is None or
                                  (isinstance(content, str) and not content.strip())):
                m = {**m, "content": " "}
            if isinstance(m.get("tool_calls"), list):
                calls = [_normalized_tool_call(tc) for tc in m["tool_calls"]]
                if any(new is not old for new, old in zip(calls, m["tool_calls"])):
                    m = {**m, "tool_calls": calls}
            cleaned.append(m)
        return cleaned

    def declared_input_window(self) -> int | None:
        """The active endpoint's configured input ceiling, if one is known."""
        try:
            with open(self._config_path, "r", encoding="utf-8") as f:
                providers = json.load(f)
        except (OSError, ValueError):
            return None
        return _endpoint_window(self.active_model, providers)

    def estimate_request_tokens(self, messages: list[dict],
                                tools: list[dict] | None = None) -> int:
        """Estimate the exact adapter payload without issuing a paid request.

        LiteLLM supplies the model tokenizer when it knows one. Custom aliases
        can be absent from its registry, so the deterministic character fallback
        is deliberately conservative and includes the tool schema.
        """
        clean = self._sanitize_messages(messages)
        try:
            count = int(litellm.token_counter(
                model=self.litellm_model, messages=clean) or 0)
        except Exception:
            count = (len(_canonical_request_value(clean)) + 2) // 3
        if tools:
            count += (len(_canonical_request_value(tools)) + 2) // 3
        return count

    def _cache_control_points(self):
        """Return LiteLLM cache_control_injection_points for explicit-cache
        providers (Anthropic family), else None.

        Marks the system message (tools + system) and the LAST message. The
        system point alone caches only the fixed head: in an agent loop the
        history after it grows every turn and was re-billed at full input
        price each time. The last-message point writes the whole conversation
        to the cache, and the next turn — the same messages plus one more —
        reads it back. DeepSeek/Minimax/OpenAI use automatic prefix caching and
        are deliberately excluded — sending them a cache_control field is at
        best ignored and at worst rejected.
        """
        model = (self.litellm_model or "").lower()
        is_anthropic = self.provider == "anthropic" or "claude" in model or "anthropic" in model
        if not is_anthropic:
            return None
        return [{"location": "message", "role": "system"},
                {"location": "message", "index": -1}]

    def escalate_output_cap(self) -> int | None:
        """Double this gateway's output cap, clamped to OUTPUT_CAP_CEILING.

        Called when a turn was truncated having emitted only reasoning. On
        DeepSeek `max_tokens` bounds reasoning and visible output together, so
        such a turn did not *choose* to stay silent — it ran out of room before
        it could speak. Reissuing it unchanged necessarily reproduces the same
        outcome, and the cap is the single setting that caused it, so raising
        the cap is what makes the retry a genuinely different call.

        Returns the new cap, or None when already at the ceiling — the caller
        then knows it has no escalation left and should stop expecting the
        retry to behave differently.
        """
        if self.max_output_tokens >= OUTPUT_CAP_CEILING:
            return None
        self.max_output_tokens = min(self.max_output_tokens * 2,
                                     OUTPUT_CAP_CEILING)
        return self.max_output_tokens

    # ── Sticky failover across the internal model's candidates ───────

    # A TOTAL-CALL budget, deliberately NOT derived from the per-request
    # `timeout` in kwargs: the two measure different things. That timeout is
    # httpx's READ timeout — the maximum GAP between received bytes — and it
    # works; measured against a socket that sends a partial body and then goes
    # quiet, `timeout=3.0` raises litellm.Timeout at exactly 3.0s on the same
    # deepseek/custom-httpx path that hung. What it cannot catch is a response
    # that keeps trickling: every byte resets the gap, so a call can run
    # forever without ever being silent for 300s.
    #
    # Sized from measured healthy calls on this deployment, not guessed:
    # consecutive completions inside a step land 4-6s apart, and the slowest
    # observed were 90-102s. 900s is ~9x the worst healthy call, so this cannot
    # fire on "slow"; it fires on "never finishes".
    _WALL_CAP_S = float(os.getenv("AITELIER_LLM_WALL_CAP_S") or 900.0)

    # Seconds between on_progress ticks while a completion streams.
    _PROGRESS_EVERY_S = 3.0

    @staticmethod
    def _chunk_len(chunk) -> int:
        """Characters this stream chunk contributed (content + reasoning +
        tool-call arguments) — the liveness signal, not a token count."""
        try:
            delta = chunk.choices[0].delta
        except (AttributeError, IndexError):
            return 0
        n = (len(getattr(delta, "content", None) or "")
             + len(getattr(delta, "reasoning_content", None) or ""))
        for tc in (getattr(delta, "tool_calls", None) or []):
            fn = getattr(tc, "function", None)
            if fn is not None:
                n += len(getattr(fn, "arguments", None) or "")
        return n

    def _call_llm(self, kwargs: dict, *, endpoint=_UNSET_CAPTURE,
                  progress=_UNSET_CAPTURE, stop=None):
        """The provider call itself, on the bounded worker thread.

        Streams by default — not to show tokens, but because chunk arrival is
        the only signal that can distinguish a long completion from a wedged
        one from OUTSIDE the call (the 2026-08-27 trickle hang was invisible
        precisely because nothing measured arrival). Chunks are re-assembled
        into the exact non-streaming response shape — verified live against
        ark / qwen / opencodego: content, tool_calls (parseable args),
        reasoning_content, usage incl. cache fields all survive
        stream_chunk_builder — so nothing downstream can tell the difference.

        `on_progress` (optional, set by the host after construction) gets a
        small dict every ~_PROGRESS_EVERY_S while chunks arrive. It runs on
        this worker thread and must never break the call — exceptions are
        swallowed. AITELIER_LLM_STREAM=0 reverts to the plain call.

        `endpoint` / `progress` / `stop` are the per-invocation capture made by
        `_completion_bounded` BEFORE this worker was submitted: the endpoint
        this attempt was dispatched to, the progress callback in force then,
        and an Event the controller sets once it stops waiting. This worker
        may outlive its controller (the wall cap abandons it, it is never
        joined) while failover rebinds `self.active_model` and the host may
        swap `self.on_progress` for the replacement attempt — so a late chunk
        or `llm_done` must neither read those mutable fields nor emit once the
        controller is gone. Called directly (no capture given), the values
        are read once at entry.
        """
        if endpoint is _UNSET_CAPTURE:
            endpoint = self.active_model
        if progress is _UNSET_CAPTURE:
            progress = getattr(self, "on_progress", None)
        if os.getenv("AITELIER_LLM_STREAM", "1") == "0" or kwargs.get("stream"):
            return litellm.completion(**kwargs)
        import time as _t
        skwargs = dict(kwargs)
        skwargs["stream"] = True
        skwargs["stream_options"] = {"include_usage": True}
        chunks: list = []
        chars = 0
        t0 = _t.monotonic()
        next_note = 0.0     # first chunk ticks immediately → "it's alive"

        def emit(payload: dict) -> None:
            if progress is None or (stop is not None and stop.is_set()):
                return
            try:
                progress({**payload, "served_by": endpoint})
            except Exception:
                pass

        # Dispatch announcement: between here and the first chunk the
        # server is queueing + prefilling (26:1 prefill:decode on this
        # workload — tens of seconds on a cache miss), and without this
        # tick that whole window shows as unexplained blank.
        emit({"phase": "llm_start"})
        for chunk in litellm.completion(**skwargs):
            chunks.append(chunk)
            chars += self._chunk_len(chunk)
            now = _t.monotonic()
            if now >= next_note:
                next_note = now + self._PROGRESS_EVERY_S
                emit({"phase": "llm", "chars": chars,
                      "elapsed": round(now - t0, 1)})
        # The stream ended — tell watchers to clear the line NOW instead of
        # letting a stale "generating" linger through tool execution until the
        # client-side expiry.
        emit({"phase": "llm_done", "chars": chars,
              "elapsed": round(_t.monotonic() - t0, 1)})
        if not chunks:
            # A stream that opened and closed with zero chunks is an endpoint
            # failure — route it like one (APIConnectionError is in
            # FAILOVER_EXCEPTIONS) instead of handing the builder nothing.
            raise litellm.exceptions.APIConnectionError(
                message="stream closed before the first chunk",
                llm_provider=str(self.provider or ""),
                model=str(endpoint or ""),
            )
        return litellm.stream_chunk_builder(chunks,
                                            messages=kwargs.get("messages"))

    def _completion_bounded(self, kwargs: dict):
        """`litellm.completion` under a TOTAL-time cap, which its timeout is not.

        Measured 2026-08-27 on run 8305b1e3 (jinyong-aim, step 2): the step
        produced no trace for 35 minutes and py-spy caught the worker parked at

            read (ssl.py) <- _receive_response_body (httpcore/_sync/http11.py)
            <- post (litellm .../http_handler.py) <- _complete_deepseek
            <- _complete_prebuilt (core/ai_router.py) <- turn (core/agents.py)

        The obvious reading — "the 300s timeout is broken" — is WRONG, and the
        experiment says so: against a socket that sends a partial body and then
        goes quiet, this same deepseek/custom-httpx path raises litellm.Timeout
        at exactly `timeout` (3.0s for timeout=3.0). The provider log agrees
        from the other side: exactly ONE litellm.completion was dispatched in
        those 35 minutes. A fired timeout would have failed over and dispatched
        a second one.

        Both facts hold together only one way: bytes kept arriving. `timeout` is
        httpx's READ timeout — the maximum GAP between bytes — so a response
        that trickles resets it forever. The call was not silent; it was
        useless. That distinction matters, and it is why this cap is on TOTAL
        time and is not derived from `timeout`.

        Raises `litellm.Timeout`, which is already in FAILOVER_EXCEPTIONS, so a
        trickling endpoint fails over to the next candidate exactly like a
        refused connection does — no new error path to route.

        The abandoned thread stays blocked on the socket until the peer or the
        OS closes it. That is the price and it is deliberate: an orphaned thread
        costs one file descriptor and is bounded by the retry count; an
        unbounded wait costs the whole run.
        """
        cap = self._WALL_CAP_S
        # Capture this attempt's identity BEFORE the worker exists, so a worker
        # still queued when failover rebinds the gateway cannot pick up the
        # replacement's endpoint or callback.
        endpoint = self.active_model
        progress = getattr(self, "on_progress", None)
        stop = threading.Event()
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="llm-call")
        try:
            future = pool.submit(self._call_llm, kwargs, endpoint=endpoint,
                                 progress=progress, stop=stop)
            try:
                return future.result(timeout=cap)
            except _FutureTimeout as e:
                raise litellm.exceptions.Timeout(
                    message=(
                        f"No completion after {cap:.0f}s of wall clock. The "
                        f"request carried timeout={kwargs.get('timeout')}, which "
                        f"is the READ timeout (max gap between bytes) and cannot "
                        f"catch a response that trickles without ever going "
                        f"quiet. Abandoned; failing over."),
                    model=str(endpoint or kwargs.get("model") or ""),
                    llm_provider="aitelier-deadline",
                ) from e
        finally:
            # This controller is done waiting: whatever the worker still emits
            # belongs to an attempt nobody is watching any more.
            stop.set()
            # NEVER wait: the point of the cap is not to block on the thread we
            # just gave up on. `with ThreadPoolExecutor(...)` would join it and
            # reproduce the exact hang this method exists to break.
            pool.shutdown(wait=False)

    def _observed_completion(self, kwargs: dict, *, native: bool):
        """Observe one bounded endpoint attempt, including output validation.

        Capture identity before failover. An abandoned worker may still return,
        but only this controller records its terminal wait outcome; timeout is
        not a claim that the provider request was cancelled.
        """
        import time as _t
        identity = {"invocation_id": uuid.uuid4().hex,
                    "model_route": self.internal_model,
                    "served_by": self.active_model,
                    "wall_cap_s": self._WALL_CAP_S,
                    "native": native}
        observer = getattr(self, "on_completion", None)

        def note(event, **fields):
            if observer is not None:
                try:
                    observer(event, {**identity, **fields})
                except Exception:
                    pass

        t0 = _t.monotonic()
        note("completion_started", outcome="started")
        try:
            response = self._completion_bounded(kwargs)
            _raise_if_refused(response, identity["served_by"])
            if native:
                _raise_if_empty_native(response, identity["served_by"])
            elif not (response.choices[0].message.content or "").strip():
                # Text/JSON callers cannot consume reasoning or tool calls.
                # Fail here before recording success or returning an empty turn.
                raise EmptyProviderResponse(
                    f"{identity['served_by']}: empty text response (no visible text)")
        except BaseException as exc:
            note("completion_finished",
                 outcome="timeout" if isinstance(exc, litellm.exceptions.Timeout) else "error",
                 elapsed_s=round(_t.monotonic() - t0, 3),
                 error_type=type(exc).__name__, error=type(exc).__name__)
            raise
        note("completion_finished", outcome="completed",
             elapsed_s=round(_t.monotonic() - t0, 3))
        return response

    def _body_identity(self, kwargs: dict, *, native: bool) -> dict:
        """What this gateway knows about WHICH call this is.

        The 2026-11-18 refusal could be attributed to nothing: the gateway's own
        message carried a `request_id` nobody on this side could tie to a
        session, a role or a route. These are the handles that exist at this
        layer — the internal route name an agent_config asked for, the concrete
        endpoint bound right now, this conversation's session id (the same one
        sent to OpenCode Go as `x-opencode-session`), and the shape of the
        payload.
        """
        return body_identity(
            kwargs, model_route=self.internal_model, endpoint=self.active_model,
            candidate=f"{self._candidate_ix + 1}/{len(self._candidates)}",
            session=self._opencode_session_id, native=native)

    def _drop_refused_param(self, kwargs: dict, exc: Exception) -> str:
        """Drop the parameter a 400 named, if WE are the ones who injected it.

        The thinking-OFF guard in `_complete_prebuilt` cannot serve a role that
        asked for thinking (it is gated on `not self.enable_thinking`), and it
        never reads what the refusal actually says — it just assumes the
        thinking-off keys were the problem. That leaves the mirror-image
        failure uncovered, and it is the one measured on the worker route: the
        gateway built with `enable_thinking=True` sends `extra_body:
        {thinking: {type: enabled}}`, the pool endpoint answers 400
        ("Unrecognized request argument … thinking"), `BadRequestError` is in
        neither FAILOVER_EXCEPTIONS nor RETRYABLE_EXCEPTIONS, and the step died
        with the SSE stream already open — the client saw only "Unexpected end
        of JSON input".

        So: trust the refusal's own text. If it names a key we injected, remove
        exactly that key and try this endpoint once more; if it names nothing we
        injected, the request is genuinely wrong and raises as before. Bounded
        to one retry per gateway (`_dropped_injected_param`), because a second
        refusal means the key was not the whole story.

        Returns "" when nothing was dropped, i.e. when the caller must raise.
        """
        if self._dropped_injected_param:
            return ""
        if not _is_request_shaped(exc):
            return ""
        name = _named_injected_param(str(exc))
        if not name:
            return ""
        dropped = _drop_injected_param(kwargs, name)
        if not dropped:
            # Named, but this request never carried it — not our 400 to fix.
            return ""
        self._dropped_injected_param = name
        # Remember WHICH endpoint refused it, so the next turn's `_apply_binding`
        # does not put the key back and spend the whole session on 400s. Added
        # to that endpoint's record, never replacing it: a second refused key is
        # a second thing this endpoint will refuse forever.
        endpoint = self.active_model or ""
        self._refused_params[endpoint] = _record_refused(
            self._refused_params.get(endpoint, ""), name)
        # Loud and once, on the same channel as the other degradations: a step
        # that suddenly thinks (or stops declaring an effort) has to be
        # explainable from the log, and `active_model` is the endpoint that
        # refused it. An envelope refusal expands into its members in this same
        # line (`dropped` names them): one withdrawal, one line, everything it
        # took with it.
        print(f"[ai_router] {self.active_model} rejected an injected "
              f"generation parameter ({type(exc).__name__}); dropped "
              f"{dropped} and retrying once: {str(exc)[:160]}", flush=True)
        return dropped

    def _complete_prebuilt(self, kwargs: dict, *, native: bool = False):
        """One completion, walking this model's candidates on endpoint errors.

        STICKY, never round-robin. Once a candidate answers, the gateway stays
        bound to it — and a gateway lives for one step (AgentFactory builds it
        per `create_agent`), so every turn of a multi-turn step hits the same
        endpoint. Two reasons, both load-bearing:

        1. Prefix caches are per-provider. Measured over this repo's whole trace
           history: 464M input tokens at an 89.4% cache-hit rate, against 18M
           output — a 26:1 prefill:decode workload. Alternating providers turns
           cached input into full-price input; at a 50% hit rate the full-price
           volume goes from 49M to ~232M. No per-token plan discount survives
           that, so spreading quota must happen at a granularity COARSER than a
           step (per run / per project), never per call.
        2. DeepSeek requires the assistant's `reasoning_content` to be replayed
           in every subsequent turn once `tools` is present, or the API returns
           400. Mid-step provider changes cannot guarantee that field survives
           in a form the new endpoint accepts.

        Raises the LAST error once the candidates are exhausted, so the caller
        still sees a real provider error (and `_explain_auth` can still name the
        missing secret).

        THE OUTGOING-BODY GUARD IS CALLED HERE, and this is the funnel for a
        structural reason rather than a convenient one. Everything below is a
        private chain with exactly one entry point:

            _complete_prebuilt            <-- both public calls enter here
              -> _observed_completion     (per candidate attempt)
                -> _completion_bounded    (worker thread + wall cap)
                  -> _call_llm            (the only litellm.completion in this module)

        `generate` and `generate_native` are the module's only public
        completions, and both reach litellm through this line and no other. So a
        check placed here cannot be routed around by adding a call site later,
        whereas one placed in `_build_kwargs` would measure an INCOMPLETE body:
        `generate_native` adds `tools`/`tool_choice` and `generate` adds
        `response_format` AFTER the kwargs are built, and those are exactly the
        parts big payloads are made of. Placing it below (in
        `_observed_completion` or `_call_llm`) would also run it once per
        candidate: the same body would be measured again for every failover,
        paying the same pass to rediscover the same number.

        The guard itself is `refuse_if_body_too_large` at module level, since
        the retired core/meta_agent.py called `litellm.acompletion` directly at
        two sites and needed the same policy; see its docstring for the writers
        it covered.
        """
        refuse_if_body_too_large(
            kwargs, identity=self._body_identity(kwargs, native=native))
        # The self-correction is budgeted per CALL, not per gateway: one refused
        # key per turn is a degradation the endpoint can live with, while a
        # budget left spent from an earlier turn would kill this one outright.
        self._dropped_injected_param = None
        while True:
            try:
                response = self._observed_completion(kwargs, native=native)
            except FAILOVER_EXCEPTIONS as e:
                if self._fall_back_from_flex(e):
                    self._apply_binding(kwargs)
                    continue
                if not self._failover(e):
                    # Name the endpoints that would have to reopen. The escaping
                    # error is the LAST candidate's, and the scheduler parks on
                    # it — but "when can this model work again" is the EARLIEST
                    # of the whole list, and the scheduler cannot know the list
                    # from an exception alone. Without this it took the minimum
                    # over every parked endpoint in the process, including ones
                    # belonging to models this project never calls: a 5-minute
                    # window on the vision judge would cut a 5-hour hold on
                    # flash, and the run would burn its retries waking into a
                    # still-spent plan.
                    # Stamped on the object actually RAISED: _explain_auth
                    # may wrap into a new exception, and an attribute set on the
                    # original would not survive that.
                    exc = self._explain_auth(e)
                    exc._aitelier_candidates = list(self._candidates)
                    raise exc from e
                self._apply_binding(kwargs)
                continue
            except litellm.exceptions.ContextWindowExceededError as e:
                # Not an outage and not purely request-shaped — see
                # _failover_context. Walk only to a bigger declared window;
                # when there is none, this is a real request-shaped failure and
                # raises like any other.
                if not self._failover_context(
                        f"{type(e).__name__}: {str(e)[:200]}"):
                    raise self._explain_auth(e) from e
                self._apply_binding(kwargs)
                continue
            except Exception as e:
                # Spent Anthropic credit, an observed Anthropic API spend-limit
                # refusal and invalid/expired Ark CodingPlan entitlement arrive
                # as 400s: endpoint failures dressed as request errors. So is a
                # spent Vercel Token Pass or a model the provider retired.
                # Reuse the bounded candidate walk
                # and cooldown.
                if (_is_spent_credit(e) or is_spend_limit_refusal(e)
                        or _is_retired_model(e)):
                    if not self._failover(e):
                        exc = self._explain_auth(e)
                        exc._aitelier_candidates = list(self._candidates)
                        raise exc from e
                    self._apply_binding(kwargs)
                    continue
                # Request-shaped failure (bad params, unsupported args): every
                # candidate would reject it identically.
                #
                # Unless WE put the bad param there. The thinking-off keys are
                # vendor extensions, and an endpoint that refuses one answers
                # 400 — which is in neither FAILOVER_EXCEPTIONS nor
                # RETRYABLE_EXCEPTIONS, so it would kill the step outright.
                # Measured 2026-08-30 no endpoint on any route rejects the pair
                # this sends, but the rotation head of four routes (qwen/*)
                # could not be measured — its plan answers 429 until 09-02 — and
                # suppressing thinking is an OPTIMISATION. It is never worth a
                # dead step, so drop it and let that endpoint think: slow beats
                # dead, the same trade the vision gate made for itself before
                # the gateway took this over. Once per gateway, and only for a
                # role that asked for thinking off.
                if (self._suppress_thinking and not self.enable_thinking
                        and "extra_body" in kwargs):
                    self._suppress_thinking = False
                    print(f"[ai_router] {self.active_model} rejected the "
                          f"thinking-off keys ({type(e).__name__}); retrying "
                          f"once without them: {str(e)[:160]}", flush=True)
                    kwargs.pop("extra_body", None)
                    self._apply_binding(kwargs)
                    continue
                # ... and the case that guard cannot serve, because it is
                # gated on thinking being OFF: a role that WANTS thinking has
                # its own keys refused. There the refusal's TEXT has to decide
                # which key goes — see `_drop_refused_param`. Left below the
                # text-blind branch on purpose: the thinking-off path keeps
                # degrading on ANY 400 (two tests pin that), while a
                # thinking-ON role is only retried when the 400 names
                # something AItelier injected. No `_apply_binding` on this
                # path: the endpoint did not change, and rebinding would
                # re-inject exactly the key that was just refused.
                if self._drop_refused_param(kwargs, e):
                    continue
                raise self._explain_auth(e) from e
            # Stamp WHICH endpoint answered onto the usage record. That record
            # is traced per turn (dpe_pipeline: category="usage"), and without
            # this a run's cost cannot be attributed: after a failover every
            # token in the trace looks identical to one served by the preferred
            # endpoint, so "which plan did this run actually spend" has no
            # answer. Only when there IS usage, so the existing `if usage:`
            # guard keeps behaving the same.
            usage = self._extract_usage(response)
            if usage:
                usage["served_by"] = self.active_model
                if self.internal_model != self.active_model:
                    usage["model_route"] = self.internal_model
                if self._failovers:
                    usage["failed_over_from"] = [f for f, _ in self._failovers]
                if self.active_model in getattr(self, "_flex_fallback_endpoints", ()):
                    usage["service_tier_fallback"] = "flex->standard"
                token_usage.record(usage)
            self.last_usage = usage
            # Pre-emptive, on the SUCCESSFUL path: the next turn's prompt is
            # this one plus the answer plus a tool result, so "it fit this
            # time" says nothing about the next.
            self._rebind_if_out_of_headroom((usage or {}).get("prompt_tokens"))
            # A burst tolerance that never resets is a lifetime counter, not a
            # "did it persist" one: two unrelated blips seventeen turns apart in
            # one step would have spent it, and the second failed over with no
            # in-place retry at all. Success is what makes the previous throttle
            # historical.
            self._burst_hits = 0
            return response

    def _fall_back_from_flex(self, exc: Exception) -> bool:
        """Retry this endpoint once at the standard tier after a flex failure.

        Flex is a cheaper best-effort tier; when it fails with a transient
        provider error, the standard tier of the SAME endpoint is the next
        rung, before candidate failover. One retry per endpoint per gateway,
        sticky so later turns and tenacity retries stay on standard rather than
        re-probing flex.
        """
        endpoint = self.active_model or ""
        demoted = getattr(self, "_flex_fallback_endpoints", None)
        if demoted is None:
            demoted = self._flex_fallback_endpoints = set()
        if endpoint in demoted or not isinstance(exc, _FLEX_STANDARD_FALLBACK_ERRORS):
            return False
        if self._binding_service_tier() != "flex":
            return False
        demoted.add(endpoint)
        print(f"[ai_router] flex fallback {self.internal_model or endpoint}: "
              f"{endpoint} failed with {type(exc).__name__}; retrying once at "
              f"the standard tier (no service_tier)", flush=True)
        return True

    def _failover(self, exc: Exception) -> bool:
        """Advance to the next usable candidate. False when none is left.

        A SPENT WINDOW is remembered, a transient error is not. `is_quota_exhausted`
        distinguishes them — both arrive as RateLimitError and only the prose
        says which — because the two want opposite handling: burst throttling
        clears in seconds and the endpoint should stay in rotation, while a
        5-hour window will reject every call until the clock says otherwise.
        """
        failed = self.active_model

        # A BURST 429 clears in seconds; a spent window does not. Both arrive as
        # RateLimitError and only the prose separates them. Failing over on a
        # burst is expensive twice: the binding is sticky for the whole step, so
        # every remaining turn abandons the per-provider prefix cache (26:1
        # prefill:decode at an 89.4% hit rate), and on the glm / smart / vision
        # routes the next candidate is a DIFFERENT MODEL — a transient blip
        # would silently downgrade the step's judge. So retry in place first and
        # only fail over if the throttle persists; tenacity owns the backoff
        # (`_retry_llm_error` deliberately keeps burst 429s retryable).
        if (isinstance(exc, litellm.exceptions.RateLimitError)
                and not is_quota_exhausted(exc)):
            self._burst_hits += 1
            if self._burst_hits < _BURST_TOLERANCE:
                raise exc
        held = ""
        if (is_quota_exhausted(exc) or _is_spent_credit(exc)
                or _is_retired_model(exc)):
            import time as _t
            until = _note_endpoint_spent(failed, exc)
            if until:
                held = f", parked {until - _t.time():.0f}s"

        # Never walk back onto an endpoint this gateway has already failed on.
        # A route may name the same `provider/model` twice on purpose — the
        # duplicate `localqwen/qwen3` in `flash.rotate` is what gives the local
        # box a 2-in-5 share of the rotation head — and the walk is a single
        # forward pass over that list, so a duplicate got tried twice. Measured
        # 2026-08-30 while the box was down for a benchmark:
        #
        #   failover flash: localqwen/qwen3 -> qwen/qwen3.8-flash  (MidStream…)
        #   failover flash: qwen/qwen3.8-flash -> localqwen/qwen3  (RateLimit, parked)
        #   failover flash: localqwen/qwen3 -> opencodego/…-flash  (InternalServer…)
        #
        # Three hops to reach a live endpoint, the middle one certain to fail.
        # Parking does not cover this: it needs `is_quota_exhausted`, and a box
        # that is simply DOWN is not quota-exhausted. Nor is this the transient
        # case — tenacity has already retried, and a burst 429 is retried in
        # place above — so by the time we are here, that endpoint is spent for
        # this call. Skipping keeps the rotation share and drops the wasted call.
        tried = {f for f, _ in self._failovers}
        tried.add(failed)
        nxt_ix = self._next_usable(self._candidate_ix + 1)
        while (self._candidate_ix < nxt_ix < len(self._candidates)
               and self._candidates[nxt_ix] in tried):
            nxt_ix = self._next_usable(nxt_ix + 1)
        if nxt_ix <= self._candidate_ix or nxt_ix >= len(self._candidates):
            return False
        self._candidate_ix = nxt_ix
        nxt = self._candidates[nxt_ix]
        self._failovers.append((failed, f"{type(exc).__name__}: {str(exc)[:200]}"))
        self._bind(nxt)
        import time as _t
        self._return_after = _t.time() + _RETURN_PROBE_EVERY_S
        # Loud on purpose. A silent failover reads as "the cheap provider is
        # fine" while every run is quietly served by the expensive fallback.
        print(f"[ai_router] failover {self.internal_model}: {failed} -> {nxt} "
              f"({type(exc).__name__}{held})", flush=True)
        return True

    def return_to_earlier(self, cold: bool = False) -> bool:
        """Move a failed-over gateway back to an earlier candidate. True if moved.

        For gateways that outlive one step (a DSH session binds once and keeps
        its gateway). Runs at most every _RETURN_PROBE_EVERY_S after a
        failover, and only onto a candidate that is not parked; if that
        candidate still fails, the normal failover walks forward again, which
        is why the failover history is cleared here. Never after a context
        failover: the earlier windows cannot hold this conversation.
        ``cold=True`` (the caller's prompt cache is cold anyway, e.g. right
        after a compaction) skips the interval - only parking still holds.
        """
        import time as _t
        if (self._candidate_ix == 0 or self._return_after is None
                or self._context_failed_over or (not cold and _t.time() < self._return_after)):
            return False
        self._return_after = _t.time() + _RETURN_PROBE_EVERY_S
        i = self._next_usable(0)
        if i >= self._candidate_ix or not _endpoint_available(self._candidates[i]):
            return False
        left = self.active_model
        self._candidate_ix = i
        self._failovers = []
        self._burst_hits = 0
        self._bind(self._candidates[i])
        if i == 0:
            self._return_after = None
        print(f"[ai_router] return {self.internal_model}: {left} -> "
              f"{self.active_model} (earlier candidate is no longer parked)", flush=True)
        return True

    def _failover_context(self, why: str) -> bool:
        """Advance to a candidate whose declared window is BIGGER. Else False.

        An overflow on a small endpoint is a property of the ENDPOINT, not of
        the request: the local llama.cpp candidate serves 131k while the cloud
        candidates behind it take far more, and 1.35% of measured flash calls
        are longer than 131k. Hard-failing those steps on the one endpoint that
        cannot serve them — with usable candidates still queued — is the bug
        this exists to prevent.

        Only bigger windows, never merely "the next one": an equal-or-smaller
        candidate would reject the same prompt, so walking onto it converts one
        clear error into N and spends quota proving what the registry already
        said. A candidate with NO declared ceiling counts as bigger.
        """
        try:
            with open(self._config_path, "r", encoding="utf-8") as f:
                provs = json.load(f)
        except (OSError, ValueError):
            return False        # no registry to compare against — do not guess
        here = _endpoint_window(self.active_model, provs)
        failed = self.active_model
        for i in range(self._candidate_ix + 1, len(self._candidates)):
            w = _endpoint_window(self._candidates[i], provs)
            if here is not None and w is not None and w <= here:
                continue
            if here is None:
                # Already on an endpoint with no declared ceiling: nothing in
                # the registry can be shown to be bigger, so stop rather than
                # replay the prompt at a candidate that may be smaller.
                return False
            self._candidate_ix = i
            nxt = self._candidates[i]
            self._failovers.append((failed, why))
            self._bind(nxt)
            # The earlier candidates are too small for this conversation, and
            # it only grows: never return to them.
            self._context_failed_over = True
            print(f"[ai_router] context-failover {self.internal_model}: "
                  f"{failed} ({here}) -> {nxt} ({w or 'unbounded'})  {why}",
                  flush=True)
            return True
        return False

    def _rebind_if_out_of_headroom(self, prompt_tokens: int | None) -> None:
        """Move to a bigger endpoint BEFORE the next turn is squeezed.

        The wall is not the overflow, it is the asymptote. llama.cpp counts only
        the PROMPT against its context — measured: the same request reports the
        same total whether max_tokens is 512 or 8192 — so a prompt that fits is
        ACCEPTED and the generation is silently clamped to whatever room is
        left. Measured on a t_impl step: turn 17 returned at prompt 130,940 of a
        131,072 window and produced 131 tokens; the next attempt got 51. No
        error ever fired. The agent could neither call a tool nor finish, and
        the step was re-queued after 846s of discarded work.

        So the trigger is HEADROOM, not overflow. Of measured t_impl steps,
        22.1% reach a peak prompt that leaves less than their 32,768-token
        output budget, and only 9.1% actually exceed the window: waiting for
        ContextWindowExceededError would miss the larger half of the problem.

        Never fails the call that just succeeded — this only re-points the
        binding, and `_build_kwargs` applies it on the next turn.
        """
        if not prompt_tokens or not self.max_output_tokens:
            return
        try:
            with open(self._config_path, "r", encoding="utf-8") as f:
                provs = json.load(f)
        except (OSError, ValueError):
            return          # no registry to compare against — do not guess
        window = _endpoint_window(self.active_model, provs)
        if window is None:
            return          # undeclared ceiling: nothing to be out of
        left = window - prompt_tokens
        if left >= self.max_output_tokens:
            return
        self._failover_context(
            f"headroom {left} < max_output_tokens {self.max_output_tokens}")

    def _apply_session_headers(self, kwargs: dict) -> None:
        """OpenCode Go requires a coding-agent UA and stable conversation ID.

        Preserve caller headers without mutating their dict. The routing header
        is provider-owned; remove it when rebinding away. Prefixing the UA lets
        us restore a caller's original value on that same rebind.
        """
        headers = dict(kwargs.get("extra_headers") or {})
        for key in list(headers):
            if key.lower() == "x-opencode-session":
                del headers[key]
        ua_key = next((k for k in headers if k.lower() == "user-agent"), "User-Agent")
        agent = "AItelier/1.0"
        ua = headers.get(ua_key, "")
        if ua == agent or ua.startswith(agent + " "):
            ua = ua[len(agent):].lstrip()
            if ua:
                headers[ua_key] = ua
            else:
                headers.pop(ua_key, None)
        # Also matched on the endpoint: a second OpenCode Go account is
        # registered under its own name (opencodego2, ...) and needs the same
        # session routing.
        if (self.provider == "opencodego"
                or (self.api_base or "").startswith("https://opencode.ai/zen/go/")):
            headers["x-opencode-session"] = self._opencode_session_id
            headers[ua_key] = agent + (" " + ua if ua else "")
        if headers:
            kwargs["extra_headers"] = headers
        else:
            kwargs.pop("extra_headers", None)

    def _binding_effort(self) -> str | None:
        """The effort to declare for the bound endpoint.

        The route table may state the effort FOR THIS ENDPOINT, and it wins
        over the role's: the role names one string for an internal model that
        now spans endpoints whose vocabularies do not overlap. DeepSeek takes
        low/high/max; Qwen3.8's chat template takes low/medium/xhigh and RAISES
        on anything else — `max` comes back a 500 ("Unexpected reasoning effort
        max"), measured on localqwen/qwen3. Resolved at bind time rather than
        at construction because a failover rebinds mid-step, and the new
        endpoint may want a different string for the same intent.
        """
        from core.model_routes import get_routes
        effort = self.thinking_effort
        try:
            per_endpoint = get_routes(self._routes_path).effort_for(
                self.internal_model or "", self.active_model or "")
        except (RuntimeError, OSError, ValueError):
            # An unreadable or malformed TABLE must not break the call — the
            # role's value stands and the request still goes out. Deliberately
            # NOT `except Exception`: the first draft of this caught
            # everything, and the local import of get_routes lives in
            # __init__, so line 948 raised NameError on every call and the
            # swallow turned it into "the route never declares an effort". The
            # tests failed with no error to read.
            per_endpoint = None
        return per_endpoint or effort

    def _binding_service_tier(self) -> str | None:
        """The route table's service tier for the bound endpoint, or None.

        Once a flex binding failed and fell back to standard (see
        `_fall_back_from_flex`), this gateway keeps the endpoint at standard.
        """
        if self.active_model in getattr(self, "_flex_fallback_endpoints", ()):
            return None
        from core.model_routes import get_routes
        try:
            return get_routes(self._routes_path).service_tier_for(
                self.internal_model or "", self.active_model or "")
        except (RuntimeError, OSError, ValueError):
            return None

    def _binding_max_output(self) -> int:
        """The output cap for the bound endpoint: the caller's, or the route
        table's `max_output` for this endpoint when that is larger. Read at
        bind time for the same reason as `_binding_effort`."""
        from core.model_routes import get_routes
        try:
            per_endpoint = get_routes(self._routes_path).max_output_for(
                self.internal_model or "", self.active_model or "")
        except (RuntimeError, OSError, ValueError):
            per_endpoint = None
        return max(self.max_output_tokens, per_endpoint or 0)

    def _apply_binding(self, kwargs: dict) -> dict:
        """(Re)write the keys that depend on WHICH endpoint is bound.

        Split out of `_build_kwargs` so a failover can re-target an
        already-assembled kwargs dict — the caller's own mutations (JSON-mode
        system nudge, `tools`, the `response_format` pop) are preserved, while
        model / credentials / provider quirks follow the new binding. Every key
        it can set, it also CLEARS when the new provider does not want it:
        leaving the previous provider's `api_key` or `cache_control_*` behind is
        how a failover turns one endpoint's outage into a second endpoint's 400.
        """
        self._apply_session_headers(kwargs)
        kwargs["model"] = self.litellm_model
        if "max_tokens" in kwargs:
            kwargs["max_tokens"] = self._binding_max_output()
        # DeepSeek direct reads images through the OpenAI-compatible path (owner
        # 2026-11-23). Whether litellm's native `deepseek/` provider forwards an
        # image depends on the litellm version and its model map: older releases
        # always collapse a content list to a string, newer ones keep it only
        # when the map (fetched at start) says the model takes images, and a
        # collapse drops the image_url blocks with no error. Measured 2026-11-23:
        # through `deepseek/` the model saw 17 prompt tokens and said it could not
        # see an image; through `openai/` (same api_base, key and model id) it
        # read the PNG (219 prompt tokens) and a Chinese A4 page. `openai/`
        # forwards content lists unconditionally. Text-only requests keep the
        # native provider, as before.
        if (self.litellm_model or "").startswith("deepseek/") and _carries_image(kwargs.get("messages")):
            kwargs["model"] = "openai/" + self.litellm_model.split("/", 1)[1]
        for k in ("api_base", "api_key", "cache_control_injection_points",
                  "reasoning_effort", "extra_body", "thinking", "service_tier"):
            kwargs.pop(k, None)
        if self.api_base:
            kwargs["api_base"] = self.api_base
        if self.api_key:
            kwargs["api_key"] = self.api_key
        tier = self._binding_service_tier()
        if tier:
            kwargs["service_tier"] = tier

        # Phase 5: explicit-cache providers (Anthropic family) need a
        # cache_control breakpoint to cache the prefix; auto-cachers
        # (DeepSeek/Minimax/OpenAI) rely on prefix stability and must NOT
        # receive a cache_control field, so this is gated to Anthropic models.
        points = self._cache_control_points()
        if points:
            kwargs["cache_control_injection_points"] = points

        # Native Anthropic speaks neither dialect below. litellm forwards
        # `extra_body` to it as a literal body field, answered with a 400
        # ("extra_body: Extra inputs are not permitted"), and Claude 5.5 also
        # refuses thinking.type=enabled. Its own form is thinking.type=adaptive
        # + output_config.effort, which litellm (1.104) emits from a top-level
        # `reasoning_effort`. Measured 2026-10-07 on claude-haiku-5-5: low /
        # medium / high / xhigh / max accepted, `disabled` honoured.
        if (self.litellm_model or "").startswith("anthropic/"):
            model = self.litellm_model.split("/", 1)[1]
            if model in {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"}:
                # 5.5 removed sampling, including when thinking is disabled.
                kwargs.pop("temperature", None)
                # LiteLLM 1.104 can fetch a catalog whose exact Haiku entry
                # predates release and silently drop output_config.effort.
                # Register only documented capabilities; preserve its pricing.
                litellm.register_model({model: {
                    "litellm_provider": "anthropic",
                    "supports_adaptive_thinking": True,
                    "supports_output_config": True,
                }})
            if self.enable_thinking:
                kwargs.pop("temperature", None)
                effort = self._binding_effort()
                if effort:
                    kwargs["reasoning_effort"] = effort
                else:
                    kwargs["thinking"] = {"type": "adaptive"}
            else:
                kwargs["thinking"] = {"type": "disabled"}
            # The remembered-strip runs on THIS exit too — see
            # `_without_refused_params`. Returning here without it was the
            # measured gap: an anthropic endpoint refused an injected key with a
            # 400, the drop-and-retry survived that turn, and the very next turn
            # rebuilt the key from this branch and was refused again, for the
            # rest of the session.
            return self._without_refused_params(kwargs)

        # Native Gemini: litellm turns a top-level `reasoning_effort` into
        # generationConfig.thinkingConfig.thinkingLevel and `service_tier` into
        # the body's serviceTier (measured 2026-12-13 on gemini-4-neon with
        # litellm 1.105.7: "medium" + "flex" arrive as thinkingLevel=medium and
        # serviceTier=flex). The extra_body form used below would be forwarded
        # as unknown body fields. Thinking cannot be switched off on this
        # family, so a role without thinking sends no thinking key at all.
        if (self.litellm_model or "").startswith("gemini/"):
            if self.enable_thinking:
                kwargs.pop("temperature", None)
                effort = self._binding_effort()
                if effort:
                    kwargs["reasoning_effort"] = effort
            return self._without_refused_params(kwargs)

        # A disabled-thinking failover away from 5.5 restores the configured
        # sampling value that its previous binding could not accept.
        if not self.enable_thinking:
            kwargs.setdefault("temperature", self.temperature)

        # Thinking mode: inject reasoning params, remove incompatible temperature
        if self.enable_thinking:
            kwargs.pop("temperature", None)
            extra_body = {}
            if self.provider == "minimax":
                extra_body["reasoning_split"] = True
            else:
                extra_body["thinking"] = {"type": "enabled"}
            effort = self._binding_effort()
            if effort:
                # ALWAYS through extra_body, never as a top-level param.
                #
                # Two independent reasons, one per provider family:
                #   * DeepSeek — litellm's DeepSeekChatConfig pops
                #     `reasoning_effort` and maps it to a bare
                #     `thinking: {"type": "enabled"}`, dropping the LEVEL
                #     (BerriAI/litellm#27439), so every effort silently
                #     collapses to DeepSeek's default `high`.
                #   * everyone else reached through the openai/ shim — litellm
                #     VALIDATES top-level params against what it believes the
                #     model supports, and it believes nothing about a model it
                #     has never heard of. Measured 2026-08-26: every single
                #     effort value on `qwen/qwen3.8-max` raised
                #     UnsupportedParamsError("openai does not support
                #     parameters: ['reasoning_effort']") before a request was
                #     even sent. That is a CLIENT-side error, so it is not in
                #     FAILOVER_EXCEPTIONS and not a provider fault — it would
                #     simply have killed the step, and it would have appeared
                #     the moment a role with an effort set was routed onto a
                #     non-DeepSeek model.
                #
                # extra_body is forwarded verbatim, which sidesteps both.
                extra_body["reasoning_effort"] = effort
            kwargs["extra_body"] = extra_body
        else:
            # `enable_thinking=False` used to send NOTHING, and nothing is not
            # the same as "do not think". A chat template that reasons by
            # DEFAULT then does the opposite of what the role asked for:
            # Qwen3.8's defaults to xhigh, so `compacter` — whose whole job is
            # to shrink a transcript — reasoned at the highest setting on the
            # 2-in-5 `flash` steps that bind localqwen. The effort table cannot
            # fix that either: it is read inside the branch above, so a role
            # with thinking off never reaches it.
            #
            # It takes BOTH keys because neither works everywhere. Measured
            # 2026-08-30, reasoning tokens on a fixed one-line prompt:
            #
            #   endpoint                    bare   ctk   thinking:disabled
            #   localqwen/qwen3               22     0     22  (ignored)
            #   ark|deepseek/…-v4-flash    12/21  13/27      0
            #   ark|deepseek/…-v4-pro      23/23  21/10      0
            #   opencodego/…-v4-flash         24    26     12  (reseller; partial)
            #   opencodego|ark/glm-5.3…    80/29  29/29    400  <-- rejects it
            #
            # `chat_template_kwargs` is silently ignored wherever it is not
            # understood — no 400 on any of the nine endpoints — so it is
            # unconditional. `thinking` is the same key the enable branch
            # above sends, and GLM accepts `enabled` while rejecting
            # `disabled`; that asymmetry is a vendor bug with no portable way
            # around it, so it gets the one guard below rather than a table of
            # who-gets-what.
            if self._suppress_thinking:
                extra_body = {"chat_template_kwargs": {"enable_thinking": False}}
                if not _rejects_thinking_disabled(self.active_model or ""):
                    extra_body["thinking"] = {"type": "disabled"}
                kwargs["extra_body"] = extra_body
        return self._without_refused_params(kwargs)

    def _without_refused_params(self, kwargs: dict) -> dict:
        """Strip the generation parameters THIS endpoint already refused.

        Called on BOTH exits of `_apply_binding`, including the native-Anthropic
        one that has a dialect of its own and returns early. The two branches
        above rebuild these keys on every turn of the session, so remembering
        the refusal is what keeps the rest of it alive instead of dying one turn
        after the drop-and-retry succeeded — and that has to hold for the keys
        injected OUTSIDE `extra_body` too (`thinking` /
        `reasoning_effort` as top-level parameters), which only the anthropic
        branch sends.

        Silent on purpose — the refusal itself was already printed, once, when
        it happened. Per endpoint, so a failover onto an endpoint that never
        refused anything still gets the key. Every remembered name is stripped,
        and an `extra_body` in the record withdraws the whole envelope.
        """
        endpoint = self.active_model or ""
        for name in _refused_names(self._refused_params.get(endpoint, "")):
            _drop_injected_param(kwargs, name)
        return kwargs

    def _build_kwargs(self, messages: list[dict], **extra) -> dict:
        """Build litellm completion kwargs from state + extra."""
        kwargs = {
            "messages": self._sanitize_messages(messages),
            "temperature": self.temperature,
            "max_tokens": self.max_output_tokens,
            # A2 fix: bound LiteLLM call. Without this, a stalled provider
            # (e.g. deepseek v4-flash hung on 2nd native turn) blocks the
            # asyncio loop for the litellm default 6000s before failing.
            # 300s (5 min) + tenacity retry (3x exp backoff) caps a single
            # failure burst at ~34s; even worst-case 3 failures = ~15 min.
            "timeout": 300.0,
        }
        self._apply_binding(kwargs)
        kwargs.update(extra)
        self._apply_session_headers(kwargs)
        return kwargs

    # ── JSON mode (existing) ─────────────────────────────────────────

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=10),
        retry=retry_if_exception(_retry_llm_error),
        reraise=True
    )
    def generate(self, system_prompt: str, user_prompt: str,
                 is_json_mode: bool = False) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]
        kwargs = self._build_kwargs(messages)
        if is_json_mode:
            kwargs["response_format"] = {"type": "json_object"}
            # Deepseek (and some others) reject json_object response_format unless
            # the prompt literally contains the word "json". Inject a hint if the
            # caller's prompts don't already mention it.
            msgs = kwargs["messages"]
            if not any("json" in str(m.get("content", "")).lower() for m in msgs):
                for m in msgs:
                    if m.get("role") == "system":
                        m["content"] = (str(m.get("content", "")).rstrip()
                                        + "\n\nRespond with valid JSON.")
                        break
                else:
                    msgs.append({"role": "system",
                                 "content": "Respond with valid JSON."})

        self.last_outbound = _observe_request_prefix(
            kwargs["messages"], kwargs.get("tools"), self.last_outbound,
            self.active_model)
        requested_endpoint = self.active_model
        response = self._complete_prebuilt(kwargs)   # sets self.last_usage
        # Same trusted host callback as generate_native: the final sanitized
        # messages of a request that actually completed successfully.
        observer = getattr(self, "on_messages_presented", None)
        if callable(observer):
            observer(kwargs["messages"])
        if self.last_outbound is not None:
            if self.active_model != requested_endpoint:
                self.last_outbound["append_only"] = False
                self.last_outbound["first_changed_position"] = 0
            self.last_outbound["served_by"] = self.active_model
        return response.choices[0].message.content.strip()

    def _explain_auth(self, e: Exception) -> Exception:
        """Prefix a provider AUTH failure with the secret it wanted.

        Only auth failures, and only when this provider's key is genuinely
        absent. The key being None is NOT itself an error — the self-hosted vLLM
        serves without one — so the naming rides on the failure that actually
        happened rather than pre-empting a call that may well succeed.
        """
        if not self.missing_key_env:
            return e
        auth = (litellm.exceptions.AuthenticationError,
                getattr(litellm.exceptions, "PermissionDeniedError", ()))
        if not isinstance(e, auth) and "401" not in str(e):
            return e
        # Name the CONFIG LINE the operator would edit, not just the endpoint
        # that happened to answer. After routing, "provider 'localqwen'" leaves
        # them hunting: nothing in agent_configs says `localqwen` — it says
        # `vision`, and the candidate list in model_routes.json is what put
        # them there. An error that names the resolved endpoint but not the
        # entry that chose it is the exact shape this repo keeps fixing.
        from core.external_deps import missing
        where = (f"Model '{self.litellm_model}' resolves to provider "
                 f"'{self.provider}', which reads it.")
        if self.internal_model != self.active_model:
            others = [c for c in self._candidates if c != self.active_model]
            where += (f"\n\nIt got here from model_routes.json: the internal "
                      f"model '{self.internal_model}' lists "
                      f"{self._candidates}, and candidate "
                      f"{self._candidate_ix + 1} of {len(self._candidates)} "
                      f"('{self.active_model}') is the one being tried"
                      + (f". Remaining: {others}." if others else "."))
        note = missing(self.missing_key_env, where)
        return type(e)(f"{note}\n\nProvider said: {e}") if isinstance(
            e, RuntimeError) else RuntimeError(f"{note}\n\nProvider said: {e}")

    # ── Native tool calling ──────────────────────────────────────────

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=10),
        retry=retry_if_exception(_retry_llm_error),
        reraise=True
    )
    def generate_native(self, messages: list[dict], *,
                        tools: list[dict] | None = None,
                        tool_choice: str = "auto") -> NativeTurn:
        """Single turn with native tool calling.

        Args:
            messages: Accumulated conversation messages
                      (system + user + assistant + tool roles).
            tools: OpenAI-format tool definitions, or None for no tools.
            tool_choice: "auto", "required", "none", or a specific tool dict.

        Returns:
            NativeTurn with model text and parsed tool_calls.
        """
        kwargs = self._build_kwargs(messages)
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice
        # Native tool calling is incompatible with JSON mode response_format
        kwargs.pop("response_format", None)

        self.last_outbound = _observe_request_prefix(
            kwargs["messages"], kwargs.get("tools"), self.last_outbound,
            self.active_model)
        requested_endpoint = self.active_model
        response = self._complete_prebuilt(kwargs, native=True)  # sets self.last_usage
        # Trusted host callback sees the final successfully delivered messages,
        # after native-history projection and provider request sanitization.
        observer = getattr(self, "on_messages_presented", None)
        if callable(observer):
            observer(kwargs["messages"])
        if self.last_outbound is not None:
            if self.active_model != requested_endpoint:
                self.last_outbound["append_only"] = False
                self.last_outbound["first_changed_position"] = 0
            self.last_outbound["served_by"] = self.active_model
        choice = response.choices[0]
        msg = choice.message
        finish_reason = getattr(choice, "finish_reason", "") or ""

        tool_calls = []
        if msg.tool_calls:
            for tc in msg.tool_calls:
                fn = tc.function
                tool_calls.append({
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": fn.name,
                        "arguments": fn.arguments,
                    },
                })

        text = (msg.content or "").strip()
        salvaged_from_content = False

        # Salvage tool calls the model leaked into content as DSML markup
        # instead of returning them as structured tool_calls (DeepSeek). Without
        # this the call is silently dropped and the step later fails validation.
        if not tool_calls and text and "invoke name=" in text:
            salvaged = parse_dsml_tool_calls(text)
            if salvaged:
                tool_calls = salvaged
                text = strip_dsml_markup(text)
                salvaged_from_content = True

        return NativeTurn(
            text=text,
            tool_calls=tool_calls,
            reasoning_content=getattr(msg, "reasoning_content", "") or "",
            truncated=(finish_reason == "length"),
            finish_reason=(finish_reason if isinstance(finish_reason, str)
                           and finish_reason else None),
            tool_calls_salvaged=salvaged_from_content,
        )
