import math
from unittest import TestCase

from bench.quality import evaluate


class Quality(TestCase):
    def test_exact_quotes_unique_sources_and_cutoff(self):
        gold = {"first": "依据甲", "second": "依据乙"}
        hits = [
            {"external_id": "first", "text": "同文档的错误段落"},
            {"external_id": "first", "text": "依据甲完整原文"},
            {"external_id": "first", "text": "依据甲"},
            {"external_id": "second", "text": "依据乙"},
        ]
        result = evaluate(hits, gold, 3)
        self.assertEqual(result["recall"], 0.5)
        self.assertEqual(result["precision"], 1 / 3)
        self.assertEqual(result["mrr"], 0.5)
        self.assertEqual(result["all_sources"], 0)
        dcg = 1 / math.log2(3)
        self.assertAlmostEqual(result["ndcg"], dcg / (1 + dcg))
        self.assertEqual(evaluate(hits, gold, 4)["all_sources"], 1)

    def test_empty_retrieval_and_questions_without_gold(self):
        self.assertEqual(evaluate([], {}, 3), {"false_positive": 0})
        self.assertEqual(evaluate([{"external_id": "anything"}], {}, 3), {"false_positive": 1})
        misses = evaluate([], {"doc": "原文"}, 3)
        self.assertEqual(set(misses.values()), {0})
