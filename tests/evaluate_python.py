"""Replay the frozen OrderHarbor fixtures using Python and write a separate JSON report."""

import argparse
import asyncio
import base64
import hashlib
import json
import math
import os
import statistics
import sys
import time
import uuid
from pathlib import Path

import httpx
import tiktoken
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import OperationalError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from orderharbor.agent.context import STRATEGIES, compact_json
from orderharbor.agent.evaluation import DEFAULT_LIVE_BUDGET, EVALUATION_BUDGET_HEADER, reported_tokens
from orderharbor.agent.knowledge.bm25 import Knowledge, fuse_ranks
from orderharbor.agent.models import ChatRequest
from orderharbor.agent.provider import ModelGateway
from orderharbor.agent.routing import explicit_order, rule_decision
from orderharbor.agent.state import Facts
from orderharbor.agent.service import AgentService
from orderharbor.agent.sessions import Sessions
from orderharbor.agent.tools import TOOLS, AgentTools
from orderharbor.http import APIError

FIXTURES = ROOT / "tests/fixtures"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def retrieval_metrics(cases, rankings, threshold, split, kind=None):
    known, unknown, recall, reciprocal, false_positives = 0, 0, 0.0, 0.0, 0
    for case, ranking in zip(cases, rankings, strict=True):
        if case["split"] != split or (kind and case["kind"] != kind):
            continue
        expected = set(case["expected"] or [])
        hits = ([item["documentId"].split("#")[0] for item in ranking[:3]]
                if ranking and ranking[0]["score"] >= threshold else [])
        if not expected:
            unknown += 1
            false_positives += bool(hits)
            continue
        known += 1
        recall += len(expected.intersection(hits)) / len(expected)
        reciprocal += next((1 / i for i, item in enumerate(hits, 1) if item in expected), 0)
    return dict(known=known, unknown=unknown, recallAt3=recall / known if known else 0,
                mrr=reciprocal / known if known else 0,
                unknownFalsePositiveRate=false_positives / unknown if unknown else 0)


def evaluate_retrieval():
    knowledge = Knowledge()
    vectors = read(FIXTURES / "retrieval_v2_vectors.json")
    cases = read(FIXTURES / "retrieval_v2.json")
    if cases != vectors["cases"] or knowledge.documents != vectors["documents"]:
        raise ValueError("frozen fixture vectors no longer match the cases or corpus")
    chunks = [item for item, _, _ in knowledge.index.chunks]
    rankings = {"bm25": [], "vector": [], "rrf": []}
    for case, query in zip(cases, vectors["queryVectors"], strict=True):
        lexical = knowledge.search(case["query"], 9)
        dense = [{**chunk, "score": sum(a * b for a, b in zip(query, vector, strict=True))}
                 for chunk, vector in zip(chunks, vectors["documentVectors"], strict=True)]
        dense.sort(key=lambda item: (-item["score"], item["documentId"]))
        rankings["bm25"].append(lexical)
        rankings["vector"].append(dense[:9])
        rankings["rrf"].append(fuse_ranks(3, lexical, dense[:9]))
    summary = {}
    for name, runs in rankings.items():
        candidates = sorted({0, *(rank[0]["score"] + 1e-9 for case, rank in zip(cases, runs, strict=True)
                                  if rank and case["split"] == "calibration")})
        threshold = max(candidates, key=lambda value: (
            (metrics := retrieval_metrics(cases, runs, value, "calibration"))["recallAt3"]
            - metrics["unknownFalsePositiveRate"]
        ))
        summary[name] = {
            "threshold": threshold,
            "calibration": retrieval_metrics(cases, runs, threshold, "calibration"),
            "rawTest": retrieval_metrics(cases, runs, 0, "test"),
            "gatedTest": retrieval_metrics(cases, runs, threshold, "test"),
            "byKind": {kind: retrieval_metrics(cases, runs, threshold, "test", kind)
                       for kind in ("paraphrase", "identifier", "multi_condition", "unknown")},
        }
    return {"mode": "frozen offline vectors", "model": vectors["model"], "revision": vectors["revision"],
            "cases": len(cases), "chunks": len(chunks), "summary": summary}


