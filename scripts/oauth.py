"""
scripts/oauth.py - Nesti provider CLI ("nesti /provider", "nesti /usage").

OpenRouter model management:
    nesti /provider models openrouter [search] [--json]
    nesti /provider openrouter models [search] [--json]
    nesti /provider model openrouter [model-id|--reset]

The public catalog lists text-input/text-output model IDs, context sizes and
indicative USD prices per million tokens. It never makes an inference call.
Model selection is shared by planning and coding, persists without a TTL at
nesti:provider:model:openrouter, and overrides OPENROUTER_MODEL. A running
orchestrator reads it on each OpenRouter call; --reset restores the environment
setting. No implicit model is selected and no API enable flag is changed.
If Redis cannot be read, inference fails closed rather than billing a different
model. OAuth credentials remain consumer-only; /usage also reads OpenRouter's
API-key USD budget. Provider/model --json output is a credential-free host-menu
transport. Browsing never changes the selected model or enables billing.

Provider status as of 2026-09-20 (see RISK_NOTICES below for citations):

    gpt-plus     Live. OpenAI has made no equivalent ToS statement (and an
                 OpenAI engineer has publicly endorsed third-party harness
                 use of Codex/ChatGPT subscriptions). Implemented via the
                 same public OAuth client Codex CLI uses.
    antigravity  Live — Community OAuth bridges for Google's
                 Antigravity IDE carry an explicit maintainer warning of
                 account bans/shadow-bans for this exact pattern. Same
                 acceptance as claude.
    claude       Live — Anthropic's Consumer ToS restricts
                 OAuth-token use to Claude Code/claude.ai and enforces this
                 server-side for unofficial harnesses
                 (github.com/anthropics/claude-code/issues/8052). This was
                 explicitly accepted as a known risk for this project, not
                 discovered and ignored. Revisit if Anthropic tightens
                 enforcement further.
"""

import base64
import hashlib
import http.server
import json
import logging
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional, Protocol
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
PRIORITY_PROVIDERS = ("claude", "chatgpt", "antigravity", "openrouter", "deepseek", "anthropic")
PLATFORM_PROVIDERS = ("openrouter", "deepseek", "anthropic")
_API_ENABLED_DEFAULTS = {"openrouter": "false", "deepseek": "true", "anthropic": "false"}
MODEL_ENV_VARS = {"openrouter": "OPENROUTER_MODEL"}
OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"
# Cloud Code serves only callers that identify as Antigravity: without
# this User-Agent fetchAvailableModels answers 403 PERMISSION_DENIED and
# loadCodeAssist omits cloudaicompanionProject.
ANTIGRAVITY_USER_AGENT = "antigravity"
# Antigravity's endpoint; prod cloudcode-pa answers 429 for its consumer accounts.
ANTIGRAVITY_CLOUD_CODE_BASE = "https://daily-cloudcode-pa.googleapis.com"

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

    def get_auth_url(self) -> str:
        ...

    def exchange_token(self, code: str) -> Dict[str, Any]:
        ...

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


