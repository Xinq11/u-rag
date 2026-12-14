"""All content-bearing reads use the same tenant, ACL, metadata and publication predicate."""

import asyncio
import time
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass

from .parser import CODE, TERM, identifiers, normalize, tokens
from .runtime import dump, one, rows, time_budget, work_as
from .types import BGE, BGE_INT8, GTE, Error, Retrieval

# For selective lexical matches, resolve the physical edition first. A stale
# estimate after bulk loading can otherwise rescan all documents for every hit.
BY_EDITION = " JOIN LATERAL (SELECT * FROM er_doc WHERE id=e.doc OFFSET 0) d "
VISIBILITY = """
 ON d.id=e.doc AND d.active=e.id AND e.retired_at IS NULL
 JOIN er_kb k ON k.id=d.kb
 LEFT JOIN er_source s ON s.id=d.source AND s.kb=k.id
 WHERE k.tenant=%(tenant)s AND k.id=%(kb)s AND k.enabled
   AND k.model=%(model)s AND k.dims=%(dims)s AND k.acl && %(grants)s::text[]
   AND d.acl && %(grants)s::text[] AND NOT d.deleted
   AND (d.source='' OR (s.enabled AND NOT s.blocked))
   AND e.metadata @> %(filters)s::jsonb AND e.model=k.model AND e.dims=k.dims
"""
AUTH = " JOIN er_doc d " + VISIBILITY
VISIBLE = " JOIN er_edition e ON coalesce(e.physical,e.id)=x.edition " + AUTH
# Keep the ACL join correlated with each candidate. Flattening this subquery leads
# the planner to read every child of every visible edition before sorting by distance.
AUTHORIZED_CHUNK = (
    " JOIN LATERAL (SELECT d.id AS doc,e.title_terms,e.title FROM er_edition e "
    + BY_EDITION
    + VISIBILITY
    + " AND coalesce(e.physical,e.id)=x.edition OFFSET 0) v ON true "
)
PARENT_LOOKUP = (
    " JOIN LATERAL (SELECT e.id AS revision,d.id AS doc,d.external_id,d.source,"
    " e.title,e.version,e.link,e.metadata FROM er_edition e "
    + BY_EDITION
    + VISIBILITY
    + " AND coalesce(e.physical,e.id)=x.edition OFFSET 0) v ON true "
)
CANDIDATES = AUTHORIZED_CHUNK + " WHERE true "


@dataclass
class Hit:
    row: dict
    rrf: float = 0
    score: float = 0


def plan_indexes(node):
    return ([node["Index Name"]] if "Index Name" in node else []) + [
        name for child in node.get("Plans", []) for name in plan_indexes(child)
    ]


def code_predicate(params, edition="v"):
    if not params["codes"]:
        return ""
    return f" AND (x.terms || coalesce({edition}.title_terms,''::tsvector)) @@ to_tsquery('simple',%(codes)s) "


# Keep full-scope joins outside the chunk loop, including immediately after
# an import when row estimates on a new partition can still be wrong.
VISIBLE_EDITIONS = (
    """WITH visible AS MATERIALIZED (
       SELECT d.id AS doc,coalesce(e.physical,e.id) AS edition,e.title_terms,
              e.chunk_count,e.lexical_length
       FROM er_edition e """
    + AUTH
    + ") "
)


EXACT_CHUNKS = " JOIN visible v ON v.edition=x.edition WHERE true "


