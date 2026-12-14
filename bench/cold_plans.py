"""Exercise real query plans after bulk load with incomplete planner statistics."""

import hashlib
import json
import os
import re
from pathlib import Path

import psycopg
from psycopg import sql

from urag import runtime
from urag.search import CANDIDATES, EXACT_CHUNKS, PARENT_LOOKUP, VISIBLE, VISIBLE_EDITIONS, keyword_sql


def nodes(p):
    yield p
    for child in p.get("Plans", []):
        yield from nodes(child)


def main(n=1024):
    with psycopg.connect(os.environ["DATABASE_URL"]) as c:
        schema = sql.Identifier("cold_" + runtime.uid())
        c.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        c.execute(sql.SQL("SET LOCAL search_path={},public").format(schema))
        c.execute(Path(runtime.__file__).with_name("schema.sql").read_text())
        c.execute("""CREATE TABLE fresh PARTITION OF er_chunk FOR VALUES IN ('kb');
            INSERT INTO er_kb(id,tenant,name,acl,config,model,dims)
            VALUES ('kb','bench','bench','{*}','{}','demo',768);
            ANALYZE er_kb; ANALYZE er_doc; ANALYZE er_edition; ANALYZE fresh""")
        c.execute(
            """INSERT INTO er_doc(id,kb,external_id,version,fingerprint,acl,active,task)
            SELECT md5(i::text),'kb',i::text,1,'f','{*}',md5(i::text),'t' FROM generate_series(1,%s::int) i""",
            (n,),
        )
        c.execute("""INSERT INTO er_edition(id,doc,version,title,metadata,format,digest,blob,model,dims,build,discovered_at,chunk_count,lexical_length)
            SELECT id,id,1,'title','{}','txt','x','b','demo',768,'t',now(),1,2 FROM er_doc;
            INSERT INTO er_parent SELECT id,0,'x','{}' FROM er_doc;
            INSERT INTO er_chunk(kb,edition,parent,pos,body,terms,input_hash,embedding)
            SELECT 'kb',id,0,0,'body',to_tsvector('simple','data xq'||external_id),id,
               ARRAY[external_id::real,1::real]||array_fill(0::real,ARRAY[766]) FROM er_doc""")
        c.execute("SELECT er_summarize('kb',id) FROM er_edition")
        dist = "(x.embedding::vector(768) <=> %(vector)s::vector(768))"
        sort = " AND x.kb=%(kb)s AND vector_dims(x.embedding)=768 ORDER BY " + dist + "+0,x.id LIMIT 40"
        params = dict(
            tenant="bench",
            kb="kb",
            grants=["*"],
            filters="{}",
            model="demo",
            dims=768,
            vector=runtime.dump([1] + [0] * 767),
            ids=list(range(1, 16)),
            editions=[
                hashlib.md5(str(i).encode(), usedforsecurity=False).hexdigest() for i in range(1, 16)
            ],
            seqs=[0] * 15,
            codes="",
            bonus=None,
            terms=["data"],
            tsq="data",
            width=40,
        )
        queries = dict(
            old_exact="SELECT x.id,d.id FROM er_chunk x " + VISIBLE + sort,
            exact=VISIBLE_EDITIONS + "SELECT x.id,v.doc FROM er_chunk x " + EXACT_CHUNKS + sort,
            old_auth="SELECT x.id,x.body,e.title FROM er_chunk x "
            + VISIBLE
            + " AND x.kb=%(kb)s AND x.id=ANY(%(ids)s)",
            auth="SELECT x.id,x.body,v.title FROM er_chunk x "
            + CANDIDATES
            + " AND x.kb=%(kb)s AND x.id=ANY(%(ids)s)",
            parent_auth="""SELECT x.*,v.* FROM er_parent x
                   JOIN unnest(%(editions)s::text[],%(seqs)s::int[]) req(ed,num)
                   ON req.ed=x.edition AND req.num=x.seq """
            + PARENT_LOOKUP,
            common=keyword_sql(params),
        )
        # EXPLAIN on raw SQL always creates a fresh plan. Explicit PREPARE also
        # exercises plans which cannot see the actual KB or list of IDs.
        calls = {}
        for name, query in queries.items():
            keys = list(dict.fromkeys(re.findall(r"%\((\w+)\)s", query)))
            for i, k in enumerate(keys, 1):
                query = query.replace("%(" + k + ")s", "$" + str(i))
            c.execute("PREPARE " + name + " AS " + query)
            calls[name] = sql.SQL(
                "EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) EXECUTE {}({})"
            ).format(sql.Identifier(name), sql.SQL(",").join(sql.Literal(params[k]) for k in keys))
        result = {}
        c.execute("SET LOCAL statement_timeout='3s'")
        for stats in ("empty", "edition", "leaf", "doc", "parent"):
            if stats != "empty":
                c.execute(
                    "ANALYZE "
                    + dict(edition="er_edition", leaf="fresh", doc="er_doc", parent="er_chunk")[stats]
                )
            for mode in ("custom", "generic"):
                c.execute("SET LOCAL plan_cache_mode=force_" + mode + "_plan")
                for name, q in calls.items():
                    key = f"{stats}/{mode}/{name}"
                    try:
                        with c.transaction():
                            row = c.execute(q).fetchone()
                            assert row
                            report = row[0][0]
                        tree = report["Plan"]
                        assert tree["Actual Rows"] == (15 if "auth" in name else 40)
                        result[key] = dict(
                            ms=report["Execution Time"],
                            hits=tree["Shared Hit Blocks"],
                            max_loops=max(x["Actual Loops"] for x in nodes(tree)),
                        )
                    except psycopg.errors.QueryCanceled:
                        result[key] = {"timeout": True}
        print(json.dumps(result))
        c.rollback()
        for key, sample in result.items():
            if "/old_" not in key:
                assert "timeout" not in sample, key
                if key.endswith("/common"):
                    # A nested join used to compare every hit with every
                    # visible edition, fetching millions of TOAST pages.
                    assert sample["hits"] < 128 * n, (key, sample)
                if key.endswith("auth"):
                    assert sample["max_loops"] <= len(params["ids"]), (key, sample)


if __name__ == "__main__":
    main()
