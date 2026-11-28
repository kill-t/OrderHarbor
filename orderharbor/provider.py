import asyncio
import json
import os
from dataclasses import dataclass
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
import tiktoken
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from .context import STRATEGIES, compact_json, context_parts
from .evaluation import completion_usage, provider_attempt
from .http import APIError

MAX_MODEL_STEPS = 5
MAX_GATEWAY_BYTES = 1024 * 1024
SYSTEM_PROMPT = (
    "你是电商订单客服。业务事实以工具返回为准，禁止编造订单、库存和规则。"
    "工具仅访问当前已认证用户，查询订单列表使用 page=1、page_size=10。"
    "不明确的订单指代先询问。售后、退款和配送依据知识库。"
    "取消只能准备申请，等待用户按确认按钮或明确确认后才执行。"
    "工具报错时简洁说明，不暴露内部信息。用简洁中文回答。"
)


class ToolInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ProductQuery(ToolInput):
    keyword: Annotated[str, Field(max_length=160)]
    low_stock_only: bool


class KnowledgeQuery(ToolInput):
    query: Annotated[str, Field(min_length=2, max_length=2000)]


class OrderPage(ToolInput):
    page: Annotated[int, Field(ge=1, le=10**12)]
    page_size: Literal[10]


class OrderTarget(ToolInput):
    order_id: Annotated[int, Field(gt=0, lt=2**63)]


TOOL_INPUTS = {
    "search_products": ("查询真实库存，可按关键词与低库存筛选", ProductQuery),
    "search_knowledge": ("检索售后、退款、配送、地址规则", KnowledgeQuery),
    "list_my_orders": ("分页查询本人订单", OrderPage),
    "get_order_status": ("查询本人的指定订单", OrderTarget),
    "prepare_cancel_order": ("为本人待处理订单准备取消申请，需要用户确认", OrderTarget),
}
TOOLS = [
    {"type": "function", "function": {"name": name, "description": description,
                                     "parameters": model.model_json_schema()}}
    for name, (description, model) in TOOL_INPUTS.items()
]


