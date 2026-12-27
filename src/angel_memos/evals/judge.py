"""External-family judge bindings delegating to the canonical shared wrappers.

Per `agent-instructions/config/common_modules.json`, subscription CLI wrappers
and the advisory judge route are owned centrally by `agent-instructions`:
  - `agent-instructions/snippets/llm_policy.py` (`load_advisory_judge_route()`)
    resolves the pinned judge model (`claude-opus-5-6`) without duplicating config.
  - `agent-instructions/snippets/claude_cli.py` (`call_claude()`) runs `claude -p`
    in an isolated empty temp dir with `--safe-mode`, `--restricted`,
    `--no-session-persistence`, `--strict-mcp-config`, `--tools ""`, and
    `ANTHROPIC_API_KEY` unset guard — zero duplicated subprocess code.
  - `make_agy_judge()` uses `angel_memos.llm.call_agy_transport()` (subscription
    `agy -p` with `DROP_ENV` stripped) for cross-family judging of Claude-authored
    deep dives.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from angel_memos.llm import agent_instructions_root, call_agy_transport

DEFAULT_JUDGE_MODEL = "claude-opus-5-6"
DEFAULT_AGY_JUDGE_MODEL = "gemini-4-neon-high"
DEFAULT_JUDGE_TIMEOUT_SECONDS = 600

type JudgeFn = Callable[[str], str]


def _load_shared_snippet(module_key: str, filename: str) -> Any:
    existing = sys.modules.get(module_key)
    if existing is None:
        path: Path = agent_instructions_root() / "snippets" / filename
        if not path.is_file():
            raise FileNotFoundError(f"Shared snippet not found: {path}")
        spec = importlib.util.spec_from_file_location(module_key, path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Could not load shared snippet: {path}")
        loaded = importlib.util.module_from_spec(spec)
        sys.modules[module_key] = loaded
        spec.loader.exec_module(loaded)
        existing = loaded
    return existing


def resolved_judge_model() -> str:
    """Resolve the pinned advisory judge model from `agent-instructions/config/judge_route.json`.

    Fails loudly if the shared policy module or judge route cannot be loaded —
    never silently substitutes a different judge model.
    """
    policy_mod = _load_shared_snippet("_angel_memos_shared_llm_policy", "llm_policy.py")
    loader = getattr(policy_mod, "load_advisory_judge_route", None)
    if not callable(loader):
        raise RuntimeError("Shared llm_policy.py is missing load_advisory_judge_route()")
    route = loader()
    model = getattr(route, "model", None)
    if not isinstance(model, str) or not model.strip():
        raise RuntimeError("Advisory judge route did not return a valid model name")
    return model.strip()


def make_opus_judge(
    *,
    model: str | None = None,
    timeout_seconds: int = DEFAULT_JUDGE_TIMEOUT_SECONDS,
) -> JudgeFn:
    """Return a `JudgeFn` delegating directly to `agent-instructions/snippets/claude_cli.py`."""
    selected_model = model or resolved_judge_model()

    def _call(prompt: str) -> str:
        cli_mod = _load_shared_snippet("_angel_memos_shared_claude_cli", "claude_cli.py")
        fn = getattr(cli_mod, "call_claude", None)
        if not callable(fn):
            raise RuntimeError("Shared claude_cli.py is missing call_claude()")
        result = fn(prompt, model=selected_model, timeout_seconds=timeout_seconds)
        if not isinstance(result, str) or not result.strip():
            raise RuntimeError(f"bad_output: judge ({selected_model}) returned empty output")
        return result.strip()

    return _call


def make_agy_judge(
    *,
    model: str = DEFAULT_AGY_JUDGE_MODEL,
    timeout_seconds: int = DEFAULT_JUDGE_TIMEOUT_SECONDS,
) -> JudgeFn:
    """Return a cross-family `JudgeFn` backed by Antigravity `agy -p` subscription CLI."""

    def _call(prompt: str) -> str:
        res = call_agy_transport(
            prompt,
            system_prompt=None,
            model=model,
            timeout_seconds=timeout_seconds,
            image_paths=[],
            requires_web=False,
        )
        return res.text

    return _call