def keyword_sql(p):
    # A repeatable sample of authorized children supplies DF estimates. Use
    # selective words first, including potentially rare words absent from it.
    # Give unseen words and the sampled intersection independent top-k lists.
    # Neither may consume the other's slots before the shared BM25 ranking.
    def probe(stage):
        query = "(SELECT " + stage + " FROM probes)"
        return f"""
        SELECT x.id,x.edition,x.terms AS vec
        FROM er_chunk x
        WHERE x.kb=%(kb)s AND x.terms @@ {query}
          AND (x.edition IN (SELECT edition FROM visible
               WHERE (title_terms @@ to_tsquery('simple',%(tsq)s)) IS NOT TRUE)) IS TRUE
        UNION ALL
        SELECT x.id,x.edition,x.terms||v.title_terms
        FROM visible v JOIN er_chunk x ON x.kb=%(kb)s AND x.edition=v.edition
        WHERE v.title_terms @@ to_tsquery('simple',%(tsq)s)
          AND (x.terms||v.title_terms) @@ {query}"""

    def candidates(stage):
        gate = {
            "core": "",
            "rare": "",
            "pairs": " AND (SELECT count(*) FROM preferred)<%(width)s",
            "loose": " AND (SELECT count(*) FROM combined)<%(width)s",
        }[stage]
        gate += f" AND (SELECT {stage} FROM probes) IS NOT NULL"
        exact = "vec @@ to_tsquery('simple',%(bonus)s)" if p.get("bonus") else "false"
        if p["codes"]:
            gate += " AND " + exact
        return f"""SELECT id,edition,vec,{exact} AS exact
            FROM ({probe(stage)}) hits WHERE true {gate}
            ORDER BY exact DESC,ts_rank(vec,(SELECT informative FROM probes)) DESC,id
            LIMIT greatest(128,4*%(width)s)"""

    return (
        VISIBLE_EDITIONS
        + """, sampled_docs AS (
        SELECT d.*, (256/count(*) OVER ())::int AS budget FROM (
          SELECT edition,title_terms,chunk_count,hashtextextended(edition,hashtextextended(%(tsq)s,0)) AS seed
          FROM visible ORDER BY seed,edition LIMIT 256
        ) d
    ), draws AS (
        SELECT c.id,c.terms||coalesce(v.title_terms,''::tsvector) AS vec
        FROM sampled_docs v
        CROSS JOIN LATERAL (SELECT parent,pos FROM er_chunk WHERE kb=%(kb)s
          AND edition=v.edition ORDER BY parent DESC,pos DESC LIMIT 1) tail
        -- Seek into evenly spaced ranges with a query-dependent offset. Short
        -- documents fit in one ordered scan. Never walk OFFSET rows to sample.
        CROSS JOIN LATERAL generate_series(0,CASE WHEN v.chunk_count>v.budget
          THEN v.budget-1 ELSE 0 END) i
        CROSS JOIN LATERAL (SELECT CASE WHEN v.chunk_count>v.budget
          THEN (i+(v.seed & 65535)/65536.0)/v.budget ELSE 0 END AS fraction) f
        CROSS JOIN LATERAL (SELECT f.fraction*(tail.parent+1) AS anchor) a
        CROSS JOIN LATERAL (SELECT pos FROM er_chunk WHERE kb=%(kb)s AND edition=v.edition
          AND parent=floor(anchor)::int ORDER BY pos DESC LIMIT 1) last_child
        CROSS JOIN LATERAL (SELECT id,terms FROM er_chunk WHERE kb=%(kb)s AND edition=v.edition
          AND (parent,pos)>=(floor(anchor)::int,floor((anchor-floor(anchor))*last_child.pos)::int)
          ORDER BY parent,pos LIMIT CASE WHEN v.chunk_count>v.budget THEN 1 ELSE v.budget END) c
        LIMIT 256
    ), sample AS MATERIALIZED (
        SELECT DISTINCT ON (id) vec FROM draws
    ), corpus AS (
        SELECT count(*)::float8 AS n, greatest(1,avg(er_length(vec))::float8) AS avg_len FROM sample
    ), weights AS MATERIALIZED (
        SELECT word,coalesce(df,0) AS df,n,avg_len,ln((n+1)/(coalesce(df,0)+0.5)) AS idf
        FROM unnest(%(terms)s::text[]) q(word) CROSS JOIN corpus
        LEFT JOIN (SELECT term,count(*) AS df FROM sample,
          LATERAL unnest(tsvector_to_array(vec)) t(term) WHERE term=ANY(%(terms)s) GROUP BY term) f
          ON term=word
    ), core_words AS MATERIALIZED (
        SELECT word FROM weights WHERE df>0 AND df<0.8*n ORDER BY df,word LIMIT 6
    ), probes AS MATERIALIZED (
        SELECT core,rare,loose,
               coalesce(focus,loose) AS informative,
               (SELECT to_tsquery('simple',string_agg('('||a.word||' & '||b.word||')',' | '))
                FROM core_words a JOIN core_words b ON a.word<b.word
                HAVING count(*)>1) AS pairs
        FROM (
          SELECT (SELECT to_tsquery('simple',string_agg(word,' & ')) FROM core_words) AS core,
             to_tsquery('simple',string_agg(word,' | ') FILTER (WHERE df=0)) AS rare,
             to_tsquery('simple',string_agg(word,' | ') FILTER (WHERE df<0.8*n)) AS focus,
             to_tsquery('simple',%(tsq)s) AS loose FROM weights
        ) q
    ), preferred AS MATERIALIZED ("""
        + candidates("core")
        + """
    ), combined AS MATERIALIZED (
        SELECT * FROM preferred UNION ("""
        + candidates("rare")
        + ") UNION ("
        + candidates("pairs")
        + """)
    ), pool AS (
        SELECT * FROM combined UNION ("""
        + candidates("loose")
        + """)
    ), ranked AS (
        SELECT m.id,m.exact,count(*) AS matches,
               sum(idf*2.2*tf/(tf+1.2*(0.25+0.75*m.len/avg_len))) AS rank
        FROM (SELECT id,vec,exact,er_length(vec)+CASE
            WHEN v.title_terms @@ to_tsquery('simple',%(tsq)s) THEN 0 ELSE er_length(v.title_terms) END AS len
            FROM pool x """
        + AUTHORIZED_CHUNK
        + """ OFFSET 0) m
        CROSS JOIN LATERAL unnest(m.vec) t
        JOIN weights w ON w.word=t.lexeme
        CROSS JOIN LATERAL (SELECT coalesce(cardinality(t.positions),1) AS tf) a
        GROUP BY m.id,m.exact
    ), best AS MATERIALIZED (
        SELECT * FROM ranked ORDER BY (matches=cardinality(%(terms)s::text[])) DESC,
          exact DESC,rank DESC,id LIMIT %(width)s
    )
    SELECT x.id,x.edition,x.parent,x.pos,owner.doc,b.exact,
           sqrt(b.matches::float8/cardinality(%(terms)s::text[])) AS score,b.rank
    FROM best b JOIN er_chunk x ON x.kb=%(kb)s AND x.id=b.id
    JOIN er_edition owner ON owner.id=x.edition
    ORDER BY (matches=cardinality(%(terms)s::text[])) DESC,exact DESC,rank DESC,b.id"""
    )


