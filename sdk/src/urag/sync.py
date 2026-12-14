import asyncio

from psycopg.types.json import Jsonb

from . import index
from .connectors import Sample, next_run
from .jobs import add_item, enqueue
from .runtime import code, one, rows, uid, workload
from .types import Change, DocumentError, Error, Source, Sync


async def cancel_tasks(c, where, params):
    cancelled = await rows(
        c,
        f"""UPDATE er_task SET status='cancelled',owner=NULL,
          lease_until=NULL,finished_at=clock_timestamp() WHERE status IN ('pending','running')
          AND {where} RETURNING id""",
        params,
    )
    ids = [t["id"] for t in cancelled]
    if ids:
        await c.execute(
            "UPDATE er_item SET status='cancelled' WHERE task=ANY(%s) AND status='pending'", (ids,)
        )
        await c.execute(
            """UPDATE er_edition SET retired_at=now()
                 WHERE build=ANY(%s) AND published_at IS NULL""",
            (ids,),
        )
    return ids


class SyncManager:
    def __init__(self, sdk, connectors, schedule):
        self.sdk, self.db, self.opts = sdk, sdk.db, sdk.options
        self.connectors = {"sample": Sample(), **(connectors or {})}
        self.next = schedule or next_run
        self.loop = None

    def connector(self, spec, tenant):
        adapter = self.connectors.get((tenant, spec.connector), self.connectors.get(spec.connector))
        if adapter is None:
            raise Error("unknown_connector")
        return adapter

    async def save(self, actor, kb, spec, source=None):
        await self.sdk.kb(actor, kb)
        adapter = self.connector(spec, actor.tenant)
        if spec.connector == "sample":
            try:
                await adapter.test(spec)
            except (ValueError, AttributeError):
                raise Error("invalid_sample") from None
        due = self.next(spec.schedule) if spec.enabled else None
        async with self.db.write(kb) as c:
            if source:
                old = await one(
                    c, "SELECT spec FROM er_source WHERE id=%s AND kb=%s", (source, kb), required=True
                )
                before = Source.model_validate(old["spec"])
                if before.connector != spec.connector:
                    raise Error("immutable_connector", 409)
                changed = before.scope != spec.scope or (
                    spec.connector != "sample" and before.options != spec.options
                )
                await cancel_tasks(c, "source=%s", (source,))
                await c.execute(
                    """UPDATE er_source SET spec=%s,enabled=%s,next_run=%s,
                          cursor_value=CASE WHEN %s THEN NULL ELSE cursor_value END,blocked=blocked OR %s
                          WHERE id=%s""",
                    (Jsonb(spec.model_dump()), spec.enabled, due, changed, changed, source),
                )
                await index.bump(c, kb)
            else:
                source = uid()
                await c.execute(
                    """INSERT INTO er_source(id,kb,spec,enabled,next_run) VALUES(%s,%s,%s,%s,%s)""",
                    (source, kb, Jsonb(spec.model_dump()), spec.enabled, due),
                )
        return source

    async def trigger(self, c, kb, source, request, key=None, webhook=False):
        rec = await one(c, "SELECT * FROM er_source WHERE kb=%s AND id=%s", (kb, source), required=True)
        if not rec["enabled"]:
            raise Error("source_paused", 409)
        if webhook and rec["spec"]["schedule"]["mode"] != "webhook":
            raise Error("webhook_disabled", 409)
        params = request.model_dump()
        if not key:
            existing = await one(
                c,
                """SELECT id FROM er_task WHERE source=%s AND status='pending'
                            AND options=%s LIMIT 1""",
                (source, Jsonb(params)),
            )
            if existing:
                return existing["id"]
        task, _ = await enqueue(c, self.opts, kb, "sync", params, source, key)
        return task

    async def schedule_due(self):
        due = await self.db.read("""WITH eligible AS (
                  SELECT s.id,s.kb,s.next_run,row_number() OVER(PARTITION BY k.tenant ORDER BY s.next_run,s.id) turn
                  FROM er_source s JOIN er_kb k ON k.id=s.kb
                  WHERE s.enabled AND k.enabled AND s.next_run<=now())
                  SELECT id,kb FROM eligible ORDER BY turn,next_run,id LIMIT 64""")
        for r in due:
            async with self.db.write(r["kb"]) as c:
                row = await one(
                    c,
                    "SELECT spec FROM er_source WHERE id=%s AND enabled AND next_run<=now()",
                    (r["id"],),
                )
                if not row:
                    continue
                spec = Source.model_validate(row["spec"])
                try:
                    await self.trigger(c, r["kb"], r["id"], Sync())
                except Error as exc:
                    if exc.code != "queue_full":
                        raise
                    await c.execute(
                        """UPDATE er_source SET next_run=now()+%s*interval '1 second',
                           last_error=%s WHERE id=%s""",
                        (max(1, self.opts.tick * 4), exc.code, r["id"]),
                    )
                    self.sdk.stats.counts["schedule_deferred"] += 1
                    continue
                await c.execute(
                    "UPDATE er_source SET next_run=%s WHERE id=%s", (self.next(spec.schedule), r["id"])
                )
            self.sdk.jobs.wake.set()

    async def scheduler(self):
        workload.set("ingest")
        while True:
            try:
                await self.schedule_due()
            except Exception as exc:
                self.sdk.stats.event("schedule_error", code=code(exc))
            await asyncio.sleep(self.opts.tick)

    async def fetch(self, adapter, spec, since, token, target):
        for attempt in range(self.opts.retries + 1):
            try:
                async with asyncio.timeout(self.opts.request_seconds):
                    return await adapter.page(spec, since, token, target)
            except Exception as exc:
                if isinstance(exc, Error) and (exc.status < 500 or attempt == self.opts.retries):
                    raise
                if attempt == self.opts.retries:
                    raise Error(
                        "source_timeout" if isinstance(exc, TimeoutError) else "page_failed", 502
                    ) from None
                await asyncio.sleep(0.1 * 2**attempt)

    async def run(self, task):
        row = await self.db.get(
            """SELECT s.*,k.tenant FROM er_source s JOIN er_kb k ON k.id=s.kb
              WHERE s.id=%s AND s.enabled""",
            (task["source"],),
        )
        spec = Source.model_validate(row["spec"])
        adapter = self.connector(spec, row["tenant"])
        request = Sync(**task["options"])
        target = request.external_id
        since = None if request.full or target else row["cursor_value"]
        task["snapshot"] = False
        token = None
        seen: set[str] = set()
        # Re-enumerate a consistent snapshot from the last committed cursor after lease recovery.
        if task["attempts"] > 1:
            async with self.db.write(task["kb"]) as c:
                await index.fence(c, task)
                await c.execute("DELETE FROM er_item WHERE task=%s", (task["id"],))

        async def apply(changes):
            pending = []
            async with self.db.write(task["kb"]) as c:
                await index.fence(c, task)
                if len(changes) + len(seen) > self.opts.max_sync_items:
                    raise Error("sync_limit")
                hashed = [
                    change.external_id for change in changes if change.digest and not change.deleted
                ]
                reusable = {}
                if hashed:
                    published = await rows(
                        c,
                        """SELECT d.external_id,e.blob,e.digest FROM er_doc d
                        JOIN er_edition e ON d.active=e.id WHERE d.kb=%s AND d.source=%s
                        AND d.external_id=ANY(%s)""",
                        (task["kb"], task["source"], hashed),
                    )
                    reusable = {(d["external_id"], d["digest"]): d["blob"] for d in published}
                for change in changes:
                    ext = change.external_id
                    if ext in seen or (target and target != ext):
                        raise Error("invalid_page")
                    seen.add(ext)
                    item = change.model_dump(mode="json")
                    if (ext, change.digest) in reusable:
                        item["blob"] = reusable[ext, change.digest]
                    try:
                        state = await index.accept(
                            c,
                            task["kb"],
                            task["source"],
                            task["id"],
                            item,
                            refresh=bool(target or request.retry_isolated or row["blocked"]),
                            verify_scope=row["blocked"],
                        )
                    except Error as exc:
                        await add_item(c, task["id"], ext, item, "failed", exc.code)
                        continue
                    await add_item(c, task["id"], ext, item, state)
                    if state == "pending":
                        pending.append((change, item))

            async def process(change, item):
                async def read():
                    try:
                        return await adapter.read(spec, change)
                    except DocumentError:
                        raise
                    except Exception:
                        raise Error("read_failed", 502) from None

                await self.sdk.jobs.process(task, change.external_id, item, read, change)

            width = min(
                self.opts.ingest_parallel,
                max(1, (self.opts.pool_size - 2) // max(1, self.opts.workers)),
            )
            for start in range(0, len(pending), width):
                async with asyncio.TaskGroup() as batch:
                    for change, item in pending[start : start + width]:
                        batch.create_task(process(change, item))

        for _ in range(self.opts.max_sync_items):
            await self.sdk.jobs.check(task)
            page = await self.fetch(adapter, spec, since, token, target)
            for start in range(0, len(page.changes), self.opts.max_batch):
                await apply(page.changes[start : start + self.opts.max_batch])
            if page.next_page is None:
                if target and not seen:
                    raise Error("source_document_missing", 404)
                task["snapshot"] = not target and since is None and page.authoritative
                if request.retry_isolated and since is not None and not target:
                    # Explicit retry revisits saved changes even on an empty delta.
                    # A newer source event always wins over the saved change.
                    # The durable item set excludes already visited IDs, including
                    # failures of this retry. Never silently stop at one page.
                    while True:
                        failed = await self.db.read(
                            """SELECT d.failed_change FROM er_doc d
                            WHERE d.source=%s AND NOT d.deleted AND d.failed_change IS NOT NULL
                            AND NOT EXISTS (SELECT FROM er_item i WHERE i.task=%s
                                            AND i.external_id=d.external_id)
                            ORDER BY d.discovered_at,d.id LIMIT %s""",
                            (task["source"], task["id"], self.opts.max_batch),
                        )
                        if not failed:
                            break
                        await apply([Change.model_validate(r["failed_change"]) for r in failed])
                if not target and since is None and not task["snapshot"]:
                    raise Error("incomplete_snapshot")
                task["checkpoint"] = page.checkpoint
                return
            if page.next_page == token or not page.changes:
                raise Error("invalid_pagination")
            token = page.next_page
        raise Error("sync_limit")

    async def finish(self, c, task, error):
        source = task["source"]
        if error:
            await c.execute("UPDATE er_source SET last_error=%s WHERE id=%s", (error, source))
            if "checkpoint" not in task or await one(
                c,
                """SELECT 1 FROM er_item i LEFT JOIN er_doc d ON d.source=%s
                 AND d.external_id=i.external_id AND d.task=i.task
                 WHERE i.task=%s AND (i.status='pending' OR (i.status='failed' AND
                    (NOT i.isolated OR d.failed_change IS NULL))) LIMIT 1""",
                (source, task["id"]),
            ):
                return
        if task["options"]["external_id"]:
            return
        if task.get("snapshot"):
            missing = await rows(
                c,
                """UPDATE er_doc d SET deleted=true,missing=true,failed_change=NULL,discovered_at=clock_timestamp(),
                 task=%s WHERE source=%s AND NOT deleted AND NOT EXISTS
                   (SELECT FROM er_item i WHERE i.task=%s AND i.external_id=d.external_id)
                 RETURNING external_id,active""",
                (task["id"], source, task["id"]),
            )
            if missing:
                await c.execute(
                    "UPDATE er_edition SET retired_at=now() WHERE id=ANY(%s)",
                    ([d["active"] for d in missing if d["active"]],),
                )
                await c.execute(
                    "UPDATE er_doc SET active=NULL WHERE task=%s AND missing", (task["id"],)
                )
                async with c.cursor() as cur:
                    await cur.executemany(
                        """INSERT INTO er_item(task,external_id,payload,status)
                        VALUES(%s,%s,%s,'deleted')""",
                        [
                            (task["id"], d["external_id"], Jsonb({"external_id": d["external_id"]}))
                            for d in missing
                        ],
                    )
            blocked = await one(c, "SELECT 1 FROM er_source WHERE id=%s AND blocked", (source,))
            if blocked:
                # A failed replacement must not expose the old scope's copy on unblock.
                await c.execute(
                    """UPDATE er_edition SET retired_at=now() WHERE id IN
                       (SELECT active FROM er_doc WHERE source=%s AND failed_change IS NOT NULL)""",
                    (source,),
                )
                await c.execute(
                    """UPDATE er_doc SET active=NULL WHERE source=%s
                       AND failed_change IS NOT NULL AND active IS NOT NULL""",
                    (source,),
                )
            if missing or blocked:
                await index.bump(c, task["kb"])
        await c.execute(
            """UPDATE er_source SET cursor_value=%s,last_error=%s,last_sync_at=clock_timestamp(),
                      last_success=CASE WHEN %s::text IS NULL THEN clock_timestamp() ELSE last_success END,
                      blocked=false WHERE id=%s""",
            (task["checkpoint"], error, error, source),
        )
