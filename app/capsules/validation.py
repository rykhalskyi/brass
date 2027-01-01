"""Deterministic structured-output validation for capsule-bound agent steps."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .json_repair import JsonRepair, JsonRepairCandidate, repair_candidates
from .schema import Capsule

MAX_PLAN_HANDOFF_CHARS = 1900
MAX_ROOT_CAUSE_CHARS = 1000
MAX_EDITS = 5
MAX_CONSTRAINTS = 10
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_LINE_RE = re.compile(r"^(\d+): (.*)$")
_SPAN_RE = re.compile(r"^(\d+)\s*-\s*(\d+)$")
_LINE_NUMBER_PREFIX_RE = re.compile(r"^\s*(\d+):[ \t]?(.*)$")
_CODE_TOKEN_RE = re.compile(
    r"""
    (?P<string>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")
  | (?P<number>\d+(?:\.\d+)?)
  | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<space>\s+)
  | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)


class CapsuleOutputError(ValueError):
    """Raised when a capsule-bound agent output violates its contract."""


@dataclass(frozen=True)
class CapsuleRepair:
    kind: str
    detail: str

    def describe(self) -> str:
        return self.detail

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "description": self.describe(),
        }


@dataclass(frozen=True)
class CapsuleOutputValidation:
    structured: dict[str, Any]
    handoff: str
    repairs: tuple[JsonRepair | CapsuleRepair, ...] = ()


def _strip_json_fences(output: str) -> str:
    text = (output or "").strip()
    if not text:
        raise CapsuleOutputError("agent output is empty")
    fence = _FENCED_JSON_RE.search(text)
    if fence:
        text = fence.group(1).strip()
    return text


def _parse_json_candidate(
    candidate: JsonRepairCandidate,
) -> tuple[Any, tuple[JsonRepair, ...]]:
    try:
        return json.loads(candidate.text), candidate.repairs
    except json.JSONDecodeError as exc:
        if not exc.msg.startswith("Invalid control character"):
            raise
        payload = json.loads(candidate.text, strict=False)
        repair = JsonRepair("control_char", None, "", "")
        return payload, (*candidate.repairs, repair)


def _trim_trailing_json_object(text: str) -> str | None:
    """Return the first complete top-level JSON object, ignoring trailing text."""
    if not text.startswith("{"):
        return None
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                candidate = text[: index + 1]
                return candidate if candidate != text else None
    return None


