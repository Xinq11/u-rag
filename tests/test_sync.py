import asyncio
from datetime import UTC, datetime
from unittest import TestCase

from pydantic import ValidationError

from evidentrag.connectors import Page, next_run
from evidentrag.types import Change, Error, Schedule, Source, Sync

from .support import ADMIN, Case


class Feed:
    def __init__(self):
        self.items = {"a": 1, "b": 1}
        self.rev = 1
        self.interrupt = False
        self.fail = None
        self.running = self.peak = 0
        self.wait = None
        self.started = asyncio.Event()
        self.checkpoints = []
        self.authority = True

    async def test(self, spec):
        return None

    async def page(self, spec, since, token, external_id):
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            self.checkpoints.append(since)
            snapshot = dict(self.items)
            mark = str(self.rev)
            self.started.set()
            if self.wait:
                await self.wait.wait()
            if self.interrupt and token:
                raise OSError("page failed SECRET")
            events = [
                Change(external_id=k, title=k, version=v)
                for k, v in snapshot.items()
                if not external_id or k == external_id
            ]
            start = int(token or "0")
            more = start + 1 < len(events) or (self.interrupt and not token)
            return Page(
                events[start : start + 1], str(start + 1) if more else None, mark, self.authority
            )
        finally:
            self.running -= 1

    async def read(self, spec, change):
        if self.fail == change.external_id:
            raise ValueError("SECRET")
        return ("星河差旅" + change.external_id + str(change.version)).encode()


class Scheduling(TestCase):
    def test_cron_timezone(self):
        now = datetime(2026, 1, 2, 0, 59, tzinfo=UTC)
        self.assertEqual(
            (next_run(Schedule(mode="cron", cron="0 9 * * *"), now) - now).total_seconds(), 60
        )
        self.assertIsNone(next_run(Schedule()))
        for data in [dict(timezone="invalid"), dict(mode="cron", cron="bad")]:
            with self.assertRaises(ValidationError):
                Schedule(**data)


