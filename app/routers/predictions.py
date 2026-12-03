import asyncio
import logging
import traceback
from fastapi import APIRouter, HTTPException, Query

logger = logging.getLogger(__name__)

from app.config import settings
from datetime import datetime, timezone, date as date_cls
from zoneinfo import ZoneInfo
from math import prod
from app.models.schemas import Prediction, LeagueResponse, MatchAnalysisInput, ComboPick, ComboRecommendation, ComboHistoryEntry, DailyMarketSelections
from app.services.football_api import FootballAPIClient
from app.services.predictor import FootballPredictor
from app.services.market_selector import estimate_markets, make_market_pick, rank_goal_match
from app.services.odds_api import odds_client
from app.services.sofascore_api import sofascore_client
from app.services import history as combo_history
from app.services import daily_market_history

router = APIRouter()
_daily_publish_lock = asyncio.Lock()
football_client = FootballAPIClient()
predictor = FootballPredictor()


@router.get("/debug/fixtures/{competition_code}")
async def debug_fixtures(competition_code: str):
    """Endpoint de debug : retourne la réponse brute de football-data.org."""
    try:
        data = await football_client._get(
            f"competitions/{competition_code}/matches",
            {"season": settings.current_season},
        )
        all_matches = data.get("matches", [])
        upcoming = [m for m in all_matches if m.get("status") in ("SCHEDULED", "TIMED")]
        return {
            "competition_code": competition_code,
            "season": settings.current_season,
            "total_matches": len(all_matches),
            "upcoming_count": len(upcoming),
            "errors": data.get("message"),
            "preview": upcoming[:1],
        }
    except Exception as e:
        return {"error": str(e), "traceback": traceback.format_exc()}


@router.get("/debug/predict-one/{competition_code}")
async def debug_predict_one(competition_code: str):
    """Debug : tente une prédiction sur le 1er match disponible et retourne les erreurs détaillées."""
    steps = {}
    try:
        # Étape 1 : récupérer les fixtures
        fixtures = await football_client.get_fixtures(competition_code, next_n=1)
        steps["fixtures"] = f"OK — {len(fixtures)} match(s) trouvé(s)"
        if not fixtures:
            return {"steps": steps, "error": "Aucun match à venir trouvé"}

        fixture = fixtures[0]
        steps["fixture"] = f"{fixture.home_team.name} vs {fixture.away_team.name} ({fixture.date})"

        # Étape 2 : stats équipe domicile
        home_stats = await football_client.get_team_statistics(fixture.home_team.id, competition_code, is_home=True)
        steps["home_stats"] = f"OK — {home_stats.team_name} ({home_stats.wins}V/{home_stats.draws}N/{home_stats.losses}D)"

        # Étape 3 : stats équipe extérieure
        away_stats = await football_client.get_team_statistics(fixture.away_team.id, competition_code, is_home=False)
        steps["away_stats"] = f"OK — {away_stats.team_name} ({away_stats.wins}V/{away_stats.draws}N/{away_stats.losses}D)"

        # Étape 4 : H2H
        h2h = await football_client.get_h2h(fixture.id)
        steps["h2h"] = f"OK — {len(h2h)} confrontation(s)"

        # Étape 5 : prédiction IA
        match_input = MatchAnalysisInput(fixture=fixture, home_stats=home_stats, away_stats=away_stats, h2h=h2h)
        prediction = await predictor.analyze_match(match_input)
        steps["prediction"] = "OK"

        return {"steps": steps, "prediction": prediction}

    except Exception as e:
        steps["error"] = str(e)
        steps["traceback"] = traceback.format_exc()
        return {"steps": steps}


@router.get("/leagues", response_model=list[LeagueResponse])
async def get_leagues():
    """Retourne les 5 grands championnats supportés."""
    league_countries = {
        "PL": "England",
        "PD": "Spain",
        "BL1": "Germany",
        "SA": "Italy",
        "FL1": "France",
    }
    return [
        LeagueResponse(id=code, name=name, country=league_countries[code])
        for code, name in settings.SUPPORTED_LEAGUES.items()
    ]


