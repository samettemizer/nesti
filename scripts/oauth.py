"""
scripts/oauth.py - Nesti provider CLI ("nesti /provider", "nesti /usage").

Model management (openrouter, cloudflare, groq, zai, openai, claude, chatgpt, antigravity):
    nesti /provider models <name> [search] [--json]
    nesti /provider <name> models [search] [--json]
    nesti /provider model <name> [model-id|--reset|--json]

OpenRouter lists its public catalog: text-input/text-output model IDs, context
sizes and indicative USD prices per million tokens. Cloudflare AI Gateway lists
the account's text-generation models (CLOUDFLARE_API_KEY, CLOUDFLARE_ACCOUNT_ID)
without prices: its price fields are undocumented. Groq (GROQ_API_KEY) lists its
active models with a context large enough for Nesti; it reports no prices. Z.ai
(ZAI_API_KEY) lists model ids only, from an undocumented endpoint. OpenAI
(OPENAI_API_KEY) lists ids only too, its non-text models included. A consumer
subscription lists the models its stored session can use, fetched live with that
session (renewed and saved first); they carry no per-token price. Listing never
makes an inference call. A selection is shared by planning and coding, persists
without a TTL at nesti:provider:model:<name>, and overrides the provider's .env
model (OPENROUTER_MODEL, CLOUDFLARE_MODEL, GROQ_MODEL, ZAI_MODEL, OPENAI_MODEL,
NESTI_CLAUDE_CONSUMER_MODEL → ANTHROPIC_MODEL, NESTI_CHATGPT_MODEL,
NESTI_ANTIGRAVITY_MODEL). A running orchestrator reads it on each call; --reset
restores the environment setting. No implicit OpenRouter, Cloudflare, Groq, Z.ai
or OpenAI model is selected and no API enable flag is changed. If Redis cannot be
read, inference fails closed rather than using a different model. /usage also
reads OpenRouter's API-key USD budget. Provider/model --json output is a
credential-free host-menu transport.

Provider status as of 2026-09-20 (see RISK_NOTICES below for citations):

    gpt-plus     Live. OpenAI has made no equivalent ToS statement (and an
                 OpenAI engineer has publicly endorsed third-party harness
                 use of Codex/ChatGPT subscriptions). Implemented via the
                 same public OAuth client Codex CLI uses.
    antigravity  Live — the official Antigravity CLI (agy) over ACP, signed in
                 with the operator's own Google account (`agy acp --login`).
                 Google's guidance on third-party coding agents is
                 inconsistent; login prints a notice and asks first.
    claude       Live — Anthropic's Consumer ToS restricts
                 OAuth-token use to Claude Code/claude.ai and enforces this
                 server-side for unofficial harnesses
                 (github.com/anthropics/claude-code/issues/8052). This was
                 explicitly accepted as a known risk for this project, not
                 discovered and ignored. Revisit if Anthropic tightens
                 enforcement further.
"""

import base64
import functools
import hashlib
import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Optional, Protocol, cast
from urllib.parse import parse_qs, urlencode, urlparse

import redis
import requests

from scripts import nesti_plugins

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("oauth-cli")

_DEFAULT_REDIS_URL = "redis://nesti-redis:6379/0"
_OAUTH_PREFIX = "ai-dev:oauth:tokens:"
_MODEL_PREFIX = "nesti:provider:model:"
_PRIORITY_KEY = "nesti:provider:priority"
_INACTIVE_KEY = "nesti:provider:inactive"
# Every provider that takes part in the priority; unlisted ones follow in this order.
PRIORITY_PROVIDERS = (
    "claude", "chatgpt", "antigravity", "openrouter", "deepseek", "anthropic", "cloudflare", "groq", "zai", "openai",
)
PLATFORM_PROVIDERS = ("openrouter", "deepseek", "anthropic", "cloudflare", "groq", "zai", "openai")
_API_ENABLED_DEFAULTS = {
    "openrouter": "false", "deepseek": "true", "anthropic": "false", "cloudflare": "false", "groq": "false",
    "zai": "false", "openai": "false",
}
# Environment model settings per provider, first non-empty wins; a `nesti /provider model` selection overrides them.
MODEL_ENV_VARS = {
    "openrouter": ("OPENROUTER_MODEL",),
    "cloudflare": ("CLOUDFLARE_MODEL",),
    "groq": ("GROQ_MODEL",),
    "zai": ("ZAI_MODEL",),
    "openai": ("OPENAI_MODEL",),
    "claude": ("NESTI_CLAUDE_CONSUMER_MODEL", "ANTHROPIC_MODEL"),
    "chatgpt": ("NESTI_CHATGPT_MODEL",),
    "antigravity": ("NESTI_ANTIGRAVITY_MODEL",),
}
# Used when no selection and no environment setting exist; absent = empty (Platform APIs: none, antigravity: agy's own).
_MODEL_DEFAULTS = {"claude": "claude-sonnet-4-6", "chatgpt": "gpt-6.1-sol"}
# Consumer and _KEYED_CATALOGS model lists: at most this many seconds per request / agy session.
_MODEL_LIST_TIMEOUT = 30
OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"
CLOUDFLARE_API_BASE = "https://api.cloudflare.com/client/v4/accounts"
_CLOUDFLARE_PAGE_SIZE = 100  # the API's maximum
GROQ_API_BASE = "https://api.groq.com/openai/v1"
# The pay-per-token API. Never the GLM Coding Plan endpoint: its terms allow only Z.ai's listed tools.
ZAI_API_BASE = "https://api.z.ai/api/paas/v4"
OPENAI_API_BASE = "https://api.openai.com/v1"
# Smaller contexts cannot hold a Nesti prompt; this also leaves out Groq's speech and guard models.
_MIN_CONTEXT = 8192
# The official Antigravity CLI: installed into the nesti_antigravity_data volume
# (mounted at /root/.gemini), next to its Google credential and settings.
AGY_INSTALL_DIR = os.path.join(os.path.expanduser("~"), ".gemini", "bin")
AGY_INSTALLER_URL = "https://antigravity.google/cli/install.sh"
AGY_SETTINGS_PATH = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "settings.json")

# Refresh an OAuth credential this many seconds before it actually expires, so
# a long-running inference call never starts on a token that dies mid-flight.
# llm_client.py's consumer tier calls fresh_credentials() before every request.
_TOKEN_REFRESH_SKEW = 120


