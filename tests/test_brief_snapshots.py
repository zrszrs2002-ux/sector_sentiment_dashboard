from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

import pandas as pd

from src.brief_builder import (
    _previous_market_snapshot,
    _previous_sector_snapshots,
    _sector_movers,
)
from src.config import METRIC_COLUMNS, PIPELINE_REVISION


def _metric_values(value: float) -> dict[str, float]:
    return {metric: value for metric in METRIC_COLUMNS}


class BriefSnapshotSelectionTests(unittest.TestCase):
    snapshot_date = date(2026, 7, 18)
    previous_date = date(2026, 7, 12)

    def test_sector_trend_has_no_future_zero_coverage_or_gap_interpolation(self):
        from src.daily_snapshots import sector_trend

        def row(day, hour=10, revision=PIPELINE_REVISION, count=1, **overrides):
            return dict(snapshot_date=date(2026, 7, day), sector="Energy", article_count=count,
                        pipeline_revision=revision, snapshot_timestamp=f"2026-07-{day:02}T{hour}:00:00Z",
                        **overrides)

        rows = pd.DataFrame([
            row(11), row(12), row(13), row(14, count=0), row(15), row(16, revision="r2"),
            row(17, revision="r2"), row(18, hour=14), row(18, hour=11, revision="r3"),
            row(18, window_end="2026-07-18T13:00:00Z"), row(19), dict(row(18), sector="Other"),
        ])
        end = pd.Timestamp("2026-07-18T12:00:00Z")
        trend = sector_trend(rows, "Energy", end, 7)
        self.assertEqual([t.day for t in trend.snapshot_date], [12, 13, 15, 16, 17, 18])
        self.assertEqual(trend.segment.tolist(), [1, 1, 2, 3, 3, 4])
        self.assertEqual(trend.pipeline_revision.iloc[-1], "r3")
        self.assertTrue(sector_trend(rows, "Energy", end + pd.Timedelta(days=60), 30).empty)

    def test_sector_snapshots_prefer_active_pipeline_and_latest_fallback(self) -> None:
        rows = pd.DataFrame(
            [
                {
                    "snapshot_date": self.previous_date,
                    "snapshot_timestamp": "2026-07-12T20:20:15+00:00",
                    "pipeline_revision": "r3",
                    "sector": "Technology",
                    **_metric_values(10.0),
                },
                {
                    "snapshot_date": self.previous_date,
                    "snapshot_timestamp": "2026-07-12T21:36:52+00:00",
                    "pipeline_revision": PIPELINE_REVISION,
                    "sector": "Technology",
                    **_metric_values(20.0),
                },
                {
                    "snapshot_date": self.previous_date,
                    "snapshot_timestamp": "2026-07-12T19:00:00+00:00",
                    "pipeline_revision": "r2",
                    "sector": "Energy",
                    **_metric_values(3.0),
                },
                {
                    "snapshot_date": self.previous_date,
                    "snapshot_timestamp": "2026-07-12T22:00:00+00:00",
                    "pipeline_revision": "r3",
                    "sector": "Energy",
                    **_metric_values(5.0),
                },
            ]
        )
        with patch("src.brief_builder.load_sector_snapshots", return_value=rows):
            selected = _previous_sector_snapshots("Real news", self.snapshot_date)

        self.assertFalse(selected["sector"].duplicated().any())
        selected_by_sector = selected.set_index("sector")
        self.assertEqual(
            selected_by_sector.loc["Technology", "pipeline_revision"],
            PIPELINE_REVISION,
        )
        self.assertEqual(selected_by_sector.loc["Energy", "pipeline_revision"], "r3")

        current = pd.DataFrame(
            [
                {"sector": "Technology", **_metric_values(30.0)},
                {"sector": "Energy", **_metric_values(8.0)},
            ]
        )
        movers = {item["sector"]: item for item in _sector_movers(current, rows)}
        self.assertEqual(movers["Technology"]["metric_changes"]["optimism"], 10.0)
        self.assertEqual(movers["Energy"]["metric_changes"]["optimism"], 3.0)

    def test_market_snapshot_prefers_active_pipeline_on_latest_date(self) -> None:
        rows = pd.DataFrame(
            [
                {
                    "snapshot_date": date(2026, 7, 11),
                    "snapshot_timestamp": "2026-07-11T23:00:00+00:00",
                    "pipeline_revision": PIPELINE_REVISION,
                    **_metric_values(99.0),
                },
                {
                    "snapshot_date": self.previous_date,
                    "snapshot_timestamp": "2026-07-12T20:20:15+00:00",
                    "pipeline_revision": "r3",
                    **_metric_values(10.0),
                },
                {
                    "snapshot_date": self.previous_date,
                    "snapshot_timestamp": "2026-07-12T21:36:52+00:00",
                    "pipeline_revision": PIPELINE_REVISION,
                    **_metric_values(20.0),
                },
            ]
        )
        with patch("src.brief_builder.load_market_snapshots", return_value=rows):
            selected = _previous_market_snapshot("Real news", self.snapshot_date)

        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected["snapshot_date"], self.previous_date)
        self.assertEqual(selected["pipeline_revision"], PIPELINE_REVISION)
        self.assertEqual(selected["optimism"], 20.0)


if __name__ == "__main__":
    unittest.main()