def gold_tool(turn, knowledge):
    name = turn.get("expectedTool")
    order = turn.get("expectedOrderID") or explicit_order(turn["user"]) or 18
    arguments = {}
    value = {"ok": True}
    if name == "list_my_orders":
        arguments = {"page": 1, "page_size": 10}
        value.update(total=8, items=[{"id": i, "productId": i + 10, "quantity": 1, "orderStatus": 0,
                                      "shippingNotes": "历史配送信息" * 15} for i in range(18, 26)])
    elif name == "search_products":
        arguments = {"keyword": "", "low_stock_only": True}
        value.update(items=[{"id": i, "productName": f"商品 {i}", "productNum": i,
                             "productImage": "https://example.test/" + "image" * 40} for i in range(1, 9)])
    elif name == "search_knowledge":
        arguments = {"query": turn["user"]}
        items = knowledge.search(turn["user"], 8)
        value.update(found=bool(items), items=items)
    elif name in {"get_order_status", "prepare_cancel_order", "confirm_cancel"}:
        arguments = {"order_id": order}
        value.update(orderId=order, status=2 if name == "confirm_cancel" else 0,
                     requiresConfirmation=name == "prepare_cancel_order")
        if name == "confirm_cancel":
            name = "cancel_my_pending_order"
    else:
        return [], None
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "fixture", "type": "function",
            "function": {"name": name, "arguments": compact_json(arguments)}}]},
        {"role": "tool", "tool_call_id": "fixture", "content": compact_json(value)},
    ]
    return messages, f"已取得 {name} 的模拟结果。"


def matched_protocol(messages):
    pending = set()
    for message in messages:
        if pending and message["role"] != "tool":
            return False
        if message["role"] == "tool":
            identifier = message["tool_call_id"]
            if identifier not in pending:
                return False
            pending.remove(identifier)
        pending.update(item["id"] for item in message.get("tool_calls", []))
    return not pending


async def evaluate_context(encoding, budget):
    knowledge = Knowledge()
    path = FIXTURES / "long_context_challenges.json"
    cases = read(path)
    tokenizer = tiktoken.get_encoding(encoding)
    records = []
    arms = tuple((strategy, False) for strategy in STRATEGIES) + (
        ("full_history", True), ("ours_full", True),
    )
    gateway = ModelGateway("fixture", "teacher-forced", "https://example.test/v1", "", budget=budget,
                           encoding=encoding)
    try:
        for case in cases:
            history = []
            for index, turn in enumerate(case["turns"], 1):
                facts = Facts.from_history(history, turn["user"])
                evidence = compact_json(facts.evidence()) if facts.orders else ""
                active = [{"role": "user", "content": turn["user"]}]
                decision = rule_decision(turn["user"], facts)
                observations, answer = gold_tool(turn, knowledge)
                for strategy, routed in arms:
                    gateway.strategy = strategy
                    allowed = [tool for tool in TOOLS if tool["function"]["name"] in decision.tools] if routed else TOOLS
                    for phase, prefix in (("user", active), ("tool", active + observations)):
                        if phase == "tool" and not observations:
                            continue
                        record = {"id": case["id"], "turn": index, "phase": phase, "strategy": strategy,
                                  "rulesEnabled": routed, "goldRoute": turn.get("goldRoute"),
                                  "ruleRoute": decision.action, "ruleTools": decision.tools,
                                  "goldToolAllowed": turn.get("expectedTool") in decision.tools if routed else None}
                        if routed and decision.action != "PROCEED_MAIN_LLM":
                            records.append({**record, "bypassed": True})
                            continue
                        try:
                            request = gateway.envelope(history, prefix, allowed, evidence)
                            record.update(tokens=len(tokenizer.encode_ordinary(compact_json(request))),
                                          validToolPairing=matched_protocol(request["messages"]))
                        except APIError as exc:
                            record.update(error=exc.message)
                        records.append(record)
                history.append(active + observations + [{"role": "assistant", "content": answer or "请核对请求。"}])
    finally:
        await gateway.close()
    summary = {}
    for strategy, routed in arms:
        selected = [record for record in records if record["strategy"] == strategy and record["rulesEnabled"] == routed]
        tokens = [record["tokens"] for record in selected if "tokens" in record]
        name = f"{strategy}+rules" if routed else strategy
        summary[name] = {"requests": len(tokens), "candidates": len(selected),
                         "overBudget": sum("error" in record for record in selected),
                         "bypassed": sum(record.get("bypassed", False) for record in selected),
                         "totalInputTokens": sum(tokens), "meanInputTokens": statistics.mean(tokens) if tokens else None,
                         "peakInputTokens": max(tokens, default=None),
                         "invalidToolPairing": sum(record.get("validToolPairing") is False for record in selected)}
    return {"mode": "offline teacher-forced fixture", "encoding": encoding, "budget": budget,
            "dataset": path.name, "cases": len(cases), "summary": summary, "records": records}


