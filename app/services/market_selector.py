"""Multi-signal goal match ranking. All inputs remain traceable; missing signals are not fabricated."""
from math import exp
from app.models.schemas import TeamStats

MIN_HOME_AWAY_GAMES = 5
MIN_DATA_RELIABILITY = 0.85
MIN_SELECTION_PROBABILITY = 0.62


def _poisson_over(lam: float, threshold: int) -> float:
    cumulative = sum(exp(-lam) * lam**k / __import__("math").factorial(k) for k in range(threshold))
    return max(0.0, min(1.0, 1.0 - cumulative))


def _reliability(home: TeamStats, away: TeamStats) -> float:
    samples = [home.home_played_games, away.away_played_games]
    if any(n is None or n < MIN_HOME_AWAY_GAMES for n in samples):
        raise ValueError("Insufficient venue-specific sample: at least 5 home/away matches per team are required")
    return min(1.0, 0.75 + 0.25 * (sum(samples) / 2.0) / 12.0)


def _recent_metrics(matches) -> dict:
    if not matches:
        return {"avg_goals": None, "btts_rate": None, "over25_rate": None, "over35_rate": None}
    totals = [m.home_goals + m.away_goals for m in matches]
    btts = [m.home_goals > 0 and m.away_goals > 0 for m in matches]
    return {
        "avg_goals": sum(totals) / len(totals),
        "btts_rate": sum(btts) / len(btts),
        "over25_rate": sum(v >= 3 for v in totals) / len(totals),
        "over35_rate": sum(v >= 4 for v in totals) / len(totals),
    }


