"""angel-memos CLI entrypoint.

Subcommands:
  - `angel-memos diligence <company>` -- Phase A; writes diligence_topics.html
  - `angel-memos score <company>`     -- Rubric scorecard; writes score_report.{json,md}
  - `angel-memos review <company>`    -- Adversarial review of decision.md
  - `angel-memos memo <company>`      -- Phase B; writes memos + exit math; publishes docs
  - `angel-memos publish <company>`   -- Republish a decision to docs without regenerating memos
  - `angel-memos ingest`              -- Move extension drops from Downloads into Evaluation/
  - `angel-memos watch`               -- Daemon: ingest drops + auto-run quick research
  - `angel-memos investors ...`       -- Cross-deal investor DB (backfill / export)

Company-folder resolution:
  1. If `--folder <path>` is passed, use it directly.
  2. Else look for `<Portfolio>/<Company>/` (committed deals are checked first).
  3. Else look for `<Evaluation>/<Company>/`.
  4. Else auto-migrate flat files matching `<Company> *` in `<Evaluation>/` into
     a new `<Evaluation>/<Company>/` subfolder, then proceed.
"""

import re
import shutil
import time
from pathlib import Path

import click

from angel_memos import investors as investors_db
from angel_memos.config import Config, load_config
from angel_memos.diligence import run_diligence_phase
from angel_memos.evals import (
    capture_corpus,
    default_eval_root,
    export_blind_labels,
    gate_folder,
    grade_deal_folder,
    load_captured_cases,
    load_owner_bar,
    plan_stability_study,
    run_stability_study,
    summarize_eval_status,
    summarize_owner_calibration,
)
from angel_memos.ingest import IngestResult, default_inbox, run_ingest
from angel_memos.memo import (
    approve_public_entry,
    parse_decision,
    publish_decision_to_docs,
    run_memo_phase,
)
from angel_memos.review import run_decision_review
from angel_memos.scoring import (
    DealArchetype,
    RubricVersion,
    ScoreReport,
    calibration_summary,
    run_score_phase,
)


@click.group()
def main() -> None:
    """Generate adversarial bull/bear investment memos for angel-stage deals."""


@main.command()
@click.argument("company")
@click.option(
    "--folder",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the company folder location (skips name-based resolution).",
)
def diligence(company: str, folder: Path | None) -> None:
    """Phase A: read materials, write diligence_topics.md."""
    cfg = load_config()
    target = _resolve_company_folder(company, folder, cfg)
    click.echo(f"Running diligence on {target}")
    out = run_diligence_phase(target)
    click.echo(f"Wrote {out}")


@main.command()
@click.argument("company")
@click.option(
    "--folder",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the company folder location (skips name-based resolution).",
)
@click.option(
    "--no-docs",
    is_flag=True,
    default=False,
    help="Skip the Google Docs append step (useful before OAuth is set up).",
)
@click.option(
    "--no-review",
    is_flag=True,
    default=False,
    help="Skip the adversarial decision review step (saves ~$0.10 + 1 min).",
)
@click.option(
    "--skip-long-memo",
    is_flag=True,
    default=False,
    help=(
        "Reuse existing memo_private.md if present (skip the long-form "
        "bull/bear regeneration). Useful when re-running just to refresh "
        "the structured doc entries after a style-guide tweak."
    ),
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help=("Allow stale cached entries; privacy checks and approval are never bypassed."),
)
def memo(
    company: str,
    folder: Path | None,
    no_docs: bool,
    no_review: bool,
    skip_long_memo: bool,
    force: bool,
) -> None:
    """Phase B: review the decision, generate memos and exit math, publish to docs."""
    cfg = load_config()
    target = _resolve_company_folder(company, folder, cfg)
    click.echo(f"Running memo on {target}")
    outputs = run_memo_phase(
        target,
        config=cfg,
        append_to_docs=not no_docs,
        run_review=not no_review,
        skip_long_memo=skip_long_memo,
        force_publish=force,
    )
    for label, path in outputs.items():
        click.echo(f"  {label}: {path}")
    if no_docs:
        click.echo("Skipped Google Docs append (--no-docs).")
    else:
        click.echo("Published to Google Docs.")


