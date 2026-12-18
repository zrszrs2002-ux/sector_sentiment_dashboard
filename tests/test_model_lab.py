"""No GPU, network, API key or mutable dashboard data required."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from src import daily_run, sentiment_model as sentiment
from src.calibration import news_groups, run_experiment, shadow_preview
from src.model_replay import PROBS, input_keys, read_scores, replay, rescore
from src.reader import combined_labels, read_state, reading_queue, review_queue, save_item, story_excerpt


def sample(n=90):
    stamp = pd.Timestamp("2020-07-01T12:00:00Z")
    rows = []
    for i in range(n):
        p = [0.1, 0.1, 0.1]
        p[(i + (i % 4 == 0)) % 3] = 0.8
        date = stamp + pd.Timedelta(hours=i)
        rows.append(dict(article_id=f"id{i}", title=f"News {i}", event_id=f"event{i}", summary="Test",
                         url=f"https://example.org/{i}", content="Test", published_at=date, collected_at=date,
                         sector="Energy" if i % 4 else "Technology", source="A", publisher="A",
                         sentiment_score=p[2]-p[0], model_confidence=max(p), risk_intensity=20,
                         uncertainty=30, agg_weight=1, processing_error="", **dict(zip(PROBS, p))))
    return pd.DataFrame(rows)


def annotations(frame):
    return pd.DataFrame({"article_id": frame.article_id, "title": frame.title,
                         "label_sentiment": np.resize(["negative", "neutral", "positive"], len(frame))})


class ModelLabTests(unittest.TestCase):
    def test_scan_reuses_only_successful_exact_sentences_and_forgets_after_job(self):
        batches = []
        def predict(resource, batch):
            batches.append(batch)
            return [sentiment.SentenceSentiment(text, .8, .1, .1, .7, .8,
                    "lexicon" if text == "retry" else "finbert") for text in batch]
        with patch.object(sentiment, "load_finbert_resources"), patch.object(sentiment, "_recover_batch", predict):
            with sentiment.scan_predictions():
                sentiment.score_sentences_finbert(["Same", "retry"])
                second = sentiment.score_sentences_finbert(["Same", "same", "retry"])
            sentiment.score_sentences_finbert(["Same"])
        self.assertEqual(batches, [["Same", "retry"], ["same", "retry"], ["Same"]])
        self.assertEqual([r.sentence for r in second], ["Same", "same", "retry"])

    def test_transitive_duplicates_and_heldout_labels_are_isolated(self):
        frame = sample()
        frame.loc[1, "event_id"] = frame.loc[0, "event_id"]
        frame.loc[2, "url"] = frame.loc[1, "url"]
        frame.loc[3, "title"] = "NEWS 2!"
        self.assertEqual(news_groups(frame).head(4).nunique(), 1)
        labels = annotations(frame)
        result = run_experiment(frame, labels)
        out = result.predictions
        self.assertEqual(out.groupby("group").fold.nunique().max(), 1)
        heldout = out.index[out.fold == 1]
        changed = labels.copy()
        changed.loc[changed.article_id.isin(heldout), "label_sentiment"] = "neutral"
        rerun = run_experiment(frame.sample(frac=1, random_state=71), changed).predictions
        np.testing.assert_allclose(out.loc[heldout, PROBS], rerun.loc[heldout, PROBS])
        np.testing.assert_allclose(out[PROBS].sum(axis=1), 1)
        self.assertEqual(result.metrics.Accuracy.iloc[0], result.metrics.Accuracy.iloc[2])

    def test_temporal_test_purges_straddling_event(self):
        frame = sample()
        frame.loc[89, "event_id"] = frame.loc[0, "event_id"]
        result = run_experiment(frame, annotations(frame))
        self.assertEqual(result.forward.Train.iloc[0] + result.forward.Later.iloc[0], 88)

    def test_shadow_report_excludes_training_events_and_preserves_temperature_classes(self):
        frame = sample()
        frame.loc[85, "event_id"] = frame.loc[0, "event_id"]
        result = run_experiment(frame, annotations(frame.head(80)))
        rows = shadow_preview(frame, result)
        counts = rows[["负向", "中性", "正向"]]
        self.assertEqual(counts.sum(axis=1).tolist(), [9, 9, 9])
        self.assertEqual(counts.iloc[0].tolist(), counts.iloc[2].tolist())

    def test_bad_labels_or_stale_predictions_fail_closed(self):
        frame = sample()
        labels = annotations(frame)
        for broken in (labels.iloc[:5], labels.assign(title="other"), labels.assign(label_sentiment="bad"),
                       pd.concat([labels, labels.head(1)]), labels.assign(article_id="")):
            with self.assertRaises(ValueError):
                run_experiment(frame, broken)
        with self.assertRaises(ValueError):
            run_experiment(frame.assign(p_neutral=np.nan), labels)

    def test_batch_recovery_deduplicates_without_losing_order_or_good_rows(self):
        seen = []
        def fake(resource, batch):
            if len(batch) > 1:
                raise RuntimeError("CUDA out of memory")
            seen.extend(batch)
            if batch == ["bad"]:
                raise RuntimeError("inference failed")
            return [sentiment.sentence_sentiment_from_probabilities(
                batch[0], [0.8, 0.1, 0.1], {"positive": 0, "negative": 1, "neutral": 2})]
        with patch.object(sentiment, "load_finbert_resources"), patch.object(sentiment, "_predict_batch", fake):
            results = sentiment.score_sentences_finbert(["first", "bad", "first", "last"])
        self.assertEqual(sorted(seen), ["bad", "first", "last"])
        self.assertEqual([s.sentence for s in results], ["first", "bad", "first", "last"])
        self.assertEqual([s.engine for s in results], ["finbert", "lexicon", "finbert", "finbert"])
        self.assertEqual(sentiment.aggregate_article_sentiment("", results).engine, "mixed")

    def test_replay_is_atomic_aligned_and_invalidated_by_content(self):
        frame = sample(4)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "scores.csv"
            def predict(items):
                rows = sentiment.analyze_articles_sentiment_lexicon(items)
                for row in rows:
                    for sentence in row.sentence_results:
                        sentence.engine = "finbert"
                return rows
            with patch("src.model_replay.analyze_articles_sentiment", side_effect=predict):
                self.assertEqual(rescore(frame, path), 4)
                self.assertEqual(rescore(frame, path), 0)
            old = path.read_bytes()
            displayed = replay(frame, read_scores(frame, path).iloc[::-1])
            self.assertEqual(displayed.article_id.tolist(), frame.article_id.tolist())
            self.assertTrue(displayed.sentiment_engine.eq("finbert").all())
            self.assertNotIn("sentiment_engine", frame)
            frame.loc[1, "summary"] = "changed"
            self.assertEqual(len(read_scores(frame, path)), 3)
            with self.assertRaises(ValueError):
                replay(frame, read_scores(frame, path))
            with patch("src.model_replay.analyze_articles_sentiment", sentiment.analyze_articles_sentiment_lexicon):
                with self.assertRaises(RuntimeError):
                    rescore(frame, path)
            self.assertEqual(path.read_bytes(), old)

    def test_local_review_is_blind_reversible_and_checks_text(self):
        frame = sample(10)
        frame.loc[1, "event_id"] = frame.loc[0, "event_id"]
        queue = review_queue(frame, ["id0"])
        self.assertNotIn("id1", queue.article_id.tolist())
        self.assertFalse(set(PROBS + ["model_confidence", "sentiment_score"]) & set(queue))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "reader.db"
            value = "positive:" + input_keys(frame).iloc[2]
            save_item("labels", "id2", value, path)
            extra = read_state(path)["labels"]
            self.assertEqual(len(combined_labels(frame, annotations(frame.head(1)), extra)), 2)
            with self.assertRaises(ValueError):
                combined_labels(frame.assign(content="changed"), annotations(frame.head(1)), extra)
            save_item("labels", "id2", "", path)
            self.assertFalse(read_state(path))

    def test_reading_modes_use_known_reports_only(self):
        frame = sample(10)
        frame.loc[1, "event_id"] = frame.loc[0, "event_id"]
        frame.loc[1, "publisher"] = "B"
        frame.loc[4, "processing_error"] = "bad"
        end = frame.published_at.iloc[8]
        frame.loc[5, "collected_at"] = end + pd.Timedelta(days=1)
        queue = reading_queue(frame, end)
        self.assertEqual(len(queue), 6)
        self.assertEqual(reading_queue(frame, end, mode="多源").event_id.tolist(), ["event0"])
        self.assertEqual(len(reading_queue(frame, end, seen={"event0": "1"}, mode="未读")), 5)
        self.assertEqual(len(reading_queue(frame, end, saved={"event0": "1"}, mode="收藏")), 1)
        self.assertEqual(reading_queue(frame, end, mode="最新").iloc[0].article_id, "id8")
        self.assertEqual(story_excerpt(dict(source="Google News RSS", title="A", summary="A A B C")), "")

    def test_daily_job_cannot_call_the_brief_on_feed_failure(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(daily_run, "LAB_DIR", Path(folder)), \
                patch.object(daily_run, "STATUS", Path(folder)/"status.json"), \
                patch.object(daily_run, "collect_rss_news", return_value=dict(
                    successful_feed_count=0, feed_count=2, new_record_count=0, failures=[], all_failed=True
                )) as fetch, patch.object(daily_run, "rescore") as rescore_call:
            result = daily_run.scan()
            self.assertEqual(result["status"], "failed")
            fetch.assert_called_once_with(generate_brief=False)
            rescore_call.assert_not_called()
