"""Read an immutable customer change log with commit-ordered revisions.

The server binds one DSN to one tenant. Source options cannot select SQL or credentials.
"""

import json

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from urag.connectors import Page
from urag.types import Change


class PostgresFeed:
    def __init__(self, dsn, page_size=50):
        if page_size < 1:
            raise ValueError("page_size must be positive")
        self.pool: AsyncConnectionPool[AsyncConnection[dict]] = AsyncConnectionPool(
            dsn, min_size=0, max_size=4, open=False, kwargs={"row_factory": dict_row}
        )
        self.size = page_size

    async def close(self):
        await self.pool.close()

    async def test(self, spec):
        await self.pool.open()
        async with self.pool.connection() as c:
            await c.execute(
                "SELECT revision,external_id,title,body,grants,deleted,changed_at FROM kb_feed LIMIT 0"
            )

    async def page(self, spec, since, token, external_id):
        await self.pool.open()
        async with self.pool.connection() as c:
            if token is None:
                last = ""
                result = await c.execute("SELECT coalesce(max(revision),0) AS n FROM kb_feed")
                row = await result.fetchone()
                if row is None:
                    raise RuntimeError("snapshot_unavailable")
                upper = row["n"]
            else:
                upper, last = json.loads(token)
            # Freeze one upper bound for every page, including full reconciliation.
            cur = await c.execute(
                """
               SELECT DISTINCT ON (external_id) external_id, revision AS version,title,grants AS acl,
                      changed_at,deleted,encode(sha256(convert_to(body,'UTF8')),'hex') AS digest
               FROM kb_feed
               WHERE revision>%s AND revision<=%s AND external_id>%s AND starts_with(external_id,%s)
                 AND (%s::text IS NULL OR external_id=%s)
               ORDER BY external_id,revision DESC LIMIT %s
               """,
                (int(since or 0), upper, last, spec.scope, external_id, external_id, self.size + 1),
            )
            rows = await cur.fetchall()
        changes = [Change(**r) for r in rows[: self.size]]
        more = json.dumps([upper, changes[-1].external_id]) if len(rows) > self.size else None
        return Page(changes, more, str(upper), authoritative=since is None and external_id is None)

    async def read(self, spec, change):
        await self.pool.open()
        async with self.pool.connection() as c:
            cursor = await c.execute(
                "SELECT body FROM kb_feed WHERE revision=%s AND external_id=%s",
                (change.version, change.external_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise RuntimeError("revision_unavailable")
            return row["body"].encode()