@main.command()
@click.argument("company")
@click.option("--folder", type=click.Path(path_type=Path), default=None)
@click.option(
    "--approved-by", required=True, help="Human reviewer who approved this exact public output."
)
def approve_public(company: str, folder: Path | None, approved_by: str) -> None:
    """Approve the exact cached public entry for later external publication."""
    cfg = load_config()
    target = _resolve_company_folder(company, folder, cfg)
    path = approve_public_entry(target, approved_by=approved_by)
    click.echo(f"Wrote approval receipt {path}")


@main.command()
@click.argument("company")
@click.option(
    "--folder",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the company folder location (skips name-based resolution).",
)
@click.option(
    "--rubric-version",
    type=click.Choice([version.value for version in RubricVersion], case_sensitive=False),
    default=RubricVersion.V2_3.value,
    show_default=True,
    help=(
        "Scoring contract. V2.3 is the comp-free EvidencePack default (AL prose + "
        "full deck + recent events); v2.2, v2.1, v2, and v1 remain rollback paths."
    ),
)
@click.option(
    "--archetype",
    type=click.Choice(
        [value.value for value in DealArchetype if value is not DealArchetype.GENERAL],
        case_sensitive=False,
    ),
    default=None,
    help="Archetype-aware evidence profile. Omit to classify through the governed LLM route.",
)
def score(
    company: str,
    folder: Path | None,
    rubric_version: str,
    archetype: str | None,
) -> None:
    """Rubric scorecard: deterministic factor model + LLM-judge subscores.
    Writes score_report.json (consumed by /angel-decide) and score_report.md.
    Tier is 'deep' automatically when research_memo.md exists in the folder."""
    cfg = load_config()
    target = _resolve_company_folder(company, folder, cfg)
    version = RubricVersion(rubric_version)
    if version is RubricVersion.V1 and archetype is not None:
        raise click.ClickException("--archetype requires --rubric-version v2, v2.1, or v2.2")
    selected_archetype = DealArchetype(archetype) if archetype is not None else None
    click.echo(f"Scoring {target}")
    outputs = run_score_phase(
        target,
        rubric_version=version,
        archetype=selected_archetype,
    )
    report = ScoreReport.model_validate_json(outputs["score_json"].read_text(encoding="utf-8"))
    click.echo(f"  Total: {report.total:.0f}/100 ({report.band.value}, {report.tier} tier)")
    if report.rubric_version in {
        RubricVersion.V2,
        RubricVersion.V2_1,
        RubricVersion.V2_2,
        RubricVersion.V2_3,
    }:
        click.echo(
            f"  Effective: {(report.effective_band or report.band).value}; "
            f"coverage {report.score_coverage:.0%}; archetype {report.archetype.value}"
        )
    for label, path in outputs.items():
        click.echo(f"  {label}: {path}")


@main.command(name="score-eval")
def score_eval() -> None:
    """Calibration monitor: gate fire-rates and band distribution across every
    existing score_report.json (Evaluation, Portfolio, Passed). No LLM calls.
    A gate firing on ~every deal discriminates nothing and needs retuning."""
    cfg = load_config()
    reports: list[ScoreReport] = []
    skipped = 0
    for root in (cfg.evaluation_root, cfg.portfolio_root, cfg.passed_root):
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*/score_report.json")):
            try:
                reports.append(ScoreReport.model_validate_json(path.read_text(encoding="utf-8")))
            except Exception:
                skipped += 1
    click.echo(calibration_summary(reports))
    if skipped:
        click.echo(f"  ({skipped} report(s) skipped: legacy/invalid contract)")


@main.group(name="eval")
def eval_group() -> None:
    """Evaluation stack: freeze private deal corpus, export blind-label sheets,
    and inspect the owner's quality bar."""


