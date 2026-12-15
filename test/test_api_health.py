"""用模拟时钟验证模型探测、重试和等待上限，不访问外部服务。"""

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from src import api_health
from src import claudecode_client as cc
from src.config import AgentModelConfig


class ApiRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0

        async def advance(seconds):
            self.now += seconds

        clock = Mock(monotonic=lambda: self.now)
        self.enterContext(patch.object(api_health, "time", clock))
        self.enterContext(patch.object(cc, "time", clock))
        self.enterContext(patch.object(asyncio, "sleep", advance))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.settings = self.enterContext(patch.object(Path, "read_text", return_value=json.dumps({
            "env": {"ANTHROPIC_BASE_URL": "https://model.test/v1/",
                    "ANTHROPIC_AUTH_TOKEN": "test-token", "ANTHROPIC_MODEL": "test-model"},
        })))
        self.post = AsyncMock()
        client_cls = self.enterContext(patch.object(httpx, "AsyncClient"))
        client_cls.return_value.__aenter__.return_value.post = self.post
        self.ready = httpx.Response(200, json={"type": "message", "content": [{"text": "OK"}]})
        client = cc.ClaudecodeClient()
        self.agent = client.get_agent("main", "session")
        self.agent.execute = AsyncMock()
        self.execute = cc.make_claudecode_execute_with_retry(client)
        self.failed = cc.ExecutionResult(success=False, error_message="API Error: 503 unavailable")
        self.done = cc.ExecutionResult(content="done")

    async def test_sdk_status_precedes_error_type(self):
        async def messages():
            yield cc.AssistantMessage(content=[], model="m", error="invalid_request")
            yield cc.ResultMessage(
                subtype="success", duration_ms=1, duration_api_ms=1, is_error=True,
                num_turns=1, session_id="s", api_error_status=429,
            )

        sdk = Mock(query=AsyncMock(), receive_response=messages)
        self.agent._ensure_connected = AsyncMock(return_value=sdk)
        failure = await cc.ClaudecodeAgent.execute(self.agent, "query")
        self.assertEqual(failure.api_error_type, "invalid_request")
        self.agent.execute.side_effect = [failure, self.done]
        self.post.return_value = self.ready
        await self.execute(self.agent, "query", None)
        self.post.assert_awaited_once()

    def test_api_error_priority(self):
        check = api_health.is_api_error
        self.assertFalse(check("HTTP 503", status_code=400, error_type="server_error"))
        self.assertTrue(check("invalid_request", error_type="billing_error"))
        self.assertFalse(check("HTTP 503", error_type="invalid_request"))
        self.assertTrue(check("HTTP 503", error_type="unknown"))
        self.assertTrue(check("connection refused"))

    def test_text_status_matches_structured_status(self):
        for status in (400, 401, 413, 422, 429, 503):
            for prefix in ("API Error: ", "HTTP ", "status code: "):
                with self.subTest(status=status, prefix=prefix):
                    self.assertEqual(
                        api_health.is_api_error(f"{prefix}{status}"),
                        api_health.is_api_error("", status_code=status),
                    )

    def test_cli_retries_disabled_only_for_main_tasks(self):
        client = cc.ClaudecodeClient()
        client.register_agent_defaults("main", env={"ANTHROPIC_MODEL": "test-model"})
        agent = cc.make_claudecode_get_agent(client)("main", "session")
        self.assertEqual(agent._build_options().env["CLAUDE_CODE_MAX_RETRIES"], "0")
        self.assertEqual(agent._build_options().env["ANTHROPIC_MODEL"], "test-model")
        self.assertNotIn("CLAUDE_CODE_MAX_RETRIES", client.get_agent("evaluator", "eval")._build_options().env)

    async def test_failed_or_placeholder_output_keeps_polling(self):
        self.post.side_effect = [
            httpx.Response(200, json={"content": [{}]}),
            httpx.Response(200, json={"content": [{"type": "error", "text": "unavailable"}]}),
            httpx.Response(200, json={"status": "failed", "content": [{"text": "failed"}]}),
            self.ready,
        ]
        config = AgentModelConfig(api="anthropic-messages", model="m", base_url="https://model.test")
        self.assertTrue(await api_health.wait_for_api(config, deadline=300))
        self.assertEqual(self.post.await_count, 4)

    async def test_probe_only_after_failure_then_retry(self):
        self.agent.execute.side_effect = [self.failed, self.done]
        self.post.side_effect = [
            httpx.ConnectError("offline"), httpx.Response(429), httpx.Response(200, text="not json"),
            httpx.Response(200, json={"error": "busy"}), httpx.Response(200, json={"content": []}),
            self.ready,
        ]
        with self.assertLogs("harness_automation", level="INFO") as logs:
            result, _ = await self.execute(self.agent, "private request", None)
        self.assertIn("轮询 6 次，等待 360.0 秒，HTTP 200", logs.output[-4])
        self.assertIn("重新发起原任务请求，模型=test-model，agent=main，session=session", logs.output[-3])
        self.assertEqual(logs.records[-2].getMessage(), "[Q] private request")
        self.assertIn("原任务请求成功", logs.output[-1])
        self.assertEqual(str(logs.output).count("private request"), 1)
        self.assertNotIn("test-token", str(logs.output))
        self.assertIs(result, self.done)
        self.assertEqual(self.now, 6 * 60)
        self.assertEqual(self.agent.execute.await_count, 2)
        self.agent.execute.assert_awaited_with("private request", options=None)
        args, kwargs = self.post.await_args
        self.assertEqual(args[0], "https://model.test/v1/messages")
        self.assertEqual(kwargs["headers"]["X-OpenClaw-Health-Probe"], "1")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token")
        self.assertEqual(kwargs["json"]["model"], "test-model")
        self.assertNotIn("private request", json.dumps(kwargs["json"]))

    async def test_normal_and_non_api_errors_keep_original_behavior(self):
        invalid = cc.ExecutionResult(success=False, error_message="API Error: 400 invalid_request")
        self.agent.execute.side_effect = [self.done, invalid, self.done]
        await self.execute(self.agent, "first", None)
        self.assertEqual(self.now, 0)
        await self.execute(self.agent, "second", None)
        self.assertEqual(self.now, 60)
        self.settings.assert_not_called()
        self.post.assert_not_awaited()

    async def test_service_errors_do_not_consume_normal_attempts(self):
        errors = [
            "API Error: 401", "HTTP 403", "billing_error", "API Error: Rate limit exceeded",
            "ClaudeSDKError: API Error: Request timed out", "model_not_found", "server_error",
            "API Error: 400 invalid_request_error: Your credit balance is too low",
        ]
        self.agent.execute.side_effect = [
            cc.ExecutionResult(success=False, error_message=error) for error in errors
        ] + [self.done]
        self.post.return_value = self.ready
        result, _ = await self.execute(self.agent, "query", None)
        self.assertIs(result, self.done)
        self.assertEqual(self.post.await_count, len(errors))
        self.assertEqual(self.now, 60 * len(errors))

    async def test_non_api_errors_still_have_attempt_limit(self):
        self.agent.execute.return_value = cc.ExecutionResult(success=False, error_message="empty content")
        with self.assertRaisesRegex(cc.ClaudecodeError, "empty content"):
            await self.execute(self.agent, "query", None)
        self.assertEqual(self.agent.execute.await_count, cc.EXECUTION_MAX_ATTEMPTS)
        self.post.assert_not_awaited()

    async def test_shared_deadline(self):
        self.agent.execute.side_effect = [self.failed, self.failed]
        self.post.side_effect = [self.ready] + [httpx.Response(503)] * 360
        with self.assertLogs("harness_automation", level="INFO") as logs:
            with self.assertRaisesRegex(cc.ClaudecodeError, "等待恢复超时"):
                await self.execute(self.agent, "query", None)
        self.assertIn("模型 API 等待超时", logs.output[-1])
        self.assertNotIn("原任务请求成功", str(logs.output))
        self.assertEqual(self.now, 6 * 3600)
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

    async def test_openai_protocols(self):
        for api, path, field in [("openai-completions", "chat/completions", "choices"),
                                 ("openai-responses", "responses", "output")]:
            with self.subTest(api=api):
                config = AgentModelConfig(api=api, model="m", api_key="k", base_url="https://other.test/v1")
                self.post.return_value = httpx.Response(200, json={field: [{"text": "OK"}]})
                self.assertTrue(await api_health.wait_for_api(config, deadline=self.now + 120))
                args, kwargs = self.post.await_args
                self.assertEqual(args[0], "https://other.test/v1/" + path)
                self.assertEqual(kwargs["headers"]["Authorization"], "Bearer k")
                self.assertEqual(kwargs["headers"]["X-OpenClaw-Health-Probe"], "1")
                self.assertIn("input" if field == "output" else "messages", kwargs["json"])


class GatewayProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_only_retries_normal_requests(self):
        # 走实际网关路由，模拟上游第一次鉴权失败、第二次恢复。
        proxy_dir = str(Path(__file__).resolve().parents[1] / "llm_proxy_lite")
        with patch.object(sys, "path", [proxy_dir, *sys.path]), patch.dict(os.environ):
            from llm_proxy_lite import app as gateway

        listeners = {("test", 8080): ("mock", "https://upstream.test")}
        self.enterContext(patch.object(gateway.app.state, "listeners", listeners, create=True))
        self.enterContext(patch.object(gateway, "_append_index"))
        transport = httpx.ASGITransport(app=gateway.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test:8080") as client:
            upstream = self.enterContext(patch.object(httpx, "AsyncClient"))
            post = upstream.return_value.__aenter__.return_value.post = AsyncMock()
            sleep = self.enterContext(patch.object(asyncio, "sleep"))
            for path in ("/v1/messages", "/v1/chat/completions", "/v1/responses"):
                with self.subTest(path=path):
                    post.side_effect = [httpx.Response(401), httpx.Response(401), httpx.Response(200, json={})]
                    response = await client.post(path, json={"model": "m"}, headers={"X-OpenClaw-Health-Probe": "1"})
                    self.assertEqual(response.status_code, 401)
                    post.assert_awaited_once()
                    sleep.assert_not_awaited()
                    response = await client.post(path, json={"model": "m"})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(post.await_count, 3)
                    sleep.assert_awaited_once()
                    post.reset_mock()
                    sleep.reset_mock()
