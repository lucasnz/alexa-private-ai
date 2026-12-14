"""Open WebUI native server-side tool loop; temporary chat per Alexa request."""
import json
import logging
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

log = logging.getLogger(__name__)

class AgentError(Exception):
    def __init__(self, message, spoken="The AI agent couldn't complete that request."):
        super().__init__(message)
        self.spoken = spoken


def _http(base, key, method, path, deadline, body=None, auth_header="Authorization", debug=False):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AgentError("deadline exceeded", "The search took too long. Please try again.")
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "User-Agent": "MyAgent-Alexa/1.0"}
    headers[auth_header] = "Bearer " + key if auth_header.lower() == "authorization" else key
    req = urllib.request.Request(base + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers, method=method)
    if debug and body is not None:
        log.warning("Open WebUI HTTP request body: %s", json.dumps(body))
    started_at = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=max(.1, remaining)) as response:
            data = response.read()
            if debug:
                log.warning("Open WebUI HTTP response body: %s", data.decode("utf-8", "replace"))
            return json.loads(data) if data and data.strip() != b"null" else None
    except urllib.error.HTTPError as exc:
        log.warning("Open WebUI agent HTTP %s", exc.code)
        raise AgentError("Open WebUI HTTP " + str(exc.code),
            "The AI service rejected my credentials." if exc.code in (401, 403)
            else "The AI agent couldn't complete that request.") from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise AgentError("Open WebUI network or timeout: " + type(exc).__name__,
            "The search took too long or the AI service is unavailable.") from exc
    except (ValueError, UnicodeError) as exc:
        raise AgentError("Invalid Open WebUI JSON") from exc
    finally:
        # Use fixed operation labels, never chat IDs, URLs, keys or content.
        if path == "/api/v1/chats/new":
            operation = "create_chat"
        elif path == "/api/chat/completions":
            operation = "start_agent"
        elif path.endswith("/runs"):
            operation = "poll_runs"
        elif method == "DELETE":
            operation = "delete_chat"
        else:
            operation = "read_chat"
        log.warning("Open WebUI %s elapsed=%.3fs remaining=%.3fs",
                    operation, time.monotonic() - started_at,
                    max(0.0, deadline - time.monotonic()))


def complete(cfg, messages, timeout):
    """Create, execute, poll, read and delete one chat within a shared deadline."""
    if not cfg.api_key:
        raise AgentError("Agent mode requires Open WebUI API key")
    if not cfg.url.endswith("/api/chat/completions"):
        raise AgentError("Agent mode requires /api/chat/completions endpoint")
    base = cfg.url[:-len("/api/chat/completions")].rstrip("/")
    started_at = time.monotonic()
    deadline = started_at + timeout
    uid, aid = str(uuid.uuid4()), str(uuid.uuid4())
    now = int(time.time())
    question = next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), None)
    if not question:
        raise AgentError("No user message")
    user = {"id": uid, "role": "user", "content": question, "timestamp": now,
            "models": [cfg.model], "childrenIds": [aid]}
    assistant = {"id": aid, "role": "assistant", "content": "", "parentId": uid,
                 "childrenIds": [], "model": cfg.model, "modelName": cfg.model,
                 "modelIdx": 0, "done": False, "timestamp": now + 1}
    chat_id = None
    def call(method, path, body=None):
        return _http(base, cfg.api_key, method, path, deadline, body, cfg.auth_header,
                     cfg.debug_http_bodies)
    try:
        created = call("POST", "/api/v1/chats/new", {"chat": {
            "title": "Alexa request", "models": [cfg.model],
            "history": {"currentId": aid, "messages": {uid: user, aid: assistant}}}})
        chat_id = (created or {}).get("id")
        if not chat_id:
            raise AgentError("Chat creation returned no ID")
        body = {"model": cfg.model, "messages": messages, "stream": True,
                "chat_id": chat_id, "id": aid, "user_message": user,
                "session_id": "alexa-" + str(uuid.uuid4()),
                "features": {"web_search": cfg.agent_web_search},
                "tool_ids": list(cfg.agent_tool_ids),
                "skill_ids": list(cfg.agent_skill_ids),
                "params": {"system": next((m.get("content", "") for m in messages
                                           if m.get("role") == "system"), "")},
                "background_tasks": {"title_generation": False,
                                     "tags_generation": False, "follow_up_generation": False}}
        if cfg.max_tokens:
            body[cfg.max_tokens_param] = cfg.max_tokens
        if cfg.temperature is not None:
            body["temperature"] = cfg.temperature
        reserved = {"stream", "tools", "chat_id", "id", "session_id", "tool_ids",
                    "features", "user_message", "messages", "model", "skill_ids", "params"}
        body.update({k: v for k, v in cfg.extra_body.items() if k not in reserved})
        started = call("POST", "/api/chat/completions", body)
        if not isinstance(started, dict) or not started.get("status"):
            raise AgentError("Agent run not accepted")
        path = "/api/v1/chats/" + urllib.parse.quote(chat_id, safe="")
        while True:
            runs = call("GET", path + "/runs")
            if not isinstance(runs, dict) or not isinstance(runs.get("run_ids"), list):
                raise AgentError("Invalid agent run status")
            if not runs["run_ids"]:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentError("Agent timed out", "The search took too long. Please try again.")
            time.sleep(min(cfg.agent_poll_interval, remaining))
        chat = call("GET", path)
        content = (((chat or {}).get("chat") or {}).get("history") or {}).get("messages", {}).get(aid, {}).get("content", "")
        if not isinstance(content, str) or not content.strip():
            raise AgentError("Empty agent response")
        return content.strip()
    finally:
        log.warning("Open WebUI agent total=%.3fs save_chats=%s",
                    time.monotonic() - started_at, cfg.agent_save_chats)
        if chat_id and not cfg.agent_save_chats:
            try:
                if deadline - time.monotonic() > .2:
                    call("DELETE", "/api/v1/chats/" + urllib.parse.quote(chat_id, safe=""))
                else:
                    log.warning("Agent chat cleanup skipped after deadline")
            except AgentError:
                log.warning("Agent chat cleanup failed")
