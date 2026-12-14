import asyncio
import os
import unittest

from evidentrag.types import Patch, Query, Rebuild, Retrieval, Split

from .support import ADMIN, READER, Case


class Races(Case):
    async def test_delete_during_rerank(self):
        await self.push()
        original = self.fake.rerank
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(*args):
            started.set()
            await release.wait()
            return await original(*args)

        self.fake.rerank = slow
        waiting = asyncio.create_task(self.search())
        await asyncio.wait_for(started.wait(), 3)
        await self.sdk.withdraw(ADMIN, self.kb, "a", 2)
        release.set()
        self.assertFalse((await waiting)["evidence"])

    async def test_revocation_before_model(self):
        await self.push()
        original = self.sdk.searcher.dense

        async def revoke(*args):
            results = await original(*args)
            await self.sdk.withdraw(ADMIN, self.kb, "a", 2)
            return results

        self.sdk.searcher.dense = revoke
        self.assertFalse((await self.search())["evidence"])
        self.assertEqual(self.fake.seen, [])

    async def test_late_rebuild_cannot_resurrect_deletion(self):
        await self.push(self.doc("a"), self.doc("b", text="星河差旅第二版"))
        self.second.block = asyncio.Event()
        task = await self.sdk.rebuild(ADMIN, self.kb, Rebuild(model="next"))
        await asyncio.wait_for(self.second.entered.wait(), 3)
        await self.sdk.withdraw(ADMIN, self.kb, "a", 2)
        self.second.block.set()
        state = await self.done(task, "failed")
        self.assertEqual(state["error"], "index_changed")
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["dims"], 8)
        self.assertEqual([x["external_id"] for x in (await self.search())["evidence"]], ["b"])

    async def test_model_deadline_and_breaker(self):
        await self.push()
        self.fake.delay = 0.1
        self.sdk.options.model_seconds = 0.01
        for _ in range(5):
            self.assertEqual((await self.search())["status"], "degraded")
        self.assertEqual(self.fake.calls["query"], 4)
        self.assertEqual(self.fake.calls["rerank"], 4)
        self.assertEqual(self.sdk.stats.counts["result_hit"], 0)

    async def test_new_version_wins_over_blocked_worker(self):
        self.fake.block = asyncio.Event()
        first = await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
        await asyncio.wait_for(self.fake.entered.wait(), 3)
        latest = await self.sdk.import_texts(ADMIN, self.kb, [self.doc("a", 3, "星河差旅新")])
        self.fake.block.set()
        await self.done(first)
        await self.done(latest)
        hits = (await self.search())["evidence"]
        self.assertEqual([h["version"] for h in hits], [3])

    async def test_cache_key_includes_params_and_model_inputs(self):
        self.sdk.options.score_cache = True
        self.sdk.options.result_cache = False
        await self.push()
        await self.search()
        self.assertFalse((await self.search(min_score=0.98))["evidence"])
        self.assertEqual(self.fake.calls["rerank"], 1)
        self.fake.reranker = "rank-v2"
        await self.search()
        self.assertEqual(self.fake.calls["rerank"], 2)
        await self.push(self.doc(version=2, text="星河差旅变动"))
        await self.search()
        self.assertEqual(self.fake.calls["rerank"], 3)

    async def test_hit_centered_truncation_and_neighbors(self):
        await self.done(
            await self.sdk.rebuild(ADMIN, self.kb, Rebuild(split=Split(parent=60, child=40, overlap=8)))
        )
        await self.sdk.update(ADMIN, self.kb, Patch(retrieval=Retrieval(neighbors=1)))
        await self.push(self.doc(text="甲" * 99 + "星河差旅" + "乙" * 110))
        result = await self.search(max_chars=18)
        self.assertIn("星河差旅", result["evidence"][0]["text"])
        self.assertEqual(len(result["evidence"][0]["text"]), 18)

    async def test_rebuild_key_survives_epoch_change(self):
        await self.push()
        task = await self.sdk.rebuild(ADMIN, self.kb, Rebuild(), "rebuild")
        await self.done(task)
        self.assertEqual(await self.sdk.rebuild(ADMIN, self.kb, Rebuild(), "rebuild"), task)

    @unittest.skipUnless(os.getenv("TEST_REDIS"), "requires optional Redis")
    async def test_redis_shared_cache_and_revocation(self):
        from redis.asyncio import Redis

        redis = Redis.from_url(os.environ["TEST_REDIS"])
        self.addAsyncCleanup(redis.aclose)
        left = await self.instance(workers=0, shared=redis)
        right = await self.instance(workers=0, shared=redis)
        await self.push()
        q = Query(kbs=[self.kb], query="星河差旅")
        self.assertEqual(await left.search(READER, q), await right.search(READER, q))
        self.assertEqual(right.stats.counts["result_hit"], 1)
        await self.sdk.withdraw(ADMIN, self.kb, "a", 3)
        self.assertFalse((await right.search(READER, q))["evidence"])

    async def test_permission_endpoint_while_update_in_flight(self):
        from evidentrag.types import Access

        await self.push()
        self.assertTrue((await self.search())["evidence"])
        self.fake.entered.clear()
        self.fake.block = asyncio.Event()
        t = await self.sdk.import_texts(ADMIN, self.kb, [self.doc(version=2, text="星河差旅新版")])
        await asyncio.wait_for(self.fake.entered.wait(), 3)
        locked = await self.sdk.permissions(
            ADMIN, self.kb, Access(external_id="a", version=3, acl=["u:mgr"])
        )
        self.assertFalse((await self.search())["evidence"])
        self.fake.block.set()
        await self.done(t)
        await self.done(locked)
        self.assertEqual((await self.search(actor=ADMIN))["evidence"][0]["text"], "星河差旅新版")
        self.assertFalse((await self.search())["evidence"])

    async def test_title_only_update_reindexes_terms_without_embedding(self):
        await self.push()
        doc = self.doc(version=2).model_copy(update={"title": "云杉档案馆"})
        await self.push(doc)
        self.assertEqual(self.fake.calls["ingest"], 1)
        self.assertTrue((await self.search("云杉档案馆", mode="keyword"))["evidence"])
        self.assertFalse((await self.search("规则", mode="keyword"))["evidence"])

    async def test_near_identifiers_excluded_before_rerank(self):
        await self.push(self.doc("a", text="XQ-740 设备重启"), self.doc("b", text="XQ-704 设备拔线"))
        hits = (await self.search("XQ-704"))["evidence"]
        self.assertEqual(len(hits), 1)
        self.assertFalse(any("XQ-740" in x for x in self.fake.seen))
        self.assertFalse((await self.search("XQ-741", mode="hybrid"))["evidence"])

    async def test_empty_result_during_continuous_publication(self):
        await self.push()
        original = self.sdk.searcher.compute

        async def publish(*args):
            result = await original(*args)
            await self.sdk.update(ADMIN, self.kb, Patch(enabled=True))
            return result

        self.sdk.searcher.compute = publish
        self.assertEqual((await self.search("没有资料"))["status"], "no_evidence")

    async def test_duplicate_pending_event_does_not_replace_its_worker(self):
        self.fake.block = asyncio.Event()
        task = await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
        await asyncio.wait_for(self.fake.entered.wait(), 3)
        try:
            duplicate = await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
            current = (await self.sdk.documents(ADMIN, self.kb))[0]
        finally:
            self.fake.block.set()
        self.assertEqual(current["task"], task)
        await self.done(task)
        self.assertEqual((await self.done(duplicate))["counts"], {"skipped": 1})
        self.assertEqual(self.fake.calls["ingest"], 1)

    async def test_revocation_while_checking_shared_score_cache(self):
        await self.push()
        sdk = self.sdk
        kb = self.kb

        class RevokeOnLookup:
            async def get(self, key):
                if ":score:" in key:
                    await sdk.withdraw(ADMIN, kb, "a", 2)

            async def set(self, *args, **kwargs):
                pass

        sdk.cache.shared = RevokeOnLookup()
        self.assertEqual((await self.search())["status"], "no_evidence")
        self.assertEqual(self.fake.seen, [])

    async def test_corrupt_shared_cache_and_lost_db_authorization(self):
        import psycopg

        from evidentrag.types import Error

        class Corrupt:
            async def get(self, key):
                return '{"checksum":"invalid","data":{"evidence":["wrong"]}}'

            async def set(self, *args, **kwargs):
                pass

        self.sdk.cache.shared = Corrupt()
        await self.push()
        self.assertEqual((await self.search())["evidence"][0]["external_id"], "a")
        self.assertGreaterEqual(self.sdk.stats.counts["cache_errors"], 3)

        async def unavailable(*args):
            raise psycopg.OperationalError("authorization failed")

        self.sdk.db.read = unavailable
        with self.assertRaisesRegex(Error, "database_unavailable"):
            await self.search()

    async def test_unrelated_publication_during_score_lookup_preserves_normal_ranking(self):
        await self.push(self.doc("a"), self.doc("b", text="星河差旅已撤回"))
        sdk = self.sdk
        kb = self.kb

        class Changes:
            async def get(self, key):
                if ":score:" in key:
                    await sdk.withdraw(ADMIN, kb, "b", 2)

            async def set(self, *args, **kwargs):
                pass

        sdk.cache.shared = Changes()
        result = await self.search()
        self.assertEqual(result["status"], "hit", result["reasons"])
        self.assertEqual([e["external_id"] for e in result["evidence"]], ["a"])
        self.assertEqual(result["evidence"][0]["scoring"], "sigmoid")
        self.assertFalse(any("已撤回" in text for text in self.fake.seen))
        self.assertFalse([key for key in sdk.cache.values if ":score:" in key])

    async def test_cancel_after_publication_does_not_retry_completed_revision(self):
        from unittest.mock import patch

        from evidentrag import index

        original = index.index_item
        published = asyncio.Event()
        proceed = asyncio.Event()

        async def pause(*args, **kwargs):
            result = await original(*args, **kwargs)
            published.set()
            await proceed.wait()
            return result

        with patch.object(index, "index_item", pause):
            task = await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
            try:
                await asyncio.wait_for(published.wait(), 5)
                state = await self.sdk.cancel(ADMIN, task)
            finally:
                proceed.set()
        await self.done(await self.sdk.retry(ADMIN, task))
        doc = (await self.sdk.documents(ADMIN, self.kb))[0]
        self.assertEqual(len(await self.sdk.versions(ADMIN, self.kb, doc["id"])), 1)
        self.assertEqual(state["counts"], {"indexed": 1})

    async def test_only_bge_reuses_unchanged_pairs_after_publication(self):
        from evidentrag.weights import BGE

        self.fake.reranker = BGE
        await self.push(self.doc("a"), self.doc("b", text="星河差旅甲"))
        await self.search()
        self.assertEqual(len(self.fake.seen), 2)
        self.fake.seen.clear()
        await self.push(self.doc("b", 2, text="星河差旅乙"))
        expected = await self.search()
        self.assertEqual(self.fake.seen, ["规则\n星河差旅乙"])
        self.assertEqual(self.sdk.stats.counts["pair_hit"], 1)
        self.fake.seen.clear()
        self.sdk.options.pair_cache = False
        self.sdk.cache.clear()
        self.assertEqual(await self.search(), expected)
        self.assertEqual(len(self.fake.seen), 2)
        self.sdk.options.pair_cache = True
        self.fake.reranker = "external-listwise"
        for v in (3, 4):
            self.fake.seen.clear()
            await self.push(self.doc("b", v, text="星河差旅" + str(v)))
            await self.search()
            self.assertEqual(len(self.fake.seen), 2)
        self.assertEqual(self.sdk.stats.counts["pair_hit"], 1)

    async def test_shared_neighbor_does_not_hide_a_second_distinct_hit(self):
        await self.done(
            await self.sdk.rebuild(ADMIN, self.kb, Rebuild(split=Split(parent=40, child=40, overlap=0)))
        )
        await self.sdk.update(ADMIN, self.kb, Patch(retrieval=Retrieval(neighbors=1)))
        first = "星河差旅" + "甲" * 36
        middle = "中" * 40
        last = "星河差旅" + "乙" * 36
        await self.push(self.doc(text=first + middle + last))
        evidence = (await self.search())["evidence"]
        text = "".join(r["text"] for r in evidence)
        self.assertIn(first, text)
        self.assertIn(last, text)
        self.assertEqual(text.count(middle), 1)

    async def test_revocation_during_shared_result_hit(self):
        await self.push()
        reader = await self.instance(workers=0)
        sdk, kb = self.sdk, self.kb
        cache = {}

        class SharedResults:
            async def set(self, key, value, *, ex):
                cache[key] = value

            async def get(self, key):
                if ":result:" in key and key in cache:
                    await sdk.withdraw(ADMIN, kb, "a", 2)
                return cache.get(key)

        backend = SharedResults()
        sdk.cache.shared = reader.cache.shared = backend
        q = Query(kbs=[kb], query="星河差旅")
        result = await sdk.search(READER, q)
        self.assertTrue(result["evidence"])
        # The second instance receives valid data for the old epoch, after revocation.
        stale = await reader.search(READER, q)
        self.assertEqual(reader.stats.counts["result_hit"], 1)
        self.assertEqual(stale["status"], "no_evidence")
        self.assertFalse(stale["evidence"])
