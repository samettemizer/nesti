"""
llm_client.py – provider cascade for planning and code generation.

Provider roles
──────────────
  Priority   │   → one operator-chosen order (`nesti /provider priority`,
             │     else NESTI_PROVIDER_PRIORITY) over consumer subscriptions
             │     (Claude Pro/Max, ChatGPT, Antigravity; `nesti /provider
             │     login`) and Platform APIs (OpenRouter, DeepSeek, Anthropic,
             │     Cloudflare AI Gateway, Groq, Z.ai, OpenAI) as peers.
  Local      │   → Ollama (Hermes-3 planner / Qwen3 coder), when enabled,
             │     after the whole priority list.

Cascade rules
─────────────
  • API / timeout failures  → immediate cascade to the next provider within
                              the same attempt; no retry slot consumed.
  • Test failures           → task_engine calls escalate_coder(), which raises
                              the minimum coder tier for the NEXT attempt.
  • Every provider failure and tier escalation emits a Telegram notification.
  • A provider is skipped when its enable flag is false, its API key (or
    Cloudflare account id) is absent, or (consumer tier) no session is stored
    for it. Availability is re-checked before every attempt, so consumer
    login/logout and process environment changes take effect on the next call.
"""

import json
import logging
import os
import re
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable

import anthropic
import requests

from prompt_builder import CACHE_BREAK
from scripts.oauth import (
    CLOUDFLARE_API_BASE, GROQ_API_BASE, OPENAI_API_BASE, OPENROUTER_API_BASE, PROVIDERS, ZAI_API_BASE,
    AcpConnection, AcpError, TokenStore, agy_binary, configured_model, ensure_agy_strict_permissions, keyed_get,
    model_setting, platform_enabled, platform_vars, provider_priority,
)
import stats
from telegram_notifier import notify as telegram_notify

logger = logging.getLogger(__name__)

_DEFAULT_MAX_TOKENS = int(os.environ.get("DEFAULT_MAX_TOKENS", "16000"))
# Follow-up requests for a reply cut off at max_tokens, per call.
_MAX_CONTINUATIONS = 2
_CONTINUE_PROMPT = (
    "Your reply above was cut off at the output limit; it is shown up to its last complete line. "
    "Continue it from the next line: output only the remaining text, without repeating any line "
    "above and without any preamble."
)


def _text_chars(content: str | list[dict]) -> int:
    """Count text characters, not JSON framing or tokenizer units."""
    if isinstance(content, str):
        return len(content)
    return sum(len(part.get("text", "")) for part in content)


def _log_request(provider: str, payload: dict, body: bytes | str | None = None) -> None:
    """Measure the provider-shaped content and the actual prepared HTTP body."""
    body_bytes = len(body) if isinstance(body, bytes) else "unavailable"
    if isinstance(body, str):
        body_bytes = len(body.encode("utf-8"))
    system_chars = _text_chars(payload.get("system", payload.get("instructions", "")))
    content_chars = 0
    for msg in payload.get("messages", payload.get("input", [])):
        chars = _text_chars(msg.get("content", ""))
        if msg.get("role") == "system":
            system_chars += chars
        else:
            content_chars += chars
    logger.info(
        "LLM request provider=%s system_chars=%d content_chars=%d http_body_bytes=%s",
        provider, system_chars, content_chars, body_bytes,
    )


def _log_usage(provider: str, usage: dict | None) -> None:
    """Log only observed numeric token counters, never arbitrary response data."""
    counters = {}
    if isinstance(usage, dict):
        for key in (
            "input_tokens", "output_tokens", "total_tokens",
            "prompt_tokens", "completion_tokens",
            "cache_creation_input_tokens", "cache_read_input_tokens",
            "promptTokenCount", "candidatesTokenCount", "totalTokenCount",
            "cachedContentTokenCount", "thoughtsTokenCount",
        ):
            value = usage.get(key)
            if type(value) is int and value >= 0:
                counters[key] = value
    logger.info("LLM usage provider=%s observed_tokens=%s", provider, counters or "unavailable")
    stats.usage(usage)


def _anthropic_text(provider: str, data: dict) -> str:
    """Join the text blocks of a Messages API response; thinking/tool blocks carry no answer."""
    blocks = data.get("content") or []
    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    if not text:
        raise RuntimeError(
            f"{provider} returned no text (stop_reason={data.get('stop_reason')!r}, "
            f"blocks={[b.get('type') for b in blocks]})"
        )
    return text


def _responses_text(response: dict) -> str:
    """Join the output text of a Responses API object; reasoning items carry no answer."""
    chunks: list[str] = []
    for item in response.get("output") or []:
        for part in item.get("content") or []:
            if part.get("type") in ("output_text", "text") and part.get("text"):
                chunks.append(part["text"])
    return "".join(chunks)


def _continued(
    provider: str, send: Callable[[list[dict]], tuple[str, bool]], messages: list[dict]
) -> str:
    """The reply to *messages*, continued while it is cut off at the output limit.

    *send* posts one conversation and returns ``(text, truncated)``. A
    truncated reply, cut back to its last complete line, is resent as the
    assistant turn with a user turn asking for the rest (assistant prefill is
    rejected by newer Claude models), at most _MAX_CONTINUATIONS times; the
    parts are joined. A reply still truncated at the cap is returned cut back to
    its last complete line, so a half-written directive line never reaches the
    FILE-block parser.
    """
    text, truncated = send(messages)
    for number in range(1, _MAX_CONTINUATIONS + 1):
        if not truncated:
            return text
        text = text[:text.rfind("\n") + 1] or text
        logger.info("%s reply hit the output limit – continuation %d/%d …", provider, number, _MAX_CONTINUATIONS)
        more, truncated = send([
            *messages, {"role": "assistant", "content": text}, {"role": "user", "content": _CONTINUE_PROMPT},
        ])
        text += more
    if truncated:
        text = text[:text.rfind("\n") + 1] or text
        logger.warning("%s reply is still cut off after %d continuation(s).", provider, _MAX_CONTINUATIONS)
    return text


def _without_cache_break(
    user_prompt: str, messages: list[dict] | None
) -> tuple[str, list[dict] | None]:
    """*user_prompt* and *messages* without CACHE_BREAK; *messages* is returned as-is when no message carries it."""
    if messages and any(isinstance(m.get("content"), str) and CACHE_BREAK in m["content"] for m in messages):
        messages = [
            {**m, "content": m["content"].replace(CACHE_BREAK, "")} if isinstance(m.get("content"), str) else m
            for m in messages
        ]
    return user_prompt.replace(CACHE_BREAK, ""), messages