class Sources(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.feed = Feed()
        self.sdk.syncer.connectors["feed"] = self.feed
        self.spec = Source(name="work", connector="feed", schedule=Schedule(mode="webhook"))
        self.source = await self.sdk.save_source(ADMIN, self.kb, self.spec)

    async def sync(self, **kwargs):
        return await self.sdk.sync(ADMIN, self.kb, self.source, **kwargs)

    async def state(self):
        return await self.sdk.source(ADMIN, self.kb, self.source)

    async def test_failed_page_never_deletes_then_full(self):
        await self.done(await self.sync())
        self.assertEqual((await self.state())["cursor_value"], "1")
        self.feed.rev = 2
        self.feed.items = {"a": 2}
        self.feed.interrupt = True
        task = await self.done(await self.sync(request=Sync(full=True)), "partial")
        self.assertEqual(task["error"], "page_failed")
        self.assertEqual((await self.state())["cursor_value"], "1")
        self.assertEqual(len((await self.search())["evidence"]), 2)
        self.feed.interrupt = False
        result = await self.done(await self.sdk.retry(ADMIN, task["id"]))
        self.assertEqual(result["counts"]["deleted"], 1)
        self.assertEqual([r["external_id"] for r in (await self.search())["evidence"]], ["a"])

    async def test_failed_item_replayed_and_incremental_single(self):
        await self.done(await self.sync())
        self.feed.rev = 2
        self.feed.items = {"a": 2, "b": 2}
        self.feed.fail = "b"
        job = await self.done(await self.sync(), "partial")
        self.assertEqual(job["error"], "read_failed")
        self.assertEqual((await self.state())["cursor_value"], "1")
        self.feed.fail = None
        await self.done(await self.sdk.retry(ADMIN, job["id"]))
        self.assertEqual(self.feed.checkpoints[-1], "1")
        self.feed.items = {"a": 3}
        self.feed.rev = 3
        await self.done(await self.sync(request=Sync(external_id="a")))
        self.assertEqual((await self.state())["cursor_value"], "2")
        self.assertEqual(len((await self.search())["evidence"]), 2)
        self.feed.items = {"a": 1}
        await self.done(await self.sync())
        self.assertEqual((await self.sdk.documents(ADMIN, self.kb, external_id="a"))[0]["version"], 3)

    async def test_competing_triggers_followup_pause_remove(self):
        self.feed.items = {"a": 1}
        self.feed.wait = asyncio.Event()
        first = await self.sync(key="event", webhook=True)
        await asyncio.wait_for(self.feed.started.wait(), 3)
        self.assertEqual(await self.sync(key="event", webhook=True), first)
        self.feed.items = {"a": 2}
        self.feed.rev = 2
        triggers = await asyncio.gather(*(self.sync() for _ in range(8)))
        self.assertEqual(len(set(triggers)), 1)
        self.assertNotEqual(triggers[0], first)
        self.feed.wait.set()
        await self.done(first)
        await self.done(triggers[0])
        self.assertEqual(self.feed.peak, 1)
        self.assertEqual((await self.search())["evidence"][0]["version"], 2)
        await self.sdk.save_source(
            ADMIN, self.kb, self.spec.model_copy(update={"enabled": False}), self.source
        )
        self.assertFalse((await self.search())["evidence"])
        with self.assertRaisesRegex(Error, "source_paused"):
            await self.sync()
        await self.sdk.save_source(ADMIN, self.kb, self.spec, self.source)
        self.assertTrue((await self.search())["evidence"])
        await self.sdk.remove_source(ADMIN, self.kb, self.source)
        self.assertFalse((await self.search())["evidence"])

    async def test_schedule_and_empty_snapshot(self):
        spec = Source(
            name="sample",
            schedule=Schedule(mode="interval", seconds=60),
            options={"documents": [self.doc().model_dump(mode="json")]},
        )
        source = await self.sdk.save_source(ADMIN, self.kb, spec)
        await self.sdk.db.read(
            "UPDATE er_source SET next_run=now() WHERE id=%s RETURNING id", (source,)
        )
        await asyncio.gather(self.sdk.syncer.schedule_due(), self.sdk.syncer.schedule_due())
        history = await self.sdk.history(ADMIN, self.kb, source)
        self.assertEqual(len(history), 1)
        await self.done(history[0]["id"])
        self.assertTrue((await self.search())["evidence"])
        await self.sdk.save_source(ADMIN, self.kb, Source(name="sample"), source)
        await self.done(await self.sdk.sync(ADMIN, self.kb, source, Sync(full=True)))
        self.assertFalse((await self.search())["evidence"])

    async def test_lease_recovery_fences_old_worker(self):
        await self.sdk.jobs.stop()
        task = await self.sync()
        old = await self.sdk.jobs.claim()
        self.assertEqual(old["id"], task)
        await self.sdk.db.read(
            "UPDATE er_task SET lease_until=now()-interval '1 minute' WHERE id=%s RETURNING id", (task,)
        )
        new = await self.instance(workers=0)
        new.syncer.connectors["feed"] = self.feed
        current = await new.jobs.claim()
        self.assertNotEqual(current["owner"], old["owner"])
        with self.assertRaisesRegex(Error, "lost_lease"):
            await self.sdk.jobs.check(old)
        await new.jobs.execute(current)
        state = await self.done(task)
        self.assertEqual(state["attempts"], 2)

    async def test_queue_capacity_and_cancel(self):
        await self.sdk.jobs.stop()
        self.sdk.options.queue_size = 1
        job = await self.sync()
        with self.assertRaisesRegex(Error, "queue_full"):
            await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
        self.assertEqual(await self.sdk.db.read("SELECT key FROM er_blob"), [])
        self.assertEqual((await self.sdk.cancel(ADMIN, job))["status"], "cancelled")
        self.assertIsNone(await self.sdk.jobs.claim())

    async def test_lease_replay_with_newer_snapshot(self):
        await self.sdk.jobs.stop()
        self.feed.items = {"a": 1}
        task = await self.sync()
        old = await self.sdk.jobs.claim()
        await self.sdk.jobs.run(old)  # Publication finished; process died before checkpoint.
        self.assertIsNone((await self.state())["cursor_value"])
        await self.sdk.db.read(
            "UPDATE er_task SET lease_until=now()-interval '1 minute' WHERE id=%s RETURNING id", (task,)
        )
        self.feed.items = {"a": 2}
        self.feed.rev = 2
        current = await self.sdk.jobs.claim()
        await self.sdk.jobs.execute(current)
        await self.done(task)
        self.assertEqual((await self.state())["cursor_value"], "2")
        self.assertEqual((await self.search())["evidence"][0]["version"], 2)

    async def test_sample_same_version_tombstone_and_duplicate_event(self):
        item = self.doc().model_dump(mode="json")
        spec = Source(name="example", options={"documents": [item]})
        src = await self.sdk.save_source(ADMIN, self.kb, spec)
        await self.done(await self.sdk.sync(ADMIN, self.kb, src))
        self.assertTrue((await self.search())["evidence"])
        spec.options["documents"] = [
            {"external_id": "a", "version": 1, "title": "撤回", "deleted": True}
        ]
        await self.sdk.save_source(ADMIN, self.kb, spec, src)
        outcome = await self.done(await self.sdk.sync(ADMIN, self.kb, src))
        self.assertEqual(outcome["counts"], {"deleted": 1})
        self.assertFalse((await self.search())["evidence"])
        self.assertEqual((await self.done(await self.sdk.sync(ADMIN, self.kb, src)))["total"], 0)

    async def test_source_digest_avoids_read_for_acl_revision(self):
        item = self.doc().model_dump(mode="json")
        spec = Source(name="example", options={"documents": [item]})
        src = await self.sdk.save_source(ADMIN, self.kb, spec)
        await self.done(await self.sdk.sync(ADMIN, self.kb, src))
        self.assertTrue((await self.search())["evidence"])
        item.update(version=2, acl=["u:mgr"])
        spec.options["documents"] = [item]
        await self.sdk.save_source(ADMIN, self.kb, spec, src)

        async def unavailable(*args):
            raise AssertionError("unchanged content should not be re-downloaded")

        self.sdk.syncer.connectors["sample"].read = unavailable
        await self.done(await self.sdk.sync(ADMIN, self.kb, src))
        self.assertFalse((await self.search())["evidence"])
        self.assertEqual((await self.search(actor=ADMIN))["evidence"][0]["version"], 2)
        self.assertEqual(self.fake.calls["ingest"], 1)

    async def test_automatic_scheduler_does_not_run_while_paused(self):
        await self.instance(workers=0, scheduler=True, tick=0.03)
        spec = Source(
            name="auto",
            schedule=Schedule(mode="cron", cron="0 10 * * *"),
            options={"documents": [self.doc().model_dump(mode="json")]},
        )
        src = await self.sdk.save_source(ADMIN, self.kb, spec)
        await self.sdk.db.read("UPDATE er_source SET next_run=now() WHERE id=%s RETURNING id", (src,))
        async with asyncio.timeout(5):
            while not (record := await self.sdk.source(ADMIN, self.kb, src))["last_success"]:
                await asyncio.sleep(0.03)
        self.assertGreater(record["next_run"], record["last_success"])
        self.assertEqual(len(await self.sdk.history(ADMIN, self.kb, src)), 1)
        spec.enabled = False
        await self.sdk.save_source(ADMIN, self.kb, spec, src)
        self.assertIsNone((await self.sdk.source(ADMIN, self.kb, src))["next_run"])
        self.assertFalse((await self.search())["evidence"])

    async def test_scope_change_blocks_old_source_until_successful_full_snapshot(self):
        docs = [self.doc(key=k, text="星河差旅" + k).model_dump(mode="json") for k in ("red", "blue")]
        spec = Source(name="scope", options={"documents": docs})
        src = await self.sdk.save_source(ADMIN, self.kb, spec)
        await self.done(await self.sdk.sync(ADMIN, self.kb, src))
        self.assertEqual(len((await self.search())["evidence"]), 2)
        spec.scope = "red"
        await self.sdk.save_source(ADMIN, self.kb, spec, src)
        self.assertFalse((await self.search())["evidence"])
        await self.done(await self.sdk.sync(ADMIN, self.kb, src, Sync(external_id="red")))
        self.assertFalse((await self.search())["evidence"])
        await self.done(await self.sdk.sync(ADMIN, self.kb, src))
        self.assertEqual([x["external_id"] for x in (await self.search())["evidence"]], ["red"])

    async def test_two_instances_coalesce_due_schedules_and_manual_refresh(self):
        other = await self.instance(workers=2)
        other.syncer.connectors["feed"] = self.feed
        self.spec.schedule = Schedule(mode="interval", seconds=3600)
        await self.sdk.save_source(ADMIN, self.kb, self.spec, self.source)
        self.feed.items = {"a": 1}
        self.feed.wait = asyncio.Event()
        first = await self.sync()
        try:
            await asyncio.wait_for(self.feed.started.wait(), 3)
            self.feed.items = {"a": 2}
            self.feed.rev = 2
            await self.sdk.db.read(
                "UPDATE er_source SET next_run=now() WHERE id=%s RETURNING id", (self.source,)
            )
            _, _, local, peer = await asyncio.gather(
                self.sdk.syncer.schedule_due(),
                other.syncer.schedule_due(),
                self.sync(),
                other.sync(ADMIN, self.kb, self.source),
            )
            self.assertEqual(local, peer)
            self.assertNotEqual(first, local)
            self.assertEqual((await other.task(ADMIN, local))["status"], "pending")
            self.assertEqual(len(await self.sdk.history(ADMIN, self.kb, self.source)), 2)
        finally:
            self.feed.wait.set()
        await self.done(first)
        await self.done(local)
        self.assertEqual(self.feed.peak, 1)
        source = await self.state()
        self.assertEqual(source["cursor_value"], "2")
        self.assertGreater(source["next_run"], source["last_success"])
        self.assertEqual((await self.search())["evidence"][0]["version"], 2)
