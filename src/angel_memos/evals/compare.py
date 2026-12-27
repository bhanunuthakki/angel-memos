"""Layer 3 brand-blind dual-order pairwise qualification (`compare` + `status`).

Mirrors `earnings-summary/src/kernel/modeleval.py` with angel-specific guards:
  - Gate-first: a gate-refused response is a deterministic loss (no judge call).
  - Dual-order blind judging (`A/B` and `B/A`): order disagreement counts as a tie.
  - Stability precondition: a candidate that fails Layer 1 stability is rejected
    even if it wins pairwise quality.
  - Distinct-deal clustering: one vote per deal, minimum 15 distinct deals,
    95% Wilson lower bound >= 0.70 required for `ADOPT`.
  - Transport/judge outages return `HOLD`, never converting infra failure into
    a quality loss.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from angel_memos.evals.capture import default_eval_root
from angel_memos.evals.judge import DEFAULT_JUDGE_MODEL, JudgeFn, make_opus_judge

Recommendation = Literal["ADOPT", "KEEP", "HOLD"]

MIN_DISTINCT_DEALS = 15
PARITY_THRESHOLD = 0.80
AGREEMENT_THRESHOLD = 0.60
ERROR_RATE_THRESHOLD = 0.50
WILSON_LOWER_BOUND = 0.70

_PAIRWISE_PROMPT_HEADER = """You are a brand-blind investment-research judge comparing two
responses (A and B) to the exact same angel-deal evidence pack. You do NOT know
which model or prompt version produced A or B, and the order is randomized.

Judge in strict priority order:
1. Grounding & provenance: every load-bearing figure traces to the evidence;
   company claims are separated from third-party facts; no fabricated metrics.
2. Materiality & decision usefulness: isolates the 2-3 debates that decide the
   deal, tests entry-price / break-even math, and gives checkable public next actions.
3. Contradiction handling: third-party events and prior-company outcomes outweigh
   pitch claims; conflicts are surfaced rather than smoothed over.
4. Power-law candor & bounded gaps: preserves genuine outlier spikes while stating
   missing evidence once and reasoning around it.
5. Concision: when otherwise equal, the tighter, less padded response wins.

Call it a "tie" when neither response is clearly better on the first criterion
that separates them.