@eval_group.command(name="capture")
@click.option(
    "--out",
    type=click.Path(path_type=Path),
    default=None,
    help="Output folder outside Git (default: ~/.angel-memos/evals/corpus/<timestamp>).",
)
def eval_capture(out: Path | None) -> None:
    """Freeze a read-only corpus snapshot (hashes + caches + current outputs)."""
    from datetime import UTC, datetime

    cfg = load_config()
    target = out or (default_eval_root() / "corpus" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"))
    try:
        manifest = capture_corpus(cfg, target)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(f"Captured {manifest.total_cases} case(s) to {target}")
    click.echo(f"  corpus_sha256: {manifest.corpus_sha256}")
    for slice_name, count in sorted(manifest.slice_counts.items()):
        click.echo(f"  {slice_name}: {count}")


@eval_group.command(name="blind-labels")
@click.option(
    "--out",
    type=click.Path(path_type=Path),
    default=None,
    help="Output folder outside Git (default: ~/.angel-memos/evals).",
)
@click.option(
    "--rubric-version",
    default="v2.2",
    show_default=True,
    help="Cohort rubric version to include in the blind-labeling sheet.",
)
def eval_blind_labels(out: Path | None, rubric_version: str) -> None:
    """Export a blind-labeling worksheet (AL facts only; zero AI scores/verdicts)."""
    cfg = load_config()
    target = out or default_eval_root()
    try:
        outputs = export_blind_labels(cfg, target, rubric_version=rubric_version)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    for label, path in outputs.items():
        click.echo(f"  {label}: {path}")


@eval_group.command(name="owner-bar")
def eval_owner_bar() -> None:
    """Validate and summarize `owner_bar.json` checks and triage policy."""
    bar = load_owner_bar()
    click.echo(
        f"owner_bar v{bar.version} — {len(bar.checks)} check(s), "
        f"judge={bar.policy.judge_model} ({bar.policy.judge_transport})"
    )
    click.echo(f"  FN/FP target: {bar.policy.power_law_fn_fp_ratio}")
    for check in bar.checks:
        purposes = ", ".join(check.purposes)
        click.echo(f"  [{check.status}] {check.id} ({purposes})")


@eval_group.command(name="gate")
@click.argument("company", required=False)
@click.option("--folder", type=click.Path(path_type=Path), default=None)
@click.option(
    "--all",
    "run_all",
    is_flag=True,
    default=False,
    help="Audit Layer 0 deterministic gates across all local deal folders (0 LLM calls).",
)
def eval_gate(company: str | None, folder: Path | None, run_all: bool) -> None:
    """Run Layer 0 deterministic verification gates (0 LLM calls)."""
    cfg = load_config()
    targets: list[Path] = []
    if run_all:
        for root in (cfg.evaluation_root, cfg.portfolio_root, cfg.passed_root):
            if root.is_dir():
                targets.extend(sorted(p for p in root.iterdir() if p.is_dir()))
    elif company is not None or folder is not None:
        targets.append(_resolve_company_folder(company or "", folder, cfg))
    else:
        raise click.ClickException("Pass a <company>, --folder, or --all.")

    total_checks = 0
    total_failed = 0
    for target in targets:
        results = gate_folder(target)
        for res in results:
            total_checks += 1
            if not res.passed:
                total_failed += 1
                click.echo(f"FAIL {target.name} [{res.artifact_kind}] ({len(res.failures)}):")
                for fail in res.failures:
                    click.echo(f"  - [{fail.code}] ({fail.location}): {fail.message}")
            elif not run_all:
                click.echo(f"PASS {target.name} [{res.artifact_kind}]")
    click.echo(
        f"Layer 0 gate summary: {total_checks - total_failed}/{total_checks} passed "
        f"({total_failed} failed across {len(targets)} folder(s))."
    )


@eval_group.command(name="stability")
@click.option(
    "--corpus",
    type=click.Path(path_type=Path, exists=True, file_okay=False),
    required=True,
    help="Path to a frozen corpus snapshot created by `angel-memos eval capture`.",
)
@click.option(
    "--mode",
    type=click.Choice(["synthesis", "extraction", "retrieval"]),
    default="synthesis",
    show_default=True,
)
@click.option(
    "--phase",
    type=click.Choice(["diligence", "score", "both"]),
    default="diligence",
    show_default=True,
)
@click.option(
    "--rubric-version",
    type=click.Choice([v.value for v in RubricVersion], case_sensitive=False),
    default=RubricVersion.V2_3.value,
    show_default=True,
)
@click.option("--repeats", type=int, default=3, show_default=True)
@click.option("--max-deals", type=int, default=None)
@click.option("--workers", type=int, default=1, show_default=True)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print the stratified plan, call count, and cost estimate without calling LLMs.",
)
def eval_stability(
    corpus: Path,
    mode: str,
    phase: str,
    rubric_version: str,
    repeats: int,
    max_deals: int | None,
    workers: int,
    dry_run: bool,
) -> None:
    """Layer 1 repeatability eval on isolated temp copies (fallback disabled)."""
    from typing import Literal, cast

    _, cases = load_captured_cases(corpus)
    mode_lit = cast("Literal['synthesis', 'extraction', 'retrieval']", mode)
    phase_lit = cast("Literal['diligence', 'score', 'both']", phase)
    rv = RubricVersion(rubric_version)
    plan = plan_stability_study(
        cases,
        mode=mode_lit,
        phase=phase_lit,
        rubric_version=rv,
        repeats=repeats,
        max_deals=max_deals,
    )
    click.echo(
        f"Stability plan ({plan.mode}/{plan.phase}, {plan.rubric_version}, "
        f"transport={plan.transport}): {len(plan.selected_case_ids)} deal(s) x "
        f"{plan.repeats} repeats = ~{plan.estimated_llm_calls} LLM calls "
        f"(metered=${plan.estimated_cost_usd:.2f}, list-equiv=${plan.list_price_equivalent_usd:.2f})"
    )
    if dry_run:
        return
    report = run_stability_study(
        cases,
        mode=mode_lit,
        phase=phase_lit,
        rubric_version=rv,
        repeats=repeats,
        max_deals=max_deals,
        workers=workers,
    )
    m = report.metrics
    click.echo(
        f"Stability result: all_passed={m.all_passed} "
        f"(completed={m.deals_completed}/{m.deals_attempted}, errors={m.transport_errors}, "
        f"calls={m.total_llm_calls}, cost=${m.total_cost_usd:.2f})"
    )
    click.echo(
        f"  pairwise={m.pairwise_agreement} alpha={m.ordinal_alpha} flips={m.extreme_flips} "
        f"sd={m.within_deal_sd} icc={m.icc} reason_overlap={m.reason_overlap} "
        f"gate_pass={m.gate_pass_rate} first_draft_gate={m.first_draft_gate_pass_rate}"
    )


