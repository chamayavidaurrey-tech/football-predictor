import unittest
from datetime import datetime, timezone

from app.models.schemas import Fixture, LeagueInfo, TeamInfo, TeamStats
from app.services.market_selector import estimate_markets, make_market_pick


def team_stats(team_id, name, scored_home, conceded_home, scored_away, conceded_away):
    return TeamStats(
        team_id=team_id,
        team_name=name,
        form="WWDWL",
        goals_scored_avg=1.5,
        goals_conceded_avg=1.0,
        home_goals_scored_avg=scored_home,
        home_goals_conceded_avg=conceded_home,
        away_goals_scored_avg=scored_away,
        away_goals_conceded_avg=conceded_away,
        wins=5,
        draws=2,
        losses=1,
        played_games=8,
        home_played_games=6,
        away_played_games=6,
    )


class MarketSelectorTests(unittest.TestCase):
    def setUp(self):
        self.home = team_stats(1, "Home FC", 2.0, 0.75, 1.0, 1.0)
        self.away = team_stats(2, "Away FC", 1.5, 1.0, 1.75, 1.25)
        self.fixture = Fixture(
            id=123,
            date=datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc),
            home_team=TeamInfo(id=1, name="Home FC", logo=""),
            away_team=TeamInfo(id=2, name="Away FC", logo=""),
            league=LeagueInfo(id="PL", name="Premier League", country="England", logo=""),
        )

    def test_estimates_are_bounded_and_market_specific(self):
        result = estimate_markets(self.home, self.away)
        self.assertGreaterEqual(result["btts_probability"], 0.01)
        self.assertLessEqual(result["btts_probability"], 0.99)
        self.assertGreaterEqual(result["over25_probability"], 0.01)
        self.assertLessEqual(result["over25_probability"], 0.99)
        self.assertGreater(result["expected_total_goals"], 0)

    def test_market_pick_has_fair_odds_and_market_label(self):
        stats = estimate_markets(self.home, self.away)
        pick = make_market_pick(self.fixture, stats, "BTTS_YES")
        self.assertEqual(pick["market"], "BTTS - Sí")
        self.assertAlmostEqual(pick["fair_odds"], round(1 / stats["btts_probability"], 2))

    def test_bookmaker_consensus_changes_ranking_not_model_probability(self):
        stats = estimate_markets(self.home, self.away)
        pick = make_market_pick(
            self.fixture, stats, "BTTS_YES",
            {"odds_consensus_probability": 0.80, "best_odds": 1.9,
             "best_bookmaker": "ExampleBook", "bookmaker_count": 4,
             "odds_source": "The Odds API"},
        )
        self.assertAlmostEqual(pick["probability"], stats["btts_probability"] * 100, places=1)
        self.assertGreater(pick["selection_score"], pick["probability"])
        self.assertEqual(pick["best_bookmaker"], "ExampleBook")

    def test_missing_venue_splits_are_rejected_instead_of_using_overall_averages(self):
        incomplete = self.home.model_copy(update={"home_goals_scored_avg": None, "home_goals_conceded_avg": None})
        with self.assertRaises(ValueError):
            estimate_markets(incomplete, self.away)

    def test_small_home_away_samples_are_rejected(self):
        small_sample = self.home.model_copy(update={"home_played_games": 3})
        with self.assertRaises(ValueError):
            estimate_markets(small_sample, self.away)

    def test_missing_home_away_stats_are_not_treated_as_zero(self):
        incomplete = self.home.model_copy(update={"home_goals_scored_avg": None, "home_goals_conceded_avg": None, "goals_scored_avg": None, "goals_conceded_avg": None})
        with self.assertRaises(ValueError):
            estimate_markets(incomplete, self.away)


if __name__ == "__main__":
    unittest.main()
