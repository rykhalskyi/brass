"""Safe workflow condition and template expressions.

Supports `$state.<path>` references with comparisons, boolean operators and
membership tests. Expressions are parsed with `ast` and evaluated against an
explicit allowlist, never with `eval` on arbitrary Python.
"""

import ast
import json
from collections.abc import Mapping
from typing import Any


class ExpressionError(ValueError):
    pass


_STATE_PREFIX = "$state"
_IDENT_START = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_IDENT_CHARS = _IDENT_START | set("0123456789-")
_LITERALS = {"true": "True", "false": "False", "null": "None"}


def _scan_quoted(text: str, start: int) -> int:
    quote = text[start]
    if text.startswith(quote * 3, start):
        delimiter = quote * 3
        i = start + 3
    else:
        delimiter = quote
        i = start + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text.startswith(delimiter, i):
            return i + len(delimiter)
        i += 1
    return len(text)


def _parse_bracket(text: str, start: int) -> tuple[str | int, int] | None:
    if start >= len(text) or text[start] != "[":
        return None
    i = start + 1
    if i < len(text) and text[i].isdigit():
        j = i
        while j < len(text) and text[j].isdigit():
            j += 1
        if j < len(text) and text[j] == "]":
            return int(text[i:j]), j + 1
        return None
    if i < len(text) and text[i] in ("'", '"'):
        end = _scan_quoted(text, i)
        if end <= len(text) and end < len(text) and text[end] == "]":
            literal = text[i:end]
            try:
                value = ast.literal_eval(literal)
            except (SyntaxError, ValueError):
                value = literal[1:-1]
            return str(value), end + 1
    return None


def _parse_state_ref(text: str, start: int) -> tuple[str, int] | None:
    if not text.startswith(_STATE_PREFIX, start):
        return None
    i = start + len(_STATE_PREFIX)
    if i < len(text) and (text[i].isalnum() or text[i] == "_"):
        return None
    body_start = i
    while i < len(text):
        char = text[i]
        if char == ".":
            j = i + 1
            if j >= len(text) or not (text[j].isalpha() or text[j] == "_"):
                return None
            i = j + 1
            while i < len(text) and text[i] in _IDENT_CHARS:
                i += 1
            continue
        if char == "[":
            bracket = _parse_bracket(text, i)
            if bracket is None:
                return None
            i = bracket[1]
            continue
        break
    return text[body_start:i], i


def _parse_segments(raw: str) -> list[str | int]:
    result: list[str | int] = []
    i = 0
    while i < len(raw):
        char = raw[i]
        if char == ".":
            j = i + 1
            while j < len(raw) and raw[j] in _IDENT_CHARS:
                j += 1
            if j > i + 1:
                result.append(raw[i + 1 : j])
            i = j
            continue
        if char == "[":
            bracket = _parse_bracket(raw, i)
            if bracket is None:
                break
            result.append(bracket[0])
            i = bracket[1]
            continue
        i += 1
    return result


class _Missing:
    pass


_MISSING = _Missing()


def resolve_path(state: Mapping[str, Any], raw: str) -> Any:
    value: Any = state
    for segment in _parse_segments(raw):
        if isinstance(segment, int):
            if not isinstance(value, list | tuple) or segment >= len(value):
                return _MISSING
            value = value[segment]
            continue
        if isinstance(value, Mapping):
            if segment in value:
                value = value[segment]
                continue
            structured = value.get("structured")
            if isinstance(structured, Mapping) and segment in structured:
                value = structured[segment]
                continue
            return _MISSING
        if hasattr(value, segment):
            value = getattr(value, segment)
            continue
        return _MISSING
    return value


def _replace_refs(expression: str) -> tuple[str, dict[str, str]]:
    refs: dict[str, str] = {}
    parts: list[str] = []
    i = 0
    while i < len(expression):
        char = expression[i]
        if char in ("'", '"'):
            end = _scan_quoted(expression, i)
            parts.append(expression[i:end])
            i = end
            continue
        if char == "$":
            parsed = _parse_state_ref(expression, i)
            if parsed is not None:
                body, end = parsed
                name = f"__state_{len(refs)}"
                refs[name] = body
                parts.append(name)
                i = end
                continue
        parts.append(char)
        i += 1
    return "".join(parts), refs


