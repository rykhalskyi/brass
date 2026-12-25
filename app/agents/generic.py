"""Config-driven generic agent (`kind: generic`).

Agents with MCP resources or skills run a bounded tool loop: discover tools,
let the model call them (skills load through the local `brass__load_skill` tool),
feed results back, and stream the final answer. Agents with neither keep the
previous single-call behaviour.
"""

import copy
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from types import SimpleNamespace
from typing import Any, Literal, cast

from openai import AsyncOpenAI, AsyncStream
from openai.types.chat import (
    ChatCompletionChunk,
    ChatCompletionFunctionToolParam,
    ChatCompletionMessageParam,
)

from ..config import get_settings
from ..persistence.approvals import ApprovalConflict
from ..registries.mcp_registry import McpServer
from ..registries.skill_registry import Skill
from ..security.approval import ApprovalDecision, ApprovalPending, Approver, maybe_request
from ..security.context import UserContext
from ..security.policy import Authorizer
from ..services.audit import audit_tool_call, sanitize_text
from ..services.citations import (
    MAX_CITATIONS,
    MAX_CITATIONS_PER_RESULT,
    Citation,
    attach_sources,
    citation_from_dict,
    citations_requested,
    format_sources_footer,
)
from ..services.langfuse import resolve_prompt
from ..services.mcp import McpTool, McpToolResult, call_tool, list_tools_cached
from ..services.progress import (
    describe_tool_call,
    describe_tool_result,
    tool_error_detail,
)
from ..services.sandbox import (
    call_sandbox_tool,
    sandbox_mcp_tool,
    sandbox_tool_specs,
)
from ..services.tool_selection import ToolEntry, ToolSelector
from ..services.tracing import generation, span
from .registry import AgentCard
from .resolver import ResourceBundle
from .runtime import emit_event

logger = logging.getLogger(__name__)

_EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

# Skills are loaded on demand: the model sees a compact catalog and calls this
# local tool to pull a body into context only when it needs it (D-33).
_SKILL_SERVER_ID = "brass"
_SKILL_TOOL = "load_skill"
_SEARCH_TOOL = "search_tools"
_SEARCH_TOOL_NAME = f"{_SKILL_SERVER_ID}__{_SEARCH_TOOL}"
_MAX_SKILL_CHARS = 4_000
_SANDBOX_SERVER_ID = "sandbox"


def _latest_user_text(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            if parts:
                return "\n".join(parts)
        if content is not None:
            return json.dumps(content, ensure_ascii=False, default=str)
    return ""


def _usage_details(usage: Any) -> dict[str, int] | None:
    if not usage:
        return None
    if isinstance(usage, dict):
        prompt = usage.get("prompt_tokens", 0)
        completion = usage.get("completion_tokens", 0)
    else:
        prompt = getattr(usage, "prompt_tokens", 0)
        completion = getattr(usage, "completion_tokens", 0)
    return {"input": prompt, "output": completion}


def _merge_usage(total: dict[str, int], usage: Any) -> None:
    if not usage:
        return
    data = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = data.get(key)
        if isinstance(value, int):
            total[key] = total.get(key, 0) + value


@dataclass(frozen=True)
class _ToolBinding:
    tool: McpTool
    name: str  # namespaced function name exposed to the model
    server: McpServer | None = None
    handler: Callable[[dict[str, Any]], Awaitable[McpToolResult]] | None = None
    server_id: str | None = None


_TOOL_NAME_INVALID = re.compile(r"[^A-Za-z0-9_-]+")


def _skill_system_section(skills: list[Skill], tool_name: str) -> str:
    lines = [
        "## Skills",
        "You have skills available on demand. Before answering a task a skill covers, "
        f"call `{tool_name}` with the skill id to load its full instructions. "
        "Call it directly without narrating the call.",
    ]
    for skill in skills:
        description = f" — {skill.description}" if skill.description else ""
        lines.append(f"- `{skill.id}`{description}")
    return "\n".join(lines)


def _compose_system_prompt(prompt: str, skills: list[Skill], skill_tool_name: str) -> str:
    if not skills:
        return prompt
    section = _skill_system_section(skills, skill_tool_name)
    return f"{prompt}\n\n{section}" if prompt else section


def _tool_event_fields(binding: _ToolBinding) -> dict[str, Any]:
    fields: dict[str, Any] = {"tool": binding.tool.name}
    if binding.server is not None:
        fields["server"] = binding.server.id
    elif binding.server_id is not None:
        fields["server"] = binding.server_id
    return fields


def _expose_name(server_id: str, tool_name: str, used: set[str]) -> str:
    """OpenAI-safe, <=64-char, unique function name for an MCP tool."""
    raw = f"{server_id}__{tool_name}"
    safe = _TOOL_NAME_INVALID.sub("_", raw) or "tool"
    if len(safe) > 64:
        safe = f"{safe[:55]}_{hashlib.sha1(raw.encode()).hexdigest()[:8]}"
    candidate = safe
    index = 1
    while candidate in used:
        suffix = f"_{index}"
        candidate = f"{safe[: 64 - len(suffix)]}{suffix}"
        index += 1
    used.add(candidate)
    return candidate


_TEXT_TOOL_BLOCK = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)
_TEXT_TOOL_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)
_TEXT_JSON_DECODER = json.JSONDecoder(strict=False)


class _TextToolParseError(ValueError):
    """A response clearly attempted a text tool call but was malformed."""


def _tool_call_signature(tool_call: Any) -> tuple[str, str]:
    function = getattr(tool_call, "function", None)
    name = str(getattr(function, "name", "") or "")
    raw_arguments = getattr(function, "arguments", None) or "{}"
    if not isinstance(raw_arguments, str):
        return name, json.dumps(
            raw_arguments, sort_keys=True, ensure_ascii=False, default=str
        )
    try:
        parsed = json.loads(raw_arguments)
    except (TypeError, ValueError):
        return name, raw_arguments.strip()
    return name, json.dumps(parsed, sort_keys=True, ensure_ascii=False, default=str)


def _parse_text_tool_call(content: str, *, step: int) -> Any | None:
    """Parse one tool call from model text without llama.cpp tool parsing.

    Accepts the prompted ``<tool_call>...</tool_call>`` form, a fenced JSON
    block (qwen2.5-coder emits this naturally), or a bare JSON object. Returns
    ``None`` only when the content does not look like a tool call; a malformed
    attempt raises ``_TextToolParseError`` so the loop can return a tool error
    to the model instead of treating it as the final answer.
    """
    candidates: list[tuple[str, bool]] = [
        (match.group(1).strip(), True) for match in _TEXT_TOOL_BLOCK.finditer(content)
    ]
    for match in _TEXT_TOOL_FENCE.finditer(content):
        candidate = match.group(1).strip()
        if candidate.startswith("{") and '"name"' in candidate:
            candidates.append((candidate, True))
    stripped = content.strip()
    if stripped.startswith("{") and '"name"' in stripped:
        candidates.append((stripped, True))
    for candidate, explicit in candidates:
        try:
            payload, _end = _TEXT_JSON_DECODER.raw_decode(candidate.strip())
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            if explicit:
                raise _TextToolParseError(f"invalid JSON in tool call: {exc}") from exc
            continue
        if not isinstance(payload, dict):
            if explicit:
                raise _TextToolParseError("tool call must be a JSON object")
            continue
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip():
            raise _TextToolParseError("tool call must include a non-empty string name")
        arguments = payload.get("arguments", {})
        if isinstance(arguments, dict):
            raw_arguments = json.dumps(arguments, ensure_ascii=False)
        elif isinstance(arguments, str):
            raw_arguments = arguments
        else:
            raise _TextToolParseError("tool call arguments must be a JSON object")
        return SimpleNamespace(
            id=f"text-call-{step}",
            type="function",
            function=SimpleNamespace(name=name.strip(), arguments=raw_arguments),
        )
    return None


def _text_tool_parse_error_message(exc: Exception, *, truncated: bool = False) -> str:
    hint = ""
    if truncated:
        hint = " Your response was cut off by the output token limit; use a smaller tool call."
    return (
        f"Tool error: invalid tool call: {str(exc)[:200]}. "
        "Output exactly one valid <tool_call> JSON block with name and arguments. "
        f"Keep the tool call short and complete.{hint}"
    )