def _parse_json_output_candidates(
    output: str,
) -> list[tuple[dict[str, Any], tuple[JsonRepair, ...]]]:
    text = _strip_json_fences(output)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        original_error: json.JSONDecodeError | None = exc
    else:
        if not isinstance(payload, dict):
            raise CapsuleOutputError("structured output must be a JSON object")
        return [(payload, ())]

    base_repairs: tuple[JsonRepair, ...] = ()
    if original_error is not None and original_error.msg == "Extra data":
        trimmed = _trim_trailing_json_object(text)
        if trimmed is not None:
            base_repairs = (
                JsonRepair(
                    "trailing_text",
                    len(trimmed),
                    text[len(trimmed) :],
                    "",
                ),
            )
            text = trimmed

    parsed: list[tuple[dict[str, Any], tuple[JsonRepair, ...]]] = []
    saw_non_object = False
    for candidate in repair_candidates(text):
        try:
            payload, repairs = _parse_json_candidate(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            saw_non_object = True
            continue
        parsed.append((payload, (*base_repairs, *repairs)))
    if parsed:
        return parsed
    if saw_non_object:
        raise CapsuleOutputError("structured output must be a JSON object")
    assert original_error is not None
    raise CapsuleOutputError(
        f"malformed structured output JSON: {original_error}"
    ) from original_error


def _parse_json_output(output: str) -> dict[str, Any]:
    return _parse_json_output_candidates(output)[0][0]


def _capsule_source_lines(capsule: Capsule) -> dict[int, str]:
    lines: dict[int, str] = {}
    for item in capsule.evidence:
        if item.kind != "source" or item.file != capsule.target.file:
            continue
        for raw_line in item.text.splitlines():
            match = _LINE_RE.match(raw_line)
            if match:
                lines[int(match.group(1))] = match.group(2)
    return lines


def _unique_find_span(
    source_lines: dict[int, str],
    target: Any,
    find: str,
) -> tuple[int, int] | None:
    """Resolve a whitespace-insensitive find block to one evidence line range."""
    wanted = _code_tokens(find)
    if not wanted:
        return None
    line_numbers = sorted(
        number
        for number in source_lines
        if target.span.start <= number <= target.span.end
    )
    line_tokens = {
        number: _code_tokens(source_lines[number], {number})
        for number in line_numbers
    }
    matches: list[tuple[int, int]] = []
    for start_index, start_line in enumerate(line_numbers):
        if not line_tokens[start_line]:
            continue
        tokens: list[str] = []
        for end_index in range(start_index, len(line_numbers)):
            end_line = line_numbers[end_index]
            if end_index > start_index and end_line != line_numbers[end_index - 1] + 1:
                break
            tokens.extend(line_tokens[end_line])
            if len(tokens) > len(wanted):
                break
            if tokens == wanted and line_tokens[end_line]:
                matches.append((start_line, end_line))
    if len(matches) != 1:
        return None
    return matches[0]


def _retry_evidence_range(capsule: Capsule, message: str) -> tuple[int, int] | None:
    match = re.search(r"for lines (\d+)-(\d+)", message)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = re.search(
        r"lines (\d+)-(\d+) is outside capsule target span (\d+)-(\d+)",
        message,
    )
    if match:
        return int(match.group(3)), int(match.group(4))
    if re.search(r"line \d+ is not present in capsule evidence", message):
        return capsule.target.span.start, capsule.target.span.end
    return None


def capsule_retry_prompt(capsule: Capsule, error: Exception) -> str:
    """Build a bounded local-model repair instruction for rejected capsule output."""
    message = str(error)
    lines = _capsule_source_lines(capsule)
    evidence = ""
    evidence_range = _retry_evidence_range(capsule, message)
    if evidence_range is None and capsule.task.output_contract == "root_cause_plan_v1":
        if "find" in message.lower():
            evidence_range = (capsule.target.span.start, capsule.target.span.end)
    if evidence_range is not None:
        start, end = evidence_range
        selected = [
            f"{number}: {lines[number]}"
            for number in range(start, end + 1)
            if number in lines
        ]
        if selected:
            evidence = (
                f"\nExpected capsule evidence for lines {start}-{end}:\n"
                + "\n".join(selected)
            )
    if capsule.task.output_contract == "root_cause_report_v1":
        return (
            f"Your previous root-cause report was rejected: {message}\n"
            "Return ONLY one corrected root_cause_report_v1 JSON object with "
            "root_cause, evidence_ids, and optional suggested_change.\n"
            "Do NOT output code patches, edits, file, lines, symbol, or "
            "constraints; the developer works from the capsule and repository."
            f"{evidence}"
        )
    if capsule.task.output_contract == "root_cause_plan_v1":
        return (
            f"Your previous plan was rejected: {message}\n"
            "Return ONLY one corrected root_cause_plan_v1 JSON object with "
            "root_cause, evidence_ids, and edits.\n"
            "Each edit has only find, replace, and optional description. Do NOT "
            "output file, lines, symbol, or constraints; the workflow fills those "
            "from the capsule.\n"
            "Copy existing code lines from the capsule evidence into find (line "
            "numbers and approximate indentation are fine), and write the "
            "replacement code without line-number prefixes into replace."
            f"{evidence}"
        )
    symbol_hint = ""
    lowered = message.lower()
    if "symbol" in lowered or "file" in lowered:
        valid_symbols = ", ".join(sorted(_capsule_symbols(capsule))[:12])
        symbol_hint = (
            f"\nCapsule target file: {capsule.target.file}\n"
            f"Valid capsule symbol ids: {valid_symbols}"
        )
    return (
        f"Your previous capsule output was rejected: {message}\n"
        "Return ONLY one corrected root_cause_v1 JSON object.\n"
        "Do not count line numbers manually: use the numbers printed in the capsule "
        "evidence. Copy every complete line for your chosen start-end range exactly "
        "into find, including trailing keywords such as then/do/end. replace must be "
        "valid syntax and must not duplicate or drop existing conditions."
        f"{symbol_hint}{evidence}"
    )


def _code_tokens(text: str, line_numbers: set[int] | None = None) -> list[str]:
    """Tokenize source text for whitespace-insensitive plan validation.

    Whitespace and line boundaries are ignored; string literals remain exact.
    Optional ``N: `` evidence prefixes are stripped when N is in the expected
    line-number set.
    """
    lines: list[str] = []
    for raw_line in text.replace("\r\n", "\n").split("\n"):
        match = _LINE_NUMBER_PREFIX_RE.match(raw_line)
        if match is not None and (
            line_numbers is None or int(match.group(1)) in line_numbers
        ):
            raw_line = match.group(2)
        lines.append(raw_line)
    tokens: list[str] = []
    for match in _CODE_TOKEN_RE.finditer("\n".join(lines)):
        if match.lastgroup == "space":
            continue
        tokens.append(match.group(0))
    return tokens


def _capsule_symbols(capsule: Capsule) -> set[str]:
    symbols = {capsule.target.id}
    for item in capsule.evidence:
        if item.symbol:
            symbols.add(item.symbol)
    for relation in capsule.relations:
        target = relation.get("target")
        if isinstance(target, str):
            symbols.add(target)
    for test in capsule.tests:
        test_id = test.get("id")
        if isinstance(test_id, str):
            symbols.add(test_id)
    return symbols


def _normalize_file(raw: str, target_file: str) -> str:
    value = raw.strip()
    for prefix in ("/workspace/repo/", "repo/"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
    while value.startswith("./"):
        value = value[2:]
    if value != target_file:
        raise CapsuleOutputError(
            f"proposed edit file {raw!r} is outside capsule target file {target_file!r}; "
            f"use the exact capsule target file {target_file!r}"
        )
    return value


def _normalize_code_text(
    raw: str,
    *,
    context: str,
) -> tuple[str, CapsuleRepair | None]:
    text = raw.replace("\r\n", "\n")
    stripped = text.strip()
    if (
        len(stripped) >= 2
        and stripped.startswith('"')
        and stripped.endswith('"')
        and "\\n" in stripped
    ):
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, str):
            return (
                decoded.replace("\r\n", "\n"),
                CapsuleRepair(
                    kind="quoted_snippet",
                    detail=f"decoded quoted code snippet in {context}",
                ),
            )
    return text, None


def _strip_replace_line_prefixes(
    raw: str,
    start: int,
    end: int,
) -> tuple[str, bool]:
    """Strip copied evidence line numbers only for an exact full-span block.

    Requiring every non-empty line to be prefixed and the numbers to equal the
    resolved source span avoids silently eating code such as Pascal labels or
    dictionary entries that happen to start with ``N:``.
    """
    text = raw.replace("\r\n", "\n")
    lines = text.split("\n")
    nonempty = [(index, line) for index, line in enumerate(lines) if line.strip()]
    if not nonempty:
        return text, False
    cleaned = list(lines)
    numbers: list[int] = []
    for index, line in nonempty:
        match = _LINE_NUMBER_PREFIX_RE.match(line)
        if match is None:
            return text, False
        numbers.append(int(match.group(1)))
        cleaned[index] = match.group(2)
    if numbers != list(range(start, end + 1)):
        return text, False
    return "\n".join(cleaned), True


def _evidence_line_range(item: Any) -> tuple[int, int] | None:
    raw = str(getattr(item, "lines", "") or "").strip()
    match = _SPAN_RE.match(raw)
    if match:
        return int(match.group(1)), int(match.group(2))
    return None


def _symbol_for_span(capsule: Capsule, start: int, end: int) -> str:
    best: tuple[int, str] | None = None
    for item in capsule.evidence:
        if item.file != capsule.target.file or not item.symbol:
            continue
        span = _evidence_line_range(item)
        if span is None or span[0] > start or span[1] < end:
            continue
        size = span[1] - span[0]
        if best is None or size < best[0]:
            best = (size, item.symbol)
    if best is not None:
        return best[1]
    return capsule.target.id


def _validate_root_cause_v1(
    capsule: Capsule,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], tuple[CapsuleRepair, ...]]:
    allowed_top = {"root_cause", "evidence_ids", "proposed_edits", "constraints"}
    unknown = sorted(set(payload) - allowed_top)
    if unknown:
        raise CapsuleOutputError(
            f"structured output has unknown field(s): {', '.join(unknown)}"
        )
    for key in ("root_cause", "evidence_ids", "proposed_edits", "constraints"):
        if key not in payload:
            raise CapsuleOutputError(f"structured output is missing required field {key!r}")

    root_cause = payload["root_cause"]
    if not isinstance(root_cause, str) or not root_cause.strip():
        raise CapsuleOutputError("root_cause must be a non-empty string")
    root_cause = root_cause.strip()
    if len(root_cause) > MAX_ROOT_CAUSE_CHARS:
        raise CapsuleOutputError(
            f"root_cause exceeds {MAX_ROOT_CAUSE_CHARS} characters"
        )

    evidence_ids = payload["evidence_ids"]
    if not isinstance(evidence_ids, list) or not evidence_ids:
        raise CapsuleOutputError("evidence_ids must be a non-empty list")
    known_evidence = {item.id for item in capsule.evidence}
    validated_evidence_ids: list[str] = []
    for entry in evidence_ids:
        if not isinstance(entry, str) or not entry.strip():
            raise CapsuleOutputError("evidence_ids entries must be non-empty strings")
        evidence_id = entry.strip()
        if evidence_id not in known_evidence:
            raise CapsuleOutputError(
                f"evidence id {evidence_id!r} does not exist in the capsule"
            )
        validated_evidence_ids.append(evidence_id)

    constraints = payload["constraints"]
    if not isinstance(constraints, list):
        raise CapsuleOutputError("constraints must be a list of strings")
    if len(constraints) > MAX_CONSTRAINTS:
        raise CapsuleOutputError(f"constraints exceeds {MAX_CONSTRAINTS} items")
    validated_constraints: list[str] = []
    for entry in constraints:
        if not isinstance(entry, str) or not entry.strip():
            raise CapsuleOutputError("constraints entries must be non-empty strings")
        value = entry.strip()
        if len(value) > 200:
            raise CapsuleOutputError("constraints entry exceeds 200 characters")
        validated_constraints.append(value)

    proposed_edits = payload["proposed_edits"]
    if not isinstance(proposed_edits, list) or not proposed_edits:
        raise CapsuleOutputError("proposed_edits must be a non-empty list")
    if len(proposed_edits) > MAX_EDITS:
        raise CapsuleOutputError(f"proposed_edits exceeds {MAX_EDITS} items")
    source_lines = _capsule_source_lines(capsule)
    symbols = _capsule_symbols(capsule)
    target = capsule.target
    validated_edits: list[dict[str, Any]] = []
    plan_repairs: list[CapsuleRepair] = []
    for index, raw_edit in enumerate(proposed_edits):
        context = f"proposed_edits[{index}]"
        if not isinstance(raw_edit, dict):
            raise CapsuleOutputError(f"{context} must be an object")
        allowed_edit = {"file", "symbol", "lines", "find", "replace", "description"}
        unknown_edit = sorted(set(raw_edit) - allowed_edit)
        if unknown_edit:
            raise CapsuleOutputError(
                f"{context} has unknown field(s): {', '.join(unknown_edit)}"
            )
        for key in ("file", "lines", "find", "replace"):
            if key not in raw_edit:
                raise CapsuleOutputError(f"{context} is missing required field {key!r}")
        if not isinstance(raw_edit["file"], str):
            raise CapsuleOutputError(f"{context}.file must be a string")
        file_name = _normalize_file(raw_edit["file"], target.file)
        lines_value = raw_edit["lines"]
        if not isinstance(lines_value, str):
            raise CapsuleOutputError(f"{context}.lines must be a 'start-end' string")
        span_match = _SPAN_RE.match(lines_value.strip())
        if not span_match:
            raise CapsuleOutputError(f"{context}.lines must use 'start-end' format")
        start = int(span_match.group(1))
        end = int(span_match.group(2))
        if start < 1 or end < start:
            raise CapsuleOutputError(f"{context}.lines range is invalid")
        if start < target.span.start or end > target.span.end:
            raise CapsuleOutputError(
                f"{context}.lines {start}-{end} is outside capsule target span "
                f"{target.span.start}-{target.span.end}"
            )
        expected_lines: list[str] = []
        for line_number in range(start, end + 1):
            if line_number not in source_lines:
                raise CapsuleOutputError(
                    f"{context}.lines line {line_number} is not present in capsule evidence"
                )
            expected_lines.append(source_lines[line_number])
        find = raw_edit["find"]
        replace = raw_edit["replace"]
        if not isinstance(find, str) or not isinstance(replace, str):
            raise CapsuleOutputError(f"{context}.find and .replace must be strings")
        if not find.strip():
            raise CapsuleOutputError(f"{context}.find must not be empty")
        reserved_markers = ("FIND_START", "FIND_END", "REPLACE_START", "REPLACE_END")
        for marker in reserved_markers:
            if marker in find:
                raise CapsuleOutputError(f"{context}.find contains reserved markers")
            if marker in replace:
                raise CapsuleOutputError(
                    f"{context}.replace contains reserved markers"
                )
        normalized_find = find.replace("\r\n", "\n").strip("\n")
        expected_find = "\n".join(expected_lines).replace("\r\n", "\n").strip("\n")
        # Models routinely normalize whitespace, line breaks, indentation and
        # optional evidence line-number prefixes when copying code. Compare the
        # actual code tokens instead, but keep the canonical source text in the
        # plan so the developer patch still matches the repository exactly.
        expected_line_numbers = set(range(start, end + 1))
        comparable_find = _code_tokens(normalized_find, expected_line_numbers)
        comparable_expected = _code_tokens(expected_find, expected_line_numbers)
        if comparable_find != comparable_expected:
            resolved = _unique_find_span(source_lines, target, find)
            if resolved is None:
                raise CapsuleOutputError(
                    f"{context}.find does not match capsule evidence for lines {start}-{end}"
                )
            declared_start, declared_end = start, end
            start, end = resolved
            expected_lines = [
                source_lines[line_number] for line_number in range(start, end + 1)
            ]
            expected_find = (
                "\n".join(expected_lines).replace("\r\n", "\n").strip("\n")
            )
            plan_repairs.append(
                CapsuleRepair(
                    kind="line_span",
                    detail=(
                        f"resolved {context}.find to capsule evidence lines "
                        f"{start}-{end} (model declared {declared_start}-{declared_end})"
                    ),
                )
            )
        if len(find) > 2000 or len(replace) > 2000:
            raise CapsuleOutputError(f"{context} find/replace exceeds 2000 characters")
        normalized_replace, stripped_prefixes = _strip_replace_line_prefixes(
            replace, start, end
        )
        if stripped_prefixes:
            replace = normalized_replace
            plan_repairs.append(
                CapsuleRepair(
                    kind="line_prefix",
                    detail=f"stripped evidence line-number prefixes from {context}.replace",
                )
            )
        symbol: str | None = None
        if "symbol" in raw_edit and raw_edit["symbol"] is not None:
            if not isinstance(raw_edit["symbol"], str) or not raw_edit["symbol"].strip():
                raise CapsuleOutputError(f"{context}.symbol must be a non-empty string")
            symbol = raw_edit["symbol"].strip()
            if symbol not in symbols:
                raise CapsuleOutputError(
                    f"{context}.symbol {symbol!r} does not exist in the capsule; "
                    f"use the exact capsule symbol id such as {target.id!r}"
                )
        description: str | None = None
        if "description" in raw_edit and raw_edit["description"] is not None:
            if not isinstance(raw_edit["description"], str):
                raise CapsuleOutputError(f"{context}.description must be a string")
            description = raw_edit["description"].strip()
            if len(description) > 300:
                raise CapsuleOutputError(f"{context}.description exceeds 300 characters")
        edit: dict[str, Any] = {
            "file": file_name,
            "lines": f"{start}-{end}",
            "find": expected_find,
            "replace": replace.replace("\r\n", "\n"),
        }
        if symbol:
            edit["symbol"] = symbol
        if description:
            edit["description"] = description
        validated_edits.append(edit)

    return (
        {
            "contract": "root_cause_v1",
            "root_cause": root_cause,
            "evidence_ids": validated_evidence_ids,
            "proposed_edits": validated_edits,
            "constraints": validated_constraints,
        },
        tuple(plan_repairs),
    )


