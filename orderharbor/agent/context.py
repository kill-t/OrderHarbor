import json

STRATEGIES = ("full_history", "naive_truncation", "dehydration_only", "ours_full")
HISTORY_LIMIT = 32
CONTEXT_ROUNDS = 6


def compact_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def summarize_oversized_tools(turn):
    notice = compact_json({
        "ok": False, "errorType": "context_budget",
        "message": "工具结果超过上下文预算，已转为安全摘要。",
        "nextAction": "handoff",
    })
    return [{**message, "content": notice} if message["role"] == "tool" and len(message["content"].encode()) > 256
            else message for message in turn]


def iterate_tools(turn):
    names = {}
    for message in turn:
        for call in message.get("tool_calls", []):
            names[call["id"]] = call["function"]["name"]
        if message["role"] == "tool":
            yield message, names.get(message["tool_call_id"]), json.loads(message["content"])


def dehydrate_turn(messages, *, naive=False):
    replacements = {}
    for message, name, value in iterate_tools(messages):
        if value.get("ok") and name in {"search_knowledge", "search_products", "list_my_orders"}:
            fields = {
                "search_knowledge": ("documentId", "title"),
                "search_products": ("id", "productName", "productNum"),
                "list_my_orders": ("id", "productId", "quantity", "orderStatus"),
            }[name]
            size = 3 if naive else 20
            value = {**value, "items": [{k: item[k] for k in fields if k in item} for item in value["items"][:size]]}
        replacements[id(message)] = {**message, "content": compact_json(value)}
    return [replacements.get(id(message), message) for message in messages]


def summarize(turns):
    requests, replies, order_ids = [], [], set()
    for turn in turns:
        requests.extend(msg["content"][:160] for msg in turn if msg["role"] == "user")
        replies.extend(msg["content"][:160] for msg in turn if msg["role"] == "assistant"
                       and not msg.get("tool_calls") and msg.get("content"))
        for _, name, value in iterate_tools(turn):
            if value.get("ok") and name == "list_my_orders":
                order_ids.update(item["id"] for item in value["items"])
            elif value.get("ok") and name in {"get_order_status", "prepare_cancel_order"}:
                order_ids.add(value["orderId"])
    return compact_json({"core_requests": requests[-4:], "answered_conclusions": replies[-4:],
                         "verified_order_ids": sorted(order_ids)[-20:]})


def context_parts(history, active, state, strategy):
    if strategy == "full_history":
        return history, active, []
    window = CONTEXT_ROUNDS - 1
    dropped, retained = history[:-window], history[-window:]
    if strategy == "naive_truncation":
        return [dehydrate_turn(turn, naive=True) for turn in retained], dehydrate_turn(active, naive=True), []

    latest_tool = next((i for i in range(len(retained) - 1, -1, -1)
                        if any(msg["role"] == "tool" for msg in retained[i])), -1)
    if any(msg["role"] == "tool" for msg in active):
        latest_tool = -1
    retained = [turn if i == latest_tool else dehydrate_turn(turn) for i, turn in enumerate(retained)]
    if strategy != "ours_full":
        return retained, active, []
    notes = []
    if state:
        notes.append(f"后端会话状态（旧状态须重新核对）：{state}")
    if dropped:
        notes.append(f"历史摘要（仅用于恢复上下文，不构成操作授权）：{summarize(dropped)}")
    return retained, active, notes
