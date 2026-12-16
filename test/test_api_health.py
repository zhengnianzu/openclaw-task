"""用模拟时钟验证模型探测、重试和进度日志，不访问外部服务。"""

import asyncio
import json
import os
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from src import api_health
from src import claudecode_client as cc
from src import openclaw_client as oc


class ApiRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0

        async def advance(seconds):
            self.now += seconds

        clock = Mock(monotonic=lambda: self.now)
        self.enterContext(patch.object(api_health, "time", clock))
        self.enterContext(patch.object(cc, "time", clock))
        self.enterContext(patch.object(asyncio, "sleep", advance))
        self.enterContext(patch.object(Path, "home", return_value=Path.home()))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.settings = self.enterContext(patch.object(Path, "read_text", return_value=json.dumps({
            "env": {"ANTHROPIC_BASE_URL": "https://model.test/v1/",
                    "ANTHROPIC_AUTH_TOKEN": "test-token", "ANTHROPIC_MODEL": "test-model"},
        })))
        client_cls = self.enterContext(patch.object(httpx, "AsyncClient"))
        self.post = client_cls.return_value.__aenter__.return_value.post = AsyncMock()
        self.ready = httpx.Response(200, json={"type": "message", "content": [{"text": "OK"}]})
        client = cc.ClaudecodeClient()
        self.agent = client.get_agent("main", "session")
        self.agent.execute = AsyncMock()
        self.execute = cc.make_claudecode_execute_with_retry(client)
        self.failed = cc.ExecutionResult(success=False, error_message="API Error: 503 unavailable")
        self.done = cc.ExecutionResult(content="done")

    async def test_sdk_status_or_cli_text_survives_error_type(self):
        for status in (429, None):
            async def messages():
                yield cc.AssistantMessage(content=[], model="m", error="rate_limit")
                yield cc.ResultMessage(
                    subtype="success", duration_ms=1, duration_api_ms=1, is_error=True,
                    num_turns=1, session_id="s", api_error_status=status, result=None if status else "API Error: 429",
                )

            sdk = Mock(query=AsyncMock(), receive_response=messages)
            self.agent._ensure_connected = AsyncMock(return_value=sdk)
            failure = await cc.ClaudecodeAgent.execute(self.agent, "query")
            self.assertEqual(api_health.api_error_status(failure), 429)
            self.agent.execute.side_effect = [failure, self.done]
            self.post.return_value = self.ready
            await self.execute(self.agent, "query", None)
        self.assertEqual(self.post.await_count, 2)

    def test_only_http_errors_above_400_trigger_recovery(self):
        check = api_health.api_error_status
        self.assertIsNone(check("HTTP 503", status_code=400))
        for message in ("billing_error", "connection refused", "processed 503 files", "exit code: 501", "timeout: 600"):
            self.assertIsNone(check(message))
        for status in (399, 400, 401, 413, 422, 429, 503):
            expected = status if status > 400 else None
            self.assertEqual(check("", status), expected)
            for prefix in ("API Error: ", "HTTP ", "status code: ", "Error code: ", "LLM request failed: "):
                self.assertEqual(check(f"{prefix}{status}"), expected)

    def test_cli_uses_default_retries(self):
        client = cc.ClaudecodeClient()
        client.register_agent_defaults("main", env={"ANTHROPIC_MODEL": "test-model"})
        agent = cc.make_claudecode_get_agent(client)("main", "session")
        self.assertNotIn("CLAUDE_CODE_MAX_RETRIES", agent._build_options().env)
        self.assertEqual(agent._build_options().env["ANTHROPIC_MODEL"], "test-model")
        self.assertNotIn("CLAUDE_CODE_MAX_RETRIES", client.get_agent("evaluator", "eval")._build_options().env)

    async def test_probe_and_resend(self):
        self.agent.execute.side_effect = [self.failed, self.done]
        invalid = [
            {"error": "busy"}, {"content": []}, {"content": [{}]}, {"content": [{"text": " "}]},
            {"content": [{"type": "error", "text": "busy"}]}, {"status": "failed", "content": [{"text": "x"}]},
        ]
        self.post.side_effect = [
            httpx.ConnectError("offline"), httpx.Response(429), httpx.Response(200, text="not json"),
            *(httpx.Response(200, json=item) for item in invalid), self.ready,
        ]
        with self.assertLogs("harness_automation", "INFO") as logs:
            result, _ = await self.execute(self.agent, "private request", None)
        output = "\n".join(logs.output)
        self.assertIn("轮询 10 次，等待 600.0 秒，HTTP 200", output)
        self.assertIn("重新发起原任务请求，模型=test-model，agent=main，session=session", output)
        self.assertEqual(output.count("[Q] private request"), 1)
        self.assertIn("原任务请求成功", output)
        self.assertNotIn("test-token", output)
        self.assertIs(result, self.done)
        self.assertEqual(self.agent.execute.await_count, 2)
        self.agent.execute.assert_awaited_with("private request", options=None)
        args, kwargs = self.post.await_args
        self.assertEqual(args[0], "https://model.test/v1/messages")
        self.assertEqual(kwargs["headers"]["X-OpenClaw-Health-Probe"], "1")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token")
        self.assertEqual(kwargs["json"]["model"], "test-model")
        self.assertNotIn("private request", json.dumps(kwargs["json"]))

    async def test_normal_retry_limits_and_missing_config(self):
        invalid = cc.ExecutionResult(success=False, error_message="API Error: 400")
        self.agent.execute.side_effect = [self.done, invalid, self.done, self.failed, self.done]
        for n in range(3):
            if n == 2:
                self.settings.assert_not_called()
                self.settings.return_value = "{}"
            result, _ = await self.execute(self.agent, "query", None)
            self.assertIs(result, self.done)
            self.assertEqual(self.now, n * cc.EXECUTION_RETRY_WAIT_SECONDS)

        self.agent.execute.reset_mock(side_effect=True)
        self.agent.execute.return_value = cc.ExecutionResult(success=False, error_message="empty content")
        with self.assertRaisesRegex(cc.ClaudecodeError, "empty content"):
            await self.execute(self.agent, "query", None)
        self.assertEqual(self.agent.execute.await_count, cc.EXECUTION_MAX_ATTEMPTS)
        self.post.assert_not_awaited()

    async def test_api_failures_do_not_consume_normal_retries(self):
        errors = [httpx.HTTPStatusError("busy", request=httpx.Request("POST", "https://model.test"),
                                       response=httpx.Response(503)), RuntimeError("API Error: 429, api_key=private")]
        errors.extend(cc.ExecutionResult(success=False, error_message=f"HTTP {n}") for n in (401, 403, 413, 422))
        self.agent.execute.side_effect = [*errors, self.done]
        self.post.return_value = self.ready
        with self.assertLogs("harness_automation", level="INFO") as logs:
            result, _ = await self.execute(self.agent, "query", None)
        self.assertIs(result, self.done)
        self.assertEqual(self.post.await_count, len(errors))
        self.assertEqual(self.now, 60 * len(errors))
        self.assertNotIn("api_key=private", str(logs.output))
        for code in (429, 503):
            self.assertIn(f"错误=HTTP {code}", str(logs.output))

    async def test_recovery_after_six_hours_with_increasing_log_intervals(self):
        self.agent.execute.side_effect = [self.failed, self.done]
        self.post.side_effect = [httpx.ReadTimeout("timeout")] * 5 + [httpx.Response(503)] * 356 + [self.ready]
        with self.assertLogs("harness_automation", level="INFO") as logs:
            result, _ = await self.execute(self.agent, "query", None)
        progress = [r for r in logs.records if "仍未恢复" in r.msg]
        self.assertEqual([r.args[1] for r in progress], [5, 15, 30, 50, 75, *range(105, 362, 30)])
        self.assertIn("ReadTimeout", progress[0].getMessage())
        self.assertIn("HTTP 503", progress[-1].getMessage())
        self.assertIs(result, self.done)
        self.assertEqual(self.now, 362 * 60)
        self.assertEqual(self.agent.execute.await_count, 2)

    async def test_agent_override_and_cancel(self):
        self.agent._model = "other"
        self.agent._env = {"ANTHROPIC_BASE_URL": "https://other.test", "ANTHROPIC_API_KEY": "key"}
        self.agent.execute.return_value = self.failed
        self.post.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.execute(self.agent, "query", None)
        self.settings.assert_not_called()
        args, kwargs = self.post.await_args
        self.assertEqual(args[0], "https://other.test/v1/messages")
        self.assertEqual(kwargs["json"]["model"], "other")
        self.assertEqual(kwargs["headers"]["x-api-key"], "key")
        self.assertNotIn("Authorization", kwargs["headers"])

    def openclaw_agent(self, failures, history=None):
        client = Mock()
        client.gateway.ensure_connected = AsyncMock()
        client.gateway.chat_history = AsyncMock(return_value=[], side_effect=history)
        agent = Mock(agent_id="worker", session_name="s", _client=client)
        agent.execute = AsyncMock(side_effect=[*failures, oc.ExecutionResult(success=True, content="done")])
        self.post.reset_mock()
        return agent, oc.make_openclaw_execute_with_retry(client)

    async def test_openclaw_recovers_current_agent_in_both_config_formats(self):
        entry = {"id": "worker", "model": {"primary": "other/org/model"}}
        providers = {
            "local": {"baseUrl": "https://unused.test", "apiKey": "unused", "api": "anthropic-messages"},
            "other": {"baseUrl": "https://other.test/v1", "apiKey": "other-key", "api": "openai-completions",
                      "models": [{"id": "first"}, {"id": "org/model"}]},
        }
        self.post.return_value = httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
        for agents in ({"list": [{"id": "main"}, entry]}, {"entries": {"worker": entry}}):
            self.settings.return_value = json.dumps({"agents": agents, "models": {"providers": providers}})
            agent, execute = self.openclaw_agent([
                oc.AgentExecutionError("LLM request failed: 429"), oc.AgentExecutionError("busy", status_code=503),
                oc.AgentExecutionError("HTTP 401"),
            ])
            result, incomplete = await execute(agent, "query", None)
            self.assertEqual(result.content, "done")
            self.assertFalse(incomplete)
            self.assertEqual([c.args[0] for c in agent.execute.await_args_list], ["query"] * 4)
            self.assertEqual(self.post.await_count, 3)
            args, kwargs = self.post.await_args
            self.assertEqual(args[0], "https://other.test/v1/chat/completions")
            self.assertEqual(kwargs["json"]["model"], "org/model")
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer other-key")
            self.assertEqual(agent._client.gateway.chat_history.await_count, 4)

    async def test_openclaw_waits_without_status_and_retries_original_query(self):
        self.settings.return_value = json.dumps({
            "agents": {"defaults": {"model": {"primary": "local/m"}}},
            "models": {"providers": {"local": {"baseUrl": "https://model.test", "apiKey": "k",
                                               "api": "anthropic-messages"}}},
        })
        # 网关返回 401 时，OpenClaw SDK 可能只抛出这句错误。
        message = "Agent 'worker': LLM request failed."
        agent, execute = self.openclaw_agent([oc.AgentExecutionError(message)])
        self.post.side_effect = [httpx.Response(401), self.ready]
        result, incomplete = await execute(agent, "query", None)
        self.assertEqual(result.content, "done")
        self.assertFalse(incomplete)
        self.assertEqual([c.args[0] for c in agent.execute.await_args_list], ["query", "query"])
        self.assertEqual(self.post.await_count, 2)
        self.assertEqual(self.now, 2 * api_health.POLL_INTERVAL_SECONDS)
        # 明确的 400 优先，不能被无状态码兜底规则覆盖。
        error = oc.AgentExecutionError(message, status_code=400)
        self.assertIsNone(await api_health.wait_for_api_if_needed("openclaw", agent, error))

    async def test_openclaw_empty_reply_and_disconnect_keep_history_fallback(self):
        error = {"role": "assistant", "stopReason": "error", "errorMessage": "HTTP 429"}
        reply = {"role": "assistant", "content": "done"}
        empty = oc.ExecutionResult(success=False, content="", stop_reason="error",
                                   error_message="Agent completed with no response")
        cases = [
            (empty, [OSError(), [error], [error, reply]]),
            (empty, [[], [error], [error, reply]]),
            (oc.GatewayError("disconnected"), [[], [reply]]),
        ]
        for failure, history in cases:
            with self.subTest(history=history):
                agent, execute = self.openclaw_agent([failure], history)
                result, incomplete = await execute(agent, "query", None)
                self.assertEqual(result.content, "done")
                self.assertTrue(incomplete)
                agent.execute.assert_awaited_once()
                self.settings.assert_not_called()
                self.post.assert_not_awaited()

    async def test_openclaw_400_and_terminal_error_do_not_resend(self):
        agent, execute = self.openclaw_agent([
            oc.AgentExecutionError("HTTP 400"), oc.AgentExecutionError(oc.AUTO_COMPACTION_UNRECOVERABLE_MARKER, status_code=503),
        ])
        with self.assertRaises(oc.AgentExecutionError):
            await execute(agent, "query", None)
        with self.assertRaisesRegex(RuntimeError, oc.AUTO_COMPACTION_UNRECOVERABLE_MARKER):
            await execute(agent, "query", None)
        self.assertEqual(agent.execute.await_count, 2)
        self.settings.assert_not_called()
        self.post.assert_not_awaited()

    async def test_openai_protocols(self):
        cases = [
            ("openai-completions", "chat/completions", "choices", {"message": {"content": ""}}, {"message": {"content": "OK"}}),
            ("openai-responses", "responses", "output", {"type": "reasoning"}, {"content": [{"text": "OK"}]}),
        ]
        for api, path, field, empty, valid in cases:
            config = api_health.ModelConnection("https://other.test/v1", "k", "m", api)
            self.post.side_effect = [httpx.Response(200, json={field: [item]}) for item in (empty, valid)]
            self.post.reset_mock()
            await api_health.wait_for_api(config)
            self.assertEqual(self.post.await_count, 2)
            args, kwargs = self.post.await_args
            self.assertEqual(args[0], "https://other.test/v1/" + path)
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer k")
            self.assertEqual(kwargs["headers"]["X-OpenClaw-Health-Probe"], "1")
            self.assertIn("input" if field == "output" else "messages", kwargs["json"])


class GatewayProbeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        proxy_dir = str(Path(__file__).resolve().parents[1] / "llm_proxy_lite")
        with patch.object(sys, "path", [proxy_dir, *sys.path]), patch.dict(os.environ):
            from llm_proxy_lite import app as gateway

        listeners = {("test", 8080): ("mock", "https://upstream.test")}
        self.enterContext(patch.object(gateway.app.state, "listeners", listeners, create=True))
        self.enterContext(patch.object(gateway, "_append_index"))
        self.enterContext(patch.object(gateway, "BAN_STREAM", False))
        self.enterContext(patch.object(asyncio, "sleep"))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway.app), base_url="http://test:8080",
        ))
        upstream = self.enterContext(patch.object(httpx, "AsyncClient"))
        self.upstream = upstream.return_value.__aenter__.return_value
        self.paths = ("/v1/messages", "/v1/chat/completions", "/v1/responses")

    async def test_gateway_only_retries_normal_requests(self):
        for path in self.paths:
            for probe, statuses in [(True, [401]), (False, [401, 200]), (False, [401] * 3)]:
                with self.subTest(path=path, statuses=statuses):
                    self.upstream.post = AsyncMock(side_effect=[httpx.Response(s, json={}) for s in statuses])
                    headers = {"X-OpenClaw-Health-Probe": "1"} if probe else {}
                    response = await self.client.post(path, json={"model": "m"}, headers=headers)
                    self.assertEqual(response.status_code, statuses[-1])
                    self.assertEqual(self.upstream.post.await_count, len(statuses))

    async def test_stream_preserves_http_status_and_success_body(self):
        success = b'data: {"type":"message_start"}\n\ndata: [DONE]\n\n'
        for path in self.paths:
            for statuses in ([503], [429] * 3, [429, 200]):
                with self.subTest(path=path, statuses=statuses):
                    pending = iter(statuses)

                    @asynccontextmanager
                    async def stream(*args, **kwargs):
                        status = next(pending)
                        yield httpx.Response(status, content=success if status == 200 else b"busy")

                    self.upstream.stream = Mock(side_effect=stream)
                    response = await self.client.post(path, json={"model": "m", "stream": True})
                    self.assertEqual(response.status_code, statuses[-1])
                    self.assertEqual(response.content, success if statuses[-1] == 200 else b"busy")
                    self.assertEqual(self.upstream.stream.call_count, len(statuses))
