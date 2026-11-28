import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from ..http import APIError

EVALUATION_BUDGET_HEADER = "X-OrderPilot-Token-Budget"
DEFAULT_LIVE_BUDGET = 500_000
GENERATION_RESERVE = 8192
_ledger = ContextVar("orderpilot_provider_ledger", default=None)


class BudgetExceeded(APIError):
    def __init__(self):
        super().__init__(429, "evaluation token budget exhausted before external call")


def reported_tokens(usage):
    if "totalTokens" in usage:
        return usage["totalTokens"]
    if "inputTokens" in usage and "outputTokens" in usage:
        return usage["inputTokens"] + usage["outputTokens"]
    return None


@dataclass
class AttemptLedger:
    limit: int | None
    attempts: list[dict] = field(default_factory=list)
    blocked: dict | None = None

    @property
    def charged(self):
        return sum(attempt.get("chargedTokens", attempt["reservedTokens"]) for attempt in self.attempts)

    def reserve(self, kind, model, number, request_bytes):
        reserve = request_bytes + (0 if kind == "embedding" else GENERATION_RESERVE)
        if self.limit is not None and reserve > self.limit - self.charged:
            self.blocked = {"kind": kind, "requiredTokens": reserve, "remainingTokens": max(0, self.limit - self.charged)}
            raise BudgetExceeded()
        entry = {"kind": kind, "model": model, "attempt": number, "httpStatus": None,
                 "usage": {}, "reservedTokens": reserve}
        self.attempts.append(entry)
        return entry


@contextmanager
def capture_attempts(request):
    if request.headers.get("X-OrderPilot-Evaluation") != "1":
        yield None
        return
    raw_limit = request.headers.get(EVALUATION_BUDGET_HEADER)
    if raw_limit is not None and (not raw_limit.isascii() or not raw_limit.isdecimal() or len(raw_limit) > 12):
        raise APIError(400, "invalid evaluation token budget")
    ledger = AttemptLedger(int(raw_limit) if raw_limit is not None else None)
    request.state.evaluation_ledger = ledger
    token = _ledger.set(ledger)
    try:
        yield ledger.attempts
    finally:
        _ledger.reset(token)


@contextmanager
def provider_attempt(kind, model, number=1, *, request_bytes):
    ledger = _ledger.get()
    if ledger is None:
        yield {}
        return
    entry = ledger.reserve(kind, model, number, request_bytes)
    started = time.monotonic()
    try:
        yield entry
        entry["outcome"] = "success"
    except BaseException as error:
        entry.update(outcome="failed", error=type(error.__cause__ or error).__name__)
        raise
    finally:
        total = reported_tokens(entry["usage"])
        entry["chargedTokens"] = entry["reservedTokens"] if total is None else total
        entry["usageUnknown"] = total is None
        entry["latencyMs"] = round((time.monotonic() - started) * 1000, 2)


def completion_usage(result):
    raw = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(raw, dict):
        return {}
    usage = {
        key: raw[wire]
        for wire, key in (("prompt_tokens", "inputTokens"), ("completion_tokens", "outputTokens"),
                          ("total_tokens", "totalTokens"))
        if type(raw.get(wire)) is int and raw[wire] >= 0
    }
    details = raw.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if type(cached) is int and cached >= 0:
        usage.update(cachedTokens=cached, cacheUsageReported=True)
    return usage


def evaluation_details(request):
    ledger = getattr(request.state, "evaluation_ledger", None)
    if ledger is None:
        return {}
    return {"evaluation": {"attempts": ledger.attempts, "chargedTokens": ledger.charged,
                           "budgetBlocked": ledger.blocked}}
