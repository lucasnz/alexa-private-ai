import pytest
from llm_providers import ChatClient, LLMConfig, LLMError, ConfigError
import openwebui_agent as agent


def config(**kw):
    return LLMConfig.from_env({"AI_PROVIDER": "openwebui", "AI_BASE_URL": "https://example.org",
        "AI_MODEL": "model", "AI_API_KEY": "secret", "OPENWEBUI_AGENT_MODE": "true",
        "OPENWEBUI_WEB_SEARCH": "true", "OPENWEBUI_TOOL_IDS": "metlink,other",
        "OPENWEBUI_SKILL_IDS": "metlink-transport, other-skill", **kw})


def test_agent_config():
    c = config()
    assert c.agent_mode and c.agent_web_search and c.agent_tool_ids == ("metlink", "other")
    assert c.agent_skill_ids == ("metlink-transport", "other-skill")
    with pytest.raises(ConfigError):
        LLMConfig.from_env({"AI_PROVIDER": "tensorx", "AI_MODEL": "m", "AI_API_KEY": "k",
                            "OPENWEBUI_AGENT_MODE": "true"})


def test_native_agent_flow(monkeypatch):
    calls = []
    def fake_http(base, key, method, path, deadline, body=None, auth_header="Authorization", debug=False):
        calls.append((method, path, body))
        if path == "/api/v1/chats/new":
            return {"id": "chat1"}
        if path == "/api/chat/completions":
            assert body["stream"] is True
            assert body["features"]["web_search"] is True
            assert body["tool_ids"] == ["metlink", "other"]
            assert body["skill_ids"] == ["metlink-transport", "other-skill"]
            assert body["params"]["system"] == "Be brief"
            assert body["chat_id"] == "chat1" and body["session_id"]
            assert body["user_message"]["role"] == "user"
            assert body["messages"][0]["role"] == "system"
            return {"status": True, "run_ids": ["run1"]}
        if path.endswith("/runs"):
            return {"run_ids": []}
        if method == "GET" and path == "/api/v1/chats/chat1":
            aid = calls[1][2]["id"]
            return {"chat": {"history": {"messages": {aid: {"content": "Next train at 5:30."}}}}}
        if method == "DELETE":
            return None
        raise AssertionError((method, path))
    monkeypatch.setattr(agent, "_http", fake_http)
    text = ChatClient(config()).complete([{"role": "system", "content": "Be brief"},
                                         {"role": "user", "content": "Next train?"}])
    assert text == "Next train at 5:30."
    assert [x[0] for x in calls] == ["POST", "POST", "GET", "GET", "DELETE"]


def test_cleanup_on_failure(monkeypatch):
    calls = []
    def fake_http(base, key, method, path, deadline, body=None, auth_header="Authorization", debug=False):
        calls.append(method)
        if path.endswith("/new"):
            return {"id": "chat1"}
        if path == "/api/chat/completions":
            raise agent.AgentError("failed")
        return None
    monkeypatch.setattr(agent, "_http", fake_http)
    with pytest.raises(LLMError):
        ChatClient(config()).complete([{"role": "user", "content": "hi"}])
    assert calls == ["POST", "POST", "DELETE"]


def test_non_agent_stays_non_agent():
    c = LLMConfig.from_env({"AI_PROVIDER": "openwebui", "AI_BASE_URL": "https://example.org",
                            "AI_MODEL": "m", "AI_API_KEY": "k"})
    assert not c.agent_mode


def test_http_debug_logs_body_only_when_enabled(monkeypatch, caplog):
    import io, json, logging, time
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return b'{"answer":"private reply"}'
    monkeypatch.setattr(agent.urllib.request, 'urlopen', lambda req, timeout: Response())
    with caplog.at_level(logging.WARNING):
        agent._http('https://example.org', 'secret', 'POST', '/api/chat/completions',
                    time.monotonic() + 3, {'message': 'private prompt'}, debug=False)
    assert 'private prompt' not in caplog.text and 'private reply' not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        agent._http('https://example.org', 'secret', 'POST', '/api/chat/completions',
                    time.monotonic() + 3, {'message': 'private prompt'}, debug=True)
    assert 'private prompt' in caplog.text and 'private reply' in caplog.text
    assert 'secret' not in caplog.text
