"""Optional bookmaker-odds enrichment using The Odds API.

No odds are fabricated: when the key, event, or market is unavailable, the
selector keeps its statistical estimate and marks bookmaker data unavailable.
"""
import re
import time
import unicodedata
from datetime import datetime, timezone
import httpx

from app.config import settings

# Competition codes exposed by football-data.org mapped to The Odds API soccer keys.
# Only competitions actually returned by both providers can produce bookmaker prices.
SPORT_KEYS = {
    "PL": "soccer_epl",
    "PD": "soccer_spain_la_liga",
    "BL1": "soccer_germany_bundesliga",
    "SA": "soccer_italy_serie_a",
    "FL1": "soccer_france_ligue_one",
    "CL": "soccer_uefa_champs_league",
    "EL": "soccer_uefa_europa_league",
    "ECL": "soccer_uefa_europa_conference_league",
    "DED": "soccer_netherlands_eredivisie",
    "BSA": "soccer_brazil_campeonato",
    "ELC": "soccer_efl_champ",
    "PPL": "soccer_portugal_primeira_liga",
    "MLS": "soccer_usa_mls",
    "ARG": "soccer_argentina_primera_division",
    "AUS": "soccer_australia_aleague",
    "AUT": "soccer_austria_bundesliga",
    "BEL": "soccer_belgium_first_div",
    "CHL": "soccer_chile_campeonato",
    "DNK": "soccer_denmark_superliga",
    "FIN": "soccer_finland_veikkausliiga",
    "FLC": "soccer_france_ligue_two",
    "BL2": "soccer_germany_bundesliga2",
    "GRE": "soccer_greece_super_league",
    "ITB": "soccer_italy_serie_b",
    "JPN": "soccer_japan_j_league",
    "KOR": "soccer_korea_kleague1",
    "MEX": "soccer_mexico_ligamx",
    "NOR": "soccer_norway_eliteserien",
    "POL": "soccer_poland_ekstraklasa",
    "RUS": "soccer_russia_premier_league",
    "SAU": "soccer_saudi_arabia_pro_league",
    "SCO": "soccer_spl",
    "SWE": "soccer_sweden_allsvenskan",
    "SWZ": "soccer_switzerland_superleague",
    "TUR": "soccer_turkey_super_league",
    "WC": "soccer_fifa_world_cup",
    "BCL": "soccer_conmebol_libertadores",
    "BSA": "soccer_brazil_campeonato",
    "CLI": "soccer_conmebol_copa_libertadores",
    "CSA": "soccer_conmebol_copa_sudamericana",
}


def _norm(value: str) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    normalized = re.sub(r"[^a-z0-9]", "", value.lower())
    # Common provider spelling and club-prefix variants.
    normalized = normalized.replace("munchen", "munich")
    for prefix in ("fc", "afc", "cf", "sc"):
        if normalized.startswith(prefix) and len(normalized) > len(prefix) + 3:
            normalized = normalized[len(prefix):]
            break
    return normalized


def _event_matches(event: dict, fixture) -> bool:
    if _norm(event.get("home_team", "")) != _norm(fixture.home_team.name):
        return False
    if _norm(event.get("away_team", "")) != _norm(fixture.away_team.name):
        return False
    try:
        event_time = datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))
        fixture_time = fixture.date
        if fixture_time.tzinfo is None:
            fixture_time = fixture_time.replace(tzinfo=timezone.utc)
        return abs((event_time - fixture_time).total_seconds()) <= 6 * 3600
    except (KeyError, ValueError, TypeError):
        return False


