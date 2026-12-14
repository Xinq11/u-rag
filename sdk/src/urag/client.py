"""Public asynchronous SDK shared by embedded clients and the HTTP application."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path
from typing import Self

import psycopg
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from . import ann, index, parser
from .cache import Cache, Shared
from .connectors import Connector
from .inference import Inference, Model, Remote
from .jobs import COUNTS, FINISHED, Jobs, add_item, enqueue
from .runtime import Database, Stats, code, dump, one, rows, uid
from .search import Search
from .storage import Blobs, Disk, discard, receive
from .sync import SyncManager, cancel_tasks
from .types import (
    Access,
    Document,
    Error,
    Identity,
    Knowledge,
    Options,
    Patch,
    Query,
    Rebuild,
    Revision,
    Source,
    Sync,
    Text,
)


def page(limit, offset):
    if not (1 <= limit <= 200 and offset >= 0):
        raise Error("invalid_page")
    return limit, offset


class RAG:
    """Create one instance per process and event loop, and use it as an async context manager.

    The caller owns injected models and shared caches. Every business operation requires
    a trusted identity. Methods that enqueue work return a durable task ID.
    """

    def __init__(
        self,
        dsn: str | None = None,
        *,
        options: Options | None = None,
        models: list[Model] | None = None,
        database=None,
        blobs: Blobs | None = None,
        root: str | Path | None = None,
        shared: Shared | None = None,
        connectors: dict[str | tuple[str, str], Connector] | None = None,
        close_connectors: bool = False,
        schedule=None,
        parse=parser.parse,
        split=parser.split,
        observer=None,
        initialize: bool = True,
    ):
        self.options = options or Options.model_validate_json(os.getenv("RAG_OPTIONS", "{}"))
        self.root = Path(root) if root is not None else Path(os.getenv("RAG_ROOT", ".data"))
        self.db = database or Database(dsn or os.environ["DATABASE_URL"], self.options)
        self.initialize = initialize
        self.blobs = blobs or Disk(self.root / "originals", self.options.min_free_bytes)
        self.parse_gate = asyncio.Semaphore(self.options.parse_concurrency)
        self.parser, self.splitter = parse, split
        self.stats = Stats(observer)
        self.redis = None
        if shared is None and os.getenv("RAG_REDIS"):
            from redis.asyncio import Redis

            self.redis = Redis.from_url(os.environ["RAG_REDIS"], socket_timeout=0.05)
        self.cache = Cache(self.options, self.stats, shared if shared is not None else self.redis)
        self.remote = None if models else Remote()
        self.inference = Inference(models or [self.remote], self.options, self.stats)
        self.background = index.IngestBatches(self)
        self.jobs = Jobs(self)
        self.searcher = Search(self)
        self.syncer = SyncManager(self, connectors, schedule)
        self.close_connectors = close_connectors

    async def __aenter__(self) -> Self:
        try:
            await self.db.start(self.initialize)
        except BaseException:
            await self.__aexit__()
            raise
        self.jobs.start()
        if self.options.scheduler:
            self.syncer.loop = asyncio.create_task(self.syncer.scheduler())
        return self

    async def __aexit__(self, *args):
        if self.syncer.loop:
            self.syncer.loop.cancel()
            await asyncio.gather(self.syncer.loop, return_exceptions=True)
        await self.jobs.stop()
        await self.background.stop()
        await self.cache.close()
        if self.redis is not None:
            await self.redis.aclose()
        if self.remote:
            await self.remote.close()
        await self.db.pool.close()
        if self.close_connectors:
            self.close_connectors = False
            for adapter in {id(x): x for x in self.syncer.connectors.values()}.values():
                close = getattr(adapter, "aclose", None) or getattr(adapter, "close", None)
                if close:
                    try:
                        await close()
                    except Exception:
                        self.stats.event("connector_close_failed")

    async def kb(self, actor: Identity, kb: str) -> dict:
        return await self.db.get(ann.KB_VIEW + " WHERE tenant=%s AND id=%s", (actor.manage(), kb))

    async def list_kbs(self, actor: Identity, limit: int = 50, offset: int = 0) -> list[dict]:
        return await self.db.read(
            ann.KB_VIEW + " WHERE tenant=%s ORDER BY id LIMIT %s OFFSET %s",
            (actor.manage(), *page(limit, offset)),
        )

    async def create(self, actor: Identity, spec: Knowledge) -> dict:
        tenant = actor.manage()
        model = self.inference.resolve(spec.model)
        try:
            async with self.db.pool.connection() as c:
                saved = await one(
                    c,
                    """INSERT INTO er_kb(id,tenant,name,acl,config,model,dims)
                 VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                    (
                        uid(),
                        tenant,
                        spec.name,
                        spec.acl,
                        Jsonb(spec.config.model_dump()),
                        spec.model,
                        model.dimension,
                    ),
                )
                if not await one(c, ann.PARTITIONED):
                    saved["partition"] = "flat"
                elif self.options.partition_on_create is False:
                    if not await one(c, ann.SHARED):
                        raise Error("shared_partition_missing", 503)
                    saved["partition"] = "shared"
                else:
                    try:
                        async with c.transaction():
                            for statement in ann.provision(saved["id"]):
                                await c.execute(statement)
                    except (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled):
                        raise Error("partition_busy", 503) from None
                    saved["partition"] = "dedicated"
                return saved
        except psycopg.errors.UniqueViolation:
            raise Error("duplicate_name", 409) from None

    async def update(self, actor: Identity, kb: str, patch: Patch) -> dict:
        async with self.db.write(kb) as c:
            old = await one(
                c, "SELECT * FROM er_kb WHERE tenant=%s AND id=%s", (actor.manage(), kb), required=True
            )
            changes = patch.model_dump(exclude_none=True)
            old["config"].update({k: v for k, v in changes.items() if k in ("retention", "retrieval")})
            old.update(changes)
            try:
                return await one(
                    c,
                    """UPDATE er_kb SET name=%s,acl=%s,enabled=%s,config=%s,epoch=epoch+1
                             WHERE id=%s RETURNING *, """
                    + ann.LAYOUT,
                    (old["name"], old["acl"], old["enabled"], Jsonb(old["config"]), kb),
                )
            except psycopg.errors.UniqueViolation:
                raise Error("duplicate_name", 409) from None

    async def delete_kb(self, actor: Identity, kb: str) -> None:
        tenant = actor.manage()
        async with self.db.write(kb, purge=True) as c:
            # Revocation must commit before any cascade, index DDL or object I/O.
            added = await one(
                c,
                """INSERT INTO er_purge(kb,tenant)
                SELECT id,tenant FROM er_kb WHERE tenant=%s AND id=%s
                ON CONFLICT DO NOTHING RETURNING kb""",
                (tenant, kb),
            )
            if added:
                await c.execute("UPDATE er_kb SET enabled=false,epoch=epoch+1 WHERE id=%s", (kb,))
                await c.execute(
                    """UPDATE er_task SET status='cancelled',owner=NULL,
                    lease_until=NULL,finished_at=clock_timestamp()
                    WHERE kb=%s AND status IN ('pending','running')""",
                    (kb,),
                )
            else:
                await one(
                    c, "SELECT kb FROM er_purge WHERE tenant=%s AND kb=%s", (tenant, kb), required=True
                )
        # Each batch is restartable. Avoid making an entire library's FK
        # cascades fit inside one request or one PostgreSQL statement.
        for table in ("er_doc", "er_task"):
            while await self.db.read(
                f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} WHERE kb=%s ORDER BY id LIMIT 64) RETURNING id",
                (kb,),
            ):
                pass
        async with self.db.write(kb, purge=True) as c:
            await c.execute("DELETE FROM er_kb WHERE tenant=%s AND id=%s", (tenant, kb))
        while keys := await self.db.read("SELECT key FROM er_blob WHERE kb=%s LIMIT 128", (kb,)):
            try:
                for row in keys:
                    await self.blobs.delete(row["key"])
            except OSError:
                raise Error("storage_failure", 507) from None
            await self.db.read(
                "DELETE FROM er_blob WHERE key=ANY(%s) RETURNING key", ([r["key"] for r in keys],)
            )
        try:
            await discard(self, kb)
        except OSError:
            raise Error("storage_failure", 507) from None
        async with self.db.pool.connection() as c:
            await ann.cleanup(c, kb)
            await c.execute("DELETE FROM er_purge WHERE kb=%s", (kb,))

    async def import_texts(
        self, actor: Identity, kb: str, documents: list[Text], key: str | None = None
    ) -> str:
        if not 1 <= len(documents) <= self.options.max_batch:
            raise Error("batch_limit", 413)
        entries = []
        for d in documents:
            values = d.model_dump(mode="json")
            text = values.pop("text")
            entries.append((values, (dump(text) if isinstance(text, list) else text).encode()))
        return await self._push(actor, kb, entries, key)

    async def upload(
        self, actor: Identity, kb: str, document: Document, data: bytes, key: str | None = None
    ) -> str:
        return await self._push(actor, kb, [(document.model_dump(mode="json"), data)], key)

    async def _push(self, actor, kb, entries, key):
        await self.kb(actor, kb)
        if len({d["external_id"] for d, _ in entries}) != len(entries):
            raise Error("duplicate_batch_id")
        if sum(len(data) for _, data in entries) > self.options.max_request:
            raise Error("request_too_large", 413)
        async with receive(self, kb, entries, push=True) as c:
            task, new = await enqueue(
                c,
                self.options,
                kb,
                "push",
                {},
                key=key,
                identity=[{**d, "blob": kb + "/" + d["digest"]} for d, _ in entries],
            )
            if new:
                for item, _ in entries:
                    state = await index.accept(c, kb, "", task, item)
                    if state == "skipped":
                        item.pop("blob", None)
                    await add_item(c, task, item["external_id"], item, state)
        self.jobs.wake.set()
        return task

    async def permissions(
        self, actor: Identity, kb: str, access: Access, key: str | None = None
    ) -> str:
        await self.kb(actor, kb)
        async with self.db.write(kb) as c:
            request = access.model_dump(mode="json")
            doc = await one(
                c,
                """SELECT d.id,d.active,d.task,d.version,i.payload,e.version AS published,
                   e.blob,e.title,e.link,e.format,e.metadata,e.digest FROM er_doc d
                   LEFT JOIN er_item i ON i.task=d.task AND i.external_id=d.external_id
                   LEFT JOIN er_edition e ON e.id=d.active
                   WHERE d.kb=%s AND d.source='' AND d.external_id=%s AND NOT d.deleted""",
                (kb, access.external_id),
                required=True,
            )
            inline = doc["published"] == doc["version"]
            task, new = await enqueue(
                c, self.options, kb, "push", {}, key=key, identity=request, inline=inline
            )
            if new:
                # A permission change may supersede a still-pending content update.
                payload = doc["payload"]
                if not payload:
                    if doc["published"] != doc["version"]:
                        raise Error("revision_unavailable", 409)
                    payload = {
                        k: doc[k] for k in ("title", "link", "format", "metadata", "blob", "digest")
                    }
                payload.update(request)
                state = await index.accept(c, kb, "", task, payload)
                await add_item(c, task, access.external_id, payload, state)
                if inline:
                    if state == "pending":
                        await index.publish_access(c, kb, doc, task, payload)
                    await c.execute(
                        """UPDATE er_task SET status='succeeded',started_at=clock_timestamp(),
                                   finished_at=clock_timestamp() WHERE id=%s""",
                        (task,),
                    )
        self.jobs.wake.set()
        return task

    async def withdraw(
        self,
        actor: Identity,
        kb: str,
        external_id: str,
        version: int,
        changed_at: datetime | None = None,
    ) -> str:
        await self.kb(actor, kb)
        try:
            revision = Revision(external_id=external_id, version=version, changed_at=changed_at)
        except ValidationError:
            raise Error("invalid_revision") from None
        item = {**revision.model_dump(mode="json"), "deleted": True}
        async with self.db.write(kb) as c:
            return await index.accept(c, kb, "", "", item)

    async def documents(
        self, actor: Identity, kb: str, limit: int = 50, offset: int = 0, external_id: str | None = None
    ) -> list[dict]:
        await self.kb(actor, kb)
        return await self.db.read(
            """SELECT d.*,e.version AS searchable_version,e.title,e.link,e.metadata,
            e.published_at,e.format,e.model,e.digest,t.status AS task_status,
            (k.enabled AND cardinality(k.acl)>0 AND cardinality(d.acl)>0
                AND d.active IS NOT NULL AND NOT d.deleted AND
                (d.source='' OR coalesce(s.enabled AND NOT s.blocked,false))) AS searchable
            FROM er_doc d JOIN er_kb k ON k.id=d.kb LEFT JOIN er_edition e ON e.id=d.active
            LEFT JOIN er_task t ON t.id=d.task LEFT JOIN er_source s ON s.id=d.source
            WHERE d.kb=%s AND (%s::text IS NULL OR d.external_id=%s)
            ORDER BY d.id LIMIT %s OFFSET %s""",
            (kb, external_id, external_id, *page(limit, offset)),
        )

    async def versions(
        self, actor: Identity, kb: str, doc: str, limit: int = 50, offset: int = 0
    ) -> list[dict]:
        await self.kb(actor, kb)
        return await self.db.read(
            """SELECT e.id,e.version,e.title,e.link,e.metadata,e.format,e.digest,e.model,
            e.changed_at,e.discovered_at,e.published_at,e.retired_at,e.dims,(d.active IS NOT DISTINCT FROM e.id) AS active
            FROM er_edition e JOIN er_doc d ON d.id=e.doc WHERE d.kb=%s AND d.id=%s AND e.published_at IS NOT NULL
            ORDER BY e.published_at DESC,e.id LIMIT %s OFFSET %s""",
            (kb, doc, *page(limit, offset)),
        )

    async def rebuild(self, actor: Identity, kb: str, spec: Rebuild, key: str | None = None) -> str:
        async with self.db.write(kb) as c:
            info = await one(
                c, "SELECT * FROM er_kb WHERE tenant=%s AND id=%s", (actor.manage(), kb), required=True
            )
            target = self.inference.resolve(spec.model or info["model"])
            config = info["config"]
            if spec.split:
                config["split"] = spec.split.model_dump()
            params = dict(
                config=config, model=target.embedding, dims=target.dimension, epoch=info["epoch"]
            )
            task, new = await enqueue(
                c, self.options, kb, "rebuild", params, key=key, identity=spec.model_dump()
            )
            if new:
                await c.execute(
                    """INSERT INTO er_item(task,external_id,payload)
                   SELECT %s,d.id,to_jsonb(e) || jsonb_build_object('external_id',d.external_id,'source',d.source)
                   FROM er_doc d JOIN er_edition e ON e.id=d.active WHERE d.kb=%s AND NOT d.deleted""",
                    (task, kb),
                )
        self.jobs.wake.set()
        return task

    async def task(self, actor: Identity, task: str) -> dict:
        async with self.db.pool.connection() as c:
            result = await one(
                c,
                """SELECT t.id,t.kb,t.source,t.kind,t.status,t.attempts,t.error,
                 t.created_at,t.started_at,t.finished_at FROM er_task t JOIN er_kb k ON t.kb=k.id
                 WHERE k.tenant=%s AND t.id=%s""",
                (actor.manage(), task),
                required=True,
            )
            result["counts"] = {r["status"]: r["n"] for r in await rows(c, COUNTS, (task,))}
            result["total"] = sum(result["counts"].values())
            return result

    async def items(
        self, actor: Identity, task: str, limit: int = 50, offset: int = 0, failed: bool = False
    ) -> list[dict]:
        await self.task(actor, task)
        return await self.db.read(
            """SELECT payload->>'external_id' AS external_id,status,error,attempts
            FROM er_item WHERE task=%s AND (NOT %s OR status='failed') ORDER BY external_id LIMIT %s OFFSET %s""",
            (task, failed, *page(limit, offset)),
        )

    async def history(
        self, actor: Identity, kb: str, source: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[dict]:
        await self.kb(actor, kb)
        return await self.db.read(
            """SELECT id,kb,source,kind,status,error,attempts,created_at,started_at,finished_at
            FROM er_task WHERE kb=%s AND (%s::text IS NULL OR source=%s)
            ORDER BY created_at DESC,id LIMIT %s OFFSET %s""",
            (kb, source, source, *page(limit, offset)),
        )

    async def wait(self, actor: Identity, task: str, timeout: float = 120) -> dict:
        async with asyncio.timeout(timeout):
            while True:
                state = await self.task(actor, task)
                if state["status"] in FINISHED:
                    return state
                await asyncio.sleep(0.05)

    async def search(self, actor: Identity, query: Query) -> dict:
        with self.stats.stage("search"):
            try:
                return await self.searcher.run(actor, query)
            except Error as exc:
                self.stats.counts["search_denied" if exc.status == 403 else "search_failure"] += 1
                raise
            except TimeoutError:
                self.stats.counts["search_failure"] += 1
                raise Error("timeout", 504) from None
            except psycopg.Error:
                self.stats.counts["search_failure"] += 1
                raise Error("database_unavailable", 503) from None

    async def save_source(
        self, actor: Identity, kb: str, spec: Source, source: str | None = None
    ) -> str:
        return await self.syncer.save(actor, kb, spec, source)

    async def sources(self, actor: Identity, kb: str, limit: int = 50, offset: int = 0) -> list[dict]:
        await self.kb(actor, kb)
        return await self.db.read(
            "SELECT s.*,(SELECT count(*) FROM er_doc d WHERE d.source=s.id AND d.failed_change IS NOT NULL AND NOT d.deleted) AS quarantined_docs FROM er_source s WHERE kb=%s ORDER BY id LIMIT %s OFFSET %s",
            (kb, *page(limit, offset)),
        )

    async def source(self, actor: Identity, kb: str, source: str) -> dict:
        await self.kb(actor, kb)
        return await self.db.get(
            "SELECT s.*,(SELECT count(*) FROM er_doc d WHERE d.source=s.id AND d.failed_change IS NOT NULL AND NOT d.deleted) AS quarantined_docs FROM er_source s WHERE kb=%s AND id=%s",
            (kb, source),
        )

    async def test_source(self, actor: Identity, kb: str, source: str) -> dict:
        rec = await self.source(actor, kb, source)
        spec = Source.model_validate(rec["spec"])
        try:
            async with asyncio.timeout(self.options.request_seconds):
                await self.syncer.connector(spec, actor.tenant).test(spec)
            return {"ready": True}
        except Exception:
            raise Error("connection_failed", 502) from None

    async def remove_source(self, actor: Identity, kb: str, source: str) -> None:
        await self.source(actor, kb, source)
        async with self.db.write(kb) as c:
            await cancel_tasks(c, "source=%s", (source,))
            await c.execute(
                """UPDATE er_edition SET retired_at=now() WHERE id IN
                               (SELECT active FROM er_doc WHERE source=%s)""",
                (source,),
            )
            await c.execute("UPDATE er_doc SET deleted=true,active=NULL WHERE source=%s", (source,))
            await c.execute("DELETE FROM er_source WHERE kb=%s AND id=%s", (kb, source))
            await index.bump(c, kb)

    async def sync(
        self,
        actor: Identity,
        kb: str,
        source: str,
        request: Sync | None = None,
        key: str | None = None,
        webhook: bool = False,
    ) -> str:
        await self.kb(actor, kb)
        async with self.db.write(kb) as c:
            task = await self.syncer.trigger(c, kb, source, request or Sync(), key, webhook)
        self.jobs.wake.set()
        return task

    async def cancel(self, actor: Identity, task: str) -> dict:
        current = await self.task(actor, task)
        async with self.db.write(current["kb"]) as c:
            await cancel_tasks(c, "id=%s", (task,))
        return await self.task(actor, task)

    async def retry(self, actor: Identity, task: str) -> str:
        prev = await self.task(actor, task)
        if prev["status"] not in ("failed", "partial", "cancelled"):
            raise Error("not_retryable", 409)
        kb = prev["kb"]
        opts = (await self.db.get("SELECT options FROM er_task WHERE id=%s", (task,)))["options"]
        if prev["kind"] == "sync":
            return await self.sync(actor, kb, prev["source"], Sync(**{**opts, "retry_isolated": True}))
        if prev["kind"] == "rebuild":
            return await self.rebuild(
                actor, kb, Rebuild(split=opts["config"]["split"], model=opts["model"])
            )
        async with self.db.write(kb) as c:
            new, _ = await enqueue(c, self.options, kb, "push", {})
            await c.execute(
                """INSERT INTO er_item(task,external_id,payload,status)
                SELECT %s,i.external_id,i.payload,CASE WHEN d.task=%s THEN 'pending' ELSE 'skipped' END
                FROM er_item i LEFT JOIN er_doc d ON d.kb=%s AND d.source='' AND d.external_id=i.external_id
                WHERE i.task=%s AND i.status IN ('failed','cancelled','pending')""",
                (new, task, kb, task),
            )
            await c.execute(
                """UPDATE er_doc SET task=%s,error=NULL WHERE task=%s AND
                external_id IN (SELECT external_id FROM er_item WHERE task=%s AND status='pending')""",
                (new, task, new),
            )
        self.jobs.wake.set()
        return new

    async def health(self) -> dict:
        try:
            await self.db.get("SELECT 1 AS connected")
            db = True
        except Exception:
            db = False
        models = {}
        for name, m in self.inference.models.items():
            try:
                async with asyncio.timeout(min(3, self.options.model_seconds)):
                    models[name] = await m.health()
            except Exception as exc:
                models[name] = {
                    "ready": False,
                    "error": code(exc) if isinstance(exc, Error) else "model_unavailable",
                }
        return {
            "ready": db and all(r.get("ready") for r in models.values()),
            "database": db,
            "models": models,
        }

    async def metrics(self, actor: Identity) -> dict:
        actor.manage()
        stats = self.stats.snapshot()
        stats["queue"] = await self.db.read(
            """SELECT t.status,count(*) AS count FROM er_task t
              JOIN er_kb k ON k.id=t.kb WHERE k.tenant=%s AND t.status IN ('pending','running')
              GROUP BY t.status""",
            (actor.tenant,),
        )
        return stats

    async def collect(self, actor: Identity, kb: str) -> dict:
        info = await self.kb(actor, kb)
        policy = info["config"]["retention"]
        result = {}
        async with self.db.write(kb) as c:
            # A writer may commit its stage after cancellation or a process may die
            # before publication. Never collect a stage covered by a recoverable task.
            await c.execute(
                """UPDATE er_edition e SET retired_at=now() FROM er_doc d
                WHERE d.kb=%s AND d.id=e.doc AND e.published_at IS NULL AND e.retired_at IS NULL
                AND NOT EXISTS(SELECT FROM er_task t WHERE t.id=e.build AND t.status IN ('pending','running'))""",
                (kb,),
            )
            # Active pointers always win over age. Staged rebuilds have no retired_at.
            result["tasks"] = (
                await c.execute(
                    """DELETE FROM er_task WHERE kb=%s
                AND finished_at IS NOT NULL AND finished_at<now()-interval '1 day'*
                  (CASE WHEN status='succeeded' THEN %s ELSE %s END)""",
                    (kb, policy["task_days"], policy["failed_days"]),
                )
            ).rowcount
            result["parents"] = (
                await c.execute(
                    """DELETE FROM er_parent p USING er_edition e,er_doc d
                  WHERE p.edition=e.id AND d.id=e.doc AND d.kb=%s AND d.active IS DISTINCT FROM e.id
                  AND NOT EXISTS(SELECT FROM er_edition live WHERE live.doc=d.id
                    AND live.physical=e.id AND live.retired_at IS NULL)
                  AND e.retired_at<now()-interval '1 day'*%s""",
                    (kb, policy["index_days"]),
                )
            ).rowcount
            result["history"] = (
                await c.execute(
                    """DELETE FROM er_edition e USING er_doc d
                  WHERE e.doc=d.id AND d.kb=%s AND d.active IS DISTINCT FROM e.id
                  AND NOT EXISTS(SELECT FROM er_edition live WHERE live.doc=d.id
                    AND live.physical=e.id AND live.retired_at IS NULL)
                  AND e.retired_at<now()-interval '1 day'*%s""",
                    (kb, policy["history_days"]),
                )
            ).rowcount
            await c.execute(
                """DELETE FROM er_upload u USING er_blob b WHERE b.key=u.key AND b.kb=%s
                  AND u.started_at<now()-greatest(interval '1 hour'*%s,interval '1 second'*%s)""",
                (kb, self.options.tmp_hours, self.options.request_seconds * 2),
            )
            await c.execute(
                """WITH removed AS (DELETE FROM er_blob b WHERE kb=%s
                 AND NOT EXISTS(SELECT FROM er_upload u WHERE u.key=b.key)
                 AND created_at<now()-greatest(interval '1 day'*%s,interval '1 second'*%s)
                 AND NOT EXISTS (SELECT FROM er_edition e JOIN er_doc d ON d.id=e.doc
                      WHERE e.blob=b.key AND (e.retired_at IS NULL OR d.active=e.id))
                 AND NOT EXISTS (SELECT FROM er_item i JOIN er_task t ON i.task=t.id
                       WHERE i.payload->>'blob'=b.key AND t.status<>'succeeded')
                 RETURNING key,kb) INSERT INTO er_discard(key,kb) SELECT key,kb FROM removed""",
                (kb, policy["original_days"], self.options.request_seconds * 2),
            )
        try:
            result["originals"] = await discard(self, kb)
        except OSError:
            raise Error("storage_failure", 507) from None
        result["temporary"] = await self.blobs.clean(self.options.tmp_hours * 3600)
        return result