async def _build_daily_market_selections(target_date, league_codes: list[str]) -> DailyMarketSelections:
    """Review every scheduled fixture in the selected leagues on the Peru-local date."""
    try:
        fixtures = await football_client.get_fixtures_for_leagues_date(league_codes, target_date)
    except Exception as exc:
        logger.exception("Daily fixture discovery failed")
        raise HTTPException(status_code=502, detail="No se pudieron consultar todos los partidos del día.") from exc

    btts_candidates = []
    over_candidates = []
    rejected = 0
    for fixture in fixtures:
        try:
            home_stats, away_stats = await asyncio.gather(
                football_client.get_team_statistics(fixture.home_team.id, fixture.league.id, is_home=True, include_recent=False),
                football_client.get_team_statistics(fixture.away_team.id, fixture.league.id, is_home=False, include_recent=False),
            )
            market_stats = estimate_markets(home_stats, away_stats)
            odds_data = await odds_client.enrich_fixture(fixture)
            btts_pick = make_market_pick(fixture, market_stats, "BTTS_YES", odds_data.get("BTTS_YES"))
            over_pick = make_market_pick(fixture, market_stats, "OVER_25", odds_data.get("OVER_25"))
            if btts_pick["probability"] >= 62.0 and btts_pick["data_reliability"] >= 0.85:
                btts_candidates.append(btts_pick)
            if over_pick["probability"] >= 62.0 and over_pick["data_reliability"] >= 0.85:
                over_candidates.append(over_pick)
        except Exception as exc:
            rejected += 1
            logger.info("Fixture %s excluded from strict daily ranking: %s", fixture.id, exc)

    btts_candidates.sort(key=lambda item: (item["selection_score"], item["data_reliability"], item["probability"]), reverse=True)
    over_candidates.sort(key=lambda item: (item["selection_score"], item["data_reliability"], item["probability"]), reverse=True)
    selected_btts = btts_candidates[:3]
    selected_over = over_candidates[:3]

    shortages = []
    if len(selected_btts) < 3:
        shortages.append(f"BTTS: solo {len(selected_btts)}/3 candidatos superaron los filtros")
    if len(selected_over) < 3:
        shortages.append(f"Over 2.5: solo {len(selected_over)}/3 candidatos superaron los filtros")
    note = (
        f"Revisión completa: {len(fixtures)} partidos programados; {rejected} excluidos por datos insuficientes. "
        "Solo se publican selecciones con splits local/visitante, al menos 5 partidos de muestra por sede, "
        "fiabilidad >=85% y probabilidad del modelo >=62%. "
        + (" ".join(shortages) if shortages else "Los 3 candidatos de cada mercado superaron los filtros.")
        + " No se fuerzan picks para completar cupos y ninguna probabilidad garantiza un resultado."
    )
    return DailyMarketSelections(
        generated_at=datetime.now(timezone.utc),
        selection_date=target_date.isoformat(),
        btts_yes=selected_btts,
        over_25=selected_over,
        candidate_count=len(fixtures),
        note=note,
    )


async def _get_or_publish_daily_selections(target_date, league_codes: list[str]) -> DailyMarketSelections:
    async with _daily_publish_lock:
        existing = daily_market_history.get_snapshot_for_date(target_date.isoformat())
        if existing:
            return DailyMarketSelections.model_validate(existing)
        selections = await _build_daily_market_selections(target_date, league_codes)
        saved = daily_market_history.save_snapshot(selections)
        return DailyMarketSelections.model_validate(saved)


@router.get("/daily-selections", response_model=DailyMarketSelections)
async def get_daily_market_selections(
    selection_date: str | None = Query(default=None, alias="date", description="Fecha local de Perú YYYY-MM-DD"),
    leagues: str = Query(default="PL,PD,BL1,SA,FL1", description="Códigos de ligas"),
):
    """Return the one immutable daily decision, creating it only if today's snapshot is absent."""
    try:
        target_date = date_cls.fromisoformat(selection_date) if selection_date else datetime.now(ZoneInfo("America/Lima")).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha inválida. Usa YYYY-MM-DD.")
    league_codes = list(dict.fromkeys(c.strip().upper() for c in leagues.split(",") if c.strip()))
    unsupported = [code for code in league_codes if code not in settings.SUPPORTED_LEAGUES]
    if not league_codes or unsupported:
        raise HTTPException(status_code=400, detail=f"Ligas no válidas: {unsupported}")
    now_lima = datetime.now(ZoneInfo("America/Lima"))
    if target_date == now_lima.date() and (now_lima.hour, now_lima.minute) < (12, 0):
        raise HTTPException(status_code=409, detail="La decisión diaria se publica a las 12:00, hora de Perú.")
    return await _get_or_publish_daily_selections(target_date, league_codes)


@router.get("/daily-selections/publish", response_model=DailyMarketSelections)
async def publish_daily_market_selections():
    """Scheduled GitHub Actions entry point; publishes the five-league decision once at noon Peru time."""
    now_lima = datetime.now(ZoneInfo("America/Lima"))
    if (now_lima.hour, now_lima.minute) < (12, 0):
        raise HTTPException(status_code=409, detail="Aún no son las 12:00 en Perú; publicación no iniciada.")
    return await _get_or_publish_daily_selections(now_lima.date(), list(settings.SUPPORTED_LEAGUES.keys()))



_world_market_cache: dict[str, tuple[float, dict]] = {}


