"""RapidAPI Sofascore provider.

This is an optional secondary source. It never fabricates missing match data
and reports provider errors without exposing API credentials.
"""
from datetime import date
import httpx

from app.config import settings


class SofaScoreRapidAPIClient:
    def __init__(self):
        self.base_url = f"https://{settings.sofascore_rapidapi_host.strip()}"
        self.api_key = settings.rapidapi_key.strip()

    @property
    def configured(self) -> bool:
        return bool(self.api_key and settings.sofascore_rapidapi_host.strip())

    def _headers(self) -> dict[str, str]:
        return {
            "x-rapidapi-host": settings.sofascore_rapidapi_host.strip(),
            "x-rapidapi-key": self.api_key,
        }

    async def _get(self, path: str, params: dict | None = None) -> dict:
        if not self.configured:
            raise RuntimeError("RapidAPI no está configurada en el servidor.")
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(
                f"{self.base_url}/{path.lstrip('/')}",
                headers=self._headers(),
                params=params or {},
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Respuesta inesperada de Sofascore.")
            return payload

    async def search(self, query: str, search_type: str = "all", page: int = 0) -> dict:
        return await self._get(
            "search", {"q": query, "type": search_type, "page": page}
        )

    async def fixtures_by_date(self, target_date: date) -> dict:
        return await self._get(
            "api/v1/events/schedule/date",
            {"sport_id": 1, "date": target_date.isoformat()},
        )

    async def event_details(self, event_id: int) -> dict:
        return await self._get("api/v1/events/data", {"event_id": event_id})

    async def event_statistics(self, event_id: int) -> dict:
        return await self._get("api/v1/events/statistics", {"event_id": event_id})

    async def event_lineups(self, event_id: int) -> dict:
        return await self._get("api/v1/events/lineups", {"event_id": event_id})

    async def event_h2h(self, event_id: int) -> dict:
        return await self._get("api/v1/events/h2h-stats", {"event_id": event_id})

    async def event_shotmap(self, event_id: int) -> dict:
        return await self._get("api/v1/events/shotmap", {"event_id": event_id})


sofascore_client = SofaScoreRapidAPIClient()
