"""Layer 2 owner-bar grading (`angel-memos eval grade`).

Mirrors `earnings-summary/src/kernel/ownerbar.py`:
  1. Run Layer 0 deterministic gate FIRST. A refused artifact fails immediately
     with zero judge calls.
  2. Otherwise, send one call to the isolated external-family judge (Opus 5.6
     CLI) with the weighted rubric (facets + hard gate caps), owner-authored
     yes/no checks (`owner_bar.json`), optional owner-approved reference memo,
     and the evidence + response.
  3. Compute the weighted, gate-capped score and append the result to
     `~/.angel-memos/evals/eval_runs.jsonl`.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from angel_memos.diligence import DILIGENCE_HTML_FILENAME, DILIGENCE_JSON_FILENAME
from angel_memos.evals.capture import default_eval_root
from angel_memos.evals.gates import GateResult, gate_deep_dive, gate_diligence, gate_score
from angel_memos.evals.judge import DEFAULT_JUDGE_MODEL, JudgeFn, make_opus_judge
from angel_memos.evals.ownerbar import EvalPurpose, OwnerBar, checks_for, load_owner_bar
from angel_memos.models import DiligenceTopics
from angel_memos.scoring import RESEARCH_MEMO_FILENAME, SCORE_JSON_FILENAME, ScoreReport

RUBRICS_DIR = Path(__file__).resolve().parent / "rubrics"
TASK_CHARS = 30_000

_FACET_RE = re.compile(r"^## Facet: (\w+) \[weight: ([0-9.]+)\]", re.MULTILINE)
_GATE_RE = re.compile(r"^## Gate: (\w+) \[cap: ([0-9.]+)\]", re.MULTILINE)
_INCLUDE_RE = re.compile(r"^Include: (\S+)$", re.MULTILINE)
_THRESHOLD_RE = re.compile(r"Pass threshold: ([0-9.]+)")

GradeStatus = Literal["graded", "gate_refused", "judge_degraded", "no_artifact"]


class RubricSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    text: str
    threshold: float
    weights: dict[str, float]
    caps: dict[str, float]


class GradeResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: GradeStatus
    purpose: str
    company: str
    rubric: str
    bar_version: int
    judge_model: str
    recorded_at: str
    threshold: float
    score: float | None = None
    passed: bool = False
    scores: dict[str, float] = Field(default_factory=dict)
    missed_checks: list[str] | None = None
    rationale: str | None = None
    gate_failures: list[str] = Field(default_factory=list)


def load_rubric(name: str) -> RubricSpec:
    """Load a rubric markdown file, expanding `Include:` and parsing weights/caps."""
    filename = name if name.endswith(".md") else f"{name}.md"
    raw = (RUBRICS_DIR / filename).read_text(encoding="utf-8")
    text = _INCLUDE_RE.sub(
        lambda m: (RUBRICS_DIR / m.group(1)).read_text(encoding="utf-8"),
        raw,
    )
    found = _THRESHOLD_RE.search(text)
    threshold = float(found.group(1)) if found else 1.0
    weights = {k: float(w) for k, w in _FACET_RE.findall(text)}
    caps = {k: float(c) for k, c in _GATE_RE.findall(text)}
    return RubricSpec(
        name=filename,
        text=text,
        threshold=threshold,
        weights=weights,
        caps=caps,
    )


def _active_checks(
    purpose: EvalPurpose,
    bar: OwnerBar,
    *,
    include_drafts: bool,
) -> list[dict[str, str]]:
    checks = checks_for(purpose, bar)
    selected = [c for c in checks if include_drafts or c.status == "confirmed"]
    return [{"id": c.id, "question": c.question} for c in selected]


def build_grade_prompt(
    purpose: EvalPurpose,
    evidence_text: str,
    response_text: str,
    *,
    bar: OwnerBar | None = None,
    include_drafts: bool = False,
    reference_text: str | None = None,
) -> str:
    """Assemble the single-call owner-bar grading prompt."""
    loaded_bar = bar or load_owner_bar()
    spec = load_rubric(purpose)
    active = _active_checks(purpose, loaded_bar, include_drafts=include_drafts)
    checks_block = (
        "\n".join(f"- {c['id']}: {c['question']}" for c in active)
        if active
        else "(no confirmed checks yet)"
    )
    ref_block = ""
    if reference_text:
        ref_block = (
            "\n\nREFERENCE (an owner-approved example on another deal; use for depth and "
            f"shape, never for facts):\n{reference_text[:15_000]}"
        )
    all_keys = ", ".join([*spec.weights, *spec.caps])
    return (
        f"{spec.text}\n\n"
        f"OWNER CHECKS (answer each true or false from RESPONSE alone):\n{checks_block}"
        f"{ref_block}\n\n"
        f"EVIDENCE (the inputs the response was written from):\n{evidence_text[:TASK_CHARS]}\n\n"
        f"RESPONSE:\n{response_text}\n\n"
        'Return ONLY JSON: {"scores": {"<facet or gate>": 0.0 | 0.5 | 1.0, ...}, '
        '"checks": {"<check id>": true | false, ...}, "rationale": "<two sentences>"}\n'
        f"Score every one of: {all_keys}."
    )


def _valid_mark(val: object) -> bool:
    return (
        not isinstance(val, bool)
        and isinstance(val, (int, float))
        and float(val) in {0.0, 0.5, 1.0}
    )


def parse_grade_reply(
    purpose: EvalPurpose,
    company: str,
    reply: str,
    *,
    bar: OwnerBar | None = None,
    include_drafts: bool = False,
    judge_model: str = DEFAULT_JUDGE_MODEL,
) -> GradeResult:
    """Parse judge JSON into a weighted, gate-capped `GradeResult`."""
    loaded_bar = bar or load_owner_bar()
    spec = load_rubric(purpose)
    wanted = [c["id"] for c in _active_checks(purpose, loaded_bar, include_drafts=include_drafts)]
    stamp = datetime.now(UTC).isoformat(timespec="seconds")

    start, end = reply.find("{"), reply.rfind("}")
    parsed: object = {}
    if 0 <= start < end:
        try:
            parsed = json.loads(reply[start : end + 1])
        except json.JSONDecodeError:
            parsed = {}
    data = cast("dict[str, object]", parsed) if isinstance(parsed, dict) else {}
    raw_scores = data.get("scores")
    raw_checks = data.get("checks")
    marks = cast("dict[str, object]", raw_scores) if isinstance(raw_scores, dict) else {}
    answers = cast("dict[str, object]", raw_checks) if isinstance(raw_checks, dict) else {}
    raw_rationale = data.get("rationale")
    rationale: str | None = raw_rationale if isinstance(raw_rationale, str) else None

    required_score_keys = [*spec.weights, *spec.caps]
    complete = all(_valid_mark(marks.get(k)) for k in required_score_keys) and all(
        isinstance(answers.get(k), bool) for k in wanted
    )
    if not complete:
        return GradeResult(
            status="judge_degraded",
            purpose=purpose,
            company=company,
            rubric=spec.name,
            bar_version=loaded_bar.version,
            judge_model=judge_model,
            recorded_at=stamp,
            threshold=spec.threshold,
            score=None,
            passed=False,
            missed_checks=None,
            rationale=rationale,
        )

    numeric_scores = {k: float(cast("int | float", marks[k])) for k in required_score_keys}
    total = sum(numeric_scores[k] * w for k, w in spec.weights.items())
    for gate_name, cap in spec.caps.items():
        if numeric_scores[gate_name] < 1.0:
            total = min(total, cap)
    rounded = round(total, 4)
    missed = [k for k in wanted if not answers[k]]
    return GradeResult(
        status="graded",
        purpose=purpose,
        company=company,
        rubric=spec.name,
        bar_version=loaded_bar.version,
        judge_model=judge_model,
        recorded_at=stamp,
        threshold=spec.threshold,
        score=rounded,
        passed=rounded >= spec.threshold,
        scores=numeric_scores,
        missed_checks=missed,
        rationale=rationale,
    )


def grade_deal_folder(
    folder: Path,
    purpose: EvalPurpose,
    *,
    judge_fn: JudgeFn | None = None,
    include_drafts: bool = False,
    judge_model: str = DEFAULT_JUDGE_MODEL,
    ledger_path: Path | None = None,
) -> GradeResult:
    """Gate-first owner-bar grade of a saved deal folder."""
    from angel_memos.evals.capture import parse_cached_angellist
    from angel_memos.materials import ANGELLIST_CACHE_FILENAME, DECK_CACHE_FILENAME

    bar = load_owner_bar()
    spec = load_rubric(purpose)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    company = folder.name
    gates: list[GateResult] = []

    if purpose == "deep_dive":
        deep_path = folder / RESEARCH_MEMO_FILENAME
        if not deep_path.is_file():
            return GradeResult(
                status="no_artifact",
                purpose=purpose,
                company=company,
                rubric=spec.name,
                bar_version=bar.version,
                judge_model=judge_model,
                recorded_at=stamp,
                threshold=spec.threshold,
                rationale=f"No {RESEARCH_MEMO_FILENAME} found in {folder}.",
            )
        response_text = deep_path.read_text(encoding="utf-8")
        gates.append(gate_deep_dive(response_text))
        evidence_parts: list[str] = []
    else:
        al = parse_cached_angellist(folder / ANGELLIST_CACHE_FILENAME)
        dil_json = folder / DILIGENCE_JSON_FILENAME
        score_json = folder / SCORE_JSON_FILENAME
        if not dil_json.is_file() and not score_json.is_file():
            return GradeResult(
                status="no_artifact",
                purpose=purpose,
                company=company,
                rubric=spec.name,
                bar_version=bar.version,
                judge_model=judge_model,
                recorded_at=stamp,
                threshold=spec.threshold,
                rationale=f"No {DILIGENCE_JSON_FILENAME} or {SCORE_JSON_FILENAME} in {folder}.",
            )
        parts: list[str] = []
        if dil_json.is_file():
            topics = DiligenceTopics.model_validate_json(dil_json.read_text(encoding="utf-8"))
            if al is not None:
                gates.append(
                    gate_diligence(topics, al, deck_present=(purpose == "quick_with_deck"))
                )
            parts.append("=== DILIGENCE TOPICS ===\n" + topics.model_dump_json(indent=2))
        elif (folder / DILIGENCE_HTML_FILENAME).is_file():
            parts.append(
                "=== DILIGENCE HTML ===\n"
                + (folder / DILIGENCE_HTML_FILENAME).read_text(encoding="utf-8", errors="replace")
            )
        if score_json.is_file():
            rep = ScoreReport.model_validate_json(score_json.read_text(encoding="utf-8"))
            gates.append(gate_score(rep))
            parts.append("=== SCORE REPORT ===\n" + rep.model_dump_json(indent=2))
        response_text = "\n\n".join(parts)
        evidence_parts = []

    # Gate-first: refused artifact is a deterministic loss, zero judge calls.
    gate_fails = [
        f"[{f.code}] ({f.location}): {f.message}" for g in gates if not g.passed for f in g.failures
    ]
    if gate_fails:
        result = GradeResult(
            status="gate_refused",
            purpose=purpose,
            company=company,
            rubric=spec.name,
            bar_version=bar.version,
            judge_model=judge_model,
            recorded_at=stamp,
            threshold=spec.threshold,
            score=0.0,
            passed=False,
            gate_failures=gate_fails,
            rationale="Refused by Layer 0 deterministic gate before calling judge.",
        )
    else:
        for fname in (
            ANGELLIST_CACHE_FILENAME,
            DECK_CACHE_FILENAME,
            ".founder_profiles_cache.json",
            ".comparable_deals_cache.json",
            ".recent_events_cache.json",
        ):
            p = folder / fname
            if p.is_file():
                evidence_parts.append(f"=== {fname} ===\n{p.read_text(encoding='utf-8')[:8000]}")
        evidence_text = "\n\n".join(evidence_parts)
        prompt = build_grade_prompt(
            purpose,
            evidence_text,
            response_text,
            bar=bar,
            include_drafts=include_drafts,
        )
        caller = judge_fn or make_opus_judge(model=judge_model)
        reply = caller(prompt)
        result = parse_grade_reply(
            purpose,
            company,
            reply,
            bar=bar,
            include_drafts=include_drafts,
            judge_model=judge_model,
        )

    out_ledger = ledger_path or (default_eval_root() / "eval_runs.jsonl")
    out_ledger.parent.mkdir(parents=True, exist_ok=True)
    with out_ledger.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"job": "owner_bar_grade", "result": result.model_dump(mode="json")}) + "\n"
        )
    return result
