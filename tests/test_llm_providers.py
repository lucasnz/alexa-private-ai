import pytest

from conftest import FakeLLM  # noqa: F401  (ensures sys.path is set)
import llm_providers as lp
from llm_providers import ChatClient, ConfigError, LLMConfig, LLMError, to_speech


# ---------------------------------------------------------------- config ---

@pytest.mark.parametrize("env, url, model", [
    ({"AI_PROVIDER": "tensorx", "AI_MODEL": "m", "AI_API_KEY": "k"},
     "https://api.tensorx.ai/v1/chat/completions", "m"),
    ({"AI_PROVIDER": "openai", "AI_MODEL": "gpt", "AI_API_KEY": "k"},
     "https://api.openai.com/v1/chat/completions", "gpt"),
    ({"AI_PROVIDER": "ChatGPT", "AI_MODEL": "gpt", "AI_API_KEY": "k"},
     "https://api.openai.com/v1/chat/completions", "gpt"),
    ({"AI_PROVIDER": "openwebui", "AI_BASE_URL": "https://owui.example/", "AI_MODEL": "llama", "AI_API_KEY": "k"},
     "https://owui.example/api/chat/completions", "llama"),
    ({"AI_PROVIDER": "hermes", "AI_BASE_URL": "https://h.example:8443"},
     "https://h.example:8443/v1/chat/completions", "hermes-agent"),
    ({"AI_PROVIDER": "custom", "AI_BASE_URL": "https://x", "AI_CHAT_PATH": "v2/chat", "AI_MODEL": "m"},
     "https://x/v2/chat", "m"),
])
def test_provider_presets(env, url, model):
    cfg = LLMConfig.from_env(env)
    assert (cfg.url, cfg.model) == (url, model)


def test_openai_uses_max_completion_tokens_and_no_temperature():
    cfg = LLMConfig.from_env({"AI_PROVIDER": "openai", "AI_MODEL": "m", "AI_API_KEY": "k"})
    assert cfg.max_tokens_param == "max_completion_tokens"
    assert cfg.temperature is None


def test_temperature_only_sent_when_set():
    base = {"AI_PROVIDER": "hermes", "AI_BASE_URL": "https://h"}
    assert LLMConfig.from_env(base).temperature is None
    assert LLMConfig.from_env({**base, "AI_TEMPERATURE": "0.7"}).temperature == 0.7


@pytest.mark.parametrize("env, msg", [
    ({}, "AI_PROVIDER is required"),
    ({"AI_PROVIDER": "nope"}, "not recognised"),
    ({"AI_PROVIDER": "tensorx", "AI_MODEL": "m"}, "needs AI_API_KEY"),
    ({"AI_PROVIDER": "openai", "AI_API_KEY": "k"}, "AI_MODEL is required"),
    ({"AI_PROVIDER": "openwebui", "AI_MODEL": "m", "AI_API_KEY": "k"}, "AI_BASE_URL is required"),
    ({"AI_PROVIDER": "custom", "AI_BASE_URL": "http://x", "AI_MODEL": "m"}, "plain-HTTP"),
    ({"AI_PROVIDER": "custom", "AI_BASE_URL": "https://x", "AI_MODEL": "m", "AI_EXTRA_BODY": "[1]"}, "JSON object"),
])
def test_config_errors(env, msg):
    with pytest.raises(ConfigError, match=msg):
        LLMConfig.from_env(env)


def test_api_key_hidden_from_repr():
    cfg = LLMConfig.from_env({"AI_PROVIDER": "tensorx", "AI_MODEL": "m", "AI_API_KEY": "sk-secret"})
    assert "sk-secret" not in repr(cfg)


