"""Deterministic market ranking for BTTS Yes and Over 2.5.

Probabilities are Poisson estimates derived from season home/away goal rates.
They are model estimates, not guarantees or bookmaker-verified prices.
"""
from math import exp
from app.models.schemas import TeamStats


def _poisson_over_25(lam: float) -> float:
    return max(0.0, min(1.0, 1.0 - exp(-lam) * (1.0 + lam + (lam * lam / 2.0))))


def _reliability(home: TeamStats, away: TeamStats) -> float:
    """Sample-size factor in [0.75, 1]; small samples receive a modest penalty."""
    samples = [
        n for n in (
            home.home_played_games, away.away_played_games,
            home.played_games, away.played_games,
        ) if n is not None and n > 0
    ]
    if len(samples) < 4:
        return 0.75
    average = sum(samples) / len(samples)
    return min(1.0, 0.75 + 0.25 * min(average / 12.0, 1.0))


def estimate_markets(home: TeamStats, away: TeamStats) -> dict:
    """Estimate markets from home/away splits, with a clearly marked overall-stats fallback."""
    split_values = (
        home.home_goals_scored_avg, home.home_goals_conceded_avg,
        away.away_goals_scored_avg, away.away_goals_conceded_avg,
    )
    split_available = all(v is not None and v >= 0 for v in split_values)
    if split_available:
        lam_home = (home.home_goals_scored_avg + away.away_goals_conceded_avg) / 2.0
        lam_away = (away.away_goals_scored_avg + home.home_goals_conceded_avg) / 2.0
        estimation_basis = "home_away_splits"
        reliability = _reliability(home, away)
    else:
        # Overall season averages are real source data, but less specific than venue splits.
        total_values = (
            home.goals_scored_avg, home.goals_conceded_avg,
            away.goals_scored_avg, away.goals_conceded_avg,
        )
        if any(v is None or v < 0 for v in total_values):
            raise ValueError("Insufficient goal statistics for both venue splits and overall fallback")
        lam_home = (home.goals_scored_avg + away.goals_conceded_avg) / 2.0
        lam_away = (away.goals_scored_avg + home.goals_conceded_avg) / 2.0
        estimation_basis = "overall_stats_fallback"
        reliability = _reliability(home, away) * 0.75

    # Conservative shrinkage reduces extreme estimates from short samples.
    lam_home = max(0.05, min(3.5, 0.85 * lam_home + 0.15 * 1.35))
    lam_away = max(0.05, min(3.5, 0.85 * lam_away + 0.15 * 1.10))
    total = lam_home + lam_away
    btts = (1.0 - exp(-lam_home)) * (1.0 - exp(-lam_away))
    over25 = _poisson_over_25(total)
    btts = 0.5 + (btts - 0.5) * reliability
    over25 = 0.5 + (over25 - 0.5) * reliability
    return {
        "expected_home_goals": round(lam_home, 2),
        "expected_away_goals": round(lam_away, 2),
        "expected_total_goals": round(total, 2),
        "btts_probability": round(max(0.01, min(0.99, btts)), 4),
        "over25_probability": round(max(0.01, min(0.99, over25)), 4),
        "data_reliability": round(reliability, 3),
        "estimation_basis": estimation_basis,
    }


def confidence_label(probability: float) -> str:
    if probability >= 0.68:
        return "high"
    if probability >= 0.58:
        return "medium"
    return "low"


def make_market_pick(fixture, stats: dict, market: str, market_odds: dict | None = None) -> dict:
    model_probability = stats["btts_probability"] if market == "BTTS_YES" else stats["over25_probability"]
    market_odds = market_odds or {}
    odds_probability = market_odds.get("odds_consensus_probability")
    # Keep model probability distinct; use bookmaker consensus only as a ranking signal.
    selection_score = 0.75 * model_probability + 0.25 * odds_probability if odds_probability is not None else model_probability
    probability = model_probability
    return {
        "fixture_id": fixture.id,
        "match": f"{fixture.home_team.name} vs {fixture.away_team.name}",
        "league": fixture.league.name,
        "date": fixture.date.isoformat(),
        "market": "BTTS - Sí" if market == "BTTS_YES" else "Over 2.5",
        "probability": round(probability * 100, 1),
        "selection_score": round(selection_score * 100, 1),
        "model_probability": round(model_probability * 100, 1),
        "odds_consensus_probability": round(odds_probability * 100, 1) if odds_probability is not None else None,
        "best_odds": market_odds.get("best_odds"),
        "best_bookmaker": market_odds.get("best_bookmaker"),
        "bookmaker_count": market_odds.get("bookmaker_count", 0),
        "odds_source": market_odds.get("odds_source"),
        "fair_odds": round(1.0 / probability, 2),
        "confidence": confidence_label(probability),
        "expected_home_goals": stats["expected_home_goals"],
        "expected_away_goals": stats["expected_away_goals"],
        "expected_total_goals": stats["expected_total_goals"],
        "data_reliability": stats["data_reliability"],
        "estimation_basis": stats["estimation_basis"],
        "selection_note": "Estimación estadística Poisson; no es una garantía ni una cuota real.",
    }