def _cache_marked(messages: list[dict]) -> list[dict]:
    """Split the last user message at CACHE_BREAK into a cached prefix block and the rest."""
    marked = [dict(m) for m in messages]
    last = next((i for i in range(len(marked) - 1, -1, -1) if marked[i].get("role") == "user"
                 and isinstance(marked[i].get("content"), str) and CACHE_BREAK in marked[i]["content"]), None)
    for i, message in enumerate(marked):
        if i == last or not isinstance(message.get("content"), str):
            continue
        message["content"] = message["content"].replace(CACHE_BREAK, "")
    if last is not None:
        head, tail = marked[last]["content"].split(CACHE_BREAK, 1)
        tail = tail.replace(CACHE_BREAK, "")
        blocks = []
        if head:
            blocks.append({"type": "text", "text": head, "cache_control": {"type": "ephemeral"}})
        if tail:
            blocks.append({"type": "text", "text": tail})
        marked[last]["content"] = blocks
    return marked


def _post_json(provider: str, url: str, **kwargs) -> requests.Response:
    """Keep Requests' serialization and report its prepared body, without content."""
    request = None
    try:
        response = requests.post(url, **kwargs)
        request = response.request
        if not response.ok:
            _log_usage(provider, None)
        return response
    except requests.RequestException as exc:
        request = exc.request
        _log_usage(provider, None)
        raise
    finally:
        _log_request(provider, kwargs["json"], getattr(request, "body", None))


# ─────────────────────────────────────────────────────────────────────────────
# Abstract base
# ─────────────────────────────────────────────────────────────────────────────