def _validate_root_cause_plan_v1(
    capsule: Capsule,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], tuple[CapsuleRepair, ...]]:
    """Validate minimal planner output and fill deterministic capsule fields."""

    allowed_top = {"root_cause", "evidence_ids", "edits"}
    unknown = sorted(set(payload) - allowed_top)
    if unknown:
        raise CapsuleOutputError(
            f"structured output has unknown field(s): {', '.join(unknown)}"
        )
    for key in ("root_cause", "evidence_ids", "edits"):
        if key not in payload:
            raise CapsuleOutputError(f"structured output is missing required field {key!r}")

    root_cause = payload["root_cause"]
    if not isinstance(root_cause, str) or not root_cause.strip():
        raise CapsuleOutputError("root_cause must be a non-empty string")
    root_cause = root_cause.strip()
    if len(root_cause) > MAX_ROOT_CAUSE_CHARS:
        raise CapsuleOutputError(
            f"root_cause exceeds {MAX_ROOT_CAUSE_CHARS} characters"
        )

    evidence_ids = payload["evidence_ids"]
    if not isinstance(evidence_ids, list) or not evidence_ids:
        raise CapsuleOutputError("evidence_ids must be a non-empty list")
    known_evidence = {item.id for item in capsule.evidence}
    validated_evidence_ids: list[str] = []
    for entry in evidence_ids:
        if not isinstance(entry, str) or not entry.strip():
            raise CapsuleOutputError("evidence_ids entries must be non-empty strings")
        evidence_id = entry.strip()
        if evidence_id not in known_evidence:
            raise CapsuleOutputError(
                f"evidence id {evidence_id!r} does not exist in the capsule"
            )
        validated_evidence_ids.append(evidence_id)

    raw_edits = payload["edits"]
    if not isinstance(raw_edits, list) or not raw_edits:
        raise CapsuleOutputError("edits must be a non-empty list")
    if len(raw_edits) > MAX_EDITS:
        raise CapsuleOutputError(f"edits exceeds {MAX_EDITS} items")

    source_lines = _capsule_source_lines(capsule)
    target = capsule.target
    validated_edits: list[dict[str, Any]] = []
    plan_repairs: list[CapsuleRepair] = []
    reserved_markers = ("FIND_START", "FIND_END", "REPLACE_START", "REPLACE_END")
    for index, raw_edit in enumerate(raw_edits):
        context = f"edits[{index}]"
        if not isinstance(raw_edit, dict):
            raise CapsuleOutputError(f"{context} must be an object")
        allowed_edit = {"find", "replace", "description"}
        unknown_edit = sorted(set(raw_edit) - allowed_edit)
        if unknown_edit:
            raise CapsuleOutputError(
                f"{context} has unknown field(s): {', '.join(unknown_edit)}"
            )
        for key in ("find", "replace"):
            if key not in raw_edit:
                raise CapsuleOutputError(f"{context} is missing required field {key!r}")
        if not isinstance(raw_edit["find"], str) or not isinstance(
            raw_edit["replace"], str
        ):
            raise CapsuleOutputError(f"{context}.find and .replace must be strings")
        find, find_repair = _normalize_code_text(raw_edit["find"], context=f"{context}.find")
        if find_repair is not None:
            plan_repairs.append(find_repair)
        if not find.strip():
            raise CapsuleOutputError(f"{context}.find must not be empty")
        replace, replace_repair = _normalize_code_text(
            raw_edit["replace"], context=f"{context}.replace"
        )
        if replace_repair is not None:
            plan_repairs.append(replace_repair)
        for marker in reserved_markers:
            if marker in find:
                raise CapsuleOutputError(f"{context}.find contains reserved markers")
            if marker in replace:
                raise CapsuleOutputError(
                    f"{context}.replace contains reserved markers"
                )
        resolved = _unique_find_span(source_lines, target, find)
        if resolved is None:
            raise CapsuleOutputError(
                f"{context}.find does not match capsule evidence in target span "
                f"{target.span.start}-{target.span.end}"
            )
        start, end = resolved
        expected_find = (
            "\n".join(source_lines[number] for number in range(start, end + 1))
            .replace("\r\n", "\n")
            .strip("\n")
        )
        replace, stripped_prefixes = _strip_replace_line_prefixes(replace, start, end)
        if stripped_prefixes:
            plan_repairs.append(
                CapsuleRepair(
                    kind="line_prefix",
                    detail=f"stripped evidence line-number prefixes from {context}.replace",
                )
            )
        if len(find) > 2000 or len(replace) > 2000:
            raise CapsuleOutputError(f"{context} find/replace exceeds 2000 characters")
        description: str | None = None
        if "description" in raw_edit and raw_edit["description"] is not None:
            if not isinstance(raw_edit["description"], str):
                raise CapsuleOutputError(f"{context}.description must be a string")
            description = raw_edit["description"].strip()
            if len(description) > 300:
                raise CapsuleOutputError(f"{context}.description exceeds 300 characters")
        edit: dict[str, Any] = {
            "file": target.file,
            "lines": f"{start}-{end}",
            "symbol": _symbol_for_span(capsule, start, end),
            "find": expected_find,
            "replace": replace,
        }
        if description:
            edit["description"] = description
        validated_edits.append(edit)

    constraints: list[str] = []
    for entry in capsule.constraints[:MAX_CONSTRAINTS]:
        if isinstance(entry, str) and entry.strip():
            constraints.append(entry.strip()[:200])

    return (
        {
            "contract": "root_cause_plan_v1",
            "root_cause": root_cause,
            "evidence_ids": validated_evidence_ids,
            "proposed_edits": validated_edits,
            "constraints": constraints,
        },
        tuple(plan_repairs),
    )


