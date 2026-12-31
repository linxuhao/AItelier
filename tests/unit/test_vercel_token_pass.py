"""A spent Vercel Token Pass is an endpoint refusal, not a bad prompt."""
import json
import time

import litellm
import pytest
from core import ai_router, model_routes

VERCEL = 'vercel/deepseek/deepseek-v4.1-flash-1214'
BACKUP = 'backup/deepseek-v4.1-flash'
MESSAGE = ('APIError: OpenAIException - Your Vercel Token Pass credits are used up '
           'until your next billing cycle. Token Pass requests fail rather than '
           'falling back to AI Gateway credits. To use this model on AI Gateway '
           'credits, switch to an AI Gateway API key.')
MSGS = [{'role': 'user', 'content': 'fixture'}]


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv('AITELIER_LLM_STREAM', '0')
    monkeypatch.setenv('FIXTURE_VERCEL_KEY', 'fixture-vercel')
    monkeypatch.setenv('FIXTURE_BACKUP_KEY', 'fixture-backup')
    providers = tmp_path / 'llm_providers.json'
    providers.write_text(json.dumps({
        'vercel': {'base_url': 'https://vercel.invalid', 'api_key_env': 'FIXTURE_VERCEL_KEY'},
        'backup': {'base_url': 'https://backup.invalid', 'api_key_env': 'FIXTURE_BACKUP_KEY'},
    }))
    routes = tmp_path / 'model_routes.json'
    routes.write_text(json.dumps({'driver': [VERCEL, BACKUP]}))
    model_routes.reset_cache()
    ai_router.reset_endpoint_cooldowns()
    def make(model='driver'):
        return ai_router.AIGateway(model, config_path=str(providers), routes_path=str(routes), enable_thinking=True)
    yield make
    model_routes.reset_cache()
    ai_router.reset_endpoint_cooldowns()


def error(message=MESSAGE, provider='openai', status=402):
    return litellm.exceptions.APIError(status_code=status, llm_provider=provider,
                                      model='deepseek/deepseek-v4.1-flash-1214',
                                      message=message)


class Response:
    usage = None
    choices = [type('Choice', (), {'finish_reason': 'stop', 'message':
        type('Message', (), {'content': 'ok', 'tool_calls': None, 'reasoning_content': ''})()})()]


@pytest.mark.parametrize('status', [400, 402, 403])
def test_spent_token_pass_fails_over_once_and_parks(gateway, monkeypatch, status):
    seen = []
    refusal = error(status=status)
    def wire(**kwargs):
        seen.append(kwargs['api_key'])
        if kwargs['api_key'] == 'fixture-vercel':
            raise refusal
        return Response()
    monkeypatch.setattr(litellm, 'completion', wire)
    g = gateway()
    g.generate_native(MSGS)
    assert seen == ['fixture-vercel', 'fixture-backup']
    assert g.active_model == BACKUP
    assert ai_router.is_provider_failure(refusal)
    assert ai_router.endpoint_cooldowns()[VERCEL] - time.time() > ai_router._COOLDOWN_FALLBACK_S
    assert gateway().active_model == BACKUP


def test_spent_token_pass_without_another_endpoint_preserves_error(gateway, monkeypatch):
    refusal = error()
    monkeypatch.setattr(litellm, 'completion', lambda **kw: (_ for _ in ()).throw(refusal))
    with pytest.raises(litellm.exceptions.APIError) as caught:
        gateway(VERCEL).generate_native(MSGS)
    assert caught.value is refusal
    assert ai_router.is_provider_failure(caught.value)
    assert VERCEL in ai_router.endpoint_cooldowns()


@pytest.mark.parametrize('refusal', [
    error('messages.0.content: Field required', status=400),
    error('Vercel Token Pass subscription details missing', status=400),
    error(MESSAGE, provider='unrelated', status=400),
    ValueError(MESSAGE),
])
def test_non_entitlement_errors_do_not_fail_over(gateway, monkeypatch, refusal):
    calls = []
    def wire(**kwargs):
        calls.append(kwargs['api_key'])
        raise refusal
    monkeypatch.setattr(litellm, 'completion', wire)
    with pytest.raises(type(refusal)):
        gateway().generate_native(MSGS)
    assert calls == ['fixture-vercel']
    assert ai_router.endpoint_cooldowns() == {}
    assert not ai_router.is_provider_failure(refusal)
