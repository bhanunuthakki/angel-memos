"""Layer 1 repeatability / stability evaluation for angel-memos.

Measures run-to-run stability on identical frozen inputs with fallback disabled
and response caching isolated — separating synthesis variance, extraction
variance, and live web-retrieval variance:
  - Pairwise triage agreement (bar >= 0.90)
  - Extreme flips PASS <-> GO/strong (bar == 0)
  - Ordinal Krippendorff's alpha (bar >= 0.80)
  - Pooled within-deal score SD (bar <= 2.0 pts)
  - One-way random-effects ICC(1,1) across deals (bar >= 0.90)
  - Top-3 reasons overlap (bar >= 0.60)
  - Founder / investor tier refetch agreement (bar >= 0.90)
"""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from angel_memos import investors as investors_db
from angel_memos.diligence import DILIGENCE_JSON_FILENAME, run_diligence_phase
from angel_memos.evals.capture import CapturedDealCase, CaptureManifest, default_eval_root
from angel_memos.llm import LlmCallError, disable_fallback, is_metered_gemini_enabled
from angel_memos.materials import ANGELLIST_CACHE_FILENAME, DECK_CACHE_FILENAME
from angel_memos.models import DiligenceTopics
from angel_memos.research import (
    COMPARABLE_DEALS_FILENAME,
    FOUNDER_PROFILES_FILENAME,
    RECENT_EVENTS_FILENAME,
    RecentEvents,
)
from angel_memos.run_manifest import RUN_MANIFEST_FILENAME, RunManifest
from angel_memos.scoring import SCORE_JSON_FILENAME, RubricVersion, ScoreReport, run_score_phase
from angel_memos.triage import parse_diligence_verb

StabilityMode = Literal["synthesis", "extraction", "retrieval"]
StabilityPhase = Literal["diligence", "score", "both"]

_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "the",
        "their",
        "this",
        "to",
        "with",
    }
)

_ORDINAL_MAP: dict[str, int] = {
    "pass": 0,
    "pass_unless": 1,
    "borderline": 1,
    "watch": 1,
    "unresolved": 1,
    "go_if": 2,
    "consider": 2,
    "look": 2,
    "go": 3,
    "strong_candidate": 3,
}

_EXTREME_LOW = {"pass"}
_EXTREME_HIGH = {"go", "strong_candidate"}


class StabilityThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    min_pairwise_agreement: float = 0.90
    max_extreme_flips: int = 0
    min_ordinal_alpha: float = 0.80
    max_within_deal_sd: float = 2.0
    min_icc: float = 0.90
    min_reason_overlap: float = 0.60