Return ONLY JSON: {"winner": "A" | "B" | "tie", "reason": "<one sentence>"}
"""


class PairwiseCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    evidence_text: str
    incumbent_body: str
    candidate_body: str
    incumbent_gate_passed: bool = True
    candidate_gate_passed: bool = True
    incumbent_error: str | None = None
    candidate_error: str | None = None


class PairwiseCaseOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    result: str
    effective_winner: Literal["candidate", "incumbent", "tie", "error", "both_refused"]


def _empty_outcomes() -> list[PairwiseCaseOutcome]:
    return []


class CompareTally(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempted: int = 0
    incumbent_errors: int = 0
    candidate_errors: int = 0
    both_refused: int = 0
    incumbent_refused: int = 0
    candidate_refused: int = 0
    judgments: int = 0
    judge_errors: int = 0
    judged: int = 0
    agreed: int = 0
    # Final per-deal outcomes (one vote per distinct deal; order disagreement -> tie).
    candidate_wins: int = 0
    incumbent_wins: int = 0
    ties: int = 0
    orders: dict[str, list[int]] = Field(default_factory=lambda: {"ab": [0, 0, 0], "ba": [0, 0, 0]})
    cases: list[PairwiseCaseOutcome] = Field(default_factory=_empty_outcomes)


class CompareVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    purpose: str
    incumbent: str
    candidate: str
    judge_model: str
    recorded_at: str
    stability_passed: bool
    recommendation: Recommendation
    label: str
    reason: str
    parity_rate: float | None = None
    wilson_lower_bound: float | None = None
    agreement_rate: float | None = None
    tally: CompareTally


def wilson_lower_bound(successes: int, n: int, z: float = 1.96) -> float:
    """95% Wilson score lower bound for binomial proportion `successes / n`."""
    if n <= 0:
        return 0.0
    p = successes / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    spread = z * ((p * (1.0 - p) / n + (z * z) / (4.0 * n * n)) ** 0.5) / denom
    return max(0.0, center - spread)


def _judge_once(
    evidence_text: str,
    first: str,
    second: str,
    judge_fn: JudgeFn,
) -> Literal["A", "B", "tie"] | None:
    prompt = (
        f"{_PAIRWISE_PROMPT_HEADER}\n"
        f"<evidence>\n{evidence_text[:25_000]}\n</evidence>\n\n"
        f"<response_a>\n{first}\n</response_a>\n\n"
        f"<response_b>\n{second}\n</response_b>\n"
    )
    try:
        reply = judge_fn(prompt)
        start, end = reply.find("{"), reply.rfind("}")
        if not (0 <= start < end):
            return None
        loaded: object = json.loads(reply[start : end + 1])
    except Exception:
        return None
    if not isinstance(loaded, dict):
        return None
    winner = cast("dict[str, object]", loaded).get("winner")
    if winner in {"A", "B", "tie"}:
        return cast("Literal['A', 'B', 'tie']", winner)
    return None


def _record_order(tally: CompareTally, order: str, winner: str) -> None:
    idx = {"candidate": 0, "incumbent": 1, "tie": 2}[winner]
    tally.orders[order][idx] += 1


def decide_compare(
    tally: CompareTally,
    *,
    stability_passed: bool,
    min_n: int = MIN_DISTINCT_DEALS,
    parity: float = PARITY_THRESHOLD,
    agreement: float = AGREEMENT_THRESHOLD,
    wilson_lb: float = WILSON_LOWER_BOUND,
) -> tuple[Recommendation, str, str, float | None, float | None, float | None]:
    """Return `(recommendation, label, reason, parity_rate, wilson_lb, agreement_rate)`."""
    if tally.attempted == 0:
        return "HOLD", "no_cases", "no cases attempted", None, None, None
    cand_err_rate = tally.candidate_errors / tally.attempted
    if cand_err_rate >= ERROR_RATE_THRESHOLD:
        return (
            "HOLD",
            "candidate_errored",
            f"candidate transport failed on {cand_err_rate:.0%} of cases",
            None,
            None,
            None,
        )
    if tally.judgments > 0 and (tally.judge_errors / tally.judgments) >= ERROR_RATE_THRESHOLD:
        return (
            "HOLD",
            "judge_degraded",
            "judge failed on >=50% of judgments; nothing measured",
            None,
            None,
            None,
        )
    if not stability_passed:
        return (
            "KEEP",
            "stability_failed",
            "candidate failed Layer 1 stability precondition",
            None,
            None,
            None,
        )
    n = tally.judged
    if n < min_n:
        return (
            "HOLD",
            "insufficient_deals",
            f"only {n} distinct judged deal(s); need {min_n}",
            None,
            None,
            None,
        )
    if (tally.candidate_refused / n) >= ERROR_RATE_THRESHOLD:
        return (
            "KEEP",
            "gate_refused",
            f"Layer 0 gate refused candidate on {tally.candidate_refused}/{n} deals",
            None,
            None,
            None,
        )

    agree_rate = tally.agreed / n
    # Per-deal parity: candidate wins or ties (order disagreements already mapped to tie).
    parity_successes = tally.candidate_wins + tally.ties
    parity_rate = parity_successes / n
    lb = wilson_lower_bound(parity_successes, n)

    if agree_rate < agreement:
        return (
            "HOLD",
            "low_judge_agreement",
            f"judge order agreement {agree_rate:.0%} < {agreement:.0%} (position bias / noise)",
            round(parity_rate, 4),
            round(lb, 4),
            round(agree_rate, 4),
        )
    if any(o[1] > o[0] for o in tally.orders.values()):
        return (
            "KEEP",
            "incumbent_majority",
            "incumbent won more deals in at least one presentation order",
            round(parity_rate, 4),
            round(lb, 4),
            round(agree_rate, 4),
        )
    if parity_rate >= parity and lb >= wilson_lb:
        return (
            "ADOPT",
            "parity_cleared",
            f"parity {parity_rate:.0%} (95% Wilson LB {lb:.2f}), agreement {agree_rate:.0%}",
            round(parity_rate, 4),
            round(lb, 4),
            round(agree_rate, 4),
        )
    return (
        "HOLD",
        "mixed",
        f"parity {parity_rate:.0%} (Wilson LB {lb:.2f}), agreement {agree_rate:.0%}",
        round(parity_rate, 4),
        round(lb, 4),
        round(agree_rate, 4),
    )


def run_pairwise_compare(
    cases: Sequence[PairwiseCase],
    *,
    purpose: str,
    incumbent: str,
    candidate: str,
    stability_passed: bool,
    judge_fn: JudgeFn | None = None,
    judge_model: str = DEFAULT_JUDGE_MODEL,
    min_n: int = MIN_DISTINCT_DEALS,
    ledger_path: Path | None = None,
) -> CompareVerdict:
    """Run gate-first, dual-order blind pairwise evaluation and append to ledger."""
    caller = judge_fn or make_opus_judge(model=judge_model)
    tally = CompareTally()

    # Enforce distinct-deal clustering: one vote per distinct case_id.
    seen_ids: set[str] = set()
    for case in cases:
        if case.case_id in seen_ids:
            continue
        seen_ids.add(case.case_id)
        tally.attempted += 1

        if case.incumbent_error or case.candidate_error:
            tally.incumbent_errors += int(bool(case.incumbent_error))
            tally.candidate_errors += int(bool(case.candidate_error))
            tally.cases.append(
                PairwiseCaseOutcome(
                    case_id=case.case_id,
                    result="error",
                    effective_winner="error",
                )
            )
            continue

        if not case.incumbent_gate_passed and not case.candidate_gate_passed:
            tally.both_refused += 1
            tally.cases.append(
                PairwiseCaseOutcome(
                    case_id=case.case_id,
                    result="both_refused",
                    effective_winner="both_refused",
                )
            )
            continue

        if not case.incumbent_gate_passed or not case.candidate_gate_passed:
            tally.incumbent_refused += int(not case.incumbent_gate_passed)
            tally.candidate_refused += int(not case.candidate_gate_passed)
            winner: Literal["candidate", "incumbent"] = (
                "incumbent" if not case.candidate_gate_passed else "candidate"
            )
            for order in ("ab", "ba"):
                _record_order(tally, order, winner)
            tally.judged += 1
            tally.agreed += 1
            if winner == "candidate":
                tally.candidate_wins += 1
            else:
                tally.incumbent_wins += 1
            tally.cases.append(
                PairwiseCaseOutcome(
                    case_id=case.case_id,
                    result=f"gate:{winner}",
                    effective_winner=winner,
                )
            )
            continue

        ab = _judge_once(case.evidence_text, case.incumbent_body, case.candidate_body, caller)
        ba = _judge_once(case.evidence_text, case.candidate_body, case.incumbent_body, caller)
        tally.judgments += 2
        tally.judge_errors += int(ab is None) + int(ba is None)
        if ab is None or ba is None:
            tally.cases.append(
                PairwiseCaseOutcome(
                    case_id=case.case_id,
                    result="judge_error",
                    effective_winner="error",
                )
            )
            continue

        mapped_ab = {"A": "incumbent", "B": "candidate", "tie": "tie"}[ab]
        mapped_ba = {"A": "candidate", "B": "incumbent", "tie": "tie"}[ba]
        _record_order(tally, "ab", mapped_ab)
        _record_order(tally, "ba", mapped_ba)
        tally.judged += 1
        same = mapped_ab == mapped_ba
        tally.agreed += int(same)
        # Position disagreement explicitly counts as a tie.
        effective: Literal["candidate", "incumbent", "tie"] = (
            cast("Literal['candidate', 'incumbent', 'tie']", mapped_ab) if same else "tie"
        )
        if effective == "candidate":
            tally.candidate_wins += 1
        elif effective == "incumbent":
            tally.incumbent_wins += 1
        else:
            tally.ties += 1
        tally.cases.append(
            PairwiseCaseOutcome(
                case_id=case.case_id,
                result=f"{mapped_ab}/{mapped_ba}",
                effective_winner=effective,
            )
        )

    rec, label, reason, p_rate, lb, a_rate = decide_compare(
        tally,
        stability_passed=stability_passed,
        min_n=min_n,
    )
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    verdict = CompareVerdict(
        purpose=purpose,
        incumbent=incumbent,
        candidate=candidate,
        judge_model=judge_model,
        recorded_at=stamp,
        stability_passed=stability_passed,
        recommendation=rec,
        label=label,
        reason=reason,
        parity_rate=p_rate,
        wilson_lower_bound=lb,
        agreement_rate=a_rate,
        tally=tally,
    )
    out_ledger = ledger_path or (default_eval_root() / "eval_runs.jsonl")
    out_ledger.parent.mkdir(parents=True, exist_ok=True)
    with out_ledger.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"job": "compare", "verdict": verdict.model_dump(mode="json")}) + "\n"
        )
    return verdict


def summarize_eval_status(ledger_path: Path | None = None) -> str:
    """Human-readable summary of recent stability, owner-bar grade, and compare runs."""
    path = ledger_path or (default_eval_root() / "eval_runs.jsonl")
    if not path.is_file():
        return f"No eval runs recorded yet at {path}."
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return f"No eval runs recorded yet at {path}."

    counts: dict[str, int] = {"stability": 0, "owner_bar_grade": 0, "compare": 0}
    recent: list[str] = []
    for raw in lines:
        try:
            row = cast("dict[str, object]", json.loads(raw))
        except json.JSONDecodeError:
            continue
        job = str(row.get("job", "unknown"))
        counts[job] = counts.get(job, 0) + 1
    for raw in lines[-8:]:
        try:
            row = cast("dict[str, object]", json.loads(raw))
        except json.JSONDecodeError:
            continue
        job = str(row.get("job", "unknown"))
        if job == "stability" and isinstance(row.get("report"), dict):
            rep = cast("dict[str, object]", row["report"])
            metrics = cast("dict[str, object]", rep.get("metrics", {}))
            recent.append(
                f"  [stability] {rep.get('mode')}/{rep.get('phase')} ({rep.get('rubric_version')}): "
                f"all_passed={metrics.get('all_passed')} pw={metrics.get('pairwise_agreement')} "
                f"sd={metrics.get('within_deal_sd')} flips={metrics.get('extreme_flips')}"
            )
        elif job == "owner_bar_grade" and isinstance(row.get("result"), dict):
            res = cast("dict[str, object]", row["result"])
            recent.append(
                f"  [grade] {res.get('company')} ({res.get('purpose')}): "
                f"status={res.get('status')} score={res.get('score')} passed={res.get('passed')}"
            )
        elif job == "compare" and isinstance(row.get("verdict"), dict):
            ver = cast("dict[str, object]", row["verdict"])
            recent.append(
                f"  [compare] {ver.get('purpose')} {ver.get('incumbent')} vs {ver.get('candidate')}: "
                f"{ver.get('recommendation')} ({ver.get('label')})"
            )

    header = f"Eval ledger: {path} — " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    return "\n".join([header, "Recent runs:", *recent])
