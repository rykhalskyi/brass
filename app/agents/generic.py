"""Config-driven generic agent (`kind: generic`)."""

from typing import Any, cast

from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import ChatCompletionChunk, ChatCompletionMessageParam

from ..config import get_settings
from ..services.langfuse import resolve_prompt
from ..services.tracing import generation, span
from .registry import AgentCard
from .resolver import ResourceBundle


def _usage_details(usage: Any) -> dict[str, int] | None:
    if not usage:
        return None
    return {
        "input": getattr(usage, "prompt_tokens", 0),
        "output": getattr(usage, "completion_tokens", 0),
    }


class GenericAgent:
    def __init__(
        self,
        card: AgentCard,
        client: AsyncOpenAI,
        bundle: ResourceBundle | None = None,
    ) -> None:
        self.card = card
        self._client = client
        self.bundle = bundle
        if bundle is not None:
            self._system_prompt = bundle.prompt
            return
        with span(
            "prompt.resolve",
            metadata={
                "provider": card.prompt.provider,
                "name": card.prompt.name or card.id,
                "label": card.prompt.label,
            },
        ) as prompt_span:
            self._system_prompt = resolve_prompt(card)
            prompt_span.update(metadata={"length": len(self._system_prompt)})

    def _model(self) -> str:
        if self.bundle is not None:
            return self.bundle.model
        return self.card.model.name or get_settings().default_model

    def _chat_messages(self, messages: list[dict[str, Any]]) -> list[ChatCompletionMessageParam]:
        base = cast(list[ChatCompletionMessageParam], list(messages))
        if self._system_prompt:
            return [{"role": "system", "content": self._system_prompt}, *base]
        return base

    async def run(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        chat_messages = self._chat_messages(messages)
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            response = await self._client.chat.completions.create(
                model=self._model(),
                messages=chat_messages,
            )
            output = response.choices[0].message.content or ""
            generation_span.update(output=output, usage_details=_usage_details(response.usage))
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
        chat_messages = self._chat_messages(messages)
        parts: list[str] = []
        usage: dict[str, Any] | None = None
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            stream = cast(
                AsyncStream[ChatCompletionChunk],
                await self._client.chat.completions.create(
                    model=self._model(),
                    messages=chat_messages,
                    stream=True,
                    stream_options={"include_usage": True},
                ),
            )
            try:
                async for chunk in stream:
                    data = chunk.model_dump()
                    choices = data.get("choices") or []
                    content = (choices[0].get("delta") or {}).get("content") if choices else None
                    if content:
                        parts.append(content)
                    if data.get("usage"):
                        usage = data["usage"]
                    yield data
            finally:
                # Tear down the upstream stream promptly on cancellation (timeout).
                close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
                if close is not None:
                    await close()
            generation_span.update(
                output="".join(parts),
                usage_details=(
                    {
                        "input": usage.get("prompt_tokens", 0),
                        "output": usage.get("completion_tokens", 0),
                    }
                    if usage
                    else None
                ),
            )
