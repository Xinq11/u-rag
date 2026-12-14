"""Disposable, seeded, clustered vectors. Compares exact and ANN after the same ACL join."""

import argparse
import json
import math
import os
import random
import statistics
import time
from pathlib import Path

import psycopg
from psycopg import sql

from urag import runtime
from urag.ann import build, names
from urag.search import CANDIDATES, EXACT_CHUNKS, VISIBLE_EDITIONS


def measure(c, n, count):
    kb = runtime.uid()
    c.execute(
        """INSERT INTO er_kb(id,tenant,name,acl,config,model,dims)
              VALUES (%s,'bench','bench','{*}','{}','demo',768)""",
        (kb,),
    )
    part, idx = names(kb)
    c.execute(
        sql.SQL("CREATE TABLE {} PARTITION OF er_chunk FOR VALUES IN ({})").format(
            sql.Identifier(part), sql.Literal(kb)
        )
    )
    c.execute(
        """INSERT INTO er_doc(id,kb,external_id,version,fingerprint,acl,active,task)
         SELECT i::text,%s,i::text,1,'f',CASE WHEN i%%2=0 THEN '{*}'::text[] ELSE '{u:x}' END,
         i::text,'t' FROM generate_series(1,%s::int) i""",
        (kb, n // 100),
    )
    c.execute("""INSERT INTO er_edition(id,doc,version,title,metadata,format,digest,blob,model,dims,build,discovered_at,chunk_count)
        SELECT id,id,1,'test','{}','txt','x','b','demo',768,'t',now(),100 FROM er_doc;
        INSERT INTO er_parent SELECT id,0,'x','{}' FROM er_doc""")
    c.execute("SELECT setseed(0.437)")
    # Every chunk has independent noise and one of 256 topic centres.
    c.execute("""CREATE TEMP TABLE centres AS SELECT i,array_agg((random()-0.5)::real ORDER BY k) v
             FROM generate_series(0,255) i CROSS JOIN generate_series(1,768) k GROUP BY i""")
    for start in range(0, n, 10000):
        c.execute(
            """INSERT INTO er_chunk(kb,edition,parent,pos,body,terms,input_hash,embedding)
          SELECT %s,(1+(j-1)/100)::text,0,j,'body','term'::tsvector,j::text,
             ARRAY(SELECT x+(random()-0.5)*0.6+j*0 FROM unnest(v) x)::vector
          FROM generate_series(%s::int,%s::int) j JOIN centres ON i=j%%256""",
            (kb, start + 1, min(n, start + 10000)),
        )
    c.execute("ANALYZE er_chunk; ANALYZE er_doc; ANALYZE er_edition; ANALYZE er_kb")
    t = time.monotonic()
    print("building", n, idx, time.time(), flush=True)
    build(c, kb)
    elapsed = time.monotonic() - t
    print("built", n, time.time(), flush=True)
    c.execute(
        "SET hnsw.iterative_scan='strict_order'; SET hnsw.ef_search=256; SET plan_cache_mode=force_custom_plan"
    )
    centres = c.execute("SELECT v FROM centres ORDER BY i").fetchall()
    rng = random.Random(42)
    times: list[list[float]] = [[], []]
    hits = []
    distance = "x.embedding::vector(768) <=> %(vector)s::vector(768)"
    for i in range(count):
        vector = [x + rng.uniform(-0.3, 0.3) for x in centres[rng.randrange(256)][0]]
        p = dict(
            tenant="bench",
            kb=kb,
            grants=["*"],
            filters="{}",
            model="demo",
            dims=768,
            vector=runtime.dump(vector),
        )
        answers = []
        for j, (prefix, join) in enumerate([(VISIBLE_EDITIONS, EXACT_CHUNKS), ("", CANDIDATES)]):
            q = (
                prefix
                + "SELECT x.id FROM er_chunk x "
                + join
                + " AND x.kb=%(kb)s AND vector_dims(x.embedding)=768 ORDER BY ("
                + distance
                + ")"
                + (" LIMIT 10" if j else "+0,x.id LIMIT 10")
            )
            if not i:
                plan = c.execute("EXPLAIN " + q, p).fetchall()
                assert (idx in str(plan)) == bool(j), plan
            started = time.monotonic()
            answers.append(set(c.execute(q, p).fetchall()))
            times[j].append((time.monotonic() - started) * 1000)
        assert len(answers[0]) == 10
        hits.append(len(answers[0] & answers[1]) / 10)
    print(
        json.dumps(
            dict(
                chunks=n,
                queries=count,
                recall10=statistics.mean(hits),
                build_s=round(elapsed, 2),
                bytes=c.execute("SELECT pg_relation_size(%s::regclass)", (idx,)).fetchone()[0],
                p95_ms=[round(sorted(t)[math.ceil(count * 0.95) - 1], 2) for t in times],
                exact_ann_ms=[[round(x, 2) for x in t] for t in times],
            )
        ),
        flush=True,
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--sizes", type=int, nargs="+", default=[100000])
    p.add_argument("--queries", type=int, default=20)
    args = p.parse_args()
    for n in args.sizes:
        if n < 100 or n % 100 or args.queries < 1:
            p.error("use multiples of 100 and positive query counts")
        schema = sql.Identifier("ann_" + runtime.uid())
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None) as c:
            c.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            try:
                c.execute(sql.SQL("SET search_path={},public").format(schema))
                c.execute(Path(runtime.__file__).with_name("schema.sql").read_text())
                if n > 500000:
                    c.execute(
                        "SET max_parallel_maintenance_workers=3; SET maintenance_work_mem='4100MB'"
                    )
                else:
                    c.execute(
                        "SET max_parallel_maintenance_workers=0; SET maintenance_work_mem='2600MB'"
                    )
                measure(c, n, args.queries)
            finally:
                c.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


if __name__ == "__main__":
    main()
