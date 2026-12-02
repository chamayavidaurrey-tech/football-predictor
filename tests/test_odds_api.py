import unittest
from datetime import datetime, timezone

from app.models.schemas import Fixture, LeagueInfo, TeamInfo
from app.services.odds_api import _event_matches, _norm


class OddsMatchingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(
            id=88,
            date=datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc),
            home_team=TeamInfo(id=1, name="Bayern München", logo=""),
            away_team=TeamInfo(id=2, name="RB Leipzig", logo=""),
            league=LeagueInfo(id="BL1", name="Bundesliga", country="Germany", logo=""),
        )

    def test_team_name_normalization(self):
        self.assertEqual(_norm("Bayern München"), "bayernmunchen")

    def test_exact_event_match_allows_unicode_variants(self):
        event = {
            "home_team": "Bayern Munich",
            "away_team": "RB Leipzig",
            "commence_time": "2026-12-02T20:00:00Z",
        }
        self.assertTrue(_event_matches(event, self.fixture))

    def test_wrong_opponent_is_rejected(self):
        event = {
            "home_team": "Bayern Munich",
            "away_team": "Borussia Dortmund",
            "commence_time": "2026-12-02T20:00:00Z",
        }
        self.assertFalse(_event_matches(event, self.fixture))


if __name__ == "__main__":
    unittest.main()
