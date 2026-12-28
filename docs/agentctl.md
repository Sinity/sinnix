# agentctl

## Finding a project

In an interactive Zsh shell, `project` lists the registered IDs. Use
`project sinnix` to enter its home, `project sinnix repo` for source or
`project sinnix analysis` for retained findings. The same commands work
across disks. Missing directories are never created. Scripts should use
`agentctl project path ID home` or select the specific directory directly.

## Independent engineering owners

Use the registered project name in any directory. A specific checkout
path also works for an isolated launch.

```sh
agentctl project list
agentctl project instructions polylogue sinex
agentctl project path polylogue analysis
agentctl start polylogue archive --harness codex --brief 'Unify read paths. Verify and publish.'
agentctl ls
agentctl peek archive
agentctl watch archive
agentctl attach archive
```

`--model` and `--effort` set the model and reasoning effort for that owner
only. Without them the CLI uses its own settings, which can be lower than the
work needs. The levels differ by CLI (`agentctl start --help`), and the CLI
decides whether the model supports the level. The launch result and
`agentctl ls --json` report the requested effort.

In Kitty, Shift+Enter inserts a newline in the attached Claude or Codex
prompt. Enter submits it. The private tmux server negotiates this on attach.
Detach with Ctrl-b then d. The owner runs in its own user service, so
the launching terminal can close immediately after startup. An interactive
launch or a resume without a new brief stays open until you exit its CLI.

For a brief or Beads selection, the owner reports its outcome and ends
the final turn with a separate line `Finished NAME.` using its own name.
The Stop hook checks the native transcript, the session and pane, attached
clients, prompts, Beads claims, active jobs and background work before
asking the CLI to exit. A running `land_queue` in the service pool belongs
to the project and keeps running independently. Queued or paused landings
and finite service jobs still keep the owner open. Listings show `finished`
when the scoped owner signed off, and add the
obstacle when something keeps the pane open, for example `finished, not closed: unsent input`. The
`agentctl-close-finished` timer retries every two minutes, so a cleared
obstacle needs no further turn. Unsent input is never discarded. A project
without a Beads database holds no claims, while a failed lookup keeps the
terminal open. A completed turn whose background shell or job will resume it
shows `waiting for job N` or `waiting: background work`. Other completed
turns show `idle`. A pause, interruption or idle timeout cannot finish
an assignment. A blocked owner records what remains in Beads and releases
its claims before finishing. If a check keeps a session open, inspect it
with `agentctl peek NAME` and attach to continue or exit it. Native history
remains available for resume.

`agentctl agent identify` reports the other live owners of the same project
across checkouts, with claims and session references. Refresh `agentctl ls`
before integration. Use `polylogue session:ORIGIN:UUID send 'message'`
to agree on overlapping edits, handoffs or a combined switch. Check for a
reply when the work depends on it.
`agentctl agent start` and `agentctl agent list` are the long forms.
Use `--bead ID` for one claim. With `--label LABEL` or `--parent ID`,
multiple named owners can claim distinct ready work from the same selection.
Use `--interactive` for a blank terminal, or `--resume ORIGIN:UUID` to
reopen a closed session explicitly. There is no dispatcher or restart loop.
A scoped CLI or gateway launch by ID directs the owner to read
`agentctl project instructions ID`. This reads AGENTS.md from the latest
locally fetched `origin/master` and reports its commit. It takes precedence
over stale startup text. Fetch to refresh the ref. No checkout is moved.
An explicit checkout path or a project without that ref uses the local file.
`project path ID instructions` always locates the physical file. Check nested
guides where you edit.

For a scoped launch, `start` checks the same terminal until it receives
evidence of startup. Claude must record a dated owner brief after submission
within 90 seconds. Codex reports its native session at `agent identify`.
If that happens within ten seconds, `start` returns `started` with the session
reference. Otherwise it returns `starting`. Check `agentctl ls` before acting.
A bare resume is interactive. Add `--brief` to submit a new assignment.
If the CLI is waiting at a trust or permission prompt instead, `start`
fails and names the prompt. agentctl never answers one: attach to decide,
then resume with `--brief`. Every directory is trusted for Claude
(`CLAUDE_CODE_SANDBOXED` in the launcher), so a trust prompt means a
release stopped reading it. `ls` shows each owner's state: `starting`,
`started` (Claude recorded the brief), `working` (it ran
`agentctl agent identify`), `interactive`, `waiting at trust prompt` or
`waiting at permission prompt`, `waiting at choice prompt` (a dialog with
numbered options), `idle: brief not received` (a Claude owner
without its brief after two minutes), or `not identified`.

For owners waiting on AgentCTL, the listing identifies the latest blocking
command and, for numbered jobs, the queue phase or admission reason. One
listing shares a process tree and a single lookup of those task IDs. A
missing queue reading leaves the observed wait visible. Retirement always
rechecks the live process tree.

Codex owners run with `--no-daemon` to keep each owner's shell identity.
Polylogue mail reaches them at a context-accepting hook. A prepared message
cannot wake an idle owner on the shared app-server. Check delivery before
relying on a handoff. For long turns whose start has left the 4 MiB transcript
window, a turn-bound command, reasoning or assistant item shows activity.
Token counts alone leave the state unknown.

For an active Codex owner, `reconnecting` means the pane shows the network
wait indicator and both the turn timer and the gap since recorded progress
are at least five minutes. This estimates a stall, not the exact duration
of the outage. Noctalia flags the owner for attention. The next reading
clears the alert when the indicator disappears or progress resumes.
Neither tool interrupts the owner.

The `last` column gives the age of the exact owner transcript. A dash means
that no timestamp was available. The claims column reads in-progress work
from Beads and displays `?` if that read fails. A Stop event for the owner
with remaining claims alerts the launching session, or the desktop when
unreachable. Child turns cannot trigger that alert. Launchers disable Git,
GitHub and pip prompts and set Git and sudo askpass to /bin/false. Trust
and permission prompts still require the operator.

Nix installs Bash and Zsh completions. For an existing interactive shell,
run `source <(agentctl completion zsh)` or `source <(agentctl completion bash)`.
Tables highlight headings on terminals. Use `NO_COLOR=1` for plain output
or `--json` for structured responses. Text fits the terminal width (or an
explicit `COLUMNS`): prose wraps on aligned lines, and exact references such
as sessions, checkouts and job directories move whole onto labelled lines
under their row. Piped text keeps one row per line. `agentctl owners` reports ownership
of disk space. Use `agentctl ls` for engineering terminals.

## Build receipts

For a Rust operation declaring `artifact = "rust-binary"`, `source = "snapshot"`
and `result = "json"`, use
`agentctl job start PROJECT build -- --bin NAME` and
`agentctl job wait TASK --result --json`. The default is release. For a
profiling binary add `--profile profiling`. Select a single executable.
AgentCTL passes Cargo's JSON diagnostics option through the declared
command, enables frame pointers, and keeps the reported executable in the
attempt directory. The JSON result includes the source snapshot tree,
`rustc -Vv` toolchain, flags, path and SHA-256 digest. Require a successful
snapshot-bound attempt and verify the digest before using the binary.

## Local merge checks

