"""Prepare outside transactions. Publish only when the desired revision and model still match."""

import asyncio

from psycopg.types.json import Jsonb

from . import parser
from .runtime import digest, dump, one, uid
from .types import Config, DocumentError, Error


async def fence(c, task):
    return await one(
        c,
        """SELECT k.* FROM er_task t JOIN er_kb k ON k.id=t.kb
        WHERE t.id=%s AND t.status='running' AND t.owner=%s AND t.lease_until>clock_timestamp()
        FOR UPDATE OF t""",
        (task["id"], task["owner"]),
        required=True,
    )


async def bump(c, kb, published=False):
    await c.execute(
        """UPDATE er_kb SET epoch=epoch+1,
       published_at=CASE WHEN %s THEN clock_timestamp() ELSE published_at END WHERE id=%s""",
        (published, kb),
    )


def restrict(old, new):
    if "*" in new:
        return old
    if "*" in old:
        return new
    return sorted(set(old).intersection(new))


async def accept(c, kb, source, task, item, *, refresh=False, verify_scope=False):
    # Called under the KB lock, including for source tombstones and permission-only changes.
    key = (kb, source, item["external_id"])
    old = await one(c, "SELECT * FROM er_doc WHERE kb=%s AND source=%s AND external_id=%s", key)
    version = item["version"]
    deleted = item.get("deleted", False)
    fp = digest({k: v for k, v in item.items() if k not in ("blob", "changed_at")})
    if old and version < old["version"]:
        if verify_scope:
            raise Error("stale_snapshot", 409)
        return "skipped"
    if old and version == old["version"]:
        if old["deleted"] and not old["missing"] and not deleted:
            return "skipped"
        isolated = source and old["failed_change"] and not deleted
        if isolated and fp == old["fingerprint"] and not refresh:
            return "skipped"
        # Only an unpublished, isolated revision may be repaired in place.
        repaired = (
            isolated and item.get("digest") and item["digest"] != old["failed_change"].get("digest")
        )
        if fp != old["fingerprint"] and not repaired and not deleted and not old["missing"]:
            raise Error("version_conflict", 409)
        if deleted and old["deleted"] and not old["missing"]:
            return "skipped"
        if (
            not deleted
            and not source
            and old["task"] != task
            and await one(
                c,
                """SELECT 1 FROM er_task t JOIN er_item i ON t.id=i.task WHERE t.id=%s
                    AND i.external_id=%s AND t.status IN ('pending','running') AND i.status='pending'""",
                (old["task"], item["external_id"]),
            )
        ):
            return "skipped"
        if not deleted and old["active"]:
            current = await one(
                c, "SELECT version,digest FROM er_edition WHERE id=%s", (old["active"],)
            )
            if current and current["version"] == version:
                if not verify_scope or item.get("digest"):
                    return "skipped"
                # The connector supplied no digest. Re-read the bytes before
                # allowing an unchanged version across a scope boundary.
                item["digest"] = current["digest"]
    acl = item.get("acl")
    if acl is None:
        acl = old["acl"] if old else ["*"]
    item["acl"] = acl
    effective = restrict(old["acl"], acl) if old and old["active"] else acl
    if deleted and old and old["active"]:
        await c.execute(
            "UPDATE er_edition SET retired_at=clock_timestamp() WHERE id=%s", (old["active"],)
        )
    await c.execute(
        """INSERT INTO er_doc(id,kb,source,external_id,version,fingerprint,acl,deleted,task,changed_at)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(kb,source,external_id) DO UPDATE SET
          version=excluded.version,fingerprint=excluded.fingerprint,acl=excluded.acl,
          deleted=excluded.deleted,missing=false,task=excluded.task,changed_at=excluded.changed_at,
          discovered_at=clock_timestamp(),error=NULL,
          failed_change=CASE WHEN excluded.deleted OR excluded.version>er_doc.version OR excluded.fingerprint<>er_doc.fingerprint
            THEN NULL ELSE er_doc.failed_change END,
          active=CASE WHEN excluded.deleted THEN NULL ELSE er_doc.active END""",
        (uid(), *key, version, fp, effective, deleted, task, item.get("changed_at")),
    )
    if deleted or (old and effective != old["acl"]):
        await bump(c, kb)
    return "deleted" if deleted else "pending"