def fuse(streams, config):
    hits: dict[int, Hit] = {}
    for stream in streams:
        for rank, row in enumerate(stream, 1):
            hit = hits.setdefault(row["id"], Hit(row))
            hit.rrf += 1 / (60 + rank)
            hit.score = max(hit.score, min(1.0, max(0.0, float(row["score"]))))
    ranked = sorted(hits.values(), key=lambda h: (-h.rrf, -h.score, h.row["id"]))
    selected: list[Hit] = []
    parents: set[tuple[str, int]] = set()
    counts: Counter[str] = Counter()
    for unique in (True, False):
        for hit in ranked:
            r = hit.row
            key = (r["edition"], r["parent"])
            if (unique and key in parents) or counts[r["doc"]] >= config.per_doc or hit in selected:
                continue
            parents.add(key)
            counts[r["doc"]] += 1
            selected.append(hit)
            if len(selected) >= config.rerank:
                return selected
    return selected


def shortlist(hits, sparse, dense, model, score_floor):
    """Experimental pruning only for the built-in models and confident agreement."""
    if (
        len(hits) <= 2
        or model.embedding != GTE
        or model.reranker not in (BGE, BGE_INT8)
        or score_floor < 0.1
        or not sparse
        or not dense
        or sparse[0]["id"] != dense[0]["id"]
        or hits[0].row["id"] != sparse[0]["id"]
        or hits[0].score < 0.5
    ):
        return hits
    # Keep the two leaders and any other strong lexical or semantic matches.
    return hits[:2] + [h for h in hits[2:] if h.score >= 0.35]


def consistent_row(question, header, body):
    """Reject cross-row combinations only for unambiguous categorical lookups.

    Comparisons naming several values in a column and irregular tables are
    left alone. Numeric cells are not categorical identifiers.
    """

    def cells(line):
        return [normalize(x) for x in line.strip().strip("|").split("|")]

    rows = [cells(line) for line in body.removeprefix(header + "\n").splitlines() if line.strip()]
    width = len(cells(header))
    if len(rows) < 2 or width < 2 or any(len(r) != width for r in rows):
        return True
    question = normalize(question)
    words = set(TERM.findall(question))
    constraints = {}
    for i, column in enumerate(zip(*rows, strict=True)):
        values = set(column)
        if len(values) < 2 or not all(len(v) > 1 and v.isalpha() for v in values):
            continue
        named = {v for v in values if (v in words if v.isascii() else v in question)}
        if len(named) > 1:
            return True
        if named:
            constraints[i] = named.pop()
    if len(set(constraints.values())) < 2:
        return True
    return any(all(row[i] == v for i, v in constraints.items()) for row in rows)


