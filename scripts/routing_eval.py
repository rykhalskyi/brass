"""Phase-A routing eval: label accuracy + per-tier mismatch report.

Runs the router over ``tests/eval/routing_cases.yaml``. By default it builds the
in-memory index against the live LiteLLM ``embedding-default`` alias (port-forward
the embedder in dev); pass ``--no-embeddings`` to evaluate Tier 0 only.

Usage:
    uv run python scripts/routing_eval.py
    uv run python scripts/routing_eval.py --no-embeddings
    uv run python scripts/routing_eval.py --threshold 0.4
"""

import argparse
import asyncio
from collections import Counter
from pathlib import Path

import yaml

from app.agents.registry import AgentRegistry
from app.config import get_settings
from app.orchestration.index import InMemoryIndex, index_registry
from app.orchestration.router import Router
from app.services.embeddings import Embeddings
from app.services.litellm import make_client

CASES_PATH = Path(__file__).resolve().parent.parent / "tests" / "eval" / "routing_cases.yaml"


def _messages(case: dict) -> list[dict[str, str]]:
    if "messages" in case:
        return case["messages"]
    return [{"role": "user", "content": case["prompt"]}]


async def evaluate(use_embeddings: bool, threshold: float | None) -> int:
    settings = get_settings()
    if threshold is not None:
        settings.routing.sim_threshold = threshold

    registry = AgentRegistry.load(settings.agents_dir)
    client = None
    embeddings = None
    index = None

    if use_embeddings:
        client = make_client()
        embeddings = Embeddings(client, settings.routing)
        index = InMemoryIndex(embeddings)
        try:
            await index_registry(registry, embeddings, index)
            print(f"indexed {len(index)} card(s) via {settings.routing.embedding_model}")
        except Exception as exc:  # noqa: BLE001 - report and degrade
            print(f"embeddings unavailable ({exc}); evaluating Tier 0 only")
            embeddings, index = None, None

    router = Router(registry, embeddings, index, settings.routing)
    cases = yaml.safe_load(CASES_PATH.read_text()) or []

    correct = 0
    by_tier: Counter[int] = Counter()
    matrix: Counter[tuple[str, str]] = Counter()
    mismatches: list[str] = []

    for case in cases:
        decision, _ = await router.route(_messages(case), explicit=None, sticky=case.get("sticky"))
        expected = case["expected"]
        actual = decision.agent_id or "<none>"
        ok = actual == expected
        correct += int(ok)
        by_tier[decision.tier] += 1
        matrix[(expected, actual)] += 1
        if not ok:
            prompt = case.get("prompt") or case.get("messages")
            mismatches.append(
                f"  [{decision.tier}/{decision.reason}] {prompt!r}: "
                f"expected {expected}, got {actual} ({decision.confidence:.2f})"
            )

    total = len(cases)
    print(f"\naccuracy: {correct}/{total} ({correct / total:.0%})")
    print("by tier: " + ", ".join(f"tier{tier}={n}" for tier, n in sorted(by_tier.items())))
    print("confusion (expected -> actual):")
    for (expected, actual), count in sorted(matrix.items()):
        print(f"  {expected} -> {actual}: {count}")
    if mismatches:
        print("\nmismatches:")
        print("\n".join(mismatches))

    if client is not None:
        await client.close()
    return 0 if correct == total else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-embeddings", action="store_true", help="evaluate Tier 0 only")
    parser.add_argument("--threshold", type=float, default=None, help="override SIM_THRESHOLD")
    args = parser.parse_args()
    return asyncio.run(evaluate(not args.no_embeddings, args.threshold))


if __name__ == "__main__":
    raise SystemExit(main())