async def publish_access(c, kb, doc, task, item):
    """A pure ACL revision has no background work. Caller holds the publication lock."""
    edition = uid()
    await one(
        c,
        """INSERT INTO er_edition(id,doc,version,title,link,metadata,format,digest,blob,
             model,dims,build,changed_at,discovered_at,physical,chunk_count,title_terms,lexical_length,published_at)
             SELECT %s,e.doc,%s,e.title,e.link,e.metadata,e.format,e.digest,e.blob,e.model,e.dims,
                %s,%s,clock_timestamp(),coalesce(e.physical,e.id),e.chunk_count,e.title_terms,
                e.lexical_length,clock_timestamp() FROM er_edition e
             WHERE e.id=%s AND e.doc=%s AND e.retired_at IS NULL RETURNING id""",
        (edition, item["version"], task, item.get("changed_at"), doc["active"], doc["id"]),
        required=True,
    )
    await c.execute("UPDATE er_edition SET retired_at=clock_timestamp() WHERE id=%s", (doc["active"],))
    await c.execute("UPDATE er_doc SET active=%s,acl=%s WHERE id=%s", (edition, item["acl"], doc["id"]))
    await c.execute("UPDATE er_item SET status='indexed',attempts=1 WHERE task=%s", (task,))
    await bump(c, kb, True)


def materialize(parents, model, segmenter):
    children = []
    for seq, p in enumerate(parents):
        path = " / ".join(p.location.get("heading", []))
        prefix = " ".join(filter(None, [path, p.location.get("sheet", "")]))[-56:]
        for pos, body in p.children:
            text = (prefix + "\n" + body).strip()
            if len(text) > 4096:
                raise DocumentError("table_header_too_long")
            terms = " ".join(parser.tokens(text, segmenter))
            children.append(
                (seq, pos, text, terms, digest([model.embedding, model.dimension, "v1", text]))
            )
    return children


class IngestBatches:
    """Coalesce independent short documents in one KB, leaving long documents batched as-is."""

    def __init__(self, sdk):
        self.sdk = sdk
        self.pending = {}
        self.running = set()
        self.lane = asyncio.Semaphore(1)

    async def encode(self, kb, model, texts):
        if self.sdk.options.ingest_parallel == 1 or len(texts) >= self.sdk.options.embed_batch:
            async with self.lane:
                return await self.sdk.inference.call(model, texts, background=True)
        key = (kb, model.embedding)
        future = asyncio.get_running_loop().create_future()
        if key not in self.pending:
            self.pending[key] = []
            task = asyncio.create_task(self.flush(key, model))
            self.running.add(task)
            task.add_done_callback(self.running.discard)
        self.pending[key].append((texts, future))
        return await future

    async def flush(self, key, model):
        await asyncio.sleep(0.008)
        waiters = self.pending.pop(key)
        unique = list(dict.fromkeys(t for texts, f in waiters if not f.cancelled() for t in texts))
        output: dict[str, list[float]] = {}
        size = self.sdk.options.embed_batch
        try:
            for start in range(0, len(unique), size):
                batch = unique[start : start + size]
                async with self.lane:
                    vectors = await self.sdk.inference.call(model, batch, background=True)
                output.update(zip(batch, vectors, strict=True))
        except Exception as exc:
            for _, future in waiters:
                if not future.done():
                    future.set_exception(exc)
            return
        for texts, future in waiters:
            if not future.done():
                future.set_result([output[t] for t in texts])

    async def stop(self):
        for task in self.running:
            task.cancel()
        await asyncio.gather(*self.running, return_exceptions=True)


async def vectors(sdk, task, children, model):
    texts = {h: text for _, _, text, _, h in children}
    selected = {}
    if sdk.options.vector_reuse:
        hits = await sdk.db.read(
            """SELECT DISTINCT ON (input_hash) input_hash,embedding::text AS v
           FROM er_chunk WHERE kb=%s AND input_hash=ANY(%s)""",
            (task["kb"], list(texts)),
        )
        selected = {h["input_hash"]: h["v"] for h in hits}
    sdk.stats.counts["reuse_lookup"] += len(children)
    sdk.stats.counts["reuse_hit"] += len(children) - len(texts) + len(selected)
    todo = [h for h in texts if h not in selected]
    batch = sdk.options.embed_batch
    for i in range(0, len(todo), batch):
        await sdk.jobs.check(task)
        keys = todo[i : i + batch]
        values = await sdk.background.encode(task["kb"], model, [texts[h] for h in keys])
        selected.update(zip(keys, map(dump, values), strict=True))
    return selected


async def write_chunks(c, kb, edition, parents, children, embeddings):
    async with c.cursor() as cur:
        async with cur.copy("COPY er_parent(edition,seq,body,location) FROM STDIN") as copy:
            for i, p in enumerate(parents):
                await copy.write_row((edition, i, p.body, Jsonb(p.location)))
        await cur.executemany(
            """INSERT INTO er_chunk(kb,edition,parent,pos,body,terms,input_hash,embedding)
            VALUES(%s,%s,%s,%s,%s,to_tsvector('simple',%s),%s,%s::vector)""",
            [
                (kb, edition, i, pos, text, terms, h, embeddings[h])
                for i, pos, text, terms, h in children
            ],
        )


