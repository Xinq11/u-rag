"""All content-bearing reads use the same tenant, ACL, metadata and publication predicate."""

import asyncio
from collections import Counter
from dataclasses import dataclass

from .parser import identifiers, tokens
from .runtime import dump, one, rows
from .types import BGE, BGE_INT8, GTE, Error, Retrieval

AUTH = """
 JOIN er_doc d ON d.id=e.doc AND d.active=e.id
 JOIN er_kb k ON k.id=d.kb
 LEFT JOIN er_source s ON s.id=d.source AND s.kb=k.id
 WHERE k.tenant=%(tenant)s AND k.id=%(kb)s AND k.enabled
   AND k.model=%(model)s AND k.dims=%(dims)s AND k.acl && %(grants)s::text[]
   AND d.acl && %(grants)s::text[] AND NOT d.deleted
   AND (d.source='' OR (s.enabled AND NOT s.blocked))
   AND e.metadata @> %(filters)s::jsonb AND e.model=k.model AND e.dims=k.dims
"""
VISIBLE = " JOIN er_edition e ON e.id=x.edition " + AUTH
# Keep the ACL join correlated with each candidate. Flattening this subquery leads
# the planner to read every child of every visible edition before sorting by distance.
CANDIDATES = (
    " JOIN LATERAL (SELECT d.id AS doc FROM er_edition e "
    + AUTH
    + " AND e.id=x.edition OFFSET 0) v ON true WHERE true "
)


@dataclass
class Hit:
    row: dict
    rrf: float = 0
    score: float = 0


def code_predicate(params):
    if not params["codes"]:
        return ""
    return " AND x.terms @@ to_tsquery('simple',%(codes)s) "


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


