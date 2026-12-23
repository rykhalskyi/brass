"""Deterministic prompt renderer for Brass Context Capsules."""

from __future__ import annotations

import json

from .schema import Capsule

RENDERER_VERSION = "capsule_v1"


def _compact_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def render_capsule(capsule: Capsule) -> str:
    """Render a capsule as a bounded evidence block for one agent step.

    Keeps evidence ids and ``file:line`` visible and never drops target source.
    """

    lines: list[str] = [
        "## Brass Context Capsule",
        f"Renderer: {RENDERER_VERSION}",
        f"Capsule: {capsule.capsule_id} (schema v{capsule.version})",
        f"Builder: {capsule.provenance.builder}",
        f"Adapters: {', '.join(capsule.provenance.adapters) or '(none)'}",
    ]
    if capsule.provenance.parser_versions:
        lines.append(
            "Parser versions: " + _compact_json(capsule.provenance.parser_versions)
        )
    lines.extend(
        [
            "",
            f"Task: {capsule.task.kind}",
            f"Question: {capsule.task.question}",
            f"Output contract: {capsule.task.output_contract}",
        ]
    )
    if capsule.problem.text:
        lines.extend(["", "### Problem", capsule.problem.text])
    lines.extend(
        [
            "",
            "### Target",
            f"{capsule.target.id}",
            (
                f"{capsule.target.language} {capsule.target.kind} at "
                f"{capsule.target.file}:{capsule.target.span.start}-"
                f"{capsule.target.span.end} "
                f"(confidence: {capsule.target.confidence})"
            ),
        ]
    )
    if capsule.target.candidates:
        lines.append("Candidates:")
        for candidate in capsule.target.candidates:
            lines.append(f"- {_compact_json(candidate)}")
    if capsule.constraints:
        lines.extend(["", "### Constraints"])
        lines.extend(f"- {item}" for item in capsule.constraints)
    if capsule.contracts:
        lines.extend(["", "### Contracts"])
        lines.extend(f"- {item}" for item in capsule.contracts)
    if capsule.scope:
        lines.extend(["", "### Scope"])
        for key in sorted(capsule.scope):
            value = capsule.scope[key]
            rendered = value if isinstance(value, str) else _compact_json(value)
            lines.append(f"- {key}: {rendered}")
    lines.extend(["", "### Evidence"])
    if not capsule.evidence:
        lines.append("(no evidence items)")
    for item in capsule.evidence:
        symbol = f" symbol={item.symbol}" if item.symbol else ""
        lines.append(
            f"[{item.id}] {item.kind}{symbol} "
            f"{item.file}:{item.lines} "
            f"(producer={item.producer}, confidence={item.confidence})"
        )
        if item.text:
            lines.append(item.text)
        lines.append("")
    if capsule.relations:
        lines.extend(["### Relations"])
        for relation in capsule.relations:
            parts = [
                f"- {relation.get('relation')}: {relation.get('target')}",
                f"confidence={relation.get('confidence')}",
                f"producer={relation.get('producer')}",
            ]
            if relation.get("evidence"):
                parts.append(f"evidence={relation['evidence']}")
            lines.append(" ".join(parts))
        lines.append("")
    if capsule.tests:
        lines.extend(["### Tests"])
        for test in capsule.tests:
            parts = [f"- {test.get('id')}: {test.get('relation')}"]
            if test.get("evidence"):
                parts.append(f"evidence={test['evidence']}")
            if test.get("file"):
                parts.append(f"file={test['file']}")
            if test.get("lines"):
                parts.append(f"lines={test['lines']}")
            lines.append(" ".join(parts))
        lines.append("")
    budget = capsule.budget
    lines.append(
        "### Budget\n"
        f"used={budget.used_tokens}/{budget.max_tokens} "
        f"truncated={'true' if budget.truncated else 'false'} "
        f"omitted={len(budget.omitted)}"
    )
    lines.extend(
        [
            "",
            "Use ONLY the evidence above as factual code context. Cite evidence ids "
            "(for example E1) and file:line references. If the needed symbol or file "
            "is missing, say so explicitly instead of guessing.",
        ]
    )
    return "\n".join(lines).strip() + "\n"
