---
name: beads
description: Read, consolidate, update and close real work or decisions in Beads with bd.
---

# Beads

Use the owning repository and installed `/run/current-system/sw/bin/bd`;
older devshell versions may refuse the relocated/migrated stores. `bd where`
resolves the store. Keep the actor assigned by the launcher. Jobs use their
job ID, owners keep their claim name and standalone agents use their session
or launch scope. Unidentified noninteractive calls are read-only.
Only native Beads writes; tasks are not tracked repository files. Task
exports are public: no secrets, private excerpts, personal data or private
artifact paths.

## Organize by work, not by bookkeeping

Use a few functional epics. A work item represents a coherent outcome,
operation or actual decision with observable completion, not each test,
function, audit observation, commit or PR. Several items can be delivered
together; one cross-repository change need not become one item per repo.
Keep related work in the same issue when it shares implementation/evidence.
Consolidate overlapping tasks: carry their unique obligations and real
blocking dependencies to the survivor, retain provenance, and close the
superseded records as such, not as implemented. Do not discard genuine
requirements merely to reduce counts. Large optional ideas remain grouped
or deferred until selected; do not turn musings into committed work.

The title and description state the outcome, relevant scope and exclusions.
Use the owning design page (`--spec-id`) and independent acceptance
where useful; do not duplicate the full design, test log or procedure.
Priority expresses importance (P0 active loss/harm; P1 release-critical;
P2 intended work; P3 later; P4 unscheduled). Use a spike for a bounded
question and a decision for an actual unsettled choice. Mark work deferred
when it is not selected; do not fabricate a deadline.

## Work with the native store

Read `bd show`, `bd ready`, `bd graph --open <epic>` or search. Check
whether the recorded issue still describes current code before acting.
For independent owners, use the actor provided by the terminal. Review
`bd list --assignee "$BEADS_ACTOR" --status in_progress` first. For a shared
selection, `bd ready --label LABEL --unassigned --claim --json` takes one
ready outcome atomically. Use `--parent EPIC` in place of `--label LABEL`
for a selected subtree. On a named item check prerequisites, then use
`bd update ID --claim`. A failed claim means reconcile or move on. An
ambiguous result calls for reading the issue back. Never take a peer's work
because its terminal went quiet.

Claim one outcome for a coherent batch. When separate related issues in a
shared pool are independently claimable, coordinate their disposition or
claim them before conflicting edits. Preserve the specific acceptance of
each one. Record a real prerequisite as a dependency and continue other
ready work. A paused terminal retains its claim. To hand off, record the
remaining work and evidence and agree on a transfer. To relinquish an
unblocked item, use `bd update ID --if-assignee "$BEADS_ACTOR" --if-status
in_progress --assignee '' --status open`. Check the result. Keep blocked work
and its actual dependency visible. Update the contract in place.
Use native history, commits and check results as evidence.

Follow actual dependencies. Use parent-child for area membership and
`blocks` only for a real prerequisite, not administrative order.
Do not overwrite existing relationships merely for tidiness. Close an
issue when its actual acceptance is satisfied, or explicitly superseded
by a named issue carrying the remaining obligations. Do not mark work done
because a handoff or sampled result exists. Do not force-close a live
blocker or open children. Closing a decision with its default ships
nothing: the default's work stays an open item.

To supersede, first copy every acceptance row the closed issue has not
met into the successor's acceptance, naming the source ID, then close
with a reason naming that successor and add the `supersedes` link. Do not
write a superseded close without a successor ID; if no successor carries
the obligation, the issue is not superseded.

If the workflow needs a `Task: <id>` line on a PR, it may appear
anywhere in the body, including before attribution lines; use the owning
coherent item, and do not manufacture separate tasks or PRs for every
changed file.

Use `--append-notes` for concurrent-safe added evidence; `--notes` replaces
the field. For bulk edits use native operations and verify the resulting
records, preserve version/ownership guards where applicable. If a write is
indeterminate, read back before retrying. The native changeset API supports
version guards; CLI field writes are not generally compare-and-swap.
Consult help for syntax rather than repeating it here.
