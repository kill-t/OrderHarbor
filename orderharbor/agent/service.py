import logging
import time
from collections import deque

from ..http import APIError
from .context import compact_json
from .evaluation import BudgetExceeded
from .models import ChatRequest, ConfirmRequest
from .provider import MAX_MODEL_STEPS
from .routing import ABANDON, CONFIRM, STATUS_QUESTION, Decision, choose_local_tool
from .sessions import Conversation, Sessions
from .state import PAUSE
from .tools import TOOL_INPUTS, TOOLS, AgentTools, ToolExecution, model_observation, rejected_order_reference, tool_arguments

logger = logging.getLogger(__name__)
LOCAL_STATUS = {"provider": "local", "model": "deterministic-demo", "mode": "demo"}


class AgentService:
    def __init__(self, tools: AgentTools, sessions: Sessions, gateway=None, jev=None):
        self.tools = tools
        self.sessions = sessions
        self.gateway = gateway
        self.jev = jev
        self.jev_latencies = deque(maxlen=512)
        self.status = {
            **(gateway.status if gateway is not None else LOCAL_STATUS),
            "contextStrategy": gateway.strategy if gateway is not None else None,
            "contextTokenBudget": gateway.budget if gateway is not None else None,
            "tokenEncoding": gateway.encoding if gateway is not None else None,
            "providerMaxRetries": gateway.max_retries if gateway is not None else 0,
            "knowledgeMode": tools.knowledge.mode,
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

    def _response(self, conversation: Conversation, message, calls=(), *, status="completed", **extra):
        return {"conversationId": conversation.id, "message": message, "toolCalls": list(calls),
                "taskStatus": status, "provider": self.status["provider"], "model": self.status["model"],
                "sessionMode": conversation.mode, "usage": {}, **extra}

    async def chat(self, user_id: int, payload: ChatRequest):
        started = time.monotonic()
        self.counters["requests"] += 1
        result = None
        try:
            message = payload.message.strip()
            if not 0 < len(message) <= 2000:
                raise APIError(400, "message must be between 1 and 2000 characters")
            sensitive = message.strip("。！!，, ") in CONFIRM or any(term in message for term in ABANDON)
            conversation = await self.sessions.open(user_id, payload.conversationId, sensitive=sensitive)
            if conversation.mode == "memory" and conversation.id != payload.conversationId:
                self.counters["memorySessions"] += 1
            result = await self._chat(conversation, message)
            result["sessionMode"] = conversation.mode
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

    async def _save_local_reply(self, conversation: Conversation, message, response):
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
        await conversation.save_turn(turn)
        return response

    async def _chat(self, conversation: Conversation, message: str):
        pending = await conversation.pending()
        if pending and any(term in message for term in ABANDON):
            abandoned = await conversation.take_confirmation(pending["token"])
            if abandoned:
                if self.jev and self.jev.enabled:
                    self.record_route("FAST_PATH_CONFIRM", 0)
                return await self._save_local_reply(conversation, message.replace(pending["token"], "[REDACTED]"),
                                                   self._response(conversation, "已放弃取消，订单状态未修改。"))
        if any(term in message for term in PAUSE) and not pending:
            response = self._response(conversation, "已暂缓取消，订单状态未修改。")
            return await self._save_local_reply(conversation, message, response)
        if message.strip("。！!，, ") in CONFIRM:
            if not pending:
                return self._response(conversation, "当前没有有效的取消申请，请先申请取消。",
                                     status="needs_clarification")
            if self.jev and self.jev.enabled:
                self.record_route("FAST_PATH_CONFIRM", 0)
            return await self._confirm(conversation, pending["token"], count_tool=False)
        if pending:
            message = message.replace(pending["token"], "[REDACTED]")
        if any(term in message for term in ("投诉", "转人工", "人工客服")):
            if self.jev and self.jev.enabled:
                self.record_route("ESCALATE_HUMAN", 0)
            response = self._response(conversation, "建议联系人工客服继续处理。", status="handoff",
                                     handoff={"reason": "requested_human", "goal": message,
                                              "completedTools": [], "failure": ""})
            return await self._save_local_reply(conversation, message, response)

        history, stored, order = await conversation.load_context()
        facts = stored.for_request(message, order)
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
            response = self._response(conversation, decision.reason, status="rejected")
        elif decision.action == "ESCALATE_HUMAN":
            response = self._response(conversation, decision.reason, status="handoff",
                                     handoff={"reason": "jev_escalation", "goal": message,
                                              "completedTools": [], "failure": ""})
        elif self.gateway is not None:
            response = await self._model_chat(conversation, message, history, order, facts, decision)
            if jev_usage:
                response["jevUsage"] = jev_usage
            return response
        else:
            response = await self._local_chat(conversation, message, facts, decision)
        if jev_usage:
            response["jevUsage"] = jev_usage
        return await self._save_local_reply(conversation, message, response)

    def record_route(self, action, milliseconds):
        self.counters["jevEvaluations"] += 1
        for route, field in (("SHORT_CIRCUIT_REJECT", "jevShortCircuits"),
                             ("FAST_PATH_CONFIRM", "jevConfirmPaths"), ("ESCALATE_HUMAN", "jevEscalations")):
            self.counters[field] += action == route
        self.jev_latencies.append(milliseconds)
        samples = sorted(self.jev_latencies)
        self.counters["jevLatencyP95Ms"] = round(samples[(95 * len(samples) + 99) // 100 - 1], 2)

    async def _local_chat(self, conversation: Conversation, message, facts, decision):
        name, arguments = await choose_local_tool(conversation, message)
        if name is None and arguments.get("clarify_order") and decision.target:
            name, arguments = "prepare_cancel_order", {"order_id": decision.target}
            if "取消" not in message or any(word in message for word in STATUS_QUESTION):
                name = "get_order_status"
        if name is None and arguments.get("clarify_order"):
            return self._response(conversation, "请提供要操作的唯一订单号。", status="needs_clarification")
        if not name:
            return self._response(conversation, "我可以查询商品库存、查看你的订单状态，并在你确认后取消待处理订单。")
        started = time.monotonic()
        reserved = await conversation.reserve_tool(name, arguments)
        if reserved != 1:
            reason, failure = self._reservation_failure(reserved)
            return self._handoff(conversation, message, [], {}, reason, failure)
        execution = await self.tools.execute(conversation, name, arguments, facts)
        calls = [execution.as_trace(name, arguments, started)]
        if execution.terminal:
            return self._handoff(conversation, message, calls, {},
                                 self._tool_handoff_reason(execution), execution.reply)
        if execution.confirmation:
            return self._response(conversation, execution.reply, calls, status="awaiting_confirmation",
                                  confirmation=execution.confirmation)
        return self._response(conversation, execution.reply, calls,
                              status="completed" if execution.result["ok"] else "needs_clarification")

    @staticmethod
    def _reservation_failure(reserved):
        if reserved == -1:
            return "repeated_tool_call", "重复调用了相同的工具，请稍后重试。"
        return "tool_rate_limit", "连续工具调用过多，请稍后重试。"

    @staticmethod
    def _tool_handoff_reason(execution):
        return "tool_unavailable" if execution.failure_class == "transient" else "tool_" + execution.failure_class

    def _handoff(self, conversation, message, calls, usage, reason, failure):
        return self._response(
            conversation, failure + " 建议联系人工客服继续处理；我没有执行订单变更。",
            calls, status="handoff", usage=usage,
            handoff={"reason": reason, "goal": message,
                     "completedTools": [item["name"] for item in calls if item["success"]], "failure": failure},
        )

    @staticmethod
    async def _revoke_unshown_confirmation(conversation, confirmation):
        if confirmation:
            try:
                await conversation.take_confirmation(confirmation["token"])
            except APIError:
                logger.warning("Could not revoke an unshown confirmation; it will expire")

    async def _finish_model_handoff(self, conversation, message, active, calls, usage, reason, failure, confirmation):
        await self._revoke_unshown_confirmation(conversation, confirmation)
        response = self._handoff(conversation, message, calls, usage, reason, failure)
        active.append({"role": "assistant", "content": response["message"]})
        await conversation.save_turn(active)
        response["sessionMode"] = conversation.mode
        return response

    @staticmethod
    def _skip_tools(active, calls):
        for skipped in calls:
            active.append({"role": "tool", "tool_call_id": skipped["id"],
                           "content": compact_json({"ok": False, "errorType": "skipped", "nextAction": "handoff"})})

    async def _model_chat(self, conversation: Conversation, message, history, order, facts, decision):
        evidence = facts.evidence()
        if order:
            evidence["recent_verified_order"] = order
        if decision.target:
            evidence["reference_candidate"] = decision.target
        state = compact_json(evidence) if any(value for value in evidence.values()) or facts.total_orders == 0 else ""
        allowed = [entry for entry in TOOLS if entry["function"]["name"] in decision.tools]
        active = [{"role": "user", "content": message}]
        usage = {}
        calls = []
        failures = {}
        confirmation = None
        confirmation_reply = ""
        for _ in range(MAX_MODEL_STEPS):
            try:
                completion = await self.gateway.complete(history, active, allowed, state)
            except BudgetExceeded:
                await self._revoke_unshown_confirmation(conversation, confirmation)
                raise
            except APIError as error:
                return await self._finish_model_handoff(
                    conversation, message, active, calls, usage, "provider_unavailable", error.message, confirmation,
                )
            self.counters["providerRetries"] += completion.retries
            for name, value in completion.usage.items():
                usage[name] = (usage.get(name, False) or value) if name == "cacheUsageReported" else usage.get(name, 0) + value
            output = completion.message
            model_calls = output.get("tool_calls", [])
            if not model_calls:
                answer = output["content"].strip() or "暂时无法生成回答，请换一种方式描述问题。"
                if failures:
                    answer = next(failures[call["name"]] for call in reversed(calls) if call["name"] in failures)
                elif confirmation:
                    if "取消成功" in answer or "已取消" in answer:
                        answer = confirmation_reply
                    elif confirmation_reply not in answer:
                        answer += "\n" + confirmation_reply
                elif ("取消成功" in answer or "已取消" in answer) and not any(
                    item["name"] == "get_order_status" and item["result"].get("status") == 2 for item in calls
                ):
                    answer = "如需取消订单，请提供订单号，核实后可提交取消申请。"
                active.append({"role": "assistant", "content": answer})
                await conversation.save_turn(active)
                status = "awaiting_confirmation" if confirmation else "answered"
                if failures:
                    status = "needs_clarification"
                extra = {"confirmation": confirmation} if confirmation else {}
                return self._response(conversation, answer, calls, status=status, usage=usage, **extra)

            active.append(output)
            for index, call in enumerate(model_calls):
                function = call["function"]
                name = function["name"]
                arguments = tool_arguments(name, function["arguments"]) if name in decision.tools else None
                started = time.monotonic()
                if name not in TOOL_INPUTS:
                    execution = ToolExecution.failure("unknown tool", "操作没有完成：暂不支持此请求。", "unsupported")
                elif arguments is None:
                    execution = ToolExecution.failure("invalid arguments", "查询没有完成：请求参数无效，请核对后重试。",
                                                      "invalid_arguments")
                elif confirmation and name == "prepare_cancel_order":
                    execution = ToolExecution.failure("confirmation already pending", "请先处理已生成的取消申请。",
                                                      "invalid_arguments")
                else:
                    reserved = await conversation.reserve_tool(name, arguments)
                    if reserved != 1:
                        reason, failure = self._reservation_failure(reserved)
                        self._skip_tools(active, model_calls[index:])
                        return await self._finish_model_handoff(
                            conversation, message, active, calls, usage, reason, failure, confirmation,
                        )
                    try:
                        execution = await self.tools.execute(conversation, name, arguments, facts)
                    except BudgetExceeded:
                        await self._revoke_unshown_confirmation(conversation, confirmation)
                        raise
                traced_arguments = arguments if arguments is not None else rejected_order_reference(name, function["arguments"])
                calls.append(execution.as_trace(name, traced_arguments, started))
                active.append({"role": "tool", "tool_call_id": call["id"], "content": execution.observation(name)})
                if execution.terminal:
                    self._skip_tools(active, model_calls[index + 1:])
                    return await self._finish_model_handoff(
                        conversation, message, active, calls, usage, self._tool_handoff_reason(execution),
                        execution.reply, confirmation,
                    )
                if execution.failure_class:
                    failures[name] = execution.reply
                else:
                    failures.pop(name, None)
                if execution.confirmation:
                    confirmation, confirmation_reply = execution.confirmation, execution.reply

        return await self._finish_model_handoff(
            conversation, message, active, calls, usage, "max_turns", "达到模型推理轮次上限。", confirmation,
        )

    async def confirm(self, user_id: int, payload: ConfirmRequest):
        if not payload.conversationId or not payload.token:
            raise APIError(400, "confirmation is invalid or expired")
        try:
            conversation = await self.sessions.open(user_id, payload.conversationId, sensitive=True)
        except APIError as error:
            if error.status == 400:
                raise APIError(400, "confirmation is invalid or expired") from error
            raise
        return await self._confirm(conversation, payload.token, count_tool=True)

    async def _confirm(self, conversation: Conversation, token: str, *, count_tool: bool):
        reply, call = await self.tools.confirm_cancellation(conversation, token)
        self.counters["confirmations"] += 1
        if count_tool:
            self.counters["toolCalls"] += 1
        response = self._response(conversation, reply, [call])
        try:
            await self._save_local_reply(conversation, "已确认取消申请", response)
        except APIError:
            logger.warning("Could not save confirmation turn after the order transaction committed")
        return response

    async def reset(self, user_id: int, conversation_id: str):
        await self.sessions.conversation(user_id, conversation_id).reset()
