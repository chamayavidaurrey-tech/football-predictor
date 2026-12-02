import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from app.models.schemas import DailyMarketSelections
from app.services import daily_market_history


class DailyMarketHistoryTests(unittest.TestCase):
    def test_snapshot_preserves_both_markets_and_source_fields(self):
        pick = {
            "fixture_id": 101, "match": "Home vs Away", "league": "League",
            "date": "2026-12-03T20:00:00Z", "market": "BTTS - Sí",
            "probability": 71.2, "selection_score": 69.5, "fair_odds": 1.4,
            "confidence": "high", "expected_home_goals": 1.8,
            "expected_away_goals": 1.2, "expected_total_goals": 3.0,
            "data_reliability": 0.9, "estimation_basis": "home_away_splits",
            "selection_note": "Model estimate", "model_probability": 71.2,
            "odds_consensus_probability": 64.0, "best_odds": 1.55,
            "best_bookmaker": "Book", "bookmaker_count": 3, "odds_source": "Odds API",
        }
        selection = DailyMarketSelections(
            generated_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
            selection_date="2026-12-03", btts_yes=[pick], over_25=[],
            candidate_count=4, note="Test",
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "history.json"
            with patch.object(daily_market_history, "_HISTORY_FILE", target):
                saved = daily_market_history.save_snapshot(selection)
                loaded = daily_market_history.get_snapshots()
        self.assertEqual(saved["id"], 1)
        self.assertEqual(loaded[0]["btts_yes"][0]["model_probability"], 71.2)
        self.assertEqual(loaded[0]["btts_yes"][0]["best_bookmaker"], "Book")
        self.assertEqual(loaded[0]["over_25"], [])


if __name__ == "__main__":
    unittest.main()