For Polylogue, Sinex and their common repository, devkit-land calls
`agentctl gate check --project CHECKOUT --commit FULL_SHA --base TIP --json`.
Use a registered project ID or a linked checkout. The proposal may be an
unreferenced commit. Submit ready heads without arranging time slots.
The landing services can enqueue checks concurrently. One `gate_check` runs at
a time across the three repositories, through the [compile turn](#compile-turn).
Checks have peaked at 7.5 to 10.5 GiB, so two would use over half of the 31 GiB
workstation. The queue itself holds no turn while it polls. Whoever sets a pull
request ready for a queue that someone else runs must not hold the turn while
waiting for its check. The pool is not disposable, so pressure relief and F9 never fail a queue by killing its check.
The check clones into fresh job scratch,
checks out that commit detached, verifies its tree and lock, and runs the
locked xtask check in `nix develop` with lock updates disabled and a fresh
target directory. The locked shell can reuse compiler outputs through
the host's shared sccache. A caller cannot select a wrapper, seed or target.

Merge checks also start with a private reflink of external Cargo dependencies
from one successful first-pass merge check of the same project. The host
selector exports only dependency units from the locked build. Workspace
outputs, incremental state and test reports stay behind. The per-project
seed under the user Cargo cache serves every commit with the same development
shell derivation and Cargo configuration, which hold what Cargo cannot see:
compiler, C libraries, tools and variables. The selector copies only packages
that the seed's Cargo.lock and the commit's pin alike, by registry checksum or
Git commit, together with all their dependencies; a local package never
qualifies. Cargo still checks freshness.
Another shell or a failed copy starts cold. A passed check replaces the seed
with what it restored and what it built, so checks of different crates add to
it. Units built for other features stay in it until the shell changes. No check builds
in the seed, and checks without a base always start with an empty target.

The job log reports checkout and restore, locked shell and Cargo execution,
and final verification and publication separately. Cargo's first Finished
line measures xtask bootstrap. A fresh Cargo unit needs no compiler request,
so zero sccache hits alone says little about dependency reuse.
The result's `dependencies` says how many units were restored and saved, or why
the check started cold.

The landing queue can span host switches. Its development shell leaves
`agentctl` on the active system path when the package wrapper would otherwise
pin its own copy. A switch updates the driver for the next gate. Jobs already
queued keep their original commands and checked commits.

With `--base` this is the merge check: the base resolves to the merge base
of the commit and the base, and the check runs with `DEVKIT_TEST_BASE` set
to it, so each test step runs only the tests the change can affect, and
with one nextest retry. When only tests failed, `cargo xtask test` runs again
in the same built snapshot with `DEVKIT_TEST_RERUN` naming the first run's
JUnit reports, so only those tests run, without the load of the full
selection. Tests that pass there are listed in the receipt as `passed_alone`.
What still fails runs the same way at the merge base, and a test that fails
there too is listed as `preexisting`. The check succeeds when no failed test
is left. Without `--base` the check is the whole suite. Products that run nested flake checks pin Nix in the shell.
The host PATH is excluded. The working copy contributes no changes. The driver
rechecks the source after execution. This is for trusted local development
repositories. A clean checkout does not sandbox arbitrary third-party code.

Only a matching successful unit and check result can produce a receipt.
The host creates an Ed25519 key under its private AgentCTL state directory
(`signing/`, hidden from the check unit). The SSH signature uses namespace
`agentctl-committed-check-v2` over sorted compact JSON excluding `signature`,
`digest` and `verified`. The digest is SHA-256 of those same bytes. Receipts
(one per merge base, or `full`) and per-job JUnit directories live under
`gates/PROJECT/COMMIT/` there.
Neither the key nor reports belong in a checkout or PR.

Exit zero requires a verified signature for the exact project, commit, tree
and flake lock. Only devkit-land publishes the required `local-check` status.
A saved success is verified again on reuse. A completed failure is also
returned for that commit until an explicit `--fresh` request. An incomplete
attempt can run again. Exit 4 reports an unsigned failure or incomplete run.
Use `job logs TASK_ID --job-id JOB_ID` and `junit_path`
for attribution when available. `job get TASK --json` exposes `gate_commit`
and `gate_base` for reproduction even if the original checkout has moved.

The hourly `ci-failures` user timer reads the newest completed scheduled or
push run of each default-branch workflow of these repositories. A failure
opens a Beads issue in the product's store (external reference
`ci:OWNER/REPO/FILE`, label `ci-master`) or notes the run on the open one;
a later pass closes it.

## Finite jobs

`agentctl` runs declared project operations as queued jobs, reads their
retained results, and retires completed checkouts. It is an in-process CLI with
no daemon and keeps no copy of another owner's state.
External tools own the state it reads and writes:

| Owner   | Owns                                                       | Read through                       |
| ------- | ---------------------------------------------------------- | ---------------------------------- |
| pueue   | the queue, its groups (pools), processes, terminal results | `pueue status --json`, `pueue log` |
| Git     | worktree registry and removal                              | `git worktree list --porcelain`    |
| GitHub  | PRs, review, required checks, merge                        | `gh`                               |
| Beads   | tasks and claims                                           | `bd ... --json`                    |
| systemd | each job's unit, and the timers that start operations      | `systemctl --user`                 |

agentctl itself owns the project descriptors (`.agentctl/project.toml`), each
job's launch input and result artifacts, and the `view` screen.

Within the Python package, `job_queries` owns job reads, selected attempts,
masked byte pages and waiting. `launch` owns job creation and controls;
`artifacts` owns attempt directories. Both the CLI and gateway use these shared
functions. Waiting never cancels a job; queue cleanup keeps its input and output.

## Verbs

| Verb                                                                                                                            | Does                                                                                                                                                                                                                                                                                                 |
| ------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `project list \| get [p] \| operations [p]`                                                                                     | the configured descriptors                                                                                                                                                                                                                                                                           |
| `job start [p] <op> [--workspace P] [--wait] [--if-idle] [--fresh] [--turn] [--priority N] [--unit-limit NAME=SIZE] [-- args…]` | queue an operation in its pool, label `<p>:<op>`; `--if-idle` skips it while the same label is queued or running; `--fresh` runs a cached operation even when a matching job exists; `--priority` (-100 to 100, default 0) sets this job's pueue priority: within its pool a higher one starts first |
| `owners [--unowned] [--sizes]`                                                                                                  | each entry under `/mnt/nvme-1tb/development/scratch`, the worktree roots and the compiler cache with the owner that will remove it (job, session, worktree, process, the devshell sweeper), marking those with none; it deletes nothing                                                              |
| `job list [--project p] [--active] [--all]`                                                                                     | job rows, newest first (40 unless `--all`)                                                                                                                                                                                                                                                           |
| `job snapshot [--limit N]`                                                                                                      | group state and counts plus bounded job rows, unfinished first                                                                                                                                                                                                                                       |
| `job get \| logs \| result \| cancel \| retry \| wait <id>`                                                                     | one job by pueue task ID, with optional `--job-id` checked against that row; `--attempt` selects a retry; `logs`/`result` page with `--offset`/`--limit`                                                                                                                                             |
| `job clean <id> \| --all-terminal`                                                                                              | remove terminal entries; `--all-terminal` removes only jobs finished more than 24 hours ago; `--archive-records` then archives old records                                                                                                                                                           |
| `worktree clean [p] (--path P \| --all) [--checkout-only] [--idle-days N]`                                                      | retire published worktrees, or release explicit checkouts and their caches while keeping their branches                                                                                                                                                                                              |
| `worktree build-output [--root D] [--expire-idle-days N] [--apply]`                                                             | what each checkout's build output occupies and when it was last used; `--expire-idle-days N` removes it for checkouts that are not live (a dry run without `--apply`)                                                                                                                                |
| `view [p]`                                                                                                                      | queue groups, recent failures, active jobs and ready tasks                                                                                                                                                                                                                                           |
| `events tail [--lines N] [--follow] [--project p]`                                                                              | the event log (`/realm/state/agentctl/events.jsonl`)                                                                                                                                                                                                                                                 |
| `pools apply`                                                                                                                   | write the declared pool widths into the running pueued                                                                                                                                                                                                                                               |

Both wait forms print at most four progress observations, including pressure,
current memory and elapsed time against this operation's median. The last
line on stderr gives the verdict, first reported failure, queue time,
runtime and peak against prior successful attempts. The log command selects
the same attempt. JSON on stdout remains suitable for callers.

`job start --wait --wait-seconds N` and `job wait --timeout-seconds N` bound
only the caller's wait. On this host the default is to wait for completion.
If an explicit wait expires while the job is still observable and unfinished,
the wait reports `wait_timed_out` and exits 4. If Pueue fails to observe
completion, both commands report the error and exit 3 unless a follow-up
read establishes a terminal outcome for the selected job or attempt.
When the waited job ends without success, both print its failure lines (nextest
verdicts, compiler errors, panics with their message, refusals and the
`recorded as run N` history pointer) and the log's last lines to stderr.

`job wait TASK --job-id JOB --attempt N` selects a specific allocated
invocation. Its terminal result comes from that attempt's retained receipt or
confirmed cancellation, even if the queue has been retried or cleaned. If the
attempt has no terminal evidence and the queue no longer runs it, the wait
refuses. A job wait that already observed an allocation also keeps that
attempt if a retry starts before the final read.

`agentctl job wait TASK --job-id JOB --attempt N --result --json` adds the
same first 64 KiB result page as `job result` to the terminal observation.
It reads the observed attempt's files directly. A wait expiry returns only
the unfinished job observation. The exit code still describes the wait and
the job's execution. For a JSON report, require a successful job,
`page.complete`, and `value_format: "json"`, then validate `value` against the
report schema. `value_format` is `text` for a complete raw value and `null`
when the result is missing or the page is partial. Plain
`job wait --result` prints the job summary and the complete result text when
it fits in ten lines. For larger results it gives the command to read them.

Job details, paged logs and results use the same attempt observation. The
queue can report an active generation before an allocation can be associated
with it. In that case the observation has attempt 0 and no output. Select
an older attempt explicitly when reading its retained output.
Use `agentctl job logs TASK --offset -4096` to read the last 4 KiB directly.
For logs and results, negative offsets count from the observed end, clamped
at the beginning. Returned byte positions are absolute. A smaller `--limit`
still bounds the page.
Plain `job logs` writes the page text to stdout and reports an unavailable log
or a command for the next page on stderr. Plain `job result` prints a complete
value when it fits in one page. If the selected result page is partial, it
exits with status 1 and prints a command to read the page with `--json` on
stderr. Use `page.next_offset` with the same `--job-id` and `--attempt` to
continue. A page holds `text` and ends between characters. Add `--base64` to
get the exact bytes in `base64` instead, for output that is not UTF-8.

For developer verification history, run `cargo xtask history runs` from
the product checkout. Devkit records the run, and AgentCTL records the
execution attempt. Use `agentctl job get TASK --job-id JOB --attempt N` to
inspect a specific attempt.

