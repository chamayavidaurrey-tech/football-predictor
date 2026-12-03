"""Conservative market estimates using verified home/away season splits only."""
from math import exp
from app.models.schemas import TeamStats

MIN_HOME_AWAY_GAMES = 5
MIN_DATA_RELIABILITY = 0.85
MIN_SELECTION_PROBABILITY = 0.62


def _poisson_over_25(lam: float) -> float:
    return max(0.0, min(1.0, 1.0 - exp(-lam) * (1.0 + lam + (lam * lam / 2.0))))


def _reliability(home: TeamStats, away: TeamStats) -> float:
    samples = [home.home_played_games, away.away_played_games]
    if any(n is None or n < MIN_HOME_AWAY_GAMES for n in samples):
        raise ValueError("Insufficient venue-specific sample: at least 5 home/away matches per team are required")
    return min(1.0, 0.75 + 0.25 * (sum(samples) / 2.0) / 12.0)


def estimate_markets(home: TeamStats, away: TeamStats) -> dict:
    """Do not replace missing venue splits with overall averages or league baselines."""
    split_values = (
        home.home_goals_scored_avg, home.home_goals_conceded_avg,
        away.away_goals_scored_avg, away.away_goals_conceded_avg,
    )
    if any(v is None or v < 0 for v in split_values):
        raise ValueError("Missing home/away goal splits; fixture is not eligible for a recommendation")

    reliability = _reliability(home, away)
    if reliability < MIN_DATA_RELIABILITY:
        raise ValueError("Data reliability below the publication threshold")

    # Venue attack is combined with the opponent's venue defence.
    raw_home = (home.home_goals_scored_avg + away.away_goals_conceded_avg) / 2.0
    raw_away = (away.away_goals_scored_avg + home.home_goals_conceded_avg) / 2.0

    # Light regression toward league-neutral scoring rates limits extreme estimates.
    lam_home = max(0.05, min(3.5, 0.90 * raw_home + 0.10 * 1.35))
    lam_away = max(0.05, min(3.5, 0.90 * raw_away + 0.10 * 1.10))
    total = lam_home + lam_away
    btts = (1.0 - exp(-lam_home)) * (1.0 - exp(-lam_away))
    over25 = _poisson_over_25(total)

    return {
        "expected_home_goals": round(lam_home, 2),
        "expected_away_goals": round(lam_away, 2),
        "expected_total_goals": round(total, 2),
        "btts_probability": round(max(0.01, min(0.99, btts)), 4),
        "over25_probability": round(max(0.01, min(0.99, over25)), 4),
        "data_reliability": round(reliability, 3),
        "estimation_basis": "verified_home_away_splits",
        "home_sample_games": home.home_played_games,
        "away_sample_games": away.away_played_games,
    }


def confidence_label(probability: float) -> str:
    if probability >= 0.68:
        return "high"
    if probability >= MIN_SELECTION_PROBABILITY:
        return "medium"
    return "low"


def make_market_pick(fixture, stats: dict, market: str, market_odds: dict | None = None) -> dict:
    model_probability = stats["btts_probability"] if market == "BTTS_YES" else stats["over25_probability"]
    market_odds = market_odds or {}
    odds_probability = market_odds.get("odds_consensus_probability")
    selection_score = (
        0.75 * model_probability + 0.25 * odds_probability
        if odds_probability is not None else model_probability
    )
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
        "home_sample_games": stats["home_sample_games"],
        "away_sample_games": stats["away_sample_games"],
        "selection_note": "Modelo Poisson con splits local/visitante y muestra mínima; estimación, no garantía. Cuotas reales solo si están disponibles.",
    }
