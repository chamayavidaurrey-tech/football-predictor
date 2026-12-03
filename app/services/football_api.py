import asyncio
import time
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import httpx
from app.config import settings
from app.models.schemas import (
    Fixture,
    TeamInfo,
    LeagueInfo,
    TeamStats,
    RecentMatch,
    H2HMatch,
)

LEAGUE_COUNTRIES = {
    "PL": "England",
    "PD": "Spain",
    "BL1": "Germany",
    "SA": "Italy",
    "FL1": "France",
}


class FootballAPIClient:
    def __init__(self):
        self._headers = {"X-Auth-Token": settings.football_data_key}
        self._base_url = settings.FOOTBALL_DATA_BASE_URL
        self._standings_cache: dict[str, dict] = {}
        self._standings_locks: dict[str, asyncio.Lock] = {}
        self._date_fixtures_cache: dict[str, list[Fixture]] = {}
        self._recent_matches_cache: dict[int, list[RecentMatch]] = {}
        # Serialize requests with a minimum interval to stay under 10 req/min free plan
        self._request_lock = asyncio.Lock()
        self._last_request_at: float = 0.0
        self._min_interval: float = 7.0  # ~8.5 req/min, safely under the 10/min limit

    async def _get(self, endpoint: str, params: dict | None = None) -> dict:
        async with self._request_lock:
            gap = time.monotonic() - self._last_request_at
            if gap < self._min_interval:
                await asyncio.sleep(self._min_interval - gap)
            self._last_request_at = time.monotonic()

            async with httpx.AsyncClient(timeout=30.0) as client:
                for attempt in range(4):
                    response = await client.get(
                        f"{self._base_url}/{endpoint}",
                        headers=self._headers,
                        params=params or {},
                    )
                    if response.status_code == 429:
                        # Exponential backoff: 15s, 30s, 60s, 120s
                        await asyncio.sleep(15 * (2 ** attempt))
                        continue
                    response.raise_for_status()
                    return response.json()
                response.raise_for_status()
                return response.json()

    def _parse_fixture(self, item: dict, competition_code: str) -> Fixture:
        comp = item.get("competition", {})
        home = item["homeTeam"]
        away = item["awayTeam"]
        return Fixture(
            id=item["id"],
            date=item["utcDate"],
            home_team=TeamInfo(
                id=home["id"],
                name=home.get("name") or home.get("shortName", ""),
                logo=home.get("crest", ""),
            ),
            away_team=TeamInfo(
                id=away["id"],
                name=away.get("name") or away.get("shortName", ""),
                logo=away.get("crest", ""),
            ),
            league=LeagueInfo(
                id=competition_code,
                name=comp.get("name", settings.SUPPORTED_LEAGUES.get(competition_code, "")),
                country=LEAGUE_COUNTRIES.get(competition_code) or comp.get("area", {}).get("name", ""),
                logo=comp.get("emblem", ""),
            ),
            venue=item.get("venue"),
            status=item.get("status"),
            score=(str(item.get("score", {}).get("fullTime", {}).get("home")) + "-" + str(item.get("score", {}).get("fullTime", {}).get("away")) if item.get("score", {}).get("fullTime", {}).get("home") is not None and item.get("score", {}).get("fullTime", {}).get("away") is not None else None),
        )

    async def get_fixtures(self, competition_code: str, next_n: int = 5) -> list[Fixture]:
        data = await self._get(
            f"competitions/{competition_code}/matches",
            {"season": settings.current_season},
        )
        now = datetime.now(timezone.utc)
        upcoming = [
            m for m in data.get("matches", [])
            if m.get("status") in ("SCHEDULED", "TIMED")
            and datetime.fromisoformat(m["utcDate"].replace("Z", "+00:00")) >= now
        ][:next_n]
        return [self._parse_fixture(m, competition_code) for m in upcoming]

    async def get_fixtures_for_date(self, competition_code: str, target_date: date) -> list[Fixture]:
        """Fetch fixtures for one calendar date, rather than truncating the season schedule."""
        day = target_date.isoformat()
        data = await self._get(
            f"competitions/{competition_code}/matches",
            {"dateFrom": day, "dateTo": day, "season": settings.current_season},
        )
        return [
            self._parse_fixture(item, competition_code)
            for item in data.get("matches", [])
            if item.get("status") in ("SCHEDULED", "TIMED")
        ]

    async def get_fixtures_for_leagues_date(
        self, competition_codes: list[str], target_date: date
    ) -> list[Fixture]:
        """Fetch all competitions for one date in one API request, then filter locally."""
        cache_key = f"{target_date.isoformat()}:{','.join(sorted(competition_codes))}"
        if cache_key in self._date_fixtures_cache:
            return self._date_fixtures_cache[cache_key]
        # Peru is UTC-5: query through the next UTC calendar date, then
        # filter by the exact America/Lima date to avoid losing late-night games.
        day = target_date.isoformat()
        end_day = (target_date + timedelta(days=1)).isoformat()
        data = await self._get(
            "matches",
            {"dateFrom": day, "dateTo": end_day, "competitions": ",".join(competition_codes)},
        )
        wanted = set(competition_codes)
        lima = ZoneInfo("America/Lima")
        fixtures = []
        for item in data.get("matches", []):
            code = item.get("competition", {}).get("code")
            if code not in wanted or item.get("status") not in ("SCHEDULED", "TIMED"):
                continue
            fixture = self._parse_fixture(item, code)
            if fixture.date.astimezone(lima).date() == target_date:
                fixtures.append(fixture)
        self._date_fixtures_cache[cache_key] = fixtures
        return fixtures


    async def get_goal_fixtures_for_date(self, competition_codes: list[str] | None, target_date: date) -> list[Fixture]:
        """Return fixtures from every competition exposed to this API token."""
        cache_key = f"goal:all:{target_date.isoformat()}"
        if cache_key in self._date_fixtures_cache:
            return self._date_fixtures_cache[cache_key]

        # Peru-local day spans 05:00 UTC to 05:00 UTC the following day.
        # Query a wide UTC window, then filter the exact America/Lima date.
        day = target_date.isoformat()
        end_day = (target_date + timedelta(days=2)).isoformat()
        data = await self._get("matches", {"dateFrom": day, "dateTo": end_day, "limit": 500})
        lima = ZoneInfo("America/Lima")
        fixtures = []
        allowed_statuses = ("SCHEDULED", "TIMED", "IN_PLAY", "PAUSED", "FINISHED", "AWARDED")
        for item in data.get("matches", []):
            competition = item.get("competition") or {}
            code = competition.get("code")
            if not code or item.get("status") not in allowed_statuses:
                continue
            fixture = self._parse_fixture(item, code)
            if fixture.date.astimezone(lima).date() == target_date:
                fixtures.append(fixture)

        fixtures.sort(key=lambda fixture: fixture.date)
        self._date_fixtures_cache[cache_key] = fixtures
        return fixtures

    async def get_fixture_by_id(self, fixture_id: int) -> Fixture | None:
        data = await self._get(f"matches/{fixture_id}")
        if not data:
            return None
        comp_code = data.get("competition", {}).get("code", "")
        return self._parse_fixture(data, comp_code)

    async def _get_standings(self, competition_code: str) -> dict:
        """Return TOTAL, HOME and AWAY standings, avoiding duplicate concurrent fetches."""
        if competition_code in self._standings_cache:
            return self._standings_cache[competition_code]
        lock = self._standings_locks.setdefault(competition_code, asyncio.Lock())
        async with lock:
            if competition_code in self._standings_cache:
                return self._standings_cache[competition_code]
            data = await self._get(f"competitions/{competition_code}/standings")
            result: dict[str, dict[int, dict]] = {"TOTAL": {}, "HOME": {}, "AWAY": {}}
            for standing in data.get("standings", []):
                stype = standing.get("type", "TOTAL")
                if stype not in result:
                    continue
                for row in standing.get("table", []):
                    team_id = row["team"]["id"]
                    result[stype][team_id] = row
            self._standings_cache[competition_code] = result
            return result

    async def get_team_statistics(
        self, team_id: int, competition_code: str, is_home: bool, include_recent: bool = True
    ) -> TeamStats:
        standings = await self._get_standings(competition_code)
        total = standings["TOTAL"].get(team_id, {})
        home_s = standings["HOME"].get(team_id, {})
        away_s = standings["AWAY"].get(team_id, {})

        played = total.get("playedGames") or 0
        played_home = home_s.get("playedGames") or 0
        played_away = away_s.get("playedGames") or 0

        def average(row: dict, field: str, games: int):
            # Missing sample is unknown, never silently converted to 0 goals/game.
            if games <= 0 or row.get(field) is None:
                return None
            return round(row[field] / games, 2)

        # form ex: "W,W,D,L,W" → "WWDLW"
        raw_form = total.get("form") or ""
        form = raw_form.replace(",", "")[-5:]

        recent = await self._get_recent_matches(team_id) if include_recent else []

        return TeamStats(
            team_id=team_id,
            team_name=total.get("team", {}).get("name", ""),
            form=form,
            goals_scored_avg=average(total, "goalsFor", played),
            goals_conceded_avg=average(total, "goalsAgainst", played),
            home_goals_scored_avg=average(home_s, "goalsFor", played_home),
            home_goals_conceded_avg=average(home_s, "goalsAgainst", played_home),
            away_goals_scored_avg=average(away_s, "goalsFor", played_away),
            away_goals_conceded_avg=average(away_s, "goalsAgainst", played_away),
            wins=total.get("won", 0),
            draws=total.get("draw", 0),
            losses=total.get("lost", 0),
            recent_matches=recent,
            played_games=played or None,
            home_played_games=played_home or None,
            away_played_games=played_away or None,
        )

    async def _get_recent_matches(self, team_id: int) -> list[RecentMatch]:
        if team_id in self._recent_matches_cache:
            return self._recent_matches_cache[team_id]

        data = await self._get(
            f"teams/{team_id}/matches",
            {"status": "FINISHED", "limit": 5},
        )
        matches = []
        for item in data.get("matches", []):
            score = item.get("score", {}).get("fullTime", {})
            home_goals = score.get("home")
            away_goals = score.get("away")
            # Ignore incomplete scores instead of recording a false 0-0.
            if home_goals is None or away_goals is None:
                continue
            is_home_team = item["homeTeam"]["id"] == team_id

            if is_home_team:
                result = "W" if home_goals > away_goals else ("D" if home_goals == away_goals else "L")
            else:
                result = "W" if away_goals > home_goals else ("D" if away_goals == home_goals else "L")

            matches.append(
                RecentMatch(
                    date=item["utcDate"][:10],
                    home_team=item["homeTeam"].get("name", ""),
                    away_team=item["awayTeam"].get("name", ""),
                    home_goals=home_goals,
                    away_goals=away_goals,
                    result=result,
                )
            )
        self._recent_matches_cache[team_id] = matches
        return matches

    async def get_h2h(self, fixture_id: int, limit: int = 5) -> list[H2HMatch]:
        data = await self._get(f"matches/{fixture_id}/head2head", {"limit": limit})
        matches = []
        for item in data.get("matches", []):
            score = item.get("score", {}).get("fullTime", {})
            if score.get("home") is None or score.get("away") is None:
                continue
            matches.append(
                H2HMatch(
                    date=item["utcDate"][:10],
                    home_team=item["homeTeam"].get("name", ""),
                    away_team=item["awayTeam"].get("name", ""),
                    home_goals=score["home"],
                    away_goals=score["away"],
                )
            )
        return matches
