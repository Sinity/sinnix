---
name: agent-runtime
description: "Run, watch, recover, or clean AgentCTL jobs and retained history: queue state, exact identities, artifacts, and preservation-aware worktree cleanup."
---

# Agent runtime

Pueue owns the queue and concurrency. Systemd owns each running unit.
AgentCTL holds the launch input, attempts, logs, and results. Git owns
checkouts and publication. Beads owns tasks and decisions.

- Use `agentctl project operations <project>` to find declared jobs. Run
  short foreground commands directly. Queue heavy, detached or shared
  work with `agentctl job start --project <checkout> <operation> -- <args>`.
  A project name selects the registered checkout. In a worktree, use its
  path or omit the project to use the enclosing checkout.
- Keep both IDs. The numeric `task_id` selects the queue task. Pass its
  stable string `job_id` with `--job-id` for reads and controls so a reused
  task number cannot redirect them.
- Use `job start --wait` or `job wait --job-id <job_id> <task_id>` once. Exit
  0 means success. Exit 4 means the job did not succeed during the wait.
  A wait timeout leaves the job running or queued. Inspect the failure
  lines and retained `job logs` and `job result` before retrying. In Codex,
  reattach to an active exec session with `write_stdin`.
- If launch acknowledgement is uncertain, recover the original job before
  submitting again. Where a caller passed an idempotency key, reuse it.
  Cancel by both IDs and confirm terminal state before retrying.
- For a delay, read `job get` or `job snapshot` for the job's group,
  dependencies, and occupancy. Estimate waits and runtimes from comparable
  finished jobs in `/realm/state/agentctl/events.jsonl`. For live progress
  across jobs, use one `agentctl events tail --follow --project <project>`
  stream and stop it when done. Read the journal by exact unit and time range.
- Keep the checkout on the tested revision until its jobs finish. Record the
  result and revision with the work. `job clean` removes terminal queue rows
  while retaining their inputs and output. `agentctl worktree clean` checks
  publication, process and job use, edits and retained output before retiring
  a checkout.

Use `agentctl <verb> --help` and the [command reference](../../../../docs/agentctl.md)
for arguments, recovery, and the job record format.