async def index_item(sdk, task, item, raw=None, *, attempts):
    kb = task["kb"]
    rebuild = task["kind"] == "rebuild"
    options = task["options"]
    source = item.get("source", task["source"] or "")
    doc = await sdk.db.get(
        """SELECT d.*,e.digest,e.format,e.title,coalesce(e.physical,e.id) AS physical,e.chunk_count,k.model,k.dims,k.config,
        built.id AS staged,built.stage_key,built.published_at AS committed,e.title_terms IS NULL AS legacy
        FROM er_doc d JOIN er_kb k ON k.id=d.kb LEFT JOIN er_edition e ON d.active=e.id
        LEFT JOIN er_edition built ON built.build=%s AND built.doc=d.id AND built.version=%s
        WHERE d.kb=%s AND d.source=%s AND d.external_id=%s""",
        (task["id"], item["version"], kb, source, item["external_id"]),
    )
    if doc["deleted"] or (not rebuild and doc["task"] != task["id"]):
        return "skipped"

    async def mark_indexed(c):
        await c.execute(
            """UPDATE er_item SET status='indexed',error=NULL,attempts=attempts+%s
                WHERE task=%s AND external_id=%s AND status='pending'""",
            (attempts, task["id"], doc["id"] if rebuild else item["external_id"]),
        )

    if doc["committed"]:
        # Handle a replay after an ambiguous commit without inserting another edition.
        async with sdk.db.write(kb) as c:
            await fence(c, task)
            await mark_indexed(c)
        return "indexed"
    model = (
        sdk.inference.resolve(options["model"], options["dims"])
        if rebuild
        else sdk.inference.resolve(doc["model"], doc["dims"])
    )
    config = Config.model_validate(options["config"] if rebuild else doc["config"])
    unchanged = not rebuild and doc["digest"] == item["digest"] and doc["format"] == item["format"]
    # Legacy chunks also contain the original title. Rebuild them only on the first rename.
    unchanged = unchanged and not (doc["legacy"] and doc["title"] != item["title"])
    stage_key = digest(
        [
            doc["active"],
            item["digest"],
            item["format"],
            item["title"],
            item["metadata"],
            item.get("link"),
            item.get("acl"),
            model.embedding,
            model.dimension,
            config.split.model_dump(),
        ]
    )
    if doc["staged"] and doc["stage_key"] != stage_key:
        raise Error("index_changed", 409)
    if not unchanged and not doc["staged"]:
        if raw is None:
            raw = await sdk.blobs.get(item["blob"])
        if await asyncio.to_thread(digest, raw) != item["digest"]:
            raise Error("corrupt_original")
        with sdk.stats.stage("parse"):
            async with sdk.parse_gate, asyncio.timeout(sdk.options.parse_seconds + 1):
                sections = await sdk.parser(raw, item["format"], sdk.options)
                parents = await asyncio.to_thread(sdk.splitter, sections, config.split, sdk.options)
                children = await asyncio.to_thread(materialize, parents, model, config.split.segmenter)
        if not children:
            raise DocumentError("empty_document")
        embeddings = await vectors(sdk, task, children, model)
    edition = doc["staged"] or uid()
    # Fence only partition moves. Take this before any FK locks, never the publication lock.
    if not doc["staged"]:
        async with sdk.db.pool.connection() as c:
            if not unchanged:
                await c.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,3))", (kb,))
            staged = await one(
                c,
                """INSERT INTO er_edition(id,doc,version,title,link,metadata,format,digest,blob,
                model,dims,build,changed_at,discovered_at,physical,chunk_count,title_terms,stage_key)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,to_tsvector('simple',%s),%s)
                ON CONFLICT (build,doc,version) DO NOTHING RETURNING id""",
                (
                    edition,
                    doc["id"],
                    item["version"],
                    item["title"],
                    item.get("link"),
                    Jsonb(item["metadata"]),
                    item["format"],
                    item["digest"],
                    item["blob"],
                    model.embedding,
                    model.dimension,
                    task["id"],
                    item.get("changed_at"),
                    item.get("discovered_at", doc["discovered_at"]),
                    doc["physical"] if unchanged else None,
                    doc["chunk_count"] if unchanged else len(children),
                    None
                    if unchanged and doc["legacy"]
                    else " ".join(parser.tokens(item["title"], config.split.segmenter)),
                    stage_key,
                ),
            )
            if not staged:
                # Another lease owner committed the same stage. Never adopt different content.
                winner = await one(
                    c,
                    """SELECT id FROM er_edition WHERE build=%s AND doc=%s
                   AND version=%s AND stage_key=%s AND retired_at IS NULL""",
                    (task["id"], doc["id"], item["version"], stage_key),
                    required=True,
                )
                edition = winner["id"]
            elif unchanged:
                sdk.stats.counts["unchanged"] += 1
            else:
                with sdk.stats.stage("write"):
                    await write_chunks(c, kb, edition, parents, children, embeddings)
                    await c.execute("SELECT er_summarize(%s,%s)", (kb, edition))
            if staged:
                await c.execute(
                    """UPDATE er_edition e SET lexical_length=b.token_count+e.chunk_count*er_length(e.title_terms)
                FROM er_edition b WHERE b.id=coalesce(e.physical,e.id) AND e.id=%s""",
                    (edition,),
                )
    # Phase two takes the KB lock first. A restart can publish a complete committed stage.
    async with sdk.db.write(kb) as c:
        current = await fence(c, task)
        await one(
            c, "SELECT 1 FROM er_edition WHERE id=%s AND retired_at IS NULL", (edition,), required=True
        )
        latest = await one(c, "SELECT * FROM er_doc WHERE id=%s", (doc["id"],), required=True)
        if not rebuild:
            if latest["task"] != task["id"] or latest["deleted"]:
                await c.execute(
                    "UPDATE er_edition SET retired_at=now() WHERE id=%s AND published_at IS NULL",
                    (edition,),
                )
                return "skipped"
            if (
                current["model"],
                current["dims"],
                Config.model_validate(current["config"]).split.model_dump(),
            ) != (
                model.embedding,
                model.dimension,
                config.split.model_dump(),
            ) or latest["active"] != doc["active"]:
                raise Error("index_changed", 409)
        elif current["epoch"] != options["epoch"]:
            raise Error("index_changed", 409)
        if not rebuild:
            await c.execute(
                "UPDATE er_edition SET retired_at=clock_timestamp() WHERE id=%s", (doc["active"],)
            )
            timing = await one(
                c,
                """UPDATE er_edition SET published_at=clock_timestamp() WHERE id=%s
                RETURNING extract(epoch FROM published_at-discovered_at) AS latency,
                          extract(epoch FROM published_at-changed_at) AS age""",
                (edition,),
            )
            await c.execute(
                "UPDATE er_doc SET active=%s,acl=%s,error=NULL,failed_change=NULL WHERE id=%s",
                (edition, item["acl"], doc["id"]),
            )
            await bump(c, kb, True)
        # A concurrent cancellation must see either both changes or neither.
        await mark_indexed(c)
    if not rebuild:
        sdk.stats.timing("discovery_to_publish", float(timing["latency"]) * 1000)
        if timing["age"] is not None:
            sdk.stats.timing("change_to_publish", float(timing["age"]) * 1000)
            sdk.stats.timing("change_to_discovery", float(timing["age"] - timing["latency"]) * 1000)
        sdk.stats.event(
            "published",
            task=task["id"],
            latency_s=float(timing["latency"]),
            age_s=float(timing["age"]) if timing["age"] is not None else None,
        )
    return "indexed"


