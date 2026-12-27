"""Deterministic single triage verdict (`PASS` | `LOOK` | `UNRESOLVED`).

Reconciles `ScoreReport` and `DiligenceTopics` under the owner's power-law
angel-investing rules so two quick-screen artifacts can never silently contradict
each other:
  - False-negative cost >> false-positive cost (8:1–10:1 target).
  - Spiky power-law bets inside `borderline` (40–54.9) surface as `LOOK`.
  - Missing evidence, high spread, or cross-artifact conflict escalates to
    `UNRESOLVED` with the exact reason rather than pretending to be certain.
  - `PASS` is issued only when signals agree and no outlier spike exists.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from angel_memos.models import DiligenceTopics
from angel_memos.scoring import Confidence, FactorName, ScoreBand, ScoreReport

CORE_FACTORS: frozenset[FactorName] = frozenset(
    {
        FactorName.TEAM,
        FactorName.MARKET,
        FactorName.COMMERCIAL_EVIDENCE,
        FactorName.DEFENSIBILITY,
        FactorName.EXECUTION_CAPITAL,
    }
)

SPIKE_FACTOR_THRESHOLD = 75.0
BORDERLINE_NEAR_CONSIDER_THRESHOLD = 52.0
HIGH_SPREAD_THRESHOLD = 15.0

DiligenceVerb = Literal["go", "go_if", "watch", "pass_unless", "pass", "unknown"]


class TriageVerdict(StrEnum):
    """Unified first-line-of-defense triage verdict."""

    PASS = "pass"
    LOOK = "look"
    UNRESOLVED = "unresolved"


class TriageDecision(BaseModel):
    """Auditable deterministic triage output combining score + diligence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: TriageVerdict
    reasons: list[str] = Field(min_length=1)
    spikes: list[str] = Field(default_factory=list)
    unresolved_triggers: list[str] = Field(default_factory=list)
    diligence_verb: DiligenceVerb | None = None
    score_band: ScoreBand
    effective_band: ScoreBand
    score_total: float
    deck_present: bool
    pack_sha256: str | None = None


def parse_diligence_verb(verdict_text: str | None) -> DiligenceVerb | None:
    """Normalize a diligence verdict string to its leading verb.

    Strips a leading `NET MATH UNRELIABLE —` prefix (contract rule 6) before
    inspecting the verb, and distinguishes unconditional `go`/`pass` from
    conditional `go_if`/`pass_unless`/`watch`.
    """
    if verdict_text is None:
        return None
    head = verdict_text.lstrip().upper()
    if head.startswith("NET MATH UNRELIABLE"):
        head = head.removeprefix("NET MATH UNRELIABLE").lstrip(" —-:")
    if head.startswith("GO IF"):
        return "go_if"
    if head.startswith("GO"):
        return "go"
    if head.startswith("PASS UNLESS"):
        return "pass_unless"
    if head.startswith("PASS"):
        return "pass"
    if head.startswith("WATCH"):
        return "watch"
    return "unknown"


def _detect_spikes(
    report: ScoreReport,
    *,
    diligence_verb: DiligenceVerb | None,
    founder_tiers: Sequence[str],
    investor_grades: Sequence[str],
) -> list[str]:
    spikes: list[str] = []
    for factor in report.factors:
        if (
            factor.name in CORE_FACTORS
            and factor.score is not None
            and factor.score >= SPIKE_FACTOR_THRESHOLD
        ):
            spikes.append(
                f"{factor.name.value}={factor.score:.0f} (>={SPIKE_FACTOR_THRESHOLD:.0f})"
            )
    top_founders = [t for t in founder_tiers if t in {"S", "A"}]
    if top_founders:
        spikes.append(f"founder pedigree spike ({','.join(top_founders)})")
    top_investors = [g for g in investor_grades if g == "A"]
    if top_investors:
        spikes.append(f"Tier-A co-investor ({len(top_investors)})")
    if diligence_verb in {"go", "go_if"}:
        spikes.append("diligence verdict is GO/GO IF")
    return spikes


def _detect_unresolved_triggers(
    report: ScoreReport,
    *,
    diligence_verb: DiligenceVerb | None,
    evidence_coverage: float | None,
    diligence_split_vote: bool,
) -> list[str]:
    triggers: list[str] = []
    if not report.deck_present:
        triggers.append("deck_missing")
    if evidence_coverage is not None and evidence_coverage < 0.4:
        triggers.append(f"low evidence coverage ({evidence_coverage:.0%})")
    high_spread = [
        f"{f.name.value}(spread={f.spread:.0f})"
        for f in report.factors
        if f.name in CORE_FACTORS and f.spread >= HIGH_SPREAD_THRESHOLD
    ]
    if high_spread:
        triggers.append("high judge spread: " + ", ".join(high_spread))
    contested = [f.name.value for f in report.factors if f.contested]
    if contested:
        triggers.append("contested critic: " + ", ".join(contested))
    low_conf = [
        f.name.value
        for f in report.factors
        if f.name in CORE_FACTORS and f.confidence is Confidence.LOW
    ]
    if len(low_conf) >= 2:
        triggers.append("multiple low-confidence core factors: " + ", ".join(low_conf))
    if diligence_split_vote:
        triggers.append("diligence multi-sample split vote")
    if diligence_verb == "unknown":
        triggers.append("unparseable diligence verdict")
    return triggers


