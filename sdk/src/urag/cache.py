"""Bounded process-local caches and optional JSON Redis backend."""

import asyncio
import copy
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Protocol

from .runtime import RequestExpired, deadline, digest, dump


class Shared(Protocol):
    async def get(self, key: str) -> str | bytes | None: ...
    async def set(self, key: str, value: str, *, ex: int) -> None: ...


@dataclass
class _Flight:
    task: asyncio.Task
    expires: float | None
    waiters: int = 0


class Cache:
    def __init__(self, options, stats, shared=None):
        self.capacity = options.cache_size
        self.ttl = options.cache_ttl
        self.stats = stats
        self.shared = shared
        self.values = OrderedDict()
        self.pairs = OrderedDict()
        self.flights: dict[str, _Flight] = {}

    def clear(self):
        self.values.clear()
        self.pairs.clear()

    def _local(self, key):
        cache = self.pairs if key.startswith("pair:") else self.values
        item = cache.pop(key, None)
        if item and item[0] > time.monotonic():
            cache[key] = item
            return item[1]
        return None

    def _remember(self, key, value):
        cache = self.pairs if key.startswith("pair:") else self.values
        cache[key] = (time.monotonic() + self.ttl, value)
        while len(cache) > self.capacity:
            cache.popitem(last=False)

    async def _get(self, key):
        value = self._local(key)
        if value is not None:
            return value
        if self.shared is not None:
            try:
                async with asyncio.timeout(0.05):
                    v = await self.shared.get(key)
                    if v is not None:
                        item = json.loads(v)
                        if item["checksum"] != digest([key, item["data"]]):
                            raise ValueError("cache entry mismatch")
                        return item["data"]
            except Exception:
                self.stats.counts["cache_errors"] += 1
        return None

    async def _put(self, key, value):
        self._remember(key, value)
        if self.shared is not None:
            try:
                async with asyncio.timeout(0.05):
                    entry = {"checksum": digest([key, value]), "data": value}
                    await self.shared.set(key, dump(entry), ex=self.ttl)
            except Exception:
                self.stats.counts["cache_errors"] += 1

    async def score_pairs(self, identity, texts, predict):
        """Reuse independent scores locally on a whole-batch miss. One call for all new pairs."""
        prefix = "pair:urag:v4:" + digest(identity) + ":"
        keys = [prefix + digest(text.encode()) for text in texts]
        scores = [self._local(key) for key in keys]
        missing = [i for i, score in enumerate(scores) if score is None]
        mget = getattr(self.shared, "mget", None)
        if missing and mget:
            try:
                async with asyncio.timeout(0.05):
                    values = await mget([keys[i] for i in missing])
                for i, raw in zip(missing, values, strict=True):
                    if raw is None:
                        continue
                    record = json.loads(raw)
                    value = record["data"]
                    if (
                        isinstance(value, (float, int))
                        and 0 <= value <= 1
                        and record["checksum"] == digest([keys[i], value])
                    ):
                        scores[i] = value
                        self._remember(keys[i], value)
            except Exception:
                self.stats.counts["cache_errors"] += 1
            missing = [i for i in missing if scores[i] is None]
        self.stats.counts["pair_lookup"] += len(keys)
        self.stats.counts["pair_hit"] += len(keys) - len(missing)
        if missing:
            values = await predict([texts[i] for i in missing])
            for i, value in zip(missing, values, strict=True):
                scores[i] = value
                self._remember(keys[i], value)
            pipeline = getattr(self.shared, "pipeline", None)
            if pipeline:
                try:
                    async with asyncio.timeout(0.05):
                        async with pipeline(transaction=False) as pipe:
                            for i in missing:
                                entry = {"checksum": digest([keys[i], scores[i]]), "data": scores[i]}
                                pipe.set(keys[i], dump(entry), ex=self.ttl)
                            await pipe.execute()
                except Exception:
                    self.stats.counts["cache_errors"] += 1
        return scores

    async def compute(self, name, identity, fn, *, retain=True):
        if not self.capacity:
            return await fn()
        key = "urag:v4:" + name + ":" + digest(identity)
        if retain:
            self.stats.counts[name + "_lookup"] += 1
            value = await self._get(key)
            if value is not None:
                self.stats.counts[name + "_hit"] += 1
                return copy.deepcopy(value)

        async def run():
            result = await fn()
            if (
                retain
                and result is not None
                and (name != "result" or result["status"] in ("hit", "no_evidence"))
            ):
                await self._put(key, result)
            return result

        expires = deadline.get()
        while True:
            flight = self.flights.get(key)
            if flight is None:
                flight = _Flight(asyncio.create_task(run()), expires)
                flight.task.add_done_callback(lambda t: not t.cancelled() and t.exception())
                self.flights[key] = flight
            else:
                self.stats.counts[name + "_coalesced"] += 1
            flight.waiters += 1
            try:
                return copy.deepcopy(await asyncio.shield(flight.task))
            except RequestExpired:
                # A shared RPC used its first caller's shorter budget. Later
                # waiters may regroup under their own deadline. Never retry
                # ordinary model failures or reset the caller's own timer.
                if flight.expires is None or (expires is not None and expires <= flight.expires):
                    raise
                if self.flights.get(key) is flight:
                    self.flights.pop(key)
            finally:
                flight.waiters -= 1
                if not flight.waiters and self.flights.get(key) is flight:
                    self.flights.pop(key)
                    if not flight.task.done():
                        flight.task.cancel()

    async def close(self):
        tasks = [flight.task for flight in self.flights.values()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
