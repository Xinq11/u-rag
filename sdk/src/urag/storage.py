import asyncio
import os
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from .runtime import digest, one, rows, uid
from .types import DocumentError, Error


class Blobs(Protocol):
    async def put(self, key: str, data: bytes) -> None: ...
    async def get(self, key: str) -> bytes: ...
    async def delete(self, key: str) -> None: ...
    async def clean(self, seconds: int) -> int: ...


class Disk:
    def __init__(self, root, min_free):
        self.root = Path(root)
        self.min_free = min_free

    def _put(self, key, data):
        target = self.root / key
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.exists():
            return
        if shutil.disk_usage(self.root).free < self.min_free + len(data):
            raise Error("insufficient_space", 507)
        tmp = target.with_suffix("." + uid() + ".tmp")
        try:
            with open(tmp, "xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)

    async def put(self, key, data):
        writing = asyncio.create_task(asyncio.to_thread(self._put, key, data))
        try:
            await asyncio.shield(writing)
        except asyncio.CancelledError:
            # Cancelling to_thread cannot stop a filesystem write. Keep the
            # reservation until the writer has finished its atomic rename.
            await asyncio.gather(writing, return_exceptions=True)
            raise
        except OSError:
            raise Error("storage_failure", 507) from None

    async def get(self, key):
        return await asyncio.to_thread((self.root / key).read_bytes)

    async def delete(self, key):
        await asyncio.to_thread((self.root / key).unlink, missing_ok=True)

    async def clean(self, seconds):
        def sweep():
            count = 0
            for path in self.root.glob("*/*.tmp"):
                if path.is_file() and path.stat().st_mtime < time.time() - seconds:
                    path.unlink(missing_ok=True)
                    count += 1
            return count

        return await asyncio.to_thread(sweep)


async def reserve(store, kb, entries, writer, push):
    # Charge a batch atomically, once per content hash. Never hold a connection during uploads.
    for item, data in entries:
        if len(data) > store.options.max_bytes:
            raise DocumentError("file_too_large", 413)
        actual = await asyncio.to_thread(digest, data)
        if item.get("digest") is not None and item["digest"] != actual:
            raise Error("source_changed", 409)
        item.update(blob=kb + "/" + actual, digest=actual)
    async with store.db.write(kb) as c:
        await one(c, "SELECT id FROM er_kb WHERE id=%s", (kb,), required=True)
        versions = {}
        if push:
            versions = {
                d["external_id"]: d["version"]
                for d in await rows(
                    c,
                    "SELECT external_id,version FROM er_doc WHERE kb=%s AND source='' AND external_id=ANY(%s)",
                    (kb, [item["external_id"] for item, _ in entries]),
                )
            }
        originals = {
            item["blob"]: data
            for item, data in entries
            if item["version"] >= versions.get(item["external_id"], 0)
        }
        if originals:
            existing = await rows(
                c,
                """SELECT key,split_part(key,'.',1) AS content FROM er_blob
                      WHERE kb=%s AND split_part(key,'.',1)=ANY(%s)""",
                (kb, list(originals)),
            )
            keys_by_content = {r["content"]: r["key"] for r in existing}
            for content in originals:
                keys_by_content.setdefault(content, content + "." + uid())
            for item, _ in entries:
                item["blob"] = keys_by_content.get(item["blob"], item["blob"])
            originals = {keys_by_content[k]: v for k, v in originals.items()}
            keys = list(originals)
            await c.execute(
                """INSERT INTO er_blob(key,kb,bytes)
                SELECT key,%s,size FROM unnest(%s::text[],%s::bigint[]) t(key,size)
                ON CONFLICT(key) DO NOTHING""",
                (kb, keys, [len(originals[k]) for k in keys]),
            )
            used = await one(c, "SELECT original_bytes AS used FROM er_kb WHERE id=%s", (kb,))
            if used["used"] > store.options.quota_bytes:
                raise Error("quota_exceeded", 507)
            await c.execute(
                "INSERT INTO er_upload(writer,key) SELECT %s,unnest(%s::text[])", (writer, keys)
            )
    return originals


async def release(c, writer):
    keys = await rows(c, "DELETE FROM er_upload WHERE writer=%s RETURNING key", (writer,))
    if not keys:
        return []
    # Only unreferenced, unclaimed bytes may be discarded. Do not touch retained history.
    abandoned = await rows(
        c,
        """WITH removed AS (DELETE FROM er_blob b WHERE key=ANY(%s)
            AND NOT EXISTS(SELECT FROM er_upload u WHERE u.key=b.key)
            AND NOT EXISTS(SELECT FROM er_item i WHERE i.payload->>'blob'=b.key)
            AND NOT EXISTS(SELECT FROM er_edition e WHERE e.blob=b.key)
            RETURNING kb,key) INSERT INTO er_discard(kb,key) SELECT kb,key FROM removed RETURNING key""",
        ([r["key"] for r in keys],),
    )
    return [r["key"] for r in abandoned]


async def discard(store, kb, keys=None):
    """Delete committed tombstones only. A failed delete remains retryable."""
    count = 0
    while True:
        batch = await store.db.read(
            """SELECT key FROM er_discard WHERE kb=%s
                AND (%s::text[] IS NULL OR key=ANY(%s)) LIMIT 64""",
            (kb, keys, keys),
        )
        if not batch:
            return count
        for row in batch:
            await store.blobs.delete(row["key"])
        deleted = await store.db.read(
            "DELETE FROM er_discard WHERE kb=%s AND key=ANY(%s) RETURNING key",
            (kb, [r["key"] for r in batch]),
        )
        count += len(deleted)


@asynccontextmanager
async def receive(store, kb, entries, *, push=False):
    writer = uid()
    originals = await reserve(store, kb, entries, writer, push)
    try:
        async with asyncio.timeout(store.options.request_seconds):
            for key, data in originals.items():
                await store.blobs.put(key, data)
        async with store.db.write(kb) as c:
            await one(c, "SELECT id FROM er_kb WHERE id=%s", (kb,), required=True)
            yield c
            abandoned = await release(c, writer)
    except BaseException:
        async with store.db.write(kb, purge=True) as c:
            abandoned = await release(c, writer)
            deleted = not await one(c, "SELECT id FROM er_kb WHERE id=%s", (kb,))
        if abandoned:
            await discard(store, kb, abandoned)
        if deleted:
            # The purge may have finished while put() was still in flight.
            for key in originals:
                await store.blobs.delete(key)
        raise
    if abandoned:
        await discard(store, kb, abandoned)