def shortlist(hits, sparse, dense, model, threshold):
    """Experimental pruning only for the built-in models and confident agreement."""
    if (
        len(hits) <= 2
        or model.embedding != GTE
        or model.reranker not in (BGE, BGE_INT8)
        or threshold < 0.35
        or not sparse
        or not dense
        or sparse[0]["id"] != dense[0]["id"]
        or hits[0].row["id"] != sparse[0]["id"]
        or hits[0].score < 0.5
    ):
        return hits
    # Keep the two leaders and any other strong lexical or semantic matches.
    return hits[:2] + [h for h in hits[2:] if h.score >= 0.35]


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
        body = "".join(parents[k[0], i]["body"] for i in around)
        pos = sum(len(parents[k[0], i]["body"]) for i in around if i < k[1]) + x["pos"]
        match = row["body"].casefold().find(query.query.casefold())
        if match >= 0:
            pos += match - x["pos"]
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
                location=row["location"],
                chunk_id=x["id"],
                score=round(h.score, 7),
                scoring=score_kind,
                metadata=row["metadata"],
                _pos=pos,
                _edition=k[0],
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
        shingles.append(current)
        pos = item.pop("_pos")
        start = max(0, min(len(body) - size, pos - size // 4))
        item["text"] = body[start : start + size]
        remaining[kb] -= len(item["text"])
        item["excerpt_offset"] = start
        results.append(item)
        left -= len(item["text"])
        if len(results) >= limit or left <= 0:
            break
    return results


class Search:
    def __init__(self, sdk):
        self.sdk = sdk
        self.db, self.stats = sdk.db, sdk.stats
        self.gate = asyncio.Semaphore(sdk.options.search_concurrency)

    async def scope(self, actor, q):
        with self.stats.stage("authorize"):
            result = await self.db.read(
                """SELECT id,epoch,config->'retrieval' AS config,model,dims
                FROM er_kb WHERE tenant=%s AND id=ANY(%s) AND enabled AND acl && %s::text[] ORDER BY id""",
                (actor.tenant, q.kbs, actor.principals()),
            )
            if len(result) != len(set(q.kbs)):
                raise Error("forbidden", 403)
            return result

    async def keyword(self, p, q):
        terms = list(dict.fromkeys(tokens(q.query)))[:128]
        if not terms:
            return []
        with self.stats.stage("sparse"):
            return await self.db.read(
                """SELECT x.id,x.edition,x.parent,x.pos,v.doc,
                ts_rank(x.terms,t.q) AS rank,
                sqrt((SELECT count(*) FROM unnest(%(terms)s::text[]) tok
                  WHERE tok=ANY(tsvector_to_array(x.terms)))::float8 / %(n)s) AS score
                FROM er_chunk x CROSS JOIN to_tsquery('simple',%(tsq)s) AS t(q) """
                + CANDIDATES
                + code_predicate(p)
                + """
                  AND x.kb=%(kb)s AND x.terms @@ t.q
                ORDER BY rank DESC,x.id LIMIT %(recall)s""",
                dict(p, tsq=" | ".join(terms), terms=terms, n=len(terms)),
            )

    async def dense(self, p, model, q):
        async def encode():
            return (await self.sdk.inference.call(model, [q.query]))[0]

        vector = await self.sdk.cache.compute(
            "vector", [p["tenant"], model.embedding, model.dimension, q.query], encode
        )
        with self.stats.stage("dense"):
            distance = "x.embedding <=> %(vector)s::vector"
            check = " AND vector_dims(x.embedding)=%(dims)s"
            if model.dimension == 768:
                distance = "x.embedding::vector(768) <=> %(vector)s::vector(768)"
                check = " AND vector_dims(x.embedding)=768"
            params = dict(p, vector=dump(vector), dims=model.dimension)
            columns = f"SELECT x.id,x.edition,x.parent,x.pos,1-({distance}) AS score,"
            filters = code_predicate(p) + check + " AND x.kb=%(kb)s "
            exact = (
                columns
                + "d.id AS doc FROM er_chunk x "
                + VISIBLE
                + filters
                + f"ORDER BY ({distance})+0,x.id LIMIT %(recall)s"
            )
            opts = self.sdk.options
            async with self.db.pool.connection() as c:
                # Use exact distances by default, without a separate count query.
                # An opt-in size probe reads only a bounded prefix of active IDs.
                threshold = opts.exact_max_chunks
                approximate = model.dimension == 768 and threshold is not None
                if approximate and threshold:
                    approximate = (
                        await one(
                            c,
                            """SELECT 1 FROM er_doc d JOIN er_chunk x ON x.edition=d.active
                       WHERE d.kb=%s AND NOT d.deleted LIMIT 1 OFFSET %s""",
                            (p["kb"], threshold),
                        )
                        is not None
                    )
                if approximate:
                    # pgvector continues scanning when the authorized subset is selective.
                    await c.execute(
                        """SELECT set_config('hnsw.iterative_scan','strict_order',true),
                            set_config('hnsw.ef_search',%s,true)""",
                        (str(max(opts.hnsw_ef_search, p["recall"])),),
                    )
                    sql = (
                        columns
                        + "v.doc FROM er_chunk x "
                        + CANDIDATES
                        + filters
                        + f"ORDER BY {distance} LIMIT %(recall)s"
                    )
                    self.stats.counts["dense_ann"] += 1
                    found = await rows(c, sql, params)
                    if len(found) < p["recall"]:
                        self.stats.counts["exact_fallback"] += 1
                        found = await rows(c, exact, params)
                else:
                    self.stats.counts["dense_exact"] += 1
                    found = await rows(c, exact, params)
            return sorted(found, key=lambda row: (-row["score"], row["id"]))

    async def score(self, hits, texts, model, query, p):
        batch = [texts[h.row["id"]] for h in hits]
        candidate_ids = [h.row["id"] for h in hits]

        async def visible_ids():
            visible = await self.db.read(
                "SELECT x.id FROM er_chunk x " + VISIBLE + " AND x.id=ANY(%(ids)s)",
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
            if len(await visible_ids()) != len(candidate_ids):
                return None
            opts = self.sdk.options
            # INT8 activation scales depend on the batch. Only the original BGE
            # backend can reuse scores across different candidate lists.
            if (
                model.reranker == BGE
                and self.sdk.cache.capacity
                and opts.score_cache
                and opts.pair_cache
            ):
                return await self.sdk.cache.score_pairs(identity, batch, predict)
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
        p = dict(
            tenant=actor.tenant,
            kb=k["id"],
            model=k["model"],
            dims=k["dims"],
            grants=actor.principals(),
            filters=dump(q.filters),
            recall=conf.recall,
            codes=" | ".join(identifiers(q.query)) if q.mode != "vector" else "",
        )
        reasons = []
        model = None
        if q.mode != "keyword":
            try:
                model = self.sdk.inference.resolve(k["model"], k["dims"])
            except Error as exc:
                reasons.append(exc.code)

        async def vector():
            if model:
                try:
                    return await self.dense(p, model, q)
                except Error as exc:
                    reasons.append(exc.code)
            return []

        sparse: list[dict]
        if q.mode == "vector":
            sparse, dense = [], await vector()
            if reasons:
                raise Error(reasons[0], 503)
        else:
            sparse, dense = await asyncio.gather(self.keyword(p, q), vector())
        with self.stats.stage("fusion"):
            if q.mode in ("hybrid", "rerank"):
                # Suppress the positive cosine floor in fallback confidence, keeping native rank.
                for r in dense:
                    r["score"] = (r["score"] - 0.30) / 0.70
            hits = fuse((sparse, dense), conf)
        kind = {"keyword": "sqrt_coverage", "vector": "cosine"}.get(q.mode, "rrf_confidence")
        threshold = conf.min_score if q.min_score is None else q.min_score
        if hits and q.mode == "rerank" and model:
            # Re-authorize immediately before dispatch. Only these texts may reach the model.
            allowed = await self.db.read(
                "SELECT x.id,x.body,e.title FROM er_chunk x " + VISIBLE + " AND x.id=ANY(%(ids)s)",
                dict(p, ids=[h.row["id"] for h in hits]),
            )
            texts = {r["id"]: r["title"][:64] + "\n" + r["body"][:4031] for r in allowed}
            hits = [h for h in hits if h.row["id"] in texts]
            if hits:
                selected = hits
                if self.sdk.options.adaptive_rerank:
                    selected = shortlist(hits, sparse, dense, model, threshold)
                try:
                    ranked, scores = await self.score(selected, texts, model, q.query, p)
                    if len(selected) < len(hits):
                        # Dynamic quantization can shift scores with batch composition.
                        # Recheck the complete set when the short batch is inconclusive.
                        if not scores or max(scores) < max(0.5, threshold):
                            self.stats.counts["rerank_expanded"] += 1
                            ranked, scores = await self.score(hits, texts, model, q.query, p)
                        else:
                            self.stats.counts["rerank_pruned"] += len(hits) - len(selected)
                    for h, score in zip(ranked, scores, strict=True):
                        h.score = score
                    hits = sorted(ranked, key=lambda h: -h.score)
                    kind = "sigmoid"
                except Error as exc:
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
            records = await self.db.read(
                """SELECT x.*,d.id AS doc,d.external_id,d.source,
                   e.title,e.version,e.link,e.metadata FROM er_parent x
                   JOIN unnest(%(editions)s::text[],%(seqs)s::int[]) req(ed,num)
                   ON req.ed=x.edition AND req.num=x.seq """
                + VISIBLE,
                dict(p, editions=[a for a, b in keys], seqs=[b for a, b in keys]),
            )
            return excerpts(hits, records, conf, q, k["id"], kind), reasons, conf

    async def compute(self, actor, q, scope):
        groups = await asyncio.gather(*(self.group(actor, q, k) for k in scope))
        evidence = budget(groups, q)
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
            live = await self.db.read(
                "SELECT DISTINCT x.edition FROM er_parent x " + VISIBLE + " AND x.edition=ANY(%(ids)s)",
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
        async with asyncio.timeout(self.sdk.options.request_seconds), self.gate:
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