def _literalize(expression: str) -> str:
    parts: list[str] = []
    i = 0
    while i < len(expression):
        char = expression[i]
        if char in ("'", '"'):
            end = _scan_quoted(expression, i)
            parts.append(expression[i:end])
            i = end
            continue
        if char in _IDENT_START:
            j = i + 1
            while j < len(expression) and (
                expression[j].isalnum() or expression[j] == "_"
            ):
                j += 1
            word = expression[i:j]
            parts.append(_LITERALS.get(word, word))
            i = j
            continue
        parts.append(char)
        i += 1
    return "".join(parts)


_ALLOWED_NODES = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.UAdd,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Gt,
    ast.GtE,
    ast.Lt,
    ast.LtE,
    ast.In,
    ast.NotIn,
    ast.Is,
    ast.IsNot,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Mod,
    ast.List,
    ast.Tuple,
)


def _parse(expression: str) -> tuple[ast.Expression, dict[str, str]]:
    transformed, refs = _replace_refs(expression.strip())
    transformed = _literalize(transformed)
    try:
        tree = ast.parse(transformed, mode="eval")
    except SyntaxError as exc:
        raise ExpressionError(f"invalid expression: {expression!r}") from exc
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise ExpressionError(f"unsupported expression element in {expression!r}")
        if isinstance(node, ast.Name) and node.id not in refs:
            raise ExpressionError(f"unknown name {node.id!r} in {expression!r}")
    return tree, refs


def validate_expression(expression: str) -> None:
    if not expression or not expression.strip():
        raise ExpressionError("empty expression")
    _parse(expression)


def _eval(node: ast.AST, values: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval(node.body, values)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return values[node.id]
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result: Any = True
            for value in node.values:
                result = _eval(value, values)
                if not result:
                    return result
            return result
        result = False
        for value in node.values:
            result = _eval(value, values)
            if result:
                return result
        return result
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, values)
        if isinstance(node.op, ast.Not):
            return not value
        if isinstance(node.op, ast.USub):
            return -value
        return +value
    if isinstance(node, ast.BinOp):
        left = _eval(node.left, values)
        right = _eval(node.right, values)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return left / right
        return left % right
    if isinstance(node, ast.List):
        return [_eval(item, values) for item in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval(item, values) for item in node.elts)
    if isinstance(node, ast.Compare):
        left = _eval(node.left, values)
        for operator, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval(comparator, values)
            if isinstance(operator, ast.Eq):
                ok = left == right
            elif isinstance(operator, ast.NotEq):
                ok = left != right
            elif isinstance(operator, ast.Gt):
                ok = left > right
            elif isinstance(operator, ast.GtE):
                ok = left >= right
            elif isinstance(operator, ast.Lt):
                ok = left < right
            elif isinstance(operator, ast.LtE):
                ok = left <= right
            elif isinstance(operator, ast.In):
                ok = left in right
            elif isinstance(operator, ast.NotIn):
                ok = left not in right
            elif isinstance(operator, ast.Is):
                ok = left is right
            else:
                ok = left is not right
            if not ok:
                return False
            left = right
        return True
    raise ExpressionError(f"unsupported expression element {type(node).__name__}")


def evaluate_condition(expression: str | None, state: Mapping[str, Any]) -> bool:
    if expression is None:
        return True
    tree, refs = _parse(expression)
    values = {
        name: (None if (value := resolve_path(state, raw)) is _MISSING else value)
        for name, raw in refs.items()
    }
    try:
        return bool(_eval(tree, values))
    except (TypeError, ZeroDivisionError) as exc:
        raise ExpressionError(f"failed to evaluate expression {expression!r}") from exc


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value, default=str)
    return str(value)


def render_template(template: str, state: Mapping[str, Any]) -> Any:
    stripped = template.strip()
    exact = _parse_state_ref(stripped, 0)
    if exact is not None and exact[1] == len(stripped):
        value = resolve_path(state, exact[0])
        return "" if value is _MISSING else value

    parts: list[str] = []
    i = 0
    while i < len(template):
        if template[i] == "$":
            parsed = _parse_state_ref(template, i)
            if parsed is not None:
                body, end = parsed
                value = resolve_path(state, body)
                parts.append("" if value is _MISSING else _stringify(value))
                i = end
                continue
        parts.append(template[i])
        i += 1
    return "".join(parts)


def render_value(value: Any, state: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        return render_template(value, state)
    if isinstance(value, list):
        return [render_value(item, state) for item in value]
    if isinstance(value, dict):
        return {key: render_value(item, state) for key, item in value.items()}
    return value
