"""Owner-bar schema and loader (`src/angel_memos/evals/owner_bar.json`).

Every check in `owner_bar.json` must trace back to an explicit owner judgment
(`owner_said` + `said_on`), matching the governance contract in earnings-summary.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

OWNER_BAR_PATH = Path(__file__).resolve().parent / "owner_bar.json"

EvalPurpose = Literal["quick_with_deck", "quick_deckless", "deep_dive"]


class BorderlineSemantics(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    look_if: list[str] = Field(min_length=1)
    unresolved_if: list[str] = Field(min_length=1)
    pass_if: str = Field(min_length=1)


class OwnerBarPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    judge_model: str = Field(min_length=1)
    judge_transport: str = Field(min_length=1)
    power_law_fn_fp_ratio: str = Field(min_length=1)
    borderline_semantics: BorderlineSemantics


class PurposeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifacts: list[str] = Field(min_length=1)
    reference: str | None = None


class OwnerCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    purposes: list[EvalPurpose] = Field(min_length=1)
    question: str = Field(min_length=1)
    owner_said: str = Field(min_length=1)
    said_on: str = Field(min_length=1)
    source: str = Field(min_length=1)
    status: Literal["draft", "confirmed"]


class OwnerBar(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    about: str = Field(min_length=1)
    version: int = Field(ge=1)
    policy: OwnerBarPolicy
    purposes: dict[EvalPurpose, PurposeSpec]
    checks: list[OwnerCheck] = Field(min_length=1)


def load_owner_bar(path: Path | None = None) -> OwnerBar:
    """Load and validate `owner_bar.json`."""
    target = path or OWNER_BAR_PATH
    return OwnerBar.model_validate_json(target.read_text(encoding="utf-8"))


def checks_for(purpose: EvalPurpose, bar: OwnerBar | None = None) -> list[OwnerCheck]:
    """Return every owner check applicable to `purpose`."""
    loaded = bar or load_owner_bar()
    return [check for check in loaded.checks if purpose in check.purposes]
