"""Run only on a disposable database. Measures exact vector SQL, not model quality."""

import argparse
import asyncio
import json
import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from urag import runtime
from urag.search import EXACT_CHUNKS, VISIBLE_EDITIONS


async def run(sizes):
    schema = "scale_" + runtime.uid()
    async with await psycopg.AsyncConnection.connect(
        os.environ["DATABASE_URL"], row_factory=dict_row
    ) as c:
        try:
            await c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            await c.execute(sql.SQL("SET LOCAL search_path={},public").format(sql.Identifier(schema)))
            await c.execute(Path(runtime.__file__).with_name("schema.sql").read_text())
            await c.execute("CREATE TABLE probe PARTITION OF er_chunk FOR VALUES IN ('kb')")
            await c.execute("""INSERT INTO er_kb(id,tenant,name,acl,config,model,dims)
                              VALUES ('kb','bench','bench','{*}','{}','demo',768)""")
            # Reuse dense, incompressible tails so zero padding cannot shrink the heap.
            await c.execute("SELECT setseed(0.34)")
            await c.execute("""CREATE TEMP TABLE tails ON COMMIT DROP AS
                SELECT j, array_agg(random()::real-0.5::real ORDER BY k) AS vals
                FROM generate_series(0,1023) j CROSS JOIN generate_series(1,766) k GROUP BY j""")
            await c.execute("ANALYZE tails")
            prev = 0
            runs = []
            for count in sizes:
                if count <= prev or count % 100:
                    raise ValueError("sizes must be increasing multiples of 100")
                await c.execute(
                    """INSERT INTO er_doc(id,kb,external_id,version,fingerprint,acl,active,task)
                    SELECT i::text,'kb',i::text,1,'f',CASE WHEN i%%2=0 THEN '{*}'::text[] ELSE '{u:x}' END,
                    i::text,'t' FROM generate_series(%s::int,%s::int) i""",
                    (prev // 100 + 1, count // 100),
                )
                await c.execute(
                    """INSERT INTO er_edition(id,doc,version,title,metadata,format,digest,blob,model,dims,build,discovered_at,chunk_count)
                    SELECT id,id,1,'title','{}','txt','x','b','demo',768,'t',now(),100 FROM er_doc WHERE id::int>%s""",
                    (prev // 100,),
                )
                await c.execute(
                    """INSERT INTO er_parent SELECT id,0,'passage','{}' FROM er_doc
                        WHERE id::int>%s""",
                    (prev // 100,),
                )
                for start in range(prev, count, 10000):
                    await c.execute(
                        """INSERT INTO er_chunk(kb,edition,parent,pos,body,terms,input_hash,embedding)
                    SELECT 'kb',(1+(i-1)/100)::text,0,i,'body',to_tsvector('simple','编号 xq'||i::text),
                        md5(i::text),(ARRAY[i::real/1000000,1::real] || vals)::vector
                        FROM generate_series(%s::int,%s::int) i JOIN tails ON j=i%%1024""",
                        (start + 1, min(count, start + 10000)),
                    )
                prev = count
                for table in ("er_doc", "er_chunk", "er_edition", "er_kb"):
                    await c.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(table)))
                params = dict(
                    tenant="bench",
                    kb="kb",
                    grants=["*"],
                    filters="{}",
                    model="demo",
                    dims=768,
                    vector=runtime.dump([0.07, 1] + [0] * 766),
                )
                distance = "x.embedding::vector(768) <=> %(vector)s::vector(768)"
                times = []
                for _ in range(3):
                    plan = (
                        await runtime.one(
                            c,
                            "EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) "
                            + VISIBLE_EDITIONS
                            + "SELECT x.id,x.edition,x.parent,x.pos,1-("
                            + distance
                            + ") AS score,v.doc FROM er_chunk x "
                            + EXACT_CHUNKS
                            + " AND x.kb=%(kb)s AND vector_dims(x.embedding)=768 ORDER BY ("
                            + distance
                            + ")+0,x.id LIMIT 40",
                            params,
                        )
                    )["QUERY PLAN"][0]
                    assert plan["Plan"]["Actual Rows"] == 40
                    times.append(plan["Execution Time"])
                usage = await runtime.one(
                    c,
                    "SELECT sum(pg_total_relation_size(relid))::bigint AS bytes FROM pg_partition_tree('er_chunk') WHERE isleaf",
                )
                runs.append(
                    dict(chunks=count, documents=count // 100, sql_ms=times, chunk_bytes=usage["bytes"])
                )
            print(json.dumps({"synthetic": True, "dimensions": 768, "acl_fraction": 0.5, "runs": runs}))
        finally:
            await c.rollback()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--sizes", type=int, nargs="+", default=[100000])
    asyncio.run(run(p.parse_args().sizes))
