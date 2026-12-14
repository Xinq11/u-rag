import asyncio

from evidentrag.types import Error, Knowledge, Patch, Query, Rebuild, Retention, Split

from .support import ADMIN, OTHER, READER, Case


class Core(Case):
    async def test_idempotency_out_of_order_and_tombstone(self):
        task = (await self.push(self.doc(version=3), key="same"))["id"]
        self.assertEqual((await self.push(self.doc(version=3), key="same"))["id"], task)
        with self.assertRaisesRegex(Error, "key_conflict"):
            await self.push(self.doc(version=4), key="same")
        with self.assertRaisesRegex(Error, "version_conflict"):
            await self.push(self.doc(version=3, text="其他"))
        for doc in [self.doc(version=3), self.doc(version=2, text="旧版")]:
            self.assertEqual((await self.push(doc))["counts"], {"skipped": 1})
        self.assertEqual(self.fake.calls["ingest"], 1)
        self.assertEqual((await self.search())["evidence"][0]["version"], 3)
        self.assertEqual(await self.sdk.withdraw(ADMIN, self.kb, "a", 4), "deleted")
        await self.push(self.doc(version=4))
        self.assertEqual((await self.search())["evidence"], [])
        await self.sdk.withdraw(ADMIN, self.kb, "absent", 8)
        await self.push(self.doc("absent", 7))
        self.assertFalse((await self.search())["evidence"])

    async def test_permissions_cache_scope_and_filter(self):
        await self.push(
            self.doc(metadata={"area": "沪"}),
            self.doc("b", text="星河差旅机密", acl=["u:boss"]),
            self.doc("c", text="星河差旅其他地区", metadata={"area": "京"}),
        )
        for mode in ("keyword", "vector", "hybrid", "rerank"):
            hits = (await self.search(mode=mode, filters={"area": "沪"}))["evidence"]
            self.assertEqual([x["external_id"] for x in hits], ["a"])
        self.assertFalse(any("机密" in x or "其他地区" in x for x in self.fake.seen))
        await self.search()
        await self.search()
        self.assertGreater(self.sdk.stats.counts["result_hit"], 0)
        for user in (
            OTHER,
            READER.model_copy(update={"departments": []}),
            ADMIN.model_copy(update={"search": False}),
        ):
            with self.assertRaisesRegex(Error, "forbidden"):
                await self.search(actor=user)
        with self.assertRaisesRegex(Error, "forbidden"):
            await self.sdk.list_kbs(READER)
        with self.assertRaisesRegex(Error, "not_found"):
            await self.sdk.kb(OTHER, self.kb)
        peer = await self.instance(workers=0)
        await peer.withdraw(ADMIN, self.kb, "a", 2)
        self.assertEqual((await self.search(filters={"area": "沪"}))["evidence"], [])
        await peer.update(ADMIN, self.kb, Patch(enabled=False))
        with self.assertRaisesRegex(Error, "forbidden"):
            await self.search()

    async def test_acl_only_and_pending_revocation(self):
        await self.push()
        self.assertTrue((await self.search())["evidence"])
        await self.push(self.doc(version=2, acl=["u:alice"]))
        self.assertEqual(self.fake.calls["ingest"], 1)
        self.assertEqual((await self.search())["evidence"][0]["version"], 2)
        self.fake.fail.add("ingest")
        task = await self.sdk.import_texts(
            ADMIN, self.kb, [self.doc(version=3, acl=[], text="星河差旅变更")]
        )
        self.assertFalse((await self.search())["evidence"])
        await self.done(task, "failed")
        self.assertFalse((await self.search())["evidence"])

    async def test_update_failure_and_retry(self):
        await self.push()
        self.fake.fail.add("ingest")
        result = await self.push(self.doc(version=2, text="星河差旅提升到千元"), status="failed")
        self.assertEqual((await self.search())["evidence"][0]["version"], 1)
        self.fake.fail.clear()
        await self.done(await self.sdk.retry(ADMIN, result["id"]))
        self.assertEqual((await self.search())["evidence"][0]["version"], 2)
        d = (await self.sdk.documents(ADMIN, self.kb))[0]
        self.assertEqual(
            [r["version"] for r in await self.sdk.versions(ADMIN, self.kb, d["id"])], [2, 1]
        )

    async def test_rebuild_atomic_and_model_dimension(self):
        await self.push(self.doc(), self.doc("b", text="星河差旅二"))
        self.second.fail.add("ingest")
        result = await self.done(
            await self.sdk.rebuild(ADMIN, self.kb, Rebuild(model="next")), "failed"
        )
        self.assertTrue((await self.search())["evidence"])
        self.second.fail.clear()
        await self.done(await self.sdk.retry(ADMIN, result["id"]))
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["dims"], 12)
        self.assertTrue((await self.search())["evidence"])
        self.assertEqual(self.second.calls["query"], 1)
        await self.done(
            await self.sdk.rebuild(ADMIN, self.kb, Rebuild(split=Split(parent=128, child=64)))
        )
        self.assertTrue((await self.search(mode="vector"))["evidence"])

    async def test_batch_partial_gc_and_unchanged_chunks(self):
        r = await self.push(self.doc(text=""), self.doc("b"), status="partial")
        self.assertEqual(r["counts"], {"indexed": 1, "failed": 1})
        self.assertEqual(
            (await self.sdk.items(ADMIN, r["id"], failed=True))[0]["error"], "empty_document"
        )
        await self.push(self.doc("a", 2))
        self.assertEqual(self.fake.calls["ingest"], 1)
        await self.push(self.doc("a", 3, "星河差旅更新"))
        await self.sdk.update(
            ADMIN,
            self.kb,
            Patch(
                retention=Retention(
                    index_days=0, history_days=0, task_days=0, failed_days=0, original_days=0
                )
            ),
        )
        await self.sdk.db.read("UPDATE er_blob SET created_at=now()-interval '1 day' RETURNING key")
        stats = await self.sdk.collect(ADMIN, self.kb)
        self.assertGreater(stats["history"], 0)
        self.assertEqual(len((await self.search())["evidence"]), 2)
        await self.done(await self.sdk.rebuild(ADMIN, self.kb, Rebuild()))

    async def test_concurrency_and_online_during_ingest(self):
        await self.push()
        self.fake.delay = 0.03
        many = await asyncio.gather(*(self.search() for _ in range(20)))
        self.assertTrue(all(x == many[0] for x in many))
        self.assertEqual(self.fake.calls["query"], 1)
        self.assertEqual(self.fake.calls["rerank"], 1)
        self.fake.entered.clear()
        self.fake.block = asyncio.Event()
        new = await self.sdk.import_texts(ADMIN, self.kb, [self.doc("b", text="星河差旅规则补充")])
        await asyncio.wait_for(self.fake.entered.wait(), 3)
        self.assertTrue((await self.search("差旅"))["evidence"])
        await self.sdk.cancel(ADMIN, new)
        self.fake.block.set()
        await self.done(new, "cancelled")
        self.assertFalse((await self.sdk.documents(ADMIN, self.kb, external_id="b"))[0]["active"])

    async def test_degraded_never_cached_and_bad_cache(self):
        class Broken:
            async def get(self, *args):
                raise ConnectionError

            async def set(self, *args, **kwargs):
                raise ConnectionError

        self.sdk.cache.shared = Broken()
        await self.push()
        self.fake.fail.update(["query", "rerank"])
        result = await self.search()
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(len(result["reasons"]), 2)
        self.assertTrue(result["evidence"])
        self.fake.fail.clear()
        self.assertEqual((await self.search())["status"], "hit")
        self.assertGreater(self.sdk.stats.counts["cache_errors"], 0)

    async def test_multi_kb_budget_and_no_answer(self):
        kb = (await self.sdk.create(ADMIN, Knowledge(name="other", acl=["*"])))["id"]
        await self.done(
            await self.sdk.import_texts(ADMIN, kb, [self.doc("d", text="星河差旅另有规定")])
        )
        await self.push()
        result = await self.sdk.search(READER, Query(kbs=[kb, self.kb], query="星河差旅", max_chars=13))
        self.assertEqual(len(result["evidence"]), 2)
        self.assertLessEqual(sum(len(h["text"]) for h in result["evidence"]), 13)
        self.assertEqual((await self.search("太空种菜"))["status"], "no_evidence")

    async def test_disk_quota_and_size(self):
        for option, expected in [
            ({"min_free_bytes": 1 << 60}, "insufficient_space"),
            ({"quota_bytes": 2}, "quota_exceeded"),
            ({"max_bytes": 2}, "file_too_large"),
        ]:
            peer = await self.instance(workers=0, **option)
            with self.assertRaisesRegex(Error, expected):
                await peer.import_texts(ADMIN, self.kb, [self.doc()])

    async def test_rejected_uploads_do_not_charge_quota(self):
        self.sdk.options.quota_bytes = 10
        await self.push(self.doc(version=4, text="a"), key="v4")
        with self.assertRaisesRegex(Error, "version_conflict"):
            await self.push(self.doc(version=4, text="b"))
        with self.assertRaisesRegex(Error, "key_conflict"):
            await self.push(self.doc(version=5, text="c"), key="v4")
        with self.assertRaisesRegex(Error, "quota_exceeded"):
            await self.push(self.doc("b", text="ddd"), self.doc("c", text="e" * 8))
        used = await self.sdk.db.read("SELECT bytes FROM er_blob")
        self.assertEqual(used, [{"bytes": 1}])
        self.assertEqual(len(list((self.sdk.blobs.root / self.kb).iterdir())), 1)
        await self.push(self.doc(version=5, text="f" * 9))
        stale = await self.push(self.doc(version=2, text="z" * 3))
        self.assertEqual(stale["counts"], {"skipped": 1})
        self.assertEqual(len(await self.sdk.db.read("SELECT key FROM er_blob")), 2)

    async def test_rejected_writer_does_not_remove_concurrent_original(self):
        await self.push(self.doc(version=3, text="first"))
        put = self.sdk.blobs.put
        entered = asyncio.Event()
        release = asyncio.Event()
        count = 0

        async def slow(key, data):
            nonlocal count
            await put(key, data)
            count += 1
            if count == 1:
                entered.set()
                await release.wait()

        self.sdk.blobs.put = slow
        other = asyncio.create_task(
            self.sdk.import_texts(ADMIN, self.kb, [self.doc("b", text="shared")])
        )
        try:
            await asyncio.wait_for(entered.wait(), 3)
            with self.assertRaisesRegex(Error, "version_conflict"):
                await self.push(self.doc(version=3, text="shared"))
        finally:
            release.set()
        await self.done(await other)
        await self.done(await self.sdk.rebuild(ADMIN, self.kb, Rebuild()))
        self.assertEqual(len(await self.sdk.db.read("SELECT key FROM er_blob")), 2)

    async def test_withdrawal_uses_the_same_id_and_revision_rules_as_import(self):
        await self.push(self.doc("  a  "))
        self.assertTrue((await self.search())["evidence"])
        for invalid in (True, 0, -1, 1.5, 2**63):
            with self.assertRaisesRegex(Error, "invalid_revision"):
                await self.sdk.withdraw(ADMIN, self.kb, "a", invalid)
        await self.sdk.withdraw(ADMIN, self.kb, "  a  ", 2)
        self.assertFalse((await self.search())["evidence"])

    async def test_delete_removes_abandoned_upload_and_resumes_storage_cleanup(self):
        from evidentrag.storage import reserve

        item = self.doc("staged").model_dump(exclude={"text"})
        staged = await reserve(self.sdk, self.kb, [(item, b"staged")], "lost-process", True)
        for key, data in staged.items():
            await self.sdk.blobs.put(key, data)
        await self.push()
        self.assertTrue((await self.search())["evidence"])
        delete = self.sdk.blobs.delete

        async def offline(key):
            raise OSError("temporary storage outage")

        self.sdk.blobs.delete = offline
        with self.assertRaisesRegex(Error, "storage_failure"):
            await self.sdk.delete_kb(ADMIN, self.kb)
        with self.assertRaisesRegex(Error, "forbidden"):
            await self.search()
        self.sdk.blobs.delete = delete
        with self.assertRaisesRegex(Error, "not_found"):
            await self.sdk.delete_kb(OTHER, self.kb)
        await self.sdk.delete_kb(ADMIN, self.kb)
        self.assertFalse(await self.sdk.db.read("SELECT key FROM er_blob"))
        self.assertFalse(list((self.sdk.blobs.root / self.kb).iterdir()))

    async def test_delayed_upload_cannot_recreate_deleted_knowledge(self):
        put = self.sdk.blobs.put
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed(key, data):
            started.set()
            await release.wait()
            await put(key, data)

        self.sdk.blobs.put = delayed
        t = asyncio.create_task(self.sdk.import_texts(ADMIN, self.kb, [self.doc()]))
        try:
            await asyncio.wait_for(started.wait(), 3)
            await self.sdk.delete_kb(ADMIN, self.kb)
        finally:
            release.set()
        with self.assertRaisesRegex(Error, "not_found"):
            await t
        self.assertFalse(await self.sdk.db.read("SELECT key FROM er_blob"))
        self.assertFalse(list((self.sdk.blobs.root / self.kb).iterdir()))

    async def test_separate_degradation_paths_and_explicit_vector_failure(self):
        await self.push()
        self.fake.fail.add("query")
        result = await self.search()
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["reasons"], ["query_embed_timeout"])
        self.assertEqual(result["evidence"][0]["scoring"], "sigmoid")
        with self.assertRaisesRegex(Error, "query_embed_timeout"):
            await self.search(mode="vector")
        self.fake.fail = {"rerank"}
        result = await self.search("差旅标准")
        self.assertEqual(result["reasons"], ["rerank_timeout"])
        self.assertEqual(result["evidence"][0]["scoring"], "rrf_confidence")
        self.fake.fail.clear()
        self.assertEqual((await self.search("差旅标准"))["status"], "hit")

    async def test_cancel_during_disk_write_cannot_leave_untracked_original(self):
        import threading

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        disk = self.sdk.blobs
        original = disk._put

        def slow(key, data):
            started.set()
            try:
                if not release.wait(5):
                    raise TimeoutError
                original(key, data)
            finally:
                finished.set()

        disk._put = slow
        upload = asyncio.create_task(self.sdk.import_texts(ADMIN, self.kb, [self.doc()]))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 3))
            upload.cancel()
            # Give cancellation time to release any unprotected reservations.
            await asyncio.wait({upload}, timeout=0.2)
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await upload
        self.assertTrue(await asyncio.to_thread(finished.wait, 3))
        self.assertFalse(await self.sdk.db.read("SELECT key FROM er_blob"))
        self.assertFalse(await self.sdk.db.read("SELECT key FROM er_upload"))
        self.assertFalse(list((disk.root / self.kb).iterdir()))