The project is `--project`, a leading positional naming a project or checkout
path, or the checkout around the working directory. Inside a checkout,
AgentCTL uses its nearest descriptor. A project named by id from inside
another checkout of it (a worktree) means that checkout, not the registered
root; to run on the registered root from a worktree, pass its path. For work
outside a checkout, pass a registered project or the checkout you want.
`agentctl project list` shows the registered projects. `job start` prints
first, on stderr, the operation, the checkout it runs in and that checkout's
revision.

A named project selects the descriptor in its registered project root.
`--workspace CHECKOUT` changes only the execution working directory; it does
not select the checkout's descriptor or its operation limits. To use the
checkout's descriptor explicitly, pass its path as the project:
`agentctl job start --project CHECKOUT check --workspace CHECKOUT`.
The same registry resolution, descriptor trust and checkout policies apply.

Reads print tables (local time, with an age column); `--json` prints the
document. Writes print JSON on stdout and a summary line on stderr. Exit status:
0 done; 1 refused or failed; 2 usage; 3 a driven tool failed; 4 the waited job
did not succeed.

For Sinnix's default check, explicit build bounds follow the operation separator:
`agentctl job start sinnix check --workspace <checkout> -- --max-jobs 1 --cores 2`.
Both values are positive integers. Omitted values keep Nix defaults;
`--no-build` evaluates the same complete default target set without building.
Discovery retains its recycled evaluator workers; the explicit bounds apply to
the subsequent Nix build.

## Jobs

`project operations` and `project get` show the host pool and projected
resource bounds. The selected checkout supplies commands and arguments.
The runner calculates limits from recorded attempts when the job runs.

`job get` reports the selected job and its group's running and waiting jobs.
Queued order follows pueue priority (highest first), then task ID, among jobs
whose dependencies are satisfied. Paused groups, paused tasks and operator
stashes have distinct reasons.

### Announced operations

An operation declared `announce = true` changes the live machine (Sinnix
declares it on `switch` and `boot`). The queue already runs such jobs one at a
time; the declaration adds visibility at the moment of asking. `job start`
records the commit the checkout stands on, and when other announced jobs are
queued or running it prints one line per job on stderr (label, task, phase,
since when, the calling session and its commit) and returns them as
`announced_ahead`. The new job is queued as usual.

A job has two IDs: pueue's numeric `task_id` and agentctl's string `job_id`.
Every job verb selects the numeric ID. An optional `--job-id` must match the
same row; a mismatch is refused. Agentctl does not search for another row.
Hourly queue cleanup keeps tasks that finished within the last 24 hours,
including the newest IDs. After a task has been removed, its saved input and
output remain readable with its original numeric ID and `--job-id`.

`job start` writes a private launch input
(`$XDG_STATE_HOME/agentctl/inputs/<job-id>.json`, mode 0600) with the argv, the
resolved environment, working directory, timeout, result kind and artifact
paths. It then runs `pueue add` with the command `agentctl-run <input>`.
`pueue add` runs with a scrubbed environment because pueue stores the adding
client's environment world-readably. The real environment rides in the launch
input. The stored `PATH` is cut to the entries that provide `agentctl-run` or
`sh`, because pueue rewrites its whole state file, with every retained row,
when a job is added, starts and ends. Status reads do not write it. Launch summaries and `job get` show the retained `descriptor_path`,
`project_root` (the descriptor root), `working_directory` (the workspace), and
`timeout_seconds`. Human output labels all four; JSON includes the same fields.
Historical inputs lacking a field do not reconstruct it from today's descriptor.
The selected launch's invocation arguments and environment are kept in its
private input. The existing queue view separately describes unfinished jobs
in the pool.

The launch input also records when the job was enqueued and, when the
launching process can say, who started it: `caller.harness` and
`caller.session` from the agent session variable (`CLAUDE_CODE_SESSION_ID`,
`CODEX_THREAD_ID`) and `caller.principal` from `AGENTCTL_PRINCIPAL`. Both ride on the job's `queue-task` events. `job snapshot`
shows them on unfinished rows with the command and checkout, and gives each
queued row a `wait` reason: `group-paused`, `dependencies`, `pool-full` (with
the jobs holding the pool), `priority-order` or `ready`.

A wrapper can occupy a running pool slot while its command is still
`waiting`. Job views give the admission reason in `waiting_for`, with elapsed
time measured from wrapper start. The corresponding queue entry carries
`admission_wait` and `seconds`. Only a live exclusive lock holder identifies
a measurement by task number. During a drain or with an older wrapper, the
wait can be known without a holder number. A queued shell launch alone
does not establish that an owner has started.

`job start --idempotency-key` binds a caller's request to one launch:
a replay reuses the accepted launch, and an unprovable submission raises
instead of resubmitting.

`agentctl-run` passes the recorded arguments literally, including dollar
signs and empty strings. Only a command that invokes a shell gets shell
expansion. The runner uses a transient unit
`agentctl-<group>-<stem>-<digest>.service` in `agent-ctl-<group>.slice`
(`ExitType=main`, `KillMode=control-group`, `RuntimeMaxSec=<timeout>`). The
job ends when its command exits. The wrapper then reads the unit's status and
stops the unit and any processes the command left behind. Before launch, it checks
for a service left by a previous attempt and stops it when present. The wrapper
releases scratch after the unit's stop is confirmed. Systemd owns the queued
execution deadline. The wrapper waits for a terminal or missing-unit observation
and follows systemd pending and stop-grace states. Temporary
property-query failures retain ownership and do not end the
command; cancellation remains available outside the allocation lock. Bare
foreground commands still enforce their own declared execution timeout.
The unit environment carries `AGENTCTL_JOB_ID`, the project,
operation, `AGENTCTL_CHECKOUT_ID` and `AGENTCTL_CHECKOUT_HEAD`.
The same authoritative job identity is exported through the runner-neutral
`DEVKIT_JOB_RUNNER=agentctl` and `DEVKIT_JOB_ID` interfaces for product tooling.

The wrapper is a child of pueued and stays in `pueued.service` in
`app.slice`. Pressure relief targets disposable commands directly.
The wrapper can record
the job's outcome and the daemon can keep serving the queue
([resource control](resource-control.md)). The job unit writes stdout and
stderr directly to the attempt's files. The wrapper masks secret values
in place, reading 1 MiB at a time and keeping enough overlap to match
across blocks. A command queued with a bare `pueue add` runs in
`pueued.service` too. An agent CLI started that way moves itself to
`agent-cli.slice`.

Each invocation gets `jobs/<ref>.attempts/<n>/`:

- `output.log`: diagnostics, plus all output for `exit` jobs.
- `output.result`: stdout alone, for `json` and `pytest` jobs.
- `output.outcome`: how the invocation ended, with the unit's
  `memory_peak_mib` when systemd reported it.

`jobs/<ref>.log`, `.result` and `.outcome` are links to the latest attempt.
Jobs from before attempt directories existed keep their plain files as
attempt 1. A retry never overwrites an earlier attempt.

| Outcome         | Exit | Meaning                                                                |
| --------------- | ---- | ---------------------------------------------------------------------- |
| `success`       | 0    | the command exited 0                                                   |
| `failed`        | n    | the command's exit status                                              |
| `timeout`       | 124  | `RuntimeMaxSec` expired                                                |
| `cancelled`     | 130  | the job was cancelled                                                  |
| `vanished`      | 126  | the unit's terminal status or stop could not be confirmed              |
| (refused)       | 125  | refused before starting (vanished workdir, unresolvable command)       |
| `out-of-memory` | 121  | the kernel killed the unit (`Result=oom-kill`)                         |
| `incomplete`    | 122  | the command exited 0, but a declared assignment has no finished result |

A unit stopped from outside the job (`systemctl stop` by anyone but
`job cancel`) never counts as success. Systemd collects such a unit at once,
so the job usually ends `vanished`; when the wrapper reads the stopped unit
first, the job is `failed` with the command's status, or 1 if the command
exited 0 on the stop, and the record's `reason` says so.

An `out-of-memory` job records a kernel kill; the log ends with `killed: out of memory (docs/resource-control.md)`.
The kernel log (`journalctl -k`) names a cgroup limit in `oom_memcg=`
when one applies. Job units carry `OOMPolicy=kill` and `OOMScoreAdjust=800`.
F9 and the pressure service can each stop one eligible cgroup per decision. These
terminations appear as signal failures. Check the user journal for
`sinnix-pressure.service` ([resource control](resource-control.md)).

Terminal outcomes publish retained records and finish events for the event feed. They do not send phone notifications. Producers that require
operator action use explicit alarm paths.

`job cancel` writes the cancellation request and stops the job's exact
systemd unit before changing the queue task. Startup and cancellation use the
same attempt lock, so a cancellation cannot pass an in-progress unit start.
A queued task is removed. For a running task, the wrapper gets time to save its
outcome and output before pueue kills it if necessary. A failed unit stop is
reported and leaves the queue task in place. No process or cgroup scan runs.
`--actor` and `--reason` are saved with the request. `--expected-attempt <n>`
refuses if a different attempt has started. A retry uses `pueue restart` on the
same task; its previous output stays in the previous attempt directory.

