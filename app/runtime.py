import asyncio
import json
import time
from collections import OrderedDict

from redis.asyncio import Redis


RATE_SCRIPT = """
local now = redis.call('TIME')
local remaining = tonumber(ARGV[2]) - tonumber(now[1]) % tonumber(ARGV[2])
local count = tonumber(redis.call('GET', KEYS[1]) or '0')
if count >= tonumber(ARGV[1]) then
    return {count, remaining, 0}
end
count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIREAT', KEYS[1], tonumber(now[1]) + remaining) end
return {count, remaining, 1}
"""


class Runtime:
    def __init__(self, url: str):
        self.redis = Redis.from_url(url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2) if url else None
        self.lock = asyncio.Lock()
        self.window = -1
        self.counters: dict[str, int] = {}
        self.cache: OrderedDict[str, tuple[float, str]] = OrderedDict()

    async def close(self):
        if self.redis is not None:
            await self.redis.aclose()

    async def consume(self, key: str, limit: int) -> tuple[bool, int, int]:
        if self.redis is not None:
            count, reset, allowed = await self.redis.eval(RATE_SCRIPT, 1, f"llmg:rate:{key}", limit, 60)
            return bool(allowed), limit - count, reset
        async with self.lock:
            now = int(time.time())
            window, elapsed = divmod(now, 60)
            if self.window != window:
                self.window = window
                self.counters.clear()
            count = self.counters.get(key, 0)
            allowed = count < limit
            if allowed:
                count += 1
                self.counters[key] = count
            return allowed, limit - count, 60 - elapsed

    async def get(self, key: str) -> dict | None:
        if self.redis is not None:
            value = await self.redis.get(f"llmg:cache:{key}")
            return json.loads(value) if value else None
        async with self.lock:
            item = self.cache.get(key)
            if item is None:
                return None
            if item[0] <= time.monotonic():
                del self.cache[key]
                return None
            self.cache.move_to_end(key)
            return json.loads(item[1])

    async def put(self, key: str, value: dict, ttl: int):
        encoded = json.dumps(value)
        if self.redis is not None:
            await self.redis.set(f"llmg:cache:{key}", encoded, ex=ttl)
            return
        async with self.lock:
            self.cache[key] = (time.monotonic() + ttl, encoded)
            self.cache.move_to_end(key)
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
