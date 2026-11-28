import time
from contextlib import contextmanager
from contextvars import ContextVar

_attempts = ContextVar("orderpilot_provider_attempts", default=None)


@contextmanager
def capture_attempts(request):
    if request.headers.get("X-OrderPilot-Evaluation") != "1":
        yield None
        return
    attempts = []
    request.state.provider_attempts = attempts
    token = _attempts.set(attempts)
    try:
        yield attempts
    finally:
        _attempts.reset(token)


@contextmanager
def provider_attempt(kind, model, number=1):
    attempts = _attempts.get()
    entry = {}
    if attempts is None:
        yield entry
        return
    entry.update(kind=kind, model=model, attempt=number, httpStatus=None, usage={})
    attempts.append(entry)
    started = time.monotonic()
    try:
        yield entry
        entry["outcome"] = "success"
    except BaseException as error:
        entry.update(outcome="failed", error=type(error.__cause__ or error).__name__)
        raise
    finally:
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
    attempts = getattr(request.state, "provider_attempts", None)
    return {"evaluation": {"attempts": attempts}} if attempts is not None else {}