@eval_group.command(name="grade")
@click.argument("company")
@click.option("--folder", type=click.Path(path_type=Path), default=None)
@click.option(
    "--purpose",
    type=click.Choice(["quick_with_deck", "quick_deckless", "deep_dive"]),
    required=True,
)
@click.option(
    "--include-drafts",
    is_flag=True,
    default=False,
    help="Include [draft] owner_bar.json checks before final owner confirmation.",
)
def eval_grade(
    company: str,
    folder: Path | None,
    purpose: str,
    include_drafts: bool,
) -> None:
    """Layer 2 gate-first owner-bar grading via isolated Opus 5.6 CLI judge."""
    from typing import Literal, cast

    cfg = load_config()
    target = _resolve_company_folder(company, folder, cfg)
    purpose_lit = cast("Literal['quick_with_deck', 'quick_deckless', 'deep_dive']", purpose)
    result = grade_deal_folder(target, purpose_lit, include_drafts=include_drafts)
    click.echo(
        f"{result.company} [{result.purpose}]: status={result.status} "
        f"score={result.score} passed={result.passed} (threshold={result.threshold})"
    )
    if result.gate_failures:
        for f in result.gate_failures:
            click.echo(f"  gate: {f}")
    if result.missed_checks:
        click.echo("  missed_checks: " + ", ".join(result.missed_checks))
    if result.rationale:
        click.echo(f"  rationale: {result.rationale}")