async def switch(c, task):
    opts = task["options"]
    current = await fence(c, task)
    if current["epoch"] != opts["epoch"]:
        raise Error("index_changed", 409)
    incomplete = await one(
        c,
        """SELECT 1 FROM er_doc d WHERE d.kb=%s AND d.active IS NOT NULL
       AND NOT EXISTS(SELECT 1 FROM er_edition e WHERE e.doc=d.id AND e.build=%s AND e.retired_at IS NULL) LIMIT 1""",
        (task["kb"], task["id"]),
    )
    if incomplete:
        raise Error("incomplete_build", 409)
    await c.execute(
        """UPDATE er_edition SET retired_at=now() WHERE id IN
        (SELECT active FROM er_doc WHERE kb=%s AND active IS NOT NULL)""",
        (task["kb"],),
    )
    await c.execute(
        """UPDATE er_doc d SET active=e.id FROM er_edition e
        WHERE e.build=%s AND e.retired_at IS NULL AND d.id=e.doc""",
        (task["id"],),
    )
    await c.execute("UPDATE er_edition SET published_at=now() WHERE build=%s", (task["id"],))
    await c.execute(
        """UPDATE er_kb SET config=%s,model=%s,dims=%s WHERE id=%s""",
        (Jsonb(opts["config"]), opts["model"], opts["dims"], task["kb"]),
    )
    await bump(c, task["kb"], True)