class BaseLLMClient(ABC):
    """Interface every provider must implement."""

    name: str = "unknown"
    # How this provider is paid for. Printed in the orchestrator log next to
    # every test result and in the Merge Request body, so a reviewer can tell
    # at a glance whether a change was produced by a flat-rate subscription
    # or by a per-token API bill.
    billing: str = "platform API"
    model: str = ""
    # True when the provider turns prompt_builder.CACHE_BREAK into a prompt-cache breakpoint.
    caches_user_prefix: bool = False
    # Name in the provider priority (scripts/oauth.PRIORITY_PROVIDERS); "" for local Ollama tiers.
    provider_key: str = ""

    @property
    def label(self) -> str:
        """`<name> (<billing>, model <model>)` – one line, log/MR ready."""
        model = self.model or "unknown model"
        return f"{self.name} ({self.billing}, model {model})"

    @property
    def available(self) -> bool:
        """Whether this provider can be called at all right now.

        Consulted immediately before every cascade attempt rather than once
        at construction: consumer sessions appear and disappear with
        `nesti /provider login|logout` while the orchestrator keeps running.
        """
        return True

    @abstractmethod
    def generate_plan(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        """Return an implementation plan text.

        If *messages* is provided it is treated as the full conversation history
        (a list of ``{"role": ..., "content": ...}`` dicts); otherwise the call
        is single-turn and built from *user_prompt* (backward-compatible).
        """

    @abstractmethod
    def generate_code(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        """Return generated code based on an approved plan.

        *messages* has the same meaning as in :meth:`generate_plan`.
        """


# ─────────────────────────────────────────────────────────────────────────────
# Local Ollama clients  (OpenAI-compatible /v1/chat/completions)
# ─────────────────────────────────────────────────────────────────────────────

class _OllamaBase(BaseLLMClient):
    """Shared HTTP logic for any local model served via Ollama."""

    billing = "local model"

    def __init__(
        self,
        url_env: str,
        model_env: str,
        timeout_env: str,
        default_timeout: int,
    ) -> None:
        self.base_url: str = os.environ.get(url_env, "").rstrip("/")
        self.model: str = os.environ.get(model_env, "")
        self.timeout: int = int(os.environ.get(timeout_env, str(default_timeout)))

    @property
    def available(self) -> bool:
        return os.environ.get("LOCAL_LLM_ENABLED", "false").strip().lower() == "true"

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        if not self.available:
            raise RuntimeError(
                f"{self.name} is not configured "
                f"(env vars for URL or model are missing)."
            )
        # Use the supplied conversation history when present, otherwise fall
        # back to a single-turn user message (preserves legacy behaviour).
        payload_messages = messages if messages else [
            {"role": "user", "content": user_prompt}
        ]
        # Inject the system prompt as the first message unless the caller
        # already included one in the history.
        if not any(m.get("role") == "system" for m in payload_messages):
            payload_messages = [
                {"role": "system", "content": system_prompt}
            ] + payload_messages

        url = f"{self.base_url}/chat/completions"

        def send(history: list[dict]) -> tuple[str, bool]:
            payload = {
                "model": self.model,
                "messages": history,
                "max_tokens": _DEFAULT_MAX_TOKENS,
                "temperature": 0.7,
                "think": False,
            }
            resp = _post_json(
                self.name, url,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            _log_usage(self.name, data.get("usage"))
            choice = data["choices"][0]
            text: str = choice["message"]["content"]
            logger.debug(
                "%s responded (%d chars, %d message(s) sent).",
                self.name,
                len(text),
                len(history),
            )
            return text, choice.get("finish_reason") == "length" and bool(text)

        try:
            return _continued(self.name, send, payload_messages)
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"{self.name} API error: {exc}") from exc

    def generate_plan(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        logger.info("Requesting plan from %s …", self.name)
        return self._call(system_prompt, user_prompt, messages)

    def generate_code(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        logger.info("Requesting code from %s …", self.name)
        return self._call(system_prompt, user_prompt, messages)


class HermesLLMClient(_OllamaBase):
    """Hermes-3 – planner"""
    name = "Hermes-3"

    def __init__(self) -> None:
        super().__init__(
            url_env="HERMES3_LLM_URL",
            model_env="HERMES3_LLM_MODEL",
            timeout_env="HERMES3_LLM_TIMEOUT",
            default_timeout=300,
        )

    @property
    def available(self) -> bool:
        return os.environ.get("HERMES3_LLM_ENABLED", "false").strip().lower() == "true"


class QwenLLMClient(_OllamaBase):
    """Qwen3:30b – code generator."""

    name = "Qwen3:30b"

    def __init__(self) -> None:
        super().__init__(
            url_env="LOCAL_LLM_URL",
            model_env="LOCAL_LLM_MODEL",
            timeout_env="LOCAL_LLM_TIMEOUT",
            default_timeout=1800,
        )


# ─────────────────────────────────────────────────────────────────────────────
# OpenRouter, Cloudflare AI Gateway, Groq, Z.ai, DeepSeek (chat completions) and OpenAI (Responses) APIs
# ─────────────────────────────────────────────────────────────────────────────

class _SelectedModelLLMClient(BaseLLMClient):
    """Paid API with a live, shared planner/coder model selection; speaks chat completions unless overridden."""

    _url: str
    # finish_reason values of a reply that must not count as generated text.
    _rejected_finish: tuple[str, ...] = ("error", "content_filter")

    def __init__(self) -> None:
        prefix = self.provider_key.upper()
        self.api_key: str = os.environ.get(f"{prefix}_API_KEY", "").strip()
        self.timeout: int = int(os.environ.get(f"{prefix}_TIMEOUT", "600"))
        self._headers: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
        }

    @property
    def available(self) -> bool:
        return platform_enabled(self.provider_key) and bool(self.api_key)

    def _output_limit(self, model: str) -> dict[str, int]:
        """The request's output-limit parameter."""
        return {"max_tokens": _DEFAULT_MAX_TOKENS}

    def _answer(self, content: str) -> str:
        """The part of a reply's message content that is the answer."""
        return content

    def _payload(self, model: str, history: list[dict], limit: dict[str, int]) -> dict:
        """The request body for one conversation."""
        return {"model": model, "messages": history, **limit}

    def _reply(self, data: dict) -> tuple[str, bool]:
        """``(text, cut off at the output limit)`` of a response; RuntimeError when it must not count as an answer."""
        choice = data["choices"][0]
        if choice.get("finish_reason") in self._rejected_finish:
            raise RuntimeError(f"{self.name} did not complete the response: {choice['finish_reason']}")
        content = choice["message"]["content"]
        return self._answer(content) if isinstance(content, str) else "", choice.get("finish_reason") == "length"

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        if not self.available:
            raise RuntimeError(
                f"{self.name} API is disabled or unconfigured "
                f"({self.provider_key.upper()}_API_ENABLED must be true and "
                f"{' and '.join(platform_vars(self.provider_key))} set)."
            )
        model = configured_model(_token_store(), self.provider_key)
        if not model:
            raise RuntimeError(
                f"No {self.name} model selected. Run "
                f"'nesti /provider model {self.provider_key} <model-id>' or set {self.provider_key.upper()}_MODEL."
            )
        payload_messages = messages if messages else [{"role": "user", "content": user_prompt}]
        if not any(message.get("role") == "system" for message in payload_messages):
            payload_messages = [{"role": "system", "content": system_prompt}] + payload_messages
        limit = self._output_limit(model)
        logger.info("Requesting response from %s (%s) …", self.name, model)

        def send(history: list[dict]) -> tuple[str, bool]:
            response = _post_json(
                self.name, self._url,
                headers=self._headers,
                json=self._payload(model, history, limit),
                timeout=self.timeout,
            )
            response.raise_for_status()
            data = response.json()
            _log_usage(self.name, data.get("usage"))
            if data.get("error"):
                raise RuntimeError(f"{self.name} API error: {data['error']}")
            text, truncated = self._reply(data)
            if not text.strip():
                raise RuntimeError(f"{self.name} returned no text output.")
            return text, truncated

        try:
            text = _continued(self.name, send, payload_messages)
        except requests.RequestException as exc:
            raise RuntimeError(f"{self.name} API error: {exc}") from exc
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise RuntimeError(f"{self.name} returned an invalid completion response.") from exc
        # Snapshot the model actually requested, not a later CLI selection:
        # logs and MR attribution describe the output that just succeeded.
        self.model = model
        return text

    def generate_plan(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        """Generate a plan using the current model selection."""
        return self._call(system_prompt, user_prompt, messages)

    def generate_code(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        """Generate FILE/EDIT blocks using the current model selection."""
        return self._call(system_prompt, user_prompt, messages)


class OpenRouterLLMClient(_SelectedModelLLMClient):
    """OpenRouter paid API."""

    name = "OpenRouter"
    provider_key = "openrouter"
    _url = f"{OPENROUTER_API_BASE}/chat/completions"


class CloudflareLLMClient(_SelectedModelLLMClient):
    """Cloudflare AI Gateway: `author/model` and Workers AI `@cf/author/model` ids, billed to the account."""

    name = "Cloudflare"
    provider_key = "cloudflare"

    def __init__(self) -> None:
        super().__init__()
        self.account_id: str = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
        self._url = f"{CLOUDFLARE_API_BASE}/{self.account_id}/ai/v1/chat/completions"
        # Always sent: Workers AI models and tokens with only an AI Gateway permission need it.
        self._headers["cf-aig-gateway-id"] = os.environ.get("CLOUDFLARE_GATEWAY_ID", "").strip() or "default"

    @property
    def available(self) -> bool:
        return super().available and bool(self.account_id)


class GroqLLMClient(_SelectedModelLLMClient):
    """GroqCloud: output capped at the model's own limit, inline reasoning removed."""

    name = "Groq"
    provider_key = "groq"
    _url = f"{GROQ_API_BASE}/chat/completions"
    # A leading reasoning block, unclosed when the reply was cut off inside it. Only line breaks
    # after it go: a continuation may start with an indented line.
    _REASONING = re.compile(r"\A\s*<think>.*?(?:</think>[\r\n]*|\Z)", re.DOTALL)

    def __init__(self) -> None:
        super().__init__()
        self._model_limits: dict[str, int] = {}

    def _output_limit(self, model: str) -> dict[str, int]:
        """min(DEFAULT_MAX_TOKENS, the model's own limit); an unknown limit is looked up again on the next call."""
        if model not in self._model_limits:
            try:
                limit = keyed_get(self.name, f"{GROQ_API_BASE}/models/{model}", self.api_key).get("max_completion_tokens")
                if type(limit) is not int or limit <= 0:
                    raise RuntimeError("no max_completion_tokens in the reply")
                self._model_limits[model] = limit
            except RuntimeError as exc:
                logger.warning("Groq output limit of %s unknown (%s) – requesting %d tokens.",
                               model, exc, _DEFAULT_MAX_TOKENS)
        return {"max_completion_tokens": min(_DEFAULT_MAX_TOKENS, self._model_limits.get(model, _DEFAULT_MAX_TOKENS))}

    def _answer(self, content: str) -> str:
        return self._REASONING.sub("", content)


class ZaiLLMClient(_SelectedModelLLMClient):
    """Z.ai pay-per-token API; reasoning arrives in `reasoning_content`, which is never read."""

    name = "Z.ai"
    provider_key = "zai"
    _url = f"{ZAI_API_BASE}/chat/completions"
    _rejected_finish = (
        *_SelectedModelLLMClient._rejected_finish, "sensitive", "network_error", "model_context_window_exceeded",
    )


class OpenAILLMClient(_SelectedModelLLMClient):
    """OpenAI API (Responses), billed per token; separate from the ChatGPT subscription."""

    name = "OpenAI"
    provider_key = "openai"
    _url = f"{OPENAI_API_BASE}/responses"

    def _output_limit(self, model: str) -> dict[str, int]:
        return {"max_output_tokens": _DEFAULT_MAX_TOKENS}

    def _payload(self, model: str, history: list[dict], limit: dict[str, int]) -> dict:
        # store defaults to true: OpenAI would keep the response for at least 30 days.
        return {"model": model, "input": history, **limit, "store": False}

    def _reply(self, data: dict) -> tuple[str, bool]:
        status = data.get("status")
        reason = (data.get("incomplete_details") or {}).get("reason")
        truncated = status == "incomplete" and reason == "max_output_tokens"
        if status != "completed" and not truncated:
            raise RuntimeError(f"{self.name} did not complete the response: {reason or status}")
        output = data.get("output") or []
        if any(part.get("type") == "refusal" for item in output for part in item.get("content") or []):
            raise RuntimeError(f"{self.name} refused the request.")
        # Commentary is the model's intermediate text, not part of the answer.
        return _responses_text({"output": [item for item in output if item.get("phase") != "commentary"]}), truncated


class DeepSeekLLMClient(BaseLLMClient):
    """DeepSeek API – per-token Platform API for both planning and coding."""

    name = "DeepSeek"
    provider_key = "deepseek"
    _API_BASE = "https://api.deepseek.com/v1"

    def __init__(self) -> None:
        self.api_key: str = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        self.model: str = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
        self.timeout: int = int(os.environ.get("DEEPSEEK_TIMEOUT", "300"))

    @property
    def available(self) -> bool:
        return platform_enabled(self.provider_key) and bool(self.api_key)

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        if not self.available:
            raise RuntimeError(
                "DeepSeek API is disabled or unconfigured "
                "(DEEPSEEK_API_ENABLED must be true and DEEPSEEK_API_KEY set)."
            )

        payload_messages = messages if messages else [
            {"role": "user", "content": user_prompt}
        ]
        if not any(m.get("role") == "system" for m in payload_messages):
            payload_messages = [
                {"role": "system", "content": system_prompt}
            ] + payload_messages

        url = f"{self._API_BASE}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        def send(history: list[dict]) -> tuple[str, bool]:
            payload = {
                "model": self.model,
                "messages": history,
                "max_tokens": _DEFAULT_MAX_TOKENS,
                "temperature": 0.7,
            }
            resp = _post_json(self.name, url, json=payload, headers=headers, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
            _log_usage(self.name, data.get("usage"))
            choice = data["choices"][0]
            text: str = choice["message"]["content"]
            logger.debug("DeepSeek responded (%d chars).", len(text))
            return text, choice.get("finish_reason") == "length" and bool(text)

        try:
            return _continued(self.name, send, payload_messages)
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"DeepSeek API error: {exc}") from exc

    def generate_plan(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        logger.info("Requesting plan from DeepSeek (%s) …", self.model)
        return self._call(system_prompt, user_prompt, messages)

    def generate_code(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        logger.info("Requesting code from DeepSeek (%s) …", self.model)
        return self._call(system_prompt, user_prompt, messages)


# ─────────────────────────────────────────────────────────────────────────────
# Anthropic Claude  (paid API key – last resort)
# ─────────────────────────────────────────────────────────────────────────────

class AnthropicLLMClient(BaseLLMClient):
    """
    Claude Sonnet over ANTHROPIC_API_KEY – a per-token Platform API.

    A Claude Pro/Max subscription is deliberately NOT handled here: it is a
    separate provider (ClaudeConsumerClient) because Anthropic accepts a
    consumer OAuth token only in a different request shape.
    """

    name = "Claude Sonnet (API key)"
    provider_key = "anthropic"
    caches_user_prefix = True

    def __init__(self) -> None:
        self.model: str = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")
        self.api_key: str = os.environ.get("ANTHROPIC_API_KEY", "").strip()

    @property
    def available(self) -> bool:
        return platform_enabled(self.provider_key) and bool(self.api_key)

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        if not self.available:
            raise RuntimeError(
                "Anthropic API is disabled or unconfigured "
                "(ANTHROPIC_API_ENABLED must be true and ANTHROPIC_API_KEY set)."
            )

        msg_list = messages if messages else [{"role": "user", "content": user_prompt}]
        # Anthropic keeps the system prompt separate and rejects system-role
        # entries inside the messages array, so strip any that were carried in
        # the shared history.
        msg_list = _cache_marked([m for m in msg_list if m.get("role") != "system"])

        payload = {
            "model": self.model,
            "max_tokens": _DEFAULT_MAX_TOKENS,
            "system": [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
            "messages": msg_list,
        }
        client = anthropic.Anthropic(
            api_key=self.api_key,
            http_client=anthropic.DefaultHttpxClient(event_hooks={
                "request": [lambda request: _log_request(self.name, payload, request.content)],
            }),
        )

        def send(history: list[dict]) -> tuple[str, bool]:
            payload["messages"] = history  # the request hook measures the payload actually sent
            try:
                message = client.messages.create(**payload)
            except anthropic.APIError:
                _log_usage(self.name, None)
                raise
            usage = getattr(message, "usage", None)
            _log_usage(self.name, usage.model_dump() if usage is not None else None)
            data = message.model_dump()
            return _anthropic_text(self.name, data), data.get("stop_reason") == "max_tokens"

        return _continued(self.name, send, msg_list)

    def generate_plan(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        logger.info("Requesting plan from Anthropic %s …", self.model)
        text = self._call(system_prompt, user_prompt, messages)
        logger.debug("Anthropic plan received (%d chars).", len(text))
        return text

    def generate_code(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        logger.info("Requesting code from Anthropic %s …", self.model)
        text = self._call(system_prompt, user_prompt, messages)
        logger.debug("Anthropic code received (%d chars).", len(text))
        return text


# ─────────────────────────────────────────────────────────────────────────────
# Consumer subscriptions  (nesti /provider login → TokenStore)
# ─────────────────────────────────────────────────────────────────────────────

_TOKEN_STORE: TokenStore | None = None
_TOKEN_STORE_RETRY_AT: float = 0.0
_TOKEN_STORE_RETRY_INTERVAL = 30.0  # seconds between reconnect attempts


def _token_store() -> TokenStore:
    """Process-wide TokenStore, rebuilt after a Redis outage.

    Constructing one opens and pings a Redis connection and availability is
    consulted before every cascade attempt, so it must not be rebuilt per
    call. It must not be cached forever either: TokenStore degrades to an
    empty in-memory dict when Redis is unreachable, which reads exactly like
    "no subscription is logged in" and would silently divert the whole
    pipeline onto the billed APIs for the rest of the process. So a degraded
    store is retried, at most every _TOKEN_STORE_RETRY_INTERVAL seconds.
    """
    global _TOKEN_STORE, _TOKEN_STORE_RETRY_AT  # pylint: disable=global-statement
    now = time.monotonic()
    if _TOKEN_STORE is None or (not _TOKEN_STORE.available and now >= _TOKEN_STORE_RETRY_AT):
        _TOKEN_STORE = TokenStore()
        _TOKEN_STORE_RETRY_AT = now + _TOKEN_STORE_RETRY_INTERVAL
    return _TOKEN_STORE


def _ready(provider: BaseLLMClient) -> bool:
    """Available, and not switched off with `nesti /provider deactivate`."""
    if not provider.available:
        return False
    if not provider.provider_key:
        return True
    try:
        return provider.provider_key not in _token_store().get_inactive()
    except Exception:  # pylint: disable=broad-except
        return True  # unreadable activation state = degraded store: nothing deactivated


class _ConsumerLLMBase(BaseLLMClient):
    """
    Shared plumbing for a provider paid for by a consumer subscription.

    "Available" means a session for this provider is in the TokenStore, so a
    provider that was never logged in — or was logged out with
    `nesti /provider logout <name>` — drops out of the cascade with no
    configuration change and no restart.
    """

    billing = "consumer subscription"

    def __init__(self) -> None:
        self.timeout: int = int(os.environ.get("NESTI_CONSUMER_TIMEOUT", "600"))

    @property
    def available(self) -> bool:
        try:
            return _token_store().get_token(self.provider_key) is not None
        except Exception:  # pylint: disable=broad-except
            return False

    def _model(self) -> str:
        """The effective model (`nesti /provider model` selection, else .env), read on every call.

        Recorded in ``self.model`` for labels and stats. An unreadable selection
        raises RuntimeError: the attempt fails closed and the cascade moves on.
        """
        self.model = configured_model(_token_store(), self.provider_key)
        return self.model

    def _credentials(self) -> dict:
        """Stored credentials, renewed when they are at or near expiry.

        Renewal lives in the provider classes (scripts/oauth.py), which own
        every OAuth endpoint; a renewed credential is written straight back
        so the next issue — and the next process — starts from it.
        """
        store = _token_store()
        token_data = store.get_token(self.provider_key)
        if not token_data:
            raise RuntimeError(
                f"{self.name}: no consumer session stored "
                f"(run 'nesti /provider login {self.provider_key}')."
            )
        fresh = PROVIDERS[self.provider_key].fresh_credentials(token_data)
        if fresh != token_data:
            store.save_token(self.provider_key, fresh)
        return fresh

    @staticmethod
    def _history(user_prompt: str, messages: list[dict] | None) -> list[dict]:
        return list(messages) if messages else [{"role": "user", "content": user_prompt}]

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        raise NotImplementedError

    def generate_plan(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        logger.info("Requesting plan from %s …", self.name)
        return self._call(system_prompt, user_prompt, messages)

    def generate_code(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        logger.info("Requesting code from %s …", self.name)
        return self._call(system_prompt, user_prompt, messages)


class ClaudeConsumerClient(_ConsumerLLMBase):
    """
    Claude Pro/Max subscription (`nesti /provider login claude`).

    Anthropic accepts a consumer OAuth token only when the request looks like
    Claude Code's own traffic: `Authorization: Bearer` (not the `x-api-key`
    the anthropic SDK sends), the `oauth-2025-04-20` beta header, and a first
    system block that is exactly the Claude Code identity string. That is why
    this is a raw requests call instead of reusing AnthropicLLMClient's SDK
    path. The accepted-risk decision it implements is recorded in the
    scripts/oauth.py docstring.
    """

    name = "Claude Pro/Max (consumer)"
    caches_user_prefix = True
    provider_key = "claude"
    _API_URL = "https://api.anthropic.com/v1/messages"
    _SYSTEM_PREFIX = "You are Claude Code, Anthropic's official CLI for Claude."

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        model = self._model()
        token = self._credentials()["access_token"]
        # Anthropic rejects system-role entries inside `messages`.
        msg_list = _cache_marked([
            m for m in self._history(user_prompt, messages) if m.get("role") != "system"
        ])
        # The OAuth token is accepted only when the first block is the bare identity string (anything appended → 429).
        # Breakpoints: the system prompt, plus the user prompt's attempt-stable prefix (prompt_builder.CACHE_BREAK).
        system = [{"type": "text", "text": self._SYSTEM_PREFIX}]
        if system_prompt:  # Anthropic rejects empty text blocks
            system.append({"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}})

        def send(history: list[dict]) -> tuple[str, bool]:
            resp = _post_json(
                self.name, self._API_URL,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                    "anthropic-version": "2023-06-01",
                    "anthropic-beta": "oauth-2025-04-20",
                },
                json={
                    "model": model,
                    "max_tokens": _DEFAULT_MAX_TOKENS,
                    "system": system,
                    "messages": history,
                },
                timeout=self.timeout,
            )
            if not resp.ok:
                raise RuntimeError(
                    f"{self.name} request failed ({resp.status_code}): {resp.text[:300]}"
                )
            data = resp.json()
            _log_usage(self.name, data.get("usage"))
            return _anthropic_text(self.name, data), data.get("stop_reason") == "max_tokens"

        return _continued(self.name, send, msg_list)


class ChatGPTConsumerClient(_ConsumerLLMBase):
    """
    ChatGPT subscription, Plus or Pro (`nesti /provider login chatgpt`).

    Talks to the Codex backend the official Codex CLI uses
    (`{chatgpt}/backend-api/codex/responses`, Responses API shape). Three
    things about that endpoint are not optional: the `chatgpt-account-id`
    header (claim `chatgpt_account_id` of the login id_token — captured at
    login, which is why a session stored before this tier existed must log in
    again), `store: false`, and `stream: true` — it only answers as an SSE
    stream, so the text is reassembled from `response.output_text.delta`
    events here. `session-id` (the Codex backend's cache-affinity key) and
    `prompt_cache_key` carry one UUID per client instance, so consecutive
    requests and runs reuse the cached prompt prefix.
    """

    name = "ChatGPT (consumer)"
    provider_key = "chatgpt"
    _API_URL = "https://chatgpt.com/backend-api/codex/responses"
    _ORIGINATOR = "codex_cli_rs"

    def __init__(self) -> None:
        super().__init__()
        # one cache affinity per process: runs follow each other within minutes, so they share the cached prompt prefix
        self._session_id = str(uuid.uuid4())

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        model = self._model()
        creds = self._credentials()
        account_id = creds.get("account_id")
        if not account_id:
            raise RuntimeError(
                f"{self.name}: stored session carries no account_id — run "
                "'nesti /provider login chatgpt' again (it is read from "
                "the id_token at login)."
            )

        instructions = [system_prompt]
        input_items: list[dict] = []
        for msg in self._history(user_prompt, messages):
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "system":
                instructions.append(content)
                continue
            input_items.append(
                {
                    "type": "message",
                    "role": role,
                    "content": [
                        {
                            "type": "output_text" if role == "assistant" else "input_text",
                            "text": content,
                        }
                    ],
                }
            )

        payload = {
            "model": model,
            "instructions": "\n\n".join(part for part in instructions if part),
            "input": input_items,
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "store": False,
            "stream": True,
            "include": [],
            "prompt_cache_key": self._session_id,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {creds['access_token']}",
            "chatgpt-account-id": account_id,
            "OpenAI-Beta": "responses=experimental",
            "originator": self._ORIGINATOR,
            "session-id": self._session_id,
        }
        with _post_json(
            self.name, self._API_URL, headers=headers, json=payload, timeout=self.timeout, stream=True
        ) as resp:
            if not resp.ok:
                raise RuntimeError(
                    f"{self.name} request failed ({resp.status_code}): {resp.text[:300]}"
                )
            return self._read_stream(resp)

    @classmethod
    def _read_stream(cls, resp: requests.Response) -> str:
        deltas: list[str] = []
        completed = ""
        usage = None
        # The Codex backend sends this stream without a Content-Type, so
        # requests has no encoding to apply and iter_lines(decode_unicode=True)
        # yields bytes. Split on bytes, then decode each complete line as
        # UTF-8 (the SSE wire encoding): a multi-byte character can never be
        # cut at a chunk boundary or mis-read as Latin-1.
        for raw_line in resp.iter_lines():
            line = raw_line.decode("utf-8", errors="replace")
            if not line.startswith("data:"):
                continue
            raw = line[len("data:") :].strip()
            if not raw or raw == "[DONE]":
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            event_type = event.get("type")
            if event_type == "response.output_text.delta":
                deltas.append(event.get("delta") or "")
            elif event_type == "response.completed":
                response = event.get("response") or {}
                completed = _responses_text(response)
                usage = response.get("usage")
            elif event_type in ("response.failed", "error"):
                detail = event.get("error") or (event.get("response") or {}).get("error")
                _log_usage(cls.name, usage)
                raise RuntimeError(f"ChatGPT Codex stream failed: {detail}")
        _log_usage(cls.name, usage)
        # Deltas are the normal path; the terminal event is the fallback for a
        # response delivered in one piece.
        text = "".join(deltas) or completed
        if not text.strip():
            raise RuntimeError("ChatGPT Codex stream carried no output text.")
        return text


class AntigravityConsumerClient(_ConsumerLLMBase):
    """
    Google Antigravity subscription through the official Antigravity CLI
    (`nesti /provider login antigravity`).

    Every call starts `agy acp` in an empty temporary directory
    (scripts.oauth.AcpConnection, bounded by NESTI_CONSUMER_TIMEOUT), opens
    one ACP session, sends the whole conversation as one role-labelled text
    prompt (an ACP session takes no injected history) and joins the streamed
    `agent_message_chunk` text. agy owns the Google credential; the
    TokenStore entry only marks the login. Every permission the agent asks
    for is rejected, so it can only answer in text.
    """

    name = "Antigravity (consumer)"
    provider_key = "antigravity"
    _TEXT_ONLY = "Answer with text only. Do not call tools, run commands or edit files."
    # agy reports account problems (licence, eligibility) as answer text: "⚠ … (#3501)".
    _AGY_WARNING = re.compile(r"\s*⚠.*\(#\d+\)\s*", re.S)
    _AUTH_REQUIRED = -32000

    @property
    def available(self) -> bool:
        return agy_binary() is not None and super().available

    def _call(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        binary = agy_binary()
        if binary is None:
            raise RuntimeError(
                f"{self.name}: the Antigravity CLI (agy) is not installed "
                "(run 'nesti /provider login antigravity')."
            )
        model, source = model_setting(_token_store(), self.provider_key)
        self.model = model
        ensure_agy_strict_permissions()  # every tool action must reach the permission request rejected below
        history = self._history(user_prompt, messages)
        blocks = [self._TEXT_ONLY]
        if system_prompt:
            blocks.append(f"SYSTEM:\n{system_prompt}")
        blocks += [f"{str(msg.get('role') or 'user').upper()}:\n{msg.get('content', '')}" for msg in history]
        _log_request(self.name, {"system": system_prompt, "messages": history})
        chunks: list[str] = []

        def collect(update: dict) -> None:
            content = update.get("content")
            if update.get("sessionUpdate") == "agent_message_chunk" and isinstance(content, dict) \
                    and content.get("type") == "text":
                chunks.append(content.get("text") or "")

        with AcpConnection(binary, self.timeout) as acp:
            try:
                session = acp.request("session/new", {"cwd": acp.cwd, "mcpServers": []})
            except AcpError as exc:
                if exc.code == self._AUTH_REQUIRED:
                    raise RuntimeError(
                        f"{self.name}: agy is not signed in ({exc.message}); "
                        "run 'nesti /provider login antigravity'."
                    ) from exc
                raise
            session_id = session.get("sessionId")
            models = session.get("models") if isinstance(session.get("models"), dict) else {}
            if model:
                try:
                    acp.request("session/set_model", {"sessionId": session_id, "modelId": model})
                except AcpError as exc:
                    ids = ", ".join(
                        str(m.get("modelId")) for m in models.get("availableModels") or [] if isinstance(m, dict)
                    )
                    raise RuntimeError(
                        f"{self.name}: agy rejected model {model!r} from {source} "
                        f"({exc.message}); available: {ids or 'none reported'}."
                    ) from exc
            # Empty = agy's current model; the label then shows the one agy reported.
            self.model = model or str(models.get("currentModelId") or "")
            result = acp.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": "\n\n".join(blocks)}]},
                collect,
            )
        usage = result.get("usage")
        _log_usage(self.name, usage if isinstance(usage, dict) else None)
        stop_reason = result.get("stopReason")
        if stop_reason != "end_turn":
            raise RuntimeError(f"{self.name}: agy stopped with {stop_reason!r}.")
        text = "".join(chunks)
        if not text.strip():
            raise RuntimeError(f"{self.name}: agy returned an empty reply.")
        if self._AGY_WARNING.fullmatch(text):
            raise RuntimeError(f"{self.name}: agy refused: {text.strip()}")
        return text


# One client class per priority name; the order comes from provider_priority().
_PROVIDER_CLIENTS: dict[str, type[BaseLLMClient]] = {
    "claude": ClaudeConsumerClient, "chatgpt": ChatGPTConsumerClient,
    "antigravity": AntigravityConsumerClient, "openrouter": OpenRouterLLMClient,
    "deepseek": DeepSeekLLMClient, "anthropic": AnthropicLLMClient,
    "cloudflare": CloudflareLLMClient, "groq": GroqLLMClient, "zai": ZaiLLMClient, "openai": OpenAILLMClient,
}


# ─────────────────────────────────────────────────────────────────────────────
# Unified client with cascading fallback
# ─────────────────────────────────────────────────────────────────────────────

class LLMClient:
    """
    Unified LLM client with an operator-ordered cascading fallback.

    Chain order (planners and coders alike):
        0..n  the provider priority (`nesti /provider priority`, else
              NESTI_PROVIDER_PRIORITY): consumer subscriptions and Platform
              APIs as peers, one failing provider handing over to the next;
        then  the local Ollama tier, when enabled.

    Coding cascade (hybrid):
        • API / timeout errors  → immediate cascade within the same attempt.
        • Test failures         → task_engine calls escalate_coder() to raise
                                  _min_coder_tier before the next attempt.

    The two cascade mechanisms are independent:
        – _min_coder_tier is the floor; generate_code() starts there each call.
        – If the floor provider has an API error, it cascades upward within
          that same call and also advances _min_coder_tier so the next call
          won't retry a known-broken provider.
        – When every tier from the floor up has failed, the tiers BELOW the
          floor that have not failed during this issue are tried, strongest
          first.  Escalation passed over them for output quality, not because
          they are down, and a weaker answer beats abandoning the attempt
          while a reachable coder was never asked.
        – apply_provider_priority() re-reads the order and clears the floor and
          that failure record at the start of every issue (graph/nodes.py
          keeps one LLMClient per loop).

    Unavailable or deactivated tiers are skipped at attempt time, never
    removed: a login, logout or `nesti /provider deactivate` while the loop
    runs changes the next call.

    Telegram notifications are sent on every failure and tier escalation.
    """

    def __init__(self) -> None:
        # One client per priority name, shared across both chains.
        self._providers: dict[str, BaseLLMClient] = {name: cls() for name, cls in _PROVIDER_CLIENTS.items()}
        self._hermes = HermesLLMClient()
        self._qwen = QwenLLMClient()
        self._planners: list[BaseLLMClient] = []
        self._coders: list[BaseLLMClient] = []
        # Minimum coder tier; raised by escalate_coder() after test failures
        self._min_coder_tier: int = 0
        # Tiers that raised an API error during the current issue; never
        # retried (not even as a fallback) until apply_provider_priority().
        self._api_failed_coders: set[int] = set()
        # Provider that last answered successfully. The pipeline logs and the
        # Merge Request body attribute the work to it, so it must be the
        # provider that actually served the call, not the chain head.
        self._last_planner: BaseLLMClient | None = None
        self._last_coder: BaseLLMClient | None = None
        self.apply_provider_priority()

    # ── Planning ──────────────────────────────────────────────────────────────

    def generate_plan(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        """
        Try planners in cascade order.  Returns the first successful plan.
        Raises RuntimeError only when every planner in the chain has failed.

        *messages*, when provided, is forwarded verbatim to each provider as the
        conversation history; when None the providers behave single-turn.
        """
        last_exc: Exception | None = None

        for idx, provider in enumerate(self._planners):
            if not _ready(provider):
                logger.debug("Planner %s skipped – unavailable.", provider.name)
                continue
            try:
                user, history = (user_prompt, messages) if provider.caches_user_prefix \
                    else _without_cache_break(user_prompt, messages)
                with stats.llm_request("plan", provider):
                    result = provider.generate_plan(system_prompt, user, history)
                self._last_planner = provider
                if idx > 0:
                    logger.info(
                        "Plan obtained via tier-%d planner: %s", idx, provider.label
                    )
                return result
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("Planner %s failed: %s", provider.name, exc)
                telegram_notify(
                    f"⚠️ Planner <b>{provider.name}</b> failed (tier {idx}):\n"
                    f"<code>{exc}</code>"
                )
                last_exc = exc

        err = "All planning providers exhausted."
        logger.error(err)
        telegram_notify(f"❌ {err} Issue will be reopened.")
        raise RuntimeError(err) from last_exc

    # ── Coding ────────────────────────────────────────────────────────────────

    def generate_code(
        self,
        system_prompt: str,
        user_prompt: str,
        messages: list[dict] | None = None,
    ) -> str:
        """
        Try coders starting from _min_coder_tier, then fall back below it.

        API failures advance _min_coder_tier immediately so the next call
        in the same attempt, or any subsequent attempt, won't retry a
        provider that is currently unreachable.  When every tier from the
        floor up has failed, the untried tiers below the floor answer instead
        (strongest first) — see the class docstring.

        *messages*, when provided, is forwarded verbatim to each provider as the
        conversation history; when None the providers behave single-turn.

        Raises RuntimeError only when every reachable coder has failed.
        """
        last_exc: Exception | None = None

        for idx in self._coder_order():
            provider = self._coders[idx]
            try:
                user, history = (user_prompt, messages) if provider.caches_user_prefix \
                    else _without_cache_break(user_prompt, messages)
                with stats.llm_request("code", provider):
                    result = provider.generate_code(system_prompt, user, history)
                self._last_coder = provider
                if idx > self._min_coder_tier:
                    logger.info(
                        "Code obtained via tier-%d coder: %s (API cascade).",
                        idx,
                        provider.label,
                    )
                elif idx < self._min_coder_tier:
                    logger.info(
                        "Code obtained via tier-%d coder: %s (fallback below the "
                        "escalation floor – every higher tier failed).",
                        idx,
                        provider.label,
                    )
                return result
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("Coder %s failed: %s", provider.name, exc)
                telegram_notify(
                    f"⚠️ Coder <b>{provider.name}</b> failed (tier {idx}):\n"
                    f"<code>{exc}</code>"
                )
                self._api_failed_coders.add(idx)
                if idx >= self._min_coder_tier:
                    # Advance floor so next call skips this broken provider
                    self._min_coder_tier = idx + 1
                last_exc = exc

        err = "All coding providers exhausted."
        logger.error(err)
        telegram_notify(f"❌ {err} Issue will be reopened.")
        raise RuntimeError(err) from last_exc

    def escalate_coder(self) -> None:
        """
        Advance the minimum coder tier to the next *available* provider.

        Called by node_on_layer_failure when a test layer fails – signals
        that the current provider's output quality is insufficient and the
        next tier should be used on the following attempt. Unavailable tiers
        (a consumer provider with no session, an unconfigured API key) are
        stepped over, so escalation always lands on something callable.

        This is distinct from API-failure escalation (which happens inside
        generate_code automatically); this handles quality-based escalation.
        """
        old_name = self.current_coder_name

        # Step up from the tier that actually serves the next call, not from
        # the raw floor: after an API cascade the floor can sit on an
        # unavailable tier below it, and "escalating" from there lands on the
        # very provider that just failed the tests (DeepSeek → DeepSeek).
        current = self._effective_coder_tier()
        start = (current if current is not None else self._min_coder_tier) + 1
        for idx in range(start, len(self._coders)):
            if not self._usable_coder(idx):
                continue
            self._min_coder_tier = idx
            new_name = self._coders[idx].name
            logger.info(
                "Coder tier escalated (test failure): %s → %s", old_name, new_name
            )
            telegram_notify(
                f"📈 Coder escalated due to test failure:\n"
                f"<b>{old_name}</b> → <b>{new_name}</b>"
            )
            return

        logger.warning(
            "escalate_coder() called but no higher tier is available (current: %s). "
            "No further escalation possible.",
            old_name,
        )

    def apply_provider_priority(self) -> None:
        """
        Rebuild both chains from the provider priority and put the coder floor
        back on the head of the chain for a new issue.

        The priority (saved by `nesti /provider priority`, else
        NESTI_PROVIDER_PRIORITY) is re-read per issue, so the floor's indices
        always refer to the current order; activation is re-checked per
        attempt. ``graph/nodes.py`` holds one module-level LLMClient for the
        whole ``--loop`` process, so without this the escalations of one issue
        would carry over to every later one.
        """
        try:
            saved = _token_store().get_priority()
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Provider priority unreadable (%s) – using NESTI_PROVIDER_PRIORITY.", exc)
            saved = None
        ordered = [self._providers[n] for n in provider_priority(saved) if n in self._providers]
        self._planners = ordered + ([self._hermes] if self._hermes.available else [])
        self._coders = ordered + ([self._qwen] if self._qwen.available else [])
        self._min_coder_tier = 0
        self._api_failed_coders.clear()
        logger.info(
            "Provider priority – Planners: [%s] | Coders: [%s]",
            ", ".join(f"{p.name}{'' if _ready(p) else ' (unavailable)'}" for p in self._planners),
            ", ".join(f"{c.name}{'' if _ready(c) else ' (unavailable)'}" for c in self._coders),
        )

    def _usable_coder(self, idx: int) -> bool:
        """Configured/logged in, and no API failure during the current issue."""
        return _ready(self._coders[idx]) and idx not in self._api_failed_coders

    def _coder_order(self) -> list[int]:
        """Tiers generate_code() tries: the floor upward, then below it, strongest first."""
        usable = [idx for idx in range(len(self._coders)) if self._usable_coder(idx)]
        floor = self._min_coder_tier
        return [idx for idx in usable if idx >= floor] + [
            idx for idx in reversed(usable) if idx < floor
        ]

    def _effective_coder_tier(self) -> int | None:
        """Index of the coder generate_code() will try first, or None."""
        order = self._coder_order()
        return order[0] if order else None

    @property
    def current_coder_name(self) -> str:
        """Human-readable name of the coder tier that will be tried next."""
        idx = self._effective_coder_tier()
        return self._coders[idx].name if idx is not None else "none (all exhausted)"

    @property
    def last_coder_label(self) -> str:
        """`<name> (<billing>, model <model>)` of the coder that last answered."""
        return self._last_coder.label if self._last_coder else "unknown provider"

    @property
    def last_planner_label(self) -> str:
        """Same, for the planner that last answered."""
        return self._last_planner.label if self._last_planner else "unknown provider"

    def last_coder_attribution(self) -> dict[str, str]:
        """Structured attribution of the coder that produced the current code.

        Carried through IssueState rather than read again at commit time:
        `_min_coder_tier` moves during a run, so the chain head at commit is
        not necessarily the provider whose output is being merged.
        """
        provider = self._last_coder
        if provider is None:
            return {"provider": "unknown", "model": "unknown", "billing": "unknown"}
        return {
            "provider": provider.name,
            "model": provider.model or "unknown",
            "billing": provider.billing,
        }