@eval_group.command(name="status")
def eval_status() -> None:
    """Summarize recorded eval runs and live owner-decision calibration."""
    click.echo(summarize_eval_status())
    cal = summarize_owner_calibration(load_config())
    if cal.look_total or cal.pass_total:
        recall_str = f"{cal.look_recall * 100:.1f}%" if cal.look_recall is not None else "n/a"
        filt_str = (
            f"{cal.pass_filter_rate * 100:.1f}%" if cal.pass_filter_rate is not None else "n/a"
        )
        click.echo(
            f"Owner calibration (from decision.md + active folders): "
            f"LOOK recall={cal.look_caught}/{cal.look_total} ({recall_str}, FN={cal.look_missed_fn}); "
            f"PASS auto-filtered={cal.pass_filtered}/{cal.pass_total} ({filt_str}, "
            f"unresolved={cal.pass_unresolved}, flagged_look={cal.pass_flagged_look}); "
            f"unlabeled_scored={cal.unlabeled_scored}"
        )


@main.command()
@click.option(
    "--inbox",
    type=click.Path(path_type=Path),
    default=None,
    help="Extension drop folder (default: ~/Downloads/angel-memos).",
)
def ingest(inbox: Path | None) -> None:
    """Move ready extension drops into Evaluation/<Company>/ (one-shot)."""
    cfg = load_config()
    results = run_ingest(inbox or default_inbox(), cfg)
    if not results:
        click.echo("Nothing to ingest.")
        return
    for result in results:
        _echo_ingest(result)


@main.command()
@click.option(
    "--inbox",
    type=click.Path(path_type=Path),
    default=None,
    help="Extension drop folder (default: ~/Downloads/angel-memos).",
)
@click.option(
    "--interval",
    type=int,
    default=20,
    show_default=True,
    help="Seconds between inbox scans.",
)
def watch(inbox: Path | None, interval: int) -> None:
    """Daemon: ingest extension drops and auto-run quick research.

    For drops whose job.json requested tier=quick, runs diligence + score
    in-process through the shared subscription route. Deep research is deliberate:
    launch /angel-research from an interactive agent session. Ctrl+C to stop."""
    cfg = load_config()
    target_inbox = inbox or default_inbox()

    def _on_ingest_error(drop: Path, exc: Exception) -> None:
        click.echo(f"  QUARANTINED bad drop {drop.name}: {exc}", err=True)

    click.echo(f"Watching {target_inbox} (every {interval}s). Ctrl+C to stop.")
    while True:
        try:
            for result in run_ingest(target_inbox, cfg, on_error=_on_ingest_error):
                _echo_ingest(result)
                if result.job.tier == "quick":
                    # Isolate quick-tier failures per drop: a transient agent
                    # error on one company must not abort ingestion of the rest
                    # or wedge the daemon.
                    try:
                        _run_quick_tier(result)
                    except Exception as exc:
                        click.echo(
                            f"  ERROR: quick tier failed for {result.job.company}: {exc}. "
                            f"Re-run manually: angel-memos diligence '{result.job.company}' "
                            f"&& angel-memos score '{result.job.company}'",
                            err=True,
                        )
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            click.echo(f"  ERROR: {exc}", err=True)
        time.sleep(interval)


