from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from scripts.sample_for_annotation import BLIND_FIELDS, build_annotation_files
from src.annotation_sampling import annotation_metadata_matches_blind, read_annotation_metadata
from src.evaluation import (
    SENTIMENT_LABELS,
    evaluate_annotation_files,
    evaluate_model_annotations,
    normalize_binary_label,
)


def fake_annotation_frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    true_labels = ["negative"] * 10 + ["neutral"] * 10 + ["positive"] * 10
    predictions = (
        ["negative"] * 8
        + ["neutral"] * 2
        + ["neutral"] * 8
        + ["positive"] * 2
        + ["positive"] * 8
        + ["negative"] * 2
    )
    risk_labels = ["macro risk", "interest rate risk", "regulatory risk"]
    texts = {
        "negative": "Loss and decline remained weak.",
        "neutral": "Results may appear different and could change.",
        "positive": "Growth improved and demand became stronger.",
    }

    annotation_rows: list[dict[str, object]] = []
    key_rows: list[dict[str, object]] = []
    for index, (truth, prediction) in enumerate(zip(true_labels, predictions, strict=True)):
        article_id = f"fake-{index:02d}"
        true_risk = risk_labels[index // 10]
        predicted_risk = risk_labels[(index // 10 + (1 if index % 10 >= 8 else 0)) % 3]
        probabilities = {label: 0.1 for label in SENTIMENT_LABELS}
        probabilities[prediction] = 0.8
        annotation_rows.append(
            {
                "article_id": article_id,
                "title": f"Fake article {index}",
                "summary": texts[truth],
                "content": texts[truth],
                "url": f"https://example.com/{index}",
                "published_at": "2026-07-01T00:00:00+00:00",
                "label_sentiment": truth,
                "label_sector_ok": "1" if index < 27 else "0",
                "label_risk_categories": true_risk,
                "label_evidence_ok": "1" if index < 24 else "0",
                "notes": "",
            }
        )
        key_rows.append(
            {
                "article_id": article_id,
                "stratum_sector": "Technology",
                "stratum_sentiment": prediction,
                "predicted_sentiment_finbert": prediction,
                "predicted_sector": "Technology",
                "predicted_risk_categories": predicted_risk,
                "predicted_evidence_sentence": texts[truth],
                "finbert_confidence": 0.8,
                "p_positive": probabilities["positive"],
                "p_neutral": probabilities["neutral"],
                "p_negative": probabilities["negative"],
            }
        )
    return pd.DataFrame(annotation_rows), pd.DataFrame(key_rows)


class ModelEvaluationTests(unittest.TestCase):
    def test_paired_deltas_match_reports_and_ignore_file_order(self):
        annotations, key = fake_annotation_frames()
        result = evaluate_model_annotations(annotations, key, error_output_path=None)
        paired = result["paired_comparison"]
        self.assertEqual(len(paired), 4)
        for row in paired.to_dict("records"):
            saved = result["sentiment_reports"]["FinBERT"][row["metric"]]
            baseline = result["sentiment_reports"][row["baseline"]][row["metric"]]
            self.assertAlmostEqual(row["difference"], saved - baseline)
            self.assertLessEqual(row["p02_5"], row["p97_5"])
        repeated = evaluate_model_annotations(
            annotations.sample(frac=1, random_state=8), key.sample(frac=1, random_state=3),
            error_output_path=None,
        )
        pd.testing.assert_frame_equal(paired, repeated["paired_comparison"])

    def test_identical_predictions_have_no_resampled_variation(self):
        annotations, key = fake_annotation_frames()
        key["predicted_sentiment_finbert"] = "neutral"
        result = evaluate_model_annotations(annotations, key, error_output_path=None)
        pairs = result["paired_comparison"]
        neutral = pairs[pairs.baseline.eq("All-neutral baseline")]
        self.assertTrue(neutral[["difference", "p02_5", "p97_5"]].eq(0).all().all())

    def test_invalid_probabilities_never_become_perfect_calibration(self):
        annotations, key = fake_annotation_frames()
        cols = ["p_positive", "p_neutral", "p_negative"]
        key.loc[:, cols] = 0.0
        key.loc[0, cols] = [None, 0.5, 0.5]
        key.loc[1, cols] = [-0.1, 0.4, 0.7]
        key.loc[2, cols] = [0.3, 0.3, 0.3]
        result = evaluate_model_annotations(annotations, key, error_output_path=None)
        self.assertEqual(result["sentiment_labelled_count"], 30)
        calibration = result["calibration"]
        self.assertEqual(calibration["sample_count"], 0)
        self.assertIsNone(calibration["brier_score"])
        self.assertIsNone(calibration["ece"])
        key.loc[3, cols] = [0.111, 0.111, 0.777]
        result = evaluate_model_annotations(annotations, key, error_output_path=None)
        calibration = result["calibration"]
        self.assertEqual(calibration["sample_count"], 1)
        self.assertAlmostEqual(calibration["ece"], 1 - 0.777 / 0.999)

    def test_single_observation_does_not_produce_uncertainty_bounds(self):
        annotations, key = fake_annotation_frames()
        result = evaluate_model_annotations(annotations.head(1), key, error_output_path=None)
        self.assertTrue(result["paired_comparison"].empty)

    def test_binary_labels_with_empty_cells_survive_csv_round_trip(self) -> None:
        annotations, key = fake_annotation_frames()
        annotations = annotations.head(3).copy()
        annotations["label_sector_ok"] = ["1", "0", ""]
        annotations["label_evidence_ok"] = ["1", "0", ""]
        key = key.head(3).copy()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            annotation_path = root / "annotation_blind.csv"
            key_path = root / "annotation_key.csv"
            annotations.to_csv(annotation_path, index=False, encoding="utf-8-sig")
            key.to_csv(key_path, index=False, encoding="utf-8-sig")

            default_round_trip = pd.read_csv(annotation_path, encoding="utf-8-sig")
            self.assertEqual(
                default_round_trip["label_sector_ok"].dropna().tolist(),
                [1.0, 0.0],
            )
            result = evaluate_annotation_files(
                annotation_path,
                key_path,
                error_output_path=None,
            )

        self.assertEqual(result["sector_mapping"]["sample_count"], 2)
        self.assertEqual(result["evidence"]["sample_count"], 2)
        self.assertIs(normalize_binary_label("1.0"), True)
        self.assertIs(normalize_binary_label("0.0"), False)

    def test_thirty_row_end_to_end_metrics(self) -> None:
        annotations, key = fake_annotation_frames()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            annotation_path = root / "annotation_blind.csv"
            key_path = root / "annotation_key.csv"
            error_path = root / "sentiment_errors.csv"
            annotations.to_csv(annotation_path, index=False, encoding="utf-8-sig")
            key.sample(frac=1, random_state=7).to_csv(
                key_path, index=False, encoding="utf-8-sig"
            )
            result = evaluate_annotation_files(annotation_path, key_path, error_path)
            errors_on_disk = pd.read_csv(error_path, encoding="utf-8-sig")
            repeated = evaluate_annotation_files(annotation_path, key_path, error_path)
            self.assertEqual(len(repeated["sentiment_errors"]), 6)
            self.assertFalse((root / "backups").exists())

        finbert = result["sentiment_reports"]["FinBERT"]
        neutral = result["sentiment_reports"]["All-neutral baseline"]
        lexicon = result["sentiment_reports"]["Lexicon engine"]
        self.assertAlmostEqual(finbert["accuracy"], 0.8)
        self.assertAlmostEqual(finbert["macro_f1"], 0.8)
        self.assertEqual(finbert["confusion_matrix"].loc["negative", "neutral"], 2)
        self.assertAlmostEqual(neutral["accuracy"], 1 / 3)
        self.assertAlmostEqual(neutral["macro_f1"], 1 / 6)
        self.assertAlmostEqual(lexicon["accuracy"], 1.0)
        self.assertAlmostEqual(result["calibration"]["brier_score"], 0.34)
        self.assertEqual(len(result["sentiment_errors"]), 6)
        self.assertEqual(len(errors_on_disk), 6)
        self.assertAlmostEqual(result["sector_mapping"]["accuracy"], 0.9)
        self.assertAlmostEqual(result["evidence"]["precision"], 0.8)

        risk = result["risk"]["per_class"].set_index("risk_category")
        self.assertAlmostEqual(risk.loc["macro risk", "precision"], 0.8)
        self.assertAlmostEqual(risk.loc["macro risk", "recall"], 0.8)
        self.assertAlmostEqual(result["risk"]["macro_f1"], 0.24)

    def test_manual_brier_examples(self) -> None:
        correct_brier = (0.8 - 1) ** 2 + 0.1**2 + 0.1**2
        wrong_brier = 0.8**2 + (0.1 - 1) ** 2 + 0.1**2
        overall = (24 * correct_brier + 6 * wrong_brier) / 30
        self.assertAlmostEqual(correct_brier, 0.06)
        self.assertAlmostEqual(wrong_brier, 1.46)
        self.assertAlmostEqual(overall, 0.34)

    def test_blind_sampling_contract(self) -> None:
        annotations, key = fake_annotation_frames()
        raw = annotations[["article_id", "title", "summary", "content", "url", "published_at"]]
        processed = key.rename(
            columns={
                "predicted_sector": "sector",
                "predicted_risk_categories": "risk_category",
                "predicted_evidence_sentence": "evidence_sentence",
                "finbert_confidence": "model_confidence",
            }
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            raw_path = root / "raw.csv"
            processed_path = root / "processed.csv"
            output_dir = root / "annotation"
            raw.to_csv(raw_path, index=False, encoding="utf-8-sig")
            processed.to_csv(processed_path, index=False, encoding="utf-8-sig")
            blind, private_key = build_annotation_files(
                raw_path,
                processed_path,
                output_dir,
                sample_size=24,
                seed=5720,
            )

            self.assertEqual(list(blind.columns), BLIND_FIELDS)
            self.assertFalse(any("predict" in column.lower() for column in blind.columns))
            self.assertTrue(blind["url"].str.startswith('=HYPERLINK("https://example.com/').all())
            self.assertEqual(len(blind), 24)
            self.assertEqual(len(private_key), 24)
            self.assertTrue((output_dir / "annotation_blind.csv").exists())
            self.assertTrue((output_dir / "annotation_key.csv").exists())
            metadata = read_annotation_metadata(output_dir / "annotation_meta.json")
            self.assertIsNotNone(metadata)
            self.assertEqual(metadata["sample_size"], 24)
            self.assertEqual(metadata["seed"], 5720)
            self.assertTrue(annotation_metadata_matches_blind(metadata, blind))

            first_article_ids = blind["article_id"].tolist()
            changed_blind, _ = build_annotation_files(
                raw_path,
                processed_path,
                output_dir,
                sample_size=24,
                seed=1234,
            )
            restored_blind, _ = build_annotation_files(
                raw_path,
                processed_path,
                output_dir,
                sample_size=24,
                seed=5720,
            )
            self.assertNotEqual(set(changed_blind["article_id"]), set(first_article_ids))
            self.assertEqual(restored_blind["article_id"].tolist(), first_article_ids)
            restored_metadata = read_annotation_metadata(output_dir / "annotation_meta.json")
            self.assertEqual(restored_metadata["seed"], 5720)
            self.assertTrue(annotation_metadata_matches_blind(restored_metadata, restored_blind))


if __name__ == "__main__":
    unittest.main()
