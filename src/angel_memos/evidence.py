"""Shared `EvidencePack` consumed by both `diligence` and `scoring`.

Fixes the root structural divergence where `diligence` saw rasterized AL pages,
full `DeckContent`, comps, and `recent_events`, while `scoring` saw neither AL
memo prose (starving 40% deckless deals), nor 6 of 11 deck fields, nor recent
events. Every claim carries an explicit provenance status so company marketing
assertions are never confused with third-party or computed facts.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from angel_memos.materials import Materials, read_text
from angel_memos.models import AngelListMetadata, DeckContent
from angel_memos.pdf_utils import read_pdf_text
from angel_memos.research import (
    ComparableDeals,
    FounderProfile,
    RecentEvents,
    render_comparable_deals_text,
    render_founder_profiles_text,
    render_recent_events_text,
)
from angel_memos.run_manifest import file_sha256

ClaimStatus = Literal[
    "company_claimed",
    "third_party",
    "computed",
    "owner_note",
    "assumption",
]

SourceKind = Literal[
    "angellist_pdf",
    "deck_pdf",
    "founder_profiles",
    "comparable_deals",
    "recent_events",
    "investor_db",
    "owner_note",
    "research_memo",
]

_MAX_AL_PROSE_CHARS = 16_000
_UNTRUSTED_OPEN = "<<UNTRUSTED_COMPANY_CONTENT>>"
_UNTRUSTED_CLOSE = "<</UNTRUSTED_COMPANY_CONTENT>>"


class SourceRef(BaseModel):
    """Traceable reference to one input artifact backing the pack."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    kind: SourceKind
    filename: str = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64)
    retrieved_at: str = Field(min_length=1)
    as_of: str | None = None


class EvidenceClaim(BaseModel):
    """One structured, provenance-tagged claim inside the pack."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    field: str = Field(min_length=1)
    value: str = Field(min_length=1)
    unit: str = ""
    quote: str = ""
    source_id: str = Field(min_length=1)
    page: int | None = None
    status: ClaimStatus


class EvidenceCoverage(BaseModel):
    """Explicit inventory of which evidence modalities are present."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    has_deck: bool
    has_al_prose: bool
    has_traction: bool
    has_founders: bool
    has_comps: bool
    has_events: bool
    has_research_memo: bool

    @property
    def score(self) -> float:
        """Fraction of the 5 core quick-screen modalities present."""
        core = (
            self.has_deck,
            self.has_al_prose,
            self.has_traction,
            self.has_founders,
            self.has_events,
        )
        return sum(core) / len(core)