def _echo_ingest(result: IngestResult) -> None:
    click.echo(f"Ingested {result.job.company} -> {result.folder} ({len(result.moved)} files)")
    if result.deduped:
        click.echo(
            f"  Discarded {len(result.deduped)} byte-identical re-capture(s): "
            f"{', '.join(result.deduped)}"
        )
    if result.missing_angellist:
        click.echo(
            "  WARNING: no angellist*.pdf in this drop — diligence needs the AL memo.",
            err=True,
        )
    if result.missing_deck:
        click.echo(
            "  WARNING: no deck/pitch PDF in this drop — the scorecard will run "
            "deck-less and be lower-confidence. Re-capture the deck if possible.",
            err=True,
        )


def _run_quick_tier(result: IngestResult) -> None:
    """Quick tier = diligence + scorecard, in-process. Skipped when the AL
    memo is missing since both phases require it."""
    if result.missing_angellist:
        click.echo("  Skipping quick research (no AL memo).", err=True)
        return
    click.echo(f"  Quick research: diligence on {result.job.company} ...")
    out = run_diligence_phase(result.folder)
    click.echo(f"  Wrote {out}")
    click.echo(f"  Quick research: scorecard on {result.job.company} ...")
    outputs = run_score_phase(result.folder)
    click.echo(f"  Wrote {outputs['score_md']}")


@main.group(name="investors")
def investors_group() -> None:
    """Cross-deal investor database (grades co-investors and syndicate leads)."""


@investors_group.command()
def backfill() -> None:
    """Seed the DB from co-investors named in existing deal folders' caches."""
    cfg = load_config()
    conn = investors_db.connect()
    records = investors_db.backfill(conn, cfg)
    click.echo(f"Backfilled {len(records)} investor(s) into {investors_db.db_path()}")
    out = investors_db.export_markdown(conn, cfg)
    click.echo(f"Exported {out}")


@investors_group.command()
def export() -> None:
    """Write the human-readable investors.md next to the Drive roots."""
    cfg = load_config()
    conn = investors_db.connect()
    out = investors_db.export_markdown(conn, cfg)
    click.echo(f"Exported {out}")


@main.command()
@click.argument("company")
@click.option(
    "--folder",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the company folder location.",
)
def review(company: str, folder: Path | None) -> None:
    """Adversarially pressure-test the decision in `<company>/decision.md` and
    write `decision_review.md`. Run after `/angel-decide`, before `memo`."""
    cfg = load_config()
    target = _resolve_company_folder(company, folder, cfg)
    click.echo(f"Running adversarial review on {target}")
    out = run_decision_review(target)
    click.echo(f"Wrote {out}")


@main.command()
@click.option(
    "--port", type=int, default=8765, show_default=True, help="Localhost port to serve on."
)
@click.option("--no-browser", is_flag=True, default=False, help="Do not auto-open the browser.")
def dashboard(port: int, no_browser: bool) -> None:
    """Launch the local deal-orchestration dashboard in the browser.

    Per-deal pipeline view (save info → quick brief → diligence & decision →
    publish): click into every artifact, run each step, and open the Q&A in a
    fleet-selected interactive agent session. Ctrl+C to stop."""
    from angel_memos.dashboard import serve

    serve(load_config(), port=port, open_browser=not no_browser)


@main.command()
@click.argument("company")
@click.option(
    "--folder",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the company folder location.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Allow stale cached entries; privacy checks and approval are never bypassed.",
)
def publish(company: str, folder: Path | None, force: bool) -> None:
    """Re-publish a company's cached structured entries to the Google Docs
    without regenerating them via Claude. Reads `private_entry.json` and
    (for buys) `public_entry.json` from the company folder.

    If the cache files are missing, run `angel-memos memo <Company>` first
    to generate them.
    """
    cfg = load_config()
    target = _resolve_company_folder(company, folder, cfg)
    decision = parse_decision(target / "decision.md")
    publish_decision_to_docs(target, cfg, force=force)
    click.echo(f"Published {decision.company} ({decision.verdict.value}) to Google Docs.")


