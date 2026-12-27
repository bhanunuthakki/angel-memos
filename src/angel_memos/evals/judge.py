"""External-family judge bindings backed directly by ``fleetllm``.

No ``sys.path`` or ``importlib`` snippet hacks — policy resolution and subscription
CLI execution come directly from the pinned ``fleetllm`` release wheel.
"""

from __future__ import annotations

from collections.abc import Callable

from fleetllm import agy_cli, claude_cli, load_judge_route, load_policy

from angel_memos.llm import policy_config_path

DEFAULT_JUDGE_MODEL = "claude-opus-5-6"
DEFAULT_AGY_JUDGE_MODEL = "gemini-4-neon-high"
DEFAULT_JUDGE_TIMEOUT_SECONDS = 600

type JudgeFn = Callable[[str], str]


def resolved_judge_model() -> str:
    """Resolve the pinned advisory judge model from the fleet judge route.

    Fails loudly via ``fleetllm.PolicyError`` if missing or malformed — never
    silently swaps the judge model.
    """
    policy = load_policy(policy_config_path("llm_routing_policy.json"))
    route = load_judge_route(policy_config_path("judge_route.json"), policy=policy)
    return route.model


def make_opus_judge(
    *,
    model: str | None = None,
    timeout_seconds: int = DEFAULT_JUDGE_TIMEOUT_SECONDS,
) -> JudgeFn:
    """Return a ``JudgeFn`` backed by subscription ``fleetllm.claude_cli``."""
    selected_model = model or resolved_judge_model()

    def _call(prompt: str) -> str:
        comp = claude_cli.complete(prompt, model=selected_model, timeout_s=timeout_seconds)
        return comp.text

    return _call


def make_agy_judge(
    *,
    model: str = DEFAULT_AGY_JUDGE_MODEL,
    timeout_seconds: int = DEFAULT_JUDGE_TIMEOUT_SECONDS,
) -> JudgeFn:
    """Return a cross-family ``JudgeFn`` backed by subscription ``fleetllm.agy_cli``."""

    def _call(prompt: str) -> str:
        comp = agy_cli.complete(prompt, model=model, timeout_s=timeout_seconds)
        return comp.text

    return _call
