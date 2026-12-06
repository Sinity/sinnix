---
name: orchestrate
description: "Coordinate several agents on one goal: task groups, model choice, harness agents, isolated worktrees, integration, verification, and publication."
---

# Orchestrate

Coordinate independent work toward one verified outcome. The coordinator
owns scope, sequencing, integration, and delivery. Each worker owns one
coherent change, including its tests and review.

## Assign work

- Keep dependent changes with one owner. Add workers where independent
  work can land on its own. Size the group to available check capacity.
- Give each writing worker a dedicated worktree and an exact base.
  Claude Code uses `isolation: "worktree"`. In Codex, pass the absolute
  checkout path and require it in commands. Check existing owners before
  dispatch. Use `followup_task` to resume an idle worker and `send_message`
  for a running one.
- Name the outcome, files and callers, exclusions, and the check that
  proves the change. Let a worker update connected tests and docs. If the
  work leaves its assigned area, coordinate with the owner before editing.
- Reuse the session and checkout for later related work after its jobs end.
  AgentCTL batch records are history. Use harness workers for new work.

## Wait and integrate

- Assign one owner per wait, check and release. Chain a decided action on
  the check's result. Keep doing independent work. A blocked worker hands
  its next command and readiness condition to the owner of the dependency.
- A worker reports the commit, exact check, unmet criteria and any shared
  interface changes. Reuse that evidence. Review composition, changed
  contracts, and the exact revision under the repository's workflow.
- Follow the target repository's delivery rules. Use the tested head and
  confirm its commit on the default branch. Record verification in Beads
  and use `agent-runtime` for preservation-aware cleanup.

## Choose a model

Use an everyday model for bounded evidence collection and a strong model
for consequential implementation or unresolved design. Start from the
harness's configured defaults. Use the
[model notes](references/model-landscape.md) when choosing or comparing models.
Use `scripts/probe_agent_runtime.sh` to confirm model routing before a large dispatch.

For active Claude Code sessions, `claude-agents` reports running and waiting
workers. `claude-quota` shows the account windows. The quota StopFailure hook
waits for reset, then the coordinator resumes each unfinished worker once.
