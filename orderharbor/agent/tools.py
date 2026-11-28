import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import OperationalError

from ..http import APIError
from .context import compact_json
from .sessions import Conversation

STATUS_TEXT = {0: "待处理", 1: "已完成", 2: "已取消"}
READ_TOOLS = {"search_products", "search_knowledge", "list_my_orders", "get_order_status"}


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


def tool_arguments(name: str, raw: str) -> dict | None:
    item = TOOL_INPUTS.get(name)
    if item is None:
        return None
    try:
        return item[1].model_validate_json(raw).model_dump()
    except ValidationError:
        return None


def trace(name, arguments, result, duration=0):
    return {"name": name, "arguments": arguments, "result": result,
            "durationMs": round(duration * 1000), "success": result["ok"]}


def is_transient_read(name, error: OperationalError):
    code = error.orig.args[0] if error.orig.args else None
    return name in READ_TOOLS and (error.connection_invalidated or code in (1205, 1213, 2006, 2013, 2055))


def model_observation(name, result):
    if name == "list_my_orders" and result.get("ok"):
        fields = ("id", "productId", "quantity", "orderStatus")
        result = {**result, "items": [{field: item[field] for field in fields} for item in result["items"]]}
    return compact_json(result)


class AgentTools:
    def __init__(self, products, orders, knowledge):
        self.products = products
        self.orders = orders
        self.knowledge = knowledge

    async def execute(self, conversation: Conversation, name, arguments, protected=(), *, retry_reads=False):
        try:
            return await self._execute(conversation, name, arguments, protected)
        except OperationalError as exc:
            if not retry_reads or not is_transient_read(name, exc):
                raise
        return await self._execute(conversation, name, arguments, protected)

    async def _execute(self, conversation, name, arguments, protected):
        if name == "search_products":
            page = await self.products.product_page(1, 100, arguments["keyword"], arguments["low_stock_only"])
            items = page["items"]
            return ({"ok": True, "items": items, "count": len(items), "lowStockThreshold": 10},
                    f"已查询到 {len(items)} 个符合条件的商品，详细库存见右侧工具调用结果。", None)
        if name == "search_knowledge":
            items = await self.knowledge.retrieve(arguments["query"])
            reply = f'{items[0]["title"]}：{items[0]["content"]}' if items else "知识库没有找到匹配规则，建议联系人工客服。"
            return {"ok": True, "found": bool(items), "items": items}, reply, None
        if name == "list_my_orders":
            page = await self.orders.order_page(conversation.user_id, arguments["page"], arguments["page_size"])
            items = page["items"]
            await conversation.remember_order(items[0]["id"] if page["total"] == 1 and len(items) == 1 else None)
            return {"ok": True, "items": items, "total": page["total"]}, f'已查询你的订单，共 {page["total"]} 条。', None

        order_id = arguments["order_id"]
        if name == "prepare_cancel_order" and order_id in protected:
            raise APIError(409, "this order is marked to be kept")
        try:
            order = await self.orders.owned_order(conversation.user_id, order_id)
        except APIError as exc:
            if exc.status == 404:
                await conversation.remember_order(None)
            raise
        await conversation.remember_order(order_id)
        status = order["orderStatus"]
        if name == "get_order_status":
            return ({"ok": True, "orderId": order_id, "productId": order["productId"],
                     "quantity": order["quantity"], "status": status, "statusText": STATUS_TEXT[status],
                     "canCancel": status == 0}, f"订单 {order_id} 当前状态是“{STATUS_TEXT[status]}”。", None)
        if status != 0:
            raise APIError(409, "only pending orders can be cancelled")
        confirmation = await conversation.prepare_cancellation(order_id)
        return ({"ok": True, "requiresConfirmation": True, "orderId": order_id,
                 "expiresAt": confirmation["expiresAt"]},
                f"订单 {order_id} 可以取消。该操作会恢复库存，请点击确认按钮后执行。", confirmation)

    async def confirm_cancellation(self, conversation: Conversation, token: str):
        confirmation = await conversation.take_confirmation(token)
        if not confirmation:
            raise APIError(400, "confirmation is invalid or expired")
        order_id = confirmation["orderId"]
        started = time.monotonic()
        await self.orders.update_order(conversation.user_id, order_id, 2)
        call = trace("cancel_my_pending_order", {"order_id": order_id}, {"ok": True, "orderId": order_id},
                     time.monotonic() - started)
        return f"订单 {order_id} 已取消，库存已经恢复。", call