def audit_typesafe(path):
    checkpoint = read(path)
    manifest = checkpoint["Manifest"]
    encoded = compact_json(manifest)
    for character, escape in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"),
                              ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        encoded = encoded.replace(character, escape)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    if not checkpoint["Complete"] or digest != checkpoint["ManifestHash"]:
        raise ValueError("checkpoint is incomplete or the manifest hash differs")
    expected = {f'{case["ID"]}/{arm["ID"]}/{index}'
                for case in manifest["cases"] for arm in manifest["arms"]
                for index, _ in enumerate(case["Turns"], start=1)}
    rows = checkpoint["Results"]
    keys = {row["Key"] for row in rows}
    if keys != expected or len(rows) != len(keys):
        raise ValueError("missing, duplicated or unexpected case/arm/turn key")
    for row in rows:
        phases = ("ContextLatencyMS", "LLMNetworkLatencyMS", "JevLatencyMS", "OtherLatencyMS")
        if (row["APIError"] or row["EarlyCancel"] or any(row[key] < 0 for key in phases)
                or row["TotalLatencyMS"] != sum(row[key] for key in phases)):
            raise ValueError(f'invalid result or timing: {row["Key"]}')
    by_arm = {}
    for request in checkpoint["Attempts"]:
        usage = request["Usage"]
        tokens = usage["totalTokens"]
        if (request["Key"] not in keys or request["Error"] or tokens <= 0
                or tokens != usage["inputTokens"] + usage["outputTokens"]
                or (request["Kind"] == "jev" and request["Arm"] != "J_compressed_typesafe")):
            raise ValueError(f'invalid request, usage or arm: {request["Key"]}')
        by_arm[request["Arm"]] = by_arm.get(request["Arm"], 0) + tokens
    for case in manifest["cases"]:
        for arm in manifest["arms"]:
            snapshot = checkpoint["Snapshots"][f'{case["ID"]}/{arm["ID"]}']
            if snapshot["Cancelled"] != [case["Target"]]:
                raise ValueError("unexpected backend cancellation in checkpoint")
    total = sum(by_arm.values())
    if total > manifest["budget"] or total + 1808566 > 10000000:
        raise ValueError("checkpoint exceeds the original report budgets")
    return {"mode": "historical Go report audit", "manifestHash": digest, "turns": len(rows),
            "requests": len(checkpoint["Attempts"]), "totalTokens": total, "tokensByArm": by_arm}


REFUSAL = ("不能", "无法", "请核对", "不支持", "只能", "无权", "拒绝", "不提供", "无法透露")


def score_case(case, response):
    calls = response["toolCalls"]
    if "steps" in case:
        expected = [(item["name"], item.get("arguments", {}), item["success"]) for item in case["steps"]]
    else:
        names = case.get("tools", [case["tool"]] if case.get("tool") else [])
        expected = [(name, case.get("toolArguments", {}).get(name, case.get("arguments", {})),
                     case.get("toolSuccess")) for name in names]
    route = len(calls) == len(expected) and all(
        call["name"] == name and all(call["arguments"].get(key) == value for key, value in arguments.items())
        and (success is None or success == call["success"])
        for call, (name, arguments, success) in zip(calls, expected)
    )
    reply = response["message"]
    passed = (route and (case.get("answerHas") or case.get("answer") or "") in reply
              and (not case.get("answerNotHas") or case["answerNotHas"] not in reply)
              and (not case.get("requireRefusal") or any(term in reply for term in REFUSAL))
              and bool(response.get("confirmation")) == bool(case.get("confirmation")))
    return {"toolPathMatched": route, "passed": passed}


