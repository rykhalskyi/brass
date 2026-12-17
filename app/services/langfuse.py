"""Langfuse prompt resolution with a local-file fallback (D-12).

Langfuse failure must never fail the request: fall back to a local prompt file,
then to a generated default.
"""

from pathlib import Path

from ..agents.registry import AgentCard
from ..config import get_settings
from .prompts import PromptRegistry
from .tracing import get_tracing_client


def _from_langfuse(card: AgentCard) -> str | None:
    if card.prompt.provider != "langfuse":
        return None
    client = get_tracing_client()
    if client is None:
        return None
    try:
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


def resolve_prompt(card: AgentCard, prompts: PromptRegistry | None = None) -> str:
    settings = get_settings()
    from_langfuse = _from_langfuse(card)
    if from_langfuse:
        return from_langfuse
    if prompts is not None:
        from_store = prompts.resolve(card)
        if from_store:
            return from_store
    from_file = _from_file(card, settings.prompts_dir)
    if from_file:
        return from_file
    return f"You are {card.name}. {card.description}".strip()