def _poisson_probability(lam: float, goals: int) -> float:
    from math import exp, factorial
    return exp(-lam) * (lam ** goals) / factorial(goals)


def _winner_market_pick(fixture, stats: dict, odds: dict | None = None) -> dict:
    """Estimate 1X2 from Poisson and attach a real bookmaker price when available."""
    odds = odds or {}
    home_lambda = float(stats["expected_home_goals"])
    away_lambda = float(stats["expected_away_goals"])
    home_win = draw = away_win = 0.0
    for hg in range(9):
        for ag in range(9):
            probability = _poisson_probability(home_lambda, hg) * _poisson_probability(away_lambda, ag)
            if hg > ag:
                home_win += probability
            elif hg == ag:
                draw += probability
            else:
                away_win += probability
    outcomes = [
        ("1", fixture.home_team.name, home_win, odds.get("HOME_WIN", {})),
        ("X", "Empate", draw, {}),
        ("2", fixture.away_team.name, away_win, odds.get("AWAY_WIN", {})),
    ]
    outcome, team, probability, price = max(outcomes, key=lambda item: item[2])
    return {
        "fixture_id": fixture.id,
        "match": f"{fixture.home_team.name} vs {fixture.away_team.name}",
        "league": fixture.league.name,
        "country": fixture.league.country,
        "date": fixture.date.isoformat(),
        "market": "Ganador directo",
        "pick": team if outcome != "X" else "Empate",
        "outcome": outcome,
        "probability": round(probability * 100, 1),
        "selection_score": round(probability * 100, 1),
        "home_win_probability": round(home_win * 100, 1),
        "draw_probability": round(draw * 100, 1),
        "away_win_probability": round(away_win * 100, 1),
        "expected_home_goals": stats["expected_home_goals"],
        "expected_away_goals": stats["expected_away_goals"],
        "expected_total_goals": stats["expected_total_goals"],
        "data_reliability": stats["data_reliability"],
        "best_odds": price.get("best_odds"),
        "best_bookmaker": price.get("best_bookmaker"),
        "bookmaker_count": price.get("bookmaker_count", 0),
        "odds_source": price.get("odds_source"),
        "confidence": "high" if probability >= .68 else "medium",
        "selection_note": "Probabilidad 1X2 estimada con matriz Poisson; la cuota mostrada procede de una casa real cuando está disponible.",
    }