def _resolve_company_folder(company: str, override: Path | None, cfg: Config) -> Path:
    """Find or auto-create the company subfolder. Returns the resolved path
    or raises a `ClickException` with actionable instructions if nothing
    matches.

    Auto-migration: if neither `Evaluation/<Company>/` nor `Portfolio/<Company>/`
    exists but flat files matching `<Company> *.{pdf,md,txt}` are present in
    Evaluation/, create `Evaluation/<Company>/` and move them in.
    """
    if override is not None:
        resolved = override.resolve()
        if not resolved.is_dir():
            raise click.ClickException(f"Folder does not exist: {resolved}")
        return resolved

    portfolio_folder = cfg.portfolio_root / company
    evaluation_folder = cfg.evaluation_root / company
    if portfolio_folder.is_dir():
        if evaluation_folder.is_dir():
            # A follow-on capture landed in Evaluation while the committed deal
            # lives in Portfolio. Resolving to Portfolio here (with its stale
            # cache) while ingest fed the new materials into Evaluation would
            # silently score/decide on the OLD round. Make the split visible.
            click.echo(
                f"  WARNING: '{company}' exists in BOTH Portfolio and Evaluation. "
                f"Using Portfolio/{company}; the Evaluation copy (a follow-on "
                f"capture?) is ignored. Pass --folder to target it explicitly.",
                err=True,
            )
        return portfolio_folder

    if evaluation_folder.is_dir():
        return evaluation_folder

    # Archived passes resolve last: an active Evaluation/Portfolio deal always
    # wins over its archive, but `angel-memos memo Dexterity` after a
    # pass-and-move must not error with "no folder".
    passed_folder = cfg.passed_root / company
    if passed_folder.is_dir():
        click.echo(
            f"  NOTE: '{company}' resolved from the Passed archive ({passed_folder}).",
            err=True,
        )
        return passed_folder

    matches = _flat_matches(cfg.evaluation_root, company)
    if not matches:
        raise click.ClickException(
            f"No folder or flat files for '{company}' under {cfg.evaluation_root}.\n"
            f"Either create {evaluation_folder}/ and drop materials inside, or "
            f"place flat files there with '{company} ' as the filename prefix "
            f"(e.g., 'HiCap Seed AL Memo.pdf')."
        )

    evaluation_folder.mkdir(parents=True, exist_ok=True)
    click.echo(f"Auto-migrating {len(matches)} flat file(s) into {evaluation_folder}/")
    for src in matches:
        dst = evaluation_folder / src.name
        shutil.move(str(src), str(dst))
        click.echo(f"  moved: {src.name}")
    return evaluation_folder


# Tokens that legitimately follow a company name in a materials filename.
# Requiring the token immediately after `<Company> ` to be one of these stops
# resolving "Acme" from sweeping in "Acme Robotics AL.pdf" (whose next token,
# "Robotics", identifies a DIFFERENT company).
_ARTIFACT_TOKENS: frozenset[str] = frozenset(
    {
        "al",
        "angellist",
        "angel",
        "deck",
        "pitch",
        "details",
        "memo",
        "notes",
        "note",
        "links",
        "seed",
        "preseed",
        "series",
        "round",
        "terms",
        "call",
    }
)


def _flat_matches(root: Path, company: str) -> list[Path]:
    """Find flat files in `root` whose names start with `<Company> ` AND whose
    next token is a known materials-artifact word.

    The artifact-token gate is what keeps `<Company>` from matching a longer
    company that shares its prefix: 'Acme Robotics AL.pdf' has next token
    'Robotics' (not an artifact word), so it is NOT swept in when resolving
    'Acme'."""
    if not root.is_dir():
        return []
    matches: list[Path] = []
    prefix = f"{company} ".lower()
    for path in root.iterdir():
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".pdf", ".md", ".txt"}:
            continue
        name = path.name.lower()
        if not name.startswith(prefix):
            continue
        remainder = name[len(prefix) :]
        first_token = re.split(r"[\s._\-]+", remainder, maxsplit=1)[0]
        if first_token in _ARTIFACT_TOKENS:
            matches.append(path)
    return matches


if __name__ == "__main__":
    main()
