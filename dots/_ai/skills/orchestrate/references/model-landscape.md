# Model allocation and attribution

The shared operator instructions (`../../../AGENTS.md`, Model selection for
delegated work) own the dated model preferences. They are starting assignments,
not capability rankings.
Choose from the decisions that remain open, the size of the implementation,
the evidence available, and the authority the worker needs. Writing the
specification is part of the work; count it when comparing choices.

## What actually ran

- A requested model, a role name, a prompt label, or a batch manifest states
  intent. The model that ran is established only by the launch or session
  metadata for each executed turn, including resumes. A fork can carry its
  parent's turn contexts. Match the worker's own turn ID to its recorded
  model and reasoning effort before counting an assignment. Leave an
  unmatched assignment unknown.
- A role or runner may pin its own model and tools. Read its definition
  before assuming a per-dispatch override took effect.
- AgentCTL queued launches set backend, model, and effort explicitly.
- Instruction and skill files reached through live symlinks change on the next
  read, though a running agent keeps what it already loaded. Generated
  configuration changes only after its install or activation.
- Do not restart a running agent only to change its recorded model.

## Before dispatch

Check the provider's current subscribed model catalog and supported effort
levels. Use the native harness's model identifier, not a guessed alias.
Keep requested and observed model and effort distinct; if the preferred model
is unavailable, select an eligible alternative within the operator's budget
and report the substitution. Included monthly API credits are available
for useful experiments under the operator instructions. Keep paid overage
opt-in. A review assignment should be explicitly read-only.

Revalidate any design or allocation judgment already recorded on the task
against current code; note the evidence and open choices in a dated task note.
A detailed prompt does not make its design decisions settled. Name the
delivery the worker can finish with its authority, and keep every criterion,
including operational proof another owner must supply. Give a bounded design
task its own owner when its answer makes the implementation tractable; keep
design and implementation together when each needs the other's feedback.

## After an attempt

Join the launch, prompt, starting commit, result, and verification through
their run, worker, and attempt references. Launch arguments, commits, timing,
and recorded check results are observations; a worker's criterion statuses
are claims; a reviewer's assessment is an attributed judgment. Record
consequential hints, respecification, reviewer fixes, and inherited work in
the task note, and count them in the delivery's cost, not only the model that
made the final commit.

## Escalation

Inspect the concrete residual before changing models. When attempts fail
alike, compare prompts, roles, and launch metadata first. Reopen a design
judgment when implementation exposes a missing decision; move a concrete
implementation miss against settled requirements to a stronger tier with the
failing case and the preserved work. State what the next attempt must resolve;
repetition without a new diagnosis does not justify another retry or a higher
effort.

## Allocation trials

Revisit the dated preferences after a material model release, quota or price
change, availability change, or repeated evidence of a capability mismatch.
Use Polylogue's native token usage and quota snapshots where available; separate
uncached and cached input, output including reasoning, wall time, verification
and downstream rework. Quota reports are account-wide and may be rounded:
isolate consumption before attributing it to a worker. Do not derive an exact
subscription tariff from API-equivalent prices or a promotional usage ratio.

Test an allocation rule on work already worth doing, recorded in the owning
task rather than a separate ledger. A trial needs one decision it could
change, eligibility rules, assignment chosen before seeing outcomes
(alternating or randomized), comparable effort and review, outcome evidence,
a stopping rule, and an expiry. Resuming another model's work is an
intervention, not an independent sample. Close with the supported decision
(keep, revise for the observed task shape, or inconclusive), update the
instruction that uses it, and leave the outcomes in the task.
