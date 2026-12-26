---
name: agent-runtime
description: Run, wait for, recover, or clean AgentCTL jobs and worktrees using native job identities and results.
---

# Agent runtime

Pueue owns queue/concurrency; systemd owns the unit; AgentCTL records launch,
attempts, logs and results. Git owns checkout and publication. Interactive
engineering owners use `agentctl start PROJECT NAME --brief 'scope'` under the user's CLI slice. Use
`agentctl job` for their builds and finite operations. A job finishing does
not close a bead or establish delivery.

Use `agentctl project operations <project>` to find declared work. Short
commands run directly; queue heavy/detached/shared work with
`agentctl job start --project <checkout> <operation> -- <args>`. Select the
actual checkout, not an assumed path. Retain task_id and job_id where needed
to identify a job across retries.

For a job that needs a smaller memory budget, add `--unit-limit MemoryMax=2G`
before `--`. The value must fit within the descriptor's ceiling. Jobs never
swap. Launch the workload and children in
the job's service so its accounting covers them. Nested `systemd-run --scope`
moves them out of the job service.

Use `job start --wait` or `job wait --job-id <job_id> <task_id>`. A timed-out
wait does not kill the job. Inspect its native result/log before retrying.
Resolve uncertain launch acknowledgement; reuse the original idempotency key
where applicable. Cancel by identity and check the outcome. For delay use
queue occupancy, native events and journal; do not repeatedly poll completed
records. GitHub event subscriptions are unavailable (403): block on hosted
checks with `gh pr checks N --watch --required` or `gh run watch <run>`,
never a polling loop.

Use `lab` for isolated correctness checks and `exec` for untimed drivers
where declared. Use `measure` only when competing CPU or I/O would invalidate
the result. Move setup, builds and comparisons outside that interval.
Submit ready PRs directly. Let the landing service and Pueue schedule checks.
A transient failure belongs to the service's retry policy. Investigate a
real check failure from the receipt instead of sleeping and resubmitting.

Group affected packages, targets and test filters into one useful check.
Polylogue, Sinex and common `focused` and `compile` operations already take
a verification checkout. For custom compiler settings use, for example,
`agentctl job start --project "$PWD" --snapshot exec -- CARGO_BUILD_JOBS=1 cargo xtask test -p PACKAGE --lib`.
This shares the same two checkouts per project. A third check waits until
one is free. Live `exec` bypasses those checkouts and can start a cold
build. Reserve it for warm local iteration or ignored inputs a snapshot
cannot include. Ordinary scripts need no compiler checkout.
A nearby pass can settle an ordinary feedback decision.
Report its real scope. Preserve the repository's required integration checks.

Put worker worktrees under
`/mnt/nvme-1tb/development/worktree/<name>` (Unix socket paths must stay at
or under 107 bytes). Retire a finished checkout with
`agentctl worktree clean <project> --path <checkout>`; it checks publication,
process/job use and local edits. Always pass `--path`. `job clean` removes
terminal queue rows while retaining result evidence. Temporary scratch follows
its execution lifetime; keep only useful results.

See `agentctl <verb> --help` and
[docs/agentctl.md](../../../../docs/agentctl.md) for arguments and details.
