"""
Pluggable OpenAI-compatible chat backends for the Alexa skill.

Select a backend with AI_PROVIDER (required):

    openwebui Open WebUI          POST {base}/api/chat/completions
    openai    ChatGPT / OpenAI    POST https://api.openai.com/v1/chat/completions
    tensorx   TensorX.ai          POST https://api.tensorx.ai/v1/chat/completions
    hermes    Hermes Agent gateway  POST {base}/v1/chat/completions
    custom    Any OpenAI-compatible server (set AI_BASE_URL + AI_CHAT_PATH)

All of these speak the same Chat Completions wire format, so the only real
differences are base URL, path, auth header and default model.

Standard library only (urllib); boto3 (bundled in the Lambda runtime) is
imported lazily, only when AI_API_KEY_SSM_PARAM is used.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Mapping, Optional

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Presets
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class _Preset:
    base_url: Optional[str]          # None => must be supplied by AI_BASE_URL
    chat_path: str
    default_model: Optional[str]     # None => must be supplied by AI_MODEL
    requires_key: bool


PRESETS: dict[str, _Preset] = {
    # Open WebUI: OpenAI-compatible endpoint lives under /api, not /v1.
    "openwebui": _Preset(None, "/api/chat/completions", None, True),
    "openai":    _Preset("https://api.openai.com/v1", "/chat/completions", None, True),
    "tensorx":   _Preset("https://api.tensorx.ai/v1", "/chat/completions", None, True),
    "hermes":    _Preset(None, "/v1/chat/completions", "hermes-agent", False),
    "custom":    _Preset(None, "/v1/chat/completions", None, False),
}

ALIASES = {"chatgpt": "openai", "open-webui": "openwebui", "owui": "openwebui"}


class ConfigError(ValueError):
    """Raised at cold start when the environment is mis-configured."""


class LLMError(Exception):
    """Raised for any backend failure. `spoken` is safe to read aloud."""

    def __init__(self, message: str, spoken: str, status: Optional[int] = None):
        super().__init__(message)
        self.spoken = spoken
        self.status = status


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class LLMConfig:
    provider: str
    url: str
    model: str
    api_key: Optional[str] = field(repr=False, default=None)
    auth_header: str = "Authorization"
    timeout: float = 7.0
    max_tokens: Optional[int] = 1024
    temperature: Optional[float] = None
    extra_body: Mapping = field(default_factory=dict)
    max_tokens_param: str = "max_tokens"
    debug_http_bodies: bool = False
    agent_save_chats: bool = False
    agent_mode: bool = False
    agent_web_search: bool = False
    agent_tool_ids: tuple[str, ...] = ()
    agent_skill_ids: tuple[str, ...] = ()
    agent_poll_interval: float = 0.25

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "LLMConfig":
        raw = (env.get("AI_PROVIDER") or "").strip().lower()
        if not raw:
            raise ConfigError(f"AI_PROVIDER is required; use one of {sorted(PRESETS)}")
        provider = ALIASES.get(raw, raw)
        if provider not in PRESETS:
            raise ConfigError(
                f"AI_PROVIDER={raw!r} not recognised; use one of {sorted(PRESETS)}")
        p = PRESETS[provider]

        base = (env.get("AI_BASE_URL") or p.base_url or "").rstrip("/")
        if not base:
            raise ConfigError(f"AI_BASE_URL is required for provider {provider!r}")
        url = base + "/" + env.get("AI_CHAT_PATH", p.chat_path).lstrip("/")

        model = env.get("AI_MODEL") or p.default_model
        if not model:
            raise ConfigError(f"AI_MODEL is required for provider {provider!r}")

        api_key = _resolve_api_key(env)
        if p.requires_key and not api_key:
            raise ConfigError(
                f"Provider {provider!r} needs AI_API_KEY or AI_API_KEY_SSM_PARAM")

        if url.startswith("http://") and env.get("AI_ALLOW_HTTP", "").lower() != "true":
            raise ConfigError(
                "Refusing plain-HTTP endpoint; set AI_ALLOW_HTTP=true to override")

        extra = {}
        if env.get("AI_EXTRA_BODY"):
            try:
                extra = json.loads(env["AI_EXTRA_BODY"])
            except json.JSONDecodeError as e:
                raise ConfigError(f"AI_EXTRA_BODY is not valid JSON: {e}") from e
            if not isinstance(extra, dict):
                raise ConfigError("AI_EXTRA_BODY must be a JSON object")

        agent_mode = env.get("OPENWEBUI_AGENT_MODE", "false").lower() == "true"
        if agent_mode and provider != "openwebui":
            raise ConfigError("OPENWEBUI_AGENT_MODE requires AI_PROVIDER=openwebui")
        tool_ids = tuple(x.strip() for x in env.get("OPENWEBUI_TOOL_IDS", "").split(",") if x.strip())
        skill_ids = tuple(x.strip() for x in env.get("OPENWEBUI_SKILL_IDS", "").split(",") if x.strip())
        poll_interval = float(env.get("OPENWEBUI_AGENT_POLL_SECONDS", "0.25"))
        if poll_interval <= 0:
            raise ConfigError("OPENWEBUI_AGENT_POLL_SECONDS must be positive")

        return cls(
            provider=provider,
            url=url,
            model=model,
            api_key=api_key,
            auth_header=env.get("AI_AUTH_HEADER", "Authorization"),
            timeout=float(env.get("AI_TIMEOUT_SECONDS", "7")),
            max_tokens=_opt_int(env.get("AI_MAX_TOKENS", "1024")),
            # Omitted unless set: some reasoning models reject non-default values.
            temperature=_opt_float(env.get("AI_TEMPERATURE")),
            extra_body=extra,
            debug_http_bodies=env.get("AI_DEBUG_HTTP_BODIES", "false").lower() == "true",
            agent_save_chats=env.get("OPENWEBUI_SAVE_CHATS", "false").lower() == "true",
            agent_mode=agent_mode,
            agent_web_search=env.get("OPENWEBUI_WEB_SEARCH", "false").lower() == "true",
            agent_tool_ids=tool_ids,
            agent_skill_ids=skill_ids,
            agent_poll_interval=poll_interval,
            # OpenAI's newer models reject max_tokens in favour of
            # max_completion_tokens; most other servers expect max_tokens.
            max_tokens_param=env.get(
                "AI_MAX_TOKENS_PARAM",
                "max_completion_tokens" if provider == "openai" else "max_tokens"),
        )


_ssm_cache: dict[str, str] = {}


def _resolve_api_key(env: Mapping[str, str]) -> Optional[str]:
    """Prefer SSM SecureString; fall back to a plain env var."""
    param = env.get("AI_API_KEY_SSM_PARAM")
    if param:
        if param not in _ssm_cache:
            import boto3  # bundled in the Lambda Python runtime
            resp = boto3.client("ssm").get_parameter(Name=param, WithDecryption=True)
            _ssm_cache[param] = resp["Parameter"]["Value"]
        return _ssm_cache[param]
    return env.get("AI_API_KEY") or None


def _opt_int(v: Optional[str]) -> Optional[int]:
    return int(v) if v not in (None, "", "0", "none") else None


def _opt_float(v: Optional[str]) -> Optional[float]:
    return float(v) if v not in (None, "", "none") else None


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #

class ChatClient:
    def __init__(self, cfg: LLMConfig):
        self.cfg = cfg

    def complete(self, messages: list[dict], timeout: Optional[float] = None) -> str:
        cfg = self.cfg
        if cfg.agent_mode:
            from openwebui_agent import AgentError, complete as agent_complete
            try:
                return agent_complete(cfg, messages, timeout or cfg.timeout)
            except AgentError as exc:
                raise LLMError(str(exc), exc.spoken) from exc
        body: dict = {"model": cfg.model, "messages": messages, "stream": False}
        if cfg.max_tokens:
            body[cfg.max_tokens_param] = cfg.max_tokens
        if cfg.temperature is not None:
            body["temperature"] = cfg.temperature
        body.update(cfg.extra_body)

        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if cfg.api_key:
            if cfg.auth_header.lower() == "authorization":
                headers["Authorization"] = f"Bearer {cfg.api_key}"
            else:  # e.g. Open WebUI behind a proxy that owns Authorization
                headers[cfg.auth_header] = cfg.api_key

        if cfg.debug_http_bodies:
            log.warning("AI HTTP request body: %s", json.dumps(body))
        req = urllib.request.Request(
            cfg.url, data=json.dumps(body).encode(), headers=headers, method="POST")

        try:
            with urllib.request.urlopen(req, timeout=timeout or cfg.timeout) as resp:
                raw = resp.read().decode("utf-8")
                if cfg.debug_http_bodies:
                    log.warning("AI HTTP response body: %s", raw)
                payload = json.loads(raw)
        except urllib.error.HTTPError as e:
            detail = _safe_read(e)
            log.error("LLM HTTP %s from %s: %s", e.code, cfg.provider, detail[:500])
            raise LLMError(f"HTTP {e.code}", _spoken_for_status(e.code), e.code) from e
        except (socket.timeout, TimeoutError) as e:
            log.warning("LLM timeout after %.1fs (%s)", timeout or cfg.timeout, cfg.provider)
            raise LLMError("timeout", "Sorry, that took too long. Try a shorter question.") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                raise LLMError("timeout", "Sorry, that took too long. Try a shorter question.") from e
            log.error("LLM connection error (%s): %s", cfg.provider, e.reason)
            raise LLMError(str(e.reason), "I can't reach the AI service right now.") from e
        except json.JSONDecodeError as e:
            raise LLMError("bad JSON", "The AI service sent a response I couldn't read.") from e

        return extract_text(payload)


def extract_text(payload: dict) -> str:
    try:
        msg = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        log.error("Unexpected LLM payload: %s", str(payload)[:500])
        raise LLMError("no choices", "The AI service sent an empty response.")
    content = msg.get("content")
    if isinstance(content, list):  # content-parts form
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    text = (content or "").strip()
    if not text:
        raise LLMError("empty content", "The AI service sent an empty response.")
    return text


def _safe_read(e: urllib.error.HTTPError) -> str:
    try:
        return e.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _spoken_for_status(code: int) -> str:
    if code in (401, 403):
        return "The AI service rejected my credentials. Check the API key."
    if code == 404:
        return "The AI service couldn't find that model or endpoint."
    if code == 429:
        return "The AI service is rate limiting me. Try again in a moment."
    if code >= 500:
        return "The AI service is having problems right now."
    return "The AI service couldn't handle that request."


# --------------------------------------------------------------------------- #
# Speech clean-up
# --------------------------------------------------------------------------- #

_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_CODE = re.compile(r"```.*?```", re.S)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL = re.compile(r"https?://\S+")
_MD = re.compile(r"(\*\*|__|\*|_|`|#{1,6}\s?|^>\s?)", re.M)
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+", re.M)
_WS = re.compile(r"\s+")

def to_speech(text: str, limit: int = 6000) -> str:
    """Strip reasoning blocks / markdown and cap length for Alexa TTS.

    Alexa rejects outputSpeech over 8000 characters (SSML tags included).
    """
    t = _THINK.sub("", text)
    t = _CODE.sub(" (code omitted) ", t)
    t = _LINK.sub(r"\1", t)
    t = _URL.sub("", t)
    t = _BULLET.sub("", t)
    t = _MD.sub("", t)
    t = _WS.sub(" ", t).strip()
    if len(t) > limit:
        cut = t.rfind(". ", 0, limit)
        t = t[: cut + 1 if cut > 0 else limit].rstrip() + " That's the short version."
    return t
