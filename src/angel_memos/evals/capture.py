"""Step 0 corpus capture and blind-labeling worksheet generator.

Freezes a read-only snapshot of every local deal folder's inputs, cached
extractions, and existing outputs outside the Git repository so baseline `B0`
can be measured cleanly without mutating any deal folder. Also exports a
blind-labeling sheet (AL terms only — zero AI verdicts or scores) for the
owner to record ground-truth `LOOK` / `PASS` decisions.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from angel_memos.config import Config
from angel_memos.diligence import DILIGENCE_HTML_FILENAME, DILIGENCE_JSON_FILENAME
from angel_memos.materials import ANGELLIST_CACHE_FILENAME, DECK_CACHE_FILENAME
from angel_memos.models import AngelListMetadata, DeckContent
from angel_memos.research import (
    COMPARABLE_DEALS_FILENAME,
    FOUNDER_PROFILES_FILENAME,
    RECENT_EVENTS_FILENAME,
)
from angel_memos.run_manifest import RUN_MANIFEST_FILENAME, file_sha256
from angel_memos.scoring import (
    RESEARCH_MEMO_FILENAME,
    SCORE_JSON_FILENAME,
    SCORE_MD_FILENAME,
    ScoreReport,
)

RootName = Literal["evaluation", "portfolio", "passed"]
SliceName = Literal[
    "quick_with_deck",
    "quick_deckless",
    "deep_dive",
    "decision_review",
    "memo_private",
    "memo_public",
]

_OUTPUT_FILENAMES: frozenset[str] = frozenset(
    {
        DILIGENCE_HTML_FILENAME,
        DILIGENCE_JSON_FILENAME,
        SCORE_JSON_FILENAME,
        SCORE_MD_FILENAME,
        RESEARCH_MEMO_FILENAME,
        "decision_review.md",
        "memo_private.md",
        "memo_public.md",
        "private_entry.json",
        "public_entry.json",
        "exit_math.xlsx",
        RUN_MANIFEST_FILENAME,
    }
)

_VERDICT_CSS_RE = re.compile(r'class="verdict (go|pass|watch|neutral)"')
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class ScoreSnapshot(BaseModel):
    """Summary of an existing `score_report.json` captured at freeze time."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rubric_version: str
    tier: str
    deck_present: bool
    archetype: str
    total: float
    band: str
    effective_band: str
    gates: list[str]
    factor_scores: dict[str, float | None]
    factor_spreads: dict[str, float]


class CapturedDealCase(BaseModel):
    """Frozen, read-only record of one local deal folder at snapshot time."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1)
    root: RootName
    company: str = Field(min_length=1)
    source_folder: str = Field(min_length=1)
    captured_at: str = Field(min_length=1)
    deck_present: bool
    slices: list[SliceName]
    input_hashes: dict[str, str]
    output_hashes: dict[str, str]
    diligence_final_verdict: str | None = None
    score_snapshot: ScoreSnapshot | None = None
    angellist: dict[str, object] | None = None
    deck_content: dict[str, object] | None = None
    founder_profiles: dict[str, object] | None = None
    comparable_deals: dict[str, object] | None = None
    recent_events: dict[str, object] | None = None


class CaptureManifest(BaseModel):
    """Top-level manifest written to `<out_dir>/manifest.json`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = 1
    captured_at: str = Field(min_length=1)
    total_cases: int = Field(ge=0)
    slice_counts: dict[str, int]
    corpus_sha256: str = Field(min_length=64, max_length=64)
    case_ids: list[str]


def default_eval_root() -> Path:
    """Default directory for private eval snapshots and blind labels (outside Git)."""
    return Path.home() / ".angel-memos" / "evals"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def assert_outside_repo(path: Path) -> None:
    """Refuse to write private deal snapshots or blind-label sheets inside Git."""
    resolved = path.resolve()
    repo = _repo_root().resolve()
    if resolved == repo or repo in resolved.parents:
        raise ValueError(
            f"Refusing to write private eval artifacts inside the repository ({resolved}). "
            f"Choose a path outside {repo} (default: {default_eval_root()})."
        )
    for parent in (resolved, *resolved.parents):
        if (parent / ".git").exists():
            raise ValueError(
                f"Refusing to write private eval artifacts inside a Git repository ({parent})."
            )