class StabilityPlan(BaseModel):
    """Dry-run plan showing exact selected cases, transport, and call budget."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: StabilityMode
    phase: StabilityPhase
    rubric_version: str
    transport: str = "subscription_agy"
    repeats: int
    selected_case_ids: list[str]
    estimated_llm_calls: int
    estimated_cost_usd: float
    list_price_equivalent_usd: float = 0.0


def _empty_floats() -> list[float]:
    return []


def _empty_reason_lists() -> list[list[str]]:
    return []


class DealStabilityRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    deck_present: bool
    verdicts: list[str] = Field(default_factory=list)
    scores: list[float] = Field(default_factory=_empty_floats)
    archetypes: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    top_reasons_per_run: list[list[str]] = Field(default_factory=_empty_reason_lists)
    gate_passed_runs: int = 0
    first_draft_gate_passed_runs: int = 0
    llm_calls: int = 0
    cost_usd: float = 0.0


class StabilityMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    deals_attempted: int
    deals_completed: int
    transport_errors: int
    total_llm_calls: int = 0
    total_cost_usd: float = 0.0
    gate_pass_rate: float | None = None
    first_draft_gate_pass_rate: float | None = None
    pairwise_agreement: float | None = None
    extreme_flips: int = 0
    ordinal_alpha: float | None = None
    within_deal_sd: float | None = None
    icc: float | None = None
    reason_overlap: float | None = None
    archetype_agreement: float | None = None
    passed_bars: dict[str, bool] = Field(default_factory=dict)
    all_passed: bool = False


class StabilityReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    recorded_at: str
    mode: StabilityMode
    phase: StabilityPhase
    rubric_version: str
    repeats: int
    thresholds: StabilityThresholds
    metrics: StabilityMetrics
    deals: list[DealStabilityRow]


# ---------------------------------------------------------------------------
# Pure statistical metrics.
# ---------------------------------------------------------------------------


def pairwise_agreement(groups: Sequence[Sequence[str]]) -> float | None:
    """Proportion of within-deal pairs that agree exactly across repeat runs."""
    agreed = 0
    total = 0
    for labels in groups:
        n = len(labels)
        for i in range(n):
            for j in range(i + 1, n):
                total += 1
                if labels[i] == labels[j]:
                    agreed += 1
    if total == 0:
        return None
    return agreed / total


def extreme_flip_count(groups: Sequence[Sequence[str]]) -> int:
    """Number of deals exhibiting both an extreme low (`pass`) and extreme high (`go`/`strong_candidate`)."""
    flips = 0
    for labels in groups:
        normalized = {lbl.casefold() for lbl in labels}
        if (normalized & _EXTREME_LOW) and (normalized & _EXTREME_HIGH):
            flips += 1
    return flips


def ordinal_krippendorff_alpha(groups: Sequence[Sequence[int]]) -> float | None:
    """Exact Krippendorff's alpha with ordinal distance across deal × repeat units.

    Returns 1.0 when there is zero observed disagreement and non-degenerate expected
    disagreement; returns None when fewer than 2 total rated values or zero
    expected disagreement (all units identical, so chance agreement is undefined).
    """
    units = [list(g) for g in groups if len(g) >= 2]
    if not units:
        return None
    all_values = [v for u in units for v in u]
    n_total = len(all_values)
    if n_total < 2:
        return None
    distinct = sorted(set(all_values))
    if len(distinct) <= 1:
        # Degenerate constant output (e.g. always-PASS): chance agreement is 1.0,
        # so alpha cannot prove discrimination — return 0.0 to prevent false confidence.
        return 0.0

    counts = {v: all_values.count(v) for v in distinct}

    def delta_sq(a: int, b: int) -> float:
        if a == b:
            return 0.0
        lo, hi = (a, b) if a < b else (b, a)
        between = sum(counts[v] for v in distinct if lo <= v <= hi)
        d = between - (counts[lo] + counts[hi]) / 2.0
        return d * d

    # Observed disagreement Do.
    do_num = 0.0
    for u in units:
        m = len(u)
        pair_sum = 0.0
        for i in range(m):
            for j in range(m):
                if i != j:
                    pair_sum += delta_sq(u[i], u[j])
        do_num += pair_sum / (m - 1)
    do = do_num / n_total

    # Expected disagreement De.
    de_num = 0.0
    for i, vi in enumerate(distinct):
        for j, vj in enumerate(distinct):
            if i != j:
                de_num += counts[vi] * counts[vj] * delta_sq(vi, vj)
    de = de_num / (n_total * (n_total - 1))
    if de <= 0:
        return 0.0
    return 1.0 - (do / de)


def within_deal_sd(groups: Sequence[Sequence[float]]) -> float | None:
    """Pooled within-deal standard deviation across repeated score runs."""
    ss_within = 0.0
    df = 0
    for vals in groups:
        if len(vals) < 2:
            continue
        mean = sum(vals) / len(vals)
        ss_within += sum((x - mean) ** 2 for x in vals)
        df += len(vals) - 1
    if df == 0:
        return None
    return math.sqrt(ss_within / df)


def icc_one_way(groups: Sequence[Sequence[float]]) -> float | None:
    """One-way random-effects ICC(1,1) across deals with >=2 repeat runs."""
    valid = [list(g) for g in groups if len(g) >= 2]
    n_deals = len(valid)
    if n_deals < 2:
        return None
    k_vals = [len(g) for g in valid]
    n_total = sum(k_vals)
    grand_mean = sum(x for g in valid for x in g) / n_total

    ss_between = sum(len(g) * ((sum(g) / len(g) - grand_mean) ** 2) for g in valid)
    ss_within = sum(sum((x - (sum(g) / len(g))) ** 2 for x in g) for g in valid)

    msb = ss_between / (n_deals - 1)
    msw = ss_within / (n_total - n_deals)

    # Effective group size k0 for balanced or slightly unbalanced designs.
    k0 = (n_total - sum(k * k for k in k_vals) / n_total) / (n_deals - 1)
    denom = msb + (k0 - 1.0) * msw
    if denom <= 0:
        return 0.0
    return (msb - msw) / denom


def _reason_tokens(items: Sequence[str]) -> frozenset[str]:
    text = " ".join(items)
    tokens = re.findall(r"[a-z0-9]+", text.casefold())
    return frozenset(t for t in tokens if len(t) > 2 and t not in _STOPWORDS)


def reason_overlap(groups: Sequence[Sequence[Sequence[str]]]) -> float | None:
    """Mean pairwise Jaccard overlap of top-3 reason tokens across repeat runs."""
    overlaps: list[float] = []
    for runs in groups:
        token_sets = [_reason_tokens(r[:3]) for r in runs if r]
        for i in range(len(token_sets)):
            for j in range(i + 1, len(token_sets)):
                union = token_sets[i] | token_sets[j]
                if not union:
                    continue
                overlaps.append(len(token_sets[i] & token_sets[j]) / len(union))
    if not overlaps:
        return None
    return sum(overlaps) / len(overlaps)


def evaluate_stability_rows(
    rows: Sequence[DealStabilityRow],
    *,
    thresholds: StabilityThresholds | None = None,
) -> StabilityMetrics:
    """Compute all Layer 1 stability metrics and pass/fail checks from deal rows."""
    bars = thresholds or StabilityThresholds()
    verdict_groups = [r.verdicts for r in rows if len(r.verdicts) >= 2]
    ordinal_groups = [[_ORDINAL_MAP.get(v.casefold(), 1) for v in g] for g in verdict_groups]
    score_groups = [r.scores for r in rows if len(r.scores) >= 2]
    reason_groups = [r.top_reasons_per_run for r in rows if len(r.top_reasons_per_run) >= 2]
    archetype_groups = [r.archetypes for r in rows if len(r.archetypes) >= 2]

    pw = pairwise_agreement(verdict_groups)
    flips = extreme_flip_count(verdict_groups)
    alpha = ordinal_krippendorff_alpha(ordinal_groups)
    sd = within_deal_sd(score_groups)
    icc = icc_one_way(score_groups)
    r_ov = reason_overlap(reason_groups)
    arch_ag = pairwise_agreement(archetype_groups)

    passed_bars: dict[str, bool] = {}
    if pw is not None:
        passed_bars["pairwise_agreement"] = pw >= bars.min_pairwise_agreement
        passed_bars["extreme_flips"] = flips <= bars.max_extreme_flips
    if alpha is not None:
        passed_bars["ordinal_alpha"] = alpha >= bars.min_ordinal_alpha
    if sd is not None:
        passed_bars["within_deal_sd"] = sd <= bars.max_within_deal_sd
    if icc is not None:
        passed_bars["icc"] = icc >= bars.min_icc
    if r_ov is not None:
        passed_bars["reason_overlap"] = r_ov >= bars.min_reason_overlap

    completed = sum(
        1 for r in rows if not r.errors and (len(r.verdicts) >= 2 or len(r.scores) >= 2)
    )
    errors = sum(len(r.errors) for r in rows)
    total_calls = sum(r.llm_calls for r in rows)
    total_cost = round(sum(r.cost_usd for r in rows), 4)
    total_verdict_runs = sum(len(r.verdicts) for r in rows)
    gate_rate = (
        round(sum(r.gate_passed_runs for r in rows) / total_verdict_runs, 4)
        if total_verdict_runs > 0 and any(r.gate_passed_runs > 0 for r in rows)
        else None
    )
    first_draft_rate = (
        round(sum(r.first_draft_gate_passed_runs for r in rows) / total_verdict_runs, 4)
        if total_verdict_runs > 0 and any(r.first_draft_gate_passed_runs > 0 for r in rows)
        else None
    )
    return StabilityMetrics(
        deals_attempted=len(rows),
        deals_completed=completed,
        transport_errors=errors,
        total_llm_calls=total_calls,
        total_cost_usd=total_cost,
        gate_pass_rate=gate_rate,
        first_draft_gate_pass_rate=first_draft_rate,
        pairwise_agreement=round(pw, 4) if pw is not None else None,
        extreme_flips=flips,
        ordinal_alpha=round(alpha, 4) if alpha is not None else None,
        within_deal_sd=round(sd, 4) if sd is not None else None,
        icc=round(icc, 4) if icc is not None else None,
        reason_overlap=round(r_ov, 4) if r_ov is not None else None,
        archetype_agreement=round(arch_ag, 4) if arch_ag is not None else None,
        passed_bars=passed_bars,
        all_passed=bool(passed_bars) and all(passed_bars.values()) and errors == 0,
    )


# ---------------------------------------------------------------------------
# Cohort planning + isolated execution.
# ---------------------------------------------------------------------------


def load_captured_cases(corpus_dir: Path) -> tuple[CaptureManifest, list[CapturedDealCase]]:
    manifest = CaptureManifest.model_validate_json(
        (corpus_dir / "manifest.json").read_text(encoding="utf-8")
    )
    cases: list[CapturedDealCase] = []
    for path in sorted((corpus_dir / "cases").glob("*.json")):
        cases.append(CapturedDealCase.model_validate_json(path.read_text(encoding="utf-8")))
    return manifest, cases


def select_stratified_cases(
    cases: Sequence[CapturedDealCase],
    *,
    max_deals: int | None = None,
    rubric_filter: str | None = "v2.2",
) -> list[CapturedDealCase]:
    """Select deals stratified across deck_present and score bands."""
    eligible = [
        c
        for c in cases
        if c.score_snapshot is not None
        and (rubric_filter is None or c.score_snapshot.rubric_version == rubric_filter)
    ]
    if max_deals is None or len(eligible) <= max_deals:
        return sorted(eligible, key=lambda c: c.case_id)

    # Round-robin across (deck_present, band) strata so deckless and rare bands are preserved.
    buckets: dict[tuple[bool, str], list[CapturedDealCase]] = {}
    for c in sorted(eligible, key=lambda item: item.case_id):
        assert c.score_snapshot is not None
        key = (c.deck_present, c.score_snapshot.band)
        buckets.setdefault(key, []).append(c)

    selected: list[CapturedDealCase] = []
    keys = sorted(buckets)
    while len(selected) < max_deals:
        progressed = False
        for key in keys:
            if buckets[key] and len(selected) < max_deals:
                selected.append(buckets[key].pop(0))
                progressed = True
        if not progressed:
            break
    return selected


def plan_stability_study(
    cases: Sequence[CapturedDealCase],
    *,
    mode: StabilityMode = "synthesis",
    phase: StabilityPhase = "diligence",
    rubric_version: RubricVersion = RubricVersion.V2_3,
    repeats: int = 3,
    max_deals: int | None = None,
) -> StabilityPlan:
    """Compute exact case selection, call count, and measured cost estimate."""
    selected = select_stratified_cases(cases, max_deals=max_deals)
    calls_per_run = 0
    cost_per_run = 0.0
    if phase in {"diligence", "both"}:
        # Measured on gemini-4-neon: ~$0.39/call (15K+ thinking tokens) * ~1.35 avg calls w/ gate revision.
        calls_per_run += 1
        cost_per_run += 0.52
    if phase in {"score", "both"}:
        # Measured on gemini-4-neon: 21 calls/run (archetype + 5*(3 samples + 1 critique)) ~= $1.49/run.
        calls_per_run += 21
        cost_per_run += 1.49
    if mode == "extraction":
        calls_per_run += 3
        cost_per_run += 0.14
    elif mode == "retrieval":
        calls_per_run += 4
        cost_per_run += 0.25
    total_calls = len(selected) * repeats * calls_per_run
    list_equiv = round(len(selected) * repeats * cost_per_run, 2)
    metered = is_metered_gemini_enabled()
    return StabilityPlan(
        mode=mode,
        phase=phase,
        rubric_version=rubric_version.value,
        transport="metered_api" if metered else "subscription_agy",
        repeats=repeats,
        selected_case_ids=[c.case_id for c in selected],
        estimated_llm_calls=total_calls,
        estimated_cost_usd=list_equiv if metered else 0.0,
        list_price_equivalent_usd=list_equiv,
    )


def _prepare_isolated_folder(
    source: Path,
    dest: Path,
    mode: StabilityMode,
    *,
    company: str,
) -> Path | None:
    """Copy a deal folder to an isolated temp dir, stripping/freezing caches by `mode`.

    Returns an isolated temp `investors.db` path (with `last_refreshed` pinned
    to today) when `mode == "synthesis"` so pure synthesis runs never trigger
    live web refreshes or SQLite write contention.
    """
    shutil.copytree(source, dest)
    strip_files: set[str] = {
        DILIGENCE_JSON_FILENAME,
        "diligence_topics.html",
        SCORE_JSON_FILENAME,
        "score_report.md",
        RUN_MANIFEST_FILENAME,
    }
    if mode == "extraction":
        strip_files |= {ANGELLIST_CACHE_FILENAME, DECK_CACHE_FILENAME}
    elif mode == "retrieval":
        strip_files |= {
            FOUNDER_PROFILES_FILENAME,
            COMPARABLE_DEALS_FILENAME,
            RECENT_EVENTS_FILENAME,
        }
    for name in strip_files:
        target = dest / name
        if target.is_file():
            target.unlink()

    if mode != "synthesis":
        return None

    today_iso = date.today().isoformat()
    events_path = dest / RECENT_EVENTS_FILENAME
    if events_path.is_file():
        try:
            ev = RecentEvents.model_validate_json(events_path.read_text(encoding="utf-8"))
            frozen_ev = ev.model_copy(update={"as_of": today_iso})
            events_path.write_text(frozen_ev.model_dump_json(indent=2), encoding="utf-8")
        except Exception:
            pass
    else:
        stub = RecentEvents(
            company=company,
            as_of=today_iso,
            events=[],
            searches_run=["frozen_synthesis_no_events_cache"],
        )
        events_path.write_text(stub.model_dump_json(indent=2), encoding="utf-8")

    src_db = investors_db.db_path()
    if src_db.is_file():
        temp_db = dest.parent / "investors.db"
        shutil.copy2(src_db, temp_db)
        conn = sqlite3.connect(temp_db)
        try:
            rows = conn.execute("SELECT key, payload FROM investors").fetchall()
            updated: list[tuple[str, str]] = []
            for key, payload_str in rows:
                try:
                    data = json.loads(payload_str)
                    if isinstance(data, dict):
                        data["last_refreshed"] = today_iso
                        updated.append((json.dumps(data), str(key)))
                except json.JSONDecodeError:
                    continue
            if updated:
                conn.executemany("UPDATE investors SET payload = ? WHERE key = ?", updated)
                conn.commit()
        finally:
            conn.close()
        return temp_db
    return None


class RepeatRunOutcome(BaseModel):
    """Checkpointed outcome of one `(case_id, repeat_idx)` execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    repeat_idx: int
    verdict: str | None = None
    score: float | None = None
    archetype: str | None = None
    top_reasons: list[str] = Field(default_factory=list)
    error: str | None = None
    gate_passed: bool = False
    first_draft_gate_passed: bool = False
    llm_calls: int = 0
    cost_usd: float = 0.0


