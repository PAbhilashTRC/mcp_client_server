from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache

from dotenv import load_dotenv


load_dotenv()


PLACEHOLDER_AZURE_OPENAI_ENDPOINTS = {
    "https://your-resource.openai.azure.com",
    "https://your-resource.openai.azure.com/",
}


def _as_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return int(value)


def _as_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return float(value)


def _as_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_name: str
    app_host: str
    app_port: int
    log_level: str
    azure_openai_api_key: str
    azure_openai_endpoint: str
    azure_openai_deployment: str
    azure_openai_api_version: str
    esri_feature_server_url: str
    esri_portal_url: str | None
    esri_portal_username: str | None
    esri_portal_password: str | None
    esri_portal_referer: str
    esri_portal_token_expiration: int  # in minutes
    esri_geocode_url: str
    default_result_record_count: int
    max_features_for_answer: int
    query_timeout_seconds: int
    agent_max_tool_rounds: int
    llm_temperature: float
    openai_verify_ssl: bool
    openai_ca_bundle: str | None
    mcp_config_path: str = os.getenv("MCP_CONFIG", "app/mcp_client/mcp_config.json")

    @property
    def use_azure_openai(self) -> bool:
        return bool(
            self.azure_openai_endpoint
            and self.azure_openai_endpoint not in PLACEHOLDER_AZURE_OPENAI_ENDPOINTS
        )

    @property
    def portal_token_enabled(self) -> bool:
        return bool(
            self.esri_portal_url
            and self.esri_portal_username
            and self.esri_portal_password
        )

    def validate_required(self) -> None:
        missing = []
        if not self.azure_openai_api_key:
            missing.append("AZURE_OPENAI_API_KEY")
        if not self.azure_openai_deployment:
            missing.append("AZURE_OPENAI_DEPLOYMENT")
        if not self.azure_openai_api_version:
            missing.append("AZURE_OPENAI_API_VERSION")
        if not self.esri_feature_server_url:
            missing.append("ESRI_FEATURE_SERVER_URL")

        if missing:
            joined = ", ".join(missing)
            raise ValueError(f"Missing required environment variables: {joined}")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings(
        app_name=os.getenv("APP_NAME", "ESRI Agentic Query Service"),
        app_host=os.getenv("APP_HOST", "0.0.0.0"),
        app_port=_as_int("APP_PORT", 8000),
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        azure_openai_api_key=os.getenv("AZURE_OPENAI_API_KEY", ""),
        azure_openai_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT", "").rstrip("/"),
        azure_openai_deployment=os.getenv("AZURE_OPENAI_DEPLOYMENT", ""),
        azure_openai_api_version=os.getenv(
            "AZURE_OPENAI_API_VERSION",
            "2024-12-01-preview",
        ),
        esri_feature_server_url=os.getenv("ESRI_FEATURE_SERVER_URL", "").rstrip("/"),
        esri_portal_url=(os.getenv("ESRI_PORTAL_URL") or "").rstrip("/") or None,
        esri_portal_username=os.getenv("ESRI_PORTAL_USERNAME") or None,
        esri_portal_password=os.getenv("ESRI_PORTAL_PASSWORD") or None,
        esri_portal_referer=os.getenv("ESRI_PORTAL_REFERER", "http://localhost:8000"),
        esri_portal_token_expiration=_as_int("ESRI_PORTAL_TOKEN_EXPIRATION", 1440),  # in minutes
        esri_geocode_url=os.getenv(
            "ESRI_GEOCODE_URL",
            "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates",
        ).rstrip("/"),
        default_result_record_count=_as_int("DEFAULT_RESULT_RECORD_COUNT", 25),
        max_features_for_answer=_as_int("MAX_FEATURES_FOR_ANSWER", 10),
        query_timeout_seconds=_as_int("QUERY_TIMEOUT_SECONDS", 30),
        agent_max_tool_rounds=_as_int("AGENT_MAX_TOOL_ROUNDS", 4),
        llm_temperature=_as_float("LLM_TEMPERATURE", 0.0),
        openai_verify_ssl=_as_bool("OPENAI_VERIFY_SSL", True),
        openai_ca_bundle=os.getenv("OPENAI_CA_BUNDLE") or None,
    )
    settings.validate_required()
    return settings
