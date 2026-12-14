import asyncio
from unittest.mock import patch

import psycopg

from urag.connectors import Page
from urag.types import Access, Change, Error, Patch, Source

from .support import ADMIN, OTHER, Case


class Resilience(Case):
    async def test_database_cleanup_failure_is_already_revoked(self):
        await self.push()
        self.assertEqual((await self.search())["status"], "hit")
        async with self.sdk.db.pool.connection() as c:
            await c.execute("""CREATE FUNCTION deny_delete() RETURNS trigger LANGUAGE plpgsql AS $$
             BEGIN RAISE EXCEPTION 'simulated cleanup outage'; END $$;
             CREATE TRIGGER deny_delete BEFORE DELETE ON er_kb FOR EACH ROW EXECUTE FUNCTION deny_delete()""")
        with self.assertRaises(psycopg.Error):
            await self.sdk.delete_kb(ADMIN, self.kb)
        with self.assertRaisesRegex(Error, "forbidden"):
            await self.search()
        with self.assertRaisesRegex(Error, "not_found"):
            await self.sdk.delete_kb(OTHER, self.kb)
        with self.assertRaisesRegex(Error, "not_found"):
            await self.sdk.update(ADMIN, self.kb, Patch(enabled=True))
        async with self.sdk.db.pool.connection() as c:
            await c.execute("DROP TRIGGER deny_delete ON er_kb")
        await self.sdk.delete_kb(ADMIN, self.kb)
        for table in ("er_purge", "er_kb", "er_edition", "er_blob"):
            self.assertFalse(await self.sdk.db.read("SELECT 1 FROM " + table))

    async def test_changed_scope_requires_valid_version_and_content(self):
        class Feed:
            version = 5
            body = "星河差旅旧资料"

            async def page(self, spec, since, token, external_id):
                return Page(
                    [Change(external_id="x", version=self.version, title="资料")], None, "done", True
                )

            async def read(self, spec, change):
                return self.body.encode()

        feed = Feed()
        self.sdk.syncer.connectors["feed"] = feed
        spec = Source(name="example", connector="feed")
        src = await self.sdk.save_source(ADMIN, self.kb, spec)

        async def run(status="succeeded"):
            return await self.done(await self.sdk.sync(ADMIN, self.kb, src), status)

        await run()
        self.assertEqual((await self.search())["status"], "hit")
        spec.scope = "other"
        await self.sdk.save_source(ADMIN, self.kb, spec, src)
        for version in (4, 5):
            feed.version = version
            feed.body = "星河差旅另一份资料"
            await run("failed")
            self.assertTrue((await self.sdk.source(ADMIN, self.kb, src))["blocked"])
            self.assertFalse((await self.search())["evidence"])
        feed.version = 6
        await run()
        self.assertIn("另一份", (await self.search())["evidence"][0]["text"])

    async def test_explicit_retry_covers_every_page_of_quarantine(self):
        class Feed:
            broken = True

            async def page(self, spec, since, token, external_id):
                return Page(
                    []
                    if since
                    else [Change(external_id=str(i), version=1, title="资料") for i in range(7)],
                    None,
                    "checkpoint",
                    True,
                )

            async def read(self, spec, change):
                return b"" if self.broken else b"restored"

        feed = Feed()
        self.sdk.options.max_batch = 2
        self.sdk.syncer.connectors["feed"] = feed
        src = await self.sdk.save_source(ADMIN, self.kb, Source(name="example", connector="feed"))
        failed = await self.sdk.sync(ADMIN, self.kb, src)
        await self.done(failed, "failed")
        feed.broken = False
        await self.done(await self.sdk.retry(ADMIN, failed))
        self.assertEqual((await self.sdk.source(ADMIN, self.kb, src))["quarantined_docs"], 0)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["active_chunks"], 7)

    async def test_permission_change_does_not_wait_for_ingest_capacity(self):
        await self.push()
        await self.sdk.jobs.stop()
        self.sdk.options.queue_size = 1
        await self.sdk.import_texts(ADMIN, self.kb, [self.doc("other")])
        access = Access(external_id="a", version=2, acl=["u:mgr"])
        task = await self.sdk.permissions(ADMIN, self.kb, access, key="acl")
        self.assertEqual(task, await self.sdk.permissions(ADMIN, self.kb, access, key="acl"))
        await self.done(task)
        self.assertFalse((await self.search())["evidence"])
        self.assertEqual((await self.search(actor=ADMIN))["evidence"][0]["version"], 2)
        self.assertEqual(len(await self.sdk.db.read("select id from er_chunk")), 1)

    async def test_sql_deadlines_cancel_the_statement_and_fail_closed_on_auth(self):
        await self.push()
        self.sdk.options.search_sql_seconds = 0.15
        original = self.sdk.db.read

        async def delayed(sql, params=()):
            if "corpus AS " in sql:
                await original("SELECT pg_sleep(4) /* " + self.schema + " */")
            return await original(sql, params)

        with patch.object(self.sdk.db, "read", delayed):
            async with asyncio.timeout(2):
                r = await self.search()
                self.assertEqual(r["status"], "degraded")
                self.assertEqual(r["reasons"], ["sparse_timeout"])
                self.assertTrue(r["evidence"])
                with self.assertRaisesRegex(Error, "sparse_timeout"):
                    await self.search(mode="keyword")
        self.assertEqual((await self.search())["status"], "hit")
        self.assertFalse(
            await self.sdk.db.read(
                """SELECT pid FROM pg_stat_activity
          WHERE state='active' AND query=%s""",
                ("SELECT pg_sleep(4) /* " + self.schema + " */",),
            )
        )

        async def denied(sql, params=()):
            if sql.startswith("SELECT x.id FROM er_chunk x"):
                await asyncio.sleep(4)
            return await original(sql, params)

        self.sdk.cache.clear()
        self.fake.seen.clear()
        with patch.object(self.sdk.db, "read", denied):
            with self.assertRaisesRegex(Error, "verify_dispatch_timeout"):
                await self.search()
        self.assertFalse(self.fake.seen)

    async def test_no_orphaned_dense_work_on_cancellation(self):
        await self.push()
        slow = asyncio.Event()
        cancelled = asyncio.Event()

        async def wait(*args, **kwargs):
            slow.set()
            try:
                await asyncio.sleep(4)
            finally:
                cancelled.set()

        with patch.object(self.sdk.searcher, "dense", wait):
            request = asyncio.create_task(self.search())
            async with asyncio.timeout(2):
                await slow.wait()
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await request
                await cancelled.wait()
        self.assertEqual((await self.search())["status"], "hit")

    async def test_quota_survives_concurrent_dedup_rollback_and_gc(self):
        from urag.types import Retention

        self.sdk.options.quota_bytes = 6
        submitted = await asyncio.gather(
            *(self.sdk.import_texts(ADMIN, self.kb, [self.doc(str(i), text="abc")]) for i in range(6))
        )
        for task in submitted:
            await self.done(task)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["original_bytes"], 3)
        with self.assertRaisesRegex(Error, "quota_exceeded"):
            await self.push(self.doc("bad", text="1234"))
        await self.push(self.doc("new", text="123"))
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["original_bytes"], 6)
        await self.sdk.withdraw(ADMIN, self.kb, "new", 2)
        await self.sdk.update(ADMIN, self.kb, Patch(retention=Retention(original_days=0)))
        await self.sdk.db.read("UPDATE er_blob SET created_at=now()-interval '1 day' RETURNING key")
        await self.sdk.collect(ADMIN, self.kb)
        self.assertEqual((await self.sdk.kb(ADMIN, self.kb))["original_bytes"], 3)
        await self.push(self.doc("more", text="xyz"))
        async with self.sdk.db.pool.connection() as c:
            await c.execute("ALTER TABLE er_kb DROP COLUMN original_bytes")
        restored = await self.instance(workers=0)
        self.assertEqual((await restored.kb(ADMIN, self.kb))["original_bytes"], 6)

    async def test_slow_or_failed_lanes_never_masquerade_as_a_normal_miss(self):
        await self.push()

        async def timeout(*a, **kw):
            raise Error("dense_timeout", 504)

        async def timeout2(*a, **kw):
            raise Error("sparse_timeout", 504)

        with patch.object(self.sdk.searcher, "dense", timeout):
            result = await self.search()
            self.assertEqual(result["reasons"], ["dense_timeout"])
            self.assertEqual(result["status"], "degraded")
            self.assertTrue(result["evidence"])
            with self.assertRaisesRegex(Error, "dense_timeout"):
                await self.search(mode="vector")
            with patch.object(self.sdk.searcher, "keyword", timeout2):
                with self.assertRaisesRegex(Error, "sparse_timeout"):
                    await self.search()
        self.assertEqual((await self.search())["status"], "hit")
