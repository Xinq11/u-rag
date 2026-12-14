import asyncio
from contextlib import suppress

from psycopg.types.json import Jsonb

from . import index
from .runtime import code, digest, one, rows, uid, workload
from .types import DocumentError, Error

FINISHED = {"succeeded", "partial", "failed", "cancelled"}
COUNTS = """SELECT status,count(*) AS n FROM er_item WHERE task=%s GROUP BY status"""


async def enqueue(c, options, kb, kind, params, source=None, key=None, identity=None, *, inline=False):
    fp = digest([kind, params if kind != "rebuild" else None, source, identity])
    if key is not None:
        if not key or len(key) > 256:
            raise Error("invalid_key")
        old = await one(
            c, "SELECT id,fingerprint FROM er_task WHERE kb=%s AND request_key=%s", (kb, key)
        )
        if old:
            if old["fingerprint"] != fp:
                raise Error("key_conflict", 409)
            return old["id"], False
    if not inline:
        tenant = (await one(c, "SELECT tenant FROM er_kb WHERE id=%s", (kb,), required=True))["tenant"]
        await c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (tenant,))
        size = await one(
            c,
            """SELECT count(*) AS n FROM er_task t JOIN er_kb k ON k.id=t.kb
            WHERE k.tenant=%s AND t.status IN ('pending','running')""",
            (tenant,),
        )
        if size["n"] >= options.queue_size:
            raise Error("queue_full", 429)
    task = uid()
    await c.execute(
        """INSERT INTO er_task(id,kb,kind,source,options,request_key,fingerprint)
        VALUES(%s,%s,%s,%s,%s,%s,%s)""",
        (task, kb, kind, source, Jsonb(params), key, fp),
    )
    return task, True


async def add_item(c, task, external, payload, state="pending", error=None):
    await c.execute(
        """INSERT INTO er_item(task,external_id,payload,status,error) VALUES(%s,%s,%s,%s,%s)
       ON CONFLICT(task,external_id) DO UPDATE SET payload=excluded.payload,status=excluded.status,
       error=excluded.error""",
        (task, external, Jsonb(payload), state, error),
    )


