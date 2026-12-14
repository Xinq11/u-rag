"""Profile the real ACL join in a disposable transaction. Synthetic vectors only."""

import argparse
import asyncio
import json
import os
import time
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from urag import runtime
from urag.parser import tokens
from urag.search import CANDIDATES, EXACT_CHUNKS, VISIBLE_EDITIONS, keyword_sql


async def main(count, width, intersection):
    schema = "plan_" + runtime.uid()
    async with await psycopg.AsyncConnection.connect(
        os.environ["DATABASE_URL"], row_factory=dict_row
    ) as c:
        try:
            await c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            await c.execute(sql.SQL("SET LOCAL search_path={},public").format(sql.Identifier(schema)))
            await c.execute(Path(runtime.__file__).with_name("schema.sql").read_text())
            await c.execute("CREATE TABLE leaf PARTITION OF er_chunk FOR VALUES IN ('kb')")
            if not intersection:
                await c.execute(Path(runtime.__file__).with_name("hnsw.sql").read_text())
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
            if intersection:
                # Only the ten newest rows match every term. Five are private.
                await c.execute(
                    """UPDATE er_chunk SET terms=to_tsvector('simple',
                    '政策 标准 流程 服务 申请 部门 项目 管理 操作 文件 正文 ' ||
                    CASE WHEN id>%s THEN '甲方 项目组 南区'
                    ELSE (ARRAY['甲方','项目组','南区'])[1+mod(id,3)] END)
                    """,
                    (count - 10,),
                )
            await c.execute(
                "SELECT gin_clean_pending_list(inhrelid) FROM pg_inherits WHERE inhparent='er_sparse'::regclass"
            )
            await c.execute(
                "UPDATE er_edition e SET chunk_count=n,lexical_length=tokens FROM (SELECT edition,count(*) n,sum(er_length(terms)) tokens FROM er_chunk GROUP BY edition) a WHERE a.edition=e.id"
            )
            started = time.perf_counter()
            await c.execute("SELECT er_summarize('kb',id) FROM er_edition")
            build_time = time.perf_counter() - started
            posting = await runtime.one(
                c,
                "SELECT sum(pg_relation_size(inhrelid))::bigint AS gin_bytes FROM pg_inherits WHERE inhparent='er_sparse'::regclass",
            )
            posting["length_summary_seconds"] = round(build_time, 3)
            posting["child_order_bytes"] = (
                await runtime.one(
                    c,
                    """
                SELECT pg_relation_size(indexrelid) AS bytes FROM pg_index
                WHERE indrelid='leaf'::regclass AND pg_get_indexdef(indexrelid) LIKE '%%(edition, parent%%'
            """,
                )
            )["bytes"]
            for table in ("leaf", "er_kb", "er_chunk", "er_doc", "er_source", "er_edition"):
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
            plans: dict = {}
            for mode in (
                ["intersection", "full", "broad", "question", "partial", "entity"]
                if intersection
                else ["sparse", "common", "dense", "exact"]
            ):
                if intersection:
                    if mode == "partial":
                        # No extra all-word hits. Provide enough two-word matches
                        # for the intermediate stage to skip the union of singletons.
                        await c.execute("""UPDATE er_chunk SET terms=to_tsvector('simple',
                          '甲方 南区 政策 标准 流程 服务 申请 部门 项目 管理 操作 文件 正文')
                          WHERE id<=200""")
                    if mode == "entity":
                        # Many generic intersections, one visible entity, and
                        # one unauthorized row matching the entire question.
                        target = count - 11 if count % 2 == 0 else count - 12
                        await c.execute(
                            """UPDATE er_chunk SET terms=to_tsvector('simple',
                            CASE WHEN id=%s THEN '北岸 船坞 项目组'
                            WHEN id=%s THEN '北岸 船坞 项目组 甲方 南区'
                            ELSE '甲方 南区 项目组' END)
                            WHERE id<=%s OR id BETWEEN %s AND %s""",
                            (target, target + 1, min(2000, count // 2), target, target + 1),
                        )
                    terms = {
                        "entity": ["北岸", "船坞", "项目组", "甲方", "南区"],
                        "partial": ["甲方", "项目组", "南区"],
                        "intersection": ["甲方", "项目组", "南区"],
                        "full": ["政策", "管理", "甲方"],
                        "question": list(
                            dict.fromkeys(tokens("请问甲方在南区的项目组需要走哪些申请流程"))
                        ),
                        "broad": [
                            "标准",
                            "流程",
                            "服务",
                            "申请",
                            "部门",
                            "项目",
                            "管理",
                            "操作",
                            "文件",
                            "正文",
                            "政策",
                            "甲方",
                            "项目组",
                            "南区",
                        ],
                    }[mode]
                    params.update(tsq=" | ".join(terms), terms=terms, width=width, bonus=None, codes="")
                    statement = keyword_sql(params)
                    found = await runtime.rows(c, statement, params)
                    top = [r["id"] for r in found[:5]]
                    expected = [i for i in range(count - 9, count + 1) if i % 2]
                    if mode == "entity":
                        plans["entity_target"] = target
                        plans["entity_found"] = any(r["id"] == target for r in found)
                        assert top[0] == target, (top, target)
                        assert all(r["id"] % 2 for r in found)
                    elif mode != "full":
                        assert top == expected, (top, expected)
                    else:
                        assert all(row["score"] == 1 for row in found)
                    if mode == "partial":
                        # Half the 200 two-term rows are visible, plus five full matches.
                        multiple = sum(row["score"] ** 2 > 0.5 for row in found)
                        plans["partial_two_or_more"] = multiple
                        assert multiple == min(105, width), multiple
                    plans[mode + "_top5"] = top
                elif mode == "exact":
                    statement = (
                        VISIBLE_EDITIONS
                        + "SELECT x.id,v.doc FROM er_chunk x "
                        + EXACT_CHUNKS
                        + " AND x.kb=%(kb)s AND vector_dims(x.embedding)=768 ORDER BY ("
                        + distance
                        + ")+0,x.id LIMIT 40"
                    )
                elif mode == "dense":
                    statement = (
                        "SELECT x.id,v.doc FROM er_chunk x "
                        + CANDIDATES
                        + " AND x.kb=%(kb)s AND vector_dims(x.embedding)=768 ORDER BY "
                        + distance
                        + " LIMIT 40"
                    )
                else:
                    term = "编号" if mode == "common" else "xq99"
                    params.update(tsq=term, terms=[term], width=width, bonus=None, codes="")
                    statement = keyword_sql(params)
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
                    "jit_ms": plan.get("JIT", {}).get("Timing", {}).get("Total", 0),
                    "max_loops": max(n["Actual Loops"] for n in nodes(plan["Plan"])),
                    "temp_blocks": plan["Plan"]["Temp Written Blocks"],
                    "shared_hits": plan["Plan"]["Shared Hit Blocks"],
                    "shared_reads": plan["Plan"]["Shared Read Blocks"],
                    "operators": [
                        n["Node Type"] + " " + n.get("Index Name", n.get("Relation Name", ""))
                        for n in nodes(plan["Plan"])
                    ],
                }
            print(
                json.dumps(
                    {"storage": posting, "synthetic_vectors": count, "width": width, "plans": plans}
                )
            )
        finally:
            await c.rollback()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=5000)
    parser.add_argument("--width", type=int, default=80)
    parser.add_argument("--intersection", action="store_true")
    args = parser.parse_args()
    if args.count < 1 or args.width < 1:
        parser.error("count and width must be positive")
    if args.intersection and (args.count < 1000 or args.width < 5):
        parser.error("intersection needs at least 1000 rows and width 5")
    asyncio.run(main(args.count, args.width, args.intersection))
