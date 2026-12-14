"""Bounded process-local caches and optional JSON Redis backend."""

import asyncio
import copy
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Protocol

from .runtime import digest, dump


class Shared(Protocol):
    async def get(self, key: str) -> str | bytes | None: ...
    async def set(self, key: str, value: str, *, ex: int) -> None: ...


@dataclass
class _Flight:
    task: asyncio.Task
    waiters: int = 0


class Cache:
    def __init__(self, options, stats, shared=None):
        self.capacity = options.cache_size
        self.ttl = options.cache_ttl
        self.stats = stats
        self.shared = shared
        self.values = OrderedDict()
        self.flights: dict[str, _Flight] = {}

    def clear(self):
        self.values.clear()

    def _local(self, key):
        item = self.values.pop(key, None)
        if item and item[0] > time.monotonic():
            self.values[key] = item
            return item[1]
        return None

    def _remember(self, key, value):
        self.values[key] = (time.monotonic() + self.ttl, value)
        while len(self.values) > self.capacity:
            self.values.popitem(last=False)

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
        prefix = "pair:" + digest(identity) + ":"
        keys = [prefix + digest(text.encode()) for text in texts]
        scores = [self._local(key) for key in keys]
        missing = [i for i, score in enumerate(scores) if score is None]
        self.stats.counts["pair_lookup"] += len(keys)
        self.stats.counts["pair_hit"] += len(keys) - len(missing)
        if missing:
            values = await predict([texts[i] for i in missing])
            for i, value in zip(missing, values, strict=True):
                scores[i] = value
                self._remember(keys[i], value)
        return scores

    async def compute(self, name, identity, fn, *, retain=True):
        if not self.capacity:
            return await fn()
        key = "evident:v2:" + name + ":" + digest(identity)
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

        flight = self.flights.get(key)
        if flight is None:
            flight = _Flight(asyncio.create_task(run()))
            flight.task.add_done_callback(lambda t: not t.cancelled() and t.exception())
            self.flights[key] = flight
        else:
            self.stats.counts[name + "_coalesced"] += 1
        flight.waiters += 1
        try:
            return copy.deepcopy(await asyncio.shield(flight.task))
        finally:
            # Preserve work for other callers, but do not let expired requests
            # continue occupying DB and inference slots after everyone leaves.
            flight.waiters -= 1
            if flight.waiters == 0:
                self.flights.pop(key)
                if not flight.task.done():
                    flight.task.cancel()

    async def close(self):
        tasks = [flight.task for flight in self.flights.values()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
