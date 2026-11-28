import json
import logging
import re
import secrets
import time
from collections import deque
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError, TimeoutError as RedisTimeoutError
from sqlalchemy.exc import OperationalError

from .context import HISTORY_LIMIT
from .evaluation import capture_attempts, evaluation_details
from .http import APIError, AuthenticatedUser, success
from .jev import PROTECTED, Decision, Facts
from .provider import MAX_MODEL_STEPS, TOOLS, compact_json, tool_arguments
from .sessions import SAVE_PENDING, SAVE_TURN, TAKE_PENDING, TAKE_TOOL_SLOT, MemorySessions, memory_session

router = APIRouter(prefix="/agent")
logger = logging.getLogger(__name__)
SESSION_TTL = 3600
CONFIRM_TTL = 300
STATUS = {"provider": "local", "model": "deterministic-demo", "mode": "demo"}
STATUS_TEXT = {0: "待处理", 1: "已完成", 2: "已取消"}
CONFIRM = {"确认取消", "确认", "确定取消", "确定", "是的", "退吧", "好", "好的"}
ABANDON = ("算了", "不取消", "先留着", "放弃")
ORDER_REFERENCE = ("这单", "那单", "这个", "那个", "它", "刚才")
STATUS_QUESTION = ("取消了吗", "已取消吗", "是否取消", "取消了没有", "取消了没", "已经取消", "还没确认")
ORDER_NUMBER = re.compile(r"(?<![0-9-])-?[0-9]{1,19}(?![0-9])")
READ_TOOLS = {"search_products", "search_knowledge", "list_my_orders", "get_order_status"}



class ChatRequest(BaseModel):
    model_config = ConfigDict(strict=True)

    message: str = ""
    conversationId: str = ""


class ConversationRequest(BaseModel):
    model_config = ConfigDict(strict=True)

    conversationId: str = ""


class ConfirmRequest(ConversationRequest):
    token: str = ""


async def parse_json(request: Request, model: type[BaseModel], error="invalid JSON request"):
    try:
        return model.model_validate_json(await request.body())
    except ValidationError as exc:
        raise APIError(400, error) from exc


def trace(name, arguments, result, duration=0):
    return {"name": name, "arguments": arguments, "result": result,
            "durationMs": round(duration * 1000), "success": result["ok"]}


def transient_mysql(error):
    code = error.orig.args[0] if error.orig.args else None
    return error.connection_invalidated or code in (1205, 1213, 2006, 2013, 2055)


def model_observation(name, result):
    if name == "list_my_orders" and result.get("ok"):
        fields = ("id", "productId", "quantity", "orderStatus")
        result = {**result, "items": [{field: item[field] for field in fields} for item in result["items"]]}
    return compact_json(result)


