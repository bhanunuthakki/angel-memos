"""Run-manifest instrumentation for angel-memos pipeline phases.

Records per-run input hashes, cache hits, resolved LLM models/providers/hashes,
and output hashes in `<company>/.run_manifest.json`. Pure observability: never
alters pipeline outputs or business logic, and stores prompt/response hashes
rather than private deal text.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from angel_memos.llm import LedgerEntry
from angel_memos.materials import ANGELLIST_CACHE_FILENAME, DECK_CACHE_FILENAME
from angel_memos.research import (
    COMPARABLE_DEALS_FILENAME,
    FOUNDER_PROFILES_FILENAME,
    RECENT_EVENTS_FILENAME,
)

RUN_MANIFEST_FILENAME = ".run_manifest.json"

KNOWN_CACHE_FILES: tuple[str, ...] = (
    ANGELLIST_CACHE_FILENAME,
    DECK_CACHE_FILENAME,
    FOUNDER_PROFILES_FILENAME,
    COMPARABLE_DEALS_FILENAME,
    RECENT_EVENTS_FILENAME,
)


class LlmCallSummary(BaseModel):
    """Sanitized summary of one LLM attempt captured during a phase run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    purpose: str
    attempt: int = Field(ge=1)
    model: str
    provider: str
    transport: str
    input_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    reasoning_output_tokens: int = Field(ge=0)
    cost_estimate_usd: float = Field(ge=0.0)
    elapsed_ms: int = Field(ge=0)
    success: bool
    error_type: str | None = None
    fallback_used: str | None = None
    prompt_sha256: str = Field(min_length=64, max_length=64)
    response_sha256: str | None = None

    @classmethod
    def from_ledger_entry(cls, entry: LedgerEntry) -> LlmCallSummary:
        return cls(
            run_id=entry.run_id,
            purpose=entry.purpose,
            attempt=entry.attempt,
            model=entry.model,
            provider=entry.provider,
            transport=entry.transport,
            input_tokens=entry.input_tokens,
            cached_input_tokens=entry.cached_input_tokens,
            output_tokens=entry.output_tokens,
            reasoning_output_tokens=entry.reasoning_output_tokens,
            cost_estimate_usd=entry.cost_estimate_usd,
            elapsed_ms=entry.elapsed_ms,
            success=entry.success,
            error_type=entry.error_type,
            fallback_used=entry.fallback_used,
            prompt_sha256=entry.prompt_sha256,
            response_sha256=entry.response_sha256,
        )


type MetadataValue = str | bool | int | float | None


def _empty_llm_calls() -> list[LlmCallSummary]:
    return []


def _empty_runs() -> list[PhaseRunRecord]:
    return []


class PhaseRunRecord(BaseModel):
    """Append-only record for one execution of a pipeline phase."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: str = Field(min_length=1)
    recorded_at: str = Field(min_length=1)
    input_hashes: dict[str, str] = Field(default_factory=dict)
    cache_hits: dict[str, bool] = Field(default_factory=dict)
    models_used: list[str] = Field(default_factory=list)
    fallback_used: bool = False
    llm_calls: list[LlmCallSummary] = Field(default_factory=_empty_llm_calls)
    output_hashes: dict[str, str] = Field(default_factory=dict)
    metadata: dict[str, MetadataValue] = Field(default_factory=dict)


class RunManifest(BaseModel):
    """Per-company append-only history of instrumented phase runs."""

    model_config = ConfigDict(extra="forbid")

    version: int = 1
    runs: list[PhaseRunRecord] = Field(default_factory=_empty_runs)


def file_sha256(path: Path) -> str:
    """Return the hex SHA-256 digest of a file's raw bytes."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cache_hit_snapshot(folder: Path) -> dict[str, bool]:
    """Snapshot which upstream caches already exist before a phase runs."""
    return {name: (folder / name).is_file() for name in KNOWN_CACHE_FILES}


def folder_input_hashes(
    folder: Path,
    *,
    exclude: Sequence[str] = (RUN_MANIFEST_FILENAME,),
) -> dict[str, str]:
    """Hash every regular file currently in `folder`, excluding manifest/outputs."""
    excluded = set(exclude)
    hashes: dict[str, str] = {}
    if not folder.is_dir():
        return hashes
    for path in sorted(folder.iterdir()):
        if path.is_file() and path.name not in excluded:
            hashes[path.name] = file_sha256(path)
    return hashes


def build_phase_run_record(
    *,
    phase: str,
    folder: Path,
    cache_hits: dict[str, bool],
    llm_entries: Sequence[LedgerEntry],
    outputs: Sequence[Path],
    metadata: dict[str, MetadataValue] | None = None,
) -> PhaseRunRecord:
    """Assemble a `PhaseRunRecord` from observed cache hits, LLM calls, and outputs."""
    output_names = {p.name for p in outputs}
    output_hashes = {p.name: file_sha256(p) for p in outputs if p.is_file()}
    input_hashes = folder_input_hashes(
        folder,
        exclude=(RUN_MANIFEST_FILENAME, *output_names),
    )
    summaries = [LlmCallSummary.from_ledger_entry(entry) for entry in llm_entries]
    models_used = sorted({s.model for s in summaries if s.success})
    fallback_used = any(bool(s.fallback_used) for s in summaries)
    return PhaseRunRecord(
        phase=phase,
        recorded_at=datetime.now(UTC).isoformat(timespec="seconds"),
        input_hashes=input_hashes,
        cache_hits=dict(cache_hits),
        models_used=models_used,
        fallback_used=fallback_used,
        llm_calls=summaries,
        output_hashes=output_hashes,
        metadata=dict(metadata or {}),
    )


def append_phase_run(folder: Path, record: PhaseRunRecord) -> Path:
    """Append `record` to `<folder>/.run_manifest.json` and return its path."""
    manifest_path = folder / RUN_MANIFEST_FILENAME
    if manifest_path.is_file():
        try:
            manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = RunManifest()
    else:
        manifest = RunManifest()
    manifest.runs.append(record)
    manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    return manifest_path
