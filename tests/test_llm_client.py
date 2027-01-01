"""Offline provider-boundary and compiled-context regression tests."""

import copy
import io
import json
import os
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import httpx
import requests

import llm_client as llm
from scripts import oauth


_OUTPUT = (
    "### FILE: resources/js/NewTaskTable.vue\n```vue\n"
    "<template>  café 😀\n</template>\n```\n\n"
    "### DELETE: resources/js/Obsolete.vue\n"
)
_SYSTEM = "System policy café"
_MESSAGES = [{"role": "user", "content": "Current snapshot 😀\nLatest failure only"}]


def _response(request, data, status=200, stream=False):
    response = requests.Response()
    response.status_code = status
    response.request = request
    body = data if stream else json.dumps(data).encode("utf-8")
    response.raw = io.BytesIO(body)
    if not stream:
        response._content = body
    return response


class _DictRedis(dict):
    def set(self, key, value):
        self[key] = value

    def delete(self, key):
        return self.pop(key, None) is not None


def _model_store():
    """A real TokenStore over an in-process dict 'Redis' (selections persist like Redis)."""
    store = oauth.TokenStore.__new__(oauth.TokenStore)
    store._available, store._memory, store._redis = True, {}, _DictRedis()
    return store


class ProviderBoundaryTests(unittest.TestCase):
    def test_requests_provider_bodies_content_and_usage(self):
        """Measure Requests' actual bytes, including escaping and provider envelopes."""
        env = {
            "LOCAL_LLM_ENABLED": "true", "LOCAL_LLM_URL": "https://local.invalid/v1",
            "LOCAL_LLM_MODEL": "test-model", "DEEPSEEK_API_ENABLED": "true",
            "DEEPSEEK_API_KEY": "secret-key", "OPENROUTER_API_ENABLED": "true",
            "OPENROUTER_API_KEY": "secret-key",
        }
        with patch.dict(os.environ, env):
            clients = [llm.QwenLLMClient(), llm.OpenRouterLLMClient(),
                       llm.DeepSeekLLMClient(), llm.ClaudeConsumerClient(),
                       llm.ChatGPTConsumerClient()]
        credentials = {"access_token": "secret-token", "account_id": "secret-account"}
        for client in clients:
            with self.subTest(provider=client.name):
                captured = []
                expected_system = _SYSTEM
                data = {"choices": [{"message": {"content": _OUTPUT}}],
                        "usage": {"prompt_tokens": 17, "completion_tokens": 29}}
                stream = False
                expected_usage = "'prompt_tokens': 17"
                if isinstance(client, llm.ClaudeConsumerClient):
                    expected_system = client._SYSTEM_PREFIX + _SYSTEM
                    data = {"content": [{"type": "text", "text": _OUTPUT}],
                            "usage": {"input_tokens": 17, "output_tokens": 29}}
                    expected_usage = "'input_tokens': 17"
                elif isinstance(client, llm.ChatGPTConsumerClient):
                    events = [
                        {"type": "response.output_text.delta", "delta": _OUTPUT[:35]},
                        {"type": "response.output_text.delta", "delta": _OUTPUT[35:]},
                        {"type": "response.completed", "response": {
                            "usage": {"input_tokens": 17, "output_tokens": 29}}},
                    ]
                    data = b"".join(b"data: " + json.dumps(event, ensure_ascii=False).encode()
                                    + b"\n\n" for event in events)
                    stream = True
                    expected_usage = "'input_tokens': 17"

                def send(adapter, request, **kwargs):
                    captured.append(request)
                    return _response(request, data, stream=stream)

                original = copy.deepcopy(_MESSAGES)
                with patch.dict(os.environ, env), \
                        patch.object(llm._ConsumerLLMBase, "_credentials", return_value=credentials), \
                        patch.object(llm, "_token_store"), \
                        patch.object(llm, "configured_model", return_value="test-model"), \
                        patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send), \
                        self.assertLogs("llm_client", level="INFO") as logs:
                    result = client.generate_code(_SYSTEM, "UNUSED fallback prompt", _MESSAGES)
                self.assertEqual(result.encode(), _OUTPUT.encode())
                self.assertEqual(_MESSAGES, original)
                self.assertEqual(len(captured), 1)
                body = captured[0].body
                self.assertIsInstance(body, bytes)
                sent = json.loads(body)
                self.assertNotIn("UNUSED fallback prompt", body.decode())
                if isinstance(client, llm.ChatGPTConsumerClient):
                    self.assertEqual(sent["input"][0]["content"][0]["text"], _MESSAGES[0]["content"])
                else:
                    self.assertEqual([msg for msg in sent["messages"] if msg["role"] != "system"], _MESSAGES)
                if isinstance(client, llm.ClaudeConsumerClient):
                    self.assertEqual(sent["system"], [
                        {"type": "text", "text": client._SYSTEM_PREFIX},
                        {"type": "text", "text": _SYSTEM, "cache_control": {"type": "ephemeral"}},
                    ])
                    with patch.object(llm._ConsumerLLMBase, "_credentials", return_value=credentials), \
                            patch.object(llm, "_token_store"), \
                            patch.object(llm, "configured_model", return_value="test-model"), \
                            patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send):
                        client._call("", "Say ok")
                    self.assertEqual(json.loads(captured[-1].body)["system"],
                                     [{"type": "text", "text": client._SYSTEM_PREFIX}])
                text = "\n".join(logs.output)
                self.assertIn(f"system_chars={len(expected_system)} content_chars={len(_MESSAGES[0]['content'])} "
                              f"http_body_bytes={len(body)}", text)
                self.assertIn(expected_usage, text)
                self.assertNotEqual(len(body), len(json.dumps(_MESSAGES).encode()))
                for secret in (*credentials.values(), "secret-key", _MESSAGES[0]["content"], _OUTPUT):
                    self.assertNotIn(secret, text)

    def test_anthropic_sdk_uses_actual_httpx_body_and_observed_usage(self):
        captured = []

        def send(request):
            captured.append(request)
            return httpx.Response(200, json={
                "id": "msg_test", "type": "message", "role": "assistant", "model": "test",
                "content": [{"type": "thinking", "thinking": "private", "signature": "sig"},
                            {"type": "text", "text": _OUTPUT}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 17, "output_tokens": 29},
            })

        default_client = llm.anthropic.DefaultHttpxClient
        with patch.dict(os.environ, {"ANTHROPIC_API_ENABLED": "true", "ANTHROPIC_API_KEY": "secret-key"}), \
                patch.object(llm.anthropic, "DefaultHttpxClient", side_effect=lambda **kwargs:
                             default_client(transport=httpx.MockTransport(send), **kwargs)), \
                self.assertLogs("llm_client", level="INFO") as logs:
            result = llm.AnthropicLLMClient().generate_code(_SYSTEM, "unused", _MESSAGES)
        self.assertEqual(result.encode(), _OUTPUT.encode())
        self.assertEqual(len(captured), 1)
        body = captured[0].content
        self.assertEqual(json.loads(body)["messages"], _MESSAGES)
        self.assertEqual(json.loads(body)["system"], [{"type": "text", "text": _SYSTEM, "cache_control": {"type": "ephemeral"}}])
        text = "\n".join(logs.output)
        self.assertIn(f"http_body_bytes={len(body)}", text)
        self.assertIn("'input_tokens': 17", text)
        self.assertNotIn("secret-key", text)

    def test_claude_consumer_joins_text_blocks_and_reports_textless_reply(self):
        thinking = {"type": "thinking", "thinking": "private", "signature": "sig"}
        client = llm.ClaudeConsumerClient()

        def call(data):
            with patch.object(llm._ConsumerLLMBase, "_credentials", return_value={"access_token": "t"}), \
                    patch.object(llm, "_token_store"), \
                    patch.object(llm, "configured_model", return_value="test-model"), \
                    patch("requests.adapters.HTTPAdapter.send", autospec=True,
                          side_effect=lambda adapter, request, **kwargs: _response(request, data)):
                return client._call(_SYSTEM, "prompt")

        self.assertEqual(call({"content": [thinking, {"type": "text", "text": "A"},
                                           {"type": "text", "text": "B"}]}), "AB")
        with self.assertRaises(RuntimeError) as raised:
            call({"content": [thinking], "stop_reason": "max_tokens"})
        self.assertIn("max_tokens", str(raised.exception))
        self.assertIn("thinking", str(raised.exception))

    def test_claude_consumer_continues_a_reply_cut_off_at_max_tokens(self):
        """max_tokens → one continuation from the last complete line; the cap bounds the requests."""
        marked = [{"role": "user", "content": f"stable head{llm.CACHE_BREAK}latest failure"}]

        def run(replies):
            captured = []

            def send(adapter, request, **kwargs):
                captured.append(json.loads(request.body))
                return _response(request, replies[min(len(captured), len(replies)) - 1])

            with patch.object(llm._ConsumerLLMBase, "_credentials", return_value={"access_token": "t"}), \
                    patch.object(llm, "_token_store"), \
                    patch.object(llm, "configured_model", return_value="test-model"), \
                    patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send), \
                    self.assertLogs("llm_client", level="INFO") as logs:
                text = llm.ClaudeConsumerClient().generate_code(_SYSTEM, "unused", marked)
            return text, captured, [line for line in logs.output if "output limit" in line or "cut off" in line]

        cut = {"content": [{"type": "text", "text": "### FILE: a.php\n```php\n<?php\n$x"}], "stop_reason": "max_tokens"}
        done = {"content": [{"type": "text", "text": "$x = 1;\n```\n"}], "stop_reason": "end_turn"}
        text, sent, lines = run([cut, done])
        self.assertEqual(text, "### FILE: a.php\n```php\n<?php\n$x = 1;\n```\n")
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1]["messages"][:1], sent[0]["messages"])
        self.assertEqual(sent[1]["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(sent[1]["messages"][1:], [
            {"role": "assistant", "content": "### FILE: a.php\n```php\n<?php\n"},
            {"role": "user", "content": llm._CONTINUE_PROMPT},
        ])
        self.assertEqual(sent[1]["system"], sent[0]["system"])
        self.assertEqual(len(lines), 1)
        self.assertIn("continuation 1/2", lines[0])

        text, sent, lines = run([cut])
        self.assertEqual(len(sent), 1 + llm._MAX_CONTINUATIONS)
        self.assertEqual(text, "### FILE: a.php\n```php\n<?php\n" * 3)
        self.assertEqual(len(lines), llm._MAX_CONTINUATIONS + 1)
        self.assertIn("WARNING", lines[-1])

    def test_openai_compatible_length_finish_is_continued(self):
        replies = iter([
            {"choices": [{"message": {"content": "one\ntw"}, "finish_reason": "length"}]},
            {"choices": [{"message": {"content": "two\n"}, "finish_reason": "stop"}]},
        ])
        captured = []

        def send(adapter, request, **kwargs):
            captured.append(json.loads(request.body))
            return _response(request, next(replies))

        with patch.dict(os.environ, {"DEEPSEEK_API_ENABLED": "true", "DEEPSEEK_API_KEY": "secret"}), \
                patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send):
            text = llm.DeepSeekLLMClient().generate_code(_SYSTEM, "unused", _MESSAGES)
        self.assertEqual(text, "one\ntwo\n")
        self.assertEqual(captured[1]["messages"][-2], {"role": "assistant", "content": "one\n"})

    CLOUDFLARE_ENV = {
        "CLOUDFLARE_API_ENABLED": "true", "CLOUDFLARE_API_KEY": "cf-secret", "CLOUDFLARE_ACCOUNT_ID": "acct-1",
        "CLOUDFLARE_GATEWAY_ID": "", "CLOUDFLARE_MODEL": "vendor/env-model", "CLOUDFLARE_TIMEOUT": "7",
    }

    def selected_model_call(self, cls, env, replies, store=None, method="generate_code", messages=None):
        """Call *cls* under *env* with canned chat-completions *replies*; → (client, result or error, sent requests)."""
        captured, answers = [], iter(replies)

        def send(adapter, request, **kwargs):
            captured.append((request, kwargs["timeout"]))
            return _response(request, next(answers))

        with patch.dict(os.environ, env), patch.object(llm, "_token_store", return_value=store or _model_store()), \
                patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send):
            client = cls()
            try:
                result = getattr(client, method)(_SYSTEM, "prompt", messages)
            except RuntimeError as exc:
                result = exc
        return client, result, captured

    ZAI_ENV = {"ZAI_API_ENABLED": "true", "ZAI_API_KEY": "zai-secret", "ZAI_MODEL": "vendor/env-model", "ZAI_TIMEOUT": "7"}

    def test_openrouter_cloudflare_and_zai_requests(self):
        """The exact request of each client; only Cloudflare names a gateway, and always."""
        done = {"choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}]}
        openrouter = {"OPENROUTER_API_ENABLED": "true", "OPENROUTER_API_KEY": "or-secret",
                      "OPENROUTER_MODEL": "vendor/env-model", "OPENROUTER_TIMEOUT": "7"}
        cloudflare_url = "https://api.cloudflare.com/client/v4/accounts/acct-1/ai/v1/chat/completions"
        for cls, env, url, token, gateway in (
            (llm.OpenRouterLLMClient, openrouter, "https://openrouter.ai/api/v1/chat/completions", "or-secret", None),
            (llm.CloudflareLLMClient, self.CLOUDFLARE_ENV, cloudflare_url, "cf-secret", "default"),
            (llm.CloudflareLLMClient, {**self.CLOUDFLARE_ENV, "CLOUDFLARE_GATEWAY_ID": "gateway-1"},
             cloudflare_url, "cf-secret", "gateway-1"),
            (llm.ZaiLLMClient, self.ZAI_ENV, "https://api.z.ai/api/paas/v4/chat/completions", "zai-secret", None),
        ):
            for method in ("generate_plan", "generate_code"):
                with self.subTest(provider=cls.name, gateway=gateway, method=method):
                    client, result, sent = self.selected_model_call(cls, env, [done], method=method)
                    self.assertEqual(result, "answer")
                    ((request, timeout),) = sent
                    self.assertEqual((request.method, request.url, timeout), ("POST", url, 7))
                    self.assertEqual(request.headers["Authorization"], f"Bearer {token}")
                    self.assertEqual(request.headers.get("cf-aig-gateway-id"), gateway)
                    self.assertEqual(request.body, json.dumps({
                        "model": "vendor/env-model",
                        "messages": [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": "prompt"}],
                        "max_tokens": llm._DEFAULT_MAX_TOKENS}).encode())
                    self.assertEqual(client.label, f"{cls.name} (platform API, model vendor/env-model)")

    def test_cloudflare_refuses_without_configuration_or_model(self):
        for change, message in (
            ({"CLOUDFLARE_API_ENABLED": "false"}, "CLOUDFLARE_API_ENABLED must be true"),
            ({"CLOUDFLARE_API_KEY": " "}, "CLOUDFLARE_API_KEY and CLOUDFLARE_ACCOUNT_ID set"),
            ({"CLOUDFLARE_ACCOUNT_ID": " "}, "CLOUDFLARE_API_KEY and CLOUDFLARE_ACCOUNT_ID set"),
            ({"CLOUDFLARE_MODEL": ""}, "No Cloudflare model selected"),
        ):
            with self.subTest(change=change):
                env = {**self.CLOUDFLARE_ENV, **change}
                client, result, sent = self.selected_model_call(llm.CloudflareLLMClient, env, [])
                self.assertIsInstance(result, RuntimeError)
                self.assertIn(message, str(result))
                self.assertEqual(sent, [])
                with patch.dict(os.environ, env):
                    self.assertEqual(client.available, "CLOUDFLARE_MODEL" in change)

    def test_cloudflare_selection_continuation_and_rejected_replies(self):
        store = _model_store()
        store.save_model("cloudflare", "@cf/vendor/model-b")
        client, result, sent = self.selected_model_call(llm.CloudflareLLMClient, self.CLOUDFLARE_ENV, [
            {"choices": [{"message": {"content": "one\ntw"}, "finish_reason": "length"}]},
            {"choices": [{"message": {"content": "two\n"}, "finish_reason": "stop"}]},
        ], store)
        self.assertEqual(result, "one\ntwo\n")
        self.assertEqual([json.loads(request.body)["model"] for request, _ in sent], ["@cf/vendor/model-b"] * 2)
        store.save_model("cloudflare", "vendor/model-a")
        self.assertEqual(client.model, "@cf/vendor/model-b")
        for reply, message in (
            ({"error": {"code": 429, "message": "quota"}}, "Cloudflare API error"),
            ({"success": False, "errors": [{"code": 1}]}, "Cloudflare returned an invalid completion"),
            ({"choices": [{"message": {"content": None}, "finish_reason": "stop"}]}, "no text output"),
            ({"choices": [{"message": {"content": "x"}, "finish_reason": "content_filter"}]}, "did not complete"),
        ):
            with self.subTest(message=message):
                _, result, _ = self.selected_model_call(llm.CloudflareLLMClient, self.CLOUDFLARE_ENV, [reply])
                self.assertIsInstance(result, RuntimeError)
                self.assertIn(message, str(result))

    GROQ_ENV = {"GROQ_API_ENABLED": "true", "GROQ_API_KEY": "gq-secret", "GROQ_MODEL": "vendor/env-model",
                "GROQ_TIMEOUT": "7"}

    def groq_calls(self, replies, lookups, models=("",), method="generate_code", env=None):
        """One GroqLLMClient called once per entry of *models* (a saved selection, "" = GROQ_MODEL).

        *replies* answer the POSTs and *lookups* the model GETs: a payload, (status, payload) or an exception.
        → (client, results or errors, sent POSTs, GET URLs, log text)."""
        posts, gets, replies, lookups = [], [], iter(replies), iter(lookups)
        store = _model_store()

        def send(adapter, request, **kwargs):
            if request.method == "POST":
                posts.append((request, kwargs["timeout"]))
                return _response(request, next(replies))
            gets.append(request)
            answer = next(lookups)
            if isinstance(answer, Exception):
                raise answer
            status, payload = answer if isinstance(answer, tuple) else (200, answer)
            return _response(request, payload, status)

        results = []
        with patch.dict(os.environ, env or self.GROQ_ENV), patch.object(llm, "_token_store", return_value=store), \
                patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send), \
                self.assertLogs(level="INFO") as logs:
            llm.logger.info("start")
            client = llm.GroqLLMClient()
            for model in models:
                if model:
                    store.save_model("groq", model)
                try:
                    results.append(getattr(client, method)(_SYSTEM, "prompt"))
                except RuntimeError as exc:
                    results.append(exc)
        for request in gets:
            self.assertEqual(request.headers["Authorization"], "Bearer gq-secret")
        text = "\n".join(logs.output)
        self.assertNotIn("gq-secret", text + "".join(map(str, results)))
        return client, results, posts, [request.url for request in gets], text

    @staticmethod
    def groq_reply(content, finish="stop"):
        return {"choices": [{"message": {"content": content, "reasoning": "private"}, "finish_reason": finish}]}

    def test_groq_request(self):
        for method in ("generate_plan", "generate_code"):
            with self.subTest(method=method):
                client, results, posts, gets, _ = self.groq_calls(
                    [self.groq_reply("answer")], [{"id": "vendor/env-model", "max_completion_tokens": 10**6}], method=method)
                self.assertEqual(results, ["answer"])
                ((request, timeout),) = posts
                self.assertEqual((request.url, timeout), ("https://api.groq.com/openai/v1/chat/completions", 7))
                self.assertEqual(request.headers["Authorization"], "Bearer gq-secret")
                self.assertEqual(json.loads(request.body), {
                    "model": "vendor/env-model", "max_completion_tokens": llm._DEFAULT_MAX_TOKENS,
                    "messages": [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": "prompt"}]})
                self.assertEqual(gets, ["https://api.groq.com/openai/v1/models/vendor/env-model"])
                self.assertEqual(client.label, "Groq (platform API, model vendor/env-model)")

    def test_groq_output_limit_is_the_models_own_and_looked_up_until_known(self):
        default = llm._DEFAULT_MAX_TOKENS
        for label, lookups, models, limits in (
            ("cached per model", [{"max_completion_tokens": 100}, {"max_completion_tokens": 200}],
             ("vendor/model-a", "vendor/model-a", "vendor/model-b", "vendor/model-a"), [100, 100, 200, 100]),
            ("HTTP error, then known", [(404, {}), {"max_completion_tokens": 100}], ("", "", ""), [default, 100, 100]),
            ("transport error", [requests.ConnectionError("gq-secret")], ("",), [default]),
            ("no usable value", [{}, {"max_completion_tokens": None}, {"max_completion_tokens": True},
                                 {"max_completion_tokens": 0}, []], ("",) * 5, [default] * 5),
        ):
            with self.subTest(label):
                _, results, posts, gets, log = self.groq_calls([self.groq_reply("answer")] * len(models), lookups, models)
                self.assertEqual(results, ["answer"] * len(models))
                self.assertEqual([json.loads(request.body)["max_completion_tokens"] for request, _ in posts], limits)
                self.assertEqual(len(gets), len(lookups))
                self.assertEqual(log.count("output limit of"), limits.count(default))

    def test_groq_leading_reasoning_never_reaches_the_caller(self):
        for content, expected in (
            ("<think>a\n</think>\n\n  indented\n", "  indented\n"),
            ("\n<think></think>answer </think>", "answer </think>"),
            ("code `<think>x</think>`\n", "code `<think>x</think>`\n"),
            ("<think>a</think>\n<think>kept</think>", "<think>kept</think>"),
            ("<think>never closed\nanswer?", None),
            ("<think>a</think>\n\n", None),
            (None, None),
        ):
            for finish in ("stop", "length"):
                if finish == "length" and expected is not None:
                    continue
                with self.subTest(content=content, finish=finish):
                    _, (result,), posts, _, _ = self.groq_calls([self.groq_reply(content, finish)], [{}])
                    self.assertEqual(len(posts), 1)
                    if expected is None:
                        self.assertIsInstance(result, RuntimeError)
                        self.assertIn("Groq returned no text output", str(result))
                    else:
                        self.assertEqual(result, expected)

    def test_groq_continues_a_cut_off_reply_without_its_reasoning(self):
        _, results, posts, gets, _ = self.groq_calls([
            self.groq_reply("<think>first</think>\n\none {\n  tw", "length"),
            self.groq_reply("<think>second</think>\n  two\n}\n"),
        ], [{"max_completion_tokens": 100}])
        self.assertEqual(results, ["one {\n  two\n}\n"])
        bodies = [json.loads(request.body) for request, _ in posts]
        self.assertEqual(bodies[1]["messages"][-2], {"role": "assistant", "content": "one {\n"})
        self.assertEqual([body["max_completion_tokens"] for body in bodies], [100, 100])
        self.assertEqual(len(gets), 1)

    def test_groq_refuses_without_configuration_or_model(self):
        for change, message in (({"GROQ_API_ENABLED": "false"}, "GROQ_API_ENABLED must be true"),
                                ({"GROQ_API_KEY": " "}, "GROQ_API_KEY set"),
                                ({"GROQ_MODEL": ""}, "No Groq model selected")):
            with self.subTest(change=change):
                _, (result,), posts, gets, _ = self.groq_calls([], [], env={**self.GROQ_ENV, **change})
                self.assertIsInstance(result, RuntimeError)
                self.assertIn(message, str(result))
                self.assertEqual((posts, gets), ([], []))

    def test_zai_rejects_replies_it_did_not_complete(self):
        def reply(finish, **message):
            return {"choices": [{"message": message, "finish_reason": finish}]}

        cut = reply("length", content="one\ntw", reasoning_content="private")
        for finish in ("sensitive", "network_error", "model_context_window_exceeded", "content_filter"):
            for replies in ([reply(finish, content="partial")], [cut, reply(finish, content="partial")]):
                with self.subTest(finish=finish, requests=len(replies)):
                    _, result, sent = self.selected_model_call(llm.ZaiLLMClient, self.ZAI_ENV, replies)
                    self.assertIsInstance(result, RuntimeError)
                    self.assertIn(f"Z.ai did not complete the response: {finish}", str(result))
                    self.assertEqual(len(sent), len(replies))
        _, result, sent = self.selected_model_call(
            llm.ZaiLLMClient, self.ZAI_ENV, [cut, reply("stop", content="two\n", reasoning_content="private")])
        self.assertEqual(result, "one\ntwo\n")
        self.assertNotIn(b"private", sent[1][0].body)
        for content in ("", None):
            _, result, _ = self.selected_model_call(
                llm.ZaiLLMClient, self.ZAI_ENV, [reply("length", content=content, reasoning_content="private")])
            self.assertIsInstance(result, RuntimeError)
            self.assertIn("Z.ai returned no text output", str(result))

    def test_zai_refuses_without_configuration_or_model(self):
        for change, message in (({"ZAI_API_ENABLED": "false"}, "ZAI_API_ENABLED must be true"),
                                ({"ZAI_API_KEY": " "}, "ZAI_API_KEY set"),
                                ({"ZAI_MODEL": ""}, "No Z.ai model selected")):
            with self.subTest(change=change):
                _, result, sent = self.selected_model_call(llm.ZaiLLMClient, {**self.ZAI_ENV, **change}, [])
                self.assertIsInstance(result, RuntimeError)
                self.assertIn(message, str(result))
                self.assertEqual(sent, [])

    OPENAI_ENV = {"OPENAI_API_ENABLED": "true", "OPENAI_API_KEY": "oa-secret", "OPENAI_MODEL": "vendor/env-model",
                  "OPENAI_TIMEOUT": "7"}

    @staticmethod
    def openai_reply(*parts, status="completed", reason=None, **fields):
        """A Responses object: a reasoning item, then one message whose *parts* are texts or content parts."""
        return {"status": status, "error": None, "incomplete_details": reason and {"reason": reason}, "output": [
            {"type": "reasoning", "summary": [], "content": [{"type": "reasoning_text", "text": "private"}]},
            {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": part} if isinstance(part, str) else part for part in parts]},
        ], **fields}

    def test_openai_request(self):
        system, user = {"role": "system", "content": _SYSTEM}, {"role": "user", "content": "prompt"}
        history = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}, user]
        for method in ("generate_plan", "generate_code"):
            for messages, expected in ((None, [system, user]), (history, [system, *history])):
                with self.subTest(method=method, history=bool(messages)):
                    client, result, sent = self.selected_model_call(
                        llm.OpenAILLMClient, self.OPENAI_ENV, [self.openai_reply("ans", "wer")], method=method,
                        messages=messages)
                    self.assertEqual(result, "answer")
                    ((request, timeout),) = sent
                    self.assertEqual((request.method, request.url, timeout),
                                     ("POST", "https://api.openai.com/v1/responses", 7))
                    self.assertEqual(request.headers["Authorization"], "Bearer oa-secret")
                    self.assertEqual(request.body, json.dumps({
                        "model": "vendor/env-model", "input": expected, "max_output_tokens": llm._DEFAULT_MAX_TOKENS,
                        "store": False}).encode())
                    self.assertEqual(client.label, "OpenAI (platform API, model vendor/env-model)")

    def test_openai_continues_only_a_reply_cut_off_at_the_output_limit(self):
        cut = self.openai_reply("one\ntw", status="incomplete", reason="max_output_tokens")
        _, result, sent = self.selected_model_call(
            llm.OpenAILLMClient, self.OPENAI_ENV, [cut, self.openai_reply("two\n")])
        self.assertEqual(result, "one\ntwo\n")
        self.assertEqual(json.loads(sent[1][0].body)["input"][-2:], [
            {"role": "assistant", "content": "one\n"}, {"role": "user", "content": llm._CONTINUE_PROMPT}])
        refusal = {"type": "refusal", "refusal": "no"}
        commentary_refusal = self.openai_reply("x")
        commentary_refusal["output"].insert(1, {"type": "message", "phase": "commentary", "content": [refusal]})
        for reply, message in (
            (self.openai_reply("x", status="failed"), "did not complete the response: failed"),
            (self.openai_reply("x", status="cancelled"), "did not complete the response: cancelled"),
            (self.openai_reply("x", status="in_progress"), "did not complete the response: in_progress"),
            (self.openai_reply("x", status="queued"), "did not complete the response: queued"),
            (self.openai_reply("x", status=None), "did not complete the response: None"),
            (self.openai_reply("x", status="incomplete", reason="content_filter"), "response: content_filter"),
            (self.openai_reply("x", status="incomplete", reason="max_messages"), "response: max_messages"),
            (self.openai_reply("x", status="incomplete"), "did not complete the response: incomplete"),
            (self.openai_reply("x", error={"code": "server_error"}), "OpenAI API error"),
            (self.openai_reply(refusal), "refused"),
            (self.openai_reply("x", refusal), "refused"),
            (commentary_refusal, "refused"),
            (self.openai_reply(" "), "no text output"),
            (self.openai_reply(status="incomplete", reason="max_output_tokens"), "no text output"),
        ):
            for replies in ([reply], [cut, reply]):
                with self.subTest(message=message, requests=len(replies)):
                    _, result, sent = self.selected_model_call(llm.OpenAILLMClient, self.OPENAI_ENV, replies)
                    self.assertIsInstance(result, RuntimeError)
                    self.assertIn(message, str(result))
                    self.assertEqual(len(sent), len(replies))

    def test_openai_leaves_commentary_out_and_records_cached_tokens(self):
        reply = self.openai_reply("answer", usage={
            "input_tokens": 10, "input_tokens_details": {"cached_tokens": 4}, "output_tokens": 5, "total_tokens": 15})
        reply["output"].insert(1, {"type": "message", "phase": "commentary",
                                   "content": [{"type": "output_text", "text": "Let me look."}]})
        with patch.object(llm.stats, "_emit") as emit, llm.stats.llm_request("code", object()):
            _, result, _ = self.selected_model_call(llm.OpenAILLMClient, self.OPENAI_ENV, [reply])
        self.assertEqual(result, "answer")
        self.assertEqual(emit.call_args.args[0]["tok"], [6, 4, 0, 5])

    def test_openai_refuses_without_configuration_or_model(self):
        for change, message in (({"OPENAI_API_ENABLED": "false"}, "OPENAI_API_ENABLED must be true"),
                                ({"OPENAI_API_KEY": " "}, "OPENAI_API_KEY set"),
                                ({"OPENAI_MODEL": ""}, "No OpenAI model selected")):
            with self.subTest(change=change):
                _, result, sent = self.selected_model_call(llm.OpenAILLMClient, {**self.OPENAI_ENV, **change}, [])
                self.assertIsInstance(result, RuntimeError)
                self.assertIn(message, str(result))
                self.assertEqual(sent, [])

    def test_keyed_platform_apis_end_the_cascade(self):
        with patch.dict(os.environ, {"NESTI_PROVIDER_PRIORITY": "", "LOCAL_LLM_ENABLED": "false",
                                     "HERMES3_LLM_ENABLED": "false"}), \
                patch.object(llm, "_token_store", return_value=_model_store()):
            chain = llm.LLMClient()
        self.assertEqual([p.provider_key for p in chain._planners], list(oauth.PRIORITY_PROVIDERS))
        self.assertEqual([p.provider_key for p in chain._coders][-5:],
                         ["anthropic", "cloudflare", "groq", "zai", "openai"])

    def test_codex_cache_affinity_is_stable_across_calls(self):
        """One client sends one session-id, equal to prompt_cache_key, on every request."""
        captured = []
        stream = b"data: " + json.dumps({"type": "response.output_text.delta", "delta": "ok"}).encode() + b"\n\n"

        def send(adapter, request, **kwargs):
            captured.append(request)
            return _response(request, stream, stream=True)

        client = llm.ChatGPTConsumerClient()
        with patch.object(llm._ConsumerLLMBase, "_credentials",
                          return_value={"access_token": "t", "account_id": "a"}), \
                patch.object(llm, "_token_store"), \
                patch.object(llm, "configured_model", return_value="test-model"), \
                patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send):
            client.generate_plan(_SYSTEM, "plan request")
            client.generate_code(_SYSTEM, "code request")
        keys = {(r.headers["session-id"], json.loads(r.body)["prompt_cache_key"]) for r in captured}
        self.assertEqual(len(captured), 2)
        self.assertEqual(len(keys), 1)
        session_id, cache_key = keys.pop()
        self.assertEqual(session_id, cache_key)

    def test_missing_usage_is_unavailable_and_never_inferred(self):
        payload = {"choices": [{"message": {"content": _OUTPUT}}]}
        with patch.dict(os.environ, {"DEEPSEEK_API_ENABLED": "true", "DEEPSEEK_API_KEY": "secret"}), \
                patch("requests.adapters.HTTPAdapter.send", autospec=True,
                      side_effect=lambda adapter, request, **kwargs: _response(request, payload)), \
                self.assertLogs("llm_client", level="INFO") as logs:
            result = llm.DeepSeekLLMClient().generate_code(_SYSTEM, "unused", _MESSAGES)
        self.assertEqual(result, _OUTPUT)
        self.assertIn("observed_tokens=unavailable", "\n".join(logs.output))
        with self.assertLogs("llm_client", level="INFO") as logs:
            llm._log_usage("test", {"prompt_tokens": "secret", "input_tokens": True,
                                    "output_tokens": -1, "arbitrary": "secret"})
        self.assertIn("observed_tokens=unavailable", "\n".join(logs.output))
        self.assertNotIn("secret", "\n".join(logs.output))

    def test_transport_failure_measures_prepared_request_without_fabricated_usage(self):
        captured = []

        def send(adapter, request, **kwargs):
            captured.append(request)
            raise requests.ConnectionError("offline", request=request)

        with patch.dict(os.environ, {"DEEPSEEK_API_ENABLED": "true", "DEEPSEEK_API_KEY": "secret"}), \
                patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send), \
                self.assertLogs("llm_client", level="INFO") as logs:
            with self.assertRaisesRegex(RuntimeError, "offline"):
                llm.DeepSeekLLMClient().generate_code(_SYSTEM, "unused", _MESSAGES)
        text = "\n".join(logs.output)
        self.assertIn(f"http_body_bytes={len(captured[0].body)}", text)
        self.assertIn("observed_tokens=unavailable", text)

    def test_fallback_forwards_same_compiled_context_and_keeps_response_bytes(self):
        """Both normal cascade and below-floor fallback reuse caller-owned context."""
        for method, floor in (("generate_plan", 0), ("generate_code", 0), ("generate_code", 1)):
            with self.subTest(method=method, floor=floor):
                seen = []

                class Provider:
                    available = True
                    caches_user_prefix = False
                    provider_key = ""
                    label = name = "offline test provider"

                    def __init__(self, fail):
                        self.fail = fail

                    def generate_plan(self, system, user, messages):
                        seen.append((system, user, messages, copy.deepcopy(messages)))
                        if self.fail:
                            raise RuntimeError("offline fallback")
                        return _OUTPUT

                    generate_code = generate_plan

                failed, successful = Provider(True), Provider(False)
                chain = llm.LLMClient.__new__(llm.LLMClient)
                providers = [successful, failed] if floor else [failed, successful]
                chain._planners = chain._coders = providers
                chain._min_coder_tier = floor
                chain._api_failed_coders = set()
                original = copy.deepcopy(_MESSAGES)
                with patch.object(llm, "telegram_notify"):
                    result = getattr(chain, method)(_SYSTEM, "unused", _MESSAGES)
                self.assertEqual(result.encode(), _OUTPUT.encode())
                self.assertEqual(len(seen), 2)
                self.assertEqual(_MESSAGES, original)
                for system, user, messages, snapshot in seen:
                    self.assertEqual((system, user), (_SYSTEM, "unused"))
                    self.assertIs(messages, _MESSAGES)
                    self.assertEqual(snapshot, original)

    def test_cache_break_splits_claude_user_prompt_and_is_stripped_for_others(self):
        bodies = []
        stream = b"data: " + json.dumps({"type": "response.output_text.delta", "delta": "ok"}).encode() + b"\n\n"

        def send(adapter, request, **kwargs):
            bodies.append(json.loads(request.body))
            if "anthropic" in request.url:
                return _response(request, {"error": "overloaded"}, status=529)
            return _response(request, stream, stream=True)

        chain = llm.LLMClient.__new__(llm.LLMClient)
        chain._planners = chain._coders = [llm.ClaudeConsumerClient(), llm.ChatGPTConsumerClient()]
        chain._min_coder_tier = 0
        chain._api_failed_coders = set()
        prompt = "STABLE" + llm.CACHE_BREAK + "VOLATILE"
        with patch.object(llm._ConsumerLLMBase, "_credentials",
                          return_value={"access_token": "t", "account_id": "a"}), \
                patch.object(llm, "_token_store"), \
                patch.object(llm, "configured_model", return_value="test-model"), \
                patch.object(llm, "telegram_notify"), \
                patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send):
            self.assertEqual(chain.generate_code(_SYSTEM, prompt), "ok")
        self.assertEqual(bodies[0]["messages"], [{"role": "user", "content": [
            {"type": "text", "text": "STABLE", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "VOLATILE"},
        ]}])
        self.assertEqual(bodies[1]["input"][0]["content"][0]["text"], "STABLEVOLATILE")
        self.assertNotIn(llm.CACHE_BREAK, json.dumps(bodies[1]))

    def test_consumer_model_selection_is_read_on_every_call(self):
        """A `nesti /provider model` change reaches the next request without a new client; reset returns to .env."""
        stream = b"data: " + json.dumps({"type": "response.output_text.delta", "delta": "ok"}).encode() + b"\n\n"
        env = {"NESTI_CLAUDE_CONSUMER_MODEL": "", "ANTHROPIC_MODEL": "env-claude", "NESTI_CHATGPT_MODEL": ""}
        for client, default in ((llm.ClaudeConsumerClient(), "env-claude"), (llm.ChatGPTConsumerClient(), "gpt-6.1-sol")):
            with self.subTest(provider=client.name):
                sent = []

                def send(adapter, request, **kwargs):
                    sent.append(json.loads(request.body)["model"])
                    if "anthropic" in request.url:
                        return _response(request, {"content": [{"type": "text", "text": "ok"}]})
                    return _response(request, stream, stream=True)

                store = _model_store()
                with patch.dict(os.environ, env), patch.object(llm, "_token_store", return_value=store), \
                        patch.object(llm._ConsumerLLMBase, "_credentials",
                                     return_value={"access_token": "t", "account_id": "a"}), \
                        patch("requests.adapters.HTTPAdapter.send", autospec=True, side_effect=send):
                    for model in ("model-a", "model-b", None):
                        if model:
                            store.save_model(client.provider_key, model)
                        else:
                            store.delete_model(client.provider_key)
                        self.assertEqual(client.generate_code(_SYSTEM, "prompt"), "ok")
                        self.assertEqual(client.model, model or default)
                self.assertEqual(sent, ["model-a", "model-b", default])

    def test_unreadable_model_selection_fails_closed_before_credentials(self):
        degraded = llm.TokenStore.__new__(llm.TokenStore)
        degraded._available = False
        broken = _model_store()
        broken._redis.get = Mock(side_effect=oauth.redis.ConnectionError("down"))
        for outage, store in (("degraded store", degraded), ("redis error", broken)):
            for client in (llm.ClaudeConsumerClient(), llm.ChatGPTConsumerClient()):
                with self.subTest(provider=client.name, outage=outage), \
                        patch.object(llm, "_token_store", return_value=store), \
                        patch.object(llm._ConsumerLLMBase, "_credentials") as credentials, \
                        patch("requests.adapters.HTTPAdapter.send", autospec=True) as send:
                    with self.assertRaisesRegex(RuntimeError, "Cannot read model selection"):
                        client.generate_code(_SYSTEM, "prompt")
                    credentials.assert_not_called()
                    send.assert_not_called()


