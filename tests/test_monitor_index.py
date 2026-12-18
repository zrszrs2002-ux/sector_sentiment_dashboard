"""Equivalence checks for the time, context and Jaccard prefix indices."""
from datetime import UTC, datetime, timedelta
from random import Random
import unittest

from src import event_clustering as clustering
from src.preprocessing import preprocess_records


class IndexTests(unittest.TestCase):
    def test_sparse_candidates_do_not_lose_qualifying_pairs(self):
        rng = Random(105)
        records = []
        for i in range(115):
            stamp = datetime(2026, 6, 1, tzinfo=UTC) + timedelta(hours=rng.randint(0, 100))
            tokens = rng.sample(["north", "east", "west", "south", "price", "gains", "falls",
                                 "banks", "crisis", "sales", "outlook", "profit"], rng.randint(1, 10))
            records.append(dict(published_at=stamp.isoformat(), title=" ".join(tokens),
                                sector=rng.choice(["", "Unmapped", "Technology"]),
                                tickers=rng.choice(["", "AAA", "AAA;BBB", "BBB", "CCC"])))
        contexts = [clustering._contexts(r) for r in records]
        times = [clustering._published_timestamp(r) for r in records]
        for cutoff in [None, 50, 97, 115]:
            expected = set()
            for i, a in enumerate(records):
                for j in range(i + 1, len(records)):
                    if j < (cutoff or 0) or abs(times[i]-times[j]) > 48*3600:
                        continue
                    b = records[j]
                    mode = clustering._context_mode(a, b)
                    if mode:
                        expected.add((i, j, mode == "strict"))
            active = clustering._active_rows(contexts, times, cutoff or 0)
            self.assertEqual(set(active), {i for edge in expected for i in edge[:2]})
            def candidates(engine):
                pairs = list(clustering._candidate_pairs(contexts, times, active, cutoff, engine))
                edges = {(min(a,b), max(a,b), strict) for a,b,strict in pairs}
                self.assertEqual(len(edges), len(pairs))
                return edges
            self.assertEqual(candidates(None), expected)
            lexical = clustering.LexicalSimilarityIndex([records[i]["title"] for i in active])
            positions = {index: i for i,index in enumerate(active)}
            matched = {edge for edge in expected if lexical.is_similar(
                positions[edge[0]], positions[edge[1]], edge[2])}
            self.assertTrue(matched <= candidates(lexical) <= expected)

    def test_old_event_ids_do_not_change_when_a_roundup_bridges_two_groups(self):
        base = dict(title="Central Bank announces monetary policy rate cut", sector="Unmapped",
                    published_at="2026-01-01T00:00:00Z", agg_weight="0.1")
        old = [dict(base, article_id=x, event_id=x) for x in ("a", "b")]
        new = [dict(base, article_id="c", agg_weight="0.9")]
        result = clustering.cluster_articles_incremental(old, new, engine="lexical")
        self.assertEqual([item["event_id"] for item in result.records], ["a", "b", "a"])
        self.assertNotIn("event_id", new[0])

    def test_skipped_history_still_seeds_duplicate_context(self):
        records = [dict(article_id=str(i), url=url, title=title,
                        collected_at="2026-01-01T00:00:00Z", published_at="2026-01-01T00:00:00Z")
                   for i, (url,title) in enumerate([
                       ("a", "Quarterly earnings"), ("a", "New company buys old electric car maker"),
                       ("c", "New company buys old electric car maker"), ("d", "New story"),
                       ("a", "Different story"), ("e", "New story"),
                   ])]
        self.assertEqual(preprocess_records(records, skip_ids={"0", "1"}), preprocess_records(records)[2:])
