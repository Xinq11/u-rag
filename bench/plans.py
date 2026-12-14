"""Profile the real ACL join in a disposable transaction. Synthetic vectors only."""

import argparse
import asyncio
import json
import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from evidentrag import runtime
from evidentrag.search import CANDIDATES


async def main(count):
    schema = "plan_" + runtime.uid()
    async with await psycopg.AsyncConnection.connect(
        os.environ["DATABASE_URL"], row_factory=dict_row
    ) as c:
        try:
            await c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            await c.execute(sql.SQL("SET LOCAL search_path={},public").format(sql.Identifier(schema)))
            await c.execute(Path(runtime.__file__).with_name("schema.sql").read_text())
            await c.execute("""INSERT INTO er_kb(id,tenant,name,acl,config,model,dims)
                      VALUES ('kb','bench','bench','{*}','{}','demo',768)""")
            await c.execute("""INSERT INTO er_doc(id,kb,external_id,version,fingerprint,acl,active,task)
                SELECT i::text,'kb',i::text,1,'f',CASE WHEN i%2=0 THEN '{*}'::text[] ELSE '{u:x}' END,
                   i::text,'t' FROM generate_series(1,100) i;
                INSERT INTO er_edition(id,doc,version,title,metadata,format,digest,blob,model,dims,build,discovered_at)
                SELECT id,id,1,'title','{}','txt','x','b','demo',768,'t',now() FROM er_doc;
                INSERT INTO er_parent SELECT id,0,'passage','{}' FROM er_doc;""")
            await c.execute(
                """INSERT INTO er_chunk(kb,edition,parent,pos,body,terms,input_hash,embedding)
                SELECT 'kb',(1+mod(i,100))::text,0,i,'body',
                  to_tsvector('simple','编号 xq'||i::text),'x',
                  (ARRAY[i::real/%s,1::real] || array_fill(0::real,ARRAY[766]))::vector
                FROM generate_series(1,%s) i""",
                (count, count),
            )
            await c.execute("SELECT gin_clean_pending_list('er_sparse')")
            for table in ("er_kb", "er_chunk", "er_doc", "er_source", "er_edition"):
                await c.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(table)))
            await c.execute("SET LOCAL hnsw.iterative_scan='strict_order'")
            params = {
                "tenant": "bench",
                "model": "demo",
                "dims": 768,
                "kb": "kb",
                "grants": ["*"],
                "filters": "{}",
                "vector": runtime.dump([0.8, 1] + [0] * 766),
                "q": "xq99",
            }
            distance = "x.embedding::vector(768) <=> %(vector)s::vector(768)"
            plans = {}
            for mode, extra in [
                (
                    "sparse",
                    " AND x.terms @@ to_tsquery('simple',%(q)s) ORDER BY ts_rank(x.terms,to_tsquery('simple',%(q)s)) DESC",
                ),
                ("dense", " AND vector_dims(x.embedding)=768 ORDER BY " + distance),
            ]:
                statement = (
                    "SELECT x.id,v.doc FROM er_chunk x "
                    + CANDIDATES
                    + " AND x.kb=%(kb)s "
                    + extra
                    + " LIMIT 40"
                )
                plan = (
                    await runtime.one(c, "EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) " + statement, params)
                )["QUERY PLAN"][0]

                def nodes(p):
                    yield p
                    for child in p.get("Plans", []):
                        yield from nodes(child)

                plans[mode] = {
                    "rows": plan["Plan"]["Actual Rows"],
                    "execution_ms": plan["Execution Time"],
                    "planning_ms": plan["Planning Time"],
                    "shared_hits": plan["Plan"]["Shared Hit Blocks"],
                    "operators": [
                        n["Node Type"] + " " + n.get("Index Name", n.get("Relation Name", ""))
                        for n in nodes(plan["Plan"])
                    ],
                }
            print(json.dumps({"synthetic_vectors": count, "plans": plans}))
        finally:
            await c.rollback()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=5000)
    asyncio.run(main(parser.parse_args().count))
