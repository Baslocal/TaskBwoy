# ADR 0001 — M5 screenshot disclosure (A5 `send_screenshots`) is default-off only; functional disclosure deferred beyond M5

- Status: **Accepted — 2026-10-10.** Two distinct, both-approved decisions are recorded here:
  1. **A5 default-off policy** (previously *acknowledged* 2026-10-10): browser screenshots are
     captured for operator inspection and are **not** disclosed to a model provider by default;
     `send_screenshots = true` is rejected at config load.
  2. **Deferral of functional screenshot disclosure beyond M5** (operator-*approved* 2026-10-10):
     functional `send_screenshots = true` model disclosure is an optional, separately-authorized
     capability that is deliberately **not** built in M5 and is **not** scheduled into any frozen
     milestone. Tracked as `A5-IMG-001` in `docs/06 § Post-v1 Backlog`.

  This ADR records and explains the deferral and remains its authoritative explanation. It does
  **not** implement, authorize, or schedule multimodal disclosure; promotion from the backlog
  requires the gate in *Approved deferral and promotion gate* below.
- Milestone: M5 — Model Gateway & Planner Loop (default-off path); functional disclosure deferred
  to the unscheduled post-v1 backlog (`A5-IMG-001`).
- Related: `docs/02 § Decision Register A5`, `docs/03 § Model Routing`, `docs/06 § M5` and
  `docs/06 § Post-v1 Backlog (A5-IMG-001)`.

## Question

Does Milestone 5 require a *functional* implementation of per-route screenshot
disclosure to the model provider — i.e. `[models.routes.<r>].send_screenshots = true`
actually delivering page screenshots to the provider as multimodal/vision input?

## Context and evidence

- `docs/06 § M5` scopes M5 as a **text planner**: "Context Builder and the
  `next_action` Pydantic union". Neither the M5 **scope** list, the M5 **Tests**
  list, nor the M5 **Acceptance** criterion ("release notes → summary … with a real
  API key") mentions sending screenshots to a provider. The acceptance task is a
  text summarization task.
- `docs/02 § Decision Register A5` (acknowledged 2026-10-10): screenshots are
  captured **for the operator** and are **not** sent to the planner by default
  (per-route flag). The acknowledged behavior is the default-off path.
- `docs/03 § Model Routing` states `send_screenshots = true` is "multimodal delivery
  beyond M5's text-planner scope and is a separate, operator-authorized capability."
- Functional disclosure would be a genuine new capability: multimodal message
  assembly, image encoding under the frame/size caps, and — importantly — a new
  **security-boundary decision** about transmitting rendered page content (which may
  contain sensitive or credential-adjacent material) to an external provider. That is
  not a routine implementation choice; it is a scope + security-boundary change.

## Options

1. **Implement functional multimodal disclosure now.** Rejected: it is outside the
   frozen M5 scope in `docs/06`, introduces a new external-disclosure security
   boundary, and is not required by any M5 acceptance criterion.
2. **Silently ignore `send_screenshots = true` (accept the flag, do nothing).**
   Rejected: violates CLAUDE.md "No Fake Production Implementations" — it would
   pretend a capability exists. It would also silently widen (or appear to widen) an
   external-disclosure boundary.
3. **Default-off functional; reject `true` at config load (EX_CONFIG); defer
   functional disclosure as a separate operator-authorized capability.** Chosen.

## Decision

M5 implements **only** the acknowledged A5 default (`send_screenshots = false`):
screenshots are captured and served to the operator (M4 routes), never sent to a
provider. `send_screenshots = true` is **rejected at config load** (EX_CONFIG) with
an explicit message — never silently honoured. Functional screenshot disclosure to a
model provider is **DEFERRED** as a separate, operator-authorized capability (new
multimodal path + external-disclosure security-boundary review), not part of M5.

Enforced at `app/config.py` (`ModelRoute._screenshots_disclosure_deferred`); documented
at `docs/02 § A5`, `docs/03 § Model Routing`, and `docs/06 § Post-v1 Backlog (A5-IMG-001)`.

## Approved deferral and promotion gate

The operator approved (2026-10-10) deferring functional `send_screenshots = true` model
disclosure **beyond M5**. Unchanged by this approval: screenshots remain captured and available
for operator inspection; model screenshot disclosure defaults to `false`; `send_screenshots = true`
stays rejected at config validation; no screenshot is sent to a provider through the deferred
capability; functional multimodal disclosure is not required for M5 acceptance. **No future
implementation milestone is authorized by this approval.**

Promotion of `A5-IMG-001` out of the unscheduled backlog requires **all** of:

- a demonstrated, concrete use case where sanitized text observations are insufficient and model
  vision would meaningfully improve task completion (the existence of a route flag is not a use
  case);
- a data-disclosure-boundary review (see *Future implementation plan* below) that preserves the
  credential-opacity invariant;
- explicit operator approval; and
- a roadmap scope amendment (`docs/06`) placing the work in a milestone.

## Future implementation plan (only if promoted; not authorized here)

Attached here so the deferral and its eventual design live in one authoritative place;
`A5-IMG-001` in `docs/06` links here rather than repeating this.

A. **Product justification.** Identify a concrete browser task where sanitized text observations
   are insufficient and model vision would materially improve task completion. The feature is not
   built merely because a route flag exists.

B. **Data-disclosure policy.** Before implementation, define which screenshots may be transmitted,
   under what operator authorization, and how credential-bearing or otherwise sensitive visual
   content is excluded or safely handled. DOM **text** sanitization is not proof that screenshot
   **pixels** carry no sensitive content. The credential-opacity invariant (credential values live
   only in the Broker store, transiently in the Injector, and in the page — never in the
   Coordinator DB, logs, audit, prompts, or executor frames) is preserved; a screenshot that could
   capture a credential field is governed by this policy.

C. **Model Gateway integration.** Determine provider vision compatibility, the multimodal payload
   format, deterministic route and fallback behavior (every fallback recipient of a disclosing
   route receives the same disclosure), bounded image selection, size limits, and budget
   accounting. Disclosure is config-driven and is **never** enabled by a model-generated action.

D. **Operational behavior.** Fail closed on unsupported providers, unavailable images, oversized
   payloads, and disclosure-policy failures. No raw screenshot data in application logs, audit
   payloads, or model-call accounting records.

E. **Future acceptance tests** (requirements for the eventual milestone, not instructions to
   implement now): default-off routes transmit no screenshots; opt-in works only after authorized
   configuration; every fallback recipient satisfies the same disclosure policy; credential values
   and prohibited visual content are not transmitted; images are not written to logs or audit
   events; provider usage and cost remain within task budgets; unsupported vision models fail
   predictably; and a real-provider multimodal browser task succeeds.

## Review checkpoint

Reconsider `A5-IMG-001` when **either** trigger occurs:

- a validated task demonstrably needs visual reasoning; or
- the operator explicitly requests multimodal browser planning.

When planning any future implementation, examine the **M8 credential-boundary work** as a relevant
dependency (screenshot pixels versus credential opacity). Absent a trigger, the item stays in the
unscheduled post-v1 backlog and is revisited at the v1 completion / roadmap review. A review
checkpoint is **not** authorization to implement.
