import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from evidentrag.cache import Cache
from evidentrag.runtime import Stats
from evidentrag.types import Options


class CacheBehavior(IsolatedAsyncioTestCase):
    async def test_capacity_expiration_and_defensive_copy(self):
        cache = Cache(Options(cache_size=2, cache_ttl=1), Stats())
        calls = 0
        now = 100

        async def compute():
            nonlocal calls
            calls += 1
            return [calls]

        async def read(key):
            return await cache.compute("vector", key, compute)

        with patch("evidentrag.cache.time", SimpleNamespace(monotonic=lambda: now)):
            first = await read("a")
            first[0] = 999
            self.assertEqual(await read("b"), [2])
            self.assertEqual(await read("a"), [1])
            self.assertEqual(await read("c"), [3])
            self.assertEqual(await read("b"), [4])
            self.assertEqual(len(cache.values), 2)
            now += 2
            self.assertEqual(await read("b"), [5])
        await cache.close()

    async def test_one_cancelled_waiter_cannot_cancel_another(self):
        cache = Cache(Options(), Stats())
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def compute():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return [1]

        first = asyncio.create_task(cache.compute("vector", "key", compute))
        await asyncio.wait_for(started.wait(), 1)
        other = asyncio.create_task(cache.compute("vector", "key", compute))
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        self.assertEqual(await asyncio.wait_for(other, 1), [1])
        self.assertEqual(calls, 1)
        self.assertFalse(cache.flights)
        await cache.close()

    async def test_last_cancelled_waiter_releases_the_computation(self):
        cache = Cache(Options(), Stats())
        self.addAsyncCleanup(cache.close)
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def slow():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        request = asyncio.create_task(cache.compute("vector", "question", slow))
        await asyncio.wait_for(started.wait(), 1)
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        await asyncio.wait_for(stopped.wait(), 1)
        self.assertFalse(cache.flights)
        self.assertFalse(cache.values)

        async def healthy():
            return [0.5]

        self.assertEqual(await cache.compute("vector", "question", healthy), [0.5])

    async def test_pair_reuse_order_zeroes_expiry_and_key_scope(self):
        stats = Stats()
        cache = Cache(Options(cache_size=8, cache_ttl=1), stats)
        calls = []
        now = 100
        identity = ["tenant", "kb", "rank", "query"]

        async def infer(batch):
            calls.append(batch)
            return [{"A": 0, "B": 0.2, "C": 0.9}[x] for x in batch]

        with patch("evidentrag.cache.time", SimpleNamespace(monotonic=lambda: now)):
            await cache.score_pairs(identity, ["A", "B"], infer)
            scores = await cache.score_pairs(identity, ["B", "C", "A"], infer)
            self.assertEqual(scores, [0.2, 0.9, 0])
            self.assertEqual(calls, [["A", "B"], ["C"]])
            self.assertEqual(stats.counts["pair_hit"], 2)
            for i in range(4):
                other = identity.copy()
                other[i] += "2"
                await cache.score_pairs(other, ["A"], infer)
            self.assertEqual(len(calls), 6)
            now += 2
            await cache.score_pairs(identity, ["A"], infer)
            self.assertEqual(len(calls), 7)
            self.assertLessEqual(len(cache.values), 8)

    async def test_failed_pair_batch_is_not_cached(self):
        cache = Cache(Options(), Stats())

        async def offline(batch):
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            await cache.score_pairs("input", ["a", "b"], offline)
        self.assertFalse(cache.values)
