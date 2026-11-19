import unittest

from core.news_ranking import reciprocal_rank_fusion


def row(key, snippet=""):
    return {"url": f"https://news.example/{key}", "title": key, "snippet": snippet}


class NewsRankingTest(unittest.TestCase):
    def test_all_66_candidates_are_ranked_and_consensus_is_promoted(self):
        first = [row(str(i)) for i in range(66)]
        rankings = {("naver", "company"): first,
                    ("serper", "company ceo"): [row("65", "longer evidence")]}
        fused = reciprocal_rank_fusion(rankings)
        self.assertEqual(len(fused), 66)
        self.assertEqual(fused[0]["url"], first[-1]["url"])
        self.assertAlmostEqual(fused[0]["search_ranking"]["score"], 1 / 126 + 1 / 61)
        self.assertEqual(fused[0]["snippet"], "longer evidence")
        self.assertEqual([r["search_ranking"]["rank"] for r in fused], list(range(1, 67)))
        self.assertEqual(fused, reciprocal_rank_fusion(dict(reversed(list(rankings.items())))))

    def test_a_repeated_url_cannot_vote_twice_in_one_query(self):
        fused = reciprocal_rank_fusion({("naver", "company"): [row("a"), row("a"), row("b")]})
        self.assertEqual(len(fused), 2)
        self.assertAlmostEqual(fused[0]["search_ranking"]["score"], 1 / 61)
        self.assertEqual(len(fused[0]["search_ranking"]["matches"]), 1)
        self.assertAlmostEqual(fused[1]["search_ranking"]["score"], 1 / 63)


if __name__ == "__main__":
    unittest.main()