def supports_terms(text, header, required):
    if not required:
        return True
    terms = [normalize(term) for term in required]
    if not header:
        normalized = normalize(text)
        return all(t in normalized for t in terms)
    # A column label may be in the header. The remaining conditions must
    # hold together in one row of the actual returned excerpt.
    lines = text.removeprefix(header + "\n").splitlines()
    return any(
        all(t in row for t in terms)
        for row in (normalize(header + "\n" + line) for line in lines if line.strip())
    )


def excerpts(hits, records, config, query, kb, score_kind):
    parents = {(r["edition"], r["seq"]): r for r in records}
    seen: set[tuple[str, int]] = set()
    result = []
    for h in hits:
        x = h.row
        k = (x["edition"], x["parent"])
        if k in seen or k not in parents:
            continue
        row = parents[k]
        # Trim previously returned neighbors, keeping a distinct hit on the
        # other side of the shared context. Never cross section boundaries.
        around = [
            i
            for i in range(k[1] - config.neighbors, k[1] + config.neighbors + 1)
            if (k[0], i) in parents
            and (k[0], i) not in seen
            and parents[k[0], i]["location"]["section"] == row["location"]["section"]
        ]
        seen.update((k[0], i) for i in around)
        passage = [parents[k[0], i] for i in around]
        header = row["location"].get("table_header")
        before = ""
        shift = 0
        body = ""
        for parent in passage:
            piece = parent["body"]
            if header and body:
                body += "\n"
                piece = piece.removeprefix(header + "\n")
            if parent["seq"] == k[1]:
                before = body
                shift = len(parent["body"]) - len(piece)
            body += piece
        if header and query.check_table_rows and not consistent_row(query.query, header, body):
            continue
        if not supports_terms(body, header, query.required_terms):
            continue
        pos = len(before) + max(0, x["pos"] - shift)
        match = row["body"].casefold().find(query.query.casefold())
        if match >= 0:
            pos = len(before) + max(0, match - shift)
        location = dict(row["location"])
        for offset, line in location.pop("rows", []):
            if offset <= x["pos"]:
                location["row"] = line
        result.append(
            dict(
                kb=kb,
                document_id=row["doc"],
                external_id=row["external_id"],
                version=row["version"],
                title=row["title"],
                text=body,
                source=row["source"] or row["external_id"],
                link=row["link"],
                location=location,
                chunk_id=x["id"],
                score=round(h.score, 7),
                scoring=score_kind,
                metadata=row["metadata"],
                _pos=pos,
                _edition=row["revision"],
                _cap=query.max_chars or config.max_chars,
            )
        )
    return result[: query.top_k or config.top_k]


