from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from src.annotation_sampling import generate_annotation_samples
from src.article_pipeline import enrich_record
from src.article_rules import refresh_rules
from src.config import PIPELINE_REVISION
from src.mapping import map_article
from src.sentiment_model import analyze_article_sentiment, article_sentences
from src.topic_risk_tagger import tag_article


class RuleReplayTests(unittest.TestCase):
    def test_word_boundaries_index_and_ambiguous_tickers(self):
        for text, expected in [
            ("Oil prices gain.", "Energy"), ("The Fed said rates will remain unchanged.", "Unmapped"),
            ("Dow Jones gained again.", "Unmapped"), ("Dow Inc issues bonds.", "Materials"),
            ("$DOW shares slipped.", "Materials"), ("Series C financing", "Unmapped"),
            ("OpenAI launches a new model", "Technology"), ("AI chips", "Technology"),
            ("Drug trials for Pfizer", "Healthcare"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(map_article(text)["sector"], expected)

    def test_feed_context_is_weaker_than_article_evidence(self):
        article = map_article("Oil prices gain.", feed_tickers="AAPL")
        self.assertEqual(article["mapping_evidence"], "oil")
        self.assertEqual(article["sector"], "Energy")
        hint = map_article("Quarterly results", feed_tickers="AAPL")
        self.assertEqual(hint["mapping_method"], "feed_only")
        self.assertLess(float(hint["relevance_weight"]), float(article["relevance_weight"]))
        self.assertEqual(map_article("Quarterly results", feed_tickers="AAPL;BA")["sector"], "Unmapped")

    def test_negation_and_direction(self):
        for text in ["Strong demand and raised guidance.", "No weak demand.", "No signs of a recession.",
                     "The CEO ruled out a profit warning.", "A dividend yield and a rally."]:
            self.assertFalse(tag_article(text).risk_category, text)
        tags = tag_article("No weak demand. The company cuts guidance amid weak demand.")
        self.assertEqual(set(tags.risk_category.split(";")), {"earnings risk", "demand risk"})
        self.assertIn("cuts guidance", tags.risk_evidence_sentence)

    def test_sentences_are_unique_but_signs_are_preserved(self):
        self.assertEqual(article_sentences("Results", "Margin +5%.", "Margin +5%. Margin -5%."),
                         ["Results", "Margin +5%.", "Margin -5%."])

    def test_legacy_replay_does_not_infer_again_or_rewrite_event_identity(self):
        record = dict(title="Oil prices gain.", summary="Weak demand.", content="Weak demand.",
                      event_id="original", sector="Technology", p_neutral="0.731", p_negative="0.2")
        self.assertTrue(refresh_rules(record))
        self.assertEqual(record["p_neutral"], "0.731")
        self.assertEqual(record["event_id"], "original")
        self.assertEqual(record["sector"], "Energy")
        self.assertEqual(record["risk_category"], "demand risk")
        self.assertEqual(record["rules_revision"], PIPELINE_REVISION)
        self.assertFalse(refresh_rules(record))

    def test_fallback_is_not_used_as_a_finbert_prediction(self):
        with patch("src.sentiment_model.score_sentences_finbert", return_value=None):
            sentiment = analyze_article_sentiment("Earnings", "Weak demand.", "Weak demand.")
        item = enrich_record(
            {"article_id": "test", "title": "Earnings", "summary": "Weak demand.",
             "published_at": "2026-01-01T00:00:00Z", "collected_at": "2026-01-01T00:01:00Z"},
            sentiment=sentiment,
        )
        self.assertEqual(item["sentiment_engine"], "lexicon")
        with TemporaryDirectory() as temp:
            root = Path(temp)
            csv = root / "predictions.csv"
            pd.DataFrame([item]).to_csv(csv, index=False)
            with self.assertRaisesRegex(ValueError, "Lexicon"):
                generate_annotation_samples(csv, csv, root)
            self.assertFalse((root / "annotation_blind.csv").exists())
