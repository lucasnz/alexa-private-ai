"""Shared fixtures. No AWS or network access is needed: boto3 is replaced with
an in-memory DynamoDB table and the AI backend is a local HTTP server."""

import importlib
import json
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lambda"))


class FakeTable:
    def __init__(self):
        self.items = {}

    def get_item(self, Key):
        item = self.items.get(Key["userId"])
        return {"Item": item} if item else {}

    def put_item(self, Item):
        self.items[Item["userId"]] = Item

    def delete_item(self, Key):
        self.items.pop(Key["userId"], None)


class FakeLLM:
    """Minimal OpenAI-compatible server; records requests, replays canned replies."""

    def __init__(self):
        self.requests = []
        self.status = 200
        self.reply = "Paris is the capital of France."
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                payload = {"choices": [{"message": {"role": "assistant", "content": outer.reply}}]}
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def last(self):
        return self.requests[-1]


@pytest.fixture
def fake_llm():
    llm = FakeLLM()
    yield llm
    llm.server.shutdown()


@pytest.fixture
def table(monkeypatch):
    t = FakeTable()
    boto3 = types.ModuleType("boto3")
    boto3.resource = lambda *a, **k: types.SimpleNamespace(Table=lambda name: t)
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    return t


@pytest.fixture
def load_handler(monkeypatch, table, fake_llm):
    """Import lambda_function fresh with the given environment."""

    def _load(**env):
        for k in list(__import__("os").environ):
            if k.startswith("AI_") or k in ("ALEXA_SKILL_ID", "PER_PERSON_HISTORY"):
                monkeypatch.delenv(k, raising=False)
        defaults = {"AI_PROVIDER": "custom", "AI_BASE_URL": fake_llm.base_url,
                    "AI_MODEL": "test-model", "AI_ALLOW_HTTP": "true"}
        for k, v in {**defaults, **env}.items():
            monkeypatch.setenv(k, v)
        for mod in ("lambda_function", "llm_providers"):
            sys.modules.pop(mod, None)
        return importlib.import_module("lambda_function")

    return _load


def make_event(intent=None, query=None, request_type="IntentRequest",
               user_id="amzn1.ask.account.A", person_id=None, app_id="amzn1.ask.skill.X"):
    request = {"type": request_type}
    if intent:
        request["intent"] = {"name": intent, "slots": {}}
        if query is not None:
            request["intent"]["slots"]["query"] = {"name": "query", "value": query}
    system = {"user": {"userId": user_id}, "application": {"applicationId": app_id}}
    if person_id:
        system["person"] = {"personId": person_id}
    return {
        "session": {"sessionId": "s1", "user": {"userId": user_id},
                    "application": {"applicationId": app_id}},
        "context": {"System": system},
        "request": request,
    }


def speech(resp):
    return resp["response"]["outputSpeech"]["ssml"]


class FakeContext:
    def __init__(self, remaining_ms):
        self.remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self):
        return self.remaining_ms