def _has_deck_file(folder: Path) -> bool:
    if (folder / DECK_CACHE_FILENAME).is_file():
        return True
    for path in folder.iterdir():
        if not path.is_file() or path.suffix.lower() != ".pdf":
            continue
        low = path.name.lower()
        if "deck" in low or "pitch" in low:
            return True
    return False


def _load_json_dict(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        loaded: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(loaded, dict):
        return cast("dict[str, object]", loaded)
    return None


def _unwrap_fingerprinted(raw: dict[str, object] | None) -> dict[str, object] | None:
    """Unwrap `materials._write_fingerprinted_cache` payloads (`{fingerprint, data}`)."""
    if raw is None:
        return None
    if "fingerprint" in raw and isinstance(raw.get("data"), dict):
        return cast("dict[str, object]", raw["data"])
    return raw


def parse_cached_angellist(path: Path) -> AngelListMetadata | None:
    raw = _unwrap_fingerprinted(_load_json_dict(path))
    if raw is None:
        return None
    try:
        return AngelListMetadata.model_validate(raw)
    except Exception:
        return None


_parse_cached_angellist = parse_cached_angellist


def _parse_diligence_verdict(html_path: Path) -> str | None:
    if not html_path.is_file():
        return None
    try:
        text = html_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    matches = _VERDICT_CSS_RE.findall(text)
    return matches[-1] if matches else None


def _parse_score_snapshot(score_path: Path) -> ScoreSnapshot | None:
    if not score_path.is_file():
        return None
    try:
        report = ScoreReport.model_validate_json(score_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return ScoreSnapshot(
        rubric_version=report.rubric_version.value,
        tier=report.tier,
        deck_present=report.deck_present,
        archetype=report.archetype.value,
        total=round(report.total, 2),
        band=report.band.value,
        effective_band=(report.effective_band or report.band).value,
        gates=[g.code for g in report.gates],
        factor_scores={f.name.value: f.score for f in report.factors},
        factor_spreads={f.name.value: f.spread for f in report.factors},
    )


def _deal_folders(cfg: Config) -> list[tuple[RootName, Path]]:
    roots: tuple[tuple[RootName, Path], ...] = (
        ("evaluation", cfg.evaluation_root),
        ("portfolio", cfg.portfolio_root),
        ("passed", cfg.passed_root),
    )
    found: list[tuple[RootName, Path]] = []
    for root_name, root_path in roots:
        if not root_path.is_dir():
            continue
        for child in sorted(p for p in root_path.iterdir() if p.is_dir()):
            found.append((root_name, child))
    return found


def _safe_filename(case_id: str) -> str:
    return _SAFE_ID_RE.sub("_", case_id).strip("_") + ".json"


def capture_corpus(cfg: Config, out_dir: Path) -> CaptureManifest:
    """Freeze a read-only corpus snapshot of all local deal folders outside Git."""
    assert_outside_repo(out_dir)
    cases_dir = out_dir / "cases"
    cases_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")

    slice_counts: dict[str, int] = {
        "quick_with_deck": 0,
        "quick_deckless": 0,
        "deep_dive": 0,
        "decision_review": 0,
        "memo_private": 0,
        "memo_public": 0,
    }
    case_ids: list[str] = []
    case_digests: list[str] = []

    for root_name, folder in _deal_folders(cfg):
        case_id = f"{root_name}:{folder.name}"
        input_hashes: dict[str, str] = {}
        output_hashes: dict[str, str] = {}
        for path in sorted(folder.iterdir()):
            if not path.is_file():
                continue
            digest = file_sha256(path)
            if path.name in _OUTPUT_FILENAMES:
                output_hashes[path.name] = digest
            else:
                input_hashes[path.name] = digest

        score_snap = _parse_score_snapshot(folder / SCORE_JSON_FILENAME)
        deck_present = score_snap.deck_present if score_snap is not None else _has_deck_file(folder)
        has_quick = (folder / DILIGENCE_HTML_FILENAME).is_file() or score_snap is not None

        slices: list[SliceName] = []
        if has_quick:
            slices.append("quick_with_deck" if deck_present else "quick_deckless")
        if (folder / RESEARCH_MEMO_FILENAME).is_file():
            slices.append("deep_dive")
        if (folder / "decision_review.md").is_file():
            slices.append("decision_review")
        if (folder / "memo_private.md").is_file():
            slices.append("memo_private")
        if (folder / "memo_public.md").is_file():
            slices.append("memo_public")
        for s in slices:
            slice_counts[s] += 1

        # Validate cached models when present (unwrapping fingerprinted caches).
        al_dict = _unwrap_fingerprinted(_load_json_dict(folder / ANGELLIST_CACHE_FILENAME))
        if al_dict is not None:
            with contextlib.suppress(Exception):
                al_dict = cast(
                    "dict[str, object]",
                    AngelListMetadata.model_validate(al_dict).model_dump(mode="json"),
                )
        deck_dict = _unwrap_fingerprinted(_load_json_dict(folder / DECK_CACHE_FILENAME))
        if deck_dict is not None:
            with contextlib.suppress(Exception):
                deck_dict = cast(
                    "dict[str, object]",
                    DeckContent.model_validate(deck_dict).model_dump(mode="json"),
                )

        case = CapturedDealCase(
            case_id=case_id,
            root=root_name,
            company=folder.name,
            source_folder=str(folder),
            captured_at=stamp,
            deck_present=deck_present,
            slices=slices,
            input_hashes=input_hashes,
            output_hashes=output_hashes,
            diligence_final_verdict=_parse_diligence_verdict(folder / DILIGENCE_HTML_FILENAME),
            score_snapshot=score_snap,
            angellist=al_dict,
            deck_content=deck_dict,
            founder_profiles=_load_json_dict(folder / FOUNDER_PROFILES_FILENAME),
            comparable_deals=_load_json_dict(folder / COMPARABLE_DEALS_FILENAME),
            recent_events=_load_json_dict(folder / RECENT_EVENTS_FILENAME),
        )
        encoded = case.model_dump_json(indent=2)
        (cases_dir / _safe_filename(case_id)).write_text(encoded, encoding="utf-8")
        case_ids.append(case_id)
        case_digests.append(hashlib.sha256(encoded.encode("utf-8")).hexdigest())

    corpus_sha = hashlib.sha256("".join(sorted(case_digests)).encode("utf-8")).hexdigest()
    manifest = CaptureManifest(
        captured_at=stamp,
        total_cases=len(case_ids),
        slice_counts=slice_counts,
        corpus_sha256=corpus_sha,
        case_ids=case_ids,
    )
    (out_dir / "manifest.json").write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    return manifest


def _fmt_millions(amount: float | None) -> str:
    if amount is None or amount <= 0:
        return ""
    return f"${amount / 1_000_000:.1f}M"


def export_blind_labels(
    cfg: Config,
    out_dir: Path,
    *,
    rubric_version: str = "v2.2",
) -> dict[str, Path]:
    """Export a blind-labeling worksheet (CSV + Markdown) outside Git.

    Includes ONLY AngelList deal facts (round, pre/post valuation, markets,
    founders, deck_present). Deliberately omits AI scores, bands, verdicts,
    and diligence rationales so the owner's labels remain blind.
    """
    assert_outside_repo(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, str]] = []
    for root_name, folder in _deal_folders(cfg):
        score_snap = _parse_score_snapshot(folder / SCORE_JSON_FILENAME)
        if score_snap is None or score_snap.rubric_version != rubric_version:
            continue
        al = _parse_cached_angellist(folder / ANGELLIST_CACHE_FILENAME)
        rows.append(
            {
                "case_id": f"{root_name}:{folder.name}",
                "company": folder.name,
                "folder_root": root_name,
                "round": al.round_label if al else "",
                "stage": al.stage.value if al else "",
                "pre_money": _fmt_millions(al.pre_money_usd) if al else "",
                "post_money": _fmt_millions(al.post_money_usd) if al else "",
                "markets": ", ".join(al.markets) if al else "",
                "founders": ", ".join(al.founders) if al and al.founders else "(none cached)",
                "deck_present": "yes" if score_snap.deck_present else "no",
                "owner_verdict": "",
                "owner_why": "",
            }
        )

    slug = rubric_version.replace(".", "")
    csv_path = out_dir / f"blind_labels_{slug}.csv"
    fieldnames = [
        "case_id",
        "company",
        "folder_root",
        "round",
        "stage",
        "pre_money",
        "post_money",
        "markets",
        "founders",
        "deck_present",
        "owner_verdict",
        "owner_why",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    md_path = out_dir / f"blind_labels_{slug}.md"
    md_lines = [
        f"# Blind Labels — {rubric_version} Cohort ({len(rows)} deals)",
        "",
        "Generated without AI scores, bands, or diligence verdicts so labels stay blind.",
        "Fill `owner_verdict` with **`LOOK`** (worth reading/digging further) or **`PASS`** "
        "(skip right away), plus a one-sentence `owner_why`.",
        "",
        "| # | Company | Folder | Round | Pre / Post | Markets | Deck | owner_verdict (`LOOK`/`PASS`) | owner_why (1 sentence) |",
        "|---:|---|---|---|---|---|:---:|---|---|",
    ]
    for idx, row in enumerate(rows, start=1):
        val_str = f"{row['pre_money']} / {row['post_money']}".strip(" /")
        md_lines.append(
            f"| {idx} | {row['company']} | {row['folder_root']} | {row['round']} | "
            f"{val_str} | {row['markets']} | {row['deck_present']} |  |  |"
        )
    md_lines.append("")
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    return {"csv": csv_path, "md": md_path}


class OwnerCalibrationSummary(BaseModel):
    """Live triage calibration harvested from existing `decision.md` and folder states.

    Avoids manual CSV backfilling: every deal you already decided (`decision.md`)
    or keep in `evaluation/` / `portfolio/` automatically contributes to recall
    and auto-filter tracking as future decisions accumulate.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    look_total: int = 0
    look_caught: int = 0
    look_missed_fn: int = 0
    pass_total: int = 0
    pass_filtered: int = 0
    pass_unresolved: int = 0
    pass_flagged_look: int = 0
    unlabeled_scored: int = 0

    @property
    def look_recall(self) -> float | None:
        return round(self.look_caught / self.look_total, 4) if self.look_total else None

    @property
    def pass_filter_rate(self) -> float | None:
        return round(self.pass_filtered / self.pass_total, 4) if self.pass_total else None


def summarize_owner_calibration(cfg: Config) -> OwnerCalibrationSummary:
    """Compute live triage recall/filter stats from `decision.md` + folder roots."""
    from angel_memos.memo import parse_decision
    from angel_memos.triage import TriageVerdict, compute_triage_verdict

    look_total = look_caught = look_missed = 0
    pass_total = pass_filtered = pass_unresolved = pass_flagged = 0
    unlabeled = 0

    for root_name, folder in _deal_folders(cfg):
        score_path = folder / SCORE_JSON_FILENAME
        if not score_path.is_file():
            continue
        try:
            report = ScoreReport.model_validate_json(score_path.read_text(encoding="utf-8"))
        except Exception:
            continue

        owner_label: Literal["LOOK", "PASS"] | None = None
        decision_path = folder / "decision.md"
        if decision_path.is_file():
            with contextlib.suppress(Exception):
                dec = parse_decision(decision_path)
                owner_label = "PASS" if dec.verdict.value == "pass" else "LOOK"
        elif root_name in ("evaluation", "portfolio"):
            owner_label = "LOOK"

        if owner_label is None:
            unlabeled += 1
            continue

        triage = compute_triage_verdict(report).verdict
        if owner_label == "LOOK":
            look_total += 1
            if triage is TriageVerdict.PASS:
                look_missed += 1
            else:
                look_caught += 1
        else:
            pass_total += 1
            if triage is TriageVerdict.PASS:
                pass_filtered += 1
            elif triage is TriageVerdict.UNRESOLVED:
                pass_unresolved += 1
            else:
                pass_flagged += 1

    return OwnerCalibrationSummary(
        look_total=look_total,
        look_caught=look_caught,
        look_missed_fn=look_missed,
        pass_total=pass_total,
        pass_filtered=pass_filtered,
        pass_unresolved=pass_unresolved,
        pass_flagged_look=pass_flagged,
        unlabeled_scored=unlabeled,
    )
