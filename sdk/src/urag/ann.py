"""DBA utility for creating a KB-local graph outside SDK startup."""

import argparse
import hashlib
import os

import psycopg
from psycopg import sql


def names(kb):
    suffix = hashlib.sha256(kb.encode()).hexdigest()[:32]
    return "er_part_" + suffix, "er_dense_" + suffix


PARTITIONED = "SELECT 1 FROM pg_partitioned_table WHERE partrelid='er_chunk'::regclass"
# Inspect the catalog so migrations immediately show up in the admin API.
SHARED = """SELECT 1 FROM pg_partitioned_table WHERE partrelid='er_chunk'::regclass
            AND partdefid=to_regclass('er_chunk_shared')"""
LAYOUT = (
    """CASE WHEN NOT EXISTS ("""
    + PARTITIONED
    + """) THEN 'flat'
    WHEN EXISTS (SELECT FROM pg_inherits WHERE inhparent='er_chunk'::regclass
      AND inhrelid=to_regclass('er_part_' || left(encode(sha256(convert_to(er_kb.id,'UTF8')),'hex'),32)))
    THEN 'dedicated' ELSE 'shared' END AS partition"""
)
KB_VIEW = "SELECT *, " + LAYOUT + " FROM er_kb"
ATTACHED = """SELECT 1 FROM pg_inherits WHERE inhparent='er_chunk'::regclass
            AND inhrelid=to_regclass(%s)"""
LOCAL_INDEX = """SELECT 1 FROM pg_index i JOIN pg_class r ON r.oid=i.indexrelid
            JOIN pg_am am ON r.relam=am.oid
            WHERE i.indrelid IN ('er_chunk'::regclass,to_regclass('er_chunk_shared'))
            AND i.indexrelid=to_regclass(%s) AND am.amname='hnsw'"""


def provision(kb, *, migrate=False, attach_seconds=0):
    part = sql.Identifier(names(kb)[0])
    value = sql.Literal(kb)
    if not migrate:
        yield sql.SQL("SET LOCAL lock_timeout='2s'")
    yield sql.SQL(
        "CREATE TABLE {} (LIKE er_chunk INCLUDING DEFAULTS INCLUDING CONSTRAINTS INCLUDING INDEXES, CHECK (kb={}))"
    ).format(part, value)
    if migrate:
        # The migration lock excludes writers for this KB only.
        yield sql.SQL("""WITH moved AS (DELETE FROM er_chunk_shared WHERE kb={} RETURNING *)
                        INSERT INTO {} SELECT * FROM moved""").format(value, part)
        yield sql.SQL("SET LOCAL statement_timeout={}").format(sql.Literal(str(attach_seconds) + "s"))
    yield sql.SQL("ALTER TABLE er_chunk ATTACH PARTITION {} FOR VALUES IN ({})").format(part, value)


async def cleanup(c, kb):
    part, index = names(kb)
    await c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,2))", (kb,))
    if await (await c.execute(ATTACHED, (part,))).fetchone():
        await c.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(part)))
    if await (await c.execute(LOCAL_INDEX, (index,))).fetchone():
        await c.execute(sql.SQL("DROP INDEX {}").format(sql.Identifier(index)))


def build(c, kb, *, partition=False, lock_seconds=30, attach_seconds=0):
    if not c.autocommit:
        raise ValueError("concurrent index build requires autocommit")
    c.execute("SELECT pg_advisory_lock(hashtextextended(%s,2))", (kb,))
    try:
        return _build(c, kb, partition, lock_seconds, attach_seconds)
    finally:
        c.execute("SELECT pg_advisory_unlock(hashtextextended(%s,2))", (kb,))


def _build(c, kb, partition, lock_seconds, attach_seconds):
    part, index = names(kb)
    if not c.execute("SELECT 1 FROM er_kb WHERE id=%s", (kb,)).fetchone():
        raise ValueError("unknown knowledge base")
    flat = not c.execute(PARTITIONED).fetchone()
    dedicated = c.execute(ATTACHED, (part,)).fetchone()
    if partition and not dedicated:
        if flat:
            raise ValueError("use a partial index on the legacy table")
        # Reject a busy table before moving any data. This lock conflicts
        # with index maintenance but allows ordinary reads and writes.
        with c.transaction():
            c.execute(sql.SQL("SET LOCAL lock_timeout={}").format(sql.Literal(str(lock_seconds) + "s")))
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,3))", (kb,))
            c.execute("LOCK TABLE ONLY er_chunk, er_chunk_shared IN SHARE UPDATE EXCLUSIVE MODE")
            for statement in provision(kb, migrate=True, attach_seconds=attach_seconds):
                c.execute(statement)
            if c.execute(LOCAL_INDEX, (index,)).fetchone():
                c.execute(sql.SQL("DROP INDEX {}").format(sql.Identifier(index)))
        dedicated = True
    table = "er_chunk" if flat else part if dedicated else "er_chunk_shared"
    c.execute(
        sql.SQL("""CREATE INDEX CONCURRENTLY IF NOT EXISTS {} ON {} USING hnsw
        ((embedding::vector(768)) vector_cosine_ops)
        WHERE vector_dims(embedding)=768 AND kb={}""").format(
            sql.Identifier(index), sql.Identifier(table), sql.Literal(kb)
        )
    )
    if not c.execute(
        """SELECT 1 FROM pg_index i
                     JOIN pg_class r ON i.indexrelid=r.oid JOIN pg_am am ON am.oid=r.relam
                     WHERE r.relnamespace=(SELECT relnamespace FROM pg_class WHERE oid='er_chunk'::regclass)
                       AND r.relname=%s AND i.indrelid=to_regclass(%s)
                       AND i.indisvalid AND i.indisready AND am.amname='hnsw'""",
        (index, table),
    ).fetchone():
        raise RuntimeError("invalid index, inspect before rebuilding: " + index)
    return index


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kb")
    parser.add_argument(
        "--partition",
        action="store_true",
        help="Move shared rows to a dedicated partition during maintenance",
    )
    parser.add_argument(
        "--lock-seconds", type=int, default=30, help="Maximum time to wait for a partition lock"
    )
    parser.add_argument(
        "--attach-seconds", type=int, default=0, help="ATTACH timeout during maintenance, 0 disables it"
    )
    args = parser.parse_args()
    if args.lock_seconds < 1 or args.attach_seconds < 0:
        parser.error("invalid timeout")
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
        c.execute("SET statement_timeout=0")
        print(
            build(
                c,
                args.kb,
                partition=args.partition,
                lock_seconds=args.lock_seconds,
                attach_seconds=args.attach_seconds,
            )
        )


if __name__ == "__main__":
    main()
