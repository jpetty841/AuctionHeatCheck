from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Marketcheck
    marketcheck_api_key: str
    marketcheck_base_url: str = "https://mc-api.marketcheck.com/v2"
    marketcheck_timeout_seconds: int = 15
    marketcheck_max_retries: int = 3

    # Azure Storage
    azure_storage_connection_string: str = ""
    blob_container_runlists: str = "manheim-runlists"
    blob_container_raw_responses: str = "marketcheck-responses"

    # Cosmos DB
    cosmos_endpoint: str = ""
    cosmos_key: str = ""
    cosmos_database: str = "manheim_heat"
    cosmos_container_scores: str = "vehicle_scores"

    # Geography
    nashville_zip: str = "37201"
    nashville_radius_miles: int = 100

    # Scoring thresholds
    supply_hot_threshold_days: int = 25
    supply_cold_threshold_days: int = 60
    lot_age_hot_days: int = 14
    lot_age_cold_days: int = 45

    # Cache
    score_cache_ttl_hours: int = 12

    # Runtime
    log_level: str = "INFO"
    environment: str = "development"


@lru_cache
def get_settings() -> Settings:
    return Settings()
