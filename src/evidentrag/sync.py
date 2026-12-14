import asyncio

from psycopg.types.json import Jsonb

from . import index
from .connectors import Sample, next_run
from .jobs import add_item, enqueue
from .runtime import code, one, rows, uid
from .types import Error, Source, Sync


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
        due = await self.db.read("""SELECT s.id,s.kb FROM er_source s JOIN er_kb k ON k.id=s.kb
             WHERE s.enabled AND k.enabled AND s.next_run<=now() ORDER BY s.next_run LIMIT 64""")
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
                await self.trigger(c, r["kb"], r["id"], Sync())
                await c.execute(
                    "UPDATE er_source SET next_run=%s WHERE id=%s", (self.next(spec.schedule), r["id"])
                )
            self.sdk.jobs.wake.set()

    async def scheduler(self):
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
        for _ in range(self.opts.max_sync_items):
            await self.sdk.jobs.check(task)
            page = await self.fetch(adapter, spec, since, token, target)
            pending = []
            async with self.db.write(task["kb"]) as c:
                await index.fence(c, task)
                if len(page.changes) + len(seen) > self.opts.max_sync_items:
                    raise Error("sync_limit")
                hashed = [
                    change.external_id
                    for change in page.changes
                    if change.digest and not change.deleted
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
                for change in page.changes:
                    ext = change.external_id
                    if ext in seen or (target and target != ext):
                        raise Error("invalid_page")
                    seen.add(ext)
                    item = change.model_dump(mode="json")
                    if (ext, change.digest) in reusable:
                        item["blob"] = reusable[ext, change.digest]
                    try:
                        state = await index.accept(c, task["kb"], task["source"], task["id"], item)
                    except Error as exc:
                        await add_item(c, task["id"], ext, item, "failed", exc.code)
                        continue
                    await add_item(c, task["id"], ext, item, state)
                    if state == "pending":
                        pending.append((change, item))
            for change, item in pending:

                async def read(ch=change):
                    try:
                        return await adapter.read(spec, ch)
                    except Exception:
                        raise Error("read_failed", 502) from None

                await self.sdk.jobs.process(task, change.external_id, item, read)
            if page.next_page is None:
                if target and not seen:
                    raise Error("source_document_missing", 404)
                task["snapshot"] = not target and since is None and page.authoritative
                task["checkpoint"] = page.checkpoint
                if not target and since is None and not task["snapshot"]:
                    raise Error("incomplete_snapshot")
                return
            if page.next_page == token or not page.changes:
                raise Error("invalid_pagination")
            token = page.next_page
        raise Error("sync_limit")

    async def finish(self, c, task, error):
        source = task["source"]
        if error:
            await c.execute("UPDATE er_source SET last_error=%s WHERE id=%s", (error, source))
            return
        if task["options"]["external_id"]:
            return
        if task.get("snapshot"):
            missing = await rows(
                c,
                """UPDATE er_doc d SET deleted=true,missing=true,discovered_at=clock_timestamp(),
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
            if missing or await one(c, "SELECT 1 FROM er_source WHERE id=%s AND blocked", (source,)):
                await index.bump(c, task["kb"])
        await c.execute(
            """UPDATE er_source SET cursor_value=%s,last_error=NULL,last_success=clock_timestamp(),
                      blocked=false WHERE id=%s""",
            (task["checkpoint"], source),
        )
