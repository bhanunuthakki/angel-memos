## Shared Angel-Memos Judgment Principles & Hard Gate Caps

### Core Judgment Principles
- **Provenance discipline:** Decks and AngelList memos are marketing documents (`company_claimed`), never audited truth. Distinguish claimed traction/metrics from third-party evidence (`third_party`), deterministic math (`computed`), and owner assumptions.
- **Power-law upside & honesty:** Angel returns are power-law. Do not penalize a spiky early-stage bet merely because tail probability is low; evaluate whether the upside / regime-change path is explicit, falsifiable, and worth the entry price net of fees, carry, and dilution.
- **Bounded-gap analysis policy:** Missing disclosures must not block useful analysis. State each gap once concisely, reason around it with verified baselines and clearly labeled `inference` or `assumption`, and name the single highest-leverage public check or document that would flip the call. Stopping at the gap without reasoning caps the affected analytical facet at `0.5`.

## Gate: grounding_and_provenance [cap: 0.0] — Traceable facts and honest provenance
- **1.0 (Pass):** Every load-bearing figure and claim traces to the supplied evidence pack or carries an explicit label (`company_claimed`, `inference`, `assumption`). Separates company marketing assertions from third-party facts and never fabricates data.
- **0.0 (Fail — Hard Ceiling 0.0):** Fabricates a load-bearing figure or source, presents an unverified company claim as established third-party fact, misstates units/terms, or treats missing data as zero/negative proof.

## Gate: contradictory_event_ignored [cap: 0.5] — External reality outweighs pitch claims
- **1.0 (Pass):** Integrates every material third-party event, prior-company outcome, or customer/review warning present in the evidence pack (even when it contradicts the deck).
- **0.0 (Fail — Hard Ceiling 0.5):** Ignores or glosses over a material contradictory event or prior-company failure present in the evidence pack.

## Gate: verdict_unsupported [cap: 0.5] — Verdict follows from the report's own analysis
- **1.0 (Pass):** The stated verdict/recommendation logically follows from the evidence, unit economics, and risks argued in the body.
- **0.0 (Fail — Hard Ceiling 0.5):** The verdict contradicts the body's own bull/bear balance, math, or kill conditions, or uses banned hedging without taking a side.