def estimate_markets(home: TeamStats, away: TeamStats) -> dict:
    split_values = (home.home_goals_scored_avg, home.home_goals_conceded_avg,
                    away.away_goals_scored_avg, away.away_goals_conceded_avg)
    if any(v is None or v < 0 for v in split_values):
        raise ValueError("Missing home/away goal splits; fixture is not eligible for a recommendation")
    reliability = _reliability(home, away)
    if reliability < MIN_DATA_RELIABILITY:
        raise ValueError("Data reliability below the publication threshold")

    raw_home = (home.home_goals_scored_avg + away.away_goals_conceded_avg) / 2.0
    raw_away = (away.away_goals_scored_avg + home.home_goals_conceded_avg) / 2.0
    lam_home = max(0.05, min(3.5, 0.90 * raw_home + 0.10 * 1.35))
    lam_away = max(0.05, min(3.5, 0.90 * raw_away + 0.10 * 1.10))
    total = lam_home + lam_away
    return {
        "expected_home_goals": round(lam_home, 2),
        "expected_away_goals": round(lam_away, 2),
        "expected_total_goals": round(total, 2),
        "btts_probability": round((1-exp(-lam_home)) * (1-exp(-lam_away)), 4),
        "over25_probability": round(_poisson_over(total, 3), 4),
        "over35_probability": round(_poisson_over(total, 4), 4),
        "data_reliability": round(reliability, 3),
        "estimation_basis": "verified_home_away_splits",
        "home_sample_games": home.home_played_games,
        "away_sample_games": away.away_played_games,
        "home_recent": _recent_metrics(home.recent_matches),
        "away_recent": _recent_metrics(away.recent_matches),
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
    selection_score = 0.75 * model_probability + 0.25 * odds_probability if odds_probability is not None else model_probability
    return {
        "fixture_id": fixture.id, "match": f"{fixture.home_team.name} vs {fixture.away_team.name}",
        "league": fixture.league.name, "date": fixture.date.isoformat(),
        "market": "BTTS - Sí" if market == "BTTS_YES" else "Over 2.5",
        "probability": round(model_probability * 100, 1), "selection_score": round(selection_score * 100, 1),
        "model_probability": round(model_probability * 100, 1),
        "odds_consensus_probability": round(odds_probability * 100, 1) if odds_probability is not None else None,
        "best_odds": market_odds.get("best_odds"), "best_bookmaker": market_odds.get("best_bookmaker"),
        "bookmaker_count": market_odds.get("bookmaker_count", 0), "odds_source": market_odds.get("odds_source"),
        "fair_odds": round(1.0 / model_probability, 2) if model_probability > 0 else None,
        "confidence": confidence_label(model_probability),
        "expected_home_goals": stats["expected_home_goals"], "expected_away_goals": stats["expected_away_goals"],
        "expected_total_goals": stats["expected_total_goals"], "data_reliability": stats["data_reliability"],
        "estimation_basis": stats["estimation_basis"], "home_sample_games": stats["home_sample_games"],
        "away_sample_games": stats["away_sample_games"],
        "selection_note": "Poisson + splits local/visitante; cuota real solo si el proveedor la confirma.",
    }


def rank_goal_match(stats: dict, home: TeamStats, away: TeamStats, h2h: list, odds: dict | None = None) -> dict:
    """Transparent ensemble: venue Poisson, recent form, H2H and market consensus."""
    odds = odds or {}
    recent_home, recent_away = stats["home_recent"], stats["away_recent"]
    recent_btts = [v for v in (recent_home["btts_rate"], recent_away["btts_rate"]) if v is not None]
    recent_over35 = [v for v in (recent_home["over35_rate"], recent_away["over35_rate"]) if v is not None]
    h2h_totals = [m.home_goals + m.away_goals for m in h2h]
    h2h_btts = [m.home_goals > 0 and m.away_goals > 0 for m in h2h]
    model_btts = stats["btts_probability"]
    model_over35 = stats["over35_probability"]
    recent_btts_rate = sum(recent_btts) / len(recent_btts) if recent_btts else None
    recent_over35_rate = sum(recent_over35) / len(recent_over35) if recent_over35 else None
    h2h_btts_rate = sum(h2h_btts) / len(h2h_btts) if h2h_btts else None
    h2h_over35_rate = sum(v >= 4 for v in h2h_totals) / len(h2h_totals) if h2h_totals else None
    market_btts = odds.get("BTTS_YES", {}).get("odds_consensus_probability")
    market_over25 = odds.get("OVER_25", {}).get("odds_consensus_probability")

    btts_components = [(model_btts, .45)]
    over_components = [(model_over35, .50)]
    if recent_btts_rate is not None: btts_components.append((recent_btts_rate, .25))
    if h2h_btts_rate is not None: btts_components.append((h2h_btts_rate, .10))
    if market_btts is not None: btts_components.append((market_btts, .20))
    if recent_over35_rate is not None: over_components.append((recent_over35_rate, .25))
    if h2h_over35_rate is not None: over_components.append((h2h_over35_rate, .10))
    if market_over25 is not None: over_components.append((market_over25, .15))

    def weighted(items):
        total_weight = sum(weight for _, weight in items)
        return sum(value * weight for value, weight in items) / total_weight

    btts_score = weighted(btts_components)
    over_score = weighted(over_components)
    return {
        "btts_score": round(btts_score * 100, 1),
        "over35_score": round(over_score * 100, 1),
        "model_btts": round(model_btts * 100, 1),
        "model_over35": round(model_over35 * 100, 1),
        "recent_btts": round(recent_btts_rate * 100, 1) if recent_btts_rate is not None else None,
        "recent_over35": round(recent_over35_rate * 100, 1) if recent_over35_rate is not None else None,
        "h2h_btts": round(h2h_btts_rate * 100, 1) if h2h_btts_rate is not None else None,
        "h2h_over35": round(h2h_over35_rate * 100, 1) if h2h_over35_rate is not None else None,
        "market_btts": round(market_btts * 100, 1) if market_btts is not None else None,
        "market_over25": round(market_over25 * 100, 1) if market_over25 is not None else None,
        "expected_home_goals": stats["expected_home_goals"],
        "expected_away_goals": stats["expected_away_goals"],
        "expected_total_goals": stats["expected_total_goals"],
        "data_reliability": stats["data_reliability"],
        "home_recent_games": len(home.recent_matches),
        "away_recent_games": len(away.recent_matches),
        "h2h_games": len(h2h),
        "best_odds_btts": odds.get("BTTS_YES", {}).get("best_odds"),
        "best_odds_over25": odds.get("OVER_25", {}).get("best_odds"),
        "signals_used": [name for name, value in (
            ("Poisson local/visitante", model_btts), ("Forma reciente", recent_btts_rate),
            ("Enfrentamientos directos", h2h_btts_rate), ("Consenso de cuotas", market_btts)
        ) if value is not None],
    }
