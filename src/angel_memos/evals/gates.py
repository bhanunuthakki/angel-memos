"""Layer 0 deterministic verification gates for angel-memos artifacts.

Mirrors `earnings-summary/src/kernel/artifacts.py`: deterministic gates run
BEFORE any LLM judge and before accepting a generated report. A body that
fails the gate gets at most one revision listing every failure; if it still
fails, it is marked `REFUSED` (a deterministic loss, judged by no model).
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from angel_memos.doc_entries import PublicDocEntry
from angel_memos.masking import find_public_leaks
from angel_memos.models import AngelListMetadata, Decision, DiligenceSection, DiligenceTopics
from angel_memos.scoring import (
    RubricVersion,
    ScoreBand,
    ScoreReport,
    aggregate_total,
    band_for,
    normalized_total,
)
from angel_memos.triage import parse_diligence_verb

GATE_VERSION = "angel-gate-v1"

# Banned asks checked ONLY inside ask fields (`top_priorities` and `kill_conditions`),
# never inside prose like "Evidence universe: ... no data room".
_BANNED_ASK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("data_room_ask", re.compile(r"\bdata\s+room\b", re.IGNORECASE)),
    ("cap_table_ask", re.compile(r"\bcap\s+table\b", re.IGNORECASE)),
    ("reference_call_ask", re.compile(r"\breference\s+call", re.IGNORECASE)),
    ("founder_qa_ask", re.compile(r"\bfounder\s+q&a\b", re.IGNORECASE)),
    ("monthly_pnl_ask", re.compile(r"\bmonthly\s+p&l\b", re.IGNORECASE)),
    ("billing_dashboard_ask", re.compile(r"\bbilling\s+dashboard\b", re.IGNORECASE)),
    ("signed_msa_ask", re.compile(r"\bsigned\s+msa\b", re.IGNORECASE)),
    (
        "placeholder_ask",
        re.compile(r"\b(?:TBD|TO\s+VERIFY|to\s+be\s+researched)\b|\$XX", re.IGNORECASE),
    ),
)

_VAGUE_KILL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bif\s+execution\s+is\s+poor\b", re.IGNORECASE),
    re.compile(r"\bif\s+(?:the\s+)?moat\s+doesn'?t\s+hold\b", re.IGNORECASE),
    re.compile(r"\bworth\s+probing\b", re.IGNORECASE),
    re.compile(r"\bmixed\s+signals\b", re.IGNORECASE),
    re.compile(r"\bcautiously\s+interesting\b", re.IGNORECASE),
    re.compile(r"\bif\s+competition\s+increases\b", re.IGNORECASE),
    re.compile(r"\bif\s+(?:they|the\s+team)\s+struggles?\b", re.IGNORECASE),
)

_DEEP_DIVE_REQUIRED_SECTIONS: tuple[str, ...] = tuple(f"## {i}." for i in range(1, 14))
_DEEP_CITE_RE = re.compile(r"\[source:[^\[\]]*\b(primary|secondary)\b[^\[\]]*\]", re.IGNORECASE)
_DEEP_MALFORMED_CITE_RE = re.compile(r"\[source:([^\[\]]+)\]", re.IGNORECASE)
_DEEP_VERDICT_RE = re.compile(
    r"\b(?:GO\s+IF|GO\b|PASS\s+UNLESS|PASS\b|WATCH\s+WHEN|WATCH\b)",
    re.IGNORECASE,
)
_DEEP_ASOF_RE = re.compile(
    r"\b(?:as\s+of|accessed?\s*:?)\s*\d{4}-\d{2}-\d{2}|\b20\d{2}-\d{2}-\d{2}\b", re.IGNORECASE
)
_PLACEHOLDER_RE = re.compile(r"\bTBD\b|\$XX[A-Za-z]?\b|\bTODO\b")

_REVIEW_HEADINGS: tuple[str, ...] = (
    "steelman the opposite verdict",
    "weaknesses in the stated reasoning",
    "missing considerations",
    "bias and process checks",
    "follow-up actions",
    "bottom line",
)
_REVIEW_VERDICT_WORDS_RE = re.compile(r"\b(?:defensible|marginal|needs\s+rework)\b", re.IGNORECASE)


class GateFailure(BaseModel):
    """One deterministic invariant violation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    location: str = Field(min_length=1)
    message: str = Field(min_length=1)