The runner stops a previous unit with the same job name before creating
scratch or starting the new command. Other job units are left to pueue's group
widths. `job wait` observes completion; an expired wait exits 4 without
cancelling the job.
If a queue task ends before the runner allocates an attempt, cleaning it
retains the final queue outcome. If the runner allocated an attempt but
published no outcome, cleaning retains the queue's end of that attempt, bound
to its number and marked `terminal_evidence: "queue"` (the wrapper ended; the
command's completion is unconfirmed). Any preceding run's result is still
available by its attempt number. Cleanup can retain the queue identity
before the submitting client receives its acknowledgement.

Cached operations keep Git observations from the start and end of execution.
A successful cached result is reused only when both show the requested clean
tree and the saved environment matches the completed invocation. A failed
restart supersedes the earlier success for automatic reuse, including after
its queue entry is cleaned. Operations with `cache = "none"` omit those
endpoint records. Checkout root and HEAD still reach the command's
environment.

`job start --snapshot`, or `source = "snapshot"` on an operation, runs the
command on the working copy as it was at submission, so workers can keep
editing the shared checkout while it is checked. The working copy (HEAD's
tree, or with uncommitted changes the tree of every tracked and untracked
nonignored file) is recorded as a commit object parented on HEAD; the
caller's checkout, index and refs stay untouched. The runner checks that
commit out in a locked, detached worktree `<worktree root>/<project>-verify-<slot>`
(two slots per project, each held by one job from admission to its end) and
runs the command in the same subdirectory there. A job takes a slot only after
any measurement wait, and that wait counts as admission
in its verdict. A free checkout with the requested Git tree is preferred,
then an existing one whose Cargo.lock names the same Git commits, so branches
on two pins do not rebuild each other's shared crates. The writer's path
settles ties. A busy
slot never blocks a free one. The runner still checks out and verifies the
requested commit under lock. Ignored files such as build output
stay between jobs, so compiler caches keyed by the checkout path are reused.
An interrupted `link-common` is an exception. A killed job cannot unlink, so
before reusing a verification checkout the runner removes the Cargo patch and
its locks there, along with any changed or untracked file, and the job's log
names what it removed. The snapshot supplies the tracked locks. The writer's
checkout and its local overrides stay untouched.
The outcome (`success`, `failed`, `cancelled`) and the binding are separate:
`execution_receipt.binding` is `snapshot` when both observations show the
snapshot's clean tree, `changed` when the command itself changed it. A cached
operation keys a snapshot by its exact tree even when the origin checkout is
dirty. `worktree clean` leaves verification checkouts in place because they
are locked; `git worktree remove --force` twice retires one.

Launch inputs may set `unit_properties`, limited to resource limits
(`MemoryMax`, `MemoryHigh`, `MemoryZSwapMax`, `TasksMax`, `CPUWeight`,
`IOWeight`, `IOReadBandwidthMax`, `IOWriteBandwidthMax`) and path access
(`ReadOnlyPaths`, `ReadWritePaths`, `InaccessiblePaths`). By default the kernel
can swap cold pages of idle jobs. A finite `MemoryMax` always implies
`MemorySwapMax=0`, keeping the whole job within its stated limit.
An operation or invocation may also request `MemorySwapMax=0` on its own.

Use `job start --unit-limit` to add or tighten `MemoryMax` for one
invocation. Pass each setting once, before `--`. Sizes are finite integer
bytes with an optional binary suffix (`K`, `M`, `G`, `T`, `P`, `E`).
`MemoryMax` must be positive. Only zero is accepted for `MemorySwapMax`.
AgentCTL rejects values above a descriptor ceiling. Put the workload and its
children in the job's service by launching them normally from the declared
command. A nested `systemd-run --scope` moves work out of that service.

```sh
agentctl job start --project "$checkout" --unit-limit MemoryMax=2G lint
```

The limits are saved in the launch input and apply on retry. Cache matches
and idempotency keys include the requested limits by byte count.

Size a hard limit from comparable builds of the same target. Even one Cargo
worker can exceed several GiB compiling a test binary. A peak at the limit
includes reclaimable pages and cannot tell you how much more a failed build
needed. Avoid tightening limits just to reduce contention.

The attempt outcome records `cpu_usage_nsec`, `io_read_bytes` and
`io_write_bytes` when systemd supplies them at command completion. Read these
before drawing conclusions from the journal's final unit summary, which can
cover only scratch cleanup. The counters exclude work done by other units,
including the shared compiler cache and Nix daemon.

For Antigravity, run `agy` from the intended checkout and sign in with
Google if prompted. Use `agy models` to see which Neon variants are
available to that account. To queue a headless Neon run from Sinnix:

```sh
agentctl job start sinnix agy -- 'Review the last commit in this checkout.'
```

AgentCTL retains the streamed JSON output and diagnostics with the job.

### Hosted work

`agentctl cloud` submits a task to the signed-in Codex or Claude CLI and
keeps a private receipt of it. Start it as the declared Sinnix operation, so
that the stream stays in the job log after you disconnect. The gateway can
use the same operation with `operations.run`.

```sh
agentctl cloud status                       # installed CLIs and logins
agentctl cloud codex polylogue --dry-run    # routing; contacts no provider
agentctl job start sinnix cloud -- codex polylogue --effort high --brief 'Check the parser and push the focused fix' --result-branch codex/parser
agentctl job start sinnix cloud -- claude sinex --brief 'Review the latest changes'
agentctl cloud list
agentctl cloud show session_01AbC           # what was recorded
agentctl cloud check cloud-…                # look at the result branch now
agentctl cloud result polylogue codex/parser
agentctl cloud track session_01AbC claude/parser --head FULL_OID
agentctl cloud observe codex THREAD_UUID    # ask the provider's client now
agentctl cloud adopt codex THREAD_UUID polylogue --result-branch codex/parser
```

Project IDs resolve from the project registry. An explicit checkout path
also works. Use a GitHub origin and push the intended base before launch.
The prompt names the repository. This does not synchronize a dirty local
tree or provision a missing GitHub connection. The provider controls
workspace creation, access and billing. Keep secrets out of job arguments.

Claude can also send data of yours with a task. Each launch turns that off
unless it asks for it, whatever was chosen earlier on this machine.
`--send-settings` allows your `CLAUDE.md`, rules, output styles, preferences
and permission rules. `--send-repository` allows an upload of local Git data
when Claude's GitHub app cannot clone the repository. Without it Claude asks,
nobody answers and the launch times out. The receipt records both under
`allowed`. The brief and the options you pass are always sent.

`--model` and `--effort` pass through to the CLI. Codex accepts a saved
environment ID with `--env`. Claude's CLI accepts a self-hosted pool ID
(`ccpool_…`) there. Pick a named Anthropic-hosted environment on the web.
Without an ID the provider chooses. Polylogue and Sinex share the
`polylogue-sinex-common` checkout and its `dev/cloud` setup.

The two clients differ in what they let AgentCTL observe:

- `claude --cloud TASK` creates a session only from an interactive terminal
  and returns once it exists. AgentCTL gives it a pseudo-terminal and reads
  the session from its `View:` and `Resume with:` lines. It types nothing, so
  a question from the client (a login, an upload consent) waits until the
  client is stopped after ten minutes. The question is in the job log. Answer
  it once in your own terminal. The later turn is never observed.
- `codex exec --cloud --json` streams the thread ID and turn events until the
  turn ends. Its connection can drop while the remote turn continues. The
  flag needs a recent CLI: 0.180.0 has it and 0.162.1 does not. A launch
  through a CLI without `--cloud` is refused before anything is sent.

#### Receipts

A launch prints its receipt as JSON on stdout. The client's own output goes to
stderr. Receipts are files in `~/.local/state/agentctl/cloud`, readable only by
you. They hold identities, states and times, and a digest of the request. They
never hold the brief, the client's output or the session title. `list`
and `show` read them without network access, and `show` finds one by receipt
ID, session ID, session URL or job ID. With `--json` the fields are:

| Field                   | Values                                                                                                                                                                          |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `submission`            | `submitting`; `submitted`: the client named a session; `rejected`: the client did not start or refused its command line; `uncertain`: the provider may or may not have the task |
| `turn.state`            | `running`, `completed` or `failed` from a Codex turn event; `disconnected`: the stream ended before one; `unobserved`: no turn event was seen, as always with Claude            |
| `client.outcome`        | `exited`, `released` (stopped after it had submitted), `timeout`, `cancelled`, `failed` (its output could not be read), `lost` (the launcher died)                              |
| `launcher`              | whether a local launcher follows the submission right now                                                                                                                       |
| `base`                  | branch and commit of the checkout, and GitHub's tip of that branch, at launch                                                                                                   |
| `delivery`, `delivered` | the last look at the result branch, and the last one that found a new tip                                                                                                       |
| `native`                | the provider's own commands to open the session or send it a message                                                                                                            |

Everything here is what the local client reported at that time. The current
state of the remote session is not part of it. `check` returns the receipt
under `recorded` and what it finds now under `live`. It reads the result branch
from GitHub, also after the checkout is gone, and saves that look in the
receipt. A new tip needs review. An unchanged or missing tip can mean that work
is still running. With `--result-branch` the brief requests a push there.
`cloud result` reads any exact remote ref without a receipt or fetching objects.

A launch exits 0 when Claude submitted the task or the Codex turn completed.
It exits 3 otherwise, and the receipt says what is known. Cancelling the
job stops only the local client. To continue or steer a session, run a
command from `native` yourself. AgentCTL never does. Claude's JSON answer to
`send` acknowledges that the message was queued, not that it was handled.

`cloud track` names the result branch of a receipt that has none, once. Claude,
for example, names its branch after the submission. Pass the branch's full
commit ID, as `cloud result` prints it. The branch must exist in the receipt's
repository at that commit, before and after the receipt is locked. The commit
becomes `result_before` and the time `result_tracked_at`, so `check` reports
only later changes. That the session owns the branch is your statement. The
request, submission and turn stay as recorded, and a repeated `--key` still
returns the receipt. The same branch again changes nothing and needs no
`--head`. Another branch or starting commit is refused, and so is a receipt
without a session or with a running launcher.

`cloud observe` asks for the state of one session through the provider's own
client, once, and prints the reader's evidence without keeping it. It exits 1
when the state is unavailable, and also in an AgentCTL without the
`cloud_observe` reader.

`cloud adopt` keeps a receipt for a session that was started elsewhere. It has
`kind: adopted` and `submission: external`, and no base, job or client, because
AgentCTL saw none of them. The project is your statement, not something the
provider confirmed. Adoption does not contact the provider. A result branch
counts as changed from its tip at adoption. A session that already has a
receipt keeps it. AgentCTL's own launches have `kind: submission`.

#### No second submission

The receipt is on disk before the client starts, and an uncertain submission is
never repeated. A retry of the same job finds the receipt of the first attempt
and returns it with `reused: true`. `--key KEY` gives the same protection to
separate launches: a repeat with that key returns the receipt, or joins it while
the first launcher still runs, and a different task under the key is refused.
A direct launch with no key is always a new submission.
Only a `rejected` submission runs again. For an `uncertain` one, look for the
session at the provider first. To submit it again anyway, start a new job or use
another key. `job start --idempotency-key` is the earlier guard against queueing
the job twice. The non-disposable agent pool keeps these clients outside the
compile turn.

### Remote control

ChatGPT Desktop (`app-chatgpt.service`) owns this workstation's Codex
connection. Keep one owner per installation. A second
`codex remote-control start` can report HTTP 409 while Desktop is online.
Pair or disconnect in Desktop's remote settings. A running local CLI
daemon alone establishes neither a phone pairing nor a live connection.

Claude interactive sessions use their normal MCP profile and auto-connect
preference. The standalone `claude remote-control` bridge accepts its own
flags after the verb. Both that bridge and a leading `claude --cloud` use
the native argument list. The separate web connectors reach the
[authenticated workstation gateway](agent-gateway.md). Hosted jobs do
not inherit the workstation's local MCP processes or credentials.

### Codex workers

The `codex` operation launches one fresh [non-interactive Codex turn](https://developers.openai.com/codex/noninteractive)
in the selected checkout. Supply task-specific context in the prompt file.
The launcher sets [`memories.use_memories=false`](https://developers.openai.com/codex/config-reference)
for this invocation to skip the personal Codex memory prefix. It loads the
normal user and checkout instructions, hooks, command rules and tools.
Codex handles request retries within the same invocation.

Use absolute paths and a private output directory per worker.

```sh
agentctl job start --project "$checkout" --json codex -- "$effort" "$prompt" "$schema" "$out" "$model"
agentctl job logs "$task" --offset -4096
agentctl job wait "$task"
```

The job log reports launch, first action, capacity and reconnect notices,
terminal status and token totals when available. The private directory
keeps the raw `events.jsonl` and `stderr.log` across attempts. Starting a
new attempt there clears `final.md`. Read it after the job succeeds, when
Codex has both completed the turn and exited successfully.

### Reboot recovery

Desktop restore records the task ID, job ID and start timestamp of running
or paused jobs. After boot it reports jobs whose old attempt was killed or
whose queue record disappeared. Queued work resumes through pueue itself.

Set `retry_after_reboot = true` on operations that can repeat their work
after an interruption. The default is false. AgentCTL saves the declaration
with the launch. When restoring a killed task it checks the captured start
timestamp and the current descriptor before restarting the task in place.
An explicit cancellation, a recorded success, a missing checkout, or an
environment that needs fresh secret values rules out automatic retry.
Launches from before the declaration was recorded are reported for manual
review. The normal `job retry` command still accepts an explicit operator retry.

### Assignments

A job that hands work to several workers (a supervisor agent and its
subagents, a script and its children) can declare the work up front:
`job start --assignments FILE` takes a JSON array of distinct assignment ids
and stores it in the launch input, so every attempt of the job expects the same
set. The runner keeps one directory per job beside its attempt directories,
`jobs/<ref>.attempts/assignments/`, outside the scratch, and exports it as
`AGENTCTL_ASSIGNMENTS`. Each worker records its own assignment the moment it
finishes, from anywhere inside the job:

```sh
agentctl assignment done ID --result result.json   # or --result - for stdin
agentctl assignment failed ID --reason 'input file missing'
agentctl assignment pending                         # ids with no finished result
agentctl assignment result ID
```

A finished result is never replaced; a second `done` for the same id is
refused. `failed` records why an assignment did not finish, and a later `done`
supersedes it. After the command's unit has ended and been stopped, so that no
process of the job can still record anything, the runner reconciles every
expected id as done, failed with its reason, or missing, and writes that into
the outcome as `assignments`. A command that exited 0 with any assignment not
done is recorded `incomplete` (exit 122): a parent cannot exit as a success
while work is missing, and the record does not depend on the parent living long
enough to write it. Other outcomes keep their name and carry the same record.
`job retry` runs a new attempt from the same input; the command asks
`agentctl assignment pending` and does only what is missing, and finished
results stay where they were written.

Claude Code in print mode stops its background tasks (workflows, background
agents) a fixed time after the last turn and still exits 0. The Claude wrapper
sets `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0` inside an agentctl job, unless the
caller set it. The unit enforces any applicable execution deadline.

### Scratch

Every job gets one directory of its own, `/mnt/nvme-1tb/development/scratch/agentctl/<ref>`
(mode 0700), exported as `AGENTCTL_SCRATCH`, `DEVKIT_SCRATCH` and `TMPDIR`.
Build outputs and durable test data stay on disk. For committed merge
checks, the `check` operations that reproduce them, and the test operations
listed under `test_tmpfs`, the service gives devkit a private tmpfs at
`/dev/shm` via `DEVKIT_SCRATCH`. It can hold up to half of RAM. Its contents
are charged to the job and disappear with the mount namespace.
Like anonymous memory they can swap on uncapped jobs. Cargo targets, durable
test directories and retained JUnit reports remain on disk.
The unit removes it when it ends, however it ends: its `ExecStopPost` runs
after the unit's processes are gone, also after an out-of-memory kill or a
timeout, and also when the wrapper (the pueue task) died with the unit. The
wrapper removes it as well after observing the unit; if that deletion fails,
the outcome records `scratch.cleanup_error` and the command's exit status is
unchanged. A directory left behind when neither ran stays in place and is
listed without an owner by `agentctl owners`: an ended or missing queue row
does not show who created it.
An existing path is never reused or removed, except that a retry reclaims the directory an earlier attempt of the same job recorded creating (same device and inode) after stopping that attempt's unit. Cleanup also runs if result
bookkeeping fails after the command ends. If a unit's observation fails,
agentctl stops that unit before removing its scratch. When termination cannot
be confirmed, the outcome names the unit and records `scratch.cleanup_error`;
the scratch remains available to that unit. Retained results belong outside
the disposable scratch directory.

## Pools

Pools are pueue groups declared by `sinnix.services.agentctl.pools` and
rendered into `/etc/sinnix/agentctl.json` (`agentctl pools apply --json` shows
the live widths). `pools apply` creates missing groups and resizes drifted ones
in the running daemon, keeping every task and pause; restarting pueued instead
would mark running tasks killed. Each pool's units run in a slice
`agent-ctl-<pool>.slice` under `agent-ctl.slice`, inside `agent.slice`, whose
priority it shares with interactive agents and their tools
([resource control](resource-control.md)). A pool declared `disposable`
can be selected for pressure relief. Agent CLIs, services, measurements
and system builds are excluded. A pueue group the host does not
declare runs in `agent-ctl-disposable.slice`. pueued and the wrappers are outside `agent.slice`, in
`pueued.service`.

Each of `measurement` and `activation` serializes its own jobs. A width of zero in
`disposable`, `gate`, `codex` or `service` lets wrappers start immediately.
AgentCTL does not budget or reserve memory ([job memory](resource-control.md)).
A job's runtime deadline is only an explicit one: the `timeout_seconds` of
a caller that sets one (a gateway `shell.run`, an agent run). A declared
operation has none. Past runtimes never limit a job: one operation name
covers commands whose runtimes differ by orders of magnitude (every package's
`test_package`, every gateway shell command). `agentctl project operations
PROJECT` shows each operation's median measured success as an estimate. The
recorded command time includes environment setup. Progress
uses the service start time. Until its command starts, a started job shows
as `waiting` with what it waits for (a measurement or a verification
checkout). The verdict separates queue and admission
time from command execution. The deadline starts with the command. An OOM ends the job without a retry.

### Compile turn

One memory-heavy job runs at a time. An operation that declares `turn` in
`sinnix.services.agentctl.operations` waits for it, whoever started the job, and
holds it until its command has ended. The value is the free memory in GiB to wait
for. `scripts/memory-door` uses the same turn for a foreground command
(`pkgs/agentctl/agentctl/turn.py`). `turnFor` limits it to jobs started with
`--snapshot` (`exec`) or with `--turn` (`fuzz`), because a live command can be a
server. `job start --turn` takes it for any operation. `switch` and `boot` never wait
for it. Commands in a terminal are not covered.

- `job get` shows `waiting for the compile turn` and who holds it. The wait is
  `turn_seconds` in the outcome. It counts neither towards the runtime nor towards
  the usual duration.
- A job started by a script that itself waited for the turn records that wait, from
  submission to the turn, as `entry_wait_seconds`. Every job of the script has the
  same figure, so do not add them up. The job's summary and `agentctl devloop history`
  (`entry_wait_s`, beside `queue_s`, `admission_s` and `turn_s`) show it. A queue in
  front of `memory-door` passes the time of submission in `MEMORY_DOOR_SUBMITTED`
  (seconds since the epoch).
- Research, merge checks and other builds wait in separate lines that take
  turns ([job memory](resource-control.md)). The operation decides the line.
  The landing queue's own check of a group's prefixes, an `exec`, goes with the
  merge checks.
- A job started from inside a held turn recognises it by `AGENTCTL_TURN` and does
  not queue. Jobs with the same parent still run one after the other. A job that takes no turn, such as a
  landing queue, passes the mark on.
- A waiting job keeps its queue slot, so an operation with `turn` must be in a
  pool without a width limit. The configuration is refused otherwise.
- A job never waits for the turn while it holds the measurement lock, or the
  reverse. `--controlled` is refused inside a held turn. It already keeps
  builds out by itself.
- A job that one holder has blocked for two hours ends as refused and names it.
  Such a holder is probably waiting for work that waits for the turn. Lean
  holders are exempt: they run for hours and start no other jobs.

Each pool declares how it meets a measurement (`measurement`). Every pool
that uses CPU or the disk `yields`: its wrapper takes a shared lock in
`$XDG_RUNTIME_DIR/agentctl` while its command runs, and a `measurement`
(`exclusive`) wrapper holds it exclusively. Measurements drain new work only when every running unit has a near explicit deadline. A measurement that finds the host free first lets the
already waiting jobs whose median runtime is under three minutes start, then
drains them; longer and unmeasured jobs keep waiting behind it.
They wait without blocking new work behind long or unbounded commands. A waiting
job shows as `waiting` with its reason, holds its pool slot, logs that it is waiting, and its
timeout starts only with its command. Its cancellation takes effect while it
waits. The `service` and `codex` pools are `independent`: a landing's checks and an
agent run's builds run as jobs of yielding pools, and an agent CLI's own run
is mostly API-bound and lasts hours. A job in a yielding pool started from inside a yielding job (an agent's check)
takes the shared lock without the gate: a live parent share admits it at once,
even past a waiting measurement whose gate would otherwise deadlock the parent.
Once the parent has ended (a detached child or a later retry) it waits for a
running measurement like any other job, and its own pool's role still applies. A measure job must not itself
wait on a job in a yielding pool.

Ordinary `measure`, `measure_run` and `bench` jobs share capacity with builds.
Use `agentctl job start --controlled polylogue measure -- DRIVER` for a
paired comparison. Put both arms in that command. It drains yielding jobs
and serializes comparisons. Use `--explore` on a disposable operation for a
small probe that may overlap even a controlled comparison. It has a hard
30 second command limit, as do qualifying gateway shells (explicit timeout
of 1–30 seconds). Both flags bypass cached results. Independent commands,
desktop work and services can still interfere. Inspect the outcome's
`measurement_role`, host pressure deltas in microseconds and overlapping
attempts before comparing times. A controlled run alone proves no speedup. Use [ordinary lab
jobs](labd.md) for correctness rehearsals. Builds, checks and copies yield
to timing runs. Cargo still serializes writers to each target directory.

## Private development timings

Use the `devloop` operation to refresh the local SQLite index. It reads
the AgentCTL queue event spool, retained monthly histories, attempt
receipts and devkit's cross-checkout runs.db. A job, its nested xtasks
and their stages are separate observations. Never add those times.
Refresh also discovers Polylogue verification receipts under the state
directory or at `POLYLOGUE_VERIFICATION_EVIDENCE_PATH`. For older inputs,
pass `refresh --files PATH` with one local path per line. Source databases
are read-only. Readers see the last committed index during a refresh.

```sh
agentctl job start sinnix devloop --wait -- refresh
agentctl job start sinnix devloop --wait -- history --source agent --limit 5
```

`agentctl devloop` reads the index inline, without a queue or a config, and
prints one `devloop.v1` JSON document. Start with a task or stable run ID.
`refresh`, `ci`, `ci-steps` and `trace` do real work, so it names their job
instead. For a queued call, read the returned task with `agentctl job logs ID`.

```sh
agentctl devloop inventory
agentctl devloop inventory --project polylogue --source devkit
agentctl devloop history --checkout "$checkout_id"
agentctl devloop history --job "$job_id"
agentctl devloop profile --job "$job_id"
agentctl devloop profile --task 42
agentctl devloop profile devkit:17
agentctl devloop trend devkit:17
agentctl devloop eta devkit:17
agentctl devloop cost --project sinex
```

`inventory` groups all recorded checkouts by product and source. Use
`--source devkit` across products or select `verify` for historical
Polylogue and `xtask` for historical Sinex. Counts refer to command
records. A missing job reference can mean direct execution or incomplete
instrumentation. An unresolved ID has no retained match. A terminal event
can establish an outcome without an attempt. Archive counts overlap these
categories and establish membership only. The importer reads member IDs
without unpacking logs or environments.

`history --job` matches the exact job ID across commands and attempts.
`profile --job` requires one retained parent. For retries choose an attempt
from history and treat time-based child assignments as estimates. Checkout
IDs hash recorded paths. Reusing a path can group different worktrees.
Keep results private. Hashes can be guessed, and raw exports, diagnostics
and the index can include paths, arguments and session references.

The declared operation uses `--agent`. Through the gateway, call
`operations.run` with checkout project `sinnix`, operation `devloop` and
`operation_args` such as `["profile","--task","42"]`. Wait for that task,
then read `jobs.logs` from offset zero with at least 16384 bytes. Parse
`content` as one `devloop.v1` JSON document, including on command failure.
Check `ok`, `truncated` and either `rows` or `error.kind` and `error.message`.
The command returns at most 30 rows within a 14 KB data budget. For larger
exports use the direct CLI. Launch and infrastructure failures are separate
from command results. For a task lookup, use the observed attempt ID and
follow `nested[].id` or the proposed `next` commands. A job ID can span
retries. Where multiple attempts exist, only time-matched children appear.

A profile starts with `over_usual`: the phases furthest above their median in
comparable earlier successes, for the longest nested command. It is null with
fewer than five. A profile shows native stage names in seconds, available counters, host
stalls and incomplete evidence. Admission includes exclusion acquisition
and other preparation. Old receipts cannot split these. A listing stage
covers the interval before the first test after building. Earlier producers
included it in test time. A restored seed says which inputs were available.
Cargo freshness, compiler invocation, incremental reuse and shared sccache
requests are different observations. Zero shared requests can accompany a
long build. Exit 137 alone cannot identify pressure relief. A matching
automatic stop in the pressure service journal establishes the reason.

`job logs` of a failed job names one further read on stderr: the `xtask why`
or `history` command the job itself recorded, or `job wait` where the page shows
no cause or the job was killed. It stays silent when the page already says so,
when the session was told before for that attempt, and with `--json`. Adoption
reports it as `log_step_shown` and `followed_log_step`, apart from what a
finished wait returned.

`job wait` and `job get` print a `next:` line on stderr where one applies:
the profile of an unusually slow success, the retry of a job stopped for
memory, or, from `wait`, `job get` for a job that has not started. Unusually
slow is above p90, 1.5 times the median and the median plus a minute, over
the newest 60 successes. Fewer than five, or a p90 above four medians, is no
baseline. A normal success prints nothing more, and JSON output has no hint.

`history` imports the newest local jobs first. `profile`, `trend` and `eta` do
so once when the named run is missing or was indexed before it ended. An
explicit `--db` is never written. `adoption` imports new jobs and receipts first.

`trend` compares with prior successes and reports diagnostic signatures
added or absent since the last one. A signature includes package, file,
severity, code and diagnostic text. Line movement alone is ignored.
A duration above the historical 90th percentile is a candidate for
investigation. Check the flags, overlapping work and input differences.
`eta` reports medians and empirical quantiles over up to 60 previous
matching completions. Known isolation mismatches are excluded. Older receipts
with an unknown role are counted and flagged. Mean absolute error is scored
against later observations
using only runs finished by each prediction point. It needs three earlier
completions to score a prediction. Historical ETA samples take precedence
over duplicate stage durations. Counts differ by phase. Never sum them.
`cost` bounds candidate repeat time between zero and the combined durations
of later runs with the same recorded tree and scope after a successful
completion. That upper bound includes deliberate repeats. It cannot
establish avoidable wall time. Missing keys and dirty devkit trees are
excluded.

### Whether agents use the evidence

`adoption` reports what happened after each failed or unusually slow job: did
the finished job already return the cause, did the session read more, and what
did its next run of the same command do.

```sh
agentctl job start sinnix devloop --wait -- refresh --sessions 7
agentctl devloop adoption --since 2d
agentctl devloop adoption --since 7d --split 2026-12-27T08:13Z
agentctl devloop adoption --project sinex --facts --limit 5
```

There are two sources. Receipts in `$XDG_STATE_HOME/devloop/receipts.jsonl`
record each inline read and each finished wait: time, session, verb, target,
outcome, and for a wait whether it returned a cause and which command it named.
`refresh --sessions DAYS` reads the same facts from Claude Code and Codex
transcripts, which also covers earlier use, `xtask why`, `xtask history` and
`job logs`. Later refreshes read only what was appended. Records over 4 MiB are
passed over and counted in `gaps`. Neither source stores a command, a message,
a path or SQL, and `adoption` never counts itself.

An answer that already gave the cause needs no second read, so compare
`cause_returned_inline` with `neither_returned_nor_read`, not only
`read_evidence`. `use` has these values:

| Value         | Meaning                                                                                  |
| ------------- | ---------------------------------------------------------------------------------------- |
| `read`        | the job's own session named that run in `devloop`, `why` or `history` within the horizon |
| `read_failed` | it tried, and every attempt is known to have failed                                      |
| `log_only`    | it read only the job log                                                                 |
| `untargeted`  | it read evidence without a literal run, job or task                                      |
| `none`        | its transcript was read past the horizon and shows nothing                               |
| `open`        | the horizon has not passed                                                               |
| `unknown`     | no session is recorded, or its transcript is not imported that far                       |

Shares cover only jobs whose `window` is `complete`: the horizon has passed and
the transcript reaches its end. A read shows at once but its absence only after
the horizon, so counting younger jobs would inflate every share. Their reads
appear in `early_reads` as bare counts. With `--split`, a job whose horizon
crosses the split counts on neither side. Each share gives its denominator and
a 95% interval. A part with no jobs is left out.

`access` says how a read is known: `succeeded` or `failed` from the returned
document or a receipt, `attempted` from the command alone. `origin` is
`prompted` after a message naming the command, `hinted` when the session did
what a shown hint named, `other_action` when a hint was shown and it read
something else, and `unprompted` with neither. Standing instructions reach
every session and are none of these. Checks of these tools by their own
developers count as reads, so read the rows before claiming adoption.
A retry has `same` input only if tree, uncommitted edits, arguments and
toolchain all match. Before and after differ in work, agents and code, so a
difference is not an effect. `--facts` prints one `devloop.eligible.v1` row per
job for other tools. `coverage` shows how far transcripts reach and whether
receipts and transcripts agree.

[Judgments](devloop-judgments.md) of what a session did with one failed check are
separate and advisory: `agentctl devloop judge session`.

The declared operation takes the same arguments, for a gateway without a
shell. CSV export and compiler tracing need the Python 3.14 file in the
checkout. The default database is `$XDG_STATE_HOME/devloop/history.sqlite`
(with the usual `~/.local/state` fallback). Use `--db PATH` before the verb
to select a different index. Keep exports, traces and paths private.

```sh
agentctl devloop coverage
agentctl devloop history --project sinex --status failed
agentctl devloop history --task 42
agentctl devloop show devkit:17
agentctl devloop tests 17
agentctl devloop metrics devkit:17
agentctl devloop overlap devkit:17
agentctl devloop compare devkit:17 devkit:18
python3 pkgs/agentctl/agentctl/devloop.py --csv query "select project,operation,status,utc,seconds from history where source='devkit' order by started desc limit 20"
```

`history` returns the latest 30 records by default. Use `--limit -1` for
all rows. `show` follows a job ID across attempts. A shared revision
alone never establishes a link. `tests` decodes the native devkit record
by numeric run ID, including ignored tests and excluding filtered tests.
`metrics` returns stages in recorded order along with counters. Join
`metrics.run` or `units.run` to `history.id` in read-only SQL. Inspect
`sources` for input offsets (run number for devkit) and `gaps` for rejected
records. A truncated final JSONL line waits for its newline. Refresh again
after a run completes. The index is derived and can be rebuilt from the
available inputs. Retention or source removal limits future rebuilds.

Queue estimates use the first attempt's allocation time minus the recorded
enqueue time. They include wrapper startup and timestamp rounding. Admission
includes lock waiting and checkout. `seconds` is the recorded duration
within the source's own boundary. Earlier AgentCTL events often supply only
an event interval or allocation-to-receipt time under `metrics`. Unknown
durations remain null. `overlap` finds timed AgentCTL attempts, including
a containing job when applicable. It cannot see other host work or infer
causation. Cache counters cover the shared server during xtask, excluding
prior Cargo startup. Visible Git and path builds before and after the
first dev profile completion are counted separately.

`compare` prints conditions and suppresses deltas on known mismatches.
A delta is descriptive. Check identical inputs, cache state, limits,
revision, completed work and host stalls before drawing conclusions. A
failed run or a timed-out prefix cannot establish completed throughput.

### Additional inputs

Append paths to `refresh` or use `refresh --files FILE` with one absolute
path per line. Supply historical Polylogue task, verification and evidence
JSONL in that order. Run IDs reconcile overlapping receipts. For frozen
Sinex xtask-history.db files keep each WAL adjacent. The reader copies
nonempty WAL pairs to temporary storage. It identifies copied invocations
by start time, checkout, command and arguments. Only use this adapter on
retired databases. Pass current devkit history through its live read API.

Benchmark inputs include Polylogue result JSON, Sinex metrics.json with
its environment.json sibling, observations.jsonl, windows.jsonl,
perfetto.json and latency.json. Pass the individual files. Flight clocks
are relative. Histogram positions are base-two microsecond buckets.
Compare cumulative capture windows only in increasing uptime order on
one process and revision. Historical artifacts themselves stay with
their producers.

For direct Cargo builds, run the tracer in the project's build environment.
Use the normal queued operation and warm snapshot when applicable.

```sh
agentctl job start --snapshot polylogue exec -- agentctl devloop trace polylogue build --locked -p PACKAGE
agentctl job start sinnix devloop --wait -- refresh
```

Trace uses Cargo verbose diagnostics and native timing HTML, preserves
failure exit codes, and records compact observations under
`devloop/traces`. Use a Python 3.14 executable. Only pass nonsecret build
flags. A 50 ms sampler follows Cargo descendants. Linker spans are lower
bounds between sightings. Short links can be missed. Sampling adds work,
so use this for diagnosis outside controlled comparisons. Existing Cargo
timing HTML can be imported directly.

For GitHub Actions use `ci --full OWNER/REPO` on first import and to recover
late reruns of older workflows. Subsequent `ci OWNER/REPO` reads recent pages
through a known page and refreshes pending runs. The authenticated gh
client reads run metadata and separate attempts. GitHub update time is
only an interval endpoint. Fetch individual job and step durations using
`ci-steps RUN_ID`, then `metrics RUN_ID`. Concurrent job intervals overlap.
Only attempts still exposed by the provider are recoverable this way.

## Worktrees

`agentctl worktree clean` is an explicit request to retire completed,
registered worktrees through Git. It needs `--path` for each checkout, or
`--all` for every non-main worktree of the project.

```sh
agentctl worktree clean polylogue --path /mnt/nvme-1tb/development/worktree/finished-change --json
```

`agentctl worktree build-output` reports and expires build output without
retiring anything; see [worktree cleanup](worktree-cleanup.md#build-output-of-idle-checkouts).

Omit `--path` for a project-wide pass. The main checkout and locked checkouts
stay. Before removal, agentctl fetches the default branch from `origin` (the
descriptor's `workspace.default_base`, otherwise origin's HEAD). Publication
requires one of these exact checks:

- HEAD is in the default branch's history.
- HEAD's tree equals the current default branch's tree.
- A merged pull request has exactly this HEAD and its merge commit is in the
  fetched default branch's history.

An unfinished Git operation, tracked changes or untracked nonignored files
prevent removal. A queue job in the checkout or a subdirectory also keeps
it until the job finishes. The reason names the task and job.
Immediately before removal, AgentCTL checks for visible process paths
and open descriptors in the checkout. A refusal names a process ID. Ignored files go with the checkout.

Before removal, a Git ref under `refs/agentctl/recovery/checkouts/` saves HEAD.
Agentctl calls `git worktree remove`, deletes the checkout's Cargo cache
directory, then deletes its local branch if it still names the published HEAD
and no other checkout uses it.
The remote branch is deleted only while it still names the published HEAD;
the push checks that exact commit. Errors and retained branches are reported.
The recovery ref preserves committed source; output needed after retirement
belongs outside the checkout. Job input, attempts and output in agentctl's
state directory remain available.

Use `--checkout-only` to release a finished checkout and its Cargo cache while
keeping its branch for later work. Supply `--path` once per checkout.

```sh
agentctl worktree clean polylogue --checkout-only --path /mnt/nvme-1tb/development/worktree/local-design
```

The local branch must still name the exact HEAD. The same checkout,
activity and cache checks apply. Both local and remote branches stay in place.
The command needs no remote or forge. The recovery
ref also keeps the exact commit if the branch later moves. Recreate the checkout
on the branch with `git worktree add <path> <branch>`.

See [compiler targets](worktree-cleanup.md#compiler-targets) for per-checkout
Cargo caches, dependency seeding and their release with the checkout. Reserve a checkout
between jobs with `git worktree lock --reason "owner and purpose" <path>`;
release it with `git worktree unlock <path>` before requesting retirement.

The hourly `job clean --all-terminal` removes queue tasks finished more
than 24 hours ago, keeping recent IDs and saved output. The timer journals
only the count and errors. Direct callers receive the full JSON result
on stdout. Cleanup scans once and removes
eligible entries in bounded batches. It skips jobs whose input cannot be
verified, jobs with busy allocation locks, and prerequisites of unfinished
tasks. The allocation locks cover the evidence writes and removal so
`agentctl job retry` cannot restart a selected job in between. Cleanup checks
the task again just before removing it, then confirms which entries are gone.
Direct Pueue edits and restarts bypass those locks, and Pueue removes by
numeric ID without checking the job or attempt at removal time.

`job clean --all-terminal --archive-records [--max-age-days 14]
[--keep-per-operation 200]` then moves job records that are no longer queued,
untouched for a day, and past the age or beyond the newest N of their
operation, into `<state_dir>/archive/<project>/<YYYY-MM>.sqlite`. Each file,
symlink and directory of the record (launch input with its environment,
attempt records, outcomes, logs, results, cancellation records) is a row
with its mode, mtime, size, SHA-256 and zstd-compressed content. The sources
are removed only after every row reads back with the same digest and the
sources are unchanged since reading; a record with an unreadable or
oversized (over 1 GiB) file stays. The launch and outcome facts, without the
environment, are appended to `<state_dir>/history/<YYYY-MM>.jsonl` with the
archive path. `job get --job-id`, `job logs --job-id`, idempotent requests and
resource estimates read archived jobs through that index; cached results of an
archived job are no longer reused. Read any other member with
`python3 -c 'import sqlite3,sys; from compression import zstd;
sys.stdout.buffer.write(zstd.decompress(sqlite3.connect(sys.argv[1]).execute("SELECT data FROM members WHERE path=?", (sys.argv[2],)).fetchone()[0]))' ARCHIVE jobs/<job>.attempts/1/output.result`.

Worktree retirement runs through `worktree clean`: on request, and daily for
published worktrees unused for three days (`--idle-days 3`, the
`agentctl-worktree-expiry` timer), which also releases the build output of
other checkouts unused for as long.

## Descriptors

`.agentctl/project.toml`:

```toml
schema = 1

[project]
id = "polylogue"
display_name = "Polylogue"
root_markers = ["Cargo.toml", "crates"]

[environment]
kind = "direct"
command = ["env"]
inherit = ["HOME", "USER", "PATH", "XDG_RUNTIME_DIR", "CARGO_TARGET_DIR"]
unset = ["PYTHONPATH", "PYTHONHOME"]

[workspace]
root = "/mnt/nvme-1tb/development/worktree"
default_base = "origin/master"

[operations.check]
description = "Formatting, crate boundaries and the workspace test suite"
exec = ["nix", "develop", "--command", "cargo", "run", "--locked", "-p", "xtask", "--", "check"]
result = "exit"
```

Sinnix declares `switch` for immediate activation and `boot` for setting the
next boot default. Both invoke the existing devshell wrappers with the same
activation pool and NVMe scratch. `agentctl job start sinnix boot` stages a
generation; reboot remains a separate action.

### Operation fields

| Field                 | Meaning                                                                                                                                                                                                                                                                                                                                           |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `description`, `exec` | what it does; argv with no shell                                                                                                                                                                                                                                                                                                                  |
| `environment`         | string values applied after project inheritance/unsets/values and before entering its environment command; e.g. `{ CARGO_TARGET_DIR = "target" }`                                                                                                                                                                                                 |
| `pool`                | the pueue group                                                                                                                                                                                                                                                                                                                                   |
| `result`              | `exit` (default), `json` or `pytest`                                                                                                                                                                                                                                                                                                              |
| `arguments`           | `none`, or `required` when the caller must pass a selector after `--`                                                                                                                                                                                                                                                                             |
| `cache`               | `none` (default), or `tree+environment` to answer a request from an active or successful job with the same clean content tree, environment and arguments, in any checkout of the project and at any commit; after the queue entry is cleaned, its retained outcome still answers (`<state_dir>/results/` maps each request key to its newest job) |
| `scratch`             | `nvme`, the only tier and the default; the retired `none` and `tmpfs` are ignored with a warning                                                                                                                                                                                                                                                  |
| `unit_properties`     | resource limits for the unit, e.g. `["IOReadBandwidthMax=/realm 20M"]`                                                                                                                                                                                                                                                                            |
| `announce`            | `true` for an operation that changes the live machine: its caller is told which other announced jobs are queued or running                                                                                                                                                                                                                        |
| `retry_after_reboot`  | `true` permits automatic retry of a captured attempt killed by reboot. The default is false.                                                                                                                                                                                                                                                      |
| `singleton`           | `true` allows one unfinished job of the operation per project: any start (CLI or gateway) or retry refuses another (`--if-idle` skips instead); the check and queue addition are serialized, and an exact keyed replay returns its job first.                                                                                                     |

Unknown operation fields are ignored with a warning.

`[environment]` declares `kind`, `command`, `inherit`, `unset`, `values`,
`require` and `cache_inputs`. A missing required variable fails the launch.
The launch input pins the names in `unset`. The transient service removes
those names from its startup environment when the job supplies no value for
them. An explicit operation value takes precedence over `unset`.
For `kind = "nix-develop"`, `cache_inputs` lists the repository-relative
files and directories that determine the default development shell.
AgentCTL reuses the evaluated environment for the checkout until one of
those inputs or the Nix version changes. Concurrent jobs in one checkout
share the first evaluation. Nix must be able to evaluate the locked inputs
without updating them. A change to a declared input during evaluation
discards the result. The shell hook runs on each entry.
For these Nix shells, an inherited `CARGO_TARGET_DIR` in the host selector's
`<cache>/<uid>/<checkout hash>/target` slot is local to the parent shell.
When the launch supplies no target, the job shell selects and prepares
[its own target](worktree-cleanup.md#compiler-targets) without inheriting one
from the service manager.
Custom inherited paths and explicit project or operation values still apply.

`[workspace]` optionally declares `root` and `default_base`. Operations choose their
own resources and argument requirements; a caller picks the checkout with
`--project CHECKOUT` (`--workspace` only sets the execution directory).
A Unix socket path, such as a scratch database's or daemon's socket under a
checkout or temporary directory, must stay at or under 107 bytes; keep
worktrees under `/mnt/nvme-1tb/development/worktree/<name>`, not deep
`$TMPDIR` paths. Unknown tables are rejected; unknown fields within known tables
warn.

Descriptor changes apply on the next call.

## Timers

A module's `lib.sinnix.mkScheduledJob` timer starts a declared operation with
`agentctl job start --if-idle <project> <operation>`, which skips the launch
while the same operation is queued or running. A timer passes no workspace, so
the operation runs on the project's main checkout.

## Limits

Timeouts, size bounds and exit codes are owned by `limits.py`, `run.py` and
`job_queries.py`. Measured command durations only inform estimates and progress. Waiting observes the job until terminal state, and cancellation stops its named unit.

## Host wiring

`modules/services/agentctl.nix` renders `/etc/sinnix/agentctl.json`:
the registered roots, event spool, pools, operation placement, private test
mounts. Only the host selects pools.
Ordinary work defaults to `disposable`. It installs `agentctl`, `wt`, `pueue` and
`gh`, keeps job state (`~/.local/state/agentctl`, a link to
`/realm/state/agentctl` beside the event spool) off the root disk, and
declares these units:

- `agentctl-close-finished` (every two minutes: exits signed-off owners).
- `agentctl-clean-queue` (hourly: removes tasks finished over 24 hours ago).
- `agentctl-pools`, which reapplies pool widths whenever pueued starts or the
  configuration changes.

pueued's unit comes from `modules/features/cli/core.nix` and the pool slices
from `flake/data/runtime-defaults.nix`. The package's test suite drives a private
pueued end to end.
