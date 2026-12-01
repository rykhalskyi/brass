"""Config-driven generic agent (`kind: generic`)."""

from typing import Any, cast

from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import ChatCompletionChunk, ChatCompletionMessageParam

from ..config import get_settings
from ..services.langfuse import resolve_prompt
from .registry import AgentCard


class GenericAgent:
    def __init__(self, card: AgentCard, client: AsyncOpenAI) -> None:
        self.card = card
        self._client = client
        self._system_prompt = resolve_prompt(card)

    def _model(self) -> str:
        return self.card.model.name or get_settings().default_model

    def _chat_messages(
        self, messages: list[dict[str, Any]]
    ) -> list[ChatCompletionMessageParam]:
        base = cast(list[ChatCompletionMessageParam], list(messages))
        if self._system_prompt:
            return [{"role": "system", "content": self._system_prompt}, *base]
        return base

    async def run(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        response = await self._client.chat.completions.create(
            model=self._model(),
            messages=self._chat_messages(messages),
        )
        output = response.choices[0].message.content or ""
        return {
            "agent_id": self.card.id,
            "output": output,
            "status": "ok",
            "usage": response.usage.model_dump() if response.usage else {},
        }

    async def astream(self, messages: list[dict[str, Any]]):
        async for chunk in self.astream_chunks(messages):
            choices = chunk.get("choices") or []
            if choices and choices[0].get("delta", {}).get("content"):
                yield choices[0]["delta"]["content"]

    async def astream_chunks(self, messages: list[dict[str, Any]]):
        """Yield raw OpenAI chunk dicts (forwarded unchanged over SSE, D-14)."""
        stream = cast(
            AsyncStream[ChatCompletionChunk],
            await self._client.chat.completions.create(
                model=self._model(),
                messages=self._chat_messages(messages),
                stream=True,
            ),
        )
        async for chunk in stream:
            yield chunk.model_dump()