class AntigravityProvider:
    """
    Google Antigravity IDE via Google OAuth2 + the internal Cloud Code
    Assist API — see RISK_NOTICES['antigravity']. client_id/client_secret
    are Google's public installed-app identifiers for this application (not
    confidential — PKCE is the actual protection, same as any installed-app
    OAuth2 client), but they still must never be committed to git: GitHub's
    push protection blocks any commit containing a string shaped like a
    Google OAuth client secret regardless of how it is actually used, and
    repo rule #10 forbids hardcoded credentials in code either way. Set
    ANTIGRAVITY_CLIENT_ID / ANTIGRAVITY_CLIENT_SECRET in .env (see
    .env.example) — never inline them here.

    Unlike Claude, Antigravity's hosted callback page consumes the
    authorization code server-side and never displays it for a manual
    paste, so login here runs a short-lived local HTTP listener instead of
    prompting for a pasted code — see wait_for_callback(). This requires
    the container to publish _CALLBACK_PORT to the host (docker-compose.yml).
    """

    name = "antigravity"
    # get_usage() authenticates with the stored one-hour access token;
    # fetch_usage() renews it and resolves project_id first.
    usage_needs_fresh_credentials = True
    _CLIENT_ID = os.environ.get("ANTIGRAVITY_CLIENT_ID", "")
    _CLIENT_SECRET = os.environ.get("ANTIGRAVITY_CLIENT_SECRET", "")
    _AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
    _TOKEN_URL = "https://oauth2.googleapis.com/token"
    _USERINFO_URL = "https://www.googleapis.com/oauth2/v1/userinfo?alt=json"
    _DEFAULT_PROJECT_ID = "rising-fact-p41fc"
    # Quota families shown by /usage, in display order: (label, model-id
    # prefix, required substring). A model counts toward the first match.
    _USAGE_FAMILIES = (
        ("Gemini Pro", "gemini", "pro"),
        ("Gemini Flash", "gemini", "flash"),
        ("Claude", "claude", ""),
        ("GPT-OSS", "gpt-oss", ""),
    )
    _CALLBACK_PORT = 51121
    # Bind every interface inside the container: Docker's published-port NAT
    # arrives via the container's bridge interface, not its loopback, so a
    # bind restricted to 127.0.0.1 here would silently never see the
    # forwarded connection. The publish itself is host-side restricted to
    # 127.0.0.1 in docker-compose.yml, so this stays host-local overall.
    _CALLBACK_BIND_HOST = "0.0.0.0"
    _SCOPES = [
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "https://www.googleapis.com/auth/cclog",
        "https://www.googleapis.com/auth/experimentsandconfigs",
        "openid",
    ]

    def __init__(self) -> None:
        self._pending: Optional[Dict[str, str]] = None

    @staticmethod
    def _pkce_pair() -> tuple[str, str]:
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")
        return verifier, challenge

    def _redirect_uri(self) -> str:
        return f"http://localhost:{self._CALLBACK_PORT}/oauth-callback"

    def _require_credentials(self) -> None:
        if not self._CLIENT_ID or not self._CLIENT_SECRET:
            raise RuntimeError(
                "ANTIGRAVITY_CLIENT_ID / ANTIGRAVITY_CLIENT_SECRET are not set. "
                "They are the Antigravity IDE's public installed-app OAuth client, "
                "published in community bridges such as "
                "https://github.com/NoeFabris/opencode-antigravity-auth/blob/main/src/constants.ts "
                "(ANTIGRAVITY_CLIENT_ID / ANTIGRAVITY_CLIENT_SECRET); set them in .env."
            )

    def get_auth_url(self) -> str:
        self._require_credentials()
        verifier, challenge = self._pkce_pair()
        state = secrets.token_urlsafe(24)
        self._pending = {"verifier": verifier, "state": state}
        params = {
            "client_id": self._CLIENT_ID,
            "response_type": "code",
            "redirect_uri": self._redirect_uri(),
            "scope": " ".join(self._SCOPES),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
        }
        return f"{self._AUTH_ENDPOINT}?{urlencode(params)}"

    def wait_for_callback(self, timeout: int = 180) -> str:
        """
        Blocks on a short-lived local HTTP listener for Google's redirect
        and returns "code#state", mirroring the manual-paste providers'
        exchange_token() input shape. Required because Antigravity's hosted
        callback consumes the code server-side (see class docstring).
        """
        result: Dict[str, Optional[str]] = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 (stdlib method name)
                qs = parse_qs(urlparse(self.path).query)
                result["code"] = qs.get("code", [None])[0]
                result["state"] = qs.get("state", [None])[0]
                result["error"] = qs.get("error", [None])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html><body>Nesti: you may close this window.</body></html>")

            def log_message(self, *args):  # noqa: D401 - keep CLI output clean
                pass

        server = http.server.HTTPServer((self._CALLBACK_BIND_HOST, self._CALLBACK_PORT), Handler)
        server.timeout = timeout
        server.handle_request()  # blocks for exactly one request or until timeout
        server.server_close()
        if result.get("error"):
            raise RuntimeError(f"Google denied the request: {result['error']}")
        if not result.get("code"):
            raise RuntimeError(
                f"No callback received on port {self._CALLBACK_PORT} within {timeout}s "
                "— is that port published to the host in docker-compose.yml?"
            )
        return f"{result['code']}#{result.get('state', '')}"

    def exchange_token(self, code: str) -> Dict[str, Any]:
        if not self._pending:
            raise RuntimeError("get_auth_url() must be called first in this process.")
        raw = code.strip()
        auth_code, _, state = raw.partition("#")
        if not auth_code:
            raise RuntimeError("Empty authorization code.")
        if state and state != self._pending["state"]:
            raise RuntimeError("OAuth state mismatch — restart login.")

        resp = requests.post(
            self._TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            data={
                "client_id": self._CLIENT_ID,
                "client_secret": self._CLIENT_SECRET,
                "code": auth_code,
                "grant_type": "authorization_code",
                "redirect_uri": self._redirect_uri(),
                "code_verifier": self._pending["verifier"],
            },
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"Token exchange failed ({resp.status_code}): {resp.text[:300]}")
        token_data = resp.json()
        access_token = token_data["access_token"]
        refresh_token = token_data.get("refresh_token")
        if not refresh_token:
            raise RuntimeError(
                "Google did not return a refresh_token — revoke prior access at "
                "https://myaccount.google.com/permissions and log in again so the "
                "consent screen is shown fresh."
            )

        email = None
        info_resp = requests.get(
            self._USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}, timeout=10
        )
        if info_resp.ok:
            email = info_resp.json().get("email")

        project_id = self._load_project_id(access_token) or self._DEFAULT_PROJECT_ID

        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": int(time.time()) + int(token_data.get("expires_in", 3600)),
            "email": email,
            "project_id": project_id,
            "provider": self.name,
        }

    def _load_project_id(self, access_token: str) -> str:
        try:
            resp = requests.post(
                f"{ANTIGRAVITY_CLOUD_CODE_BASE}/v1internal:loadCodeAssist",
                headers=self._cloud_code_headers(access_token),
                json={"metadata": {"ideType": "ANTIGRAVITY"}},
                timeout=10,
            )
            if not resp.ok:
                return ""
            data = resp.json()
            proj = data.get("cloudaicompanionProject")
            if isinstance(proj, str):
                return proj
            if isinstance(proj, dict):
                return proj.get("id", "")
        except Exception:  # pylint: disable=broad-except
            pass
        return ""

    def _cloud_code_headers(self, access_token: str) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": ANTIGRAVITY_USER_AGENT,
        }

    def _refresh_tokens(self, refresh_token: str) -> Dict[str, Any]:
        self._require_credentials()
        resp = requests.post(
            self._TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self._CLIENT_ID,
                "client_secret": self._CLIENT_SECRET,
            },
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"Token refresh failed ({resp.status_code}): {resp.text[:200]}")
        return resp.json()

    def fresh_credentials(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        refresh_token = token_data.get("refresh_token")
        if not refresh_token:
            raise RuntimeError("Stored Antigravity token has no refresh_token — log in again.")
        expires_at = int(token_data.get("expires_at") or 0)
        updated = dict(token_data)
        if expires_at - int(time.time()) <= _TOKEN_REFRESH_SKEW:
            payload = self._refresh_tokens(refresh_token)
            updated["access_token"] = payload["access_token"]
            updated["expires_at"] = int(time.time()) + int(payload.get("expires_in", 3600))
        if not updated.get("project_id"):
            updated["project_id"] = (
                self._load_project_id(updated["access_token"]) or self._DEFAULT_PROJECT_ID
            )
        return updated

    def get_usage(self, token_data: Dict[str, Any]) -> Dict[str, Any]:
        project_id = token_data.get("project_id")
        resp = requests.post(
            f"{ANTIGRAVITY_CLOUD_CODE_BASE}/v1internal:fetchAvailableModels",
            headers=self._cloud_code_headers(token_data.get("access_token")),
            json={"project": project_id} if project_id else {},
            timeout=15,
        )
        if not resp.ok:
            raise RuntimeError(f"fetchAvailableModels failed ({resp.status_code}): {resp.text[:200]}")
        payload = resp.json()

        # Count only the models an agent can select (agentModelSorts): tab
        # completion, image and search models are not what Nesti's coder
        # spends. Sort entries that are disabled or unmetered (a free account
        # lists only disabled Claude ids) are ignored; an empty usable list
        # means every model counts.
        models = payload.get("models") or {}
        agent_ids = {
            model_id
            for sort in payload.get("agentModelSorts") or []
            for group in sort.get("groups") or []
            for model_id in group.get("modelIds") or []
            if isinstance(models.get(model_id), dict)
            and not models[model_id].get("disabled")
            and (models[model_id].get("quotaInfo") or {}).get("remainingFraction") is not None
        }
        tightest: Dict[str, Dict[str, Any]] = {}
        for model_id, info in models.items():
            quota = (info or {}).get("quotaInfo") or {}
            fraction = quota.get("remainingFraction")
            if fraction is None or (agent_ids and model_id not in agent_ids):
                continue
            lower = model_id.lower()
            family = next(
                (
                    label
                    for label, prefix, marker in self._USAGE_FAMILIES
                    if lower.startswith(prefix) and marker in lower
                ),
                None,
            )
            if family is None:
                continue
            used = (1 - float(fraction)) * 100
            if family not in tightest or used > tightest[family]["used_percent"]:
                tightest[family] = {
                    "label": f"Antigravity {family}",
                    "used_percent": used,
                    "resets_at": quota.get("resetTime"),
                }
        windows = [tightest[label] for label, _, _ in self._USAGE_FAMILIES if label in tightest]
        return _window_usage(windows, "fetchAvailableModels")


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
    """Fetch selectable text models from the provider's live public catalog."""
    if provider_name not in MODEL_ENV_VARS:
        raise ValueError(f"Model discovery is not supported for '{provider_name}'. Supported: openrouter")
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


def configured_model(store: TokenStore, provider_name: str) -> str:
    """Resolve CLI selection before environment; never guess during a Redis outage."""
    if provider_name not in MODEL_ENV_VARS:
        raise ValueError(f"Model selection is not supported for '{provider_name}'. Supported: openrouter")
    if not store.available:
        raise RuntimeError("Cannot read model selection: Redis is unavailable.")
    return store.get_model(provider_name) or os.environ.get(MODEL_ENV_VARS[provider_name], "").strip()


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
        fresh = provider.fresh_credentials(token_data)
        if fresh != token_data:
            store.save_token(name, fresh)
        token_data = fresh
    return provider.get_usage(token_data)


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
    print("  /provider models <name> [search]       List text models and USD prices per 1M tokens")
    print("  /provider <name> models [search]       Alias for models-first; both accept --json")
    print("  /provider model <name>                 Show the selected planner/coder model")
    print("  /provider model <name> <model-id>      Persist a model selection (currently: openrouter)")
    print("  /provider model <name> --reset        Restore the environment model setting")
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


def _cmd_provider_models(provider_name: str, search: str = "", json_output: bool = False) -> None:
    models = [_model_metadata(model) for model in list_provider_models(provider_name, search)]
    if json_output:
        print(json.dumps(models))
        return
    if not models:
        print("No matching text models.")
        return
    width = max(len(model["id"]) for model in models)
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
        {"name": name, "kind": "platform", "authenticated": bool(
            os.environ.get(f"{name.upper()}_API_KEY", "").strip())}
        for name in MODEL_ENV_VARS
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
    current = configured_model(store, provider_name)
    if model_id == "--reset":
        store.delete_model(provider_name)
        if store.get_model(provider_name) is not None:
            raise RuntimeError("Model reset could not be verified.")
    elif model_id is not None:
        if not any(model["id"] == model_id for model in list_provider_models(provider_name)):
            raise ValueError(
                f"Unknown or non-text model '{model_id}'. "
                f"Use 'nesti /provider models {provider_name}' for selectable IDs."
            )
        store.save_model(provider_name, model_id)
        if store.get_model(provider_name) != model_id:
            raise RuntimeError("Model selection could not be verified.")
    else:
        print(f"{provider_name}: {current or 'not selected'} (planner and coder)")
        return
    effective = configured_model(store, provider_name)
    print(f"{provider_name}: {effective or 'not selected'} (planner and coder)")
    print("Effective on the next provider call; API enable flags are unchanged.")


def _cmd_provider_login(store: "TokenStore", provider_name: str) -> None:
    provider = PROVIDERS.get(provider_name)
    if provider is None:
        print(f"Error: Unknown provider '{provider_name}'")
        sys.exit(1)

    if provider_name in RISK_NOTICES:
        print(f"\n[NOTICE] {RISK_NOTICES[provider_name]}")

    try:
        auth_url = provider.get_auth_url()
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Login failed: {exc}")
        sys.exit(1)

    print(f"\nInitiating login for {provider_name}...")
    print("Please open the following URL in your browser:\n")
    print(f"  {auth_url}\n")

    if hasattr(provider, "wait_for_callback"):
        print(
            "Waiting for the browser redirect on this container's local "
            "callback listener (make sure its port is published to the "
            "host — see docker-compose.yml)...\n"
        )
        try:
            code = provider.wait_for_callback()
        except Exception as exc:  # pylint: disable=broad-except
            print(f"Login failed: {exc}")
            sys.exit(1)
    else:
        try:
            code = input("Paste the authorization code (or PAT / redirected URL) here: ").strip()
        except KeyboardInterrupt:
            print("\nLogin cancelled.")
            sys.exit(0)
        if not code:
            print("No code provided. Login aborted.")
            sys.exit(1)

    try:
        token_data = provider.exchange_token(code)
    except Exception as exc:  # pylint: disable=broad-except
        print(f"Login failed: {exc}")
        sys.exit(1)

    store.save_token(provider_name, token_data)
    print(f"Successfully authenticated with {provider_name}!")


def _cmd_provider_logout(store: "TokenStore", provider_name: str) -> None:
    if provider_name not in PROVIDERS:
        print(f"Error: Unknown provider '{provider_name}'")
        sys.exit(1)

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
            usable = platform_enabled(name) and bool(os.environ.get(f"{name.upper()}_API_KEY", "").strip())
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
    # The public catalog needs neither Redis nor a configured API key.
    if cmd == "/provider" and args and args[0] == "models":
        json_output = "--json" in args
        if json_output:
            args = [arg for arg in args if arg != "--json"]
        if len(args) not in (2, 3):
            print_help()
            sys.exit(1)
        try:
            _cmd_provider_models(args[1], args[2] if len(args) == 3 else "", json_output)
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
        for name, token_data in tokens.items():
            try:
                usage = fetch_usage(store, name, token_data)
                print(
                    _format_usage_windows(usage["windows"], color)
                    if usage.get("windows")
                    else _format_usage_line(name, usage)
                )
            except Exception as exc:  # pylint: disable=broad-except
                print(f"[{name}]: Error fetching usage: {exc}")
    else:
        print(f"Unknown command: {cmd}")
        print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