def test_ssm_key_is_fetched_once(monkeypatch):
    import sys, types
    calls = []

    class SSM:
        def get_parameter(self, Name, WithDecryption):
            calls.append(Name)
            return {"Parameter": {"Value": "from-ssm"}}

    boto3 = types.ModuleType("boto3")
    boto3.client = lambda name: SSM()
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setattr(lp, "_ssm_cache", {})
    env = {"AI_PROVIDER": "tensorx", "AI_MODEL": "m", "AI_API_KEY_SSM_PARAM": "/p"}
    assert LLMConfig.from_env(env).api_key == "from-ssm"
    assert LLMConfig.from_env(env).api_key == "from-ssm"
    assert calls == ["/p"]


# ---------------------------------------------------------------- client ---

def _client(fake_llm, **extra):
    env = {"AI_PROVIDER": "custom", "AI_BASE_URL": fake_llm.base_url, "AI_MODEL": "m",
           "AI_ALLOW_HTTP": "true", "AI_API_KEY": "sk-1", **extra}
    return ChatClient(LLMConfig.from_env(env))


def test_request_shape(fake_llm):
    text = _client(fake_llm, AI_EXTRA_BODY='{"reasoning_effort": "low"}').complete(
        [{"role": "user", "content": "hi"}])
    assert text == "Paris is the capital of France."
    req = fake_llm.last
    assert req["path"] == "/v1/chat/completions"
    assert req["headers"]["Authorization"] == "Bearer sk-1"
    assert req["body"]["model"] == "m"
    assert req["body"]["max_tokens"] == 1024
    assert req["body"]["reasoning_effort"] == "low"
    assert req["body"]["stream"] is False


def test_custom_auth_header(fake_llm):
    _client(fake_llm, AI_AUTH_HEADER="X-Api-Key").complete([])
    assert fake_llm.last["headers"]["X-Api-Key"] == "sk-1"
    assert "Authorization" not in fake_llm.last["headers"]


@pytest.mark.parametrize("status, phrase", [
    (401, "credentials"), (404, "model or endpoint"), (429, "rate limiting"), (503, "having problems"),
])
def test_http_errors_are_spoken(fake_llm, status, phrase):
    fake_llm.status = status
    with pytest.raises(LLMError) as e:
        _client(fake_llm).complete([])
    assert e.value.status == status and phrase in e.value.spoken


def test_connection_refused():
    cfg = LLMConfig.from_env({"AI_PROVIDER": "custom", "AI_BASE_URL": "http://127.0.0.1:9",
                              "AI_MODEL": "m", "AI_ALLOW_HTTP": "true"})
    with pytest.raises(LLMError) as e:
        ChatClient(cfg).complete([], timeout=1)
    assert "can't reach" in e.value.spoken


@pytest.mark.parametrize("payload", [{}, {"choices": []}, {"choices": [{"message": {"content": "  "}}]}])
def test_empty_payloads(payload):
    with pytest.raises(LLMError):
        lp.extract_text(payload)


def test_content_parts():
    assert lp.extract_text({"choices": [{"message": {"content": [
        {"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}}]}) == "ab"


# ---------------------------------------------------------------- speech ---

def test_to_speech_strips_markup():
    raw = "<think>plan</think>## Title\n- **Bold** item\n1. See [docs](https://x.y) https://a.b\n```py\nx=1\n```"
    out = to_speech(raw)
    for bad in ("<think>", "plan", "#", "**", "https", "x=1", "["):
        assert bad not in out
    assert "Bold item" in out and "See docs" in out


def test_to_speech_truncates_at_sentence():
    out = to_speech("One sentence here. " * 500, limit=100)
    assert len(out) < 140 and out.endswith("That's the short version.")


def test_debug_http_bodies_opt_in(fake_llm, caplog):
    import logging
    with caplog.at_level(logging.WARNING):
        _client(fake_llm).complete([{'role': 'user', 'content': 'private question'}])
    assert 'private question' not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _client(fake_llm, AI_DEBUG_HTTP_BODIES='true').complete([{'role': 'user', 'content': 'private question'}])
    assert 'AI HTTP request body' in caplog.text
    assert 'AI HTTP response body' in caplog.text
    assert 'private question' in caplog.text
    assert 'Bearer sk-1' not in caplog.text
