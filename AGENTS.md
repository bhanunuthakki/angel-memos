# Angel Memos — Project Rulebook

Generates private adversarial memos, masked public memos (`buy`/`strong_buy`), and exit-math workbooks for angel investments.

## Pipeline and authorities

- `src/angel_memos/cli.py` owns commands and company-folder resolution; `diligence` (`diligence_topics.html`) and `score` (`SCORING_RUBRIC.md`) are advisory only and never write `decision.md`.
- Load `skill/angel-research/SKILL.md` (deep research) and `skill/angel-decide/SKILL.md` (decision interview; owner owns verdict) only when requested.
- `memo <company>` writes `memo_private.md` + `private_entry.json`, `memo_public.md` + `public_entry.json` (only for `buy`/`strong_buy`), and `exit_math.xlsx` (every non-`pass`, non-`custom` decision, including `hold`). Use `--no-docs` for local generation; exact public output requires owner approval before `publish`.
- `docs/INGEST_CONTRACT.md` (`src/angel_memos/ingest.py`) owns ingest, dedupe, and folder routing; the root session is the sole writer of company-folder outputs.
- `src/angel_memos/exit_math.py` owns workbooks (no checked-in templates); `src/angel_memos/dashboard.py` + `extension/` (`docs/UI_CONTRACT.md`, `extension/README.md`) own UI; `src/angel_memos/investors.py` owns `~/.angel-memos/investors.db`; `src/angel_memos/llm.py` is the sole application LLM entry point.

## Domain invariants

- **Stage** comes from the AngelList `TERMS` table (`Round` field) only, never from `decision.md`.
- **Valuation method** is owner-confirmed via `/angel-decide`: `arr_multiple`, `revenue_ebitda`, `revenue_pe`, `gmv_take`, `seed_outcome`, or `custom`.
- **Benchmarks** are required for every decision except `verdict == pass` or `valuation_method == custom` (including `hold`).
- **Scenario probabilities** must sum to `1.0` (tolerance `1e-6`).
- **Public memo** is mechanically masked from the private memo (company/founder names, check size, post-money valuation, `private_only_terms`).

## External source limits

If a limit below, or one you find in a new source, prevents an answer, stop and report it. Never substitute a proxy silently.

- `src/angel_memos/angellist.py` (AngelList memo PDF / pitch deck): SPV "decks" are often teasers without team slides and vision misses prose-buried names, so founder extraction falls back to the memo text layer; `Stage` comes from the `TERMS` table only (`tests/test_angellist.py`, `tests/test_ingest.py`).
- `src/angel_memos/investors.py` (`~/.angel-memos/investors.db`): cached web-researched grades expire after `STALE_AFTER_DAYS`; `deals_seen` counts only the owner's logged deals, not total market activity (`tests/test_investors.py`).

## Validation

1. `uv sync --extra dev` (plain `uv sync` prunes `pytest`/`ruff`/`pyright` from the venv).
2. `uv run ruff format . && uv run ruff check . && uv run pyright && uv run basedpyright && uv run pytest && bash scripts/check_public_tree.sh`
3. Dashboard/extension gate: `uv run pytest -q tests/test_dashboard.py && node --check extension/content.js && node --check extension/background.js` (render: `uv run angel-memos dashboard --no-browser` at `1440 × 900`). Test structural properties (`tests/fixtures/spotai_al.pdf`), never prompt/memo wording.