def compute_triage_verdict(
    report: ScoreReport,
    *,
    diligence_topics: DiligenceTopics | None = None,
    diligence_verdict_text: str | None = None,
    founder_tiers: Sequence[str] = (),
    investor_grades: Sequence[str] = (),
    evidence_coverage: float | None = None,
    diligence_split_vote: bool = False,
    pack_sha256: str | None = None,
) -> TriageDecision:
    """Compute one deterministic triage verdict (`PASS` | `LOOK` | `UNRESOLVED`)."""
    raw_verdict = (
        diligence_topics.verdict_and_open_questions.verdict
        if diligence_topics is not None
        else diligence_verdict_text
    )
    diligence_verb = parse_diligence_verb(raw_verdict)
    effective = report.effective_band or report.band
    spikes = _detect_spikes(
        report,
        diligence_verb=diligence_verb,
        founder_tiers=founder_tiers,
        investor_grades=investor_grades,
    )
    unresolved = _detect_unresolved_triggers(
        report,
        diligence_verb=diligence_verb,
        evidence_coverage=evidence_coverage,
        diligence_split_vote=diligence_split_vote,
    )

    reasons: list[str] = []
    verdict: TriageVerdict

    # 1. Strong Candidate / Consider: surface unless cross-artifact contradiction
    # or severe instability warrants explicit UNRESOLVED review.
    if effective in {ScoreBand.STRONG_CANDIDATE, ScoreBand.CONSIDER}:
        if diligence_verb in {"pass", "pass_unless"} and not spikes:
            verdict = TriageVerdict.UNRESOLVED
            unresolved.append("cross-artifact conflict: score=consider vs diligence=pass")
            reasons.append(
                f"Score is {effective.value} ({report.total:.0f}) while diligence says PASS "
                "with no outlier spike; needs human tie-break."
            )
        else:
            verdict = TriageVerdict.LOOK
            reasons.append(f"Score reached {effective.value} ({report.total:.0f}/100).")
            if diligence_verb in {"pass", "pass_unless"}:
                reasons.append(
                    "Diligence leaned PASS, but outlier spike(s) preserve LOOK under power-law policy."
                )
    # 2. Borderline (40-54.9): power-law spiky-vs-mediocre split.
    elif effective is ScoreBand.BORDERLINE:
        near_consider = report.total >= BORDERLINE_NEAR_CONSIDER_THRESHOLD
        if spikes or near_consider:
            verdict = TriageVerdict.LOOK
            if spikes:
                reasons.append(
                    f"Borderline ({report.total:.0f}) elevated to LOOK due to outlier spike(s): "
                    + ", ".join(spikes)
                    + "."
                )
            if near_consider:
                reasons.append(
                    f"Borderline total ({report.total:.1f}) sits within 3 pts of Consider (>=52)."
                )
        elif unresolved:
            verdict = TriageVerdict.UNRESOLVED
            reasons.append(
                f"Borderline ({report.total:.0f}) has unresolved evidence/stability gaps: "
                + "; ".join(unresolved)
                + "."
            )
        else:
            verdict = TriageVerdict.PASS
            reasons.append(
                f"Borderline ({report.total:.0f}) is flatly mediocre with adequate evidence, "
                "no outlier spike, and non-GO diligence."
            )
    # 3. Pass band (<40): escalate ONLY on direct contradiction with diligence=GO/GO IF.
    else:
        if diligence_verb in {"go", "go_if"}:
            verdict = TriageVerdict.UNRESOLVED
            unresolved.append("cross-artifact conflict: score=pass vs diligence=go")
            reasons.append(
                f"Direct contradiction: score is PASS ({report.total:.0f}) while diligence says GO."
            )
        elif not report.deck_present and spikes:
            verdict = TriageVerdict.UNRESOLVED
            reasons.append(
                "Deckless PASS band still shows a spike ("
                + ", ".join(spikes)
                + "); capture deck or verify one fact before passing."
            )
        else:
            verdict = TriageVerdict.PASS
            reasons.append(
                f"Score is PASS ({report.total:.0f}/100) and diligence does not contradict."
            )

    return TriageDecision(
        verdict=verdict,
        reasons=reasons,
        spikes=spikes,
        unresolved_triggers=unresolved,
        diligence_verb=diligence_verb,
        score_band=report.band,
        effective_band=effective,
        score_total=round(report.total, 2),
        deck_present=report.deck_present,
        pack_sha256=pack_sha256,
    )
