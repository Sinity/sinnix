---
name: agent-runtime
description: Run, wait for, diagnose, recover, or clean AgentCTL jobs and worktrees. Use when a build, test or check job failed, is waiting or was slow, to rerun exactly what failed, or to read its recorded evidence.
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

## Read the evidence before running again

| Question                                           | Read                                                                                                                                                                                                                                                                                                              |
| -------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Why did job N fail?                                | `agentctl job wait N`. On a finished job it returns at once with the first failure, the devkit run ID, and runtime and peak memory against their medians. If that does not settle it, `cargo xtask why RUN` gives the failed tests or compiler errors with their messages and the command that reruns only those. |
| Is it queued, held or running?                     | `agentctl job get N`, and `agentctl job snapshot` for the reason. `queue` is time in the pool, `waited` is admission (a measurement or a verification checkout), `runtime` is the command. Only `runtime` says anything about the change.                                                                         |
| Did this test fail before, or is it flaky?         | `cargo xtask history first-failing BINARY TEST --all-checkouts` and `history intermittent --all-checkouts`                                                                                                                                                                                                        |
| Which stage took the time, and what ran beside it? | `agentctl devloop profile --task N`, or `profile devkit:RUN` for the stages of one xtask run                                                                                                                                                                                                                      |
| Is it slower than before?                          | `agentctl devloop trend --task N`, or `trend devkit:RUN`. It compares earlier successes with the same arguments. `n: 0` means no comparable run, not no regression, and a duration above p90 is a candidate to check, not a finding.                                                                              |

`agentctl devloop` reads a local index without a queue. Each answer is one
JSON document: `ok`, `rows` or `error`, and the `next`
commands to run. Read `flags` before drawing a conclusion. [Private timings](../../../../docs/agentctl.md#private-development-timings)
explains the fields.

Rerun only what failed, as a job with the arguments `why` printed after
`cargo xtask test`, or by name with the same package and target:
`agentctl job start --project "$PWD" focused --wait -- -p PACKAGE --lib -E 'test(=full::test::name)'`.
For a failed merge check use the `cargo xtask reproduce TASK/JOB` line from
the queue comment.

What these outputs do not say:

- Snapshot jobs (`focused`, `compile`) are recorded under shared
  verification checkouts. Give `why` and `history` the run ID the job
  printed. Without one they answer for the current checkout's last run,
  which can be another agent's.
- `why`, `test --failed RUN` and `--all-checkouts` need a branch that has the
  current shared crates. On an older one use `history failures RUN` and
  `history diagnostics RUN`.
- `cargo` exists only in the development shell: `direnv exec . cargo xtask ...`
  from the checkout. A cold worktree builds xtask first, so read the job
  before reaching for `history`.
- nextest exit status 4 means that no test matched. Check the target first:
  `--lib` leaves out tests in a binary or under `tests/`. Status 101 is a
  build failure, and `history failures` lists no tests for either.
- Exit 137 with a log that just stops is usually the host reclaiming memory,
  not a result. If the verdict does not give the reason,
  `journalctl --user -u sinnix-pressure --since TIME` names the stopped job.
  Then `agentctl job retry N` instead of debugging.
- The compiler cache line counts requests to the shared server, from every
  build on the host. `0 hits, 0 misses` does not mean nothing was compiled:
  incremental builds bypass the server and still show a long `test build`.
  Units restored from a seed are not requests either. The counters cannot
  name the crate that was rebuilt or the reason.

## Checks and checkouts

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