class AgentService:
    def __init__(self, store, knowledge, gateway=None, jev=None):
        self.store = store
        self.redis = store.cache
        self.memory = MemorySessions()
        self.knowledge = knowledge
        self.gateway = gateway
        self.jev = jev
        self.jev_latencies = deque(maxlen=512)
        self.status = {
            **(gateway.status if gateway is not None else STATUS),
            "contextStrategy": gateway.strategy if gateway is not None else None,
            "contextTokenBudget": gateway.budget if gateway is not None else None,
            "tokenEncoding": gateway.encoding if gateway is not None else None,
            "providerMaxRetries": gateway.max_retries if gateway is not None else 0,
            "knowledgeMode": knowledge.mode,
            "jevMode": ("off" if jev is None or not jev.enabled else
                        "shadow" if jev.shadow else "external" if jev.client else "rules"),
            "jevExternal": bool(jev and jev.client),
            "jevModel": jev.model if jev and jev.client else None,
        }
        self.counters = dict.fromkeys(
            ("requests", "successfulRequests", "failedRequests", "toolCalls", "toolFailures",
             "confirmations", "totalTokens", "averageLatencyMs", "jevEvaluations", "jevShortCircuits",
             "jevConfirmPaths", "jevEscalations", "jevLatencyP95Ms", "jevExternalFallbacks",
             "jevTotalTokens", "providerRetries", "memorySessions"), 0
        )

    async def session_call(self, method, *args, **kwargs):
        if memory_session(args[2] if method == "eval" else args[0]):
            return self.memory.execute(method, *args, **kwargs)
        try:
            return await getattr(self.redis, method)(*args, **kwargs)
        except RedisError as exc:
            raise APIError(503, "agent session storage unavailable") from exc

    @staticmethod
    def keys(user_id: int, conversation_id: str) -> tuple[str, str]:
        if not re.fullmatch(r"(?:m-)?[0-9a-f]{32}", conversation_id):
            raise APIError(400, "conversation not found or does not belong to this user")
        session = f"orderpilot:python:session:{user_id}:{conversation_id}"
        return session, f"{session}:pending"

    async def _session(self, user_id, conversation_id, message):
        is_new = not conversation_id
        conversation_id = conversation_id or secrets.token_hex(16)
        session, _ = self.keys(user_id, conversation_id)
        try:
            exists = (await self.session_call("set", session, "1", ex=SESSION_TTL) if is_new else
                      await self.session_call("expire", session, SESSION_TTL))
            if not exists:
                raise APIError(400, "conversation not found or does not belong to this user")
            return conversation_id
        except APIError as error:
            if not isinstance(error.__cause__, (RedisConnectionError, RedisTimeoutError)):
                raise
            if not is_new and (message.strip("。！!，, ") in CONFIRM or any(word in message for word in ABANDON)):
                raise
            # Use a fresh ID, regardless of whether the Redis operation reached the server.
            # A Redis confirmation is only ever consumed by Redis.
            fallback_id = f"m-{secrets.token_hex(16)}"
            await self.session_call("set", self.keys(user_id, fallback_id)[0], "1", ex=SESSION_TTL)
            self.counters["memorySessions"] += 1
            return fallback_id

    def response(self, conversation_id, message, calls=(), *, status="completed", **extra):
        return {"conversationId": conversation_id, "message": message, "toolCalls": list(calls),
                "taskStatus": status, "provider": self.status["provider"], "model": self.status["model"],
                "sessionMode": "memory" if conversation_id.startswith("m-") else "redis", "usage": {}, **extra}

    async def chat(self, user_id: int, payload: ChatRequest):
        started = time.monotonic()
        self.counters["requests"] += 1
        result = None
        try:
            message = payload.message.strip()
            if not 0 < len(message) <= 2000:
                raise APIError(400, "message must be between 1 and 2000 characters")
            conversation_id = await self._session(user_id, payload.conversationId, message)
            result = await self._chat(user_id, conversation_id, message)
            return result
        finally:
            failed = result is None or result["taskStatus"] in ("failed", "handoff", "needs_clarification")
            self.counters["failedRequests" if failed else "successfulRequests"] += 1
            if result:
                self.counters["totalTokens"] += result["usage"].get("totalTokens", 0)
                self.counters["toolCalls"] += len(result["toolCalls"])
                self.counters["toolFailures"] += sum(not item["success"] for item in result["toolCalls"])
            count = self.counters["successfulRequests"] + self.counters["failedRequests"]
            self.counters["averageLatencyMs"] += (
                (time.monotonic() - started) * 1000 - self.counters["averageLatencyMs"]
            ) / count

    async def save_turn(self, session, messages):
        await self.session_call("eval", SAVE_TURN, 2, session, f"{session}:history", compact_json(messages),
                                SESSION_TTL, HISTORY_LIMIT)

    async def save_local_reply(self, session, message, response):
        turn = [{"role": "user", "content": message}]
        for index, tool_call in enumerate(response["toolCalls"]):
            name = tool_call["name"]
            call_id = f"local-{index}"
            turn.extend([
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": call_id, "type": "function", "function": {
                        "name": name, "arguments": compact_json(tool_call["arguments"]),
                    }},
                ]},
                {"role": "tool", "tool_call_id": call_id, "content": model_observation(name, tool_call["result"])},
            ])
        turn.append({"role": "assistant", "content": response["message"]})
        await self.save_turn(session, turn)
        return response

    async def _chat(self, user_id, conversation_id, message):
        session_key, pending_key = self.keys(user_id, conversation_id)
        pending_raw = await self.session_call("get", pending_key)
        pending = json.loads(pending_raw) if pending_raw else None
        if pending and any(term in message for term in ABANDON):
            abandoned = await self.session_call("eval", TAKE_PENDING, 2, session_key, pending_key, pending["token"])
            if abandoned:
                if self.jev and self.jev.enabled:
                    self.record_route("FAST_PATH_CONFIRM", 0)
                return await self.save_local_reply(session_key, "放弃取消申请",
                                                   self.response(conversation_id, "已放弃取消，订单状态未修改。"))
        if message.strip("。！!，, ") in CONFIRM:
            if not pending:
                return self.response(conversation_id, "当前没有有效的取消申请，请先申请取消。",
                                     status="needs_clarification")
            if self.jev and self.jev.enabled:
                self.record_route("FAST_PATH_CONFIRM", 0)
            return await self.confirm(
                user_id, ConfirmRequest(conversationId=conversation_id, token=pending["token"]),
                count_tool=False,
            )
        if pending:
            message = message.replace(pending["token"], "[REDACTED]")
        if any(term in message for term in ("投诉", "转人工", "人工客服")):
            if self.jev and self.jev.enabled:
                self.record_route("ESCALATE_HUMAN", 0)
            response = self.response(conversation_id, "建议联系人工客服继续处理。", status="handoff",
                                     handoff={"reason": "requested_human", "goal": message,
                                              "completedTools": [], "failure": ""})
            return await self.save_local_reply(session_key, message, response)

        history = [json.loads(turn) for turn in await self.session_call("lrange", f"{session_key}:history", 0, -1)]
        order = int(await self.session_call("get", f"{session_key}:order") or 0)
        facts = Facts.from_history(history, message, order)
        decision = Decision()
        jev_usage = {}
        if self.jev and self.jev.enabled:
            start = time.monotonic()
            decision = await self.jev.evaluate(message, facts, history, pending)
            self.record_route(decision.action, (time.monotonic() - start) * 1000)
            jev_usage = decision.usage
            self.counters["jevTotalTokens"] += jev_usage.get("totalTokens", 0)
            self.counters["jevExternalFallbacks"] += decision.source == "fallback"
            if self.jev.shadow:
                decision = Decision()
        if decision.action == "SHORT_CIRCUIT_REJECT":
            response = self.response(conversation_id, decision.reason, status="rejected")
        elif decision.action == "ESCALATE_HUMAN":
            response = self.response(conversation_id, decision.reason, status="handoff",
                                     handoff={"reason": "jev_escalation", "goal": message,
                                              "completedTools": [], "failure": ""})
        elif self.gateway is not None:
            response = await self.model_chat(user_id, conversation_id, message, history, order, facts, decision)
            if jev_usage:
                response["jevUsage"] = jev_usage
            return response
        else:
            response = await self.local_chat(user_id, conversation_id, message, session_key, facts, decision)
        if jev_usage:
            response["jevUsage"] = jev_usage
        return await self.save_local_reply(session_key, message, response)

    def record_route(self, action, milliseconds):
        self.counters["jevEvaluations"] += 1
        for route, field in (("SHORT_CIRCUIT_REJECT", "jevShortCircuits"),
                             ("FAST_PATH_CONFIRM", "jevConfirmPaths"), ("ESCALATE_HUMAN", "jevEscalations")):
            self.counters[field] += action == route
        self.jev_latencies.append(milliseconds)
        samples = sorted(self.jev_latencies)
        self.counters["jevLatencyP95Ms"] = round(samples[(95 * len(samples) + 99) // 100 - 1], 2)

    async def local_chat(self, user_id, conversation_id, message, session_key, facts, decision):
        name, arguments = await self.select_tool(session_key, message)
        if name is None and arguments.get("clarify_order") and decision.target:
            name, arguments = "prepare_cancel_order", {"order_id": decision.target}
            if "取消" not in message or any(word in message for word in STATUS_QUESTION):
                name = "get_order_status"
        if name is None and arguments.get("clarify_order"):
            return self.response(conversation_id, "请提供要操作的唯一订单号。", status="needs_clarification")
        if not name:
            return self.response(conversation_id, "我可以查询商品库存、查看你的订单状态，并在你确认后取消待处理订单。")
        started = time.monotonic()
        confirmation = None
        try:
            result, reply, confirmation = await self.execute_tool(user_id, conversation_id, name, arguments,
                                                                  facts.protected)
        except APIError as exc:
            if exc.status >= 500:
                raise
            result = {"ok": False, "error": exc.message}
            reply = ("查询没有完成：未找到你名下的这个订单，请核对订单号。" if exc.status == 404
                     else "操作没有完成，请核对订单状态和是否需要保留。")
        extra = {"confirmation": confirmation} if confirmation else {}
        status = "awaiting_confirmation" if confirmation else "completed" if result["ok"] else "failed"
        return self.response(conversation_id, reply, [trace(name, arguments, result, time.monotonic() - started)],
                             status=status, **extra)

    async def model_chat(self, user_id, conversation_id, message, history, order, facts, decision):
        session, _ = self.keys(user_id, conversation_id)
        evidence = facts.evidence()
        if order:
            evidence["recent_verified_order"] = order
        if decision.target:
            evidence["reference_candidate"] = decision.target
        state = compact_json(evidence) if facts.orders or facts.protected or facts.products else ""
        allowed = [entry for entry in TOOLS if entry["function"]["name"] in decision.tools]
        active = [{"role": "user", "content": message}]
        usage = {}
        calls = []
        seen = set()
        failed_tools = set()
        confirmation = None
        handoff = None
        answer = ""
        for _ in range(MAX_MODEL_STEPS):
            completion = await self.gateway.complete(history, active, allowed, state)
            self.counters["providerRetries"] += completion.retries
            for name, value in completion.usage.items():
                usage[name] = (usage.get(name, False) or value) if name == "cacheUsageReported" else usage.get(name, 0) + value
            output = completion.message
            model_calls = output.get("tool_calls")
            if not model_calls:
                answer = output["content"].strip() or "暂时无法生成回答，请换一种方式描述问题。"
                if failed_tools:
                    answer = "工具未能完成请求，请核对订单或联系人工客服。"
                elif ("取消成功" in answer or "已取消" in answer) and not any(
                    item["name"] == "get_order_status" and item["result"].get("status") == 2 for item in calls
                ):
                    answer = "如需取消订单，请提供订单号，核实后可提交取消申请。"
                break

            assistant_index = len(active)
            active.append(output)
            for index, call in enumerate(model_calls):
                function = call["function"]
                name = function["name"]
                arguments = tool_arguments(name, function["arguments"]) if name in decision.tools else None
                started = time.monotonic()
                if arguments is None:
                    result = {"ok": False, "error": "invalid or unsupported tool"}
                else:
                    fingerprint = (name, compact_json(arguments))
                    if fingerprint in seen:
                        handoff = {"reason": "repeated_tool_call", "goal": message,
                                   "completedTools": [item["name"] for item in calls if item["success"]],
                                   "failure": "模型重复调用相同工具"}
                        break
                    seen.add(fingerprint)
                    if not await self.session_call("eval", TAKE_TOOL_SLOT, 2, session, f"{session}:tools"):
                        handoff = {"reason": "tool_rate_limit", "goal": message,
                                   "completedTools": [item["name"] for item in calls if item["success"]],
                                   "failure": "连续工具调用过多，请稍后重试。"}
                        break
                    try:
                        result, reply, confirmation = await self.execute_with_retry(
                            user_id, conversation_id, name, arguments, facts.protected,
                        )
                    except APIError as exc:
                        if exc.status >= 500:
                            raise
                        result = {"ok": False, "error": exc.message}
                    except OperationalError as exc:
                        if name not in READ_TOOLS or not transient_mysql(exc):
                            raise
                        result = {"ok": False, "error": "service temporarily unavailable", "errorType": "transient"}
                if result["ok"]:
                    failed_tools.discard(name)
                else:
                    failed_tools.add(name)
                calls.append(trace(name, arguments or {}, result, time.monotonic() - started))
                active.append({"role": "tool", "tool_call_id": call["id"], "content": model_observation(name, result)})
                if confirmation:
                    answer = reply
                    # Keep the saved assistant message paired with only processed calls.
                    active[assistant_index] = {**output, "tool_calls": model_calls[:index + 1]}
                    break
            if confirmation or handoff:
                break
        else:
            handoff = {"reason": "tool_step_limit", "goal": message,
                       "completedTools": [item["name"] for item in calls if item["success"]],
                       "failure": "达到工具调用上限"}

        if handoff:
            response = self.response(conversation_id, "建议联系人工客服继续处理。", calls,
                                     status="handoff", handoff=handoff, usage=usage)
            return await self.save_local_reply(session, message, response)
        active.append({"role": "assistant", "content": answer})
        await self.save_turn(session, active)
        if confirmation:
            return self.response(conversation_id, answer, calls, status="awaiting_confirmation",
                                 confirmation=confirmation, usage=usage)
        status = "needs_clarification" if failed_tools else "answered"
        return self.response(conversation_id, answer, calls, status=status, usage=usage)

    async def select_tool(self, session_key, message):
        positive = PROTECTED.sub("", message)
        if positive != message and "取消" not in positive:
            return None, {}
        message = positive
        lowered = message.lower()
        numbers = set(map(int, ORDER_NUMBER.findall(message)))
        cancel = "取消" in message or "cancel" in lowered
        status_question = any(word in message for word in STATUS_QUESTION)
        references_order = any(word in message for word in ORDER_REFERENCE)
        policy = any(word in message for word in ("退款", "配送", "物流", "地址", "规则", "加急"))
        if policy and not numbers and not references_order:
            return "search_knowledge", {"query": message}
        if cancel or status_question or (numbers and ("订单" in message or "order" in lowered)):
            if len(numbers) == 1:
                order_id = next(iter(numbers))
            elif not numbers and references_order:
                saved_order = await self.session_call("get", f"{session_key}:order")
                order_id = int(saved_order or 0)
            else:
                order_id = 0
            if not 0 < order_id < 2**63:
                return None, {"clarify_order": True}
            name = "prepare_cancel_order" if cancel and not status_question and not policy else "get_order_status"
            return name, {"order_id": order_id}
        if policy:
            return "search_knowledge", {"query": message}
        if "订单" in message or "购买" in message or "order" in lowered:
            return "list_my_orders", {"page": 1, "page_size": 10}
        if any(word in lowered for word in ("库存", "商品", "product", "stock")):
            low = any(word in lowered for word in ("不足", "低库存", "少于", "low stock"))
            return "search_products", {"keyword": "", "low_stock_only": low}
        return None, {}

    async def execute_with_retry(self, user_id, conversation_id, name, arguments, protected):
        try:
            return await self.execute_tool(user_id, conversation_id, name, arguments, protected)
        except OperationalError as exc:
            if name not in READ_TOOLS or not transient_mysql(exc):
                raise
        return await self.execute_tool(user_id, conversation_id, name, arguments, protected)

    async def execute_tool(self, user_id, conversation_id, name, arguments, protected=()):
        session_key, pending_key = self.keys(user_id, conversation_id)
        if name == "search_products":
            page = await self.store.product_page(1, 100, arguments["keyword"], arguments["low_stock_only"])
            items = page["items"]
            return ({"ok": True, "items": items, "count": len(items), "lowStockThreshold": 10},
                    f"已查询到 {len(items)} 个符合条件的商品，详细库存见右侧工具调用结果。", None)
        if name == "search_knowledge":
            items = await self.knowledge.retrieve(arguments["query"])
            reply = "已检索相关业务规则，依据来源片段生成回答。" if items else "知识库没有找到匹配规则，建议联系人工客服。"
            if items:
                reply = f'{items[0]["title"]}：{items[0]["content"]}'
            return {"ok": True, "found": bool(items), "items": items}, reply, None
        if name == "list_my_orders":
            page = await self.store.order_page(user_id, arguments["page"], arguments["page_size"])
            items = page["items"]
            if page["total"] == 1 and len(items) == 1:
                await self.session_call("set", f"{session_key}:order", items[0]["id"], ex=SESSION_TTL)
            else:
                await self.session_call("delete", f"{session_key}:order")
            return {"ok": True, "items": items, "total": page["total"]}, f'已查询你的订单，共 {page["total"]} 条。', None

        order_id = arguments["order_id"]
        if name == "prepare_cancel_order" and order_id in protected:
            raise APIError(409, "this order is marked to be kept")
        try:
            order = await self.store.owned_order(user_id, order_id)
        except APIError as exc:
            if exc.status == 404:
                await self.session_call("delete", f"{session_key}:order")
            raise
        await self.session_call("set", f"{session_key}:order", order_id, ex=SESSION_TTL)
        status = order["orderStatus"]
        if name == "get_order_status":
            return ({"ok": True, "orderId": order_id, "productId": order["productId"],
                     "quantity": order["quantity"], "status": status, "statusText": STATUS_TEXT[status],
                     "canCancel": status == 0}, f"订单 {order_id} 当前状态是“{STATUS_TEXT[status]}”。", None)
        if status != 0:
            raise APIError(409, "only pending orders can be cancelled")
        expires = (datetime.now(UTC) + timedelta(seconds=CONFIRM_TTL)).isoformat(timespec="seconds").replace("+00:00", "Z")
        confirmation = {"token": secrets.token_urlsafe(24), "action": "cancel_order", "orderId": order_id,
                        "expiresAt": expires}
        if not await self.session_call("eval", SAVE_PENDING, 2, session_key, pending_key,
                                       json.dumps(confirmation), CONFIRM_TTL):
            raise APIError(400, "conversation not found or does not belong to this user")
        return ({"ok": True, "requiresConfirmation": True, "orderId": order_id, "expiresAt": expires},
                f"订单 {order_id} 可以取消。该操作会恢复库存，请点击确认按钮后执行。", confirmation)

    async def confirm(self, user_id: int, payload: ConfirmRequest, *, count_tool=True):
        if not payload.conversationId or not payload.token:
            raise APIError(400, "confirmation is invalid or expired")
        session, pending = self.keys(user_id, payload.conversationId)
        value = await self.session_call("eval", TAKE_PENDING, 2, session, pending, payload.token)
        if not value:
            raise APIError(400, "confirmation is invalid or expired")
        order_id = json.loads(value)["orderId"]
        started = time.monotonic()
        await self.store.update_order(user_id, order_id, 2)
        self.counters["confirmations"] += 1
        if count_tool:
            self.counters["toolCalls"] += 1
        call = trace("cancel_my_pending_order", {"order_id": order_id}, {"ok": True, "orderId": order_id},
                     time.monotonic() - started)
        response = self.response(payload.conversationId, f"订单 {order_id} 已取消，库存已经恢复。", [call])
        try:
            await self.save_local_reply(session, "已确认取消申请", response)
        except APIError:
            logger.warning("Could not save confirmation turn after the order transaction committed")
        return response


@router.get("/status")
async def status(request: Request, auth_user: AuthenticatedUser):
    return success("ok", request.app.state.agent.status)


@router.get("/metrics")
async def metrics(request: Request, auth_user: AuthenticatedUser):
    return success("ok", request.app.state.agent.counters)


@router.post("/chat")
async def chat(request: Request, auth_user: AuthenticatedUser):
    with capture_attempts(request):
        payload = await parse_json(request, ChatRequest)
        result = await request.app.state.agent.chat(auth_user, payload)
    return success("agent response", {**result, **evaluation_details(request)})


@router.post("/confirm")
async def confirm(request: Request, auth_user: AuthenticatedUser):
    payload = await parse_json(request, ConfirmRequest)
    return success("action confirmed", await request.app.state.agent.confirm(auth_user, payload))


@router.post("/reset")
async def reset(request: Request, auth_user: AuthenticatedUser):
    payload = await parse_json(request, ConversationRequest, "conversationId is required")
    if not payload.conversationId.strip():
        raise APIError(400, "conversationId is required")
    agent = request.app.state.agent
    session, pending = agent.keys(auth_user, payload.conversationId)
    await agent.session_call("delete", session, pending, f"{session}:order", f"{session}:history", f"{session}:tools")
    return success("conversation reset")
