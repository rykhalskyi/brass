"""Safe workflow condition and template expressions.

Supports `$state.<path>` references with comparisons, boolean operators and
membership tests. Expressions are parsed with `ast` and evaluated against an
explicit allowlist, never with `eval` on arbitrary Python.
"""

import ast
import json
import re
from collections.abc import Mapping
from typing import Any


class ExpressionError(ValueError):
    pass


_STATE_REF = re.compile(
    r"\$state((?:\.[A-Za-z_][A-Za-z0-9_-]*|\[(?:[0-9]+|'[^']*'|\"[^\"]*\"))*)"
)
_SEGMENT = re.compile(r"\.([A-Za-z_][A-Za-z0-9_-]*)|\[([0-9]+|'[^']*'|\"[^\"]*\")\]")


class _Missing:
    pass


_MISSING = _Missing()


def _segments(raw: str) -> list[str | int]:
    result: list[str | int] = []
    for match in _SEGMENT.finditer(raw):
        key, index = match.groups()
        if key is not None:
            result.append(key)
        else:
            if index.startswith(("'", '"')):
                result.append(index[1:-1])
            else:
                result.append(int(index))
    return result


def resolve_path(state: Mapping[str, Any], raw: str) -> Any:
    value: Any = state
    for segment in _segments(raw):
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

    def replace(match: re.Match[str]) -> str:
        name = f"__state_{len(refs)}"
        refs[name] = match.group(1)
        return name

    return _STATE_REF.sub(replace, expression), refs


def _literalize(expression: str) -> str:
    expression = re.sub(r"\btrue\b", "True", expression)
    expression = re.sub(r"\bfalse\b", "False", expression)
    return re.sub(r"\bnull\b", "None", expression)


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
    transformed, refs = _replace_refs(_literalize(expression.strip()))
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
    exact = _STATE_REF.fullmatch(template.strip())
    if exact is not None:
        value = resolve_path(state, exact.group(1))
        return "" if value is _MISSING else value

    def replace(match: re.Match[str]) -> str:
        value = resolve_path(state, match.group(1))
        return "" if value is _MISSING else _stringify(value)

    return _STATE_REF.sub(replace, template)


def render_value(value: Any, state: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        return render_template(value, state)
    if isinstance(value, list):
        return [render_value(item, state) for item in value]
    if isinstance(value, dict):
        return {key: render_value(item, state) for key, item in value.items()}
    return value
