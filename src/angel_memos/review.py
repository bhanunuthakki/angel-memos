"""Adversarial decision review.

Run after `decision.md` is written, before Phase B memo generation. Reads
the decision + materials and asks Claude to pressure-test the decision —
steelman the opposite verdict, identify weaknesses in reasoning, flag
missing considerations, recommend follow-up actions.

The output (`decision_review.md`) is a working document the user reads to
decide whether to iterate on `decision.md` before committing the memo.
"""

import re
from pathlib import Path

from angel_memos.diligence import DILIGENCE_HTML_FILENAME, DILIGENCE_JSON_FILENAME
from angel_memos.evals.gates import gate_decision_review
from angel_memos.llm import Purpose, call_llm, record_llm_calls
from angel_memos.materials import (
    Materials,
    load_materials,
    load_or_parse_deck,
    read_text,
)
from angel_memos.models import AngelListMetadata, Decision, DeckContent, DiligenceTopics
from angel_memos.run_manifest import (
    append_phase_run,
    build_phase_run_record,
    cache_hit_snapshot,
)
from angel_memos.scoring import RESEARCH_MEMO_FILENAME, SCORE_JSON_FILENAME, ScoreReport

_REVIEW_SYSTEM_PROMPT = """You are a senior investor reviewing another
investor's stated decision on a private deal. Your sole job in this pass is
to ADVERSARIALLY pressure-test the decision — surface weaknesses in their
reasoning, biases that may have shaped the call, and considerations they
appear to have underweighted or missed.

DO NOT:
- Restate the decision back to them
- Summarize the deal materials
- Affirm the verdict ("good call!" "well-reasoned" etc.)
- Give a five-section memo

DO produce a tight, sharp critique structured as follows (Markdown):

# Adversarial Review

## Steelman the opposite verdict
2-3 paragraphs constructing the strongest version of the OPPOSITE decision
(if they're passing, argue for buying; if they're buying, argue for passing).
Use specifics from the materials. This is the case the user did not make to
themselves.

## Weaknesses in the stated reasoning
3-5 bullets. Each should name a specific claim or assumption from the user's
`top_reasons` / `raw_reasoning` and surface a falsifiable challenge to it.
"You assumed X; here's why X might be wrong" — not "consider whether X."

## Missing considerations
2-3 bullets identifying important factors the decision didn't address —
e.g., a competitor not named, a regulatory risk not flagged, a base-rate
analysis not done, a key-person risk not considered. Be specific.

## Bias and process checks
1-3 bullets calling out potential cognitive biases (recency, narrative,
team-attraction, valuation-anchoring) and process failures (insufficient
time, conflict of interest, insufficient expert references).

## Follow-up actions to firm up conviction
2-3 specific, actionable items the user could do in <5 hours of effort that
would most change the calibration of the decision.

## Bottom line
One paragraph: is the decision DEFENSIBLE AS-IS given the available
materials and stated rationale, or does it need rework? Be direct. Use
"defensible," "marginal," or "needs rework" as the verdict word."""


def run_decision_review(folder: Path) -> Path:
    """End-to-end adversarial review of `<folder>/decision.md`. Writes
    `<folder>/decision_review.md` and returns the path."""
    from angel_memos.memo import load_or_parse_angellist, parse_decision

    decision_path = folder / "decision.md"
    if not decision_path.is_file():
        raise FileNotFoundError(f"decision.md not found in {folder}. Run /angel-decide first.")

    cache_hits = cache_hit_snapshot(folder)
    with record_llm_calls() as llm_entries:
        decision = parse_decision(decision_path)
        materials = load_materials(folder)
        angellist = load_or_parse_angellist(folder, materials)
        deck_content = load_or_parse_deck(folder, materials)

        prompt, observed_inputs = _build_review_prompt(decision, angellist, deck_content, materials)
        review_md = call_llm(
            prompt,
            purpose=Purpose.DECISION_REVIEW,
            system_prompt=_REVIEW_SYSTEM_PROMPT,
            timeout_seconds=600,
        )

    out_path = folder / "decision_review.md"
    out_path.write_text(review_md, encoding="utf-8")
    gate = gate_decision_review(
        review_md,
        expected_inputs=observed_inputs,
        observed_inputs=observed_inputs,
    )
    append_phase_run(
        folder,
        build_phase_run_record(
            phase="review",
            folder=folder,
            cache_hits=cache_hits,
            llm_entries=llm_entries,
            outputs=[out_path],
            metadata={
                "inputs_included": ",".join(observed_inputs),
                "gate_passed": gate.passed,
                "gate_failures": len(gate.failures),
            },
        ),
    )
    return out_path


_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _load_diligence_context(folder: Path) -> tuple[str, str | None]:
    """Prefer structured `diligence_topics.json`; fall back to CSS-stripped HTML."""
    json_path = folder / DILIGENCE_JSON_FILENAME
    if json_path.is_file():
        try:
            topics = DiligenceTopics.model_validate_json(json_path.read_text(encoding="utf-8"))
            return topics.model_dump_json(indent=2)[:12000], DILIGENCE_JSON_FILENAME
        except Exception:
            pass
    html_path = folder / DILIGENCE_HTML_FILENAME
    if html_path.is_file():
        raw = html_path.read_text(encoding="utf-8", errors="replace")
        no_css = _STYLE_RE.sub("", raw)
        plain = re.sub(r"\s+", " ", _TAG_RE.sub(" ", no_css)).strip()
        return plain[:12000], DILIGENCE_HTML_FILENAME
    return "", None


