"""Langfuse prompt resolution with a local-file fallback (D-12).

Langfuse failure must never fail the request: fall back to a local prompt file,
then to a generated default.
"""

from pathlib import Path

from ..agents.registry import AgentCard
from ..config import get_settings


def _from_langfuse(card: AgentCard) -> str | None:
    settings = get_settings()
    if card.prompt.provider != "langfuse" or not settings.langfuse_enabled:
        return None
    try:
        from langfuse import Langfuse

        client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_base_url,
        )
        name = card.prompt.name or card.id
        prompt = client.get_prompt(name, label=card.prompt.label)
        text = getattr(prompt, "prompt", prompt)
        return text if isinstance(text, str) else None
    except Exception:
        return None


def _from_file(card: AgentCard, prompts_dir: Path) -> str | None:
    path = Path(prompts_dir) / f"{card.id}.md"
    if path.exists():
        return path.read_text()
    return None


def resolve_prompt(card: AgentCard) -> str:
    settings = get_settings()
    return (
        _from_langfuse(card)
        or _from_file(card, settings.prompts_dir)
        or f"You are {card.name}. {card.description}".strip()
    )