@router.get("/world-market-selections")
async def get_world_market_selections(
    selection_date: str = Query(..., alias="date", description="Fecha local de Perú YYYY-MM-DD"),
):
    """Build three disjoint worldwide rankings: 1X2 winners, Over 2.5 and BTTS."""
    import time
    try:
        target = date_cls.fromisoformat(selection_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha inválida. Usa YYYY-MM-DD.")
    today = datetime.now(ZoneInfo("America/Lima")).date()
    if target < today:
        raise HTTPException(status_code=400, detail="Solo se generan pronósticos para partidos futuros.")
    cache_key = target.isoformat()
    cached = _world_market_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < 900:
        return cached[1]

    try:
        # None means all competitions returned by the provider for this account.
        fixtures = await football_client.get_goal_fixtures_for_date(None, target)
    except Exception as exc:
        logger.exception("Worldwide market discovery failed")
        raise HTTPException(status_code=502, detail="No se pudieron consultar los partidos mundiales.") from exc

    upcoming = [f for f in fixtures if f.status in ("SCHEDULED", "TIMED") and f.date > datetime.now(timezone.utc)]
    # Keep the analysis bounded; competition standings are cached, and the provider's free tier is rate-limited.
    upcoming = upcoming[:100]
    analysed, skipped = [], 0
    for fixture in upcoming:
        try:
            home, away = await asyncio.gather(
                football_client.get_team_statistics(fixture.home_team.id, fixture.league.id, is_home=True, include_recent=False),
                football_client.get_team_statistics(fixture.away_team.id, fixture.league.id, is_home=False, include_recent=False),
            )
            stats = estimate_markets(home, away)
            odds = await odds_client.enrich_fixture(fixture)
            winner = _winner_market_pick(fixture, stats, odds)
            over = make_market_pick(fixture, stats, "OVER_25", odds.get("OVER_25"))
            btts = make_market_pick(fixture, stats, "BTTS_YES", odds.get("BTTS_YES"))
            analysed.append({
                "fixture_id": fixture.id,
                "winner": winner,
                "over": over,
                "btts": btts,
            })
        except Exception as exc:
            skipped += 1
            logger.info("Worldwide fixture %s skipped: %s", fixture.id, exc)

    # Priority order is intentional: once a fixture is selected in one market,
    # it cannot appear in either of the other two lists.
    winners = sorted(
        (r["winner"] for r in analysed if r["winner"]["probability"] >= 60.0 and r["winner"]["outcome"] != "X" and r["winner"]["draw_probability"] <= 28.0 and r["winner"]["best_odds"] is not None),
        key=lambda p: (p["probability"], p["data_reliability"]), reverse=True
    )[:10]
    used_ids = {p["fixture_id"] for p in winners}
    overs = sorted(
        (r["over"] for r in analysed if r["over"]["probability"] >= 62.0 and r["over"]["data_reliability"] >= .85 and r["over"]["fixture_id"] not in used_ids),
        key=lambda p: (p["selection_score"], p["data_reliability"]), reverse=True
    )[:3]
    used_ids.update(p["fixture_id"] for p in overs)
    btts = sorted(
        (r["btts"] for r in analysed if r["btts"]["probability"] >= 60.0 and r["btts"]["data_reliability"] >= .85 and r["btts"]["fixture_id"] not in used_ids),
        key=lambda p: (p["selection_score"], p["data_reliability"]), reverse=True
    )[:3]

    result = {
        "selection_date": target.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "competitions_scope": "Todas las competiciones devueltas por football-data.org para la cuenta conectada",
        "fixtures_found": len(fixtures),
        "fixtures_analysed": len(analysed),
        "fixtures_skipped": skipped,
        "winner_direct": winners,
        "over_25": overs,
        "btts_yes": btts,
        "selection_limits": {"winner_direct": 10, "over_25": 3, "btts_yes": 3},
        "note": "Objetivo: hasta 10 ganadores directos, hasta 3 Over 2.5 y hasta 3 BTTS. Rankings independientes y sin partidos repetidos. Ganador directo excluye empates y exige cuota real confirmada por casa de apuestas; umbral de modelo 60% y probabilidad de empate <=28%. Over 2.5 exige 62%; BTTS exige 60%; los mercados de goles exigen fiabilidad estadística >=85%. Los cupos no se completan artificialmente."
    }
    _world_market_cache[cache_key] = (time.monotonic(), result)
    return result


_goal_scan_cache: dict[str, tuple[float, dict]] = {}


@router.get("/goal-fixtures")
async def get_goal_fixtures(
    selection_date: str = Query(..., alias="date", description="Fecha local de Perú YYYY-MM-DD"),
):
    """Analyse all matches on a Peru-local date for high-scoring, both-teams-to-score potential."""
    import time
    from math import isfinite
    try:
        target = date_cls.fromisoformat(selection_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha inválida. Usa YYYY-MM-DD.")
    cache_key = target.isoformat()
    cached = _goal_scan_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < 1800:
        return cached[1]

    codes = list(settings.SUPPORTED_LEAGUES.keys())
    try:
        fixtures = await football_client.get_goal_fixtures_for_date(codes, target)
    except Exception as exc:
        logger.exception("Goal fixture discovery failed")
        raise HTTPException(status_code=502, detail="No se pudieron consultar los partidos de esa fecha.") from exc

    rows = []
    today_lima = datetime.now(ZoneInfo("America/Lima")).date()
    for fixture in fixtures:
        # Yesterday is a results archive only. Never use today's standings to predict a match that has already happened.
        if target < today_lima:
            rows.append({
                "fixture_id": fixture.id,
                "match": f"{fixture.home_team.name} vs {fixture.away_team.name}",
                "league": fixture.league.name,
                "date": fixture.date.isoformat(),
                "status": "historical",
                "score": fixture.score,
                "eligible": False,
                "reason": "Archivo de resultados; no se genera pronóstico retrospectivo.",
            })
            continue
        if fixture.status not in ("SCHEDULED", "TIMED"):
            rows.append({
                "fixture_id": fixture.id,
                "match": f"{fixture.home_team.name} vs {fixture.away_team.name}",
                "league": fixture.league.name,
                "date": fixture.date.isoformat(),
                "status": fixture.status or "UNKNOWN",
                "score": fixture.score,
                "eligible": False,
                "reason": "Partido iniciado o finalizado; no se publica como pronóstico previo.",
            })
            continue
        try:
            home, away = await asyncio.gather(
                football_client.get_team_statistics(fixture.home_team.id, fixture.league.id, is_home=True, include_recent=True),
                football_client.get_team_statistics(fixture.away_team.id, fixture.league.id, is_home=False, include_recent=True),
            )
            stats = estimate_markets(home, away)
            h2h = await football_client.get_h2h(fixture.id)
            odds = await odds_client.enrich_fixture(fixture)
            ranking = rank_goal_match(stats, home, away, h2h, odds)
            eligible = (
                stats["expected_home_goals"] >= 0.90
                and stats["expected_away_goals"] >= 0.90
                and ranking["btts_score"] >= 55
                and ranking["over35_score"] >= 30
            )
            rows.append({
                "fixture_id": fixture.id,
                "match": f"{fixture.home_team.name} vs {fixture.away_team.name}",
                "league": fixture.league.name,
                "date": fixture.date.isoformat(),
                "status": fixture.status or "SCHEDULED",
                "score": fixture.score,
                "eligible": eligible,
                **ranking,
            })
        except Exception as exc:
            logger.info("Goal scan skipped fixture %s: %s", fixture.id, exc)
            rows.append({
                "fixture_id": fixture.id, "match": f"{fixture.home_team.name} vs {fixture.away_team.name}",
                "league": fixture.league.name, "date": fixture.date.isoformat(),
                "status": "insufficient_data", "score": fixture.score, "eligible": False, "reason": str(exc)[:180],
            })
    rows.sort(key=lambda row: (row.get("eligible", False), row.get("btts_score", 0) + row.get("over35_score", 0)), reverse=True)
    result = {
        "selection_date": target.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fixtures_reviewed": len(fixtures),
        "eligible_count": sum(1 for row in rows if row.get("eligible")),
        "matches": rows,
        "note": "Ensamble explicable: Poisson por sede, últimos 5 partidos, H2H y consenso de cuotas cuando existe. Los partidos con datos incompletos se muestran como no evaluables; no se inventan señales. El escaneo se cachea 30 minutos.",
    }
    _goal_scan_cache[cache_key] = (time.monotonic(), result)
    return result


@router.get("/daily-selections/history")
async def get_daily_market_history():
    """Return immutable snapshots of the daily BTTS/Over 2.5 recommendations."""
    return daily_market_history.get_snapshots()


@router.get("/daily-selections/audit")
async def audit_daily_market_history():
    """Evaluate saved daily BTTS/Over 2.5 picks against completed official scores."""
    snapshots = daily_market_history.get_snapshots()
    result_cache: dict[int, dict] = {}
    rows = []

    async def get_result(fixture_id: int) -> dict:
        if fixture_id not in result_cache:
            result_cache[fixture_id] = await football_client._get(f"matches/{fixture_id}")
        return result_cache[fixture_id]

    for snapshot in snapshots:
        for market_key in ("btts_yes", "over_25"):
            for pick in snapshot.get(market_key, []):
                fixture_id = int(pick["fixture_id"])
                row = {
                    "snapshot_id": snapshot["id"],
                    "selection_date": snapshot["selection_date"],
                    "fixture_id": fixture_id,
                    "match": pick["match"],
                    "market": pick["market"],
                    "model_probability": pick.get("model_probability", pick.get("probability")),
                    "best_odds": pick.get("best_odds"),
                    "status": "unavailable",
                    "actual_score": None,
                    "correct": None,
                }
                try:
                    match_data = await get_result(fixture_id)
                    status = match_data.get("status", "UNKNOWN")
                    score = match_data.get("score", {}).get("fullTime", {})
                    home_goals, away_goals = score.get("home"), score.get("away")
                    if status not in ("FINISHED", "AWARDED") or home_goals is None or away_goals is None:
                        row["status"] = "pending"
                    else:
                        row["status"] = "finished"
                        row["actual_score"] = f"{home_goals}-{away_goals}"
                        if market_key == "btts_yes":
                            row["correct"] = home_goals > 0 and away_goals > 0
                        else:
                            row["correct"] = home_goals + away_goals >= 3
                except Exception as exc:
                    logger.warning("Daily market audit failed for fixture %s: %s", fixture_id, exc)
                rows.append(row)

    def summarize(items: list[dict]) -> dict:
        evaluated = [item for item in items if item["correct"] is not None]
        wins = sum(1 for item in evaluated if item["correct"])
        return {
            "total": len(items),
            "evaluated": len(evaluated),
            "correct": wins,
            "incorrect": len(evaluated) - wins,
            "pending": sum(1 for item in items if item["status"] == "pending"),
            "unavailable": sum(1 for item in items if item["status"] == "unavailable"),
            "accuracy_percent": round(wins * 100 / len(evaluated), 2) if evaluated else None,
        }

    btts_rows = [row for row in rows if row["market"] == "BTTS - Sí"]
    over_rows = [row for row in rows if row["market"] == "Over 2.5"]
    return {
        "generated_at": datetime.now(timezone.utc),
        "overall": summarize(rows),
        "btts_yes": summarize(btts_rows),
        "over_25": summarize(over_rows),
        "results": rows,
        "note": "Solo se evalúan partidos finalizados con marcador completo. Los porcentajes no incluyen pendientes ni resultados no disponibles.",
    }


@router.get("/predictions", response_model=list[Prediction])
async def get_predictions(
    leagues: str = Query(
        default="PL,PD,BL1,SA,FL1",
        description="Codes des championnats séparés par des virgules (ex: PL,PD,BL1)",
    ),
    next: int = Query(default=5, ge=1, le=20, description="Nombre de matchs par championnat"),
):
    """
    Retourne les prédictions IA pour les prochains matchs des championnats sélectionnés.
    Codes disponibles : PL (Premier League), PD (La Liga), BL1 (Bundesliga), SA (Serie A), FL1 (Ligue 1)
    """
    league_codes = [c.strip().upper() for c in leagues.split(",")]

    unsupported = [c for c in league_codes if c not in settings.SUPPORTED_LEAGUES]
    if unsupported:
        raise HTTPException(
            status_code=400,
            detail=f"Codes non supportés : {unsupported}. Codes valides : {list(settings.SUPPORTED_LEAGUES.keys())}",
        )

    return await _fetch_predictions(league_codes, next)


CONFIDENCE_ORDER = {"high": 0, "medium": 1, "low": 2}


async def _fetch_predictions(
    league_codes: list[str],
    next_n: int,
    fast_mode: bool = False,
    prediction_limit: int | None = None,
) -> list[Prediction]:
    """Logique commune de récupération des prédictions, partagée entre /predictions et /combo.

    fast_mode=True : skip les recent_matches (économise 2 appels API par fixture).
    prediction_limit : arrêt anticipé une fois ce nombre de prédictions atteint.
    """
    fixture_tasks = [football_client.get_fixtures(code, next_n=next_n) for code in league_codes]
    all_fixtures_per_league = await asyncio.gather(*fixture_tasks, return_exceptions=True)

    all_fixtures = []
    for result in all_fixtures_per_league:
        if isinstance(result, Exception):
            continue
        all_fixtures.extend(result)

    predictions = []
    groq_quota_exhausted = False

    for fixture in all_fixtures:
        if prediction_limit is not None and len(predictions) >= prediction_limit:
            break

        try:
            home_stats, away_stats = await asyncio.gather(
                football_client.get_team_statistics(fixture.home_team.id, fixture.league.id, is_home=True, include_recent=not fast_mode),
                football_client.get_team_statistics(fixture.away_team.id, fixture.league.id, is_home=False, include_recent=not fast_mode),
            )
        except Exception as e:
            logger.warning("Skipping fixture %d (stats error): %s", fixture.id, e)
            continue

        try:
            h2h = await football_client.get_h2h(fixture.id)
        except Exception as e:
            logger.warning("Fixture %d: h2h unavailable (%s), predicting without it", fixture.id, e)
            h2h = []

        try:
            match_input = MatchAnalysisInput(fixture=fixture, home_stats=home_stats, away_stats=away_stats, h2h=h2h)
            prediction = await predictor.analyze_match(match_input)
            predictions.append(prediction)
        except Exception as e:
            err_str = str(e)
            if "rate_limit_exceeded" in err_str and "TPD" in err_str:
                groq_quota_exhausted = True
            logger.warning("Skipping fixture %d (prediction error): %s", fixture.id, e)
            continue

    if not predictions and groq_quota_exhausted:
        raise HTTPException(
            status_code=503,
            detail=(
                "Quota Groq journalier épuisé (limite : 100k tokens/jour). "
                "Réessayez demain ou consultez l'historique de vos combinés."
            ),
        )

    return predictions


def _best_pick_confidence(p: Prediction) -> str:
    """Retourne la confiance associée au best_pick."""
    if "BTTS" in p.best_pick:
        return p.btts.confidence
    if p.best_pick_odds == p.goals.estimated_odds:
        return p.goals.confidence
    if p.best_pick_odds == p.result_1x2.estimated_odds:
        return p.result_1x2.confidence
    return p.btts.confidence


def _pick_sort_key(p: Prediction) -> tuple:
    return (CONFIDENCE_ORDER[_best_pick_confidence(p)], -p.best_pick_odds)


@router.get("/combo", response_model=ComboRecommendation)
async def get_combo(
    leagues: str = Query(default="PL,PD,BL1,SA,FL1", description="Codes des championnats"),
    next: int = Query(default=5, ge=1, le=15, description="Matchs analysés par championnat"),
    max_picks: int = Query(default=10, ge=2, le=10, description="Nombre maximum de sélections"),
    min_odds: float = Query(default=100.0, ge=2.0, description="Cote totale minimale cible"),
):
    """
    Génère un combiné recommandé : sélectionne les picks les plus confiants jusqu'à atteindre
    la cote cible (min_odds) ou la limite de sélections (max_picks).
    """
    league_codes = [c.strip().upper() for c in leagues.split(",")]
    unsupported = [c for c in league_codes if c not in settings.SUPPORTED_LEAGUES]
    if unsupported:
        raise HTTPException(status_code=400, detail=f"Codes non supportés : {unsupported}")

    predictions = await _fetch_predictions(league_codes, next, fast_mode=False, prediction_limit=max_picks)
    if len(predictions) < 2:
        raise HTTPException(status_code=404, detail="Pas assez de matchs disponibles pour générer un combiné (minimum 2)")

    # Tri : confiance (high > medium > low), puis cote décroissante à confiance égale
    sorted_preds = sorted(predictions, key=_pick_sort_key)

    # Sélection gloutonne : on ajoute des picks jusqu'à atteindre min_odds ou max_picks
    selected = []
    running_odds = 1.0
    for pred in sorted_preds:
        if len(selected) >= max_picks:
            break
        selected.append(pred)
        running_odds *= pred.best_pick_odds
        if running_odds >= min_odds:
            break

    combo_picks = [
        ComboPick(
            fixture_id=p.fixture.id,
            match=f"{p.fixture.home_team.name} vs {p.fixture.away_team.name}",
            league=p.fixture.league.name,
            date=p.fixture.date.strftime("%d/%m/%Y %H:%M"),
            pick=p.best_pick,
            odds=p.best_pick_odds,
            confidence=_best_pick_confidence(p),
        )
        for p in selected
    ]

    total_odds = round(prod(cp.odds for cp in combo_picks), 2)

    result = ComboRecommendation(
        picks=combo_picks,
        total_odds=total_odds,
        return_per_100=round(total_odds * 100, 2),
        generated_at=datetime.now(timezone.utc),
        target_reached=total_odds >= min_odds,
    )
    combo_history.add_combo(result, leagues, min_odds)
    return result


@router.get("/history", response_model=list[ComboHistoryEntry])
async def get_combo_history():
    """Retourne l'historique des combinés générés, du plus récent au plus ancien."""
    return combo_history.get_history()


@router.get("/history/audit")
async def audit_combo_history():
    """Contrasta picks históricos con resultados finales de football-data.org."""
    entries = combo_history.get_history()
    audit_rows = []
    cache: dict[int, dict] = {}

    async def fetch_result(fixture_id: int) -> dict:
        if fixture_id not in cache:
            cache[fixture_id] = await football_client._get(f"matches/{fixture_id}")
        return cache[fixture_id]

    for entry in entries:
        for pick in entry.combo.picks:
            try:
                match_data = await fetch_result(pick.fixture_id)
                status = match_data.get("status", "UNKNOWN")
                score = match_data.get("score", {}).get("fullTime", {})
                home_goals, away_goals = score.get("home"), score.get("away")
                if status not in ("FINISHED", "AWARDED") or home_goals is None or away_goals is None:
                    audit_rows.append({
                        "history_id": entry.id, "fixture_id": pick.fixture_id,
                        "match": pick.match, "pick": pick.pick, "status": "pending",
                        "actual_score": None, "correct": None,
                    })
                    continue

                label = pick.pick.lower()
                if "btts" in label or "ambos" in label:
                    correct = home_goals > 0 and away_goals > 0
                    if "no" in label or "no" == label.split()[-1]:
                        correct = not correct
                elif "over 2.5" in label or "más de 2.5" in label:
                    correct = home_goals + away_goals >= 3
                elif "under 2.5" in label or "menos de 2.5" in label:
                    correct = home_goals + away_goals <= 2
                elif label.strip() in ("1", "local", "home"):
                    correct = home_goals > away_goals
                elif label.strip() in ("2", "visitante", "away"):
                    correct = away_goals > home_goals
                elif label.strip() in ("x", "empate", "draw"):
                    correct = home_goals == away_goals
                else:
                    correct = None

                audit_rows.append({
                    "history_id": entry.id, "fixture_id": pick.fixture_id,
                    "match": pick.match, "pick": pick.pick, "status": "finished",
                    "actual_score": f"{home_goals}-{away_goals}",
                    "correct": correct,
                })
            except Exception as exc:
                logger.warning("Could not audit fixture %s: %s", pick.fixture_id, exc)
                audit_rows.append({
                    "history_id": entry.id, "fixture_id": pick.fixture_id,
                    "match": pick.match, "pick": pick.pick, "status": "unavailable",
                    "actual_score": None, "correct": None,
                })

    evaluated = [row for row in audit_rows if row["correct"] is not None]
    correct_count = sum(1 for row in evaluated if row["correct"])
    return {
        "generated_at": datetime.now(timezone.utc),
        "total_picks": len(audit_rows),
        "finished_evaluated": len(evaluated),
        "correct": correct_count,
        "incorrect": len(evaluated) - correct_count,
        "accuracy_percent": round(100 * correct_count / len(evaluated), 2) if evaluated else None,
        "pending": sum(1 for row in audit_rows if row["status"] == "pending"),
        "unavailable": sum(1 for row in audit_rows if row["status"] == "unavailable"),
        "note": "Solo se evalúan mercados reconocidos y partidos con marcador final disponible. Los picks no reconocidos quedan fuera del porcentaje.",
        "results": audit_rows,
    }


@router.delete("/history/{entry_id}", status_code=204)
async def delete_combo_history_entry(entry_id: int):
    """Supprime une entrée de l'historique des combinés."""
    if not combo_history.delete_entry(entry_id):
        raise HTTPException(status_code=404, detail=f"Entrée {entry_id} introuvable")


@router.get("/predictions/{fixture_id}", response_model=Prediction)
async def get_prediction_by_fixture(fixture_id: int):
    """
    Retourne la prédiction IA pour un match spécifique (par son fixture_id football-data.org).
    """
    fixture = await football_client.get_fixture_by_id(fixture_id)
    if fixture is None:
        raise HTTPException(status_code=404, detail=f"Match {fixture_id} introuvable")

    if fixture.league.id not in settings.SUPPORTED_LEAGUES:
        raise HTTPException(
            status_code=400,
            detail=f"Ce match appartient à un championnat non supporté (code={fixture.league.id})",
        )

    try:
        home_stats, away_stats, h2h = await asyncio.gather(
            football_client.get_team_statistics(
                fixture.home_team.id, fixture.league.id, is_home=True
            ),
            football_client.get_team_statistics(
                fixture.away_team.id, fixture.league.id, is_home=False
            ),
            football_client.get_h2h(fixture.id),
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Erreur récupération stats : {str(e)}")

    match_input = MatchAnalysisInput(
        fixture=fixture,
        home_stats=home_stats,
        away_stats=away_stats,
        h2h=h2h,
    )

    try:
        prediction = await predictor.analyze_match(match_input)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Erreur analyse IA : {str(e)}")

    return prediction

 
@router.get("/sofascore/status")
async def sofascore_status():
    """Comprueba la conexión real con Sofascore RapidAPI sin revelar la clave."""
    if not sofascore_client.configured:
        return {
            "provider": "Sofascore via RapidAPI",
            "configured": False,
            "connected": False,
            "message": "Falta configurar RAPIDAPI_KEY en las variables privadas del servidor.",
        }
    try:
        payload = await sofascore_client.search("football", "all", 0)
        results = payload.get("results", [])
        return {
            "provider": "Sofascore via RapidAPI",
            "configured": True,
            "connected": True,
            "search_results": len(results) if isinstance(results, list) else 0,
            "message": "La autenticación y el endpoint de búsqueda respondieron correctamente.",
        }
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("Sofascore RapidAPI health check failed (HTTP %s): %s", status_code, exc)
        return {
            "provider": "Sofascore via RapidAPI",
            "configured": True,
            "connected": False,
            "http_status": status_code,
            "message": "Sofascore no respondió correctamente. Revisa la clave, suscripción y cuota en RapidAPI.",
        }


@router.get("/sofascore/search")
async def sofascore_search(q: str = Query(min_length=2, max_length=80), search_type: str = "all", page: int = Query(default=0, ge=0)):
    """Busca equipos, jugadores y torneos en Sofascore."""
    try:
        return await sofascore_client.search(q, search_type, page)
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("Sofascore search failed (HTTP %s): %s", status_code, exc)
        raise HTTPException(status_code=502, detail="No se pudo consultar Sofascore. Verifica la conexión y el plan RapidAPI.") from exc


@router.get("/sofascore/fixtures/{target_date}")
async def sofascore_fixtures(target_date: date_cls):
    """Consulta el calendario de fútbol de Sofascore para una fecha."""
    try:
        return await sofascore_client.fixtures_by_date(target_date)
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("Sofascore fixtures failed (HTTP %s): %s", status_code, exc)
        raise HTTPException(status_code=502, detail="No se pudieron consultar los partidos de Sofascore. Verifica que tu plan permita este endpoint.") from exc


@router.get("/sofascore/events/{event_id}/{data_type}")
async def sofascore_event_data(event_id: int, data_type: str):
    """Consulta estadísticas, alineaciones, H2H, mapa de tiros o detalles del evento."""
    methods = {
        "details": sofascore_client.event_details,
        "statistics": sofascore_client.event_statistics,
        "lineups": sofascore_client.event_lineups,
        "h2h": sofascore_client.event_h2h,
        "shotmap": sofascore_client.event_shotmap,
    }
    method = methods.get(data_type)
    if method is None:
        raise HTTPException(status_code=400, detail="Tipo no válido: usa details, statistics, lineups, h2h o shotmap.")
    try:
        return await method(event_id)
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("Sofascore event request failed (HTTP %s): %s", status_code, exc)
        raise HTTPException(status_code=502, detail="Sofascore no devolvió esos datos para el evento. Revisa el endpoint y tu plan.") from exc