def _empty_failures() -> list[GateFailure]:
    return []


class GateResult(BaseModel):
    """Result of running a Layer 0 deterministic gate on one artifact."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_kind: str = Field(min_length=1)
    passed: bool
    failures: list[GateFailure] = Field(default_factory=_empty_failures)
    gate_version: str = GATE_VERSION


def _section_pairs(topics: DiligenceTopics) -> list[tuple[str, DiligenceSection]]:
    standard: list[tuple[str, DiligenceSection]] = [
        ("business_overview", topics.business_overview),
        ("strategy", topics.strategy),
        ("value_chain", topics.value_chain),
        ("competitive_landscape", topics.competitive_landscape),
        ("opportunities_and_risks", topics.opportunities_and_risks),
        ("team", topics.team),
        ("financials", topics.financials),
        ("scenario_analysis", topics.scenario_analysis),
        ("verdict_and_open_questions", topics.verdict_and_open_questions),
    ]
    for idx, supp in enumerate(topics.supplementary, start=1):
        standard.append((f"supplementary[{idx}]:{supp.title}", supp))
    return standard


def gate_diligence(
    topics: DiligenceTopics,
    angellist: AngelListMetadata,
    *,
    deck_present: bool,
) -> GateResult:
    """Layer 0 deterministic gate for `DiligenceTopics`."""
    failures: list[GateFailure] = []

    # 1. Every section verdict takes a side (GO / PASS / WATCH).
    for name, section in _section_pairs(topics):
        verb = parse_diligence_verb(section.verdict)
        if verb == "unknown":
            failures.append(
                GateFailure(
                    code="verdict_missing_verb",
                    location=f"{name}.verdict",
                    message=(
                        f"Verdict must start with GO, PASS, or WATCH; got: {section.verdict[:80]!r}"
                    ),
                )
            )
        for pattern in _VAGUE_KILL_PATTERNS:
            if pattern.search(section.verdict):
                failures.append(
                    GateFailure(
                        code="banned_hedging_verdict",
                        location=f"{name}.verdict",
                        message=f"Verdict uses banned hedging language: {section.verdict[:80]!r}",
                    )
                )

    # 2. Ask fields only (`top_priorities` + `kill_conditions`): no banned inaccessible asks.
    for idx, item in enumerate(topics.top_priorities, start=1):
        for code, pattern in _BANNED_ASK_PATTERNS:
            if pattern.search(item):
                failures.append(
                    GateFailure(
                        code=code,
                        location=f"top_priorities[{idx}]",
                        message=f"Banned inaccessible/placeholder ask: {item[:100]!r}",
                    )
                )

    for name, section in _section_pairs(topics):
        for idx, kill in enumerate(section.kill_conditions, start=1):
            for code, pattern in _BANNED_ASK_PATTERNS:
                if pattern.search(kill):
                    failures.append(
                        GateFailure(
                            code=code,
                            location=f"{name}.kill_conditions[{idx}]",
                            message=f"Banned inaccessible/placeholder kill condition: {kill[:100]!r}",
                        )
                    )
            for vague in _VAGUE_KILL_PATTERNS:
                if vague.search(kill):
                    failures.append(
                        GateFailure(
                            code="vague_kill_condition",
                            location=f"{name}.kill_conditions[{idx}]",
                            message=f"Kill condition is not falsifiable: {kill[:100]!r}",
                        )
                    )

    # 3. Terms-gap rule 6: incomplete TERMS requires explicit NET MATH UNRELIABLE prefix.
    # (Evidence universe is now rendered deterministically from EvidencePack in HTML,
    # eliminating unnecessary LLM revision calls for a boilerplate footer.)
    gaps = angellist.terms_gaps()
    if gaps:
        for attr in ("financials", "scenario_analysis"):
            verdict_text = getattr(topics, attr).verdict
            if "NET MATH UNRELIABLE" not in verdict_text.upper():
                failures.append(
                    GateFailure(
                        code="terms_gap_unflagged",
                        location=f"{attr}.verdict",
                        message=(
                            f"TERMS parse incomplete ({', '.join(gaps)}); verdict must open with "
                            "'NET MATH UNRELIABLE —'."
                        ),
                    )
                )

    # 4. Scenario arithmetic sanity: return_mom cannot exceed undiluted exit_value_usd / post_money_usd.
    post_money = angellist.post_money_usd
    if post_money > 0:
        for outcome in topics.scenario_analysis.scenarios:
            if outcome.exit_value_usd is not None and outcome.exit_value_usd >= 0:
                max_gross_mom = outcome.exit_value_usd / post_money
                # Allow 10% rounding tolerance; dilution can only reduce gross MoM, never inflate it.
                if outcome.return_mom > max_gross_mom * 1.10 + 0.05:
                    failures.append(
                        GateFailure(
                            code="scenario_math_inconsistent",
                            location=f"scenario_analysis.scenarios[{outcome.name}]",
                            message=(
                                f"return_mom={outcome.return_mom:.2f}x exceeds undiluted "
                                f"exit_value/post_money={max_gross_mom:.2f}x."
                            ),
                        )
                    )

    # 5. Deckless discipline: no unconditional GO without a pitch deck.
    if not deck_present and parse_diligence_verb(topics.verdict_and_open_questions.verdict) == "go":
        failures.append(
            GateFailure(
                code="deckless_unconditional_go",
                location="verdict_and_open_questions.verdict",
                message=(
                    "Deckless brief cannot issue an unconditional 'GO.'; use 'GO IF <specific>', "
                    "'WATCH', or 'PASS'."
                ),
            )
        )

    return GateResult(
        artifact_kind="diligence_topics",
        passed=not failures,
        failures=failures,
    )


def gate_score(
    report: ScoreReport,
    *,
    fallback_used: bool = False,
    forbid_fallback: bool = False,
) -> GateResult:
    """Layer 0 deterministic gate for `ScoreReport`."""
    failures: list[GateFailure] = []

    if report.rubric_version is RubricVersion.V1:
        expected_total = aggregate_total(report.factors)
        expected_cov = 1.0
    else:
        expected_total, expected_cov = normalized_total(report.factors)

    if not math.isclose(report.total, expected_total, abs_tol=0.15):
        failures.append(
            GateFailure(
                code="score_total_mismatch",
                location="total",
                message=f"Recorded total {report.total:.2f} != recomputed {expected_total:.2f}.",
            )
        )
    if not math.isclose(report.score_coverage, expected_cov, abs_tol=1e-3):
        failures.append(
            GateFailure(
                code="score_coverage_mismatch",
                location="score_coverage",
                message=(
                    f"Recorded coverage {report.score_coverage:.3f} != recomputed {expected_cov:.3f}."
                ),
            )
        )
    expected_band = band_for(report.total)
    if report.band is not expected_band:
        failures.append(
            GateFailure(
                code="score_band_mismatch",
                location="band",
                message=f"Recorded band {report.band.value} != {expected_band.value}.",
            )
        )
    if not report.deck_present and report.rubric_version is not RubricVersion.V1:
        gate_codes = {g.code for g in report.gates}
        if "deck_missing" not in gate_codes:
            failures.append(
                GateFailure(
                    code="deck_missing_gate_absent",
                    location="gates",
                    message="Deckless v2+ report must carry the `deck_missing` gate.",
                )
            )
        effective = report.effective_band or report.band
        if effective is ScoreBand.STRONG_CANDIDATE:
            failures.append(
                GateFailure(
                    code="deckless_uncapped_strong",
                    location="effective_band",
                    message="Deckless report cannot have effective_band=strong_candidate.",
                )
            )
    if forbid_fallback and fallback_used:
        failures.append(
            GateFailure(
                code="silent_fallback_used",
                location="llm_calls",
                message="Cross-provider fallback occurred during a no-fallback run.",
            )
        )

    return GateResult(
        artifact_kind="score_report",
        passed=not failures,
        failures=failures,
    )


def gate_deep_dive(memo_md: str) -> GateResult:
    """Layer 0 deterministic gate for `research_memo.md` (13-section deep dive)."""
    failures: list[GateFailure] = []
    if len(memo_md.strip()) < 4000:
        failures.append(
            GateFailure(
                code="deep_dive_too_short",
                location="body",
                message=f"Deep dive is only {len(memo_md.strip())} chars (<4000 minimum).",
            )
        )
    missing_secs = [sec for sec in _DEEP_DIVE_REQUIRED_SECTIONS if sec not in memo_md]
    if missing_secs:
        failures.append(
            GateFailure(
                code="missing_sections",
                location="headings",
                message="Missing required deep-dive sections: " + ", ".join(missing_secs),
            )
        )

    valid_cites = _DEEP_CITE_RE.findall(memo_md)
    all_cites = _DEEP_MALFORMED_CITE_RE.findall(memo_md)
    if len(valid_cites) < 5:
        failures.append(
            GateFailure(
                code="insufficient_citations",
                location="citations",
                message=(
                    f"Only {len(valid_cites)} valid `[source: ..., primary|secondary]` "
                    "citations found (minimum 5)."
                ),
            )
        )
    malformed = len(all_cites) - len(valid_cites)
    if malformed > 0:
        failures.append(
            GateFailure(
                code="malformed_citations",
                location="citations",
                message=(
                    f"{malformed} `[source: ...]` citation(s) missing explicit "
                    "`primary` or `secondary` source type."
                ),
            )
        )
    if _PLACEHOLDER_RE.search(memo_md):
        failures.append(
            GateFailure(
                code="placeholder_text",
                location="body",
                message="Contains banned placeholder text (`TBD`, `$XX`, or `TODO`).",
            )
        )
    if not _DEEP_ASOF_RE.search(memo_md):
        failures.append(
            GateFailure(
                code="missing_as_of_date",
                location="body",
                message="Missing ISO `as of` / access date for freshness-sensitive evidence.",
            )
        )
    sec1 = memo_md.partition("## 1.")[2].partition("## 2.")[0]
    sec13 = memo_md.partition("## 13.")[2]
    if not _DEEP_VERDICT_RE.search(sec1 + "\n" + sec13):
        failures.append(
            GateFailure(
                code="missing_recommendation_side",
                location="section_1_or_13",
                message="Deep dive must state a clear GO / GO IF / PASS / PASS UNLESS / WATCH call.",
            )
        )
    sec10 = memo_md.partition("## 10.")[2].partition("## 11.")[0]
    if sec10 and not re.search(r"round[- ]sufficiency|milestone|inflection", sec10, re.IGNORECASE):
        failures.append(
            GateFailure(
                code="missing_round_sufficiency",
                location="section_10",
                message="Section 10 must include the milestone ladder and round-sufficiency test.",
            )
        )

    return GateResult(
        artifact_kind="deep_dive",
        passed=not failures,
        failures=failures,
    )


def gate_decision_review(
    review_md: str,
    *,
    expected_inputs: Sequence[str] = (),
    observed_inputs: Sequence[str] = (),
) -> GateResult:
    """Layer 0 deterministic gate for `decision_review.md`."""
    failures: list[GateFailure] = []
    lowered = review_md.casefold()
    for heading in _REVIEW_HEADINGS:
        if heading not in lowered:
            failures.append(
                GateFailure(
                    code="missing_review_section",
                    location="headings",
                    message=f"Missing required review section heading: '{heading}'.",
                )
            )
    bottom = lowered.partition("bottom line")[2]
    if not _REVIEW_VERDICT_WORDS_RE.search(bottom):
        failures.append(
            GateFailure(
                code="missing_bottom_line_verdict",
                location="bottom_line",
                message="Bottom line must state 'defensible', 'marginal', or 'needs rework'.",
            )
        )
    missing_inputs = sorted(set(expected_inputs) - set(observed_inputs))
    if missing_inputs:
        failures.append(
            GateFailure(
                code="incomplete_input_manifest",
                location="inputs",
                message="Decision review omitted available folder artifacts: "
                + ", ".join(missing_inputs),
            )
        )
    return GateResult(
        artifact_kind="decision_review",
        passed=not failures,
        failures=failures,
    )


def _derived_number_leaks(
    text: str,
    *,
    post_money_usd: float,
    base_metric_usd: float | None,
) -> list[str]:
    """Catch exact implied multiples or unbucketed exact millions that leak private terms."""
    leaks: list[str] = []
    # Exact decimal millions like "$195.0M" or "$64.2M" matching post-money within 0.5%.
    for match in re.finditer(r"\$(\d+(?:\.\d+)?)\s*(?:m|million)\b", text, re.IGNORECASE):
        val_usd = float(match.group(1)) * 1_000_000.0
        if post_money_usd > 0 and abs(val_usd - post_money_usd) / post_money_usd <= 0.01:
            leaks.append(f"derived-post-money:{match.group(0)}")
    # Exact implied multiple (e.g. "8.48x") when both post_money and base_metric are known.
    if base_metric_usd and base_metric_usd > 0 and post_money_usd > 0:
        exact_mult = post_money_usd / base_metric_usd
        for match in re.finditer(r"\b(\d+\.\d{1,2})x\b", text, re.IGNORECASE):
            found = float(match.group(1))
            if abs(found - exact_mult) <= 0.05:
                leaks.append(f"derived-multiple:{match.group(0)}")
    return list(dict.fromkeys(leaks))


def gate_public_entry(
    entry: PublicDocEntry,
    decision: Decision,
    angellist: AngelListMetadata | None = None,
) -> GateResult:
    """Layer 0 privacy & structure gate for `PublicDocEntry`."""
    failures: list[GateFailure] = []
    blob = entry.model_dump_json()
    aliases = (
        [angellist.company]
        if angellist is not None and angellist.company != decision.company
        else []
    )
    founders = list(angellist.founders) if angellist is not None else []
    private_values: list[float] = []
    if angellist is not None:
        private_values.extend(
            v
            for v in (
                angellist.pre_money_usd,
                angellist.estimated_round_size_usd,
                angellist.allocation_usd,
                angellist.leads_investment_usd,
                angellist.min_investment_usd,
                angellist.total_prior_capital_usd,
            )
            if v is not None
        )
    if decision.current_base_metric_usd is not None:
        private_values.append(decision.current_base_metric_usd)

    leaks = find_public_leaks(
        blob,
        company=decision.company,
        aliases=aliases,
        founders=founders,
        check_usd=decision.check_usd,
        post_money_usd=decision.post_money_usd,
        private_values=private_values,
        private_only_terms=[
            *(angellist.co_investors if angellist is not None else []),
            *entry.private_only_terms,
        ],
    )
    for leak in leaks:
        failures.append(
            GateFailure(
                code="public_leak",
                location="public_entry",
                message=f"Leak guard triggered: {leak}",
            )
        )
    for derived in _derived_number_leaks(
        blob,
        post_money_usd=decision.post_money_usd,
        base_metric_usd=decision.current_base_metric_usd,
    ):
        failures.append(
            GateFailure(
                code="derived_number_leak",
                location="public_entry",
                message=f"Unbucketed derived figure leaks private terms: {derived}",
            )
        )
    return GateResult(
        artifact_kind="public_entry",
        passed=not failures,
        failures=failures,
    )


def format_gate_revision_prompt(original_prompt: str, failures: Sequence[GateFailure]) -> str:
    """Build the single gate-driven revision prompt listing all failures at once."""
    bullet_list = "\n".join(f"  - [{f.code}] ({f.location}): {f.message}" for f in failures)
    return (
        f"{original_prompt}\n\n"
        "=== GATE REVISION REQUIRED (fix every item below in one pass) ===\n"
        f"{bullet_list}\n"
        "Return ONLY the corrected structured JSON."
    )


def gate_folder(folder: Path) -> list[GateResult]:
    """Run all applicable Layer 0 gates on saved artifacts inside `folder` (0 LLM calls)."""
    from angel_memos.evals.capture import parse_cached_angellist
    from angel_memos.materials import ANGELLIST_CACHE_FILENAME, DECK_CACHE_FILENAME

    results: list[GateResult] = []
    al = parse_cached_angellist(folder / ANGELLIST_CACHE_FILENAME)
    deck_present = (folder / DECK_CACHE_FILENAME).is_file() or any(
        p.suffix.lower() == ".pdf" and ("deck" in p.name.lower() or "pitch" in p.name.lower())
        for p in folder.iterdir()
        if p.is_file()
    )

    dil_json = folder / "diligence_topics.json"
    if dil_json.is_file() and al is not None:
        topics = DiligenceTopics.model_validate_json(dil_json.read_text(encoding="utf-8"))
        results.append(gate_diligence(topics, al, deck_present=deck_present))

    score_json = folder / "score_report.json"
    if score_json.is_file():
        report = ScoreReport.model_validate_json(score_json.read_text(encoding="utf-8"))
        results.append(gate_score(report))

    deep_md = folder / "research_memo.md"
    if deep_md.is_file():
        results.append(gate_deep_dive(deep_md.read_text(encoding="utf-8")))

    review_md = folder / "decision_review.md"
    if review_md.is_file():
        results.append(gate_decision_review(review_md.read_text(encoding="utf-8")))

    return results
