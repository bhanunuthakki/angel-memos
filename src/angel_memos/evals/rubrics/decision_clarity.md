# Rubric: decision_clarity (v1)

Pass threshold: 0.67
Scope: Advisory clarity check on ex-ante investment decisions (`decision.md`). Ported from `earnings-summary/src/kernel/evals/rubrics/decision_clarity.md`.
Grading convention: 1.0 = clear pass, 0.5 = partial, 0.0 = fail.

## Facet: variant [weight: 0.34] — Specific economic reason or asymmetry for acting now
- **1.0:** States a specific causal edge, unit-economics mechanism, entry-price asymmetry, or portfolio role rather than generic praise ("great team", "huge AI market", "looks cheap").
- **0.5:** Directional reasoning that lacks specificity or entry-price linkage.
- **0.0:** Absent, generic, or tautological.

## Facet: falsifiability [weight: 0.33] — Concrete observable kill or revisit condition
- **1.0:** Names an observable business metric, milestone, customer/regulatory event, or unit-economics threshold that would prove the decision wrong.
- **0.5:** Directional condition lacking a clear observable trigger.
- **0.0:** Missing, circular ("if thesis breaks"), or purely price-based.

## Facet: coherence [weight: 0.33] — Verdict, conviction, sizing, and risks align
- **1.0:** Verdict (`strong_buy`/`buy`/`hold`/`pass`), check size, valuation math, accepted risks, and raw reasoning are internally consistent (and any conflict with the advisory scorecard is explicitly addressed).
- **0.5:** Context is implicit but non-contradictory.
- **0.0:** Contradictory rationale vs. verdict/sizing, or ignores a severe unresolved red flag silently.

## Gate: critical_clarity_failure [cap: 0.0] — Falsifiability and coherence floor
- **1.0 (Pass):** Both `falsifiability > 0.0` and `coherence > 0.0`.
- **0.0 (Fail — Hard Ceiling 0.0):** Missing/unfalsifiable kill condition (`falsifiability = 0.0`) or directly contradictory decision (`coherence = 0.0`).
