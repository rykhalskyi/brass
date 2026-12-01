"""LiteLLM model gateway client (OpenAI-compatible).

Brass references LiteLLM model aliases; it never talks to providers directly.
"""

from openai import AsyncOpenAI

from ..config import get_settings


def make_client() -> AsyncOpenAI:
    settings = get_settings()
    return AsyncOpenAI(base_url=settings.litellm_base_url, api_key=settings.litellm_api_key)