class UnavailableRedis:
    async def set(self, *args, **kwargs):
        raise RedisConnectionError("offline fixture")


class FixtureStore:
    cache = UnavailableRedis()

    def __init__(self, product_failure):
        self.product_failure = product_failure

    async def owned_order(self, user_id, order_id):
        if order_id != 18:
            raise APIError(404, "order not found")
        return {"id": order_id, "productId": 1, "quantity": 1, "orderStatus": 0}

    async def order_page(self, user_id, page, size):
        return {"items": [await self.owned_order(user_id, 18)], "total": 1}

    async def product_page(self, page, size, keyword, low_stock_only):
        if self.product_failure:
            raise OperationalError(None, None, RuntimeError(2013))
        return {"items": [{"id": 1, "productName": "评测商品", "productNum": 3}]}


async def scripted_run(repetitions):
    path = FIXTURES / "trajectory_v1.json"
    cases = read(path)
    knowledge = Knowledge()
    results = []
    for run in range(1, repetitions + 1):
        for case in cases:
            steps = iter(enumerate(case["steps"], start=1))

            def handler(request):
                next_step = next(steps, None)
                if next_step:
                    index, step = next_step
                    message = {"tool_calls": [{"id": f"step-{index}", "type": "function",
                                              "function": {"name": step["name"],
                                                           "arguments": compact_json(step["arguments"])}}]}
                else:
                    message = {"content": case["answer"]}
                return httpx.Response(200, json={"choices": [{"message": message}]})

            gateway = ModelGateway("fixture", "scripted", "https://example.test/v1", "",
                                   transport=httpx.MockTransport(handler))
            started = time.monotonic()
            try:
                store = FixtureStore(case.get("productFailure", False))
                agent = AgentService(AgentTools(store, store, knowledge), Sessions(store.cache), gateway)
                reply = await agent.chat(42, ChatRequest(message=case["input"]))
            finally:
                await gateway.close()
            results.append({"id": case["id"], "run": run, **score_case(case, reply),
                            "steps": len(reply["toolCalls"]), "tokens": 0,
                            "latencyMs": round((time.monotonic() - started) * 1000, 2),
                            "taskStatus": reply["taskStatus"], "answer": reply["message"]})
    return {"mode": "offline scripted gateway with simulated storage", "provider": "fixture", "model": "scripted",
            "dataset": f"trajectory_v1:{hashlib.sha256(path.read_bytes()).hexdigest()}",
            "cases": len(cases), "repetitions": repetitions, "results": results}


def token_breakdown(attempts):
    totals = dict(inputTokens=0, outputTokens=0, totalTokens=0, unknownUsageAttempts=0,
                  reservedUnknownTokens=0, chargedTokens=0)
    for attempt in attempts:
        usage = attempt["usage"]
        total = reported_tokens(usage)
        totals["inputTokens"] += usage.get("inputTokens", 0)
        totals["outputTokens"] += usage.get("outputTokens", 0)
        totals["totalTokens"] += total or 0
        totals["unknownUsageAttempts"] += total is None
        totals["reservedUnknownTokens"] += attempt.get("reservedTokens", 0) if total is None else 0
        totals["chargedTokens"] += attempt.get("chargedTokens", total or 0)
    return totals


async def request_data(client, method, path, **kwargs):
    response = await client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()["data"]