class Jobs:
    def __init__(self, sdk):
        self.sdk = sdk
        self.db, self.opts, self.stats = sdk.db, sdk.options, sdk.stats
        # Limit whole large-file pipelines as well as the parser itself.
        self.large = asyncio.Semaphore(self.opts.parse_concurrency)
        self.wake = asyncio.Event()
        self.stopping = False
        self.workers = []

    async def claim(self):
        async with self.db.pool.connection() as c:
            # Earlier source runs, even expired ones, must be recovered first.
            return await one(
                c,
                """UPDATE er_task SET status='running',owner=%s,
                lease_until=clock_timestamp()+%s*interval '1 second',
                attempts=attempts+1,started_at=coalesce(started_at,clock_timestamp())
                WHERE id=(SELECT t.id FROM er_task t
                    WHERE (t.status='pending' OR (t.status='running' AND t.lease_until<clock_timestamp()))
                    AND NOT EXISTS (SELECT FROM er_task a WHERE a.source=t.source
                         AND a.status IN ('pending','running') AND (a.created_at,a.id)<(t.created_at,t.id))
                    ORDER BY t.created_at,t.id LIMIT 1 FOR UPDATE OF t SKIP LOCKED)
                RETURNING *""",
                (uid(), self.opts.lease_seconds),
            )

    async def check(self, task):
        if not await self.db.read(
            """SELECT 1 FROM er_task WHERE id=%s AND owner=%s AND
            status='running' AND lease_until>clock_timestamp()""",
            (task["id"], task["owner"]),
        ):
            raise Error("lost_lease", 409)

    async def heartbeat(self, task, runner):
        workload.set("heartbeat")
        try:
            while True:
                await asyncio.sleep(self.opts.lease_seconds / 3)
                async with self.db.pool.connection() as c:
                    r = await c.execute(
                        """UPDATE er_task SET lease_until=clock_timestamp()+%s*interval '1 second'
                        WHERE id=%s AND owner=%s AND status='running' AND lease_until>clock_timestamp()""",
                        (self.opts.lease_seconds, task["id"], task["owner"]),
                    )
                    if not r.rowcount:
                        runner.cancel()
                        return
        except Exception:
            runner.cancel()

    async def process(self, task, key, payload, reader=None, change=None, large=False):
        if large or payload["format"] not in ("txt", "md"):
            async with self.large:
                return await self._process(task, key, payload, reader, change)
        return await self._process(task, key, payload, reader, change)

    async def _process(self, task, key, payload, reader=None, change=None):
        state, reason = "failed", None
        isolated = False
        for attempt in range(self.opts.retries + 1):
            await self.check(task)
            try:
                raw = None
                if reader and not payload.get("blob"):
                    async with asyncio.timeout(self.opts.request_seconds):
                        raw = await reader()
                    from .storage import receive

                    original = payload.copy()
                    async with receive(self.sdk, task["kb"], [(original, raw)]) as c:
                        await index.fence(c, task)
                        await add_item(c, task["id"], key, original)
                    payload.update(original)
                state = await index.index_item(self.sdk, task, payload, raw, attempts=attempt + 1)
                if state == "indexed":
                    return
                reason = None
                break
            except Exception as exc:
                reason = code(exc)
                isolated = change is not None and isinstance(exc, DocumentError)
                if isinstance(exc, Error) and exc.status < 500 and reason != "index_changed":
                    break
                if attempt < self.opts.retries:
                    await asyncio.sleep(0.1 * 2**attempt)
        async with self.db.write(task["kb"]) as c:
            await index.fence(c, task)
            await c.execute(
                """UPDATE er_item SET status=%s,error=%s,attempts=attempts+%s,isolated=%s
                  WHERE task=%s AND external_id=%s""",
                (state, reason, attempt + 1, isolated, task["id"], key),
            )
            if reason and task["kind"] != "rebuild":
                await c.execute(
                    """UPDATE er_doc SET error=%s,failed_change=coalesce(%s,failed_change)
                       WHERE task=%s AND external_id=%s""",
                    (
                        reason,
                        Jsonb(change.model_dump(mode="json")) if isolated else None,
                        task["id"],
                        key,
                    ),
                )
        if reason:
            self.stats.event("item_failed", task=task["id"], code=reason)

    async def run(self, task):
        if task["attempts"] > self.opts.retries + 2:
            raise Error("recovery_exhausted")
        if task["kind"] == "sync":
            return await self.sdk.syncer.run(task)
        while True:
            todo = await self.db.read(
                """SELECT i.external_id,i.payload,b.bytes FROM er_item i
                       LEFT JOIN er_blob b ON i.payload->>'blob'=b.key WHERE task=%s
                       AND status='pending' ORDER BY external_id LIMIT 64""",
                (task["id"],),
            )
            if not todo:
                break
            width = min(
                self.opts.ingest_parallel,
                max(1, (self.opts.pool_size - 2) // max(1, self.opts.workers)),
            )
            for start in range(0, len(todo), width):
                async with asyncio.TaskGroup() as batch:
                    for row in todo[start : start + width]:
                        batch.create_task(
                            self.process(
                                task,
                                row["external_id"],
                                row["payload"],
                                large=(row["bytes"] or 0) > 16384,
                            )
                        )

    async def finish(self, task, error=None):
        async with self.db.write(task["kb"]) as c:
            await index.fence(c, task)
            counts = {r["status"]: r["n"] for r in await rows(c, COUNTS, (task["id"],))}
            failed = counts.get("failed", 0)
            if counts.get("pending") and not error:
                error = "interrupted"
            good = sum(counts.get(x, 0) for x in ("indexed", "skipped", "deleted"))
            if failed and not error:
                first = await one(
                    c,
                    "SELECT error FROM er_item WHERE task=%s AND status='failed' LIMIT 1",
                    (task["id"],),
                )
                error = first["error"] or "item_failed"
            status = "succeeded" if not error else "partial" if good else "failed"
            if task["kind"] == "rebuild":
                if not error:
                    await index.switch(c, task)
                else:
                    status = "failed"
                    await c.execute(
                        "UPDATE er_edition SET retired_at=now() WHERE build=%s AND published_at IS NULL",
                        (task["id"],),
                    )
            if task["kind"] != "rebuild":
                await c.execute(
                    "UPDATE er_edition SET retired_at=now() WHERE build=%s AND published_at IS NULL AND retired_at IS NULL",
                    (task["id"],),
                )
            if task["kind"] == "sync":
                await self.sdk.syncer.finish(c, task, error)
                if task.get("snapshot") and "checkpoint" in task:
                    counts = {r["status"]: r["n"] for r in await rows(c, COUNTS, (task["id"],))}
            await c.execute(
                """UPDATE er_task SET status=%s,error=%s,owner=NULL,lease_until=NULL,
                          finished_at=clock_timestamp() WHERE id=%s""",
                (status, error, task["id"]),
            )
        self.stats.counts["task_" + status] += 1
        self.stats.event("task_end", task=task["id"], status=status, counts=counts, code=error)

    async def execute(self, task):
        self.stats.event("task_start", task=task["id"], kind=task["kind"])
        runner = asyncio.create_task(self.run(task))
        beat = asyncio.create_task(self.heartbeat(task, runner))
        try:
            try:
                with self.stats.stage("run_" + task["kind"]):
                    await runner
                    await self.finish(task)
            except asyncio.CancelledError:
                if (caller := asyncio.current_task()) and caller.cancelling():
                    raise
            except Exception as exc:
                # Only isolated item failures can advance a completed scan.
                # A failure of the scan or its commit invalidates its checkpoint.
                task.pop("checkpoint", None)
                await self.finish(task, code(exc))
        finally:
            beat.cancel()
            with suppress(asyncio.CancelledError):
                await beat

    async def work(self):
        workload.set("ingest")
        while not self.stopping:
            self.wake.clear()
            try:
                task = await self.claim()
                if task:
                    await self.execute(task)
                    continue
            except Exception as exc:
                self.stats.event("worker_error", code=code(exc))
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), self.opts.tick)

    def start(self):
        self.workers = [asyncio.create_task(self.work()) for _ in range(self.opts.workers)]

    async def stop(self):
        self.stopping = True
        self.wake.set()
        if self.workers:
            _, pending = await asyncio.wait(self.workers, timeout=self.opts.request_seconds)
            for w in pending:
                w.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
