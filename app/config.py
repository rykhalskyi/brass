from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Application configuration, loaded from env / .env (see .env.example)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Services
    litellm_base_url: str = "http://localhost:4000/v1"
    litellm_api_key: str = "sk-litellm"

    # Persistence (PostgreSQL via CloudNativePG). When unset, the graph uses
    # an in-memory checkpointer so local dev and tests need no database.
    database_url: str | None = None

    langfuse_base_url: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None

    # Paths
    agents_dir: Path = BASE_DIR / "config" / "agents"
    prompts_dir: Path = BASE_DIR / "config" / "prompts"

    # Defaults
    default_model: str = "llama3.2-3b-cpp"

    @property
    def langfuse_enabled(self) -> bool:
        return bool(
            self.langfuse_public_key and self.langfuse_secret_key and self.langfuse_base_url
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