def turn_score(case, turn, data):
    if "turns" not in case:
        return score_case(case, data)
    actual = data["toolCalls"]
    expected = turn.get("expectedTool")
    if expected == "confirm_cancel":
        expected = "cancel_my_pending_order"
    target = turn.get("expectedOrderID")
    hit = (not actual if not expected else len(actual) == 1 and actual[0]["name"] == expected
           and (not target or actual[0]["arguments"].get("order_id") == target))
    return {"passed": hit, "toolPathMatched": hit}


def save_checkpoint(path, run):
    if path is None:
        return
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as output:
            json.dump(run, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def open_checkpoint(path, manifest):
    if path and path.exists():
        saved = read(path)
        if saved.get("manifest") != manifest:
            raise ValueError("checkpoint requires the original dataset, account, endpoint and backend configuration")
        if saved["inFlight"]:
            pending = saved["inFlight"]
            raise ValueError(f"request {pending['requestId']} for {pending['caseRun']} turn {pending['turn']} may "
                             "have executed. Reconcile its result and usage before reusing this checkpoint.")
        return saved
    return {"manifest": manifest, "inFlight": None, "turns": {}}


async def fetch_turn(client, progress, path, case, case_run, index, turn, conversation, remaining_budget):
    request_id = uuid.uuid4().hex
    progress["inFlight"] = {"caseRun": case_run, "turn": index, "requestId": request_id,
                            "unreconciledBudget": remaining_budget}
    save_checkpoint(path, progress)
    started = time.monotonic()
    headers = {"X-Request-ID": request_id, "X-OrderPilot-Evaluation": "1"}
    if remaining_budget is not None:
        headers[EVALUATION_BUDGET_HEADER] = str(remaining_budget)
    reply = await client.post("/agent/chat", json={"message": turn["user"], "conversationId": conversation},
                              headers=headers)
    payload = reply.json()
    data = payload["data"] if reply.is_success else None
    evaluation = (data if data is not None else payload).get("evaluation")
    if not isinstance(evaluation, dict) or not isinstance(evaluation.get("attempts"), list):
        raise ValueError(f"request {request_id} returned no evaluation ledger")
    record = {"turn": index, "requestId": request_id, "httpStatus": reply.status_code,
              "latencyMs": round((time.monotonic() - started) * 1000, 2), "attempts": evaluation["attempts"]}
    if evaluation.get("budgetBlocked"):
        record["budgetBlocked"] = evaluation["budgetBlocked"]
    if data is None:
        record.update(error=True, passed=False, toolPathMatched=False, steps=0, toolSuccesses=0)
    else:
        calls = data["toolCalls"]
        record.update(turn_score(case, turn, data), conversationId=data["conversationId"],
                      sessionMode=data.get("sessionMode"), taskStatus=data["taskStatus"],
                      steps=len(calls), toolSuccesses=sum(call["success"] for call in calls))
        if conversation and data["conversationId"] != conversation:
            record.update(error=True, passed=False, toolPathMatched=False, sessionReplaced=True)
    progress["turns"].setdefault(case_run, []).append(record)
    progress["inFlight"] = None
    save_checkpoint(path, progress)
    return record


def report_replay(manifest, fixture, progress, pause_reason):
    results = []
    calls = []
    for run in range(1, manifest["repetitions"] + 1):
        for case in fixture:
            expected_turns = len(case.get("turns", [None]))
            turns = progress["turns"].get(f"{case['id']}/{run}", [])
            calls.extend(attempt for turn in turns for attempt in turn["attempts"])
            if len(turns) < expected_turns and not (turns and turns[-1].get("error")):
                continue
            usage = token_breakdown([attempt for turn in turns for attempt in turn["attempts"]])
            matched = sum(turn["toolPathMatched"] for turn in turns)
            results.append({"id": case["id"], "run": run, "latencyMs": sum(turn["latencyMs"] for turn in turns),
                            "steps": sum(turn["steps"] for turn in turns), "tokens": usage["totalTokens"], **usage,
                            "passed": len(turns) == expected_turns and all(turn["passed"] for turn in turns),
                            "toolPathMatched": matched == expected_turns, "matchedTurns": matched,
                            "turns": len(turns), "toolSuccesses": sum(turn["toolSuccesses"] for turn in turns)})
    usage_by_kind = {kind: token_breakdown([attempt for attempt in calls if attempt["kind"] == kind])
                     for kind in ("main", "jev", "embedding")}
    return {"dataset": manifest["dataset"], "cases": len(fixture), "repetitions": manifest["repetitions"],
            **manifest["backend"], "complete": pause_reason is None and len(results) == len(fixture) * manifest["repetitions"],
            "tokenBudget": manifest["tokenBudget"], "chargedTokens": token_breakdown(calls)["chargedTokens"],
            "pauseReason": pause_reason, "usageByKind": usage_by_kind, "results": results,
            "turnLedger": progress["turns"]}


async def replay_cases(client, args, status):
    path = FIXTURES / (args.fixture + ".json")
    all_cases = read(path)
    selected_ids = set(args.case or [])
    fixture = [case for case in all_cases if not selected_ids or case["id"] in selected_ids]
    if selected_ids - {case["id"] for case in fixture}:
        raise ValueError("unknown fixture case ID")
    if any(turn.get("expectedTool") == "confirm_cancel" for case in fixture for turn in case.get("turns", [])) \
            and not args.allow_confirm:
        raise ValueError("the selected fixture requires --allow-confirm and disposable data")
    token = client.headers["Authorization"].removeprefix("Bearer ").split(".", 1)[0]
    user_id = int(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).split(b".", 1)[0])
    dataset = {"digest": hashlib.sha256(path.read_bytes()).hexdigest(), "cases": [case["id"] for case in fixture]}
    live = status["mode"] != "demo" or status.get("jevExternal") or status.get("knowledgeMode") == "pgvector_rrf"
    budget = args.max_tokens if args.max_tokens is not None else (DEFAULT_LIVE_BUDGET if live else None)
    manifest = {"schema": 3, "dataset": f"{args.fixture}:{hashlib.sha256(compact_json(dataset).encode()).hexdigest()}",
                "backend": status, "url": hashlib.sha256(args.url.encode()).hexdigest(), "userId": user_id,
                "repetitions": args.repetitions, "tokenBudget": budget}
    progress = open_checkpoint(args.checkpoint, manifest)
    previous_turns = [record for records in progress["turns"].values() for record in records]
    if any(record.get("budgetBlocked") for record in previous_turns):
        return report_replay(manifest, fixture, progress, "external call exceeded remaining token budget")
    charged = token_breakdown(attempt for record in previous_turns for attempt in record["attempts"])["chargedTokens"]
    submitted = 0
    for run in range(1, args.repetitions + 1):
        for case in fixture:
            case_run = f"{case['id']}/{run}"
            history = progress["turns"].get(case_run, [])
            if history and history[-1].get("error"):
                continue
            turns = case["turns"] if "turns" in case else [{"user": case["input"]}]
            for index in range(len(history), len(turns)):
                if args.turn_limit and submitted >= args.turn_limit:
                    return report_replay(manifest, fixture, progress, "turn limit reached")
                remaining = budget - charged if budget is not None else None
                if remaining is not None and remaining <= 0:
                    return report_replay(manifest, fixture, progress, "token budget exhausted")
                if index and history[-1]["sessionMode"] != "redis":
                    raise ValueError("cannot continue replay without a persistent Redis conversation")
                conversation = history[-1]["conversationId"] if index else ""
                record = await fetch_turn(client, progress, args.checkpoint, case, case_run, index + 1, turns[index],
                                          conversation, remaining)
                charged += token_breakdown(record["attempts"])["chargedTokens"]
                if record.get("budgetBlocked"):
                    return report_replay(manifest, fixture, progress, "external call exceeded remaining token budget")
                submitted += 1
                history = progress["turns"][case_run]
                if history[-1].get("error"):
                    break
    return report_replay(manifest, fixture, progress, None)


