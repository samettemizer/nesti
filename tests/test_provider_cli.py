"""Offline provider metadata/menu transport and API-key quota regressions.

Run: .venv/bin/python -m unittest -v tests.test_provider_cli
No graph imports, real credentials, network requests or inference calls.
"""
import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts import oauth

REAL_TOKEN_STORE = oauth.TokenStore
FAKE_AGY = REPO / "tests" / "fixtures" / "fake_agy.py"
FAR_FUTURE = 4102444800  # 2100-01-01: no renewal


class DictRedis(dict):
    def set(self, key, value):
        self[key] = value

    def delete(self, key):
        return self.pop(key, None) is not None


def real_store():
    """A real TokenStore over an in-process dict 'Redis'."""
    store = REAL_TOKEN_STORE.__new__(REAL_TOKEN_STORE)
    store._available, store._memory, store._redis = True, {}, DictRedis()
    return store


class ProviderCLITest(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-secret", "OPENROUTER_API_ENABLED": "false",
                                           "CLOUDFLARE_API_KEY": "", "CLOUDFLARE_ACCOUNT_ID": "",
                                           "GROQ_API_ENABLED": "false", "GROQ_API_KEY": "",
                                           "ZAI_API_ENABLED": "false", "ZAI_API_KEY": "",
                                           "OPENAI_API_ENABLED": "false", "OPENAI_API_KEY": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = Mock(available=True)
        self.store.get_all_tokens.return_value = {}
        self.store.get_token.return_value = None
        self.store_patch = patch.object(oauth, "TokenStore", return_value=self.store)
        self.store_patch.start()
        self.addCleanup(self.store_patch.stop)
        self.http_patch = patch.object(oauth.requests, "get")
        self.http = self.http_patch.start()
        self.addCleanup(self.http_patch.stop)
        self.http.return_value.json.return_value = {"data": {}}
        self.model = {
            "id": "nvidia/free", "name": "Nemotron", "context_length": 1000000,
            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
            "pricing": {"prompt": "0", "completion": "0"},
        }

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(oauth.sys, "argv", ["nesti", *args]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                oauth.main()
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_priority_and_activation_persist_and_validate(self):
        store = real_store()
        store.save_token("claude", {"access_token": "a"})
        store.save_token("chatgpt", {"access_token": "b"})
        env = {"ANTHROPIC_API_ENABLED": "true", "ANTHROPIC_API_KEY": "k", "OPENROUTER_API_ENABLED": "true",
               "DEEPSEEK_API_KEY": "", "NESTI_PROVIDER_PRIORITY": "claude,chatgpt,openrouter,anthropic"}
        with patch.dict(os.environ, env), patch.object(oauth, "TokenStore", return_value=store):
            def rows():
                code, out, _ = self.cli("/provider", "priority", "--json")
                self.assertEqual(code, 0)
                return json.loads(out)

            self.assertEqual([(r["name"], r["kind"], r["active"]) for r in rows()], [
                ("claude", "consumer", True), ("chatgpt", "consumer", True),
                ("openrouter", "platform", True), ("anthropic", "platform", True)])
            self.assertEqual(self.cli("/provider", "priority", "anthropic,claude")[0], 0)
            self.assertEqual([r["name"] for r in rows()], ["anthropic", "claude", "chatgpt", "openrouter"])
            self.assertEqual(self.cli("/provider", "deactivate", "chatgpt")[0], 0)
            self.assertEqual({r["name"]: r["active"] for r in rows()}["chatgpt"], False)
            saved = store.get_priority()
            for bad in ("bogus", "claude,claude"):
                code, out, _ = self.cli("/provider", "priority", bad)
                self.assertEqual(code, 1)
                self.assertIn("Error:", out)
            self.assertEqual(store.get_priority(), saved)
            self.assertEqual(self.cli("/provider", "priority", "--reset")[0], 0)
            self.assertEqual([r["name"] for r in rows()], ["claude", "chatgpt", "openrouter", "anthropic"])

    def login(self, answer, binary=None, runs=(), which="/usr/bin/curl"):
        """`/provider login antigravity` answering *answer*; *runs* are the subprocess results in order."""
        calls = []
        results = iter(runs)

        def run(argv, **kwargs):
            calls.append((argv, kwargs))
            return next(results)

        found = iter(binary if isinstance(binary, list) else [binary])
        with tempfile.TemporaryDirectory() as tmp, \
                patch("builtins.input", side_effect=answer if isinstance(answer, BaseException) else [answer]), \
                patch.object(oauth, "AGY_SETTINGS_PATH", os.path.join(tmp, "settings.json")), \
                patch.object(oauth, "agy_binary", side_effect=lambda: next(found)), \
                patch.object(oauth.shutil, "which", return_value=which), \
                patch.object(oauth.subprocess, "run", side_effect=run):
            code, out, err = self.cli("/provider", "login", "antigravity")
            self.settings = json.loads(Path(tmp, "settings.json").read_text()) if Path(tmp, "settings.json").exists() \
                else None
        self.assertNotIn("Traceback", out + err)
        return code, out, calls

    def test_antigravity_login_declined_installs_and_stores_nothing(self):
        for answer in ("n", "", EOFError(), KeyboardInterrupt()):
            with self.subTest(answer=repr(answer)):
                code, out, calls = self.login(answer)
                self.assertEqual(code, 0)
                self.assertIn("[NOTICE] Google supports ACP-compatible editors", out)
                self.assertIn("Login cancelled.", out)
                self.assertEqual(calls, [])
        self.store.save_token.assert_not_called()

    def test_antigravity_login_installs_agy_then_signs_in_on_the_terminal(self):
        code, out, calls = self.login("y", binary=[None, "/vol/bin/agy"],
                                      runs=[Mock(returncode=0, stdout="", stderr=""), Mock(returncode=0)])
        self.assertEqual(code, 0)
        (install, _), (login, login_kwargs) = calls
        self.assertIn('--dir "$2"', install[2])
        self.assertEqual(install[-2:], [oauth.AGY_INSTALLER_URL, oauth.AGY_INSTALL_DIR])
        self.assertEqual(login, ["/vol/bin/agy", "acp", "--login"])
        self.assertFalse({"stdin", "stdout", "stderr", "capture_output", "input"} & set(login_kwargs))
        self.assertLess(out.index("Installing Antigravity CLI"),
                        out.index("Starting sign-in: Antigravity CLI (Gemini, Claude, GPT-OSS)\n"))
        self.assertIn("Successfully authenticated with antigravity!", out)
        name, marker = self.store.save_token.call_args.args
        self.assertEqual((name, marker["provider"], marker["auth"]), ("antigravity", "antigravity", "agy"))
        self.assertEqual(self.settings, {"toolPermission": "strict"})

    def test_antigravity_login_failures_store_nothing(self):
        code, out, calls = self.login("y", binary="/usr/bin/agy", runs=[Mock(returncode=1)])
        self.assertEqual((code, len(calls)), (1, 1))
        self.assertIn("Login failed", out)
        code, out, calls = self.login("yes", binary=[None, None],
                                      runs=[Mock(returncode=22, stdout="", stderr="curl: (22) 404")])
        self.assertEqual((code, len(calls)), (1, 1))
        self.assertIn("installer failed (exit 22): curl: (22) 404", out)
        self.assertNotIn("Starting sign-in", out)
        code, out, calls = self.login("y", binary=None, which=None)
        self.assertEqual((code, calls), (1, []))
        self.assertIn("curl is not installed", out)
        self.store.save_token.assert_not_called()

    def test_antigravity_logout_signs_agy_out_and_drops_the_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            log, agy = Path(tmp) / "agy.log", Path(tmp) / "agy"
            agy.write_text("#!/bin/sh\nexec %s %s \"$@\"\n" % (
                shlex.quote(sys.executable), shlex.quote(str(REPO / "tests" / "fixtures" / "fake_agy.py"))))
            agy.chmod(0o755)
            for mode, warned in (("ok", False), ("logout_fail", True)):
                with self.subTest(mode=mode), patch.object(oauth, "agy_binary", return_value=str(agy)), \
                        patch.dict(os.environ, {"FAKE_AGY_MODE": mode, "FAKE_AGY_LOG": str(log)}):
                    log.write_text("")
                    self.store.delete_token.reset_mock()
                    code, out, err = self.cli("/provider", "logout", "antigravity")
                    methods = [json.loads(line).get("method") for line in log.read_text().splitlines()[1:]]
                    self.assertEqual((code, methods), (0, ["initialize", "logout"]))
                    self.assertEqual("Warning: agy sign-out failed" in out, warned)
                    self.store.delete_token.assert_called_once_with("antigravity")
                    self.assertIn("Logged out of antigravity.", out)
                    self.assertNotIn("Traceback", out + err)

    def test_provider_labels_and_json(self):
        code, out, _ = self.cli("/provider")
        self.assertEqual(code, 0)
        self.assertIn("  - openrouter (Authenticated)\n", out)
        self.assertNotIn("platform API", out)
        self.assertNotIn("model:", out)
        self.assertNotIn("disabled", out)
        rows = json.loads(self.cli("/provider", "--json")[1])
        self.assertEqual(rows[-5:], [{"name": "openrouter", "kind": "platform", "authenticated": True},
                                     {"name": "cloudflare", "kind": "platform", "authenticated": False},
                                     {"name": "groq", "kind": "platform", "authenticated": False},
                                     {"name": "zai", "kind": "platform", "authenticated": False},
                                     {"name": "openai", "kind": "platform", "authenticated": False}])
        self.assertEqual([row["name"] for row in rows[:-5]], ["claude", "chatgpt", "antigravity"])
        self.assertTrue(all(row["kind"] == "consumer" for row in rows[:-5]))
        self.assertNotIn("test-secret", json.dumps(rows))
        self.store.get_model.assert_not_called()
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": " "}):
            self.assertIn("  - openrouter\n", self.cli("/provider")[1])
        self.http.assert_not_called()

    def test_catalog_alias_filter_and_raw_contract(self):
        self.http.return_value.json.return_value = {"data": [self.model, None, {}, {**self.model, "architecture": None}]}
        with patch.object(oauth, "TokenStore", side_effect=AssertionError("catalog uses no Redis")):
            for args in (("models", "openrouter", "NVIDIA"), ("openrouter", "models", "nemotron")):
                code, out, _ = self.cli("/provider", *args, "--json")
                self.assertEqual(code, 0)
                rows = json.loads(out)
                self.assertEqual(rows[0]["id"], "nvidia/free")
                self.assertTrue(rows[0]["free"])
                self.assertEqual(rows[0]["context"], 1000000)
            self.assertEqual(oauth.list_provider_models("openrouter"), [self.model])
            self.assertEqual(json.loads(self.cli("/provider", "models", "openrouter", "absent", "--json")[1]), [])
        self.store.save_model.assert_not_called()
        self.store.save_token.assert_not_called()
        self.assertEqual(os.environ["OPENROUTER_API_ENABLED"], "false")

    def test_free_requires_all_known_costs_zero(self):
        for pricing, free in (({}, False), (None, False), ([], False),
                              ({"prompt": "0", "completion": "0"}, True),
                              ({"prompt": "0", "completion": "0", "request": "0"}, True),
                              ({"prompt": "0", "completion": "0", "request": "0.01"}, False),
                              ({"prompt": "0", "completion": "0", "request": None}, False)):
            with self.subTest(pricing=pricing):
                self.assertEqual(oauth._model_metadata({**self.model, "pricing": pricing})["free"], free)
        for bad in (None, "", True, "NaN", "Infinity", "-1", "0.0000000000001", "1"):
            for key in ("prompt", "completion", "request"):
                pricing = {"prompt": "0", "completion": "0", key: bad}
                self.assertFalse(oauth._model_metadata({**self.model, "pricing": pricing})["free"], pricing)
        for value, expected in ((None, "unknown"), ("-1", "variable"), ("NaN", "variable"),
                                ("0.00001", "10"), ("0.0000001575", "0.1575"),
                                ("0.0000000000001", "0.0000001"), ("0", "0")):
            self.assertEqual(oauth._model_price(value), expected)
        self.assertIsNone(oauth._model_metadata({**self.model, "context_length": True})["context"])

    def test_table_color_and_unknown(self):
        self.http.return_value.json.return_value = {"data": [self.model]}
        for color in (False, True):
            with patch.object(oauth.sys, "stdout") as output, patch.dict(os.environ, {}, clear=True):
                output.isatty.return_value = color
                oauth._cmd_provider_models("openrouter")
                text = " ".join(str(call.args) for call in output.write.call_args_list)
                self.assertIn("[FREE]", text)
                self.assertIn("1,000,000", text)
                self.assertEqual("\\x1b" in text, color)
                output.reset_mock()
                os.environ["NO_COLOR"] = ""
                oauth._cmd_provider_models("openrouter")
                self.assertNotIn("\\x1b", " ".join(str(call.args) for call in output.write.call_args_list))

    def test_quota_zero_null_optional_and_allowlist(self):
        self.http.return_value.json.return_value = {"data": {
            "usage": 0, "usage_daily": 0, "usage_weekly": 1.25, "usage_monthly": 2,
            "limit": None, "limit_remaining": None, "limit_reset": "monthly",
            "label": "private-label", "token": "private-token", "is_free_tier": True,
            "rate_limit": {"requests": 999},
            "free_model_daily_requests": {"used": 0, "limit": 50, "remaining": 50},
            "effective_budget": {"scope": "key", "limit_usd": 5, "remaining_usd": 0,
                                 "spend_usd": 5, "reset_interval": "daily", "resets_at": "2026-11-24T00:00:00Z"},
        }}
        code, out, _ = self.cli("/usage")
        self.assertEqual(code, 0)
        for text in ("All-time: 0", "Remaining: unknown", "Key cap: no key cap", "Reset: monthly",
                     "0 used / 50 limit; 50 remaining", "Effective budget: key", "Remaining: 0", "Cap: 5"):
            self.assertIn(text, out)
        for secret in ("private-label", "private-token", "999", "unlimited", "No authenticated"):
            self.assertNotIn(secret, out)
        self.http.assert_called_once_with(oauth.OPENROUTER_API_BASE + "/key",
                                          headers={"Authorization": "Bearer test-secret"}, timeout=20)
        self.store.save_token.assert_not_called()
        self.store.save_model.assert_not_called()

    def test_missing_invalid_and_zero_quota(self):
        self.assertIn("Key cap: unknown", self.cli("/usage")[1])
        self.assertNotIn("Free model daily", self.cli("/usage")[1])
        self.http.return_value.json.return_value = {"data": {"limit": 0, "limit_remaining": 0}}
        self.assertIn("Remaining: 0  Key cap: 0", self.cli("/usage")[1])
        for value in (True, -1, "NaN", "Infinity", [], {}, None):
            self.assertEqual(oauth._quota_number(value), "unknown")
        self.http.return_value.json.return_value = {"data": {
            "free_model_daily_requests": {"used": True, "limit": -1, "remaining": 1.5}}}
        self.assertIn("unknown used / unknown limit; unknown remaining", self.cli("/usage")[1])

    def test_errors_are_sanitized_without_retry(self):
        for error in (oauth.requests.ConnectionError("test-secret raw payload"), oauth.requests.Timeout("test-secret")):
            self.http.reset_mock()
            self.http.side_effect = error
            out = self.cli("/usage")[1]
            self.assertIn(type(error).__name__, out)
            self.assertIn("check container connectivity", out)
            self.assertNotIn("test-secret", out)
            self.http.assert_called_once()
        self.http.side_effect = None
        response = oauth.requests.Response()
        response.status_code = 401
        self.http.return_value.raise_for_status.side_effect = oauth.requests.HTTPError("test-secret", response=response)
        self.assertIn("HTTP 401", self.cli("/usage")[1])
        self.http.return_value.raise_for_status.side_effect = None
        self.http.return_value.json.return_value = {"data": []}
        self.assertIn("ValueError", self.cli("/usage")[1])

    def test_redis_outage_with_and_without_key(self):
        self.store.available = False
        code, out, _ = self.cli("/usage")
        self.assertEqual(code, 0)
        self.assertIn("Consumer usage unavailable", out)
        self.assertIn("[OpenRouter]", out)
        self.store.get_all_tokens.assert_not_called()
        self.http.reset_mock()
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}):
            code, out, _ = self.cli("/usage")
        self.assertEqual(code, 1)
        self.assertIn("cannot reach Redis", out)
        self.http.assert_not_called()

    def test_consumer_usage_still_dispatches_through_fetch_usage(self):
        self.store.get_all_tokens.return_value = {"claude": {"access_token": "consumer-secret"}}
        with patch.object(oauth, "fetch_usage", return_value={"remaining": 10, "limit": 100}) as fetch:
            out = self.cli("/usage")[1]
        fetch.assert_called_once_with(self.store, "claude", {"access_token": "consumer-secret"})
        self.assertIn("[claude]: 10 / 100 remaining", out)
        self.assertIn("[OpenRouter]", out)
        self.http.side_effect = oauth.requests.Timeout("private")
        with patch.object(oauth, "fetch_usage", return_value={"remaining": None, "limit": None}):
            self.assertIn("[claude]: usage unknown", self.cli("/usage")[1])
        self.store.get_all_tokens.return_value = {}
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}):
            self.assertIn("No authenticated providers", self.cli("/usage")[1])

    def test_failed_consumer_never_hides_another_and_prints_after_data(self):
        self.store.get_all_tokens.return_value = {"claude": {}, "antigravity": {}, "chatgpt": {}}
        window = {"label": "ChatGPT 7 Day", "used_percent": 12.0, "resets_at": None}
        results = {"claude": RuntimeError("Usage request failed (429)"),
                   "antigravity": {"remaining": None, "limit": None, "note": "agy usage"},
                   "chatgpt": {"remaining": 88, "limit": 100, "windows": [window]}}

        def fetch(_store, name, _token):
            if isinstance(results[name], Exception):
                raise results[name]
            return results[name]

        with patch.object(oauth, "fetch_usage", side_effect=fetch):
            code, out, _ = self.cli("/usage")
        self.assertEqual(code, 0)
        self.assertLess(out.index("ChatGPT 7 Day"), out.index("[claude]: Error fetching usage"))
        self.assertLess(out.index("ChatGPT 7 Day"), out.index("[antigravity]: usage unknown"))

    def test_claude_models_use_a_renewed_session_and_skip_malformed_entries(self):
        self.store.get_token.return_value = {"access_token": "old-secret", "refresh_token": "r", "expires_at": 0}
        self.http.return_value.json.return_value = {"data": [
            {"id": "claude-a", "display_name": "Claude A", "max_input_tokens": 200000},
            {"id": 5}, None, {"id": "bad\x1b[2J"}, {"id": "claude-b", "max_input_tokens": True},
        ]}
        renewed = {"access_token": "new-secret", "refresh_token": "r2", "expires_in": 3600}
        with patch.object(oauth.ClaudeProvider, "_refresh_tokens", return_value=renewed):
            code, out, err = self.cli("/provider", "models", "claude", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), [
            {"id": "claude-a", "name": "Claude A", "context": 200000,
             "input_price": None, "output_price": None, "free": False},
            {"id": "claude-b", "name": "", "context": None, "input_price": None, "output_price": None, "free": False},
        ])
        self.assertEqual(self.store.save_token.call_args.args[1]["access_token"], "new-secret")
        (url,), kwargs = self.http.call_args
        self.assertEqual(url, "https://api.anthropic.com/v1/models")
        self.assertEqual(kwargs["headers"], {"Authorization": "Bearer new-secret", "anthropic-version": "2023-06-01",
                                             "anthropic-beta": "oauth-2025-04-20"})
        self.assertNotIn("secret", out + err)

    def test_chatgpt_models_send_client_version_and_keep_picker_and_hidden_models(self):
        self.store.get_token.return_value = {"access_token": "chat-secret", "account_id": "acct",
                                             "refresh_token": "r", "expires_at": FAR_FUTURE}
        self.http.return_value.json.return_value = {"models": [
            {"slug": "gpt-a", "display_name": "GPT A", "context_window": 272000, "visibility": "list", "priority": 5},
            {"slug": "gpt-hidden", "display_name": "Hidden", "visibility": "hide", "priority": 1},
            {"slug": "gpt-none", "visibility": "none", "priority": 0}, {"slug": ""}, "x",
        ]}
        code, out, err = self.cli("/provider", "models", "chatgpt", "--json")
        self.assertEqual((code, [row["id"] for row in json.loads(out)]), (0, ["gpt-hidden", "gpt-a"]), err)
        (url,), kwargs = self.http.call_args
        self.assertEqual(url, "https://chatgpt.com/backend-api/codex/models")
        self.assertRegex(kwargs["params"]["client_version"], r"^\d+\.\d+\.\d+$")
        self.assertEqual((kwargs["headers"]["Authorization"], kwargs["headers"]["chatgpt-account-id"],
                          kwargs["headers"]["originator"]), ("Bearer chat-secret", "acct", "codex_cli_rs"))
        self.store.save_token.assert_not_called()
        code, out, _ = self.cli("/provider", "chatgpt", "models", "gpt a")
        self.assertEqual(code, 0)
        self.assertIn("gpt-a", out)
        self.assertIn("272,000", out)
        self.assertIn("Billed to the chatgpt subscription quota", out)
        for text in ("gpt-hidden", "$", "[FREE]", "chat-secret"):
            self.assertNotIn(text, out)

    CLOUDFLARE_ENV = {"CLOUDFLARE_API_ENABLED": "true", "CLOUDFLARE_API_KEY": "cf-secret",
                      "CLOUDFLARE_ACCOUNT_ID": "acct-1", "CLOUDFLARE_MODEL": ""}

    def cloudflare_pages(self, *pages):
        """Answer the model list with *pages* in order; each is (models, result_info or None)."""
        self.http.reset_mock()
        self.http.return_value.ok = True
        self.http.return_value.json.side_effect = [
            {"success": True, "result": models, **({} if info is None else {"result_info": info})}
            for models, info in pages]

    @staticmethod
    def cloudflare_models(first, count):
        return [{"model_id": f"vendor/model-{i}", "name": f"Model {i}"} for i in range(first, first + count)]

    def test_cloudflare_needs_key_and_account_id_to_be_usable(self):
        store = real_store()
        with patch.dict(os.environ, {**self.CLOUDFLARE_ENV, "NESTI_PROVIDER_PRIORITY": "", "ANTHROPIC_API_KEY": "k",
                                     "ANTHROPIC_API_ENABLED": "true", "DEEPSEEK_API_KEY": ""}), \
                patch.object(oauth, "TokenStore", return_value=store):
            def priority():
                return [row["name"] for row in json.loads(self.cli("/provider", "priority", "--json")[1])]

            self.assertEqual(priority(), ["anthropic", "cloudflare"])
            self.assertIn("  - cloudflare (Authenticated)\n", self.cli("/provider")[1])
            self.assertEqual(self.cli("/provider", "priority", "cloudflare")[0], 0)
            self.assertEqual(priority(), ["cloudflare", "anthropic"])
            self.assertEqual(self.cli("/provider", "deactivate", "cloudflare")[0], 0)
            self.assertEqual(store.get_inactive(), {"cloudflare"})
            self.assertEqual(self.cli("/provider", "activate", "cloudflare")[0], 0)
            self.assertEqual(store.get_inactive(), set())
            for var in ("CLOUDFLARE_API_KEY", "CLOUDFLARE_ACCOUNT_ID"):
                with self.subTest(missing=var), patch.dict(os.environ, {var: " "}):
                    self.assertEqual(priority(), ["anthropic"])
                    self.assertIn("  - cloudflare\n", self.cli("/provider")[1])
                    for args in (("models", "cloudflare"), ("model", "cloudflare", "vendor/model-a")):
                        code, out, err = self.cli("/provider", *args)
                        self.assertEqual((code, (out + err).count("\n")), (1, 1))
                        self.assertIn(f"set {var} in .env", out + err)
        self.http.assert_not_called()

    def test_cloudflare_models_list_every_page_without_prices_or_catalog_only_entries(self):
        first = self.cloudflare_models(0, 100)
        first[0] = {"model_id": "@cf/vendor/model-b", "name": "Model B", "context_length": 128000,
                    "catalog_only": False, "pricing": {"input": 1}}
        first[1] = {"model_id": "vendor/listed-only", "name": "Listed", "catalog_only": True}
        first[2:4] = [None, {"model_id": "bad\x1b[2J"}]
        pages = [(first, {"page": 1, "total_count": 101}), ([{"model_id": "vendor/last", "context_length": None}],
                                                            {"page": 2, "total_count": 101})]
        with patch.dict(os.environ, self.CLOUDFLARE_ENV), \
                patch.object(oauth, "TokenStore", side_effect=AssertionError("the list needs no Redis")):
            self.cloudflare_pages(*pages)
            code, out, err = self.cli("/provider", "models", "cloudflare", "--json")
            self.assertEqual(code, 0, err)
            rows = json.loads(out)
            self.assertEqual(rows[0], {"id": "@cf/vendor/model-b", "name": "Model B", "context": 128000,
                                       "input_price": None, "output_price": None, "free": False})
            self.assertEqual(([row["id"] for row in rows[1:]]),
                             [f"vendor/model-{i}" for i in range(4, 100)] + ["vendor/last"])
            self.assertEqual([call.args for call in self.http.call_args_list],
                             [("https://api.cloudflare.com/client/v4/accounts/acct-1/ai/models",)] * 2)
            self.assertEqual([call.kwargs["params"] for call in self.http.call_args_list], [
                {"modality": "text-generation", "per_page": 100, "page": page} for page in (1, 2)])
            self.assertEqual(self.http.call_args.kwargs["headers"], {"Authorization": "Bearer cf-secret"})
            self.cloudflare_pages(*pages)
            code, out, err = self.cli("/provider", "cloudflare", "models", "MODEL B")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("@cf/vendor/model-b     128,000  Model B\n", out)
        self.assertIn("prices unknown", out)
        for text in ("vendor/", "$", "[FREE]", "cf-secret"):
            self.assertNotIn(text, out.replace("@cf/vendor/model-b", ""))

    def test_cloudflare_pagination_terminates(self):
        full, more = self.cloudflare_models(0, 100), self.cloudflare_models(100, 100)
        for label, pages, count in (
            ("short page", [(full, None), (more[:3], {"total_count": 999})], 103),
            ("empty page", [(full, None), ([], None)], 100),
            ("no models", [([], None)], 0),
            ("total reached", [(full, {"total_count": 200}), (more, {"total_count": 200})], 200),
            ("malformed info", [(full, "x"), (more, {"total_count": "200"}), ([], [])], 200),
            ("page ignored", [(full, None), (full, None)], 100),
        ):
            with self.subTest(label), patch.dict(os.environ, self.CLOUDFLARE_ENV):
                self.cloudflare_pages(*pages)
                self.assertEqual(len(oauth.list_cloudflare_models()), count)
                self.assertEqual(self.http.call_count, len(pages))

    def test_cloudflare_models_repeated_within_or_across_pages_are_listed_once(self):
        first = self.cloudflare_models(0, 99)
        first.insert(1, {"model_id": "vendor/model-0", "name": "Repeated"})
        second = [{"model_id": "vendor/model-98", "name": "Repeated"}, *self.cloudflare_models(99, 1)]
        with patch.dict(os.environ, self.CLOUDFLARE_ENV):
            self.cloudflare_pages((first, None), (second, None))
            rows = oauth.list_cloudflare_models()
        self.assertEqual([(row["id"], row["name"]) for row in rows],
                         [(f"vendor/model-{i}", f"Model {i}") for i in range(100)])
        self.assertEqual(self.http.call_count, 2)

    def test_cloudflare_model_selection_is_validated(self):
        store = real_store()
        with patch.dict(os.environ, self.CLOUDFLARE_ENV), patch.object(oauth, "TokenStore", return_value=store):
            self.assertIn("cloudflare: not selected", self.cli("/provider", "model", "cloudflare")[1])
            for model, code in (("@cf/vendor/model-b", 0), ("vendor/absent", 1), ("vendor/listed-only", 1)):
                self.cloudflare_pages(([{"model_id": "@cf/vendor/model-b"},
                                        {"model_id": "vendor/listed-only", "catalog_only": True}], None))
                self.assertEqual(self.cli("/provider", "model", "cloudflare", model)[0], code)
                self.assertEqual(store.get_model("cloudflare"), "@cf/vendor/model-b")

    def test_keyed_model_list_errors_hide_the_key(self):
        with patch.dict(os.environ, {**self.CLOUDFLARE_ENV, **self.GROQ_ENV, **self.ZAI_ENV, **self.OPENAI_ENV}), \
                patch.object(oauth, "TokenStore", return_value=real_store()):
            for status, failure, payload, text in (
                (403, None, {}, "HTTP 403"),
                (200, oauth.requests.exceptions.InvalidHeader("bad 'cf-secret' 'gq-secret' 'zai-secret' 'oa-secret'"), {},
                 "InvalidHeader"),
                (200, None, {"code": 500, "msg": "404 NOT_FOUND"}, "invalid model list"),
                (200, None, {"success": False, "result": None}, "invalid model list"),
                (200, None, [], "invalid model list"),
            ):
                self.http.side_effect = failure
                self.http.return_value.ok, self.http.return_value.status_code = status == 200, status
                self.http.return_value.json.return_value = payload
                for name in ("cloudflare", "groq", "zai", "openai"):
                    for args in (("models", name), ("model", name, "vendor/model-a")):
                        with self.subTest(text=text, args=args):
                            code, out, err = self.cli("/provider", *args)
                            self.assertEqual(code, 1)
                            self.assertIn(text, out + err)
                            self.assertNotIn("-secret", out + err)

    GROQ_ENV = {"GROQ_API_ENABLED": "true", "GROQ_API_KEY": "gq-secret", "GROQ_MODEL": ""}

    def test_groq_needs_its_key_to_be_usable(self):
        store = real_store()
        with patch.dict(os.environ, {**self.CLOUDFLARE_ENV, **self.GROQ_ENV, "NESTI_PROVIDER_PRIORITY": "",
                                     "ANTHROPIC_API_ENABLED": "false", "DEEPSEEK_API_KEY": ""}), \
                patch.object(oauth, "TokenStore", return_value=store):
            def priority():
                return [row["name"] for row in json.loads(self.cli("/provider", "priority", "--json")[1])]

            self.assertEqual(priority(), ["cloudflare", "groq"])
            self.assertIn("  - groq (Authenticated)\n", self.cli("/provider")[1])
            self.assertEqual(self.cli("/provider", "priority", "groq")[0], 0)
            self.assertEqual(priority(), ["groq", "cloudflare"])
            self.assertEqual(self.cli("/provider", "deactivate", "groq")[0], 0)
            self.assertEqual(store.get_inactive(), {"groq"})
            self.assertEqual(self.cli("/provider", "activate", "groq")[0], 0)
            self.assertEqual(store.get_inactive(), set())
            with patch.dict(os.environ, {"GROQ_API_KEY": " "}):
                self.assertEqual(priority(), ["cloudflare"])
                self.assertIn("  - groq\n", self.cli("/provider")[1])
                for args in (("models", "groq"), ("model", "groq", "vendor/model-a")):
                    code, out, err = self.cli("/provider", *args)
                    self.assertEqual((code, (out + err).count("\n")), (1, 1))
                    self.assertIn("set GROQ_API_KEY in .env", out + err)
        self.http.assert_not_called()

    def test_groq_models_are_active_and_large_enough(self):
        store = real_store()
        self.http.return_value.ok = True
        self.http.return_value.json.return_value = {"object": "list", "data": [
            {"id": "vendor/model-a", "active": True, "context_window": 131072},
            {"id": "vendor/inactive", "active": False, "context_window": 131072},
            {"id": "vendor/small", "active": True, "context_window": 8191}, None,
            {"id": "vendor/minimum", "active": True, "context_window": 8192},
            {"id": "vendor/unknown", "active": True, "context_window": None},
        ]}
        with patch.dict(os.environ, self.GROQ_ENV):
            with patch.object(oauth, "TokenStore", side_effect=AssertionError("the list needs no Redis")):
                code, out, err = self.cli("/provider", "models", "groq", "--json")
                self.assertEqual(code, 0, err)
                rows = json.loads(out)
                self.assertEqual(rows[0], {"id": "vendor/model-a", "name": "vendor/model-a", "context": 131072,
                                           "input_price": None, "output_price": None, "free": False})
                self.assertEqual([(row["id"], row["context"]) for row in rows[1:]],
                                 [("vendor/minimum", 8192), ("vendor/unknown", None)])
                self.http.assert_called_once_with("https://api.groq.com/openai/v1/models", params=None, timeout=30,
                                                  headers={"Authorization": "Bearer gq-secret"})
                code, out, _ = self.cli("/provider", "groq", "models", "MODEL-A")
            self.assertEqual(code, 0)
            self.assertIn("131,072  vendor/model-a\n", out)
            self.assertIn("Billed to the Groq account; prices unknown.", out)
            self.assertNotIn("vendor/minimum", out)
            with patch.object(oauth, "TokenStore", return_value=store):
                for model, code in (("vendor/model-a", 0), ("vendor/small", 1), ("vendor/inactive", 1)):
                    self.assertEqual(self.cli("/provider", "model", "groq", model)[0], code)
                    self.assertEqual(store.get_model("groq"), "vendor/model-a")

    ZAI_ENV = {"ZAI_API_ENABLED": "true", "ZAI_API_KEY": "zai-secret", "ZAI_MODEL": ""}

    def test_zai_needs_its_key_to_be_usable(self):
        store = real_store()
        with patch.dict(os.environ, {**self.GROQ_ENV, **self.ZAI_ENV, "NESTI_PROVIDER_PRIORITY": "",
                                     "ANTHROPIC_API_ENABLED": "false", "DEEPSEEK_API_KEY": ""}), \
                patch.object(oauth, "TokenStore", return_value=store):
            def priority():
                return [row["name"] for row in json.loads(self.cli("/provider", "priority", "--json")[1])]

            self.assertEqual(priority(), ["groq", "zai"])
            self.assertIn("  - zai (Authenticated)\n", self.cli("/provider")[1])
            self.assertEqual(self.cli("/provider", "priority", "zai")[0], 0)
            self.assertEqual(priority(), ["zai", "groq"])
            self.assertEqual(self.cli("/provider", "deactivate", "zai")[0], 0)
            self.assertEqual(store.get_inactive(), {"zai"})
            self.assertEqual(self.cli("/provider", "activate", "zai")[0], 0)
            self.assertEqual(store.get_inactive(), set())
            with patch.dict(os.environ, {"ZAI_API_KEY": " "}):
                self.assertEqual(priority(), ["groq"])
                self.assertIn("  - zai\n", self.cli("/provider")[1])
                for args in (("models", "zai"), ("model", "zai", "vendor/model-a")):
                    code, out, err = self.cli("/provider", *args)
                    self.assertEqual((code, (out + err).count("\n")), (1, 1))
                    self.assertIn("set ZAI_API_KEY in .env", out + err)
        self.http.assert_not_called()

    def test_zai_models_are_ids_only(self):
        store = real_store()
        self.http.return_value.ok = True
        self.http.return_value.json.return_value = {"object": "list", "data": [
            {"id": "vendor/model-a", "object": "model"}, {"id": "vendor/model-b"}]}
        with patch.dict(os.environ, self.ZAI_ENV), patch.object(oauth, "TokenStore", return_value=store):
            code, out, err = self.cli("/provider", "models", "zai", "--json")
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), [
                {"id": name, "name": name, "context": None, "input_price": None, "output_price": None, "free": False}
                for name in ("vendor/model-a", "vendor/model-b")])
            self.http.assert_called_once_with("https://api.z.ai/api/paas/v4/models", params=None, timeout=30,
                                              headers={"Authorization": "Bearer zai-secret"})
            code, out, _ = self.cli("/provider", "zai", "models", "MODEL-A")
            self.assertEqual(code, 0)
            self.assertIn("Billed to the Z.ai account; prices unknown.", out)
            self.assertNotIn("vendor/model-b", out)
            for model, code in (("vendor/model-a", 0), ("vendor/absent", 1)):
                self.assertEqual(self.cli("/provider", "model", "zai", model)[0], code)
                self.assertEqual(store.get_model("zai"), "vendor/model-a")

    OPENAI_ENV = {"OPENAI_API_ENABLED": "true", "OPENAI_API_KEY": "oa-secret", "OPENAI_MODEL": ""}

    def test_openai_needs_its_key_to_be_usable(self):
        store = real_store()
        with patch.dict(os.environ, {**self.ZAI_ENV, **self.OPENAI_ENV, "NESTI_PROVIDER_PRIORITY": "",
                                     "ANTHROPIC_API_ENABLED": "false", "DEEPSEEK_API_KEY": ""}), \
                patch.object(oauth, "TokenStore", return_value=store):
            def priority():
                return [row["name"] for row in json.loads(self.cli("/provider", "priority", "--json")[1])]

            self.assertEqual(priority(), ["zai", "openai"])
            self.assertIn("  - openai (Authenticated)\n", self.cli("/provider")[1])
            self.assertEqual(self.cli("/provider", "priority", "openai")[0], 0)
            self.assertEqual(priority(), ["openai", "zai"])
            self.assertEqual(self.cli("/provider", "deactivate", "openai")[0], 0)
            self.assertEqual(store.get_inactive(), {"openai"})
            self.assertEqual(self.cli("/provider", "activate", "openai")[0], 0)
            self.assertEqual(store.get_inactive(), set())
            with patch.dict(os.environ, {"OPENAI_API_KEY": " "}):
                self.assertEqual(priority(), ["zai"])
                self.assertIn("  - openai\n", self.cli("/provider")[1])
                for args in (("models", "openai"), ("model", "openai", "vendor/model-a")):
                    code, out, err = self.cli("/provider", *args)
                    self.assertEqual((code, (out + err).count("\n")), (1, 1))
                    self.assertIn("set OPENAI_API_KEY in .env", out + err)
        self.http.assert_not_called()

    def test_openai_models_are_listed_as_returned(self):
        store = real_store()
        self.http.return_value.ok = True
        self.http.return_value.json.return_value = {"object": "list", "data": [
            {"id": "vendor/model-a", "object": "model", "created": 1, "owned_by": "vendor", "shutdown_date": None},
            {"id": "vendor/image", "object": "model", "created": 1, "owned_by": "vendor", "shutdown_date": "2030-01-01"}]}
        with patch.dict(os.environ, self.OPENAI_ENV), patch.object(oauth, "TokenStore", return_value=store):
            code, out, err = self.cli("/provider", "models", "openai", "--json")
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), [
                {"id": name, "name": name, "context": None, "input_price": None, "output_price": None, "free": False}
                for name in ("vendor/model-a", "vendor/image")])
            self.http.assert_called_once_with("https://api.openai.com/v1/models", params=None, timeout=30,
                                              headers={"Authorization": "Bearer oa-secret"})
            code, out, _ = self.cli("/provider", "openai", "models", "MODEL-A")
            self.assertEqual(code, 0)
            self.assertIn("Billed to the OpenAI account; prices unknown.", out)
            self.assertNotIn("vendor/image", out)
            for model, code in (("vendor/model-a", 0), ("vendor/absent", 1)):
                self.assertEqual(self.cli("/provider", "model", "openai", model)[0], code)
                self.assertEqual(store.get_model("openai"), "vendor/model-a")

    def test_consumer_models_need_a_session_and_report_http_status_only(self):
        code, out, err = self.cli("/provider", "models", "claude")
        self.assertEqual(code, 1)
        self.assertIn("run 'nesti /provider login claude'", err)
        self.http.assert_not_called()
        self.store.get_token.return_value = {"access_token": "consumer-secret", "expires_at": FAR_FUTURE}
        self.http.return_value.ok = False
        self.http.return_value.status_code = 401
        self.http.return_value.text = "consumer-secret echoed"
        code, out, err = self.cli("/provider", "models", "claude", "--json")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("HTTP 401", err)
        self.assertNotIn("consumer-secret", err)
        self.store.available = False
        code, _, err = self.cli("/provider", "models", "claude")
        self.assertEqual(code, 1)
        self.assertIn("cannot reach Redis", err)

    def test_antigravity_models_come_from_an_acp_session(self):
        self.store.get_token.return_value = {"provider": "antigravity", "auth": "agy"}
        with tempfile.TemporaryDirectory() as tmp:
            log, agy = Path(tmp) / "agy.log", Path(tmp) / "agy"
            agy.write_text("#!/bin/sh\nexec %s %s \"$@\"\n" % (shlex.quote(sys.executable), shlex.quote(str(FAKE_AGY))))
            agy.chmod(0o755)
            with patch.object(oauth, "agy_binary", return_value=str(agy)), \
                    patch.dict(os.environ, {"FAKE_AGY_MODE": "ok", "FAKE_AGY_LOG": str(log)}):
                code, out, err = self.cli("/provider", "models", "antigravity", "--json")
                self.assertEqual(code, 0, err)
                self.assertEqual([(r["id"], r["name"]) for r in json.loads(out)], [
                    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
                    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)")])
                methods = [json.loads(line).get("method") for line in log.read_text().splitlines()[1:]]
                self.assertEqual(methods, ["initialize", "session/new"])
                os.environ["FAKE_AGY_MODE"] = "auth"
                code, out, err = self.cli("/provider", "models", "antigravity")
            self.assertEqual(code, 1)
            self.assertIn("run 'nesti /provider login antigravity'", err)

    def test_consumer_model_select_validates_reads_back_and_resets(self):
        store = real_store()
        store.save_token("claude", {"access_token": "a", "refresh_token": "r", "expires_at": FAR_FUTURE})
        self.http.return_value.json.return_value = {"data": [{"id": "claude-a"}, {"id": "claude-b"}]}
        env = {"NESTI_CLAUDE_CONSUMER_MODEL": "", "ANTHROPIC_MODEL": "", "NESTI_CHATGPT_MODEL": "",
               "NESTI_ANTIGRAVITY_MODEL": ""}
        with patch.dict(os.environ, env), patch.object(oauth, "TokenStore", return_value=store):
            def effective(name):
                code, out, _ = self.cli("/provider", "model", name, "--json")
                self.assertEqual(code, 0)
                return json.loads(out)

            self.assertEqual(effective("claude"), [{"name": "claude", "model": "claude-sonnet-4-6"}])
            self.assertEqual(effective("chatgpt"), [{"name": "chatgpt", "model": "gpt-6.1-sol"}])
            self.assertEqual(effective("antigravity"), [{"name": "antigravity", "model": None}])
            self.assertIn("antigravity: agy's current model", self.cli("/provider", "model", "antigravity")[1])
            code, out, _ = self.cli("/provider", "model", "claude", "claude-b")
            self.assertEqual(code, 0, out)
            self.assertEqual((store.get_model("claude"), effective("claude")[0]["model"]), ("claude-b", "claude-b"))
            code, out, _ = self.cli("/provider", "model", "claude", "claude-bogus")
            self.assertEqual(code, 1)
            self.assertIn("nesti /provider models claude", out)
            self.assertEqual(store.get_model("claude"), "claude-b")
            code, out, _ = self.cli("/provider", "model", "chatgpt", "gpt-a")
            self.assertEqual(code, 1)
            self.assertIn("run 'nesti /provider login chatgpt'", out)
            self.assertIsNone(store.get_model("chatgpt"))
            self.assertEqual(self.cli("/provider", "model", "claude", "--reset")[0], 0)
            self.assertIsNone(store.get_model("claude"))
            os.environ["ANTHROPIC_MODEL"] = "env-anthropic"
            self.assertEqual(effective("claude")[0]["model"], "env-anthropic")
            os.environ["NESTI_CLAUDE_CONSUMER_MODEL"] = "env-consumer"
            self.assertEqual(effective("claude")[0]["model"], "env-consumer")
            self.assertEqual(store.get_token("claude")["access_token"], "a")



class AntigravityUsageTest(unittest.TestCase):
    def test_usage_is_unknown_never_guessed(self):
        usage = oauth.fetch_usage(Mock(), "antigravity", {"provider": "antigravity", "auth": "agy"})
        self.assertEqual((usage["remaining"], usage["limit"], usage["reset_time"]), (None, None, None))
        self.assertIn("agy usage", usage["note"])


if __name__ == "__main__":
    unittest.main()
