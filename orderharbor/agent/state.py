import re
from dataclasses import dataclass, field

from .context import iterate_tools

PROTECTED = re.compile(
    r"(?:不要动|不要操作|不能取消|别动|别取消|不要取消)\s*(?:订单)?\s*[#号:：]?\s*([0-9]{1,19})(?![0-9])"
)
PAUSE = ("先别取消", "先不要取消", "暂不取消", "先不取消", "暂缓取消")
RESUME = ("申请取消", "继续取消", "现在取消", "还是取消")
ADDRESS_LOCK = ("地址不能改", "地址不能修改", "不可修改地址", "不要改地址", "不要修改地址")
TARGET = re.compile(r"(?:订单|取消|是|查|查询)\s*[#号:：]?\s*([0-9]{1,19})(?![0-9])")


@dataclass
class Facts:
    orders: dict[int, int] = field(default_factory=dict)
    products: list[int] = field(default_factory=list)
    protected: set[int] = field(default_factory=set)
    failures: int = 0
    total_orders: int | None = None
    cancel_paused: bool = False
    address_locked: bool = False
    target_order: int = 0

    @classmethod
    def from_history(cls, history, message="", order_hint=0):
        facts = cls()
        for turn in history:
            facts.observe_turn(turn)
        return facts.for_request(message, order_hint)

    @classmethod
    def restore(cls, snapshot):
        return cls(
            orders=dict(snapshot.get("orders", [])),
            products=snapshot.get("products", []),
            protected=set(snapshot.get("protected", [])),
            failures=snapshot.get("failures", 0),
            total_orders=snapshot.get("total_orders"),
            cancel_paused=snapshot.get("cancel_paused", False),
            address_locked=snapshot.get("address_locked", False),
            target_order=snapshot.get("target_order", 0),
        )

    def snapshot(self):
        return {"orders": list(self.orders.items()), "products": self.products,
                "protected": sorted(self.protected), "failures": self.failures, "total_orders": self.total_orders,
                "cancel_paused": self.cancel_paused, "address_locked": self.address_locked,
                "target_order": self.target_order}

    def for_request(self, message, order_hint):
        facts = type(self).restore(self.snapshot())
        if order_hint:
            facts.orders.setdefault(order_hint, -1)
        facts.observe_user(message)
        return facts

    def observe_user(self, text):
        self.protected.update(map(int, PROTECTED.findall(text)))
        positive = PROTECTED.sub("", text)
        targets = set(TARGET.findall(positive))
        if len(targets) == 1:
            self.target_order = int(next(iter(targets)))
        if any(term in text for term in ADDRESS_LOCK):
            self.address_locked = True
        if any(term in text for term in PAUSE):
            self.cancel_paused = True
        elif "不要" not in text and "别取消" not in text and (
            any(term in positive for term in RESUME) or positive.startswith("取消订单")
        ):
            self.cancel_paused = False

    def observe_turn(self, turn):
        for message in turn:
            if message["role"] == "user":
                self.observe_user(message["content"])
        for _, name, result in iterate_tools(turn):
            if not result.get("ok"):
                if name in {"get_order_status", "prepare_cancel_order"} and result.get("error") in {
                    "order not found", "only pending orders can be cancelled", "this order is marked to be kept",
                }:
                    self.failures += 1
                continue
            self.failures = 0
            if name == "list_my_orders":
                self.total_orders = result["total"]
                for item in result["items"]:
                    self._remember_order(item["id"], item["orderStatus"])
            elif name in {"get_order_status", "prepare_cancel_order", "cancel_my_pending_order"}:
                status = result.get("status", 2 if name == "cancel_my_pending_order" else 0)
                self._remember_order(result["orderId"], status)
            elif name == "search_products":
                self.products = list(dict.fromkeys(item["id"] for item in result["items"]))[:20]

    def _remember_order(self, order_id, status):
        # A query which started before a terminal transition can finish after it.
        existing = self.orders.get(order_id)
        if existing in (1, 2) and status not in (1, 2):
            return
        self.orders.pop(order_id, None)
        self.orders[order_id] = status
        if len(self.orders) > 128:
            del self.orders[next(iter(self.orders))]

    def evidence(self):
        order_ids = list(self.orders)[-64:]
        return {
            "owned_orders": order_ids,
            "cancellable_orders": [i for i in order_ids if self.orders[i] == 0],
            "terminal_orders": [i for i in order_ids if self.orders[i] in (1, 2)],
            "protected_orders": sorted(self.protected)[-64:],
            "focused_products": self.products,
            "consecutive_failures": self.failures,
            "total_orders_at_last_query": self.total_orders,
            "target_order": self.target_order,
            "address_locked": self.address_locked,
            "cancel_paused": self.cancel_paused,
        }
