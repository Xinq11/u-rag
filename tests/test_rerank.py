import unittest

from urag.search import Hit, shortlist
from urag.types import BGE, BGE_INT8

from .support import ADMIN, Case, Fake


class Shortlist(unittest.TestCase):
    def test_prune_only_weak_tail_when_both_retrievers_agree(self):
        model = Fake()
        hits = [Hit({"id": i}, score=s) for i, s in enumerate([0.7, 0.1, 0.34, 0.8, 0.35, 0])]
        first = [hits[0].row]
        second = [hits[1].row]
        self.assertEqual(shortlist(hits, first, first, model, 0.35), hits)
        for backend in (BGE, BGE_INT8):
            model.reranker = backend
            self.assertEqual(shortlist(hits, first, first, model, 0.35), hits[:2] + hits[3:5])
            self.assertEqual(shortlist(hits, first, first, model, 0.05), hits)
            self.assertEqual(shortlist(hits, first, first, model, 0.1), hits[:2] + hits[3:5])
            for sparse, dense in [(first, second), (first, []), ([], first), (second, second)]:
                self.assertEqual(shortlist(hits, sparse, dense, model, 0.35), hits)
        hits[0].score = 0.49
        self.assertEqual(shortlist(hits, first, first, model, 0.35), hits)


class Adaptive(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fake.reranker = BGE
        await self.push(*(self.doc(str(i), text=f"第{i}条资料") for i in range(6)))

        async def candidates(p, *args):
            rows = await self.sdk.db.read(
                "SELECT id,edition,parent,pos,edition AS doc FROM er_chunk WHERE kb=%s ORDER BY id",
                (self.kb,),
            )
            for i, row in enumerate(rows):
                row["score"] = 0.9 if i == 0 else 0.2
            return rows

        self.sdk.searcher.keyword = self.sdk.searcher.dense = candidates

    async def test_policy_and_backend_separate_caches(self):
        self.assertFalse(self.sdk.options.adaptive_rerank)
        await self.search("资料")
        self.assertEqual(len(self.fake.seen), 6)
        self.sdk.options.adaptive_rerank = True
        await self.search("资料")
        self.assertEqual(self.sdk.stats.counts["rerank_pruned"], 4)
        self.assertEqual(self.sdk.stats.counts["result_hit"], 0)
        self.assertEqual(self.sdk.stats.counts["pair_hit"], 2)
        self.fake.reranker = BGE_INT8
        await self.search("资料")
        self.assertEqual(len(self.fake.seen), 8)
        self.assertEqual(self.sdk.stats.counts["pair_hit"], 2)
        await self.search("资料")
        self.assertEqual(self.sdk.stats.counts["result_hit"], 1)
        await self.search("资料", min_score=0)
        self.assertEqual(len(self.fake.seen), 12)
        self.assertEqual(self.sdk.stats.counts["pair_hit"], 4)

    async def test_no_shortcut_on_hybrid_or_failure(self):
        self.sdk.options.adaptive_rerank = True
        baseline = await self.search("资料", mode="hybrid")
        self.assertEqual(self.fake.calls["rerank"], 0)
        self.fake.fail.add("rerank")
        degraded = await self.search("资料")
        self.assertEqual(degraded["status"], "degraded")
        self.assertEqual(degraded["evidence"], baseline["evidence"])
        self.assertEqual(len(self.fake.seen), 2)

    async def test_uncertain_batch_is_rescored_in_full_and_not_mixed(self):
        self.fake.reranker = BGE_INT8
        self.sdk.options.adaptive_rerank = True
        self.sdk.options.pair_cache = False
        batches = []

        async def rank(query, texts):
            batches.append(len(texts))
            if len(texts) == 2:
                return [0.42, 0.01]
            return [0.10] * 5 + [0.93]

        self.fake.rerank = rank
        result = await self.search(min_score=0.35)
        self.assertEqual(batches, [2, 6])
        self.assertEqual([x["score"] for x in result["evidence"]], [0.93])
        self.assertEqual(self.sdk.stats.counts["rerank_expanded"], 1)
        self.assertEqual(self.sdk.stats.counts["rerank_pairs"], 8)
        self.assertEqual(self.sdk.stats.counts["rerank_pruned"], 0)

    async def test_revocation_before_expansion_is_checked_again(self):
        self.fake.reranker = BGE_INT8
        self.sdk.options.adaptive_rerank = True
        self.sdk.options.pair_cache = False
        batches = []

        async def rank(query, texts):
            batches.append(texts)
            if len(batches) == 1:
                await self.sdk.withdraw(ADMIN, self.kb, "5", 2)
                return [0.01] * len(texts)
            return [0.91] * len(texts)

        self.fake.rerank = rank
        result = await self.search()
        self.assertEqual([len(x) for x in batches], [2, 5])
        self.assertTrue(all("第5条" not in text for text in batches[1]))
        self.assertNotIn("5", [x["external_id"] for x in result["evidence"]])