def budget(groups, query):
    # Guarantee that truncation includes the hit, even in the middle of a long document.
    left = query.max_chars or max(g[2].max_chars for g in groups)
    limit = query.top_k or max(g[2].top_k for g in groups)
    remaining: dict[str, int] = {}
    results: list[dict] = []
    shingles: list[set[str]] = []
    # Merge KB heads without re-sorting a fused stream by raw cosine or coverage.
    streams = [g[0] for g in groups if g[0]]
    while streams:
        best = max(streams, key=lambda s: s[0]["score"])
        item = best.pop(0)
        if not best:
            streams.remove(best)
        kb = item["kb"]
        size = min(left, remaining.setdefault(kb, item.pop("_cap")))
        if not size:
            continue
        body = item["text"]
        current = {body[i : i + 5] for i in range(max(1, len(body) - 4))}
        if any(len(current & old) >= 0.85 * min(len(current), len(old)) for old in shingles):
            continue
        pos = item.pop("_pos")
        start = max(0, min(len(body) - size, pos - size // 4))
        item["text"] = body[start : start + size]
        if not supports_terms(item["text"], item["location"].get("table_header"), query.required_terms):
            continue
        shingles.append(current)
        remaining[kb] -= len(item["text"])
        item["excerpt_offset"] = start
        results.append(item)
        left -= len(item["text"])
        if len(results) >= limit or left <= 0:
            break
    return results


def lexical_signals(evidence, query, scope):
    # Match the actual excerpt after truncation. Never consult hidden rows,
    # other candidates or unreturned parts of the parent.
    segmenters = {k["id"]: k.get("segmenter") or "bigram" for k in scope}
    queries = {}
    for item in evidence:
        method = segmenters[item["kb"]]
        if method not in queries:
            try:
                queries[method] = list(dict.fromkeys(tokens(query, method)))[:128]
            except Error as exc:
                # A vector-only client need not install the optional tokenizer.
                if exc.code != "segmenter_unavailable":
                    raise
                queries[method] = []
        words = queries[method]
        found = set(tokens(item["text"], method)) if words else set()
        if words:
            found.update(tokens(item["title"], method))
        missing = [word for word in words if word not in found]
        item["lexical_coverage"] = round((len(words) - len(missing)) / len(words), 6) if words else None
        item["missing_terms"] = missing


class ChangedVisibility(Exception):
    pass


class Search:
    def __init__(self, sdk):
        self.sdk = sdk
        self.db, self.stats = sdk.db, sdk.stats
        self.gate = asyncio.Semaphore(sdk.options.search_concurrency)

        self.plans: OrderedDict[tuple, tuple[float, bool]] = OrderedDict()

    @asynccontextmanager
    async def sql_stage(self, name):
        # Include pool wait, driver cancellation and plan inspection in the
        # request lifetime. Do not time model inference against the SQL limit.
        started = time.perf_counter()
        try:
            async with asyncio.timeout(self.sdk.options.search_sql_seconds):
                yield
        except TimeoutError:
            self.stats.counts[name + "_timeout"] += 1
            raise Error(name + "_timeout", 504) from None
        finally:
            elapsed = (time.perf_counter() - started) * 1000
            self.stats.timing(name, elapsed)
            if self.stats.observer:
                self.stats.event("stage", stage=name, ms=round(elapsed, 3))
            if elapsed >= 1000:
                self.stats.event("slow_search_sql", stage=name, ms=round(elapsed, 2))

    async def checked_read(self, stage, sql, params):
        async with self.sql_stage(stage):
            return await self.db.read(sql, params)

    async def scope(self, actor, q):
        async with self.sql_stage("authorize"):
            result = await self.db.read(
                """SELECT id,epoch,active_chunks,config->'retrieval' AS config,config->'split'->>'segmenter' AS segmenter,model,dims
                FROM er_kb WHERE tenant=%s AND id=ANY(%s) AND enabled AND acl && %s::text[] ORDER BY id""",
                (actor.tenant, q.kbs, actor.principals()),
            )
            if len(result) != len(set(q.kbs)):
                raise Error("forbidden", 403)
            return result

    async def keyword(self, p, q):
        words = await asyncio.to_thread(tokens, q.query, p.get("segmenter", "bigram"))
        terms = list(dict.fromkeys(words))[:128]
        if not terms:
            return []
        async with self.sql_stage("sparse"):
            return await self.db.read(
                keyword_sql(p), dict(p, terms=terms, tsq=" | ".join(terms), width=p["recall"])
            )

    async def has_graph(self, c, sql, params):
        key = (
            params["kb"],
            params["recall"],
            bool(params["codes"]),
            params["filters"],
        )
        now = time.monotonic()
        if (cached := self.plans.get(key)) and now < cached[0]:
            return cached[1]
        self.stats.counts["ann_plan_checks"] += 1
        plan = (await one(c, "EXPLAIN (FORMAT JSON) " + sql, params))["QUERY PLAN"][0]["Plan"]
        names = plan_indexes(plan)
        valid = bool(
            names
            and await one(
                c,
                """SELECT 1 FROM pg_index i
            JOIN pg_class r ON r.oid=i.indexrelid JOIN pg_am a ON r.relam=a.oid
            WHERE i.indisvalid AND i.indisready AND a.amname='hnsw'
            AND r.relnamespace=(SELECT relnamespace FROM pg_class WHERE oid='er_chunk'::regclass)
            AND r.relname=ANY(%s) LIMIT 1""",
                (names,),
            )
        )
        self.plans[key] = (now + 30, valid)
        self.plans.move_to_end(key)
        if len(self.plans) > 512:
            self.plans.popitem(last=False)
        return valid

    async def dense(self, p, model, q):
        async def encode():
            return (await self.sdk.inference.call(model, [q.query]))[0]

        vector = await self.sdk.cache.compute(
            "vector", [p["tenant"], model.embedding, model.dimension, q.query], encode
        )
        async with self.sql_stage("dense"):
            distance = "x.embedding <=> %(vector)s::vector"
            check = " AND vector_dims(x.embedding)=%(dims)s"
            if model.dimension == 768:
                distance = "x.embedding::vector(768) <=> %(vector)s::vector(768)"
                check = " AND vector_dims(x.embedding)=768"
            params = dict(p, vector=dump(vector), dims=model.dimension)
            columns = f"SELECT x.id,x.edition,x.parent,x.pos,1-({distance}) AS score,"
            filters = check + " AND x.kb=%(kb)s "
            exact = (
                VISIBLE_EDITIONS
                + columns
                + "v.doc FROM er_chunk x "
                + EXACT_CHUNKS
                + code_predicate(p)
                + filters
                + f"ORDER BY ({distance})+0,x.id LIMIT %(recall)s"
            )
            opts = self.sdk.options
            async with self.db.pool.connection() as c:
                threshold = self.sdk.options.exact_max_chunks
                approximate = (
                    model.dimension == 768
                    and threshold is not None
                    and (threshold == 0 or p["active_chunks"] > threshold)
                )
                if approximate:
                    # pgvector continues scanning when the authorized subset is selective.
                    await c.execute(
                        """SELECT set_config('plan_cache_mode','force_custom_plan',true),set_config('hnsw.iterative_scan','strict_order',true),
                            set_config('hnsw.ef_search',%s,true)""",
                        (str(max(opts.hnsw_ef_search, p["recall"])),),
                    )
                    sql = (
                        columns
                        + "v.doc FROM er_chunk x "
                        + CANDIDATES
                        + code_predicate(p)
                        + filters
                        + f"ORDER BY {distance} LIMIT %(recall)s"
                    )
                    if await self.has_graph(c, sql, params):
                        found = await rows(c, sql, params)
                        self.stats.counts["dense_ann"] += 1
                        if len(found) >= p["recall"]:
                            return sorted(found, key=lambda row: (-row["score"], row["id"]))
                        self.stats.counts["exact_fallback"] += 1
                    else:
                        self.stats.counts["ann_unavailable"] += 1
                        if self.stats.counts["ann_unavailable"] == 1:
                            self.stats.event("ann_plan_unavailable", fallback="exact")
                self.stats.counts["dense_exact"] += 1
                found = await rows(c, exact, params)
            return sorted(found, key=lambda row: (-row["score"], row["id"]))

    async def score(self, hits, texts, model, query, p):
        batch = [texts[h.row["id"]] for h in hits]
        candidate_ids = [h.row["id"] for h in hits]

        async def visible_ids():
            visible = await self.checked_read(
                "verify_dispatch",
                "SELECT x.id FROM er_chunk x " + CANDIDATES + " AND x.kb=%(kb)s AND x.id=ANY(%(ids)s)",
                dict(p, ids=candidate_ids),
            )
            return {r["id"] for r in visible}

        identity = [p["tenant"], p["kb"], model.reranker, query]

        async def predict(inputs):
            self.stats.counts["rerank_pairs"] += len(inputs)
            return await self.sdk.inference.call(model, inputs, query)

        async def rank():
            # Authorization may change during an async cache miss. A partial
            # batch cannot be cached under the original ordered text key.
            opts = self.sdk.options
            # Check once after the last asynchronous cache lookup, before sending text.
            if (
                model.reranker in (BGE, BGE_INT8)
                and self.sdk.cache.capacity
                and opts.score_cache
                and opts.pair_cache
            ):

                async def verify_and_predict(inputs):
                    # Redis MGET may have yielded to a concurrent revocation.
                    if len(await visible_ids()) != len(candidate_ids):
                        raise ChangedVisibility()
                    return await predict(inputs)

                try:
                    return await self.sdk.cache.score_pairs(identity, batch, verify_and_predict)
                except ChangedVisibility:
                    return None
            if len(await visible_ids()) != len(candidate_ids):
                return None
            return await predict(batch)

        scores = await self.sdk.cache.compute(
            "score",
            [*identity, batch],
            rank,
            retain=self.sdk.options.score_cache,
        )
        if scores is None:
            # Other waiters may have different grants. Each rechecks its own
            # candidates before dispatching the surviving subset directly.
            self.stats.counts["candidate_refresh"] += 1
            live = await visible_ids()
            hits = [h for h in hits if h.row["id"] in live]
            if not hits:
                return [], []
            surviving = [texts[h.row["id"]] for h in hits]
            scores = await predict(surviving)
        return hits, scores

    async def group(self, actor, q, k):
        conf = Retrieval.model_validate(k["config"])
        # Only a bare code defaults to lookup semantics. A mention in prose is a ranking signal.
        ids = identifiers(q.query)
        strict = q.strict_codes
        if strict is None:
            strict = q.mode != "vector" and bool(CODE.fullmatch(normalize(q.query)))
        codes = " | ".join(f"({v} | {v[2:]})" for v in ids)
        p = dict(
            tenant=actor.tenant,
            kb=k["id"],
            model=k["model"],
            dims=k["dims"],
            grants=actor.principals(),
            filters=dump(q.filters),
            recall=conf.recall,
            active_chunks=k.get("active_chunks", 0),
            codes=codes if strict else "",
            bonus=codes or None,
            segmenter=k.get("segmenter") or "bigram",
        )
        reasons = []
        model = None
        if q.mode != "keyword":
            try:
                model = self.sdk.inference.resolve(k["model"], k["dims"])
            except Error as exc:
                if q.mode == "vector":
                    raise
                reasons.append(exc.code)

        sparse: list[dict] = []
        dense: list[dict] = []
        if q.mode == "keyword" or not model:
            sparse = await self.keyword(p, q)
        elif q.mode == "vector":
            dense = await self.dense(p, model, q)
        else:
            # Only a branch-local deadline or model failure may degrade a
            # hybrid query. Never swallow a failed permission read.
            tasks = [
                asyncio.create_task(self.keyword(p, q)),
                asyncio.create_task(self.dense(p, model, q)),
            ]
            try:
                keyword_result, vector_result = await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if isinstance(keyword_result, BaseException):
                if (
                    not isinstance(keyword_result, Error)
                    or keyword_result.code != "sparse_timeout"
                    or isinstance(vector_result, BaseException)
                ):
                    raise keyword_result
                reasons.append(keyword_result.code)
            else:
                sparse = keyword_result
            if isinstance(vector_result, BaseException):
                if not isinstance(vector_result, Error):
                    raise vector_result
                reasons.append(vector_result.code)
            else:
                dense = vector_result
        with self.stats.stage("fusion"):
            if q.mode in ("hybrid", "rerank"):
                # Suppress the positive cosine floor in fallback confidence, keeping native rank.
                for r in dense:
                    r["score"] = (r["score"] - 0.30) / 0.70
            hits = fuse((sparse, dense), conf)
        kind = {"keyword": "sqrt_coverage", "vector": "cosine"}.get(q.mode, "rrf_confidence")
        cutoff = conf.min_score if q.min_score is None else q.min_score
        threshold = 0.35 if cutoff is None else cutoff
        score_floor = (
            0.1 if cutoff is None and model and model.reranker in (BGE, BGE_INT8) else threshold
        )
        required = q.min_evidence if q.min_evidence is not None else conf.min_evidence
        if hits and q.mode == "rerank" and model:
            # Re-authorize immediately before dispatch. Only these texts may reach the model.
            allowed = await self.checked_read(
                "candidate_text",
                "SELECT x.id,x.body,v.title FROM er_chunk x "
                + CANDIDATES
                + " AND x.kb=%(kb)s AND x.id=ANY(%(ids)s)",
                dict(p, ids=[h.row["id"] for h in hits]),
            )
            texts = {r["id"]: r["title"][:64] + "\n" + r["body"][:4031] for r in allowed}
            hits = [h for h in hits if h.row["id"] in texts]
            if hits:
                selected = hits
                if self.sdk.options.adaptive_rerank and not q.required_terms:
                    selected = shortlist(hits, sparse, dense, model, score_floor)
                try:
                    ranked, scores = await self.score(selected, texts, model, q.query, p)
                    if len(selected) < len(hits):
                        # Recheck the complete set when the short batch is inconclusive.
                        if not scores or max(scores) < max(0.5, score_floor, required or 0):
                            self.stats.counts["rerank_expanded"] += 1
                            ranked, scores = await self.score(hits, texts, model, q.query, p)
                        else:
                            self.stats.counts["rerank_pruned"] += len(hits) - len(selected)
                    for h, score in zip(ranked, scores, strict=True):
                        h.score = score
                    hits = sorted(ranked, key=lambda h: -h.score)
                    kind = "sigmoid"
                    threshold = score_floor
                    # Decide whether the KB supports the question before filtering
                    # lower-scoring companion passages for multi-source answers.
                    if required is not None and hits and hits[0].score < required:
                        return [], reasons, conf
                except Error as exc:
                    if exc.status == 504:
                        raise
                    reasons.append(exc.code)
        hits = [h for h in hits if h.score >= threshold]
        if not hits:
            return [], reasons, conf
        with self.stats.stage("restore"):
            keys = {
                (h.row["edition"], h.row["parent"] + i)
                for h in hits
                for i in range(-conf.neighbors, conf.neighbors + 1)
            }
            records = await self.checked_read(
                "parent_text",
                """SELECT x.*,v.* FROM er_parent x
                   JOIN unnest(%(editions)s::text[],%(seqs)s::int[]) req(ed,num)
                   ON req.ed=x.edition AND req.num=x.seq """
                + PARENT_LOOKUP,
                dict(p, editions=[a for a, b in keys], seqs=[b for a, b in keys]),
            )
            evidence = excerpts(hits, records, conf, q, k["id"], kind)
            if (
                kind == "sigmoid"
                and required is not None
                and evidence
                and evidence[0]["score"] < required
            ):
                return [], reasons, conf
            return evidence, reasons, conf

    async def compute(self, actor, q, scope):
        lanes = asyncio.Semaphore(max(1, min(3, (self.sdk.options.pool_size - 2) // 2)))

        async def limited(k):
            async with lanes:
                return await self.group(actor, q, k)

        tasks = [asyncio.create_task(limited(k)) for k in scope]
        try:
            groups = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        evidence = budget(groups, q)
        if evidence:
            await asyncio.to_thread(lexical_signals, evidence, q.query, scope)
        failures = sorted({r for _, reasons, _ in groups for r in reasons})
        return {
            "status": "degraded" if failures else "hit" if evidence else "no_evidence",
            "reasons": failures,
            "evidence": evidence,
        }

    async def still_visible(self, actor, q, result, scope):
        # A publication elsewhere in the same KB need not starve long-running readers.
        for k in scope:
            ids = {e["_edition"] for e in result["evidence"] if e["kb"] == k["id"]}
            if not ids:
                continue
            live = await self.checked_read(
                "verify_return",
                "SELECT DISTINCT e.id AS edition FROM er_edition e " + AUTH + " AND e.id=ANY(%(ids)s)",
                dict(
                    kb=k["id"],
                    model=k["model"],
                    dims=k["dims"],
                    tenant=actor.tenant,
                    grants=actor.principals(),
                    filters=dump(q.filters),
                    ids=list(ids),
                ),
            )
            allowed = {r["edition"] for r in live}
            result["evidence"] = [
                e for e in result["evidence"] if e["kb"] != k["id"] or e["_edition"] in allowed
            ]
        if not result["evidence"] and result["status"] == "hit":
            result["status"] = "no_evidence"

    async def run(self, actor, q):
        with work_as("query"):
            return await self._run(actor, q)

    async def _run(self, actor, q):
        async with time_budget(self.sdk.options.request_seconds), self.gate:
            for attempt in range(2):
                scope = await self.scope(actor, q)
                versions = [(name, m.reranker) for name, m in self.sdk.inference.models.items()]
                key = [
                    actor.model_dump(),
                    actor.principals(),
                    scope,
                    versions,
                    q.model_dump(),
                    self.sdk.options.exact_max_chunks,
                    self.sdk.options.hnsw_ef_search,
                    self.sdk.options.adaptive_rerank,
                    "visible-gin-v6",
                ]

                async def retrieve(current=scope):
                    return await self.compute(actor, q, current)

                result = await self.sdk.cache.compute(
                    "result", key, retrieve, retain=self.sdk.options.result_cache
                )
                current = await self.scope(actor, q)
                if scope != current:
                    # Under continuous publication, empty results are safe to return. Avoid
                    # starving readers by retrying only once for a superseded evidence set.
                    previous_size = len(result["evidence"])
                    await self.still_visible(actor, q, result, current)
                    if (
                        attempt == 0
                        and not result["evidence"]
                        and (
                            previous_size
                            or [k["model"] for k in scope] != [k["model"] for k in current]
                        )
                    ):
                        continue
                if result["reasons"]:
                    self.stats.counts["degraded"] += 1
                for item in result["evidence"]:
                    item.pop("_edition", None)
                return result
            raise Error("scope_changed", 409)
