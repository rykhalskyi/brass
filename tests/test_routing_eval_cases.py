from pathlib import Path

import yaml

from app.agents.registry import AgentRegistry
from app.config import get_settings

CASES_PATH = Path(__file__).resolve().parent.parent / "tests" / "eval" / "routing_cases.yaml"
ROLES = {"system", "user", "assistant"}


def _cases() -> list[dict]:
    return yaml.safe_load(CASES_PATH.read_text()) or []


def test_routing_cases_are_valid():
    valid_ids = {card.id for card in AgentRegistry.load(get_settings().agents_dir).all()}
    seen: set[str] = set()

    for case in _cases():
        case_id = case["id"]
        assert case_id not in seen, f"duplicate case id: {case_id}"
        seen.add(case_id)

        expected = case["expected"]
        expected_ids = [expected] if isinstance(expected, str) else list(expected)
        assert expected_ids, f"{case_id}: empty expected"
        assert set(expected_ids) <= valid_ids, f"{case_id}: unknown expected {expected_ids}"

        assert case.get("split", "train") in {"train", "holdout"}
        assert isinstance(case.get("unscored", False), bool), f"{case_id}: bad unscored flag"
        assert "prompt" in case or "messages" in case, f"{case_id}: no prompt or messages"

        if "sticky" in case:
            assert case["sticky"] in valid_ids, f"{case_id}: unknown sticky agent"

        for message in case.get("messages", []):
            assert message["role"] in ROLES, f"{case_id}: bad role {message['role']!r}"
            assert isinstance(message["content"], str), f"{case_id}: non-string content"