class ConsumerProvider(Protocol):
    name: str
    # True when get_usage() authenticates with the OAuth access token, so
    # fetch_usage() must renew (and persist) it through fresh_credentials()
    # first. get_usage() itself never persists anything.
    usage_needs_fresh_credentials: bool

    def get_usage(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        """Returns a dict describing remaining quota.

        ``remaining``/``limit`` are ``None`` when the provider has no public
        quota-introspection API — callers (the CLI and the pipeline's quota
        safety check) must treat ``None`` as "unknown", never as zero.
        """
        ...

    def fresh_credentials(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        """Return *token_data* with credentials that are usable right now.

        Renews whatever this provider needs (an OAuth access token) and
        returns the updated dict; returns the input
        unchanged when nothing had to be renewed. Callers persist the result
        when it differs so the renewed credential outlives the process.
        """
        ...

    def list_models(self, token_data: Dict[str, Any]) -> list[dict]:
        """Models this signed-in session can use, as listing rows (see _unpriced_model_rows).

        *token_data* must already be fresh (list_consumer_models renews and saves it first).
        """
        ...


class PasteLoginProvider(ConsumerProvider, Protocol):
    """A provider signed in by opening its URL and pasting the code back (claude, chatgpt)."""

    def get_auth_url(self) -> str:
        ...

    def exchange_token(self, code: str) -> Dict[str, Any]:
        ...


# ---------------------------------------------------------
# Risk notices — printed before every login attempt for these two
# providers, never gate execution. See module docstring.
# ---------------------------------------------------------

RISK_NOTICES: Dict[str, str] = {
    "lorem": (
        "Lorem's Consumer Terms of Service restrict OAuth-token use to "
        "LoremCode/lorem.ai and enforce this server-side for unofficial "
        "harnesses (400 \"This credential is only authorized for use with "
        "Lorem..."
    ),
    "ipsum": (
        "Community OAuth bridges for Ipsum IDE carry an "
        "explicit maintainer warning of account bans/shadow-bans for this "
        "exact pattern (github.com/anyaccount/ipsum-auth). "
        "Accepted risk for this project - proceeding."
    ),
}


# ---------------------------------------------------------
# Provider Implementations
# ---------------------------------------------------------

def _window_usage(windows: list[dict[str, Any]], source: str) -> Dict[str, Any]:
    """Quota summary for rate-limit *windows* ({label, used_percent, resets_at}).

    node_on_layer_failure reasons about one remaining/limit pair per provider,
    so ``remaining`` is the percent left in the most depleted window — the one
    that blocks first. The CLI renders every window.
    """
    if not windows:
        return {
            "remaining": None,
            "limit": None,
            "reset_time": None,
            "note": f"{source} reported no quota window for this account.",
        }
    tightest = max(windows, key=lambda w: w["used_percent"])
    return {
        "remaining": max(0, round(100 - tightest["used_percent"])),
        "limit": 100,
        "reset_time": tightest["resets_at"],
        "windows": windows,
    }


def _unpriced_model_rows(
    models: object, id_key: str, name_key: str, context_key: str | None, source: str
) -> list[dict]:
    """Listing rows for models without a known USD price; malformed entries and repeated ids are skipped.

    Rows keep the OpenRouter keys; prices are None and ``free`` False because a
    subscription bills its quota, Cloudflare's price fields are undocumented and the other APIs report none.
    An id that is not plain printable text is skipped: it could not be shown or selected safely.
    """
    if not isinstance(models, list):
        raise RuntimeError(f"{source} returned an invalid model list.")
    rows = []
    seen: set[str] = set()
    for model in models:
        if not isinstance(model, dict):
            continue
        model_id = model.get(id_key)
        if not isinstance(model_id, str) or not model_id or _display_text(model_id) != model_id or model_id in seen:
            continue
        seen.add(model_id)
        context = model.get(context_key) if context_key else None
        rows.append({
            "id": model_id, "name": _display_text(model.get(name_key)),
            "context": context if type(context) is int and context > 0 else None,
            "input_price": None, "output_price": None, "free": False,
        })
    return rows


class ClaudeProvider:
    """
    Claude Pro/Max via the same public OAuth client (client_id) and
    endpoints the official Claude Code CLI uses — see RISK_NOTICES['claude'].

    Authorize:      https://claude.ai/oauth/authorize
    Token exchange: https://platform.claude.com/v1/oauth/token
    Usage:          https://api.anthropic.com/api/oauth/usage
    """

    name = "claude"
    usage_needs_fresh_credentials = True
    # this is a public information. (not about nesti or nesti's developers)
    _CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
    _AUTH_URL = "https://claude.ai/oauth/authorize"
    _TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
    _USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
    _MODELS_URL = "https://api.anthropic.com/v1/models"
    _REDIRECT_URI = "https://platform.claude.com/oauth/code/callback"
    _SCOPES = "user:inference user:profile user:sessions:claude_code user:mcp_servers"
    # The token endpoint has been observed taking 40-60s under load; the
    # official CLI's hardcoded 15s timeout is a documented source of
    # spurious login failures this CLI must not repeat.
    _TOKEN_TIMEOUT = 120
    # Rate-limit windows reported by _USAGE_URL, in display order. Each is
    # {"utilization": <percent used, 0-100>, "resets_at": <ISO-8601>} or null
    # when the plan has no such window.
    _USAGE_WINDOWS = (
        ("seven_day", "7 Day"),
        ("five_hour", "5 Hour"),
        ("seven_day_sonnet", "7 Day Sonnet"),
        ("seven_day_opus", "7 Day Opus"),
    )

    def __init__(self) -> None:
        self._pending: Optional[Dict[str, str]] = None

    @staticmethod
    def _pkce_pair() -> tuple[str, str]:
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")
        return verifier, challenge

    def get_auth_url(self) -> str:
        verifier, challenge = self._pkce_pair()
        # The real manual flow uses the PKCE verifier itself as `state` and
        # returns it appended to the code as "CODE#STATE" on the success
        # page — this matches the documented, working behaviour of the
        # actual Claude Code CLI flow, not a simplification.
        self._pending = {"verifier": verifier}
        params = {
            "code": "true",
            "client_id": self._CLIENT_ID,
            "response_type": "code",
            "redirect_uri": self._REDIRECT_URI,
            "scope": self._SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": verifier,
        }
        return f"{self._AUTH_URL}?{urlencode(params)}"

    def exchange_token(self, code: str) -> Dict[str, Any]:
        if not self._pending:
            raise RuntimeError("get_auth_url() must be called first in this process.")
        raw = code.strip()
        auth_code, _, state = raw.partition("#")
        if not auth_code:
            raise RuntimeError("Empty authorization code.")
        resp = requests.post(
            self._TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "state": state or self._pending["verifier"],
                "client_id": self._CLIENT_ID,
                "redirect_uri": self._REDIRECT_URI,
                "code_verifier": self._pending["verifier"],
            },
            timeout=self._TOKEN_TIMEOUT,
        )
        if not resp.ok:
            raise RuntimeError(f"Token exchange failed ({resp.status_code}): {resp.text[:300]}")
        token_data = resp.json()
        return {
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token"),
            "expires_at": int(time.time()) + int(token_data.get("expires_in", 28800)),
            "account_email": (token_data.get("account") or {}).get("email_address"),
            "organization": (token_data.get("organization") or {}).get("name"),
            "provider": self.name,
        }

    def _refresh_tokens(self, refresh_token: str) -> Dict[str, Any]:
        resp = requests.post(
            self._TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self._CLIENT_ID,
            },
            timeout=self._TOKEN_TIMEOUT,
        )
        if not resp.ok:
            raise RuntimeError(f"Token refresh failed ({resp.status_code}): {resp.text[:200]}")
        return resp.json()

    def fresh_credentials(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        refresh_token = token_data.get("refresh_token")
        expires_at = int(token_data.get("expires_at") or 0)
        if not refresh_token or expires_at - int(time.time()) > _TOKEN_REFRESH_SKEW:
            return token_data
        payload = self._refresh_tokens(refresh_token)
        updated = dict(token_data)
        updated["access_token"] = payload["access_token"]
        updated["refresh_token"] = payload.get("refresh_token") or refresh_token
        updated["expires_at"] = int(time.time()) + int(payload.get("expires_in", 28800))
        return updated

    def get_usage(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        # Never renew the token here: a refresh rotates the refresh token and
        # revokes the access token it replaces, and this method cannot persist
        # the result — the stored session would be dead after one call.
        # fetch_usage() renews through fresh_credentials() and saves first.
        resp = requests.get(
            self._USAGE_URL,
            headers={
                "Authorization": f"Bearer {token_data.get('access_token')}",
                "anthropic-beta": "oauth-2025-04-20",
            },
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Usage request failed ({resp.status_code}): {resp.text[:200]}")
        payload = resp.json()
        windows = [
            {
                "label": f"Claude {label}",
                "used_percent": float(window["utilization"]),
                "resets_at": window.get("resets_at"),
            }
            for key, label in self._USAGE_WINDOWS
            if (window := payload.get(key)) and window.get("utilization") is not None
        ]
        return _window_usage(windows, self._USAGE_URL)

    def list_models(self, token_data: Dict[str, Any]) -> list[dict]:
        """GET /v1/models with the same OAuth headers ClaudeConsumerClient sends."""
        resp = requests.get(
            self._MODELS_URL,
            params={"limit": 1000},
            headers={
                "Authorization": f"Bearer {token_data.get('access_token')}",
                "anthropic-version": "2023-06-01",
                "anthropic-beta": "oauth-2025-04-20",
            },
            timeout=_MODEL_LIST_TIMEOUT,
        )
        if not resp.ok:
            raise RuntimeError(f"{self.name} model list request failed (HTTP {resp.status_code}).")
        payload = resp.json()
        models = payload.get("data") if isinstance(payload, dict) else None
        return _unpriced_model_rows(models, "id", "display_name", "max_input_tokens", self.name)


def agy_binary() -> str | None:
    """Path of the Antigravity CLI: `agy` on PATH, else the volume install; None when absent. No subprocess."""
    found = shutil.which("agy")
    if found:
        return found
    installed = os.path.join(AGY_INSTALL_DIR, "agy")
    return installed if os.path.isfile(installed) and os.access(installed, os.X_OK) else None


def ensure_agy_strict_permissions() -> None:
    """Make agy ask before every tool action, file reads included (`"toolPermission": "strict"`).

    Nesti rejects every permission request, so agy can only answer in text; its default mode may run
    read tools unasked (an injected issue could otherwise read the container's .env). Merges into
    AGY_SETTINGS_PATH keeping every other key, creates it when absent, writes only when the value
    differs. A file that is not a JSON object is never overwritten: RuntimeError instead.
    """
    try:
        with open(AGY_SETTINGS_PATH, encoding="utf-8") as handle:
            settings = json.load(handle)
    except FileNotFoundError:
        settings = {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"cannot read agy settings {AGY_SETTINGS_PATH} ({exc}); fix or remove it so Nesti can set "
            '"toolPermission": "strict".'
        ) from exc
    if not isinstance(settings, dict):
        raise RuntimeError(
            f"agy settings {AGY_SETTINGS_PATH} is not a JSON object; fix or remove it so Nesti can set "
            '"toolPermission": "strict".'
        )
    if settings.get("toolPermission") == "strict":
        return
    settings["toolPermission"] = "strict"
    os.makedirs(os.path.dirname(AGY_SETTINGS_PATH), exist_ok=True)
    staged = AGY_SETTINGS_PATH + ".nesti-tmp"
    with open(staged, "w", encoding="utf-8") as handle:
        json.dump(settings, handle, indent=2)
        handle.write("\n")
    os.replace(staged, AGY_SETTINGS_PATH)


class AcpError(RuntimeError):
    """A JSON-RPC error response from the ACP agent."""

    def __init__(self, method: str, code: object, message: str) -> None:
        super().__init__(f"agy {method} failed ({code}): {message}")
        self.code = code
        self.message = message


class AcpConnection:
    """
    One `agy acp` process speaking ACP (Agent Client Protocol: JSON-RPC 2.0,
    one JSON object per line) on its stdin/stdout; `initialize` runs on entry.

    The agent runs in a fresh empty temporary directory (``cwd``), so no
    repository file is reachable, and in its own process group. A watchdog
    kills that group after *timeout* seconds, which also unblocks a pending
    read or write; leaving the context always kills and reaps the process and
    removes the directory. Requests the agent sends back are answered here:
    every permission is rejected, any other client method is unsupported.
    """

    _CLIENT_INFO = {"name": "nesti", "version": "1"}
    _STDERR_TAIL = 400

    def __init__(self, binary: str, timeout: float) -> None:
        self.binary = binary
        self.timeout = timeout
        self.cwd = ""
        self.timed_out = False
        self._next_id = 0
        self._workdir: tempfile.TemporaryDirectory | None = None
        self._stderr: Any = None
        self._proc: subprocess.Popen | None = None
        self._watchdog: threading.Timer | None = None

    def __enter__(self) -> "AcpConnection":
        self._workdir = tempfile.TemporaryDirectory(prefix="nesti-agy-")
        self.cwd = self._workdir.name
        try:
            # A file, not a pipe: never needs draining, and its tail explains an early exit.
            self._stderr = tempfile.TemporaryFile()
            self._proc = subprocess.Popen(
                [self.binary, "acp"], cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=self._stderr, start_new_session=True,
            )
            self._watchdog = threading.Timer(self.timeout, self._expire)
            self._watchdog.daemon = True
            self._watchdog.start()
            self.request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": self._CLIENT_INFO,
            })
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Kill and reap the agent, close its streams and remove the working directory."""
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        if self._proc is not None:
            self._kill()
            self._proc.wait()
            for stream in (self._proc.stdin, self._proc.stdout):
                try:
                    stream.close()
                except OSError:
                    pass  # unflushed input to a killed agent
            self._proc = None
        if self._stderr is not None:
            self._stderr.close()
            self._stderr = None
        if self._workdir is not None:
            self._workdir.cleanup()
            self._workdir = None

    def _expire(self) -> None:
        self.timed_out = True
        self._kill()

    def _kill(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass  # already gone; close() must still finish its cleanup

    def request(
        self,
        method: str,
        params: Dict[str, Any],
        on_update: Callable[[Dict[str, Any]], None] | None = None,
    ) -> Dict[str, Any]:
        """Send one request and return its result; `session/update` notifications go to *on_update*.

        Raises AcpError for an error response, RuntimeError when the agent exits or times out first.
        """
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}, method)
        while True:
            message = self._receive(method)
            if "method" in message:
                if "id" in message:
                    self._answer(message, method)
                elif message["method"] == "session/update" and on_update is not None:
                    update = (message.get("params") or {}).get("update")
                    if isinstance(update, dict):
                        on_update(update)
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                error = message["error"] if isinstance(message["error"], dict) else {}
                raise AcpError(method, error.get("code"), str(error.get("message", "")))
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def _answer(self, message: Dict[str, Any], pending: str) -> None:
        """Reject every permission the agent asks for; no other client method is offered."""
        if message["method"] == "session/request_permission":
            options = (message.get("params") or {}).get("options") or []
            reject = next(
                (o.get("optionId") for o in options
                 if isinstance(o, dict) and str(o.get("kind", "")).startswith("reject")),
                None,
            )
            outcome = {"outcome": "selected", "optionId": reject} if reject is not None else {"outcome": "cancelled"}
            reply: Dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}}
        else:
            reply = {"jsonrpc": "2.0", "id": message["id"],
                     "error": {"code": -32601, "message": f"Method not found: {message['method']}"}}
        self._send(reply, pending)

    def _send(self, message: Dict[str, Any], method: str) -> None:
        try:
            self._proc.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
            self._proc.stdin.flush()
        except OSError as exc:
            raise self._failure(method) from exc

    def _receive(self, method: str) -> Dict[str, Any]:
        while True:
            line = self._proc.stdout.readline()
            if not line:
                raise self._failure(method)
            try:
                message = json.loads(line)
            except ValueError:
                continue  # not a protocol line
            if isinstance(message, dict):
                return message

    def _failure(self, method: str) -> RuntimeError:
        try:
            code = self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            code = None
        if self.timed_out:
            return RuntimeError(f"agy did not answer within {self.timeout}s; the process was killed.")
        self._stderr.seek(0, os.SEEK_END)
        self._stderr.seek(max(0, self._stderr.tell() - self._STDERR_TAIL))
        tail = self._stderr.read().decode("utf-8", errors="replace").strip()
        return RuntimeError(f"agy exited (code {code}) before answering {method}: {tail or 'no output'}")


class AntigravityProvider:
    """
    Google Antigravity through the official Antigravity CLI (`agy`) over ACP.

    agy owns the Google sign-in and renews its own tokens; its credential
    lives under ~/.gemini (the nesti_antigravity_data volume in the
    container). The TokenStore entry is only a marker that the operator
    signed in with `nesti /provider login antigravity`, so the provider takes
    part in the priority and activation like the other consumers.
    """

    name = "antigravity"
    usage_needs_fresh_credentials = False
    NOTICE = (
        "Google supports ACP-compatible editors, but its guidance on third-party coding agents is "
        "inconsistent. Nesti uses the official Antigravity CLI (agy) over ACP with your Antigravity "
        "login. Nesti does not collect or store any information about you."
    )
    QUESTION = "Sign in with your Google account (the only option)? [y/N] "
    _LOGOUT_TIMEOUT = 30
    _OUTPUT_TAIL = 400
    _ACP_AUTH_REQUIRED = -32000

    def fresh_credentials(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        """agy renews its own tokens; the stored marker never changes."""
        return token_data

    def get_usage(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        """Unknown: agy's usage output has no verified schema, so nothing is guessed."""
        return {
            "remaining": None,
            "limit": None,
            "reset_time": None,
            "note": "agy reports Antigravity quota: run 'docker exec -it nesti-orchestrator agy usage'.",
        }

    def install(self) -> str:
        """Run the official installer into AGY_INSTALL_DIR; returns the agy path, raises RuntimeError on failure."""
        if shutil.which("curl") is None:
            raise RuntimeError("curl is not installed; it is needed to download the Antigravity CLI.")
        result = subprocess.run(
            ["bash", "-c", 'set -o pipefail; curl -fsSL "$1" | bash -s -- --dir "$2"', "bash",
             AGY_INSTALLER_URL, AGY_INSTALL_DIR],
            capture_output=True, text=True, errors="replace", check=False,
        )
        binary = agy_binary()
        if result.returncode != 0 or binary is None:
            tail = (result.stdout + result.stderr).strip()[-self._OUTPUT_TAIL:]
            raise RuntimeError(
                f"the Antigravity CLI installer failed (exit {result.returncode}): {tail or 'no output'}"
            )
        return binary

    def login(self, binary: str) -> Dict[str, Any]:
        """`agy acp --login` on the user's terminal; returns the TokenStore marker, raises RuntimeError on failure.

        Inherited stdio, never pipes: with a piped stdin agy's token exchange fails ("Invalid code verifier").
        """
        code = subprocess.run([binary, "acp", "--login"], check=False).returncode
        if code != 0:
            raise RuntimeError(f"agy acp --login exited with code {code}.")
        ensure_agy_strict_permissions()
        return {"provider": self.name, "auth": "agy", "logged_in_at": int(time.time())}

    def logout(self, binary: str) -> None:
        """Sign agy out over ACP (`initialize` → `logout`), which deletes its credential file."""
        with AcpConnection(binary, self._LOGOUT_TIMEOUT) as acp:
            acp.request("logout", {})

    def list_models(self, token_data: Dict[str, Any]) -> list[dict]:
        """`models.availableModels` of a fresh ACP session (`initialize` → `session/new`); no prompt is sent."""
        binary = agy_binary()
        if binary is None:
            raise RuntimeError("the Antigravity CLI (agy) is not installed; run 'nesti /provider login antigravity'.")
        with AcpConnection(binary, _MODEL_LIST_TIMEOUT) as acp:
            try:
                session = acp.request("session/new", {"cwd": acp.cwd, "mcpServers": []})
            except AcpError as exc:
                if exc.code == self._ACP_AUTH_REQUIRED:
                    raise RuntimeError(
                        f"agy is not signed in ({exc.message}); run 'nesti /provider login antigravity'."
                    ) from exc
                raise
        models = session.get("models")
        available = models.get("availableModels") if isinstance(models, dict) else None
        return _unpriced_model_rows(available, "modelId", "name", None, "agy")


class ChatGPTProvider:
    """
    ChatGPT subscription, Plus or Pro (Codex), via the same public OAuth
    client the official Codex CLI uses (client_id is a public application
    identifier, not a secret — every Codex CLI install shares it, the same
    way every VS Code install shares one GitHub OAuth client_id).

    Authorize:      https://auth.openai.com/oauth/authorize
    Token exchange: https://auth.openai.com/oauth/token
    Usage:          https://chatgpt.com/backend-api/wham/usage
    Scopes:         openid profile email offline_access

    The container has no bound host port for a loopback callback (see the
    plan's contingency), so this uses PKCE with a manual code paste: the
    browser will try to redirect to an unreachable http://localhost:1455/...
    URL after authorizing — the user copies that whole (failed) address-bar
    URL back into the prompt and this class extracts ?code= from it.
    """

    name = "chatgpt"
    usage_needs_fresh_credentials = True
    # this is a public information. (not about nesti or nesti's developers)
    _CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
    _AUTH_URL = "https://auth.openai.com/oauth/authorize"
    _TOKEN_URL = "https://auth.openai.com/oauth/token"
    # What the official Codex CLI's /status reads (openai/codex,
    # backend-client rate_limit_status_url). Undocumented, like Claude's.
    _USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
    # The Codex backend's model catalog requires a Codex CLI semver (missing/invalid → HTTP 400)
    # and offers newer models only to newer clients: one pinned release (openai/codex rust-v0.174.0).
    _MODELS_URL = "https://chatgpt.com/backend-api/codex/models"
    _CLIENT_VERSION = "0.174.0"
    _ORIGINATOR = "codex_cli_rs"
    _REDIRECT_URI = "http://localhost:1455/auth/callback"
    _SCOPES = "openid profile email offline_access"

    def __init__(self) -> None:
        self._pending: Optional[Dict[str, str]] = None

    @staticmethod
    def _pkce_pair() -> tuple[str, str]:
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")
        return verifier, challenge

    def get_auth_url(self) -> str:
        verifier, challenge = self._pkce_pair()
        state = secrets.token_urlsafe(16)
        # Single CLI invocation == single in-flight login, so instance state
        # is sufficient; nothing here is persisted or shared across processes.
        self._pending = {"verifier": verifier, "state": state}
        params = {
            "response_type": "code",
            "client_id": self._CLIENT_ID,
            "redirect_uri": self._REDIRECT_URI,
            "scope": self._SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        return f"{self._AUTH_URL}?{urlencode(params)}"

    def exchange_token(self, code: str) -> Dict[str, Any]:
        if not self._pending:
            raise RuntimeError("get_auth_url() must be called first in this process.")
        raw = code.strip()
        if raw.startswith("http"):
            auth_code = parse_qs(urlparse(raw).query).get("code", [None])[0]
        else:
            auth_code = raw
        if not auth_code:
            raise RuntimeError(
                "No 'code' parameter found in the pasted value. Paste either "
                "the bare code or the full (unreachable) redirect URL."
            )
        payload = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": self._REDIRECT_URI,
            "client_id": self._CLIENT_ID,
            "code_verifier": self._pending["verifier"],
        }
        resp = requests.post(
            self._TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=payload,
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"Token exchange failed ({resp.status_code}): {resp.text[:300]}")
        token_data = resp.json()
        return self._store_shape(token_data)

    @staticmethod
    def _account_id(id_token: str) -> Optional[str]:
        """Extract `chatgpt_account_id` from the id_token's OpenAI auth claim.

        The Codex backend rejects a request that does not carry this account
        id in the `chatgpt-account-id` header, and it exists nowhere else in
        the token response — it is a claim inside the (unsigned-on-our-side,
        read-only) JWT payload.
        """
        try:
            payload_b64 = id_token.split(".")[1]
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded))
            auth_claim = claims.get("https://api.openai.com/auth") or {}
            account_id = auth_claim.get("chatgpt_account_id")
            return account_id if isinstance(account_id, str) and account_id else None
        except Exception:  # pylint: disable=broad-except
            return None

    def _store_shape(self, token_data: Dict[str, Any], previous: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        id_token = token_data.get("id_token") or (previous or {}).get("id_token") or ""
        return {
            **(previous or {}),
            "access_token": token_data["access_token"],
            "refresh_token": token_data.get("refresh_token")
            or (previous or {}).get("refresh_token"),
            "id_token": id_token,
            "account_id": self._account_id(id_token) or (previous or {}).get("account_id"),
            "expires_at": int(time.time()) + int(token_data.get("expires_in", 3600)),
            "provider": self.name,
        }

    def _refresh_tokens(self, refresh_token: str) -> Dict[str, Any]:
        resp = requests.post(
            self._TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self._CLIENT_ID,
                "scope": self._SCOPES,
            },
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"Token refresh failed ({resp.status_code}): {resp.text[:200]}")
        return resp.json()

    def fresh_credentials(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        refresh_token = token_data.get("refresh_token")
        expires_at = int(token_data.get("expires_at") or 0)
        if not refresh_token or expires_at - int(time.time()) > _TOKEN_REFRESH_SKEW:
            return token_data
        return self._store_shape(self._refresh_tokens(refresh_token), previous=token_data)

    def get_usage(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        # Never renew the token here: fetch_usage() renews through
        # fresh_credentials() and saves the result before calling this.
        account_id = token_data.get("account_id")
        if not account_id:
            raise RuntimeError(
                "stored session carries no account_id — run "
                "'nesti /provider login chatgpt' again."
            )
        resp = requests.get(
            self._USAGE_URL,
            headers={
                "Authorization": f"Bearer {token_data.get('access_token')}",
                "ChatGPT-Account-Id": account_id,
            },
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"Usage request failed ({resp.status_code}): {resp.text[:200]}")
        rate_limit = resp.json().get("rate_limit") or {}
        # Each window is {"used_percent", "limit_window_seconds", "reset_at":
        # <unix seconds>}. Longest first, like Claude's "7 Day" above "5 Hour";
        # ordered by length rather than by key, so a label never depends on
        # which slot a window arrives in.
        reported = sorted(
            (w for key in ("primary_window", "secondary_window") if (w := rate_limit.get(key))),
            key=lambda w: w["limit_window_seconds"],
            reverse=True,
        )
        windows = [
            {
                "label": f"ChatGPT {self._window_label(w['limit_window_seconds'])}",
                "used_percent": float(w["used_percent"]),
                "resets_at": datetime.fromtimestamp(w["reset_at"], tz=timezone.utc).isoformat(),
            }
            for w in reported
        ]
        return _window_usage(windows, self._USAGE_URL)

    def list_models(self, token_data: Dict[str, Any]) -> list[dict]:
        """The Codex catalog (`models[]`: slug, display_name, context_window), picker and hidden models, by priority."""
        account_id = token_data.get("account_id")
        if not account_id:
            raise RuntimeError("stored session carries no account_id — run 'nesti /provider login chatgpt' again.")
        resp = requests.get(
            self._MODELS_URL,
            params={"client_version": self._CLIENT_VERSION},
            headers={
                "Authorization": f"Bearer {token_data.get('access_token')}",
                "chatgpt-account-id": account_id,
                "originator": self._ORIGINATOR,
                "Accept": "application/json",
            },
            timeout=_MODEL_LIST_TIMEOUT,
        )
        if not resp.ok:
            raise RuntimeError(f"{self.name} model list request failed (HTTP {resp.status_code}).")
        payload = resp.json()
        models = payload.get("models") if isinstance(payload, dict) else None
        if isinstance(models, list):
            # visibility "list" = Codex picker, "hide" = usable by id; "none" is not offered.
            models = sorted(
                (m for m in models if isinstance(m, dict) and m.get("visibility") != "none"),
                key=lambda m: m["priority"] if type(m.get("priority")) is int else sys.maxsize,
            )
        return _unpriced_model_rows(models, "slug", "display_name", "context_window", self.name)

    @staticmethod
    def _window_label(seconds: int) -> str:
        """'7 Day' / '5 Hour' for a window length, matching Claude's labels."""
        if seconds % 86400 == 0:
            return f"{seconds // 86400} Day"
        if seconds % 3600 == 0:
            return f"{seconds // 3600} Hour"
        return f"{seconds // 60} Min"


PROVIDERS: Dict[str, ConsumerProvider] = {
    "claude": ClaudeProvider(),
    "chatgpt": ChatGPTProvider(),
    "antigravity": AntigravityProvider(),
}


def list_provider_models(provider_name: str, search: str = "") -> list[dict]:
    """Fetch selectable text models from OpenRouter's live public catalog."""
    if provider_name != "openrouter":
        raise ValueError(f"Catalog discovery is not supported for '{provider_name}'. Supported: openrouter")
    response = requests.get(
        f"{OPENROUTER_API_BASE}/models",
        params={"output_modalities": "text", "input_modalities": "text"},
        timeout=int(os.environ.get("OPENROUTER_TIMEOUT", "600")),
    )
    response.raise_for_status()
    payload = response.json()
    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        raise ValueError("OpenRouter returned an invalid model catalog.")
    query = search.casefold()
    return [
        model for model in models
        if isinstance(model, dict) and isinstance(model.get("id"), str) and model["id"]
        and isinstance(model.get("architecture"), dict)
        and isinstance(model["architecture"].get("input_modalities"), list)
        and isinstance(model["architecture"].get("output_modalities"), list)
        and "text" in model["architecture"]["input_modalities"]
        and "text" in model["architecture"]["output_modalities"]
        and (not query or query in f"{model['id']} {model.get('name', '')}".casefold())
    ]


def _platform_settings(name: str, source: str) -> list[str]:
    """The values of platform_vars(*name*); RuntimeError naming the unset ones."""
    values = [os.environ.get(var, "").strip() for var in platform_vars(name)]
    missing = [var for var, value in zip(platform_vars(name), values) if not value]
    if missing:
        raise RuntimeError(f"{source} is not configured; set {' and '.join(missing)} in .env.")
    return values


def keyed_get(source: str, url: str, token: str, params: dict | None = None) -> dict:
    """JSON object of a Bearer GET for model metadata; RuntimeError without the token on any failure."""
    try:
        response = requests.get(
            url, headers={"Authorization": f"Bearer {token}"}, timeout=_MODEL_LIST_TIMEOUT, params=params,
        )
        if not response.ok:
            raise RuntimeError(f"{source} model list request failed (HTTP {response.status_code}).")
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        # The type only: an invalid-header error quotes the token.
        raise RuntimeError(f"{source} model list request failed ({type(exc).__name__}).") from None
    return payload if isinstance(payload, dict) else {}


def list_cloudflare_models(search: str = "") -> list[dict]:
    """The Cloudflare account's text-generation models (listing rows), fetched live; case-insensitive id/name *search*."""
    token, account_id = _platform_settings("cloudflare", "Cloudflare AI Gateway")
    models: list = []
    previous, page = None, 1
    while True:
        payload = keyed_get(
            "Cloudflare", f"{CLOUDFLARE_API_BASE}/{account_id}/ai/models", token,
            {"modality": "text-generation", "per_page": _CLOUDFLARE_PAGE_SIZE, "page": page},
        )
        result = payload.get("result")
        if not isinstance(result, list):
            raise RuntimeError("Cloudflare returned an invalid model list.")
        if result == previous:  # the server ignores `page`
            break
        models += result
        info = payload.get("result_info")
        total = info.get("total_count") if isinstance(info, dict) else None
        if len(result) < _CLOUDFLARE_PAGE_SIZE or (type(total) is int and 0 < total <= len(models)):
            break
        previous, page = result, page + 1
    rows = _unpriced_model_rows(
        [m for m in models if isinstance(m, dict) and m.get("catalog_only") is not True],
        "model_id", "name", "context_length", "Cloudflare",
    )
    return _matching_rows(rows, search)


def _list_openai_models(name: str, source: str, base: str, search: str = "") -> list[dict]:
    """Listing rows of an OpenAI-style `GET /models`, fetched live; case-insensitive id *search*.

    Inactive models are left out, and so are those below _MIN_CONTEXT, because the API has no modality
    field; an unknown state or context stays.
    """
    (key,) = _platform_settings(name, source)
    models = keyed_get(source, f"{base}/models", key).get("data")
    if not isinstance(models, list):
        raise RuntimeError(f"{source} returned an invalid model list.")
    rows = _unpriced_model_rows(  # no display name in the API: the id stands in
        [m for m in models if isinstance(m, dict) and m.get("active") is not False],
        "id", "id", "context_window", source,
    )
    return _matching_rows([r for r in rows if r["context"] is None or r["context"] >= _MIN_CONTEXT], search)


# Platform APIs whose model list needs their .env settings: display name and lister.
_KEYED_CATALOGS: dict[str, tuple[str, Callable[[str], list[dict]]]] = {
    "cloudflare": ("Cloudflare", list_cloudflare_models),
    "groq": ("Groq", functools.partial(_list_openai_models, "groq", "Groq", GROQ_API_BASE)),
    # Z.ai's documentation does not mention this endpoint; its OpenAI shape is assumed.
    "zai": ("Z.ai", functools.partial(_list_openai_models, "zai", "Z.ai", ZAI_API_BASE)),
    "openai": ("OpenAI", functools.partial(_list_openai_models, "openai", "OpenAI", OPENAI_API_BASE)),
}


def _matching_rows(rows: list[dict], search: str) -> list[dict]:
    """Listing rows whose id or name contains *search*, case-insensitively."""
    query = search.casefold()
    return [row for row in rows if not query or query in f"{row['id']} {row['name']}".casefold()]


# ---------------------------------------------------------
# Redis State Manager
# ---------------------------------------------------------

class TokenStore:
    """
    Redis-backed OAuth token storage with the same graceful in-memory
    degrade as ConversationStore (conversation_store.py). This MUST never
    raise/exit on a Redis outage: tool_quota_check() (graph/tools.py)
    constructs one on every layer failure for every issue, whether or not
    OAuth is even configured, so a transient Redis blip killing this class
    would kill the whole orchestrator loop, not just one issue's pipeline
    run. The standalone CLI (main(), below) checks `.available` itself and
    exits there instead — a one-shot `nesti` invocation genuinely can't do
    anything useful without Redis, but the library class must stay inert.
    """

    def __init__(self) -> None:
        redis_url = os.environ.get("REDIS_URL", _DEFAULT_REDIS_URL)
        self._memory: Dict[str, str] = {}
        try:
            self._redis = redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=3)
            self._redis.ping()
            self._available = True
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning(
                "Redis unavailable (%s) - OAuth tokens will not persist across "
                "process restarts (degraded mode).", exc,
            )
            self._redis = None
            self._available = False

    @property
    def available(self) -> bool:
        return self._available

    def save_token(self, provider_name: str, token_data: Dict[str, Any]) -> None:
        key = f"{_OAUTH_PREFIX}{provider_name}"
        payload = json.dumps(token_data)
        if self._available:
            self._redis.set(key, payload)
        else:
            self._memory[key] = payload

    def get_token(self, provider_name: str) -> Optional[Dict[str, Any]]:
        key = f"{_OAUTH_PREFIX}{provider_name}"
        raw = self._redis.get(key) if self._available else self._memory.get(key)
        return json.loads(raw) if raw else None

    def get_all_tokens(self) -> Dict[str, Dict[str, Any]]:
        return {
            name: token
            for name in PROVIDERS
            if (token := self.get_token(name)) is not None
        }

    def delete_token(self, provider_name: str) -> bool:
        """Removes a stored token. Returns True if one existed and was removed."""
        key = f"{_OAUTH_PREFIX}{provider_name}"
        if self._available:
            return bool(self._redis.delete(key))
        return self._memory.pop(key, None) is not None

    def get_model(self, provider_name: str) -> str | None:
        """Read a model override independently of OAuth credentials."""
        key = f"{_MODEL_PREFIX}{provider_name}"
        return self._redis.get(key) if self._available else self._memory.get(key)

    def save_model(self, provider_name: str, model_id: str) -> None:
        """Store the common planner/coder model without changing API enable flags."""
        key = f"{_MODEL_PREFIX}{provider_name}"
        if self._available:
            self._redis.set(key, model_id)
        else:
            self._memory[key] = model_id

    def delete_model(self, provider_name: str) -> None:
        """Remove the CLI override, restoring the environment model setting."""
        key = f"{_MODEL_PREFIX}{provider_name}"
        if self._available:
            self._redis.delete(key)
        else:
            self._memory.pop(key, None)

    def get_priority(self) -> str | None:
        """Read the provider priority saved by `nesti /provider priority`."""
        return self._redis.get(_PRIORITY_KEY) if self._available else self._memory.get(_PRIORITY_KEY)

    def save_priority(self, value: str) -> None:
        """Store the provider priority (comma list)."""
        if self._available:
            self._redis.set(_PRIORITY_KEY, value)
        else:
            self._memory[_PRIORITY_KEY] = value

    def delete_priority(self) -> None:
        """Remove the saved priority, restoring NESTI_PROVIDER_PRIORITY."""
        if self._available:
            self._redis.delete(_PRIORITY_KEY)
        else:
            self._memory.pop(_PRIORITY_KEY, None)

    def get_inactive(self) -> set[str]:
        """Providers switched off with `nesti /provider deactivate`."""
        raw = self._redis.get(_INACTIVE_KEY) if self._available else self._memory.get(_INACTIVE_KEY)
        return {name for name in (raw or "").split(",") if name}

    def save_inactive(self, names: set[str]) -> None:
        """Store the inactive providers; an empty set deletes the key."""
        if not names:
            if self._available:
                self._redis.delete(_INACTIVE_KEY)
            else:
                self._memory.pop(_INACTIVE_KEY, None)
            return
        value = ",".join(sorted(names))
        if self._available:
            self._redis.set(_INACTIVE_KEY, value)
        else:
            self._memory[_INACTIVE_KEY] = value


def model_setting(store: TokenStore, provider_name: str) -> tuple[str, str]:
    """``(model, source)``: the `nesti /provider model` selection, else the first non-empty
    MODEL_ENV_VARS setting, else _MODEL_DEFAULTS ("" = none). Never guesses during a Redis outage."""
    if provider_name not in MODEL_ENV_VARS:
        raise ValueError(
            f"Model selection is not supported for '{provider_name}'. Supported: {', '.join(MODEL_ENV_VARS)}"
        )
    if not store.available:
        raise RuntimeError("Cannot read model selection: Redis is unavailable.")
    try:
        selected = store.get_model(provider_name)
    except redis.RedisError as exc:
        raise RuntimeError(f"Cannot read model selection: {exc}") from exc
    if selected:
        return selected, f"'nesti /provider model {provider_name}'"
    for var in MODEL_ENV_VARS[provider_name]:
        value = os.environ.get(var, "").strip()
        if value:
            return value, var
    return _MODEL_DEFAULTS.get(provider_name, ""), "default"


def configured_model(store: TokenStore, provider_name: str) -> str:
    """The effective model of *provider_name* (see model_setting)."""
    return model_setting(store, provider_name)[0]


def platform_vars(name: str) -> tuple[str, ...]:
    """Settings the Platform API cannot work without, besides its enable flag."""
    key = f"{name.upper()}_API_KEY"
    return (key, "CLOUDFLARE_ACCOUNT_ID") if name == "cloudflare" else (key,)


def _platform_configured(name: str) -> bool:
    return all(os.environ.get(var, "").strip() for var in platform_vars(name))


def platform_enabled(name: str) -> bool:
    """The Platform API's <NAME>_API_ENABLED flag (no key check)."""
    return os.environ.get(f"{name.upper()}_API_ENABLED", _API_ENABLED_DEFAULTS[name]).strip().lower() == "true"


def provider_priority(saved: str | None) -> list[str]:
    """Saved (else NESTI_PROVIDER_PRIORITY) order first, then every other PRIORITY_PROVIDERS name."""
    raw = saved or os.environ.get("NESTI_PROVIDER_PRIORITY", "")
    order: list[str] = []
    for item in raw.split(","):
        name = item.strip().lower()
        if not name or name in order:
            continue
        if name not in PRIORITY_PROVIDERS:
            logger.warning("Unknown provider '%s' in the provider priority – ignored.", name)
            continue
        order.append(name)
    return order + [name for name in PRIORITY_PROVIDERS if name not in order]


def fetch_usage(store: TokenStore, name: str, token_data: Dict[str, Any]) -> Dict[str, Any]:
    """Usage/quota for one stored session — the single entry point for usage reads.

    When the provider's usage call authenticates with the OAuth access token
    (``usage_needs_fresh_credentials``), the credential is renewed through
    fresh_credentials() and written back *before* the request, exactly like
    llm_client's consumer tier. Claude rotates the refresh token on every
    renewal and revokes the access token it replaces, so a renewal that is
    not persisted logs the whole pipeline out of the subscription.
    """
    provider = PROVIDERS[name]
    if provider.usage_needs_fresh_credentials:
        token_data = _fresh_session(store, name, token_data)
    return provider.get_usage(token_data)


def _fresh_session(store: TokenStore, name: str, token_data: Dict[str, Any]) -> Dict[str, Any]:
    """*token_data* renewed by its provider, saved first when it changed."""
    fresh = PROVIDERS[name].fresh_credentials(token_data)
    if fresh != token_data:
        store.save_token(name, fresh)
    return fresh


def list_consumer_models(store: TokenStore, name: str, search: str = "") -> list[dict]:
    """Models the stored *name* session can use (listing rows), fetched live; case-insensitive id/name *search*."""
    token_data = store.get_token(name)
    if not token_data:
        raise RuntimeError(f"{name} is not signed in; run 'nesti /provider login {name}'.")
    return _matching_rows(PROVIDERS[name].list_models(_fresh_session(store, name, token_data)), search)


# ---------------------------------------------------------
# CLI Dispatcher
# ---------------------------------------------------------

def print_help() -> None:
    """Print the container-native provider commands."""
    print("Nesti Provider CLI")
    print("Commands:")
    print("  /provider [--json]                     List provider status (host menu opens a chooser)")
    print("  /provider login <name>                 Log in to a consumer provider")
    print("  /provider logout <name>                Log out of a consumer provider")
    print("  /provider models <name> [search]       List models: OpenRouter catalog with USD prices per 1M tokens,")
    print("                                         Cloudflare's, Groq's, Z.ai's or OpenAI's models (no prices),")
    print("                                         or what a signed-in claude/chatgpt/antigravity session can use")
    print("  /provider <name> models [search]       Alias for models-first; both accept --json")
    print("  /provider model <name> [--json]        Show the effective planner/coder model")
    print("  /provider model <name> <model-id>      Persist a model selection (openrouter, cloudflare, groq, zai,")
    print("                                         openai, claude, chatgpt, antigravity)")
    print("  /provider model <name> --reset         Restore the environment model setting")
    print("  /provider priority [--json]            Show the order of authenticated consumers and enabled Platform APIs")
    print("  /provider priority <a,b,...>           Put these providers first, in this order (next issue)")
    print("  /provider priority --reset             Restore the NESTI_PROVIDER_PRIORITY order")
    print("  /provider activate|deactivate <name>   Use or skip a provider without logging out or changing *_API_ENABLED")
    print("  /usage                                 Show consumer quota and OpenRouter API-key USD usage")
    print("  /boost                                 Run Laravel Boost convention discovery and rebuild <NESTI_PROJECT_PATH>/.omp")
    print("  /arch [--json]                         Show the project architecture (host launcher opens the page) or print layout.json")
    print("  /stats                                 Render LLM request and tool-run statistics (host launcher opens the page)")
    print("  /plugin ...                            Host only: run 'nesti /plugin' through the host launcher (scripts/nesti)")


def _model_price(value: str | None) -> str:
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return "unknown"
    if not price.is_finite() or price < 0:
        return "variable"
    rendered = format(price * 1_000_000, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _display_text(value: object) -> str:
    """Keep external metadata printable, without terminal control sequences."""
    return "".join(c for c in value if c.isprintable()) if isinstance(value, str) else ""


def _model_metadata(model: dict) -> dict:
    pricing = model.get("pricing")
    pricing = pricing if isinstance(pricing, dict) else {}
    context = model.get("context_length")
    free = True
    for key in ("prompt", "completion", "request"):
        if key == "request" and key not in pricing:
            continue
        try:
            price = Decimal(str(pricing.get(key)))
            free = free and price.is_finite() and price == 0
        except InvalidOperation:
            free = False
    return {
        "id": _display_text(model["id"]), "name": _display_text(model.get("name")),
        "context": context if type(context) is int and context > 0 else None,
        "input_price": _model_price(pricing.get("prompt")),
        "output_price": _model_price(pricing.get("completion")),
        "free": free,
    }


def _model_rows(store: TokenStore | None, provider_name: str, search: str = "") -> list[dict]:
    """Listing rows: a consumer's live session list (needs *store*), a keyed catalog, else the OpenRouter catalog."""
    if provider_name in PROVIDERS and store is not None:
        return list_consumer_models(store, provider_name, search)
    if provider_name in _KEYED_CATALOGS:
        return _KEYED_CATALOGS[provider_name][1](search)
    return [_model_metadata(model) for model in list_provider_models(provider_name, search)]


def _cmd_provider_models(
    provider_name: str, search: str = "", json_output: bool = False, store: TokenStore | None = None
) -> None:
    models = _model_rows(store, provider_name, search)
    if json_output:
        print(json.dumps(models))
        return
    if not models:
        print("No matching text models.")
        return
    width = max(len(model["id"]) for model in models)
    if provider_name in PROVIDERS or provider_name in _KEYED_CATALOGS:
        print(f"{'Model ID':<{width}}  {'Context':>10}  Name")
        for model in models:
            context = f"{model['context']:,}" if model["context"] is not None else "unknown"
            print(f"{model['id']:<{width}}  {context:>10}  {model['name']}".rstrip())
        print(f"Billed to the {_KEYED_CATALOGS[provider_name][0]} account; prices unknown."
              if provider_name in _KEYED_CATALOGS
              else f"Billed to the {provider_name} subscription quota; no per-token USD price.")
        return
    print(f"{'Model ID':<{width}}  {'Context':>10}  {'Input $/1M':>12}  {'Output $/1M':>12}")
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    for model in models:
        badge = ("\033[1;32m[FREE]\033[0m" if color else "[FREE]") if model["free"] else ""
        context = f"{model['context']:,}" if model["context"] is not None else "unknown"
        print(f"{model['id']:<{width}}  {context:>10}  {model['input_price']:>12}  "
              f"{model['output_price']:>12}  {badge}")
    print("Catalog prices are indicative; routed provider pricing and availability may differ.")


def _provider_metadata(store: TokenStore) -> list[dict]:
    return [
        {"name": name, "kind": "consumer", "authenticated": bool(store.get_token(name))}
        for name in PROVIDERS
    ] + [
        {"name": name, "kind": "platform", "authenticated": _platform_configured(name)}
        for name in MODEL_ENV_VARS if name in PLATFORM_PROVIDERS
    ]


def _quota_number(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return "unknown"
    try:
        number = Decimal(str(value))
        return format(number, "f") if number.is_finite() and number >= 0 else "unknown"
    except InvalidOperation:
        return "unknown"


def _openrouter_usage() -> str:
    """Read only the configured key's documented budget, never account balance."""
    try:
        response = requests.get(
            f"{OPENROUTER_API_BASE}/key",
            headers={"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"].strip()},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise ValueError("Invalid key metadata")
    except (requests.RequestException, ValueError) as exc:
        status = exc.response.status_code if isinstance(exc, requests.HTTPError) and exc.response is not None else None
        cause = f"HTTP {status}" if status is not None else type(exc).__name__
        return f"[OpenRouter]: Usage unavailable ({cause}); check container connectivity and OPENROUTER_API_KEY."
    cap = "no key cap" if "limit" in data and data["limit"] is None else _quota_number(data.get("limit"))
    lines = [
        "[OpenRouter]: API-key usage (USD)",
        f"  All-time: {_quota_number(data.get('usage'))}",
        f"  Daily: {_quota_number(data.get('usage_daily'))}  Weekly: {_quota_number(data.get('usage_weekly'))}  "
        f"Monthly: {_quota_number(data.get('usage_monthly'))}",
        f"  Remaining: {_quota_number(data.get('limit_remaining'))}  Key cap: {cap}",
        f"  Reset: {_display_text(data.get('limit_reset')) or 'unknown'}",
    ]
    daily = data.get("free_model_daily_requests")
    if isinstance(daily, dict):
        counts = {k: str(daily[k]) if type(daily.get(k)) is int and daily[k] >= 0 else "unknown"
                  for k in ("used", "limit", "remaining")}
        lines.append(f"  Free model daily requests: {counts['used']} used / {counts['limit']} limit; "
                     f"{counts['remaining']} remaining")
    budget = data.get("effective_budget")
    if isinstance(budget, dict):
        lines.extend([
            f"  Effective budget: {_display_text(budget.get('scope')) or 'unknown'} (USD)",
            f"    Spent: {_quota_number(budget.get('spend_usd'))}  "
            f"Remaining: {_quota_number(budget.get('remaining_usd'))}  "
            f"Cap: {_quota_number(budget.get('limit_usd'))}",
            f"    Reset interval: {_display_text(budget.get('reset_interval')) or 'unknown'}; "
            f"resets at: {_display_text(budget.get('resets_at')) or 'unknown'}",
        ])
    return "\n".join(lines)


def _cmd_provider_model(store: TokenStore, provider_name: str, model_id: str | None) -> None:
    """Show (`--json`: one credential-free row for the host menu), select (validated) or reset a model."""
    current = configured_model(store, provider_name)
    if model_id == "--json":
        print(json.dumps([{"name": provider_name, "model": current or None}]))
        return
    if model_id == "--reset":
        store.delete_model(provider_name)
        if store.get_model(provider_name) is not None:
            raise RuntimeError("Model reset could not be verified.")
    elif model_id is not None:
        if not any(model["id"] == model_id for model in _model_rows(store, provider_name)):
            raise ValueError(
                f"Unknown or non-text model '{model_id}'. "
                f"Use 'nesti /provider models {provider_name}' for selectable IDs."
            )
        store.save_model(provider_name, model_id)
        if store.get_model(provider_name) != model_id:
            raise RuntimeError("Model selection could not be verified.")
    else:
        print(f"{provider_name}: {_model_label(provider_name, current)} (planner and coder)")
        return
    effective = configured_model(store, provider_name)
    print(f"{provider_name}: {_model_label(provider_name, effective)} (planner and coder)")
    print("Effective on the next provider call; API enable flags are unchanged.")


def _model_label(provider_name: str, model: str) -> str:
    if model:
        return model
    return "agy's current model" if provider_name == "antigravity" else "not selected"


def _login_antigravity(store: "TokenStore", provider: AntigravityProvider) -> None:
    """Notice + y/N, install agy when missing, then agy's own Google sign-in on this terminal."""
    print(f"\n[NOTICE] {provider.NOTICE}")
    try:
        answer = input(provider.QUESTION).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\nLogin cancelled.")
        sys.exit(0)
    if answer not in ("y", "yes"):
        print("Login cancelled.")
        sys.exit(0)
    # flush: agy writes straight to the inherited terminal.
    try:
        binary = agy_binary()
        if binary is None:
            print("Installing Antigravity CLI…", flush=True)
            binary = provider.install()
        print("Starting sign-in: Antigravity CLI (Gemini, Claude, GPT-OSS)", flush=True)
        token_data = provider.login(binary)
    except KeyboardInterrupt:
        print("\nLogin cancelled.")
        sys.exit(0)
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Login failed: {exc}")
        sys.exit(1)
    store.save_token(provider.name, token_data)
    print(f"Successfully authenticated with {provider.name}!")


def _cmd_provider_login(store: "TokenStore", provider_name: str) -> None:
    provider = PROVIDERS.get(provider_name)
    if provider is None:
        print(f"Error: Unknown provider '{provider_name}'")
        sys.exit(1)
    if isinstance(provider, AntigravityProvider):
        _login_antigravity(store, provider)
        return
    paste = cast(PasteLoginProvider, provider)  # every other consumer signs in by pasting a code

    if provider_name in RISK_NOTICES:
        print(f"\n[NOTICE] {RISK_NOTICES[provider_name]}")

    try:
        auth_url = paste.get_auth_url()
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Login failed: {exc}")
        sys.exit(1)

    print(f"\nInitiating login for {provider_name}...")
    print("Please open the following URL in your browser:\n")
    print(f"  {auth_url}\n")

    try:
        code = input("Paste the authorization code (or PAT / redirected URL) here: ").strip()
    except KeyboardInterrupt:
        print("\nLogin cancelled.")
        sys.exit(0)
    if not code:
        print("No code provided. Login aborted.")
        sys.exit(1)

    try:
        token_data = paste.exchange_token(code)
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Login failed: {exc}")
        sys.exit(1)

    store.save_token(provider_name, token_data)
    print(f"Successfully authenticated with {provider_name}!")


def _cmd_provider_logout(store: "TokenStore", provider_name: str) -> None:
    provider = PROVIDERS.get(provider_name)
    if provider is None:
        print(f"Error: Unknown provider '{provider_name}'")
        sys.exit(1)

    if isinstance(provider, AntigravityProvider) and (binary := agy_binary()):
        try:
            provider.logout(binary)
        except Exception as exc:  # pylint: disable=broad-except
            print(f"Warning: agy sign-out failed ({exc}); the stored session is removed anyway.")
    if store.delete_token(provider_name):
        print(f"Logged out of {provider_name}.")
    else:
        print(f"{provider_name} was not authenticated.")


_USAGE_BAR_WIDTH = 24
_ANSI_RESET = "\033[0m"
_ANSI_GREEN = "\033[38;5;48m"
_ANSI_YELLOW = "\033[38;5;220m"
_ANSI_RED = "\033[38;5;196m"
_ANSI_GRAY = "\033[38;5;245m"
_ANSI_TRACK = "\033[38;5;237m"


def _format_countdown(resets_at: str | None) -> str:
    """Time left until *resets_at* as '2d4h' / '2h9m' / '9m'; '' when unknown."""
    if not resets_at:
        return ""
    seconds = int(datetime.fromisoformat(resets_at).timestamp() - time.time())
    if seconds <= 0:
        return "now"
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes = seconds // 60
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    return f"{minutes}m"


def _format_usage_windows(windows: list[dict[str, Any]], color: bool) -> str:
    """Label line, then a bar of the used share, the remaining percent and the reset countdown."""
    lines = []
    for window in windows:
        used = min(max(window["used_percent"], 0.0), 100.0)
        remaining = round(100 - used)
        filled = round(used / 100 * _USAGE_BAR_WIDTH)
        countdown = _format_countdown(window["resets_at"])
        if color:
            tone = _ANSI_GREEN if remaining >= 30 else _ANSI_YELLOW if remaining >= 10 else _ANSI_RED
            bar = f"{tone}{'█' * filled}{_ANSI_TRACK}{'█' * (_USAGE_BAR_WIDTH - filled)}{_ANSI_RESET}"
            stats = f"{tone}{remaining:>3}%{_ANSI_RESET}  {_ANSI_GRAY}{countdown}{_ANSI_RESET}"
        else:
            bar = "█" * filled + "░" * (_USAGE_BAR_WIDTH - filled)
            stats = f"{remaining:>3}%  {countdown}".rstrip()
        lines += [window["label"], f"{bar} {stats}"]
    return "\n".join(lines)


def _format_usage_line(name: str, usage: Dict[str, Any]) -> str:
    remaining, limit, used = usage.get("remaining"), usage.get("limit"), usage.get("used")
    if remaining is not None and limit is not None:
        line = f"[{name}]: {remaining} / {limit} remaining"
    elif used is not None:
        line = f"[{name}]: {used} used this period (no hard remaining-quota API)"
    else:
        line = f"[{name}]: usage unknown"
    if usage.get("note"):
        line += f"\n    note: {usage['note']}"
    return line


def _provider_rows(store: TokenStore) -> list[dict]:
    """Usable providers in priority order with kind and activation; no secrets."""
    inactive = store.get_inactive()
    rows = []
    for name in provider_priority(store.get_priority()):
        platform = name in PLATFORM_PROVIDERS
        if platform:
            usable = platform_enabled(name) and _platform_configured(name)
        else:
            usable = store.get_token(name) is not None
        if usable:
            rows.append({"name": name, "kind": "platform" if platform else "consumer", "active": name not in inactive})
    return rows


def _print_priority(store: TokenStore) -> None:
    rows = _provider_rows(store)
    if not rows:
        print("No authenticated consumer subscription or enabled Platform API. Log in with "
              "'nesti /provider login <name>' or set <NAME>_API_ENABLED=true and its key in .env.")
        return
    print("Provider priority (tried first to last):")
    for i, row in enumerate(rows, 1):
        kind = "api" if row["kind"] == "platform" else "consumer"
        print(f"  {i}. {row['name']} ({kind})" + ("" if row["active"] else "  [inactive]"))


def _check_provider(name: str) -> None:
    if name not in PRIORITY_PROVIDERS:
        raise ValueError(f"Unknown provider '{name}'. Known: {', '.join(PRIORITY_PROVIDERS)}")


def _cmd_provider_priority(store: TokenStore, value: str | None, json_output: bool) -> None:
    """Show, set (listed names first) or reset the provider priority."""
    if value is None:
        if json_output:
            print(json.dumps(_provider_rows(store)))
        else:
            _print_priority(store)
        return
    if value == "--reset":
        store.delete_priority()
        if store.get_priority() is not None:
            raise RuntimeError("Priority reset could not be verified.")
        print("Priority restored from NESTI_PROVIDER_PRIORITY; effective from the next issue.")
        _print_priority(store)
        return
    names = [item.strip().lower() for item in value.split(",") if item.strip()]
    if not names:
        raise ValueError("Give providers as a comma list, e.g. claude,openrouter.")
    seen: set[str] = set()
    for name in names:
        _check_provider(name)
        if name in seen:
            raise ValueError(f"'{name}' listed twice.")
        seen.add(name)
    merged = ",".join(names + [n for n in provider_priority(store.get_priority()) if n not in seen])
    store.save_priority(merged)
    if store.get_priority() != merged:
        raise RuntimeError("Priority could not be verified.")
    print("Saved; effective from the next issue.")
    _print_priority(store)


def _cmd_provider_active(store: TokenStore, name: str, active: bool) -> None:
    """Switch a provider on or off without touching login or API flags."""
    _check_provider(name)
    inactive = store.get_inactive()
    if active:
        inactive.discard(name)
    else:
        inactive.add(name)
    store.save_inactive(inactive)
    if store.get_inactive() != inactive:
        raise RuntimeError("Activation could not be verified.")
    print(f"{name}: {'active' if active else 'inactive'} "
          "(effective on the next provider call; login and API flags unchanged)")


def main() -> None:
    """Dispatch CLI commands; only /boost (and /arch resolving a new layout) call an LLM."""
    if len(sys.argv) < 2:
        print_help()
        sys.exit(0)

    cmd = sys.argv[1]
    args = sys.argv[2:]

    if cmd == "/provider" and len(args) >= 2 and args[1] == "models":
        args = ["models", args[0], *args[2:]]
    # The public OpenRouter catalog needs neither Redis nor a configured API key, the _KEYED_CATALOGS lists only
    # their .env settings; a subscription's list needs its session.
    if cmd == "/provider" and args and args[0] == "models":
        json_output = "--json" in args
        if json_output:
            args = [arg for arg in args if arg != "--json"]
        if len(args) not in (2, 3):
            print_help()
            sys.exit(1)
        store = None
        if args[1] in PROVIDERS:
            store = TokenStore()
            if not store.available:
                print("Error: cannot reach Redis — provider state cannot be read or saved.", file=sys.stderr)
                sys.exit(1)
        try:
            _cmd_provider_models(args[1], args[2] if len(args) == 3 else "", json_output, store)
        except (RuntimeError, redis.RedisError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"Error fetching models ({type(exc).__name__}); check provider name and container connectivity.",
                  file=sys.stderr)
            sys.exit(1)
        return

    if cmd == "/boost":
        from project_boost import cli_boost
        sys.exit(cli_boost(args))
    if cmd == "/arch":
        from architecture_view import cli_arch
        sys.exit(cli_arch(args))
    if cmd == "/stats":
        from stats.view import cli_stats
        sys.exit(cli_stats(args))
    if cmd == "/plugin":
        # Plugins are cloned with host Git credentials and run through host Docker: never inside this container.
        print("'/plugin' runs on the host, not in the container: use the host launcher, e.g. 'nesti /plugin list' "
              "(scripts/nesti). It needs Python 3.6+, Git and Docker on the host; neither Redis nor the orchestrator.")
        sys.exit(1)
    plugin = cmd[1:] if cmd.startswith("/") and cmd not in ("/provider", "/usage") else ""
    if nesti_plugins.NAME_RE.match(plugin) \
            and os.path.isdir(os.path.join(nesti_plugins.CONTAINER_PACKAGES_DIR, plugin)):
        # Plugin settings live in the host config dir, which is never mounted here.
        print(f"nesti {cmd} runs on the host: run 'nesti {cmd} …' from the Nesti checkout (scripts/nesti), "
              "not inside the container.")
        sys.exit(1)

    store = TokenStore()
    has_openrouter_key = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    if not store.available:
        print("Error: cannot reach Redis — provider state cannot be read or saved.")
        if cmd != "/usage" or not has_openrouter_key:
            sys.exit(1)
        print("Consumer usage unavailable: Redis is unreachable.")

    if cmd == "/provider":
        if not args or args == ["--json"]:
            providers = _provider_metadata(store)
            if args:
                print(json.dumps(providers))
                return
            print("Available providers:")
            for provider in providers:
                name = provider["name"]
                status = " (Authenticated)" if provider["authenticated"] else ""
                if name in RISK_NOTICES:
                    status += " [accepted-risk provider — 'login' prints why]"
                print(f"  - {name}{status}")
        elif args[0] == "priority" and (args[1:] in ([], ["--json"]) or len(args) == 2):
            try:
                if args[1:] in ([], ["--json"]):
                    _cmd_provider_priority(store, None, args[1:] == ["--json"])
                else:
                    _cmd_provider_priority(store, args[1], False)
            except (redis.RedisError, ValueError, RuntimeError) as exc:
                print(f"Error: {exc}")
                sys.exit(1)
        elif args[0] in ("activate", "deactivate") and len(args) == 2:
            try:
                _cmd_provider_active(store, args[1], args[0] == "activate")
            except (redis.RedisError, ValueError, RuntimeError) as exc:
                print(f"Error: {exc}")
                sys.exit(1)
        elif args[0] == "model" and len(args) in (2, 3):
            try:
                _cmd_provider_model(store, args[1], args[2] if len(args) == 3 else None)
            except (requests.RequestException, redis.RedisError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                print(f"Error selecting model: {exc}")
                sys.exit(1)
        elif len(args) >= 2 and args[0] == "login":
            _cmd_provider_login(store, args[1])
        elif len(args) >= 2 and args[0] == "logout":
            _cmd_provider_logout(store, args[1])
        else:
            print_help()
            sys.exit(1)

    elif cmd == "/usage":
        if has_openrouter_key:
            print(_openrouter_usage())
        tokens = store.get_all_tokens() if store.available else {}
        if not tokens and not has_openrouter_key:
            print("No authenticated providers. Use '/provider login [name]' first.")
            sys.exit(0)

        color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
        # Every account is read first; those with data print before unknowns and errors.
        known, unknown = [], []
        for name, token_data in tokens.items():
            try:
                usage = fetch_usage(store, name, token_data)
            except Exception as exc:  # pylint: disable=broad-except
                unknown.append(f"[{name}]: Error fetching usage: {exc}")
                continue
            if usage.get("windows"):
                known.append(_format_usage_windows(usage["windows"], color))
            elif (usage.get("remaining") is not None and usage.get("limit") is not None) \
                    or usage.get("used") is not None:
                known.append(_format_usage_line(name, usage))
            else:
                unknown.append(_format_usage_line(name, usage))
        for report in known + unknown:
            print(report)
    else:
        print(f"Unknown command: {cmd}")
        print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