def gateway_url(value: str, setting: str) -> str:
    url = urlsplit(value)
    if (url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost"})) \
            or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError(f"{setting} must be HTTPS or a local HTTP gateway")
    return value.rstrip("/")


@dataclass(frozen=True)
class Completion:
    message: dict
    usage: dict
    retries: int = 0


class ModelGateway:
    def __init__(self, provider: str, model: str, base_url: str, api_key: str, *,
                 budget=12000, encoding="cl100k_base", timeout=35.0, transport=None,
                 strategy="ours_full", max_retries=0):
        if strategy not in STRATEGIES:
            raise ValueError("invalid AGENT_CONTEXT_STRATEGY")
        self.status = {"provider": provider, "model": model, "mode": "live"}
        self.endpoint = gateway_url(base_url, "AI_BASE_URL") + "/chat/completions"
        self.budget = budget
        self.encoding = encoding
        self.timeout = timeout
        self.strategy = strategy
        self.max_retries = max_retries
        self.client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout, transport=transport, follow_redirects=False,
        )

    @classmethod
    def from_env(cls):
        key = next((os.environ[name].strip()
                    for name in ("AI_API_KEY", "LLM_API_KEY", "XAI_API_KEY", "GROK_API_KEY")
                    if os.getenv(name, "").strip()), "")
        base_url = os.getenv("AI_BASE_URL") or os.getenv("LLM_BASE_URL") or "https://api.x.ai/v1"
        provider = os.getenv("AI_PROVIDER", "").strip().lower()
        if provider == "local" or not key:
            return None
        if not provider:
            provider = "deepseek" if urlsplit(base_url).hostname == "api.deepseek.com" else "grok"
        default_model = "deepseek-chat" if provider == "deepseek" else "grok-4.6"
        return cls(
            provider, os.getenv("AI_MODEL") or os.getenv("LLM_MODEL") or default_model, base_url, key,
            budget=max(1, int(os.getenv("AGENT_CONTEXT_TOKEN_BUDGET", "12000"))),
            encoding=os.getenv("AGENT_TOKEN_ENCODING") or "cl100k_base",
            timeout=max(0.1, int(os.getenv("AI_REQUEST_TIMEOUT_MS", "35000")) / 1000),
            strategy=os.getenv("AGENT_CONTEXT_STRATEGY", "ours_full").strip().lower(),
            max_retries=max(0, min(3, int(os.getenv("AI_PROVIDER_MAX_RETRIES", "0")))),
        )

    async def close(self):
        await self.client.aclose()

    def envelope(self, history: list[list[dict]], active: list[dict], tools: list[dict], state: str = "") -> dict:
        encoding = tiktoken.get_encoding(self.encoding)
        history, active, notes = context_parts(history, active, state, self.strategy)
        while True:
            system = {"role": "system", "content": "\n".join([SYSTEM_PROMPT, *notes])}
            messages = [system] + [message for turn in history for message in turn] + active
            envelope = {"messages": messages, "tools": tools}
            if len(encoding.encode_ordinary(compact_json(envelope))) <= self.budget:
                return envelope
            if self.strategy == "full_history":
                raise APIError(502, "AI request exceeds the configured context budget")
            if history:
                history = history[1:]
            elif len(notes) > 1:
                notes = notes[:1]
            else:
                raise APIError(502, "AI request exceeds the configured context budget")

    async def complete(self, history, active, tools, state="") -> Completion:
        envelope = await run_in_threadpool(self.envelope, history, active, tools, state)
        body = {"model": self.status["model"], **envelope, "temperature": 0.1, "max_tokens": 700}
        if urlsplit(self.endpoint).hostname == "api.deepseek.com":
            # Keep the stateless tool protocol in non-thinking mode.
            body["thinking"] = {"type": "disabled"}
        for attempt in range(self.max_retries + 1):
            try:
                with provider_attempt("main", self.status["model"], attempt + 1) as record:
                    message, usage = await self._send(body, record)
                return Completion(message, usage, attempt)
            except APIError as error:
                cause = error.__cause__
                retryable = isinstance(cause, (TimeoutError, httpx.TransportError)) or (
                    isinstance(cause, httpx.HTTPStatusError)
                    and (cause.response.status_code == 429 or cause.response.status_code >= 500)
                )
                if not retryable or attempt == self.max_retries:
                    raise
                await asyncio.sleep(0.2 * 2**attempt)

    async def _send(self, body, record):
        try:
            async with asyncio.timeout(self.timeout):
                async with self.client.stream("POST", self.endpoint, json=body) as response:
                    record["httpStatus"] = response.status_code
                    response.raise_for_status()
                    received = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(received) + len(chunk) > MAX_GATEWAY_BYTES:
                            raise ValueError("model response exceeds size limit")
                        received.extend(chunk)
            result = json.loads(received)
            usage = completion_usage(result)
            record["usage"] = usage
            raw = result["choices"][0]["message"]
            content = raw.get("content") or ""
            tool_calls = raw.get("tool_calls") or []
            if not isinstance(content, str) or not isinstance(tool_calls, list) or len(tool_calls) > 8:
                raise ValueError("invalid model message")
            seen = set()
            calls = []
            for item in tool_calls:
                call_id, function = item["id"], item["function"]
                if (not isinstance(call_id, str) or not 0 < len(call_id) <= 128 or call_id in seen
                        or not isinstance(function["name"], str) or not isinstance(function["arguments"], str)
                        or len(function["arguments"]) > 8000 or item.get("type", "function") != "function"):
                    raise ValueError("invalid model tool call")
                seen.add(call_id)
                calls.append({"id": call_id, "type": "function",
                              "function": {"name": function["name"], "arguments": function["arguments"]}})
            message = {"role": "assistant", "content": content}
            if calls:
                message["tool_calls"] = calls
            return message, usage
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise APIError(502, "模型响应超时，请稍后重试。") from exc
        except httpx.HTTPStatusError as exc:
            message = ("模型服务请求过多，请稍后重试。" if exc.response.status_code == 429
                       else "模型服务暂时不可用，请稍后重试。")
            raise APIError(502, message) from exc
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
            raise APIError(502, "模型服务暂时不可用，请稍后重试。") from exc


def tool_arguments(name: str, raw: str) -> dict | None:
    item = TOOL_INPUTS.get(name)
    if item is None:
        return None
    try:
        return item[1].model_validate_json(raw).model_dump()
    except ValidationError:
        return None