class EvidencePack(BaseModel):
    """Canonical shared evidence bundle for a company folder."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    company: str = Field(min_length=1)
    built_at: str = Field(min_length=1)
    sources: list[SourceRef]
    claims: list[EvidenceClaim]
    coverage: EvidenceCoverage
    angellist: AngelListMetadata
    al_memo_prose: str = ""
    deck_content: DeckContent | None = None
    founder_profiles_text: str = ""
    comparable_deals_text: str = ""
    recent_events_text: str = ""
    investors_text: str = ""
    notes_text: str = ""
    research_memo_text: str = ""
    pack_sha256: str = Field(min_length=64, max_length=64)


def _fence_untrusted(text: str) -> str:
    safe = text.replace(_UNTRUSTED_OPEN, "").replace(_UNTRUSTED_CLOSE, "")
    return f"{_UNTRUSTED_OPEN}\n{safe}\n{_UNTRUSTED_CLOSE}"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_evidence_pack(
    materials: Materials,
    angellist: AngelListMetadata,
    *,
    deck_content: DeckContent | None = None,
    founder_profiles: Sequence[FounderProfile] = (),
    comps: ComparableDeals | None = None,
    events: RecentEvents | None = None,
    investors_text: str = "",
    research_memo_text: str = "",
    al_memo_prose_override: str | None = None,
) -> EvidencePack:
    """Build one canonical `EvidencePack` from parsed materials and caches."""
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    sources: list[SourceRef] = []
    claims: list[EvidenceClaim] = []

    al_sha = file_sha256(materials.angellist.path)
    sources.append(
        SourceRef(
            id="src:al",
            kind="angellist_pdf",
            filename=materials.angellist.path.name,
            sha256=al_sha,
            retrieved_at=stamp,
        )
    )
    claims.extend(
        [
            EvidenceClaim(
                id="clm:al:stage",
                field="stage",
                value=angellist.stage.value,
                quote=angellist.round_label,
                source_id="src:al",
                status="company_claimed",
            ),
            EvidenceClaim(
                id="clm:al:pre_money",
                field="pre_money_usd",
                value=f"{angellist.pre_money_usd:.0f}",
                unit="USD",
                source_id="src:al",
                status="company_claimed",
            ),
            EvidenceClaim(
                id="clm:al:post_money",
                field="post_money_usd",
                value=f"{angellist.post_money_usd:.0f}",
                unit="USD",
                source_id="src:al",
                status="computed",
            ),
        ]
    )

    raw_al_prose = (
        al_memo_prose_override
        if al_memo_prose_override is not None
        else read_pdf_text(materials.angellist.path)
    )
    al_prose = raw_al_prose.strip()[:_MAX_AL_PROSE_CHARS]

    if materials.deck is not None:
        sources.append(
            SourceRef(
                id="src:deck",
                kind="deck_pdf",
                filename=materials.deck.path.name,
                sha256=file_sha256(materials.deck.path),
                retrieved_at=stamp,
            )
        )
    if deck_content is not None:
        deck_src = "src:deck" if materials.deck is not None else "src:al"
        claims.append(
            EvidenceClaim(
                id="clm:deck:product",
                field="product_description",
                value=deck_content.product_description,
                source_id=deck_src,
                status="company_claimed",
            )
        )
        if deck_content.traction.strip():
            claims.append(
                EvidenceClaim(
                    id="clm:deck:traction",
                    field="traction",
                    value=deck_content.traction,
                    source_id=deck_src,
                    status="company_claimed",
                )
            )

    founders_text = render_founder_profiles_text(list(founder_profiles))
    if founder_profiles:
        sources.append(
            SourceRef(
                id="src:founders",
                kind="founder_profiles",
                filename=".founder_profiles_cache.json",
                sha256=_sha256_text(founders_text),
                retrieved_at=stamp,
            )
        )
        for idx, profile in enumerate(founder_profiles, start=1):
            claims.append(
                EvidenceClaim(
                    id=f"clm:founder:{idx}",
                    field="pedigree_tier",
                    value=f"{profile.name}={profile.pedigree_tier}",
                    quote=profile.pedigree_justification,
                    source_id="src:founders",
                    status="third_party",
                )
            )

    comps_text = render_comparable_deals_text(comps) if comps is not None else ""
    if comps is not None and comps.comps:
        sources.append(
            SourceRef(
                id="src:comps",
                kind="comparable_deals",
                filename=".comparable_deals_cache.json",
                sha256=_sha256_text(comps_text),
                retrieved_at=stamp,
            )
        )

    events_text = render_recent_events_text(events) if events is not None else ""
    if events is not None:
        sources.append(
            SourceRef(
                id="src:events",
                kind="recent_events",
                filename=".recent_events_cache.json",
                sha256=_sha256_text(events_text),
                retrieved_at=stamp,
                as_of=events.as_of,
            )
        )
        for idx, ev in enumerate(events.events, start=1):
            claims.append(
                EvidenceClaim(
                    id=f"clm:event:{idx}",
                    field="recent_event",
                    value=ev.headline,
                    quote=ev.why_material,
                    source_id="src:events",
                    status="third_party",
                )
            )

    if investors_text.strip():
        sources.append(
            SourceRef(
                id="src:investors",
                kind="investor_db",
                filename="investors.db",
                sha256=_sha256_text(investors_text),
                retrieved_at=stamp,
            )
        )

    notes_parts: list[str] = []
    for idx, note in enumerate(materials.notes, start=1):
        text = read_text(note)
        notes_parts.append(f"--- {note.path.name} ---\n{text}")
        sources.append(
            SourceRef(
                id=f"src:note:{idx}",
                kind="owner_note",
                filename=note.path.name,
                sha256=file_sha256(note.path),
                retrieved_at=stamp,
            )
        )
    notes_text = "\n\n".join(notes_parts)

    if research_memo_text.strip():
        sources.append(
            SourceRef(
                id="src:research_memo",
                kind="research_memo",
                filename="research_memo.md",
                sha256=_sha256_text(research_memo_text),
                retrieved_at=stamp,
            )
        )

    has_traction = bool(
        (deck_content is not None and deck_content.traction.strip())
        or (
            al_prose and any(k in al_prose.lower() for k in ("arr", "revenue", "customer", "pilot"))
        )
    )
    coverage = EvidenceCoverage(
        has_deck=materials.deck is not None and deck_content is not None,
        has_al_prose=len(al_prose) >= 200,
        has_traction=has_traction,
        has_founders=bool(founder_profiles),
        has_comps=comps is not None and bool(comps.comps),
        has_events=events is not None,
        has_research_memo=bool(research_memo_text.strip()),
    )

    hash_basis = "\0".join(
        [
            angellist.model_dump_json(),
            al_prose,
            deck_content.model_dump_json() if deck_content is not None else "",
            founders_text,
            comps_text,
            events_text,
            investors_text,
            notes_text,
            research_memo_text,
        ]
    )
    return EvidencePack(
        company=angellist.company,
        built_at=stamp,
        sources=sources,
        claims=claims,
        coverage=coverage,
        angellist=angellist,
        al_memo_prose=al_prose,
        deck_content=deck_content,
        founder_profiles_text=founders_text,
        comparable_deals_text=comps_text,
        recent_events_text=events_text,
        investors_text=investors_text,
        notes_text=notes_text,
        research_memo_text=research_memo_text,
        pack_sha256=_sha256_text(hash_basis),
    )


def render_full_deck_text(deck_content: DeckContent) -> str:
    """Render ALL 11 `DeckContent` fields — never drop pricing, GTM, roadmap,
    competitors, use case, or notable metrics."""
    lines = [
        f"Product: {deck_content.product_description}",
        f"ICP: {deck_content.icp}",
        f"Primary use case: {deck_content.primary_use_case}",
        f"Pricing: {deck_content.pricing_model or '(not disclosed in deck)'}",
        f"Traction: {deck_content.traction or '(not disclosed in deck)'}",
        "Competitors mentioned: "
        + (
            ", ".join(deck_content.competitors_mentioned)
            if deck_content.competitors_mentioned
            else "(none)"
        ),
        f"Market claims: {deck_content.market_claims or '(none)'}",
        f"GTM motion: {deck_content.gtm_motion or '(not disclosed)'}",
        f"Roadmap: {deck_content.roadmap or '(not disclosed)'}",
        f"Differentiation: {deck_content.differentiation or '(not disclosed)'}",
    ]
    if deck_content.notable_metrics:
        lines.append("Notable metrics:")
        lines.extend(f"  - {metric}" for metric in deck_content.notable_metrics)
    return "\n".join(lines)


def render_evidence_pack_brief(
    pack: EvidencePack,
    *,
    include_comps: bool = False,
) -> str:
    """Render the shared `EvidencePack` as dense, provenance-tagged text for
    both scoring judges and synthesis passes."""
    al = pack.angellist
    terms = (
        f"DEAL TERMS [status: company_claimed | source: src:al | pack: {pack.pack_sha256[:12]}]:\n"
        f"  Company: {al.company}\n"
        f"  Round: {al.round_label} (stage: {al.stage.value})\n"
        f"  Markets: {', '.join(al.markets)}\n"
        f"  Pre-money: ${al.pre_money_usd:,.0f}\n"
        f"  Round size: ${al.estimated_round_size_usd:,.0f}\n"
        f"  Post-money: ${al.post_money_usd:,.0f} [status: computed]\n"
        f"  Estimated expenses: {al.estimated_expenses_pct:.1%}\n"
        f"  Gross carry: {al.gross_carry_pct:.1%}\n"
        f"  Lead investment: ${al.leads_investment_usd:,.0f}\n"
        f"  Founders: {', '.join(al.founders) if al.founders else 'none disclosed'}\n"
        f"  Co-investors: {', '.join(al.co_investors) if al.co_investors else 'none disclosed'}"
    )
    if al.total_prior_capital_usd is not None:
        terms += f"\n  Total prior capital: ${al.total_prior_capital_usd:,.0f}"
    gaps = al.terms_gaps()
    if gaps:
        terms += (
            f"\n  *** TERMS PARSE INCOMPLETE — {', '.join(gaps)} read as 0.0; "
            "treat fee/net-return math as unreliable. ***"
        )

    cov = pack.coverage
    coverage_line = (
        "EVIDENCE COVERAGE: "
        f"deck={cov.has_deck}, al_prose={cov.has_al_prose}, traction={cov.has_traction}, "
        f"founders={cov.has_founders}, events={cov.has_events}, "
        f"deep_memo={cov.has_research_memo} (score={cov.score:.0%})"
    )

    blocks: list[str] = [terms, coverage_line]
    if pack.al_memo_prose:
        blocks.append(
            "ANGELLIST MEMO PROSE [status: company_claimed | source: src:al]:\n"
            f"{_fence_untrusted(pack.al_memo_prose)}"
        )
    if pack.deck_content is not None:
        blocks.append(
            "PITCH-DECK CONTENT [status: company_claimed | source: src:deck]:\n"
            f"{_fence_untrusted(render_full_deck_text(pack.deck_content))}"
        )
    if pack.founder_profiles_text:
        blocks.append(
            "FOUNDER PROFILES [status: third_party | source: src:founders]:\n"
            f"{pack.founder_profiles_text}"
        )
    if include_comps and pack.comparable_deals_text:
        blocks.append(
            "COMPARABLE DEALS [status: third_party | source: src:comps]:\n"
            f"{pack.comparable_deals_text}"
        )
    if pack.recent_events_text:
        blocks.append(
            "RECENT EVENTS [status: third_party | source: src:events — "
            "OUTWEIGHS company claims on the same topic]:\n"
            f"{pack.recent_events_text}"
        )
    if pack.investors_text:
        blocks.append(
            "CO-INVESTOR GRADES [status: third_party | source: src:investors]:\n"
            f"{pack.investors_text}"
        )
    if pack.notes_text:
        blocks.append(f"OWNER NOTES [status: owner_note]:\n{pack.notes_text}")
    if pack.research_memo_text:
        blocks.append(
            "DEEP RESEARCH MEMO [status: third_party | source: src:research_memo]:\n"
            f"{pack.research_memo_text}"
        )
    return "\n\n".join(blocks)


def load_pack_path(folder: Path) -> Path:
    return folder / ".evidence_pack.json"
