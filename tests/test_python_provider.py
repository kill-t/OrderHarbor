"""Run the Python Agent against a mock model gateway and the Compose database."""
import asyncio
import json
import os
import unittest
import uuid
from unittest.mock import patch

import httpx
import tiktoken
from sqlalchemy import text

from orderharbor.agent.context import compact_json
from orderharbor.agent.knowledge.bm25 import Knowledge
from orderharbor.agent.models import ChatRequest, ConfirmRequest
from orderharbor.agent.provider import ModelGateway
from orderharbor.agent.service import AgentService
from orderharbor.agent.sessions import Sessions
from orderharbor.agent.tools import TOOLS, AgentTools
from orderharbor.business.orders import OrderBook
from orderharbor.business.products import ProductCatalog
from orderharbor.http import issue_token
from orderharbor.infrastructure.database import Database
from orderharbor.main import app


def response(message):
    return httpx.Response(200, json={
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 15, "total_tokens": 115},
    })


def tool(name, arguments, call_id="call-1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


class ModelGatewayIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings = {
            "MYSQL_HOST": "127.0.0.1",
            "MYSQL_PORT": os.getenv("PYTHON_TEST_MYSQL_PORT", "13307"),
            "MYSQL_USER": "root",
            "MYSQL_PASSWORD": os.getenv("MYSQL_ROOT_PASSWORD", "root"),
            "MYSQL_DATABASE": "product",
            "REDIS_HOST": "127.0.0.1",
            "REDIS_PORT": os.getenv("PYTHON_TEST_REDIS_PORT", "16379"),
        }
        with patch.dict(os.environ, settings):
            self.database = Database()
        self.addAsyncCleanup(self.database.close)
        self.products = ProductCatalog(self.database)
        self.orders = OrderBook(self.database, self.products)
        self.knowledge = Knowledge()
        async with self.database.engine.begin() as conn:
            product = await conn.execute(text(
                "INSERT INTO product (productName, productNum, productImage, productUrl) "
                "VALUES ('Model gateway integration', 3, 'https://example.test/image', 'https://example.test')"
            ))
            self.product_id = product.lastrowid
        self.order_id = await self.orders.create_order(1, self.product_id, 1, uuid.uuid4().hex)

    def make_agent(self, handler, budget=12000, timeout=35.0):
        gateway = ModelGateway("mock", "model-test", "https://example.test/v1", "mock-key",
                               transport=httpx.MockTransport(handler), budget=budget, timeout=timeout)
        self.addAsyncCleanup(gateway.close)
        tools = AgentTools(self.products, self.orders, self.knowledge)
        return AgentService(tools, Sessions(self.database.redis), gateway)

    async def test_gateway_round_trip_and_bound_confirmation(self):
        frames = []

        def handler(request):
            self.assertEqual(request.url.path, "/v1/chat/completions")
            body = json.loads(request.content)
            frames.append(body)
            self.assertEqual(body["tools"], TOOLS)
            self.assertNotIn("confirm_cancel_order", [entry["function"]["name"] for entry in body["tools"]])
            if len(frames) == 1:
                return response({"tool_calls": [tool("get_order_status", {"order_id": self.order_id})]})
            if len(frames) == 2:
                last = body["messages"][-1]
                self.assertEqual(last["tool_call_id"], "call-1")
                self.assertEqual(json.loads(last["content"])["status"], 0)
                return response({"content": "订单处于待处理状态"})
            if len(frames) == 3:
                self.assertEqual(body["messages"][-2]["content"], "订单处于待处理状态")
                return response({"tool_calls": [
                    tool("prepare_cancel_order", {"order_id": self.order_id}),
                    tool("search_products", {"keyword": "", "low_stock_only": True}, "call-2"),
                ]})
            self.assertEqual(len(frames), 4)
            observations = [json.loads(message["content"]) for message in body["messages"][-2:]]
            self.assertTrue(observations[0]["requiresConfirmation"])
            self.assertTrue(observations[1]["ok"])
            return response({"content": "已查询低库存商品。"})

        agent = self.make_agent(handler)
        reply = await agent.chat(1, ChatRequest(message="看一下这个订单"))
        self.assertEqual(reply["usage"]["totalTokens"], 230)
        self.assertEqual(reply["toolCalls"][0]["name"], "get_order_status")
        reply = await agent.chat(1, ChatRequest(message="现在取消它，再看看低库存商品", conversationId=reply["conversationId"]))
        self.assertEqual(reply["taskStatus"], "awaiting_confirmation")
        self.assertEqual([call["name"] for call in reply["toolCalls"]], ["prepare_cancel_order", "search_products"])
        self.assertIn("已查询低库存商品", reply["message"])
        self.assertEqual((await self.orders.owned_order(1, self.order_id))["orderStatus"], 0)
        self.assertNotIn(reply["confirmation"]["token"], json.dumps(frames))
        confirm = ConfirmRequest(conversationId=reply["conversationId"], token=reply["confirmation"]["token"])
        await agent.confirm(1, confirm)
        self.assertEqual((await self.orders.owned_order(1, self.order_id))["orderStatus"], 2)

    async def test_provider_cannot_invoke_write_or_override_authenticated_user(self):
        calls = 0

        def handler(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                return response({"tool_calls": [
                    tool("get_order_status", {"order_id": self.order_id, "user_id": 2}),
                    tool("confirm_cancel_order", {"order_id": self.order_id}, "call-2"),
                ]})
            return response({"content": "订单已取消"})

        agent = self.make_agent(handler)
        reply = await agent.chat(1, ChatRequest(message="直接执行"))
        self.assertEqual(reply["taskStatus"], "handoff")
        self.assertEqual([call["success"] for call in reply["toolCalls"]], [False, False])
        self.assertNotIn("已取消", reply["message"])
        self.assertEqual((await self.orders.owned_order(1, self.order_id))["orderStatus"], 0)

    async def test_fatal_business_error_stops_remaining_tools(self):
        calls = 0

        def handler(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                return response({"tool_calls": [
                    tool("get_order_status", {"order_id": 2**63 - 1}),
                    tool("search_products", {"keyword": "", "low_stock_only": True}, "call-2"),
                ]})
            return response({"content": "两个请求均成功"})

        agent = self.make_agent(handler)
        reply = await agent.chat(1, ChatRequest(message="查看指定订单和低库存商品"))
        self.assertEqual(reply["taskStatus"], "handoff")
        self.assertEqual(reply["handoff"]["reason"], "tool_business_rule")
        self.assertEqual([call["success"] for call in reply["toolCalls"]], [False])
        self.assertEqual(calls, 1)
        self.assertEqual(agent.counters["failedRequests"], 1)

    async def test_context_keeps_latest_tool_evidence_and_drops_complete_old_turn(self):
        gateway = ModelGateway("mock", "model-test", "https://example.test/v1", "mock-key")
        self.addAsyncCleanup(gateway.close)

        def turn(number):
            call_id = str(number)
            item = {"documentId": f"policy-{number}", "title": "配送约定", "content": "保留条款" * 100}
            return [
                {"role": "user", "content": f"规则 {number}"},
                {"role": "assistant", "tool_calls": [tool("search_knowledge", {"query": "配送"}, call_id)]},
                {"role": "tool", "tool_call_id": call_id,
                 "content": compact_json({"ok": True, "found": True, "items": [item]})},
                {"role": "assistant", "content": "已查到规则"},
            ]

        old, latest = turn(1), turn(2)
        active = [{"role": "user", "content": "刚才的规则是什么？"}]
        envelope = gateway.envelope([old, latest], active, TOOLS)
        results = [json.loads(entry["content"]) for entry in envelope["messages"] if entry["role"] == "tool"]
        self.assertNotIn("content", results[0]["items"][0])
        self.assertIn("保留条款", results[1]["items"][0]["content"])

        latest_only = gateway.envelope([latest], active, TOOLS)
        gateway.budget = len(tiktoken.get_encoding("cl100k_base").encode_ordinary(compact_json(latest_only)))
        trimmed = gateway.envelope([old, latest], active, TOOLS)
        self.assertEqual(trimmed, latest_only)
        self.assertEqual(trimmed["messages"][-1], active[0])

    async def test_gateway_failure_returns_safe_handoff_and_preserves_order(self):
        settings = (
            ("timeout", "模型响应超时，请稍后重试。"),
            (429, "模型服务请求过多，请稍后重试。"),
            (500, "模型服务暂时不可用，请稍后重试。"),
        )
        for upstream, message in settings:
            with self.subTest(upstream=upstream):
                async def upstream_response(request):
                    if upstream == "timeout":
                        await asyncio.sleep(1)
                    return httpx.Response(500 if upstream == "timeout" else upstream,
                                          json={"error": "private gateway detail"})

                agent = self.make_agent(upstream_response, timeout=0.1)
                original_stock = await self.database.one(
                    "SELECT productNum FROM product WHERE ID=:id", id=self.product_id
                )
                with patch.object(app.state, "agent", agent, create=True):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test",
                        headers={"Authorization": f"Bearer {issue_token(1)}"},
                    ) as client:
                        response = await client.post("/agent/chat", json={"message": f"取消订单 {self.order_id}"})
                self.assertEqual(response.status_code, 200)
                result = response.json()["data"]
                self.assertEqual(result["taskStatus"], "handoff")
                self.assertEqual(result["handoff"]["reason"], "provider_unavailable")
                self.assertEqual(result["handoff"]["failure"], message)
                self.assertNotIn("private gateway detail", response.text)
                self.assertEqual((await self.orders.owned_order(1, self.order_id))["orderStatus"], 0)
                self.assertEqual(await self.database.one(
                    "SELECT productNum FROM product WHERE ID=:id", id=self.product_id
                ), original_stock)

    async def test_over_budget_request_never_reaches_gateway(self):
        def handler(request):
            self.fail("outbound request sent despite the token budget")

        agent = self.make_agent(handler, budget=1)
        reply = await agent.chat(1, ChatRequest(message="订单状态"))
        self.assertEqual(reply["taskStatus"], "handoff")
        self.assertIn("exceeds the configured context budget", reply["handoff"]["failure"])


if __name__ == "__main__":
    unittest.main()
