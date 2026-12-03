from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    football_data_key: str = ""
    groq_api_key: str = ""
    odds_api_key: str = ""
    rapidapi_key: str = ""
    sofascore_rapidapi_host: str = "sofascore.p.rapidapi.com"
    current_season: int = 2026

    # Competiciones disponibles en football-data.org.
    SUPPORTED_LEAGUES: dict[str, str] = {
        "PL": "Premier League",
        "PD": "La Liga",
        "BL1": "Bundesliga",
        "SA": "Serie A",
        "FL1": "Ligue 1",
    }

    FOOTBALL_DATA_BASE_URL: str = "https://api.football-data.org/v4"
    ODDS_API_BASE_URL: str = "https://api.the-odds-api.com/v4"


# Shared application settings instance imported by the API clients and routers.
settings = Settings()