def _build_review_prompt(
    decision: Decision,
    angellist: AngelListMetadata,
    deck_content: DeckContent | None,
    materials: Materials,
) -> tuple[str, list[str]]:
    """Compose a text-heavy prompt including decision, cached deck, diligence
    JSON (or CSS-stripped HTML), scorecard, and deep research memo when present."""
    observed: list[str] = ["decision.md"]
    diligence_text, diligence_source = _load_diligence_context(materials.folder)
    if diligence_source is not None:
        observed.append(diligence_source)

    score_summary = ""
    score_path = materials.folder / SCORE_JSON_FILENAME
    if score_path.is_file():
        try:
            report = ScoreReport.model_validate_json(score_path.read_text(encoding="utf-8"))
            observed.append(SCORE_JSON_FILENAME)
            effective = (report.effective_band or report.band).value
            factor_lines = "\n".join(
                f"    - {f.name.value}: {f.score:.0f}/100 ({f.confidence.value})"
                for f in report.factors
                if f.score is not None
            )
            score_summary = (
                f"SCORECARD ({report.rubric_version.value}, {report.tier} tier):\n"
                f"  Total: {report.total:.1f}/100 (raw={report.band.value}, effective={effective})\n"
                f"  Archetype: {report.archetype.value}\n"
                f"{factor_lines}\n"
            )
            if report.red_flags:
                score_summary += "  Red flags:\n" + "".join(
                    f"    - {flag}\n" for flag in report.red_flags[:10]
                )
        except Exception:
            pass

    research_memo_text = ""
    research_path = materials.folder / RESEARCH_MEMO_FILENAME
    if research_path.is_file():
        observed.append(RESEARCH_MEMO_FILENAME)
        research_memo_text = research_path.read_text(encoding="utf-8")[:16000]

    notes_text = "\n\n".join(f"--- {n.path.name} ---\n{read_text(n)}" for n in materials.notes)

    al_summary = (
        f"AngelList metadata (pre-parsed):\n"
        f"  Company: {angellist.company}\n"
        f"  Round: {angellist.round_label}\n"
        f"  Markets: {', '.join(angellist.markets)}\n"
        f"  Pre-money: ${angellist.pre_money_usd:,.0f}\n"
        f"  Round size: ${angellist.estimated_round_size_usd:,.0f}\n"
        f"  Post-money: ${angellist.post_money_usd:,.0f}\n"
        f"  Founders: {', '.join(angellist.founders) if angellist.founders else 'unknown'}\n"
        f"  Co-investors: "
        f"{', '.join(angellist.co_investors) if angellist.co_investors else 'none disclosed'}\n"
    )

    deck_summary = ""
    if deck_content is not None:
        observed.append(".deck_content_cache.json")
        deck_summary = (
            "Pitch-deck content (pre-parsed):\n"
            f"  Product: {deck_content.product_description}\n"
            f"  ICP: {deck_content.icp}\n"
            f"  Wedge: {deck_content.primary_use_case}\n"
            f"  Pricing: {deck_content.pricing_model or '(undisclosed)'}\n"
            f"  Traction: {deck_content.traction or '(undisclosed)'}\n"
            f"  Competitors mentioned: "
            f"{', '.join(deck_content.competitors_mentioned) if deck_content.competitors_mentioned else '(none)'}\n"
            f"  GTM: {deck_content.gtm_motion or '(undisclosed)'}\n"
            f"  Differentiation: {deck_content.differentiation or '(undisclosed)'}\n"
        )

    decision_summary = (
        f"USER DECISION:\n"
        f"  Verdict: {decision.verdict.value}\n"
        f"  Conviction: {decision.conviction.value}\n"
        f"  Check: ${decision.check_usd:,.0f}\n"
        f"  Post-money: ${decision.post_money_usd:,.0f}\n"
        f"  Valuation method: {decision.valuation_method.value}\n"
        f"  Top reasons:\n"
        + "".join(f"    - {r}\n" for r in decision.top_reasons)
        + "  Top risks (accepted or foregone):\n"
        + "".join(f"    - {r}\n" for r in decision.top_risks)
        + f"\n  Raw reasoning:\n  {decision.raw_reasoning}\n"
    )

    sections: list[str] = [al_summary]
    if deck_summary:
        sections.append(deck_summary)
    if score_summary:
        sections.append(score_summary)
    if diligence_text:
        sections.extend([f"Diligence topics ({diligence_source}):", diligence_text])
    if research_memo_text:
        sections.extend(["Deep research memo (excerpt):", research_memo_text])
    sections.append(decision_summary)
    if notes_text:
        sections.append("Freeform notes:")
        sections.append(notes_text)
    sections.append(
        "\nProduce the adversarial review per the system prompt. Be sharp, "
        "specific, and constructive. The user is paying you to find what "
        "they missed."
    )
    return "\n\n".join(sections), observed