def _checkpoint_file(checkpoint_dir: Path, case_id: str, repeat_idx: int) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", case_id).strip("_")
    return checkpoint_dir / f"{safe}__r{repeat_idx}.json"


def _run_one_repeat(
    case: CapturedDealCase,
    repeat_idx: int,
    *,
    mode: StabilityMode,
    phase: StabilityPhase,
    rubric_version: RubricVersion,
    checkpoint_dir: Path | None = None,
) -> RepeatRunOutcome:
    if checkpoint_dir is not None:
        cp_path = _checkpoint_file(checkpoint_dir, case.case_id, repeat_idx)
        if cp_path.is_file():
            try:
                return RepeatRunOutcome.model_validate_json(cp_path.read_text(encoding="utf-8"))
            except Exception:
                pass

    src = Path(case.source_folder)
    if not src.is_dir():
        return RepeatRunOutcome(
            case_id=case.case_id,
            repeat_idx=repeat_idx,
            error=f"source folder missing: {src}",
        )

    verdict: str | None = None
    score: float | None = None
    archetype: str | None = None
    top_reasons: list[str] = []
    error: str | None = None
    gate_passed = False
    first_draft_gate_passed = False
    llm_calls = 0
    cost_usd = 0.0

    with (
        disable_fallback(),
        tempfile.TemporaryDirectory(prefix=f"angel_eval_stab_{repeat_idx}_") as tmp_str,
    ):
        work = Path(tmp_str) / "deal"
        temp_db = _prepare_isolated_folder(src, work, mode, company=case.company)
        try:
            if phase in {"diligence", "both"}:
                run_diligence_phase(work)
                topics = DiligenceTopics.model_validate_json(
                    (work / DILIGENCE_JSON_FILENAME).read_text(encoding="utf-8")
                )
                verdict = (
                    parse_diligence_verb(topics.verdict_and_open_questions.verdict) or "unknown"
                )
                top_reasons = list(topics.verdict_and_open_questions.bear_points[:2]) + list(
                    topics.verdict_and_open_questions.bull_points[:1]
                )
            if phase in {"score", "both"}:
                outs = run_score_phase(
                    work,
                    investor_db_path=temp_db,
                    rubric_version=rubric_version,
                )
                rep = ScoreReport.model_validate_json(
                    outs["score_json"].read_text(encoding="utf-8")
                )
                score = round(rep.total, 2)
                archetype = rep.archetype.value
                if phase == "score":
                    verdict = (rep.effective_band or rep.band).value
                    top_reasons = list(rep.red_flags[:3])
            manifest_path = work / RUN_MANIFEST_FILENAME
            if manifest_path.is_file():
                man = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
                for rec in man.runs:
                    llm_calls += len(rec.llm_calls)
                    cost_usd += sum(c.cost_estimate_usd for c in rec.llm_calls)
                    if rec.phase == "diligence" and rec.metadata.get("gate_passed") is True:
                        gate_passed = True
                        dil_calls = [c for c in rec.llm_calls if c.purpose == "diligence_topics"]
                        if len(dil_calls) <= 1:
                            first_draft_gate_passed = True
        except (LlmCallError, Exception) as exc:
            error = f"run {repeat_idx + 1}: {type(exc).__name__}: {exc}"

    outcome = RepeatRunOutcome(
        case_id=case.case_id,
        repeat_idx=repeat_idx,
        verdict=verdict,
        score=score,
        archetype=archetype,
        top_reasons=top_reasons,
        error=error,
        gate_passed=gate_passed,
        first_draft_gate_passed=first_draft_gate_passed,
        llm_calls=llm_calls,
        cost_usd=round(cost_usd, 4),
    )
    if checkpoint_dir is not None and error is None:
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        _checkpoint_file(checkpoint_dir, case.case_id, repeat_idx).write_text(
            outcome.model_dump_json(indent=2), encoding="utf-8"
        )
    return outcome