def _validate_root_cause_report_v1(
    capsule: Capsule,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], tuple[CapsuleRepair, ...]]:
    """Validate advisory root-cause analysis without requiring a code patch."""

    allowed_top = {"root_cause", "evidence_ids", "suggested_change"}
    unknown = sorted(set(payload) - allowed_top)
    if unknown:
        raise CapsuleOutputError(
            f"structured output has unknown field(s): {', '.join(unknown)}"
        )
    for key in ("root_cause", "evidence_ids"):
        if key not in payload:
            raise CapsuleOutputError(f"structured output is missing required field {key!r}")

    root_cause = payload["root_cause"]
    if not isinstance(root_cause, str) or not root_cause.strip():
        raise CapsuleOutputError("root_cause must be a non-empty string")
    root_cause = root_cause.strip()
    if len(root_cause) > MAX_ROOT_CAUSE_CHARS:
        raise CapsuleOutputError(
            f"root_cause exceeds {MAX_ROOT_CAUSE_CHARS} characters"
        )

    evidence_ids = payload["evidence_ids"]
    if not isinstance(evidence_ids, list) or not evidence_ids:
        raise CapsuleOutputError("evidence_ids must be a non-empty list")
    known_evidence = {item.id for item in capsule.evidence}
    validated_evidence_ids: list[str] = []
    for entry in evidence_ids:
        if not isinstance(entry, str) or not entry.strip():
            raise CapsuleOutputError("evidence_ids entries must be non-empty strings")
        evidence_id = entry.strip()
        if evidence_id not in known_evidence:
            raise CapsuleOutputError(
                f"evidence id {evidence_id!r} does not exist in the capsule"
            )
        validated_evidence_ids.append(evidence_id)

    structured: dict[str, Any] = {
        "contract": "root_cause_report_v1",
        "root_cause": root_cause,
        "evidence_ids": validated_evidence_ids,
    }
    if "suggested_change" in payload and payload["suggested_change"] is not None:
        suggested = payload["suggested_change"]
        if not isinstance(suggested, str):
            raise CapsuleOutputError("suggested_change must be a string")
        text = suggested.strip()
        if len(text) > 1000:
            raise CapsuleOutputError("suggested_change exceeds 1000 characters")
        if text:
            structured["suggested_change"] = text
    return structured, ()