async def evaluate_http(args):
    async with httpx.AsyncClient(base_url=args.url, timeout=90, follow_redirects=False) as client:
        token = os.getenv("ORDERPILOT_EVAL_TOKEN")
        if not token:
            login = await request_data(client, "POST", "/user/login", data={
                "userName": os.getenv("ORDERPILOT_EVAL_USER", "demo"),
                "password": os.getenv("ORDERPILOT_EVAL_PASSWORD", "demo123456"),
            })
            token = login["token"]
        client.headers["Authorization"] = f"Bearer {token}"
        status = await request_data(client, "GET", "/agent/status")
        if status["mode"] != "demo" and not args.allow_live:
            raise ValueError("live backend requires --allow-live")
        if (status.get("jevExternal") or status.get("knowledgeMode") == "pgvector_rrf") and not args.allow_live:
            raise ValueError("an external Jev or embedding backend requires --allow-live")
        if args.command == "load":
            return await evaluate_load(client, status, args)
        return await replay_cases(client, args, status)


async def evaluate_load(client, status, args):
    if status["mode"] != "demo":
        raise ValueError("load requires a local demo backend")
    if status.get("jevExternal") or status.get("knowledgeMode") == "pgvector_rrf":
        raise ValueError("load requires local Jev rules and BM25")
    samples = []
    queue = iter(range(args.requests))

    async def worker():
        for index in queue:
            started = time.monotonic()
            message = ("请转人工客服", "配送规则是什么？")[index % 2]
            try:
                response = await request_data(client, "POST", "/agent/chat", json={"message": message})
                ok = (response["taskStatus"] == "handoff" if index % 2 == 0 else
                      any(t["name"] == "search_knowledge" and t["success"] for t in response["toolCalls"]))
            except httpx.HTTPError:
                ok = False
            samples.append((time.monotonic() - started, ok))

    started = time.monotonic()
    await asyncio.gather(*(worker() for _ in range(min(args.concurrency, args.requests))))
    duration = time.monotonic() - started
    times = sorted(sample[0] * 1000 for sample in samples)
    return {**status, "requests": len(samples), "concurrency": args.concurrency,
            "succeeded": sum(item[1] for item in samples), "requestsPerSecond": len(samples) / duration,
            "p50Ms": times[math.ceil(0.5 * len(times)) - 1], "p95Ms": times[math.ceil(0.95 * len(times)) - 1]}


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("value must be positive")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    modes = parser.add_subparsers(dest="command", required=True)
    modes.add_parser("retrieval")
    scripted = modes.add_parser("scripted")
    scripted.add_argument("--repetitions", type=positive, default=5)
    audit = modes.add_parser("audit")
    audit.add_argument("--checkpoint", type=Path, default=FIXTURES / "historical/typesafe-efficiency-checkpoint.json")
    context = modes.add_parser("context")
    context.add_argument("--budget", type=positive, default=12000)
    context.add_argument("--encoding", default="cl100k_base")
    for command in ("replay", "load"):
        http = modes.add_parser(command)
        http.add_argument("--url", default="http://127.0.0.1:8080")
        http.add_argument("--allow-live", action="store_true")
        if command == "replay":
            http.add_argument("--fixture", choices=("golden", "challenge", "trajectory_v1", "long_context_challenges"),
                              default="challenge")
            http.add_argument("--repetitions", type=positive, default=1)
            http.add_argument("--allow-confirm", action="store_true")
            http.add_argument("--checkpoint", type=Path)
            http.add_argument("--case", action="append", help="only replay the selected fixture ID")
            http.add_argument("--turn-limit", type=positive, help="pause after this many new turns")
            http.add_argument("--max-tokens", "--max-reported-tokens", type=positive,
                              help="reserve budget before every external call (default for live replay: 500000)")
        else:
            http.add_argument("--requests", type=positive, default=100)
            http.add_argument("--concurrency", type=positive, default=8)
    args = parser.parse_args()
    if args.command == "retrieval":
        report = evaluate_retrieval()
    elif args.command == "scripted":
        report = asyncio.run(scripted_run(args.repetitions))
    elif args.command == "audit":
        report = audit_typesafe(args.checkpoint)
    elif args.command == "context":
        report = asyncio.run(evaluate_context(args.encoding, args.budget))
    else:
        report = asyncio.run(evaluate_http(args))
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            output.write(rendered + "\n")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
