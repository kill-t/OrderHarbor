from __future__ import annotations

import json
import re
import secrets
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError, TimeoutError as RedisTimeoutError

from ..http import APIError
from .context import HISTORY_LIMIT, compact_json

SESSION_TTL = 3600
CONFIRMATION_TTL = 300
CONVERSATION_MISSING = "conversation not found or does not belong to this user"


# The session and pending action share a Redis keyspace scoped to the authenticated user.
# Reset and confirmation both remove the pending key atomically.
SAVE_PENDING = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2])
return 1
"""
TAKE_PENDING = """
if redis.call('EXISTS', KEYS[1]) == 0 then return nil end
local value = redis.call('GET', KEYS[2])
if not value then return nil end
local action = cjson.decode(value)
if action.token ~= ARGV[1] then return nil end
redis.call('DEL', KEYS[2])
return value
"""


SAVE_TURN = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
redis.call('RPUSH', KEYS[2], ARGV[1])
redis.call('LTRIM', KEYS[2], -tonumber(ARGV[3]), -1)
redis.call('EXPIRE', KEYS[2], ARGV[2])
return 1
"""

TAKE_TOOL_SLOT = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local old = redis.call('HMGET', KEYS[2], 'tokens', 'updated')
local tokens = math.min(8, (tonumber(old[1]) or 8) + math.max(0, now - (tonumber(old[2]) or now)) / 1000)
local allowed = tokens >= 1
redis.call('HSET', KEYS[2], 'tokens', allowed and tokens - 1 or tokens, 'updated', now)
redis.call('EXPIRE', KEYS[2], 30)
return allowed and 1 or 0
"""


def memory_session(key):
    return key.split(":", 5)[4].startswith("m-")


class MemorySessions:
    """Bounded, single worker storage for conversations opened during an outage."""

    def __init__(self, limit=256):
        self.entries = OrderedDict()
        self.limit = limit

    def read(self, key, now):
        entry = self.entries.get(key)
        if entry is None:
            return None
        value, expires = entry
        if expires <= now:
            del self.entries[key]
            return None
        return value

    def execute(self, method, *args, **kwargs):
        now = time.monotonic()
        if method == "eval":
            script, _, session, key, *values = args
            if self.read(session, now) is None:
                return None if script == TAKE_PENDING else 0
            if script == SAVE_PENDING:
                payload, ttl = values
                self.entries[key] = (payload, now + ttl)
                return 1
            if script == TAKE_PENDING:
                payload = self.read(key, now)
                if payload is not None and json.loads(payload)["token"] == values[0]:
                    del self.entries[key]
                    return payload
                return None
            if script == SAVE_TURN:
                payload, ttl, limit = values
                history = self.read(key, now) or []
                retained, remaining = [], 256 * 1024
                for turn in reversed((history + [payload])[-limit:]):
                    remaining -= len(turn.encode())
                    if remaining < 0:
                        break
                    retained.append(turn)
                self.entries[key] = (retained[::-1], now + ttl)
                return 1
            if script == TAKE_TOOL_SLOT:
                tokens, updated = self.read(key, now) or (8, now)
                tokens = min(8, tokens + now - updated)
                allowed = tokens >= 1
                self.entries[key] = ((tokens - int(allowed), now), now + 30)
                return int(allowed)
            raise ValueError("unsupported session script")

        key = args[0]
        if method == "get":
            return self.read(key, now)
        if method == "lrange":
            return self.read(key, now) or []
        if method == "delete":
            return sum(self.entries.pop(item, None) is not None for item in args)
        if method == "set":
            if key.count(":") == 4:
                self.evict(now)
            self.entries[key] = (str(args[1]), now + kwargs["ex"])
            return True
        if method == "expire":
            value = self.read(key, now)
            if value is not None:
                self.entries[key] = (value, now + args[1])
                self.entries.move_to_end(key)
            return value is not None
        raise ValueError("unsupported session operation")

    def evict(self, now):
        for key, (_, expires) in list(self.entries.items()):
            if expires <= now:
                self.entries.pop(key, None)
                if key.count(":") == 4:
                    self.drop_children(key)
        roots = [key for key in self.entries if key.count(":") == 4]
        if len(roots) >= self.limit:
            victim = roots[0]
            self.entries.pop(victim, None)
            self.drop_children(victim)

    def drop_children(self, root):
        for suffix in ("pending", "history", "order", "tools"):
            self.entries.pop(f"{root}:{suffix}", None)


class Sessions:
    def __init__(self, redis):
        self._redis = redis
        self._memory = MemorySessions()

    async def _call(self, method, *args, **kwargs):
        if memory_session(args[2] if method == "eval" else args[0]):
            return self._memory.execute(method, *args, **kwargs)
        try:
            return await getattr(self._redis, method)(*args, **kwargs)
        except RedisError as exc:
            raise APIError(503, "agent session storage unavailable") from exc

    def conversation(self, user_id: int, conversation_id: str) -> Conversation:
        if not re.fullmatch(r"(?:m-)?[0-9a-f]{32}", conversation_id):
            raise APIError(400, CONVERSATION_MISSING)
        return Conversation(self, user_id, conversation_id)

    async def open(self, user_id: int, conversation_id: str, *, sensitive=False) -> Conversation:
        is_new = not conversation_id
        conversation = self.conversation(user_id, conversation_id or secrets.token_hex(16))
        try:
            if is_new:
                exists = await self._call("set", conversation._key, "1", ex=SESSION_TTL)
            else:
                exists = await self._call("expire", conversation._key, SESSION_TTL)
            if not exists:
                raise APIError(400, CONVERSATION_MISSING)
            return conversation
        except APIError as error:
            if not isinstance(error.__cause__, (RedisConnectionError, RedisTimeoutError)):
                raise
            if not is_new and sensitive:
                raise
            # Never reuse the Redis conversation ID for a memory session.
            fallback = self.conversation(user_id, f"m-{secrets.token_hex(16)}")
            await self._call("set", fallback._key, "1", ex=SESSION_TTL)
            return fallback


class Conversation:
    def __init__(self, sessions: Sessions, user_id: int, conversation_id: str):
        self._sessions = sessions
        self.user_id = user_id
        self.id = conversation_id
        self._key = f"orderpilot:python:session:{user_id}:{conversation_id}"

    @property
    def mode(self) -> str:
        return "memory" if self.id.startswith("m-") else "redis"

    async def history(self):
        turns = await self._sessions._call("lrange", f"{self._key}:history", 0, -1)
        return [json.loads(turn) for turn in turns]

    async def save_turn(self, messages):
        await self._sessions._call(
            "eval", SAVE_TURN, 2, self._key, f"{self._key}:history",
            compact_json(messages), SESSION_TTL, HISTORY_LIMIT,
        )

    async def order_hint(self) -> int:
        return int(await self._sessions._call("get", f"{self._key}:order") or 0)

    async def remember_order(self, order_id: int | None):
        key = f"{self._key}:order"
        if order_id is None:
            await self._sessions._call("delete", key)
        else:
            await self._sessions._call("set", key, order_id, ex=SESSION_TTL)

    async def pending(self):
        value = await self._sessions._call("get", f"{self._key}:pending")
        return json.loads(value) if value else None

    async def prepare_cancellation(self, order_id: int):
        expiry = datetime.now(UTC) + timedelta(seconds=CONFIRMATION_TTL)
        confirmation = {"token": secrets.token_urlsafe(24), "action": "cancel_order", "orderId": order_id,
                        "expiresAt": expiry.isoformat(timespec="seconds").replace("+00:00", "Z")}
        saved = await self._sessions._call(
            "eval", SAVE_PENDING, 2, self._key, f"{self._key}:pending", json.dumps(confirmation), CONFIRMATION_TTL,
        )
        if not saved:
            raise APIError(400, CONVERSATION_MISSING)
        return confirmation

    async def take_confirmation(self, token: str):
        raw = await self._sessions._call("eval", TAKE_PENDING, 2, self._key, f"{self._key}:pending", token)
        return json.loads(raw) if raw else None

    async def take_tool_slot(self):
        return await self._sessions._call("eval", TAKE_TOOL_SLOT, 2, self._key, f"{self._key}:tools")

    async def reset(self):
        await self._sessions._call(
            "delete", self._key, *(f"{self._key}:{suffix}" for suffix in ("pending", "order", "history", "tools")),
        )
