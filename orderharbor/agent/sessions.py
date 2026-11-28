from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError, TimeoutError as RedisTimeoutError

from ..http import APIError
from .context import HISTORY_LIMIT, compact_json
from .state import Facts

SESSION_TTL = 3600
CONFIRMATION_TTL = 300
TOOL_TTL = 120
TOOL_CAPACITY = 5
CONVERSATION_MISSING = "conversation not found or does not belong to this user"
SESSION_UNAVAILABLE = "agent session storage unavailable"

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
LOAD_TURN_STATE = """
if redis.call('EXISTS', KEYS[1]) == 0 then return nil end
return {redis.call('GET', KEYS[2]) or '', redis.call('GET', KEYS[3]) or '',
        redis.call('LRANGE', KEYS[4], 0, -1)}
"""
SAVE_TURN = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if redis.call('LPOS', KEYS[4], ARGV[1]) then return 2 end
local state = redis.call('GET', KEYS[3])
local version = state and cjson.decode(state).version or 0
if version ~= tonumber(ARGV[2]) then return -1 end
redis.call('RPUSH', KEYS[2], ARGV[3])
redis.call('LTRIM', KEYS[2], -tonumber(ARGV[5]), -1)
redis.call('EXPIRE', KEYS[2], ARGV[4])
redis.call('SET', KEYS[3], ARGV[6], 'EX', ARGV[4])
redis.call('RPUSH', KEYS[4], ARGV[1])
redis.call('LTRIM', KEYS[4], -tonumber(ARGV[5]), -1)
redis.call('EXPIRE', KEYS[4], ARGV[4])
return 1
"""
RESERVE_TOOL = """
if redis.call('EXISTS', KEYS[1]) == 0 then return -2 end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local capacity = tonumber(ARGV[2])
local old = redis.call('HMGET', KEYS[2], 'tokens', 'updated')
local tokens = math.min(capacity, (tonumber(old[1]) or capacity) + math.max(0, now - (tonumber(old[2]) or now)))
local allowed = tokens >= 1
redis.call('HSET', KEYS[2], 'tokens', allowed and tokens - 1 or tokens, 'updated', now)
redis.call('EXPIRE', KEYS[2], 30)
if not allowed then return 0 end
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
if redis.call('ZSCORE', KEYS[3], ARGV[1]) then return -1 end
redis.call('ZADD', KEYS[3], now + tonumber(ARGV[3]), ARGV[1])
redis.call('EXPIRE', KEYS[3], tonumber(ARGV[3]))
return 1
"""


def _disconnected(error):
    return isinstance(error.__cause__, (RedisConnectionError, RedisTimeoutError))


@dataclass
class _LocalConversation:
    expires: float
    history: list = field(default_factory=list)
    facts: Facts = field(default_factory=Facts)
    version: int = 0
    hint: int = 0
    hint_dirty: bool = False
    pending: dict | None = None
    pending_expires: float = 0
    queued: OrderedDict = field(default_factory=OrderedDict)
    fingerprints: dict[str, float] = field(default_factory=dict)
    tokens: float = TOOL_CAPACITY
    updated: float = field(default_factory=time.monotonic)

    def update_snapshot(self, version, facts, history):
        if version >= self.version and not self.queued:
            self.version = version
            self.facts = facts
            self.history = _bounded_history(history)

    def add_turn(self, messages):
        self.facts.observe_turn(messages)
        self.history = _bounded_history([*self.history, messages])

    def reserve_tool(self, fingerprint, *, remote_allowed=False):
        now = time.monotonic()
        self.fingerprints = {key: expiry for key, expiry in self.fingerprints.items() if expiry > now}
        self.tokens = min(TOOL_CAPACITY, self.tokens + now - self.updated)
        self.updated = now
        if self.tokens < 1 and not remote_allowed:
            return 0
        self.tokens = max(0, self.tokens - 1)
        if fingerprint in self.fingerprints and not remote_allowed:
            return -1
        self.fingerprints[fingerprint] = now + TOOL_TTL
        return 1


def _bounded_history(history):
    retained = []
    remaining = 256 * 1024
    for turn in reversed(history[-HISTORY_LIMIT:]):
        remaining -= len(compact_json(turn).encode())
        if remaining < 0:
            break
        retained.append(turn)
    return retained[::-1]


class Sessions:
    def __init__(self, redis):
        self._redis = redis
        self._local: OrderedDict[str, _LocalConversation] = OrderedDict()

    async def _call(self, method, *args, **kwargs):
        try:
            return await getattr(self._redis, method)(*args, **kwargs)
        except RedisError as error:
            raise APIError(503, SESSION_UNAVAILABLE) from error

    def _cached(self, key):
        local = self._local.get(key)
        if local and local.expires <= time.monotonic():
            del self._local[key]
            return None
        return local

    def _touch(self, key):
        local = self._cached(key)
        if local is None:
            local = _LocalConversation(time.monotonic() + SESSION_TTL)
            self._local[key] = local
        local.expires = time.monotonic() + SESSION_TTL
        self._local.move_to_end(key)
        if len(self._local) > 256:
            self._local.popitem(last=False)
        return local

    def conversation(self, user_id: int, conversation_id: str, *, sensitive=True) -> Conversation:
        if not re.fullmatch(r"(?:m-)?[0-9a-f]{32}", conversation_id):
            raise APIError(400, CONVERSATION_MISSING)
        return Conversation(self, user_id, conversation_id, sensitive=sensitive)

    async def open(self, user_id: int, conversation_id: str, *, sensitive=False) -> Conversation:
        is_new = not conversation_id
        conversation = self.conversation(user_id, conversation_id or secrets.token_hex(16), sensitive=sensitive)
        if conversation.in_memory:
            conversation._require_local()
            self._touch(conversation._key)
            return conversation
        try:
            if is_new:
                exists = await self._call("set", conversation._key, "1", ex=SESSION_TTL)
            else:
                exists = await self._call("expire", conversation._key, SESSION_TTL)
            if not exists:
                self._local.pop(conversation._key, None)
                raise APIError(400, CONVERSATION_MISSING)
            self._touch(conversation._key)
            await conversation._flush_local_turns()
            return conversation
        except APIError as error:
            if not _disconnected(error):
                raise
            if not is_new:
                if sensitive or not self._cached(conversation._key):
                    raise
                conversation._degraded = True
                self._touch(conversation._key)
                return conversation
            fallback = self.conversation(user_id, f"m-{secrets.token_hex(16)}", sensitive=sensitive)
            self._touch(fallback._key)
            return fallback


class Conversation:
    def __init__(self, sessions: Sessions, user_id: int, conversation_id: str, *, sensitive: bool):
        self._sessions = sessions
        self.user_id = user_id
        self.id = conversation_id
        self.in_memory = conversation_id.startswith("m-")
        self._sensitive = sensitive
        self._degraded = False
        # Keep the existing key namespace so existing Redis conversations can be upgraded.
        self._key = f"orderpilot:python:session:{user_id}:{conversation_id}"

    @property
    def mode(self) -> str:
        return "memory" if self.in_memory or self._degraded else "redis"

    def _require_local(self):
        local = self._sessions._cached(self._key)
        if local is None:
            raise APIError(400, CONVERSATION_MISSING)
        return local

    def _allow_degraded(self, error):
        if self._sensitive or not _disconnected(error) or not self._sessions._cached(self._key):
            raise error
        self._degraded = True
        return self._require_local()

    async def _load_remote(self):
        snapshot = await self._sessions._call(
            "eval", LOAD_TURN_STATE, 4, self._key, f"{self._key}:state", f"{self._key}:order", f"{self._key}:history",
        )
        if snapshot is None:
            raise APIError(400, CONVERSATION_MISSING)
        raw, hint, turns = snapshot
        history = [json.loads(turn) for turn in turns]
        stored = json.loads(raw) if raw else None
        version = stored["version"] if stored else 0
        facts = Facts.restore(stored["facts"]) if stored else Facts.from_history(history)
        return version, facts, int(hint or 0), history

    async def load_context(self):
        if self.mode == "redis":
            try:
                version, facts, hint, history = await self._load_remote()
                local = self._sessions._touch(self._key)
                local.update_snapshot(version, facts, history)
                if not local.hint_dirty:
                    local.hint = hint
                return history, facts, hint
            except APIError as error:
                self._allow_degraded(error)
        local = self._require_local()
        return local.history, local.facts, local.hint

    async def _save_remote_turn(self, turn_id, messages):
        for _ in range(8):
            version, facts, _, history = await self._load_remote()
            facts.observe_turn(messages)
            changed = await self._sessions._call(
                "eval", SAVE_TURN, 4, self._key, f"{self._key}:history", f"{self._key}:state",
                f"{self._key}:turn_ids", turn_id, version, compact_json(messages), SESSION_TTL, HISTORY_LIMIT,
                compact_json({"version": version + 1, "facts": facts.snapshot()}),
            )
            if changed == 1:
                local = self._sessions._cached(self._key)
                if local:
                    local.update_snapshot(version + 1, facts, [*history, messages])
                return
            if changed == 2:
                return
            if changed == 0:
                raise APIError(400, CONVERSATION_MISSING)
        raise APIError(503, "conversation changed while saving; please retry")

    async def _flush_local_turns(self):
        local = self._require_local()
        for turn_id, messages in list(local.queued.items()):
            await self._save_remote_turn(turn_id, messages)
            local.queued.pop(turn_id, None)
        if local.hint_dirty:
            hint = local.hint
            await self._write_hint(hint)
            if local.hint == hint:
                local.hint_dirty = False

    async def save_turn(self, messages):
        turn_id = secrets.token_hex(16)
        if self.mode == "redis":
            try:
                await self._save_remote_turn(turn_id, messages)
                return
            except APIError as error:
                self._allow_degraded(error)
        local = self._require_local()
        local.add_turn(messages)
        if self._degraded:
            local.queued[turn_id] = messages
            while len(local.queued) > HISTORY_LIMIT or len(compact_json(list(local.queued.values())).encode()) > 256 * 1024:
                local.queued.popitem(last=False)

    async def order_hint(self) -> int:
        if self.mode == "redis":
            try:
                return int(await self._sessions._call("get", f"{self._key}:order") or 0)
            except APIError as error:
                self._allow_degraded(error)
        return self._require_local().hint

    async def _write_hint(self, order_id):
        key = f"{self._key}:order"
        if order_id:
            await self._sessions._call("set", key, order_id, ex=SESSION_TTL)
        else:
            await self._sessions._call("delete", key)

    async def remember_order(self, order_id: int | None):
        if self.mode == "redis":
            try:
                await self._write_hint(order_id)
            except APIError as error:
                self._allow_degraded(error)
        local = self._sessions._cached(self._key)
        if local:
            local.hint = order_id or 0
            local.hint_dirty = self._degraded

    async def pending(self):
        if self.in_memory:
            local = self._sessions._cached(self._key)
            return local.pending if local and local.pending_expires > time.monotonic() else None
        if self._degraded:
            return None
        try:
            value = await self._sessions._call("get", f"{self._key}:pending")
            return json.loads(value) if value else None
        except APIError as error:
            self._allow_degraded(error)
            return None

    async def prepare_cancellation(self, order_id: int):
        expiry = datetime.now(UTC) + timedelta(seconds=CONFIRMATION_TTL)
        confirmation = {"token": secrets.token_urlsafe(24), "action": "cancel_order", "orderId": order_id,
                        "expiresAt": expiry.isoformat(timespec="seconds").replace("+00:00", "Z")}
        if self.in_memory:
            local = self._require_local()
            local.pending = confirmation
            local.pending_expires = time.monotonic() + CONFIRMATION_TTL
        else:
            if self._degraded:
                raise APIError(503, SESSION_UNAVAILABLE)
            saved = await self._sessions._call(
                "eval", SAVE_PENDING, 2, self._key, f"{self._key}:pending", json.dumps(confirmation), CONFIRMATION_TTL,
            )
            if not saved:
                raise APIError(400, CONVERSATION_MISSING)
        return confirmation

    async def take_confirmation(self, token: str):
        if self.in_memory:
            local = self._sessions._cached(self._key)
            if local and local.pending and local.pending_expires > time.monotonic() and local.pending["token"] == token:
                pending, local.pending = local.pending, None
                return pending
            return None
        raw = await self._sessions._call("eval", TAKE_PENDING, 2, self._key, f"{self._key}:pending", token)
        return json.loads(raw) if raw else None

    async def reserve_tool(self, name, arguments):
        digest = hashlib.sha256(compact_json([name, arguments]).encode()).hexdigest()
        if self.mode == "redis":
            try:
                reserved = await self._sessions._call(
                    "eval", RESERVE_TOOL, 3, self._key, f"{self._key}:tools", f"{self._key}:tool_fingerprints",
                    digest, TOOL_CAPACITY, TOOL_TTL,
                )
                if reserved == -2:
                    raise APIError(400, CONVERSATION_MISSING)
                local = self._sessions._cached(self._key)
                if reserved == 1 and local:
                    local.reserve_tool(digest, remote_allowed=True)
                return reserved
            except APIError as error:
                self._allow_degraded(error)
        return self._require_local().reserve_tool(digest)

    async def reset(self):
        self._sessions._local.pop(self._key, None)
        if not self.in_memory:
            await self._sessions._call(
                "delete", self._key, *(f"{self._key}:{suffix}" for suffix in (
                    "pending", "order", "history", "tools", "tool_fingerprints", "state", "turn_ids",
                )),
            )