class GenericAgent:
    def __init__(
        self,
        card: AgentCard,
        client: AsyncOpenAI,
        bundle: ResourceBundle | None = None,
        *,
        user: UserContext | None = None,
        authorizer: Authorizer | None = None,
        approver: Approver | None = None,
        request_id: str | None = None,
        conversation_id: str | None = None,
        sandbox_id: str | None = None,
        workflow_id: str | None = None,
        node_id: str | None = None,
        resume_state: dict[str, Any] | None = None,
        progress_callback: Callable[[str, str], None] | None = None,
        tool_selector: ToolSelector | None = None,
    ) -> None:
        self.card = card
        self._client = client
        self.bundle = bundle
        self._user = user
        self._authorizer = authorizer
        self._approver = approver
        self._request_id = request_id
        self._conversation_id = conversation_id
        self._progress_callback = progress_callback
        self._tool_selector = tool_selector
        bundle_sandbox = bundle.sandbox if bundle is not None else None
        self._sandbox_id = sandbox_id or getattr(bundle_sandbox, "id", None)
        self._workflow_id = workflow_id
        self._node_id = node_id
        self._resume_state = resume_state or {}
        self._approval_cursor: dict[str, Any] | None = None
        self._tool_bindings: list[_ToolBinding] | None = None
        self._active_tool_names: set[str] = set()
        self._last_activation: tuple[str, ...] = ()
        skills = bundle.skills if bundle is not None else []
        self._skills_by_id = {skill.id: skill for skill in skills}
        self._loaded_skills: set[str] = set()
        self._citations: list[Citation] = []
        self._citation_ids: dict[tuple[str, str], Citation] = {}
        self._citations_requested = False
        self._skill_tool_name: str | None = None
        if bundle is not None:
            if skills:
                self._skill_tool_name = _expose_name(_SKILL_SERVER_ID, _SKILL_TOOL, set())
                prompt_skills = (
                    skills
                    if self._tool_authorized(_SKILL_SERVER_ID, _SKILL_TOOL)
                    else []
                )
                self._system_prompt = _compose_system_prompt(
                    bundle.prompt, prompt_skills, self._skill_tool_name
                )
            else:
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

    def _emit_progress(self, kind: str, message: str) -> None:
        callback = self._progress_callback
        if callback is None:
            return
        try:
            callback(kind, message)
        except Exception:  # noqa: BLE001 - progress is best-effort
            logger.debug("agent progress emission failed", exc_info=True)

    def _model(self) -> str:
        if self.bundle is not None:
            return self.bundle.model
        return self.card.model.name or get_settings().default_model

    def _completion_limits(self) -> dict[str, Any]:
        max_tokens = self.card.model.max_output_tokens
        return {"max_tokens": max_tokens} if max_tokens else {}

    def _fit_context(
        self,
        messages: list[Any],
        bindings: list[_ToolBinding] | None = None,
    ) -> list[Any]:
        context_tokens = self.card.model.context_tokens
        if not context_tokens:
            return messages
        output_tokens = self.card.model.max_output_tokens or min(
            1024, max(256, context_tokens // 4)
        )
        # Treat the message budget as a soft limit. Tool schemas are counted by
        # the provider (and may trigger its context fallback), not carved out of
        # the message budget: subtracting them here collapsed the budget to the
        # 1000-char floor and truncated the latest tool result.
        budget_chars = max(1000, (context_tokens - output_tokens - 100) * 4)

        truncation_marker = "\n...[truncated]"

        def content_text(message: dict[str, Any]) -> str:
            content = message.get("content")
            if isinstance(content, str):
                return content
            if content is None:
                return ""
            return json.dumps(content, default=str, ensure_ascii=False)

        def message_size(message: dict[str, Any]) -> int:
            return len(json.dumps(message, default=str, ensure_ascii=False)) + 4

        def size(items: list[dict[str, Any]]) -> int:
            return sum(message_size(item) for item in items)

        def is_tool_result(message: dict[str, Any]) -> bool:
            if message.get("role") == "tool":
                return True
            content = message.get("content")
            return (
                message.get("role") == "user"
                and isinstance(content, str)
                and content.startswith("Tool result for ")
            )

        if size(messages) <= budget_chars:
            return messages
        fitted = [copy.deepcopy(message) for message in messages]
        tool_indices = [
            index for index, message in enumerate(fitted) if is_tool_result(message)
        ]
        for index in tool_indices[:-1]:
            if len(content_text(fitted[index])) > 60:
                fitted[index]["content"] = (
                    "[older tool result elided to fit context; re-read or re-run if needed]"
                )

        def shrink_index(index: int, overflow: int) -> int:
            message = fitted[index]
            if message.get("role") == "system":
                return overflow
            content = message.get("content")
            if isinstance(content, str) and len(content) > 80:
                before = message_size(message)
                max_reduction = max(0, len(content) - len(truncation_marker) - 40)
                if max_reduction > 0:
                    reduction = min(overflow, max_reduction)
                    keep = len(content) - reduction - len(truncation_marker)
                    message["content"] = f"{content[: max(0, keep)]}{truncation_marker}"
                    overflow -= before - message_size(message)
            if overflow <= 0:
                return overflow
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if overflow <= 0:
                        break
                    if not isinstance(tool_call, dict):
                        continue
                    function = tool_call.get("function")
                    if not isinstance(function, dict):
                        continue
                    arguments = function.get("arguments")
                    if isinstance(arguments, str) and len(arguments) > 60:
                        before = message_size(message)
                        function["arguments"] = json.dumps(
                            {"_truncated": True, "_original_chars": len(arguments)}
                        )
                        overflow -= before - message_size(message)
            return overflow

        overflow = size(fitted) - budget_chars
        if overflow > 0:
            last_user = 0
            for index, message in enumerate(fitted):
                if message.get("role") == "user" and not is_tool_result(message):
                    last_user = index
            last_tool = max(
                (
                    index
                    for index, message in enumerate(fitted)
                    if is_tool_result(message)
                ),
                default=-1,
            )
            # Preserve the latest user message and latest tool result: they are
            # the evidence the model needs to answer. If they alone exceed the
            # soft budget, let the provider use its wider context fallback.
            protected = {last_user, last_tool}
            for index in range(len(fitted)):
                if overflow <= 0:
                    break
                if index in protected:
                    continue
                overflow = shrink_index(index, overflow)
        emit_event(
            "context_compacted",
            agent_id=self.card.id,
            context_tokens=context_tokens,
            messages=len(fitted),
        )
        return fitted

    @property
    def citations(self) -> list[dict[str, Any]]:
        return [citation.to_dict() for citation in self._citations]

    def _reset_citations(self) -> None:
        self._citations = []
        self._citation_ids = {}

    def _register_citations(self, citations: list[Citation]) -> list[Citation]:
        registered: list[Citation] = []
        seen: set[tuple[str, str]] = set()
        for citation in citations:
            if len(seen) >= MAX_CITATIONS_PER_RESULT:
                break
            key = (citation.server, citation.document_id)
            if key in seen:
                continue
            seen.add(key)
            existing = self._citation_ids.get(key)
            if existing is None:
                if len(self._citations) >= MAX_CITATIONS:
                    continue
                existing = replace(citation, id=f"S{len(self._citations) + 1}")
                self._citations.append(existing)
                self._citation_ids[key] = existing
            registered.append(existing)
        return registered

    def _citations_mode(self) -> str:
        mode = self.card.execution.citations
        if mode == "off" and self._citations_requested:
            return "inline"
        return mode

    @property
    def citations_mode(self) -> str:
        return self._citations_mode()

    def _sources_footer(self, *, has_output: bool) -> str:
        if self._citations_mode() == "off":
            return ""
        footer = format_sources_footer(self._citations)
        if footer and not has_output:
            return footer.lstrip("\n")
        return footer

    def _append_sources_footer(self, output: str) -> str:
        footer = self._sources_footer(has_output=bool(output))
        if not footer:
            return output
        return f"{output}{footer}" if output else footer

    def _uses_text_tools(self) -> bool:
        return self.card.execution.tool_protocol == "text_json"

    def _mcp_catalog_section(self, bindings: list[_ToolBinding]) -> str:
        grouped: dict[str, list[str]] = {}
        for binding in bindings:
            if binding.server is None:
                continue
            grouped.setdefault(binding.server.id, []).append(binding.name)
        if not grouped:
            return ""
        lines = [
            "## MCP tool catalog",
            "Names of all MCP tools you have access to. This catalog is for listing "
            "only; only tools in the Available tools section are callable now:",
        ]
        for server_id in sorted(grouped):
            names = ", ".join(sorted(grouped[server_id]))
            lines.append(f"- {server_id}: {names}")
        lines.append(
            "This catalog is complete. When asked which MCP tools you have, list "
            "these names without calling any tool."
        )
        return "\n".join(lines)

    def _system_content(
        self,
        tool_bindings: list[_ToolBinding] | None = None,
        catalog_bindings: list[_ToolBinding] | None = None,
    ) -> str:
        system = self._system_prompt
        catalog = ""
        if catalog_bindings:
            all_mcp = [
                binding for binding in catalog_bindings if binding.server is not None
            ]
            active_mcp = {
                binding.name
                for binding in (tool_bindings or [])
                if binding.server is not None
            }
            if all_mcp and len(active_mcp) < len(all_mcp):
                catalog = self._mcp_catalog_section(all_mcp)
        tools_section = (
            self._tool_system_section(tool_bindings) if tool_bindings else ""
        )
        return "\n\n".join(
            part for part in (system, catalog, tools_section) if part
        )

    def _tool_system_section(self, bindings: list[_ToolBinding]) -> str:
        servers: set[str] = set()
        names: list[str] = []
        text_tools = self._uses_text_tools()
        for binding in bindings:
            server_id = binding.server.id if binding.server is not None else binding.server_id
            if server_id is not None:
                servers.add(server_id)
            if text_tools or server_id is not None:
                names.append(binding.name)
        if not names:
            return ""
        if text_tools:
            heading = (
                f"Servers: {', '.join(sorted(servers))}. Available tools (callable now):"
                if servers
                else "Available tools (callable now):"
            )
            lines = [
                "## Tools",
                "Use the text tool-call protocol. To call a tool, output exactly one block "
                "and nothing else in your response:",
                "<tool_call>",
                '{"name": "<tool-name>", "arguments": { ... }}',
                "</tool_call>",
                "Use the exact tool names and argument schemas below. Do not invent tool "
                "names. Call at most one tool per response and wait for its result before "
                "the next call.",
                heading,
            ]
            for binding in bindings:
                schema = json.dumps(
                    binding.tool.input_schema or _EMPTY_SCHEMA,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                lines.append(f"- `{binding.name}`: {schema}")
        else:
            lines = [
                "## Tools",
                "You have external MCP tools available through function calling.",
                f"Servers: {', '.join(sorted(servers))}. Tool names are `<server>__<tool>`.",
                f"Available tools (callable now): {', '.join(names)}",
                "Use a tool when the request needs external or current data (for example "
                "ragatool collections or Pullini artifacts/wiki pages). Never claim that "
                "you do not have access to these tools.",
            ]
        if _SANDBOX_SERVER_ID in servers:
            lines.append(
                "The sandbox workspace holds the repository; use the sandbox tools for "
                "files, patches, git status/diff and commands."
            )
        if self._citations_mode() == "inline":
            lines.append(
                "Tool results may start with a [Sources] block whose entries have ids like "
                "[S1]. When you use information from a tool result, cite the matching id "
                "inline like [S1]. Only cite ids that were shown to you."
            )
        lines.append("Call tools directly without narrating the call.")
        return "\n".join(lines)

    def _chat_messages(
        self,
        messages: list[dict[str, Any]],
        tool_bindings: list[_ToolBinding] | None = None,
        catalog_bindings: list[_ToolBinding] | None = None,
    ) -> list[ChatCompletionMessageParam]:
        base = cast(list[ChatCompletionMessageParam], list(messages))
        system = self._system_content(tool_bindings, catalog_bindings)
        if system:
            return [{"role": "system", "content": system}, *base]
        return base

    def _has_tools(self) -> bool:
        return bool(
            self.bundle is not None
            and (self.bundle.mcp or self.bundle.skills or self.bundle.sandbox is not None)
        )

    def _skill_binding(self, skills: list[Skill], used: set[str]) -> _ToolBinding:
        assert self._skill_tool_name is not None
        used.add(self._skill_tool_name)
        tool = McpTool(
            name=_SKILL_TOOL,
            description="Load the full instructions for one of this agent's skills.",
            input_schema={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "enum": [skill.id for skill in skills]}
                },
                "required": ["id"],
            },
        )
        return _ToolBinding(
            tool=tool, name=self._skill_tool_name, handler=self._load_skill
        )

    async def _load_skill(self, arguments: dict[str, Any]) -> McpToolResult:
        skill_id = arguments.get("id")
        skill = self._skills_by_id.get(skill_id) if isinstance(skill_id, str) else None
        if skill is None:
            emit_event(
                "skill_load_failed",
                agent_id=self.card.id,
                skill=skill_id,
                reason="unknown",
            )
            return McpToolResult(f"Unknown skill {skill_id!r}.", is_error=True)
        if skill.id in self._loaded_skills:
            return McpToolResult(f"Skill {skill.id!r} is already loaded above.")
        self._loaded_skills.add(skill.id)
        body = skill.body.strip()
        if len(body) > _MAX_SKILL_CHARS:
            over = len(body) - _MAX_SKILL_CHARS
            body = f"{body[:_MAX_SKILL_CHARS]}\n... [truncated {over} chars]"
        emit_event("skill_loaded", agent_id=self.card.id, skill=skill.id, chars=len(body))
        return McpToolResult(f"# Skill: {skill.name} ({skill.id}, v{skill.version})\n\n{body}")

    def _binding_server_id(self, binding: _ToolBinding) -> str | None:
        if binding.server is not None:
            return binding.server.id
        if binding.server_id is not None:
            return binding.server_id
        if binding.handler is not None:
            return _SKILL_SERVER_ID
        return None

    def _sandbox_bindings(self, used: set[str]) -> list[_ToolBinding]:
        sandbox = self.bundle.sandbox if self.bundle is not None else None
        if sandbox is None:
            return []
        read_only = self.bundle.sandbox_read_only if self.bundle is not None else False
        bindings: list[_ToolBinding] = []
        for spec in sandbox_tool_specs(read_only=read_only):
            if not self._tool_authorized(_SANDBOX_SERVER_ID, spec.name):
                continue
            name = _expose_name(_SANDBOX_SERVER_ID, spec.name, used)

            async def handler(
                arguments: dict[str, Any],
                tool_name: str = spec.name,
                session: Any = sandbox,
            ) -> McpToolResult:
                return await call_sandbox_tool(session, tool_name, arguments)

            bindings.append(
                _ToolBinding(
                    tool=sandbox_mcp_tool(spec),
                    name=name,
                    handler=handler,
                    server_id=_SANDBOX_SERVER_ID,
                )
            )
        return bindings

    async def _catalog(self) -> list[_ToolBinding]:
        if self._tool_bindings is not None:
            return self._tool_bindings
        bindings: list[_ToolBinding] = []
        used: set[str] = set()
        skills = self.bundle.skills if self.bundle else []
        if skills and self._tool_authorized(_SKILL_SERVER_ID, _SKILL_TOOL):
            bindings.append(self._skill_binding(skills, used))
        bindings.extend(self._sandbox_bindings(used))
        failed = False
        for server in self.bundle.mcp if self.bundle else []:
            try:
                tools = await list_tools_cached(server)
            except Exception as exc:  # noqa: BLE001 - isolation: skip broken servers
                failed = True
                error_type = type(exc).__name__
                logger.warning("MCP discovery failed for %s: %s", server.id, error_type)
                emit_event(
                    "tool_discovery_failed",
                    agent_id=self.card.id,
                    server=server.id,
                    error_type=error_type,
                )
                continue
            bindings.extend(
                _ToolBinding(
                    tool=tool,
                    name=_expose_name(server.id, tool.name, used),
                    server=server,
                )
                for tool in tools
                if self._tool_authorized(server.id, tool.name)
            )
        selection = self.card.execution.tool_selection
        if selection.meta_tool and any(binding.server is not None for binding in bindings):
            meta_tool = McpTool(
                name=_SEARCH_TOOL,
                description=(
                    "Activate additional MCP tools by describing the task; matching "
                    "tools become callable on the next turn. Do not call this to "
                    "list tools."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "What you need to do",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 12,
                        },
                    },
                    "required": ["query"],
                },
            )
            bindings.append(
                _ToolBinding(
                    tool=meta_tool,
                    name=_expose_name(_SKILL_SERVER_ID, _SEARCH_TOOL, used),
                    handler=self._search_tools,
                    server_id=_SKILL_SERVER_ID,
                )
            )
        if bindings or not failed:
            self._tool_bindings = bindings
        return bindings

    def _tool_entry(self, binding: _ToolBinding) -> ToolEntry:
        return ToolEntry(
            name=binding.name,
            server_id=self._binding_server_id(binding),
            description=binding.tool.description,
            input_schema=binding.tool.input_schema or _EMPTY_SCHEMA,
        )

    @staticmethod
    def _bindings_for_names(
        all_bindings: list[_ToolBinding], names: set[str]
    ) -> list[_ToolBinding]:
        return [binding for binding in all_bindings if binding.name in names]

    async def _initial_active_bindings(
        self, messages: list[dict[str, Any]], bindings: list[_ToolBinding]
    ) -> list[_ToolBinding]:
        selection = self.card.execution.tool_selection
        cursor = self._agent_resume_cursor()
        if cursor is not None and isinstance(cursor.get("active_tool_names"), list):
            restored_names = {
                name for name in cursor["active_tool_names"] if isinstance(name, str)
            }
            restored = self._bindings_for_names(bindings, restored_names)
            if restored:
                self._active_tool_names = {binding.name for binding in restored}
                return restored
        if selection.mode == "off":
            self._active_tool_names = {binding.name for binding in bindings}
            return list(bindings)

        always_names: set[str] = set()
        selectable: list[_ToolBinding] = []
        for binding in bindings:
            server_id = self._binding_server_id(binding)
            if binding.server is None:
                always_names.add(binding.name)
                continue
            spec = f"{server_id}:{binding.tool.name}"
            if any(
                fnmatchcase(spec, pattern) for pattern in selection.always_include
            ):
                always_names.add(binding.name)
            else:
                selectable.append(binding)

        selected_names: set[str] = set()
        if selectable:
            query = _latest_user_text(messages)
            if self._tool_selector is None:
                emit_event(
                    "tool_selection_failed",
                    agent_id=self.card.id,
                    reason="selector_unavailable",
                )
                selected_names = {binding.name for binding in selectable}
            else:
                selection_mode = selection.mode
                mode: Literal["lexical", "embedding", "hybrid"]
                if selection_mode == "lexical":
                    mode = "lexical"
                elif selection_mode == "hybrid":
                    mode = "hybrid"
                else:
                    mode = "embedding"
                try:
                    hits = await self._tool_selector.select(
                        query,
                        [self._tool_entry(binding) for binding in selectable],
                        mode=mode,
                        top_k=selection.top_k,
                        min_similarity=selection.min_similarity,
                    )
                    selected_names = {hit.entry.name for hit in hits}
                except Exception as exc:  # noqa: BLE001 - fail open to all tools
                    emit_event(
                        "tool_selection_failed",
                        agent_id=self.card.id,
                        reason=type(exc).__name__,
                        detail=str(exc)[:200],
                    )
                    selected_names = {binding.name for binding in selectable}

        active_names = always_names | selected_names
        emit_event(
            "tool_selection",
            agent_id=self.card.id,
            mode=selection.mode,
            candidates=len(selectable),
            selected=sorted(selected_names),
            top_k=selection.top_k,
        )
        self._active_tool_names = set(active_names)
        return self._bindings_for_names(bindings, active_names)

    async def _search_tools(self, arguments: dict[str, Any]) -> McpToolResult:
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            return McpToolResult("Tool error: query must be a non-empty string.", is_error=True)
        selection = self.card.execution.tool_selection
        raw_limit = arguments.get("limit", selection.meta_tool_k)
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            limit = selection.meta_tool_k
        limit = max(1, min(12, selection.meta_tool_k, limit))
        all_bindings = await self._catalog()
        candidates = [
            binding
            for binding in all_bindings
            if binding.server is not None
            and binding.name not in self._active_tool_names
        ]
        if not candidates:
            return McpToolResult("No additional MCP tools are available.")
        if self._tool_selector is None:
            emit_event(
                "tool_selection_failed",
                agent_id=self.card.id,
                reason="selector_unavailable",
            )
            chosen = candidates[:limit]
        else:
            try:
                search_mode: Literal["lexical", "embedding", "hybrid"] = (
                    "lexical" if selection.mode == "lexical" else "hybrid"
                )
                hits = await self._tool_selector.search(
                    query,
                    [self._tool_entry(binding) for binding in candidates],
                    limit=limit,
                    mode=search_mode,
                )
            except Exception as exc:  # noqa: BLE001 - fail open to catalog order
                emit_event(
                    "tool_selection_failed",
                    agent_id=self.card.id,
                    reason=type(exc).__name__,
                    detail=str(exc)[:200],
                )
                chosen = candidates[:limit]
            else:
                by_name = {binding.name: binding for binding in candidates}
                chosen = [
                    by_name[hit.entry.name]
                    for hit in hits
                    if hit.entry.name in by_name
                ]
        if not chosen:
            return McpToolResult("No matching MCP tools found.")
        lines: list[str] = []
        for binding in chosen:
            description = " ".join((binding.tool.description or "").split())[:160]
            lines.append(
                f"{binding.name} — {description}" if description else binding.name
            )
        names = tuple(binding.name for binding in chosen)
        emit_event(
            "tool_search",
            agent_id=self.card.id,
            query_chars=len(query),
            candidates=len(candidates),
            activated=list(names),
        )
        return McpToolResult("\n".join(lines), activate_tools=names)

    def _sync_tool_system_message(
        self,
        chat_messages: list[Any],
        bindings: list[_ToolBinding],
    ) -> None:
        system = self._system_content(
            bindings, self._tool_bindings or bindings
        )
        if not system:
            return
        if (
            chat_messages
            and isinstance(chat_messages[0], dict)
            and chat_messages[0].get("role") == "system"
        ):
            chat_messages[0]["content"] = system
        else:
            chat_messages.insert(0, {"role": "system", "content": system})

    def _tool_authorized(self, server_id: str, tool_name: str) -> bool:
        allowlist = self.card.resources.tools
        if allowlist is not None:
            spec = f"{server_id}:{tool_name}"
            if not any(fnmatchcase(spec, pattern) for pattern in allowlist):
                return False
        if self._authorizer is None:
            return True
        return self._authorizer.can_use_tool(self._user or UserContext(), server_id, tool_name)

    def _audit(
        self,
        *,
        binding: _ToolBinding | None,
        server: str | None,
        tool: str,
        arguments: Any,
        outcome: str,
        started: float,
        error_type: str | None = None,
        reason: str | None = None,
    ) -> None:
        audit_tool_call(
            request_id=self._request_id,
            conversation_id=self._conversation_id,
            agent_id=self.card.id,
            user=self._user,
            server=server
            if server is not None
            else (self._binding_server_id(binding) if binding is not None else None),
            tool=tool,
            arguments=arguments,
            outcome=outcome,
            latency_ms=(time.perf_counter() - started) * 1000,
            error_type=error_type,
            reason=reason,
            sandbox_id=self._sandbox_id,
            workflow_id=self._workflow_id,
            node_id=self._node_id,
        )

    def _tool_schemas(self, bindings: list[_ToolBinding]) -> list[ChatCompletionFunctionToolParam]:
        return cast(
            list[ChatCompletionFunctionToolParam],
            [
                {
                    "type": "function",
                    "function": {
                        "name": binding.name,
                        "description": binding.tool.description,
                        "parameters": binding.tool.input_schema or _EMPTY_SCHEMA,
                    },
                }
                for binding in bindings
            ],
        )

    async def run(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        self._citations_requested = citations_requested(messages)
        self._reset_citations()
        self._restore_cursor_citations()
        if not self._has_tools():
            return await self._run_plain(messages)
        bindings = await self._catalog()
        if not bindings:
            return await self._run_plain(messages)
        active_bindings = await self._initial_active_bindings(messages, bindings)
        if not active_bindings:
            return await self._run_plain(messages, bindings)
        return await self._run_with_tools(messages, bindings, active_bindings)

    async def _run_plain(
        self,
        messages: list[dict[str, Any]],
        catalog_bindings: list[_ToolBinding] | None = None,
    ) -> dict[str, Any]:
        chat_messages = self._fit_context(
            self._chat_messages(messages, catalog_bindings=catalog_bindings)
        )
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            response = await self._client.chat.completions.create(
                model=self._model(),
                messages=chat_messages,
                **self._completion_limits(),
            )
            output = response.choices[0].message.content or ""
            generation_span.update(output=output, usage_details=_usage_details(response.usage))
        return {
            "agent_id": self.card.id,
            "output": output,
            "status": "ok",
            "usage": response.usage.model_dump() if response.usage else {},
            "citations": [],
        }

    async def _run_with_tools(
        self,
        messages: list[dict[str, Any]],
        bindings: list[_ToolBinding],
        active_bindings: list[_ToolBinding],
    ) -> dict[str, Any]:
        chat_messages = self._fit_context(
            self._chat_messages(messages, active_bindings, bindings), active_bindings
        )
        usage: dict[str, int] = {}
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            output, status = await self._tool_loop(
                chat_messages, bindings, active_bindings, usage
            )
            output = self._append_sources_footer(output)
            generation_span.update(output=output, usage_details=_usage_details(usage))
        return {
            "agent_id": self.card.id,
            "output": output,
            "status": status,
            "usage": usage,
            "citations": self.citations,
        }

    async def _tool_loop(
        self,
        chat_messages: list[ChatCompletionMessageParam],
        bindings: list[_ToolBinding],
        active_bindings: list[_ToolBinding],
        usage: dict[str, int],
    ) -> tuple[str, str]:
        text_protocol = self._uses_text_tools()
        active_names = {binding.name for binding in active_bindings}
        self._active_tool_names = set(active_names)
        max_steps = max(1, self.card.execution.max_iterations)
        start_step = 0
        cursor = self._agent_resume_cursor()
        if cursor is not None:
            chat_messages = cast(
                list[ChatCompletionMessageParam], copy.deepcopy(cursor["chat_messages"])
            )
            usage.update(
                {
                    key: int(value)
                    for key, value in (cursor.get("usage") or {}).items()
                    if isinstance(value, int)
                }
            )
            if isinstance(cursor.get("max_steps"), int):
                max_steps = max(1, min(max_steps, cursor["max_steps"]))
            step = cursor.get("step")
            if isinstance(step, int) and step >= 0:
                start_step = step + 1
            pending_call = self._restore_tool_call(cursor.get("pending_call"))
            if pending_call is not None:
                current_active = self._bindings_for_names(bindings, active_names)
                pending_by_name = {binding.name: binding for binding in current_active}
                self._active_tool_names = set(active_names)
                self._approval_cursor = cursor
                try:
                    result_message = await self._execute_tool_call(
                        pending_call, pending_by_name
                    )
                    if self._last_activation:
                        active_names.update(self._last_activation)
                        self._active_tool_names = set(active_names)
                    if text_protocol:
                        result_message = self._text_tool_result_message(
                            pending_call, result_message
                        )
                    chat_messages.append(cast(ChatCompletionMessageParam, result_message))
                finally:
                    self._approval_cursor = None
        current_active = self._bindings_for_names(bindings, active_names)
        seen_tool_calls: set[tuple[str, str]] = set()
        duplicate_tool_call = False
        guard_duplicates = self.card.execution.stop_on_duplicate_tool_call
        for step in range(start_step, max_steps):
            current_active = self._bindings_for_names(bindings, active_names)
            self._active_tool_names = set(active_names)
            self._sync_tool_system_message(chat_messages, current_active)
            chat_messages = self._fit_context(chat_messages, current_active)
            schemas = None if text_protocol else self._tool_schemas(current_active)
            by_name = {binding.name: binding for binding in current_active}
            if text_protocol:
                response = await self._client.chat.completions.create(
                    model=self._model(),
                    messages=chat_messages,
                    **self._completion_limits(),
                )
            else:
                assert schemas is not None
                response = await self._client.chat.completions.create(
                    model=self._model(),
                    messages=chat_messages,
                    tools=schemas,
                    tool_choice="auto",
                    parallel_tool_calls=False,
                    **self._completion_limits(),
                )
            _merge_usage(usage, response.usage)
            choice = response.choices[0]
            message = choice.message
            finish_reason = getattr(choice, "finish_reason", None)
            if text_protocol:
                content = message.content or ""
                try:
                    parsed_call = _parse_text_tool_call(content, step=step)
                except _TextToolParseError as exc:
                    emit_event(
                        "tool_call_parse_failed",
                        agent_id=self.card.id,
                        reason=str(exc)[:200],
                    )
                    self._emit_progress("error", "invalid tool call; retrying")
                    chat_messages.append({"role": "assistant", "content": content})
                    chat_messages.append(
                        {
                            "role": "user",
                            "content": _text_tool_parse_error_message(
                                exc, truncated=finish_reason == "length"
                            ),
                        }
                    )
                    continue
                if parsed_call is None:
                    return content, "ok"
                tool_calls = [parsed_call]
                chat_messages.append({"role": "assistant", "content": content})
            else:
                tool_calls = list(getattr(message, "tool_calls", None) or [])
                if not tool_calls:
                    return message.content or "", "ok"
                # Some models (e.g. llama.cpp templates) reject multiple tool calls in a
                # single turn; keep only the first so history stays compatible.
                if len(tool_calls) > 1:
                    emit_event(
                        "tool_calls_truncated",
                        agent_id=self.card.id,
                        requested=len(tool_calls),
                        executed=1,
                    )
                tool_calls = tool_calls[:1]
                chat_messages.append(
                    cast(
                        ChatCompletionMessageParam,
                        _assistant_tool_message(message, tool_calls),
                    )
                )
            for tool_call in tool_calls:
                signature = _tool_call_signature(tool_call)
                if guard_duplicates and signature in seen_tool_calls:
                    duplicate_tool_call = True
                    emit_event(
                        "tool_call_duplicate",
                        agent_id=self.card.id,
                        tool=signature[0],
                    )
                    if text_protocol:
                        duplicate_message: dict[str, Any] = {
                            "role": "user",
                            "content": (
                                f"Tool {signature[0]} was already called with the "
                                "same arguments; its result is above. Answer using "
                                "that result without calling tools."
                            ),
                        }
                    else:
                        duplicate_message = {
                            "role": "tool",
                            "tool_call_id": getattr(tool_call, "id", None),
                            "content": (
                                f"Tool {signature[0]} was already called with the "
                                "same arguments; its result is above. Do not call it again."
                            ),
                        }
                    chat_messages.append(
                        cast(ChatCompletionMessageParam, duplicate_message)
                    )
                    break
                seen_tool_calls.add(signature)
                self._approval_cursor = self._build_agent_cursor(
                    mode="run",
                    step=step,
                    chat_messages=chat_messages,
                    tool_call=tool_call,
                    usage=usage,
                    max_steps=max_steps,
                )
                try:
                    result_message = await self._execute_tool_call(tool_call, by_name)
                    if self._last_activation:
                        active_names.update(self._last_activation)
                        self._active_tool_names = set(active_names)
                finally:
                    self._approval_cursor = None
                if text_protocol:
                    result_message = self._text_tool_result_message(
                        tool_call, result_message
                    )
                chat_messages.append(cast(ChatCompletionMessageParam, result_message))
            if duplicate_tool_call:
                break
        # Budget exhausted or duplicate call skipped: one final call without
        # tools so the latest tool result still reaches the model.
        final_notice = (
            "The repeated tool call was skipped because its result is already "
            "above. Answer using that result without calling tools."
            if duplicate_tool_call
            else "Tool budget exhausted. Answer using the tool results above."
        )
        chat_messages.append(
            cast(
                ChatCompletionMessageParam,
                {"role": "system", "content": final_notice},
            )
        )
        chat_messages = self._fit_context(chat_messages, current_active)
        response = await self._client.chat.completions.create(
            model=self._model(),
            messages=chat_messages,
            **self._completion_limits(),
        )
        _merge_usage(usage, response.usage)
        output = response.choices[0].message.content or "Reached the tool iteration limit."
        return output, "ok" if duplicate_tool_call else "max_iterations"

    def _approval_resume(self) -> dict[str, Any]:
        resume = dict(self._resume_state or {})
        workflow = resume.get("workflow")
        if isinstance(workflow, dict) and isinstance(workflow.get("nodes"), dict):
            resume["workflow"] = {
                **workflow,
                "nodes": copy.deepcopy(workflow["nodes"]),
            }
        if self._approval_cursor is not None:
            resume["agent"] = copy.deepcopy(self._approval_cursor)
        return resume

    def _restore_cursor_citations(self) -> None:
        cursor = (self._resume_state or {}).get("agent")
        if not isinstance(cursor, dict):
            return
        if cursor.get("agent_id") not in (None, self.card.id):
            return
        if cursor.get("workflow_id") not in (None, self._workflow_id):
            return
        if cursor.get("node_id") not in (None, self._node_id):
            return
        raw = cursor.get("citations")
        if not isinstance(raw, list):
            return
        for item in raw:
            if not isinstance(item, dict):
                continue
            citation = citation_from_dict(item)
            if not citation.id:
                citation = replace(citation, id=f"S{len(self._citations) + 1}")
            key = (citation.server, citation.document_id)
            if key in self._citation_ids:
                continue
            self._citations.append(citation)
            self._citation_ids[key] = citation

    def _agent_resume_cursor(self) -> dict[str, Any] | None:
        cursor = (self._resume_state or {}).get("agent")
        if not isinstance(cursor, dict):
            return None
        if cursor.get("agent_id") not in (None, self.card.id):
            return None
        if cursor.get("workflow_id") not in (None, self._workflow_id):
            return None
        if cursor.get("node_id") not in (None, self._node_id):
            return None
        if not isinstance(cursor.get("chat_messages"), list):
            return None
        return cursor

    def _build_agent_cursor(
        self,
        *,
        mode: str,
        step: int,
        chat_messages: list[Any],
        tool_call: Any,
        usage: dict[str, int],
        max_steps: int,
        output_parts: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "agent_id": self.card.id,
            "workflow_id": self._workflow_id,
            "node_id": self._node_id,
            "mode": mode,
            "step": step,
            "chat_messages": copy.deepcopy(chat_messages),
            "pending_call": {
                "id": getattr(tool_call, "id", None),
                "name": tool_call.function.name,
                "arguments": getattr(tool_call.function, "arguments", None) or "{}",
            },
            "usage": dict(usage),
            "max_steps": max_steps,
            "output_parts": list(output_parts or []),
            "active_tool_names": sorted(self._active_tool_names),
            "citations": [citation.to_dict() for citation in self._citations],
        }

    @staticmethod
    def _restore_tool_call(payload: Any) -> Any | None:
        if not isinstance(payload, dict):
            return None
        name = payload.get("name")
        if not isinstance(name, str) or not name:
            return None
        return SimpleNamespace(
            id=payload.get("id"),
            type="function",
            function=SimpleNamespace(
                name=name,
                arguments=payload.get("arguments") or "{}",
            ),
        )

    @staticmethod
    def _text_tool_result_message(tool_call: Any, result_message: dict[str, Any]) -> dict[str, Any]:
        content = result_message.get("content", "")
        return {
            "role": "user",
            "content": (
                f"Tool result for {tool_call.function.name}:\n{content}\n\n"
                "Call one next tool if needed, otherwise finish the task."
            ),
        }

    async def _execute_tool_call(
        self, tool_call: Any, by_name: dict[str, _ToolBinding]
    ) -> dict[str, Any]:
        started = time.perf_counter()
        self._last_activation = ()
        name = tool_call.function.name
        raw_arguments = getattr(tool_call.function, "arguments", None) or "{}"
        call_id = getattr(tool_call, "id", None)
        binding = by_name.get(name)
        safe_name = sanitize_text(name, 128)
        if binding is None:
            self._audit(
                binding=None,
                server=None,
                tool=name,
                arguments=raw_arguments,
                outcome="unknown_tool",
                started=started,
            )
            emit_event(
                "tool_execution_failed",
                agent_id=self.card.id,
                tool=safe_name,
                reason="unknown_tool",
            )
            self._emit_progress("error", f"unknown tool `{safe_name}`")
            return _tool_message(call_id, f"Tool error: unknown tool {safe_name!r}.")

        try:
            arguments = json.loads(raw_arguments)
            if not isinstance(arguments, dict):
                raise ValueError("arguments must be a JSON object")
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            self._audit(
                binding=binding,
                server=None,
                tool=binding.tool.name,
                arguments=raw_arguments,
                outcome="invalid_arguments",
                started=started,
                error_type=type(exc).__name__,
            )
            emit_event(
                "tool_execution_failed",
                agent_id=self.card.id,
                **_tool_event_fields(binding),
                reason="invalid_arguments",
                error_type=type(exc).__name__,
            )
            self._emit_progress(
                "tool_finished",
                describe_tool_result(
                    binding.name, ok=False, detail="invalid arguments"
                ),
            )
            return _tool_message(call_id, f"Tool error: invalid arguments: {exc}")

        server_id = self._binding_server_id(binding)
        is_internal_search = (
            getattr(binding, "server_id", None) == _SKILL_SERVER_ID
            and binding.tool.name == _SEARCH_TOOL
        )
        if (
            server_id is not None
            and not is_internal_search
            and not self._tool_authorized(server_id, binding.tool.name)
        ):
            self._audit(
                binding=binding,
                server=None,
                tool=binding.tool.name,
                arguments=arguments,
                outcome="denied",
                started=started,
                reason="not_authorized",
            )
            emit_event(
                "tool_execution_failed",
                agent_id=self.card.id,
                **_tool_event_fields(binding),
                reason="not_authorized",
            )
            self._emit_progress(
                "tool_finished",
                describe_tool_result(
                    binding.name, ok=False, detail="not authorized"
                ),
            )
            return _tool_message(call_id, f"Tool error: not authorized to use tool {name!r}.")

        if (
            server_id is not None
            and self._authorizer is not None
            and self._authorizer.requires_approval(server_id, binding.tool.name)
        ):
            decision = ApprovalDecision(allowed=False, reason="approval required")
            if self._approver is not None:
                request = maybe_request(
                    approver=self._approver,
                    user=self._user or UserContext(),
                    agent_id=self.card.id,
                    server=server_id,
                    tool=binding.tool.name,
                    arguments=arguments,
                    request_id=self._request_id,
                    conversation_id=self._conversation_id,
                    sandbox_id=self._sandbox_id,
                    workflow_id=self._workflow_id,
                    node_id=self._node_id,
                    call_id=getattr(tool_call, "id", None),
                    resume=self._approval_resume(),
                )
                try:
                    decision = await self._approver.approve(request)
                except ApprovalPending as pending:
                    self._audit(
                        binding=binding,
                        server=None,
                        tool=binding.tool.name,
                        arguments=arguments,
                        outcome="approval_required",
                        started=started,
                        reason="requires_approval",
                    )
                    emit_event(
                        "tool_execution_failed",
                        agent_id=self.card.id,
                        **_tool_event_fields(binding),
                        reason="approval_required",
                        approval_id=pending.record.id,
                    )
                    self._emit_progress(
                        "approval", f"waiting for approval for `{binding.name}`"
                    )
                    raise
                except ApprovalConflict as conflict:
                    self._audit(
                        binding=binding,
                        server=None,
                        tool=binding.tool.name,
                        arguments=arguments,
                        outcome="approval_conflict",
                        started=started,
                        reason="approval_already_consumed",
                    )
                    emit_event(
                        "tool_execution_failed",
                        agent_id=self.card.id,
                        **_tool_event_fields(binding),
                        reason="approval_conflict",
                        approval_id=str(conflict),
                    )
                    raise
                except Exception as exc:  # noqa: BLE001 - fail closed on approver errors
                    decision = ApprovalDecision(
                        allowed=False, reason=f"approver error: {type(exc).__name__}"
                    )
            if not decision.allowed:
                reason = decision.reason or "requires approval"
                self._audit(
                    binding=binding,
                    server=None,
                    tool=binding.tool.name,
                    arguments=arguments,
                    outcome="approval_required",
                    started=started,
                    reason=reason,
                )
                emit_event(
                    "tool_execution_failed",
                    agent_id=self.card.id,
                    **_tool_event_fields(binding),
                    reason="approval_required",
                )
                if reason.lower().startswith("denied"):
                    detail = f"approval denied for tool {name!r}"
                else:
                    detail = f"approval required for tool {name!r}"
                self._emit_progress(
                    "tool_finished",
                    describe_tool_result(
                        binding.name, ok=False, detail=detail
                    ),
                )
                return _tool_message(call_id, f"Tool error: {detail}.")

        emit_event(
            "tool_execution_started",
            agent_id=self.card.id,
            **_tool_event_fields(binding),
        )
        self._emit_progress(
            "tool_started", describe_tool_call(binding.name, arguments)
        )
        try:
            if binding.handler is not None:
                result = await binding.handler(arguments)
            else:
                if binding.server is None:
                    raise RuntimeError("tool binding has neither a handler nor a server")
                result = await call_tool(binding.server, binding.tool.name, arguments)
        except Exception as exc:  # noqa: BLE001 - return the error to the model
            self._audit(
                binding=binding,
                server=None,
                tool=binding.tool.name,
                arguments=arguments,
                outcome="error",
                started=started,
                error_type=type(exc).__name__,
            )
            emit_event(
                "tool_execution_failed",
                agent_id=self.card.id,
                **_tool_event_fields(binding),
                error_type=type(exc).__name__,
            )
            self._emit_progress(
                "tool_finished",
                describe_tool_result(
                    binding.name,
                    ok=False,
                    detail=f"{type(exc).__name__}: {exc}",
                ),
            )
            return _tool_message(call_id, f"Tool error: {exc}")

        citations = [] if result.is_error else self._register_citations(result.citations)
        self._last_activation = result.activate_tools
        self._audit(
            binding=binding,
            server=None,
            tool=binding.tool.name,
            arguments=arguments,
            outcome="error" if result.is_error else "ok",
            started=started,
        )
        emit_event(
            "tool_execution_completed",
            agent_id=self.card.id,
            **_tool_event_fields(binding),
            status="error" if result.is_error else "ok",
            sources=[citation.id for citation in citations],
        )
        self._emit_progress(
            "tool_finished",
            describe_tool_result(
                binding.name,
                ok=not result.is_error,
                detail=tool_error_detail(result.text) if result.is_error else None,
            ),
        )
        text = f"ERROR: {result.text}" if result.is_error else result.text
        if citations and self._citations_mode() == "inline":
            text = attach_sources(text, citations)
        return _tool_message(call_id, text)

    async def astream(self, messages: list[dict[str, Any]]):
        async for chunk in self.astream_chunks(messages):
            choices = chunk.get("choices") or []
            if choices and choices[0].get("delta", {}).get("content"):
                yield choices[0]["delta"]["content"]

    async def astream_chunks(self, messages: list[dict[str, Any]]):
        """Yield raw OpenAI chunks (SSE, D-14).

        The plain path forwards upstream chunks unchanged. The native tool path
        streams assistant content tokens as they arrive, then emits a stop frame
        and usage; tool-call turns are buffered for history, but any content the
        model emits before deciding to call a tool has already been streamed.
        The ``text_json`` path buffers each turn because the full response is
        needed to distinguish a tool-call block from final prose, then emits a
        final answer as a single content chunk. Nothing is emitted before the
        first upstream call, so an early failure still yields a 502.
        """
        self._citations_requested = citations_requested(messages)
        self._reset_citations()
        self._restore_cursor_citations()
        if not self._has_tools():
            async for chunk in self._astream_plain(messages):
                yield chunk
            return
        bindings = await self._catalog()
        if not bindings:
            async for chunk in self._astream_plain(messages):
                yield chunk
            return
        active_bindings = await self._initial_active_bindings(messages, bindings)
        if not active_bindings:
            async for chunk in self._astream_plain(messages, bindings):
                yield chunk
            return
        async for chunk in self._astream_with_tools(
            messages, bindings, active_bindings
        ):
            yield chunk

    async def _astream_with_tools(
        self,
        messages: list[dict[str, Any]],
        bindings: list[_ToolBinding],
        active_bindings: list[_ToolBinding],
    ):
        chat_messages = self._fit_context(
            self._chat_messages(messages, active_bindings, bindings), active_bindings
        )
        text_protocol = self._uses_text_tools()
        active_names = {binding.name for binding in active_bindings}
        self._active_tool_names = set(active_names)
        usage: dict[str, int] = {}
        max_steps = max(1, self.card.execution.max_iterations)
        start_step = 0
        resumed_output_parts: list[str] = []
        cursor = self._agent_resume_cursor()
        if cursor is not None:
            chat_messages = cast(
                list[ChatCompletionMessageParam], copy.deepcopy(cursor["chat_messages"])
            )
            usage.update(
                {
                    key: int(value)
                    for key, value in (cursor.get("usage") or {}).items()
                    if isinstance(value, int)
                }
            )
            resumed_output_parts = [
                item for item in (cursor.get("output_parts") or []) if isinstance(item, str)
            ]
            if isinstance(cursor.get("max_steps"), int):
                max_steps = max(1, min(max_steps, cursor["max_steps"]))
            step = cursor.get("step")
            if isinstance(step, int) and step >= 0:
                start_step = step + 1
            pending_call = self._restore_tool_call(cursor.get("pending_call"))
            if pending_call is not None:
                current_active = self._bindings_for_names(bindings, active_names)
                pending_by_name = {binding.name: binding for binding in current_active}
                self._active_tool_names = set(active_names)
                self._approval_cursor = cursor
                try:
                    result_message = await self._execute_tool_call(
                        pending_call, pending_by_name
                    )
                    if self._last_activation:
                        active_names.update(self._last_activation)
                        self._active_tool_names = set(active_names)
                    if text_protocol:
                        result_message = self._text_tool_result_message(
                            pending_call, result_message
                        )
                finally:
                    self._approval_cursor = None
                chat_messages.append(cast(ChatCompletionMessageParam, result_message))
        current_active = self._bindings_for_names(bindings, active_names)
        seen_tool_calls: set[tuple[str, str]] = set()
        duplicate_tool_call = False
        guard_duplicates = self.card.execution.stop_on_duplicate_tool_call
        with generation(
            "litellm.chat", model=self._model(), input=chat_messages
        ) as generation_span:
            output_parts: list[str] = list(resumed_output_parts)
            for step in range(start_step, max_steps):
                current_active = self._bindings_for_names(bindings, active_names)
                self._active_tool_names = set(active_names)
                self._sync_tool_system_message(chat_messages, current_active)
                chat_messages = self._fit_context(chat_messages, current_active)
                schemas = None if text_protocol else self._tool_schemas(current_active)
                by_name = {binding.name: binding for binding in current_active}
                sink: dict[str, Any] = {}
                content_parts: list[str] = []
                if text_protocol:
                    async for content in self._astream_turn(
                        chat_messages, tools=None, sink=sink
                    ):
                        content_parts.append(content)
                    raw_content = "".join(content_parts)
                    _merge_usage(usage, sink.get("usage"))
                    try:
                        parsed_call = _parse_text_tool_call(raw_content, step=step)
                    except _TextToolParseError as exc:
                        emit_event(
                            "tool_call_parse_failed",
                            agent_id=self.card.id,
                            reason=str(exc)[:200],
                        )
                        self._emit_progress("error", "invalid tool call; retrying")
                        chat_messages.append({"role": "assistant", "content": raw_content})
                        chat_messages.append(
                            {
                                "role": "user",
                                "content": _text_tool_parse_error_message(
                                    exc, truncated=sink.get("finish_reason") == "length"
                                ),
                            }
                        )
                        continue
                    if parsed_call is None:
                        if raw_content:
                            output_parts.append(raw_content)
                            yield _content_chunk(self.card, raw_content)
                        footer = self._sources_footer(has_output=bool(output_parts))
                        if footer:
                            output_parts.append(footer)
                            yield _content_chunk(self.card, footer)
                        generation_span.update(
                            output="".join(output_parts),
                            usage_details=_usage_details(usage),
                        )
                        yield _stop_chunk(self.card)
                        if usage:
                            yield _usage_chunk(self.card, usage)
                        return
                    tool_calls = [parsed_call]
                    chat_messages.append({"role": "assistant", "content": raw_content})
                else:
                    async for content in self._astream_turn(
                        chat_messages, tools=schemas, sink=sink
                    ):
                        content_parts.append(content)
                        output_parts.append(content)
                        yield _content_chunk(self.card, content)
                    tool_calls = sink.get("tool_calls") or []
                    if not tool_calls:
                        _merge_usage(usage, sink.get("usage"))
                        footer = self._sources_footer(has_output=bool(output_parts))
                        if footer:
                            output_parts.append(footer)
                            yield _content_chunk(self.card, footer)
                        generation_span.update(
                            output="".join(output_parts),
                            usage_details=_usage_details(usage),
                        )
                        yield _stop_chunk(self.card)
                        if usage:
                            yield _usage_chunk(self.card, usage)
                        return
                    if len(tool_calls) > 1:
                        emit_event(
                            "tool_calls_truncated",
                            agent_id=self.card.id,
                            requested=len(tool_calls),
                            executed=1,
                        )
                    tool_calls = tool_calls[:1]
                    chat_messages.append(
                        cast(
                            ChatCompletionMessageParam,
                            _assistant_tool_message(
                                SimpleNamespace(content="".join(content_parts) or None),
                                tool_calls,
                            ),
                        )
                    )
                if not text_protocol:
                    _merge_usage(usage, sink.get("usage"))
                for tool_call in tool_calls:
                    signature = _tool_call_signature(tool_call)
                    if guard_duplicates and signature in seen_tool_calls:
                        duplicate_tool_call = True
                        emit_event(
                            "tool_call_duplicate",
                            agent_id=self.card.id,
                            tool=signature[0],
                        )
                        if text_protocol:
                            duplicate_message: dict[str, Any] = {
                                "role": "user",
                                "content": (
                                    f"Tool {signature[0]} was already called with the "
                                    "same arguments; its result is above. Answer using "
                                    "that result without calling tools."
                                ),
                            }
                        else:
                            duplicate_message = {
                                "role": "tool",
                                "tool_call_id": getattr(tool_call, "id", None),
                                "content": (
                                    f"Tool {signature[0]} was already called with the "
                                    "same arguments; its result is above. Do not call it again."
                                ),
                            }
                        chat_messages.append(
                            cast(ChatCompletionMessageParam, duplicate_message)
                        )
                        break
                    seen_tool_calls.add(signature)
                    self._approval_cursor = self._build_agent_cursor(
                        mode="stream",
                        step=step,
                        chat_messages=chat_messages,
                        tool_call=tool_call,
                        usage=usage,
                        max_steps=max_steps,
                        output_parts=output_parts,
                    )
                    try:
                        result_message = await self._execute_tool_call(tool_call, by_name)
                        if self._last_activation:
                            active_names.update(self._last_activation)
                            self._active_tool_names = set(active_names)
                    finally:
                        self._approval_cursor = None
                    if text_protocol:
                        result_message = self._text_tool_result_message(
                            tool_call, result_message
                        )
                    chat_messages.append(cast(ChatCompletionMessageParam, result_message))
                if duplicate_tool_call:
                    break
            # Budget exhausted or duplicate call skipped: stream one final
            # answer without tools.
            final_notice = (
                "The repeated tool call was skipped because its result is already "
                "above. Answer using that result without calling tools."
                if duplicate_tool_call
                else "Tool budget exhausted. Answer using the tool results above."
            )
            chat_messages.append(
                cast(
                    ChatCompletionMessageParam,
                    {"role": "system", "content": final_notice},
                )
            )
            current_active = self._bindings_for_names(bindings, active_names)
            self._sync_tool_system_message(chat_messages, current_active)
            chat_messages = self._fit_context(chat_messages, current_active)
            sink = {}
            async for content in self._astream_turn(chat_messages, tools=None, sink=sink):
                output_parts.append(content)
                yield _content_chunk(self.card, content)
            footer = self._sources_footer(has_output=bool(output_parts))
            if footer:
                output_parts.append(footer)
                yield _content_chunk(self.card, footer)
            _merge_usage(usage, sink.get("usage"))
            generation_span.update(
                output="".join(output_parts), usage_details=_usage_details(usage)
            )
            yield _stop_chunk(self.card)
            if usage:
                yield _usage_chunk(self.card, usage)

    async def _astream_turn(
        self,
        chat_messages: list[ChatCompletionMessageParam],
        *,
        tools: list[ChatCompletionFunctionToolParam] | None,
        sink: dict[str, Any],
    ):
        """Stream one completion, yielding content tokens and filling ``sink``.

        ``sink["tool_calls"]`` and ``sink["usage"]`` are populated from the
        streamed deltas so the caller can decide whether to run tools or finish.
        """
        kwargs: dict[str, Any] = {
            "model": self._model(),
            "messages": chat_messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            **self._completion_limits(),
        }
        if tools is not None:
            kwargs.update(tools=tools, tool_choice="auto", parallel_tool_calls=False)
        stream = cast(
            AsyncStream[ChatCompletionChunk],
            await self._client.chat.completions.create(**kwargs),
        )
        tool_call_deltas: dict[int, dict[str, Any]] = {}
        try:
            async for chunk in stream:
                data = chunk.model_dump()
                if data.get("usage"):
                    sink["usage"] = data["usage"]
                choices = data.get("choices") or []
                if not choices:
                    continue
                finish_reason = choices[0].get("finish_reason")
                if finish_reason:
                    sink["finish_reason"] = finish_reason
                delta = choices[0].get("delta") or {}
                for tool_delta in delta.get("tool_calls") or []:
                    _merge_tool_call_delta(tool_call_deltas, tool_delta)
                content = delta.get("content")
                if content:
                    yield content
        finally:
            sink["tool_calls"] = _tool_calls_from_deltas(tool_call_deltas)
            close = getattr(stream, "close", None) or getattr(stream, "aclose", None)
            if close is not None:
                await close()

    async def _astream_plain(
        self,
        messages: list[dict[str, Any]],
        catalog_bindings: list[_ToolBinding] | None = None,
    ):
        chat_messages = self._fit_context(
            self._chat_messages(messages, catalog_bindings=catalog_bindings)
        )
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
                    **self._completion_limits(),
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


def _merge_tool_call_delta(
    acc: dict[int, dict[str, Any]], delta: dict[str, Any]
) -> None:
    """Fold one streamed ``tool_calls`` delta into the per-index accumulator."""
    index = delta.get("index", 0)
    slot = acc.setdefault(
        index,
        {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
    )
    if delta.get("id"):
        slot["id"] = delta["id"]
    if delta.get("type"):
        slot["type"] = delta["type"]
    function = delta.get("function") or {}
    if function.get("name"):
        slot["function"]["name"] = function["name"]
    if function.get("arguments"):
        slot["function"]["arguments"] += function["arguments"]


def _tool_calls_from_deltas(acc: dict[int, dict[str, Any]]) -> list[Any]:
    return [
        SimpleNamespace(
            id=slot["id"],
            type=slot["type"],
            function=SimpleNamespace(
                name=slot["function"]["name"],
                arguments=slot["function"]["arguments"],
            ),
        )
        for _, slot in sorted(acc.items())
    ]


def _assistant_tool_message(message: Any, tool_calls: list[Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "role": "assistant",
        "tool_calls": [
            {
                "id": tool_call.id,
                "type": "function",
                "function": {
                    "name": tool_call.function.name,
                    "arguments": tool_call.function.arguments,
                },
            }
            for tool_call in tool_calls
        ],
    }
    if message.content:
        payload["content"] = message.content
    return payload


def _tool_message(call_id: str | None, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _content_chunk(card: AgentCard, content: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{card.id}",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
    }


def _stop_chunk(card: AgentCard) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{card.id}",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }


def _usage_chunk(card: AgentCard, usage: dict[str, int]) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{card.id}",
        "object": "chat.completion.chunk",
        "choices": [],
        "usage": usage,
    }