def _assemble_rows(
    selected: Sequence[CapturedDealCase],
    outcomes: Sequence[RepeatRunOutcome],
) -> list[DealStabilityRow]:
    by_case: dict[str, list[RepeatRunOutcome]] = {c.case_id: [] for c in selected}
    for out in outcomes:
        by_case.setdefault(out.case_id, []).append(out)
    rows: list[DealStabilityRow] = []
    for case in selected:
        group = sorted(by_case.get(case.case_id, []), key=lambda o: o.repeat_idx)
        rows.append(
            DealStabilityRow(
                case_id=case.case_id,
                deck_present=case.deck_present,
                verdicts=[o.verdict for o in group if o.verdict is not None],
                scores=[o.score for o in group if o.score is not None],
                archetypes=[o.archetype for o in group if o.archetype is not None],
                errors=[o.error for o in group if o.error is not None],
                top_reasons_per_run=[o.top_reasons for o in group if o.top_reasons],
                gate_passed_runs=sum(int(o.gate_passed) for o in group),
                first_draft_gate_passed_runs=sum(int(o.first_draft_gate_passed) for o in group),
                llm_calls=sum(o.llm_calls for o in group),
                cost_usd=round(sum(o.cost_usd for o in group), 4),
            )
        )
    return rows


def run_stability_study(
    cases: Sequence[CapturedDealCase],
    *,
    mode: StabilityMode = "synthesis",
    phase: StabilityPhase = "diligence",
    rubric_version: RubricVersion = RubricVersion.V2_3,
    repeats: int = 3,
    max_deals: int | None = None,
    workers: int = 1,
    ledger_path: Path | None = None,
    checkpoint_dir: Path | None = None,
) -> StabilityReport:
    """Execute isolated repeated runs with fallback disabled, per-repeat checkpoints,
    and `(deal, repeat)` concurrency."""
    selected = select_stratified_cases(cases, max_deals=max_deals)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    run_id = f"stability-{mode}-{phase}-{rubric_version.value}-{stamp}"
    cp_dir = checkpoint_dir or (
        default_eval_root() / "stability_runs" / re.sub(r"[^A-Za-z0-9_.-]+", "_", run_id)
    )
    tasks = [(case, r) for case in selected for r in range(repeats)]
    total_tasks = len(tasks)
    outcomes: list[RepeatRunOutcome] = []

    if workers <= 1:
        for idx, (case, r_idx) in enumerate(tasks, start=1):
            out = _run_one_repeat(
                case,
                r_idx,
                mode=mode,
                phase=phase,
                rubric_version=rubric_version,
                checkpoint_dir=cp_dir,
            )
            outcomes.append(out)
            print(
                f"[{idx}/{total_tasks}] {out.case_id}#r{out.repeat_idx + 1}: "
                f"verdict={out.verdict} score={out.score} gate={out.gate_passed} "
                f"calls={out.llm_calls} cost=${out.cost_usd:.3f} err={out.error}",
                flush=True,
            )
    else:
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _run_one_repeat,
                    case,
                    r_idx,
                    mode=mode,
                    phase=phase,
                    rubric_version=rubric_version,
                    checkpoint_dir=cp_dir,
                )
                for case, r_idx in tasks
            ]
            for fut in as_completed(futures):
                out = fut.result()
                outcomes.append(out)
                done += 1
                print(
                    f"[{done}/{total_tasks}] {out.case_id}#r{out.repeat_idx + 1}: "
                    f"verdict={out.verdict} score={out.score} gate={out.gate_passed} "
                    f"calls={out.llm_calls} cost=${out.cost_usd:.3f} err={out.error}",
                    flush=True,
                )

    rows = _assemble_rows(selected, outcomes)
    thresholds = StabilityThresholds()
    metrics = evaluate_stability_rows(rows, thresholds=thresholds)
    report = StabilityReport(
        run_id=run_id,
        recorded_at=stamp,
        mode=mode,
        phase=phase,
        rubric_version=rubric_version.value,
        repeats=repeats,
        thresholds=thresholds,
        metrics=metrics,
        deals=rows,
    )
    out_ledger = ledger_path or (default_eval_root() / "eval_runs.jsonl")
    out_ledger.parent.mkdir(parents=True, exist_ok=True)
    with out_ledger.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"job": "stability", "report": report.model_dump(mode="json")}) + "\n"
        )
    return report
