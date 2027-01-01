"""Deterministic lexical repair candidates for structured JSON output.

Small local models occasionally emit invalid backslash escapes inside JSON
strings. This module only proposes bounded, deterministic lexical repairs; the
caller still validates the parsed payload against the capsule contract.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product

MAX_REPAIR_CANDIDATES = 8
_VALID_ESCAPES = frozenset('"\\/bfnrtu')


@dataclass(frozen=True)
class JsonRepair:
    kind: str
    offset: int | None
    original: str
    replacement: str

    def describe(self) -> str:
        if self.kind == "apostrophe":
            return f"removed backslash before apostrophe at char {self.offset}"
        if self.kind == "escape":
            return f"escaped literal backslash at char {self.offset}"
        if self.kind == "drop":
            return f"removed invalid backslash at char {self.offset}"
        if self.kind == "control_char":
            return "accepted unescaped control character(s)"
        if self.kind == "trailing_text":
            return f"trimmed trailing text after JSON object at char {self.offset}"
        if self.offset is None:
            return self.kind
        return f"{self.kind} at char {self.offset}"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "offset": self.offset,
            "original": self.original,
            "replacement": self.replacement,
            "description": self.describe(),
        }


@dataclass(frozen=True)
class JsonRepairCandidate:
    text: str
    repairs: tuple[JsonRepair, ...] = ()


def _find_invalid_escapes(text: str) -> list[tuple[int, str]]:
    invalid: list[tuple[int, str]] = []
    in_string = False
    index = 0
    while index < len(text):
        char = text[index]
        if not in_string:
            if char == '"':
                in_string = True
            index += 1
            continue
        if char == "\\":
            if index + 1 >= len(text):
                invalid.append((index, ""))
                index += 1
                continue
            next_char = text[index + 1]
            if next_char in _VALID_ESCAPES:
                index += 2
                continue
            invalid.append((index, next_char))
            index += 1
            continue
        if char == '"':
            in_string = False
        index += 1
    return invalid


def _apply_replacements(
    text: str,
    invalid: list[tuple[int, str]],
    replacements: list[str],
) -> str:
    parts: list[str] = []
    cursor = 0
    for (offset, next_char), replacement in zip(invalid, replacements, strict=True):
        parts.append(text[cursor:offset])
        parts.append(replacement)
        cursor = offset + 1 + len(next_char)
    parts.append(text[cursor:])
    return "".join(parts)


def repair_candidates(
    text: str,
    *,
    limit: int = MAX_REPAIR_CANDIDATES,
) -> list[JsonRepairCandidate]:
    """Return deterministic candidate texts for invalid backslash escapes.

    The first candidate drops the backslash before an apostrophe (common in
    prose) and preserves a literal backslash for other invalid escapes.
    Alternative candidates try the other interpretation, so contract
    validation can choose the one whose exact source text matches the capsule
    evidence. Offsets in ``JsonRepair`` refer to the original input text.

    Candidates are bounded by ``limit`` (default 8). With more than three
    independent two-choice invalid escapes, some mixed interpretations are
    intentionally not explored; validation still fails closed.
    """

    if limit < 1:
        raise ValueError("limit must be at least 1")
    invalid = _find_invalid_escapes(text)
    if not invalid:
        return [JsonRepairCandidate(text=text)]

    choices: list[list[tuple[str, JsonRepair]]] = []
    for offset, next_char in invalid:
        original = "\\" + next_char
        if next_char == "'":
            choices.append(
                [
                    ("'", JsonRepair("apostrophe", offset, original, "'")),
                    ("\\\\'", JsonRepair("escape", offset, original, "\\\\'")),
                ]
            )
        elif next_char == "":
            choices.append([("\\\\", JsonRepair("escape", offset, original, "\\\\"))])
        else:
            choices.append(
                [
                    (
                        "\\\\" + next_char,
                        JsonRepair("escape", offset, original, "\\\\" + next_char),
                    ),
                    (next_char, JsonRepair("drop", offset, original, next_char)),
                ]
            )

    candidates: list[JsonRepairCandidate] = []
    seen: set[str] = set()

    def add_candidate(combination: tuple[tuple[str, JsonRepair], ...]) -> None:
        replacements = [item[0] for item in combination]
        repairs = tuple(item[1] for item in combination)
        candidate_text = _apply_replacements(text, invalid, replacements)
        if candidate_text in seen:
            return
        seen.add(candidate_text)
        candidates.append(JsonRepairCandidate(text=candidate_text, repairs=repairs))

    primary = tuple(options[0] for options in choices)
    add_candidate(primary)
    drop_all = tuple(
        next(
            (option for option in options if option[1].kind in ("apostrophe", "drop")),
            options[0],
        )
        for options in choices
    )
    if len(candidates) < limit:
        add_candidate(drop_all)
    for combination in product(*choices):
        if len(candidates) >= limit:
            break
        add_candidate(combination)
    return candidates
