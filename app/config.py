from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class RoutingSettings(BaseSettings):
    """Phase-A routing knobs (D-20, D-22). Phase B adds the decision-policy knobs.

    ``enabled`` is a boot gate for building the embeddings index/router in DB mode;
    disabling takes effect on the next request, re-enabling requires a restart.
    """

    model_config = SettingsConfigDict(env_file=".env", env_prefix="ROUTING_", extra="ignore")

    enabled: bool = False  # rollout gate; flip on once embedding-default is verified
    embedding_model: str = "embedding-default"
    embedding_dim: int = 1024
    document_prefix: str = ""  # bge-m3 needs no prefix
    query_prefix: str = ""

    k: int = 3  # candidates to consider (top-1 accepted)
    sim_threshold: float = 0.35  # Tier-1 accept / fallthrough
    abs_min: float = 0.5  # multi-agent workflow confidence floor (D-21)


class Settings(BaseSettings):
    """Application configuration, loaded from env / .env (see .env.example)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Services
    litellm_base_url: str = "http://localhost:4000/v1"
    litellm_api_key: str = "sk-litellm"

    # Persistence (PostgreSQL via CloudNativePG). When unset, the graph uses
    # an in-memory checkpointer so local dev and tests need no database.
    database_url: str | None = None
    registry_backend: Literal["yaml", "postgres"] = "yaml"

    langfuse_base_url: str | None = None
    # Browser-reachable Langfuse origin for trace links; falls back to
    # langfuse_base_url when unset. In-cluster base URLs (svc.cluster.local)
    # are not reachable from the user's browser.
    langfuse_public_url: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None

    # Request auth/authz (Phase 4.5, D-13/D-28)
    brass_auth_enabled: bool = False
    brass_api_token: str | None = None
    brass_api_tokens: str | None = None
    brass_forwarded_identity_clients: str | None = None
    brass_admin_tokens: SecretStr | None = None
    approval_backend: str = "durable"
    approval_ttl_seconds: int = 600
    approval_inline_buttons: bool = True
    approval_fallback_link: bool = True
    approval_html_enabled: bool = True
    approval_public_url: str = "http://localhost:8000"
    approval_encryption_key: str | None = None
    approval_url: str | None = None
    approval_token: str | None = None

    # Paths
    config_dir: Path = BASE_DIR / "config"
    security_policy_file: Path = BASE_DIR / "config" / "security.yaml"
    agents_dir: Path = BASE_DIR / "config" / "agents"
    workflows_dir: Path = BASE_DIR / "config" / "workflows"
    prompts_dir: Path = BASE_DIR / "config" / "prompts"
    scripts_dir: Path = BASE_DIR / "config" / "scripts"
    registries_dir: Path = BASE_DIR / "config" / "registries"
    sandbox_config_file: Path = BASE_DIR / "config" / "sandbox.yaml"

    # Sandbox overrides for Kubernetes deployments (config/sandbox.yaml defaults).
    sandbox_backend: str | None = None
    sandbox_allow_local_backend: bool | None = None
    sandbox_namespace: str | None = None
    sandbox_image: str | None = None
    sandbox_runner_port: int | None = None
    sandbox_startup_timeout_seconds: int | None = None

    # Streaming progress messages (persistent chat lines alongside live status)
    progress_messages: bool = True

    # Capsule diagnostics: rejected planner output may contain repository source
    # code or unintended model output, so keep it out of workflow results unless
    # explicitly enabled for debugging.
    capsule_debug_raw_output: bool = False
    capsule_raw_output_chars: int = 4000

    # Defaults
    default_model: str = "llama3.2-3b-cpp"

    routing: RoutingSettings = Field(default_factory=RoutingSettings)

    @property
    def langfuse_enabled(self) -> bool:
        return bool(
            self.langfuse_public_key and self.langfuse_secret_key and self.langfuse_base_url
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