class OddsAPIClient:
    def __init__(self):
        self.api_key = settings.odds_api_key
        self.base_url = settings.ODDS_API_BASE_URL
        self._cache: dict[str, list[dict]] = {}
        self._cache_time: dict[str, float] = {}

    async def events_for_league(self, league_code: str) -> list[dict]:
        if not self.api_key or league_code not in SPORT_KEYS:
            return []
        if league_code in self._cache and time.monotonic() - self._cache_time.get(league_code, 0) < 300:
            return self._cache[league_code]
        params = {
            "apiKey": self.api_key,
            "regions": "uk,eu",
            "markets": "h2h,totals",
            "oddsFormat": "decimal",
            "dateFormat": "iso",
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    f"{self.base_url}/sports/{SPORT_KEYS[league_code]}/odds",
                    params=params,
                )
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError):
            # Cache an empty result for this process so a bad key/rate limit
            # does not trigger the same failing request for every fixture.
            self._cache[league_code] = []
            self._cache_time[league_code] = time.monotonic()
            return []
        self._cache[league_code] = data if isinstance(data, list) else []
        self._cache_time[league_code] = time.monotonic()
        return self._cache[league_code]

    async def btts_event_odds(self, league_code: str, event_id: str) -> dict:
        """Fetch BTTS through the per-event endpoint (an additional market in API v4)."""
        if not self.api_key or league_code not in SPORT_KEYS:
            return {}
        params = {
            "apiKey": self.api_key,
            "regions": "uk",
            "markets": "btts",
            "oddsFormat": "decimal",
            "dateFormat": "iso",
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(
                    f"{self.base_url}/sports/{SPORT_KEYS[league_code]}/events/{event_id}/odds",
                    params=params,
                )
                response.raise_for_status()
                event = response.json()
        except (httpx.HTTPError, ValueError):
            return {}
        values = []
        for bookmaker in event.get("bookmakers", []):
            market = next((m for m in bookmaker.get("markets", []) if m.get("key") == "btts"), None)
            if not market:
                continue
            outcomes = market.get("outcomes", [])
            yes = next((o for o in outcomes if str(o.get("name", "")).lower() == "yes"), None)
            no = next((o for o in outcomes if str(o.get("name", "")).lower() == "no"), None)
            if yes and no and float(yes.get("price", 0)) > 1 and float(no.get("price", 0)) > 1:
                implied_yes = 1 / float(yes["price"])
                implied_no = 1 / float(no["price"])
                consensus = implied_yes / (implied_yes + implied_no)
                values.append((float(yes["price"]), bookmaker.get("title", "Bookmaker"), consensus))
        if not values:
            return {}
        best = max(values, key=lambda item: item[0])
        return {
            "best_odds": round(best[0], 2),
            "best_bookmaker": best[1],
            "odds_consensus_probability": round(sum(v[2] for v in values) / len(values), 4),
            "bookmaker_count": len(values),
            "odds_source": "The Odds API",
        }

    async def enrich_fixture(self, fixture) -> dict:
        if not self.api_key:
            return {}
        try:
            events = await self.events_for_league(fixture.league.id)
        except (httpx.HTTPError, ValueError):
            return {}
        event = next((item for item in events if _event_matches(item, fixture)), None)
        if not event:
            return {}

        markets: dict[str, list[tuple[float, str, float | None]]] = {
            "BTTS_YES": [], "OVER_25": [], "HOME_WIN": [], "AWAY_WIN": []
        }
        for bookmaker in event.get("bookmakers", []):
            bookmaker_name = bookmaker.get("title", "Bookmaker")
            for market in bookmaker.get("markets", []):
                key = market.get("key")
                outcomes = market.get("outcomes", [])
                if key == "btts":
                    yes = next((o for o in outcomes if str(o.get("name", "")).lower() == "yes"), None)
                    no = next((o for o in outcomes if str(o.get("name", "")).lower() == "no"), None)
                    if yes and no and yes.get("price", 0) > 1 and no.get("price", 0) > 1:
                        implied_yes = 1 / float(yes["price"])
                        implied_no = 1 / float(no["price"])
                        consensus = implied_yes / (implied_yes + implied_no)
                        markets["BTTS_YES"].append((float(yes["price"]), bookmaker_name, consensus))
                elif key == "totals":
                    over = next((o for o in outcomes if str(o.get("name", "")).lower() == "over" and float(o.get("point", 0)) == 2.5), None)
                    under = next((o for o in outcomes if str(o.get("name", "")).lower() == "under" and float(o.get("point", 0)) == 2.5), None)
                    if over and under and over.get("price", 0) > 1 and under.get("price", 0) > 1:
                        implied_over = 1 / float(over["price"])
                        implied_under = 1 / float(under["price"])
                        consensus = implied_over / (implied_over + implied_under)
                        markets["OVER_25"].append((float(over["price"]), bookmaker_name, consensus))
                elif key == "h2h":
                    home_outcome = next((o for o in outcomes if _norm(o.get("name", "")) == _norm(fixture.home_team.name)), None)
                    away_outcome = next((o for o in outcomes if _norm(o.get("name", "")) == _norm(fixture.away_team.name)), None)
                    if home_outcome and float(home_outcome.get("price", 0)) > 1:
                        markets["HOME_WIN"].append((float(home_outcome["price"]), bookmaker_name, None))
                    if away_outcome and float(away_outcome.get("price", 0)) > 1:
                        markets["AWAY_WIN"].append((float(away_outcome["price"]), bookmaker_name, None))

        result = {}
        # Featured totals market is available on the bulk odds endpoint.
        values = markets["OVER_25"]
        if values:
            best = max(values, key=lambda item: item[0])
            result["OVER_25"] = {
                "best_odds": round(best[0], 2),
                "best_bookmaker": best[1],
                "odds_consensus_probability": round(sum(v[2] for v in values) / len(values), 4),
                "bookmaker_count": len(values),
                "odds_source": "The Odds API",
            }
        # Real 1X2 winner prices from the bookmaker h2h market.
        for key in ("HOME_WIN", "AWAY_WIN"):
            values = markets[key]
            if values:
                best = max(values, key=lambda item: item[0])
                result[key] = {
                    "best_odds": round(best[0], 2),
                    "best_bookmaker": best[1],
                    "bookmaker_count": len(values),
                    "odds_source": "The Odds API",
                }
        # BTTS is an additional market in v4 and must be fetched per event.
        btts = await self.btts_event_odds(fixture.league.id, event.get("id", ""))
        if btts:
            result["BTTS_YES"] = btts
        return result


odds_client = OddsAPIClient()