def render_validated_report(validated: dict[str, Any]) -> str:
    """Render advisory root-cause analysis for user-visible diagnostics."""

    summary = re.sub(r"\s+", " ", str(validated["root_cause"])).strip()
    lines = [
        "ROOT_CAUSE_READY",
        f"SUMMARY: {summary}",
        f"EVIDENCE: {', '.join(validated['evidence_ids'])}",
    ]
    suggested = validated.get("suggested_change")
    if suggested:
        lines.append(f"SUGGESTED_CHANGE: {suggested}")
    rendered = "\n".join(lines) + "\n"
    if len(rendered) > MAX_PLAN_HANDOFF_CHARS:
        raise CapsuleOutputError(
            f"root-cause report handoff exceeds {MAX_PLAN_HANDOFF_CHARS} characters"
        )
    return rendered


def render_validated_plan(validated: dict[str, Any], capsule: Capsule) -> str:
    """Render a validated root_cause_v1 plan as the bounded developer handoff."""

    summary = re.sub(r"\s+", " ", str(validated["root_cause"])).strip()
    lines = [
        "PLAN_READY",
        f"SUMMARY: {summary}",
        f"EVIDENCE: {', '.join(validated['evidence_ids'])}",
        "NOTE: Suggested edit; verify lines in the repository before applying.",
    ]
    constraints = validated.get("constraints") or []
    if constraints:
        lines.append("CONSTRAINTS: " + "; ".join(constraints))
    for index, edit in enumerate(validated["proposed_edits"], start=1):
        lines.extend(
            [
                f"STEP {index}",
                f"FILE: /workspace/repo/{edit['file']}",
                f"LINES: {edit['lines']}",
                f"SYMBOL: {edit.get('symbol') or capsule.target.id}",
                "FIND_START",
                edit["find"],
                "FIND_END",
                "REPLACE_START",
                edit["replace"],
                "REPLACE_END",
            ]
        )
    rendered = "\n".join(lines) + "\n"
    if len(rendered) > MAX_PLAN_HANDOFF_CHARS:
        raise CapsuleOutputError(
            f"validated plan handoff exceeds {MAX_PLAN_HANDOFF_CHARS} characters"
        )
    return rendered