FAKE_AGY = REPO / "tests" / "fixtures" / "fake_agy.py"


class AgyAcpClientTests(unittest.TestCase):
    """AntigravityConsumerClient against a fake `agy acp` agent (tests/fixtures/fake_agy.py)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "agy.log"
        agy = Path(tmp.name) / "agy"
        agy.write_text("#!/bin/sh\nexec %s %s \"$@\"\n" % (shlex.quote(sys.executable), shlex.quote(str(FAKE_AGY))))
        agy.chmod(0o755)
        self.agy = str(agy)
        self.client = None
        self.store = _model_store()
        self.settings = Path(tmp.name) / "antigravity-cli" / "settings.json"
        settings_patch = patch.object(oauth, "AGY_SETTINGS_PATH", str(self.settings))
        settings_patch.start()
        self.addCleanup(settings_patch.stop)

    def call(self, mode, model="", timeout=None):
        env = {"FAKE_AGY_MODE": mode, "FAKE_AGY_LOG": str(self.log), "NESTI_ANTIGRAVITY_MODEL": model}
        with patch.dict(os.environ, env), patch.object(llm, "agy_binary", return_value=self.agy), \
                patch.object(llm, "_token_store", return_value=self.store):
            self.client = llm.AntigravityConsumerClient()
            if timeout is not None:
                self.client.timeout = timeout
            return self.client.generate_code(_SYSTEM, "UNUSED fallback prompt", _MESSAGES)

    def received(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_reply_is_the_joined_message_chunks_from_an_empty_temp_dir(self):
        self.assertEqual(self.call("ok"), "Hello from agy")
        start, *messages = self.received()
        self.assertEqual(start["argv"], ["acp"])
        self.assertFalse(os.path.exists(start["cwd"]), "the temporary working directory is removed")
        self.assertEqual([m["method"] for m in messages], ["initialize", "session/new", "session/prompt"])
        self.assertEqual(os.path.realpath(messages[1]["params"]["cwd"]), os.path.realpath(start["cwd"]))
        prompt = messages[2]["params"]["prompt"][0]["text"]
        for part in (llm.AntigravityConsumerClient._TEXT_ONLY, _SYSTEM, _MESSAGES[0]["content"]):
            self.assertIn(part, prompt)
        self.assertNotIn("UNUSED fallback prompt", prompt)
        self.assertEqual(self.client.model, "gemini-4-hydrogen-high")

    def test_permission_is_rejected_and_other_client_methods_refused(self):
        self.assertEqual(self.call("permission"), "Hello from agy")
        replies = {m["id"]: m for m in self.received()[1:] if "method" not in m}
        self.assertEqual(replies["p1"]["result"], {"outcome": {"outcome": "selected", "optionId": "deny"}})
        self.assertEqual(replies["f1"]["error"]["code"], -32601)

    def test_warning_only_reply_raises(self):
        with self.assertRaisesRegex(RuntimeError, "valid license"):
            self.call("warning")

    def test_model_choice_is_set_and_an_unknown_id_names_the_available_ones(self):
        self.assertEqual(self.call("ok", model="gemini-4-hydrogen-low"), "Hello from agy")
        self.assertEqual(self.client.model, "gemini-4-hydrogen-low")
        self.log.unlink()
        with self.assertRaises(RuntimeError) as raised:
            self.call("ok", model="bogus-model")
        self.assertIn("bogus-model", str(raised.exception))
        self.assertIn("from NESTI_ANTIGRAVITY_MODEL", str(raised.exception))
        self.assertIn("gemini-4-hydrogen-high, gemini-4-hydrogen-low", str(raised.exception))
        self.assertNotIn("session/prompt", [m.get("method") for m in self.received()])

    def test_cli_selection_wins_per_call_and_a_rejection_names_it(self):
        self.store.save_model("antigravity", "gemini-4-hydrogen-low")
        self.assertEqual(self.call("ok", model="gemini-4-hydrogen-high"), "Hello from agy")
        set_model = [m for m in self.received() if m.get("method") == "session/set_model"]
        self.assertEqual([m["params"]["modelId"] for m in set_model], ["gemini-4-hydrogen-low"])
        self.assertEqual(self.client.model, "gemini-4-hydrogen-low")
        self.store.save_model("antigravity", "bogus-model")
        with self.assertRaisesRegex(RuntimeError, "'bogus-model' from 'nesti /provider model antigravity'"):
            self.call("ok", model="gemini-4-hydrogen-high")

    def test_unreadable_selection_never_starts_agy(self):
        self.store._available = False
        with self.assertRaisesRegex(RuntimeError, "Cannot read model selection"):
            self.call("ok")
        self.assertFalse(self.log.exists())

    def test_signed_out_agy_raises_with_the_login_hint(self):
        with self.assertRaisesRegex(RuntimeError, "nesti /provider login antigravity"):
            self.call("auth")

    def test_timeout_kills_the_agent(self):
        started = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "did not answer within 1s"):
            self.call("hang", timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        with self.assertRaises(ProcessLookupError):
            os.kill(self.received()[0]["pid"], 0)

    def test_agy_settings_get_strict_tool_permission_and_keep_other_keys(self):
        self.settings.parent.mkdir()
        self.settings.write_text(json.dumps({"colorScheme": "tokyo night", "toolPermission": "request-review"}))
        self.assertEqual(self.call("ok"), "Hello from agy")
        self.assertEqual(json.loads(self.settings.read_text()),
                         {"colorScheme": "tokyo night", "toolPermission": "strict"})
        self.settings.write_text("{broken")
        with self.assertRaisesRegex(RuntimeError, "cannot read agy settings"):
            self.call("ok")
        self.assertEqual(self.settings.read_text(), "{broken")


if __name__ == "__main__":
    unittest.main()
