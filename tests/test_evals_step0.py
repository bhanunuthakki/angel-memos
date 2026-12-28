"""Step 0 eval-stack tests: no-fallback switch, call recorder, diligence JSON +
run-manifest persistence, outside-repo corpus capture, blind-label export, and
owner_bar.json validation. Zero live LLM calls."""

from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import BaseModel, ConfigDict, Field

from angel_memos import diligence, llm
from angel_memos.config import Config
from angel_memos.evals import (
    assert_outside_repo,
    capture_corpus,
    checks_for,
    export_blind_labels,
    load_owner_bar,
)
from angel_memos.models import (
    AngelListMetadata,
    DiligenceSection,
    DiligenceTopics,
    ScenarioAnalysisSection,
    ScenarioOutcome,
    Stage,
)
from angel_memos.run_manifest import RUN_MANIFEST_FILENAME, RunManifest
from angel_memos.scoring import (
    Confidence,
    DealArchetype,
    FactorName,
    FactorScore,
    RubricVersion,
    ScoreBand,
    ScoreReport,
)


class _DummyStructured(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int = Field(ge=0)


def _sample_angellist(company: str = "Acme") -> AngelListMetadata:
    return AngelListMetadata.model_validate(
        {
            "company": company,
            "round_label": "Seed",
            "stage": Stage.SEED.value,
            "instrument": "SAFE",
            "estimated_round_size_usd": 3_000_000.0,
            "share_class": "Post-Money SAFE",
            "pre_money_usd": 17_000_000.0,
            "allocation_usd": 250_000.0,
            "estimated_expenses_pct": 0.05,
            "leads_investment_usd": 25_000.0,
            "gross_carry_pct": 0.20,
            "min_investment_usd": 1_000.0,
            "markets": ["Climate Hardware"],
            "founders": ["Jane Doe"],
            "co_investors": ["Lead Ventures"],
        }
    )


def _sample_score_report(
    company: str = "Acme",
    *,
    deck_present: bool = True,
    rubric_version: RubricVersion = RubricVersion.V2_2,
) -> ScoreReport:
    weights = {
        FactorName.TEAM: 0.20,
        FactorName.MARKET: 0.15,
        FactorName.COMMERCIAL_EVIDENCE: 0.20,
        FactorName.DEFENSIBILITY: 0.15,
        FactorName.EXECUTION_CAPITAL: 0.15,
        FactorName.CO_INVESTORS: 0.15,
    }
    factors = [
        FactorScore(
            name=name,
            score=62.0,
            weight=weight,
            confidence=Confidence.MEDIUM,
            rationale="SECRET_AI_RATIONALE_MARKER",
            method="deterministic" if name is FactorName.CO_INVESTORS else "llm_judge",
        )
        for name, weight in weights.items()
    ]
    return ScoreReport(
        company=company,
        tier="quick",
        factors=factors,
        total=62.0,
        band=ScoreBand.CONSIDER,
        red_flags=["SECRET_RED_FLAG"],
        summary="SECRET_SUMMARY_TEXT",
        generated_on=date(2026, 12, 26),
        deck_present=deck_present,
        rubric_version=rubric_version,
        archetype=DealArchetype.HARDWARE_PRODUCT,
        score_coverage=1.0,
        effective_band=ScoreBand.CONSIDER,
        provisional=not deck_present,
        gates=[],
    )


def _sample_topics(company: str = "Acme") -> DiligenceTopics:
    section = DiligenceSection(
        bull_points=["Clean wedge"],
        bear_points=["Incumbent response"],
        verdict="WATCH — REVISIT WHEN pilot converts.",
        kill_conditions=["Pilot churn >20% in 2027"],
    )
    scenarios = [
        ScenarioOutcome(
            name="Zero",
            probability=0.4,
            return_mom=0.0,
            key_assumption="no scale",
            derivation="$0 EV",
            exit_value_usd=0.0,
        ),
        ScenarioOutcome(
            name="Base",
            probability=0.5,
            return_mom=3.0,
            key_assumption="moderate adoption",
            derivation="$15M rev x 5x = $75M / $20M x 0.8 = 3.0x",
            exit_value_usd=75_000_000.0,
        ),
        ScenarioOutcome(
            name="Regime change",
            probability=0.1,
            return_mom=20.0,
            key_assumption="displaces labor",
            derivation="$100M rev x 5x = $500M / $20M x 0.8 = 20.0x",
            exit_value_usd=500_000_000.0,
        ),
    ]
    return DiligenceTopics(
        company=company,
        top_priorities=["Check Glassdoor reviews of prior employer"],
        business_overview=section,
        strategy=section,
        value_chain=section,
        competitive_landscape=section,
        opportunities_and_risks=section,
        team=section,
        financials=section,
        scenario_analysis=ScenarioAnalysisSection(
            bull_points=["Asymmetric upside"],
            bear_points=["Dilution risk"],
            verdict="WATCH — REVISIT WHEN unit cost drops.",
            kill_conditions=["Unit cost >$100"],
            scenarios=scenarios,
        ),
        verdict_and_open_questions=section,
    )


# ---------------------------------------------------------------------------
# llm.py: eval-only no-fallback switch + call recorder.
# ---------------------------------------------------------------------------


def test_disable_fallback_turns_primary_failure_into_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def fail_gemini(*_args: object, **_kwargs: object) -> llm.TransportResult:
        calls.append("gemini")
        raise RuntimeError("gemini 503")

    def succeed_claude(*_args: object, **_kwargs: object) -> llm.TransportResult:
        calls.append("claude")
        return llm.TransportResult(text='{"value": 1}', input_tokens=5, output_tokens=2)

    monkeypatch.delenv(llm.ALLOW_METERED_GEMINI_ENV_VAR, raising=False)
    monkeypatch.setattr(llm, "_call_agy_transport", fail_gemini)
    monkeypatch.setattr(llm, "_call_claude_transport", succeed_claude)
    monkeypatch.setattr(llm, "_call_claude_structured_transport", succeed_claude)
    monkeypatch.setattr(llm, "_fleet_provider_order", lambda: ("gemini", "claude"))
    monkeypatch.setenv("ANGEL_MEMOS_LLM_LEDGER", str(tmp_path / "llm_calls.jsonl"))

    with llm.disable_fallback(), pytest.raises(llm.LlmCallError):
        llm.call_llm("hello", purpose=llm.Purpose.DILIGENCE_TOPICS)
    assert calls == ["gemini"]

    calls.clear()
    monkeypatch.setenv(llm.DISABLE_FALLBACK_ENV_VAR, "1")
    with pytest.raises(llm.LlmCallError):
        llm.extract_structured("hello", _DummyStructured, purpose=llm.Purpose.SCORE_MARKET)
    assert calls == ["gemini"]


def test_record_llm_calls_captures_resolved_models_and_hashes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def ok_gemini(*_args: object, **_kwargs: object) -> llm.TransportResult:
        return llm.TransportResult(text="answer", input_tokens=20, output_tokens=10)

    monkeypatch.delenv(llm.ALLOW_METERED_GEMINI_ENV_VAR, raising=False)
    monkeypatch.setattr(llm, "_call_agy_transport", ok_gemini)
    monkeypatch.setattr(llm, "_fleet_provider_order", lambda: ("gemini",))
    monkeypatch.setenv("ANGEL_MEMOS_LLM_LEDGER", str(tmp_path / "llm_calls.jsonl"))

    with llm.record_llm_calls() as entries:
        llm.call_llm("test prompt", purpose=llm.Purpose.DILIGENCE_TOPICS)

    assert len(entries) == 1
    assert entries[0].model == llm.GEMINI_DRIVER_MODEL
    assert entries[0].provider == "google"
    assert entries[0].success is True
    assert entries[0].fallback_used is None


# ---------------------------------------------------------------------------
# diligence.py: persists diligence_topics.json + .run_manifest.json.
# ---------------------------------------------------------------------------


def test_run_diligence_phase_persists_json_and_manifest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    al_pdf = tmp_path / "angellist - Acme.pdf"
    al_pdf.write_bytes(b"%PDF-1.4 dummy")
    (tmp_path / ".angellist_cache.json").write_text(
        _sample_angellist("Acme").model_dump_json(indent=2), encoding="utf-8"
    )
    topics = _sample_topics("Acme")

    def fake_run_diligence(_folder: Path) -> DiligenceTopics:
        return topics

    monkeypatch.setattr(diligence, "run_diligence", fake_run_diligence)

    html_path = diligence.run_diligence_phase(tmp_path)

    json_path = tmp_path / diligence.DILIGENCE_JSON_FILENAME
    manifest_path = tmp_path / RUN_MANIFEST_FILENAME
    assert html_path.is_file()
    assert json_path.is_file()
    assert manifest_path.is_file()
    reloaded = DiligenceTopics.model_validate_json(json_path.read_text(encoding="utf-8"))
    assert reloaded.company == "Acme"
    manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    assert len(manifest.runs) == 1
    assert manifest.runs[0].phase == "diligence"
    assert manifest.runs[0].cache_hits[".angellist_cache.json"] is True
    assert diligence.DILIGENCE_JSON_FILENAME in manifest.runs[0].output_hashes
    assert diligence.DILIGENCE_HTML_FILENAME in manifest.runs[0].output_hashes


# ---------------------------------------------------------------------------
# evals: outside-repo guard, corpus capture, blind labels, owner_bar.json.
# ---------------------------------------------------------------------------


def test_assert_outside_repo_rejects_paths_inside_repo() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    with pytest.raises(ValueError, match="Refusing to write private eval artifacts"):
        assert_outside_repo(repo_root / ".tmp" / "evals")


def test_capture_corpus_and_blind_labels_strip_ai_outputs(tmp_path: Path) -> None:
    cfg = Config(
        evaluation_root=tmp_path / "drive" / "Evaluation",
        portfolio_root=tmp_path / "drive" / "Portfolio",
        passed_root=tmp_path / "drive" / "Passed",
    )
    # Deal 1: Evaluation, with deck + deep dive.
    deal_a = cfg.evaluation_root / "Acme"
    deal_a.mkdir(parents=True)
    (deal_a / "angellist - Acme.pdf").write_bytes(b"%PDF al")
    (deal_a / "Acme Deck.pdf").write_bytes(b"%PDF deck")
    (deal_a / ".angellist_cache.json").write_text(
        _sample_angellist("Acme").model_dump_json(indent=2), encoding="utf-8"
    )
    (deal_a / "score_report.json").write_text(
        _sample_score_report("Acme", deck_present=True).model_dump_json(indent=2),
        encoding="utf-8",
    )
    (deal_a / "diligence_topics.html").write_text('<p class="verdict go">GO.</p>', encoding="utf-8")
    (deal_a / "research_memo.md").write_text("# Deep dive", encoding="utf-8")

    # Deal 2: Passed, deckless, same company name to verify unique case_id.
    deal_b = cfg.passed_root / "Acme"
    deal_b.mkdir(parents=True)
    (deal_b / "angellist - Acme.pdf").write_bytes(b"%PDF al old")
    (deal_b / ".angellist_cache.json").write_text(
        _sample_angellist("Acme").model_dump_json(indent=2), encoding="utf-8"
    )
    (deal_b / "score_report.json").write_text(
        _sample_score_report("Acme", deck_present=False).model_dump_json(indent=2),
        encoding="utf-8",
    )
    (deal_b / "diligence_topics.html").write_text(
        '<p class="verdict pass">PASS.</p>', encoding="utf-8"
    )

    out_corpus = tmp_path / "eval_out" / "corpus"
    manifest = capture_corpus(cfg, out_corpus)
    assert manifest.total_cases == 2
    assert manifest.slice_counts["quick_with_deck"] == 1
    assert manifest.slice_counts["quick_deckless"] == 1
    assert manifest.slice_counts["deep_dive"] == 1
    assert sorted(manifest.case_ids) == ["evaluation:Acme", "passed:Acme"]
    assert (out_corpus / "manifest.json").is_file()

    # Export blind labels and assert zero AI rationale / score / band leakage.
    out_labels = tmp_path / "eval_out" / "labels"
    written = export_blind_labels(cfg, out_labels)
    csv_text = written["csv"].read_text(encoding="utf-8")
    md_text = written["md"].read_text(encoding="utf-8")
    for text in (csv_text, md_text):
        assert "SECRET_AI_RATIONALE_MARKER" not in text
        assert "SECRET_RED_FLAG" not in text
        assert "SECRET_SUMMARY_TEXT" not in text
        assert "consider" not in text.lower()
        assert "62.0" not in text
    with written["csv"].open(encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 2
    assert {r["case_id"] for r in rows} == {"evaluation:Acme", "passed:Acme"}
    assert {r["deck_present"] for r in rows} == {"yes", "no"}


def test_owner_bar_validates_and_has_owner_provenance() -> None:
    bar = load_owner_bar()
    assert bar.version == 2
    assert bar.policy.judge_model == "claude-opus-5-6"
    assert len(checks_for("quick_with_deck", bar)) >= 8
    assert len(checks_for("quick_deckless", bar)) >= 8
    assert len(checks_for("deep_dive", bar)) >= 8
    ids = [c.id for c in bar.checks]
    assert len(ids) == len(set(ids))
    assert "net_irr_hurdle_20_25" in ids
    assert "valuation_vs_quality_check" in ids
    assert "category_base_rate_theres_a_reason" not in ids
    assert all(c.status == "confirmed" for c in bar.checks)
    # Verify JSON is valid UTF-8 and contains no personal paths.
    raw = json.dumps(bar.model_dump(mode="json"))
    assert Path.home().as_posix() not in raw
    assert ("/Us" + "ers/") not in raw


def test_summarize_owner_calibration_harvests_decision_md_and_active_roots(tmp_path: Path) -> None:
    from angel_memos.evals import summarize_owner_calibration

    cfg = Config(
        evaluation_root=tmp_path / "drive" / "Evaluation",
        portfolio_root=tmp_path / "drive" / "Portfolio",
        passed_root=tmp_path / "drive" / "Passed",
    )
    # Active evaluation deal -> LOOK; score 62.0 -> triage LOOK (caught).
    eval_deal = cfg.evaluation_root / "ActiveCo"
    eval_deal.mkdir(parents=True)
    (eval_deal / "score_report.json").write_text(
        _sample_score_report("ActiveCo", deck_present=True).model_dump_json(indent=2),
        encoding="utf-8",
    )
    # Passed deal with decision.md (verdict: pass) -> PASS; low flat score -> triage PASS.
    low_report = _sample_score_report("FlatCo", deck_present=True)
    low_factors = [f.model_copy(update={"score": 30.0}) for f in low_report.factors]
    low_report = low_report.model_copy(
        update={
            "factors": low_factors,
            "total": 30.0,
            "band": ScoreBand.PASS,
            "effective_band": ScoreBand.PASS,
        }
    )
    pass_deal = cfg.passed_root / "FlatCo"
    pass_deal.mkdir(parents=True)
    (pass_deal / "score_report.json").write_text(
        low_report.model_dump_json(indent=2), encoding="utf-8"
    )
    (pass_deal / "decision.md").write_text(
        "---\n"
        "company: FlatCo\n"
        "verdict: pass\n"
        "conviction: high\n"
        "check_usd: 0\n"
        "post_money_usd: 20000000\n"
        "valuation_method: custom\n"
        "top_reasons: ['weak moat', 'small tam', 'high burn']\n"
        "top_risks: ['churn', 'competition', 'pricing']\n"
        "raw_reasoning: Flat mediocre deal.\n"
        "---\n",
        encoding="utf-8",
    )
    # Passed deal without decision.md -> unlabeled_scored.
    unlabeled_deal = cfg.passed_root / "UnlabeledCo"
    unlabeled_deal.mkdir(parents=True)
    (unlabeled_deal / "score_report.json").write_text(
        low_report.model_dump_json(indent=2), encoding="utf-8"
    )

    cal = summarize_owner_calibration(cfg)
    assert cal.look_total == 1
    assert cal.look_caught == 1
    assert cal.look_missed_fn == 0
    assert cal.look_recall == 1.0
    assert cal.pass_total == 1
    assert cal.pass_filtered == 1
    assert cal.pass_filter_rate == 1.0
    assert cal.unlabeled_scored == 1