def validate_capsule_output_with_meta(
    contract: str,
    output: str,
    capsule: Capsule,
) -> CapsuleOutputValidation:
    """Validate agent output and report any deterministic JSON repairs."""

    name = (contract or "").strip()
    report_contract = False
    if name == "root_cause_v1":
        validator = _validate_root_cause_v1
    elif name == "root_cause_plan_v1":
        validator = _validate_root_cause_plan_v1
    elif name == "root_cause_report_v1":
        validator = _validate_root_cause_report_v1
        report_contract = True
    else:
        raise CapsuleOutputError(f"unsupported capsule output contract: {contract!r}")
    first_error: CapsuleOutputError | None = None
    for payload, repairs in _parse_json_output_candidates(output):
        try:
            validated, plan_repairs = validator(capsule, payload)
            handoff = (
                render_validated_report(validated)
                if report_contract
                else render_validated_plan(validated, capsule)
            )
        except CapsuleOutputError as exc:
            if first_error is None:
                first_error = exc
            continue
        return CapsuleOutputValidation(
            structured=validated,
            handoff=handoff,
            repairs=(*repairs, *plan_repairs),
        )
    assert first_error is not None
    raise first_error


def validate_capsule_output(
    contract: str,
    output: str,
    capsule: Capsule,
) -> tuple[dict[str, Any], str]:
    """Validate agent output against the capsule task contract.

    Returns ``(structured_result, rendered_handoff)``.
    """

    validation = validate_capsule_output_with_meta(contract, output, capsule)
    return validation.structured, validation.handoff
