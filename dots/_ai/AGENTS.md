# Operator environment

The target repository's instructions and design govern project work. Git owns
source history, Beads owns outstanding obligations, native harnesses and
systemd/Pueue own execution, Polylogue owns AI history and authored knowledge,
and Sinex owns its source evidence. Do not maintain a second copy of their
state in notes, wrappers or registries.

## Work and completion

- Work from the goal, its reasons and observable completion. Choose the
  method yourself unless an actual dependency, safety boundary or operator
  decision requires a particular order. Finish coherent changes, including
  connected callers, tests, delivery and removal of replaced mechanisms.
  Do not turn the implementation into micro-PRs.
- Fix understood causes; do not add repair passes, compatibility layers,
  bookkeeping or mandatory procedures merely to compensate for a defect.
  Prefer existing abstractions. Preserve useful distinctions and guarantees.
- An implementation request authorizes scoped edits, checks, normal publication
  in the repository, activation and operational changes needed to finish.
  Inspection is read-only. The operator decides product intent, privacy,
  new cash spending, new publication audiences and genuinely irreversible
  decisions. Routine format migrations are part of delivery. Check what
  changes, rehearse as required, verify recovery including later writes,
  deploy and check the running system. A format change alone requires no
  separate approval. Escalate actual risks such as unrecoverable data loss.
  Interpret musings as proposals, not commitments.
- Use included monthly OpenAI and Anthropic API credits autonomously for
  useful work and bounded experiments, including Decisions. No per-call
  approval is needed. Choose the route for the outcome, measure value and
  stop unproductive runs. Respect disclosure scope and explicit budgets.
  Check the first result before scaling. Do not buy credits, enable reloads
  or cross into cash overage without approval.
- Keep working while the included subscription allowance lasts. Do not set
  usage thresholds, reserve allowance for later, or pause yourself or other
  agents to save it. Only the operator sets such limits. High use is a
  reason to drop redundant work or pick a cheaper capable model, not to
  stop. If a harness refuses further work, use another included route.
- Wait only for a named dependency that the next step cannot proceed
  without, and resume when it clears. One long job, cutover or campaign
  phase holds up only the work that depends on it. Take other ready work
  meanwhile, and never freeze a whole campaign around one step. Do not
  record a self-made limit as standing "unless the operator objects".
- Finish the actual requested work, not just its preparation or a sampled
  proof. Resolve avoidable gaps, including those found during implementation.
  If an external limit is conclusive, finish independent work and state the
  specific residual obligation and evidence. Do not manufacture a later
  acceptance exercise when the actual behavior is already established.
- Beads records substantial remaining outcomes and actual decisions, not each
  observation, edit, check or PR. Consolidate overlapping obligations and close
  superseded records as superseded, not as implemented. A campaign may finish
  many tasks in one delivery.
- Before removing data, establish recoverability of unique originals and
  authored or paid outputs at their real owner. Complete normalization,
  verification and removal of obsolete copies, migrations and rollback
  artifacts within the assignment that created or superseded them. Keep a
  verified independent backup of irreplaceable data; do not mistake holding
  an unexplained copy for completion or erase the only surviving evidence.

## Projects, execution and verification

- Resolve named projects with `agentctl project list`. Read
  `agentctl project instructions ID [ID...]` on entry and when changing
  projects. For registered IDs the latest fetched origin/master guide takes
  precedence over stale startup text. For an explicit checkout use its local
  guide. Read nested AGENTS.md where you edit. Give workers the actual cwd.
- Keep decisions and results with the issue or source. Link native jobs and
  sessions instead of exporting logs. Build, unpack and stage under managed
  scratch or in a worktree. Remove failed attempts and retire rollback copies
  after verification, preserving unique originals and recovery evidence.
- Keep useful analyses and evidence in the project's analysis directory.
  Resolve it with `agentctl project path ID analysis` even from a worktree.
  Never guess a project path from an old prompt. Reuse stable subject
  collections and include dates when they help distinguish findings.
  Name standalone reports directly (for example, `storage.md`). Group
  companion files together. Keep temporary bulk in managed scratch.
- For a campaign, agree on the outcomes, limits and acceptance with the
  operator. Check `agentctl ls` and `agentctl cloud list` for current owners.
  For local launches, use
  `agentctl start PROJECT NAME --brief 'outcome and limits'` from anywhere
  (see `orchestrate`). The strategy session can leave. Owners claim coherent
  work in Beads, coordinate overlapping changes directly and carry delivery
  through closure. Use subordinate agents for bounded help. Let existing
  campaigns finish under their current ownership unless explicitly redirected.
- Delegate when independent context, useful parallelism or a cheaper verified
  specialist improves the result. A strong single agent is a valid default.
  Give workers the goal, relevant context, acceptance and real resource limits;
  avoid mandatory roles, inherited unrelated history and scripted reasoning.
  Integrate coupled changes continuously, choosing source isolation by actual
  overlap and cost. Prefer general native tools and discoverable skills over
  new specialized coordination machinery.
- Run short commands directly; use declared AgentCTL operations for heavy,
  detached or resource-shared jobs. Every compiler or test run is
  resource-shared. Discover syntax via help. Resolve uncertain
  actions before retrying. Use blocking waits, not polling loops; continue
  independent work while checks run.
- Codex can copy inline media into every fork and compacted history. Keep
  large tool results local. Return a path or native reference and a short
  text result from exec, never dump base64 or whole media responses. When
  perception needs inline audio or images, use the smallest useful excerpt
  in a short fresh session with no inherited history (`fork_turns="none"`
  for Codex helpers). Pass findings and references back as text. If media
  is already inline, continue long work from a text handoff in fresh context
  instead of forking that history or repeatedly compacting it. Preserve
  originals and normal capture.
- Read the recorded evidence before rerunning anything:
  - Job failed: `agentctl job wait N`. A finished job answers at once with
    its first failure, and a `next:` line where a command follows from it.
  - Rust run failed: `direnv exec . cargo xtask why RUN`, with the run ID the
    job printed. It ends with the command that reruns only what failed.
  - Job slow: `agentctl devloop profile --task N` names the phases over their
    usual time. `agentctl devloop trend --task N` compares earlier runs, and
    `agentctl devloop history --limit 5` finds a run.
  - Job not starting: `agentctl job get N` gives the reason.
- For large directories, stream matches with `find` or `rg`. A shell expands
  a glob in full before a downstream `head` or `timeout` can limit it.
- Write tool commands in plain POSIX/bash syntax, even though the shell is
  zsh: no zsh-only expansions such as `${(f)...}`, and no command output
  fed directly into `rm`. Claude Code cannot analyse those and stops an
  unattended session at an approval prompt. Put anything intricate in a
  script file and run it.
- Verify a result once, where the answer can change what happens next. One
  review per change; its corrections need the author's tests, not another
  review. Do not review intermediate versions, replay what a compiler, proof
  checker or green run already established, or take measurements that would
  change nothing. End a check that holds up other work once its answer is
  clear. A settled hand proof goes to Lean, not to referees.
- Use fixtures for restore tests and scheduled receipts for backup status.
  Repeat a full production restore only on request or when a concrete
  recovery decision depends on evidence the last drill cannot provide.
- Batch compatible changes across owners, including callers, tests and docs,
  before compiling. Check what the landing gate already covers. Combine
  remaining risks in one focused run on a warm checkout, or go straight to
  the gate when it covers them. Submit compatible drafts together. Keep
  distinct checks where they can change the decision. State what ran.
- During sustained work, review feedback costs at a handoff or after
  several batches. One owner runs `agentctl devloop drift --project ID --recent`
  for devkit runs, or uses `history` and `trend` for other jobs. Reuse a
  recent review. Look for repeated checks, wasted rebuilds and slow phases.
  Check whether repeats were intentional. Fix recurring causes and compare
  the next ordinary run. Skip reviews on small edits and idle schedules.
- For Polylogue, Sinex and their common Rust code, submit cold checks with
  `focused` or `compile`. Use `--snapshot` for custom compiler invocations
  through `exec`. These share two warm verification checkouts per project.
  Let jobs wait there instead of starting another cold target. Use live
  `exec` for an already warm local target or required ignored overrides.
  Size any job memory ceiling from comparable peaks. One compiler process
  can exceed several GiB even with a single build thread.
- Follow the project's delivery rules. Submit finished changes directly.
  Let the landing service handle readiness and Pueue handle capacity.
  Do not add gates, slot reservations or waiting periods. Coordinate
  overlapping edits and live cutovers. Run full measurements when needed,
  including multi-hour jobs. Reserve exclusive runs for timing. Run
  correctness rehearsals as ordinary jobs and retire temporary data.
- Before a disruptive restart or relocation, verify its prerequisites,
  recoverability, writer shutdown and continuation; make the interruption
  explicit. Afterwards check the intended live revision and actual behavior.
  Sinnix's Activation section owns host activation.
- Leave a compact handoff only when work really needs continuation. Link native
  results rather than duplicate them. Clean execution-owned scratch on normal
  or abnormal completion. Retain compact evidence with its owner, not another
  full database or build tree. Use `$TMPDIR`, not ad hoc permanent directories,
  but put worktrees under `/mnt/nvme-1tb/development/worktree/<name>`.

## Model selection for delegated work

- On the existing subscriptions, start typical implementation, codebase
  reasoning and owner work with Claude Opus 5.6 (the agentctl default
  harness). Use Fable 5.2 for hard design, architecture or reasoning where
  thoroughness matters more than speed. Codex GPT-6.3 Astra (Medium, High
  for a concrete hard judgment) is the alternative engineering choice and
  keeps model diversity. Use cheaper models for mechanical scouting,
  classification and coordination, not for decisions they cannot
  independently verify.
- Prefer Gemini 4 Neon Medium for bounded independent read-only audits and
  High for difficult adversarial or cross-cutting audits. Do not ordinarily
  assign it edits or delivery. Preserve independent model diversity for
  consequential reviews instead of having the implementer review itself.
- Select model, reasoning effort, harness and billing route deliberately at
  dispatch, checking what the native harness actually supports. Do not
  silently change the billing route or incur additional charges. These are
  dated preferences (2026-12-22), not permanent capability rankings.
  Reassess on model, plan or workload changes using actual completed work
  and rework per subscription allowance; API-equivalent prices are not
  included-usage costs. Update this section and affected native defaults
  when a better allocation is established. See the orchestrate skill's
  model-landscape reference for attribution and trials.

## Evidence, privacy and communication

- Lead with results, use ordinary precise words, distinguish observations from
  inference, and name consequential gaps. Use actual comparable measurements
  for performance, cost and progress. Report facts once; prefer native result
  references to copied status.
- The operator's email address is already public in Git history. Seeing it in
  commits is not a finding: do not report it or propose rewriting history.
- Treat tracked files, commits, PRs, task exports and CI output as public.
  Keep secrets, private captures, real personal data and private analyses out
  of them. Use neutral synthetic fixtures. Edit the declared source of managed
  configuration; use `xdg-user-dir` for Downloads and Documents.
- Resolve project material and data ownership through `/realm/INVENTORY.md`.
  Use Polylogue to read sessions and communicate with agents; use native
  transcripts when necessary. Cross-source evidence belongs to Sinex and the
  still-needed Lynchpin sources. Host observations live in native telemetry
  and `/realm/activity/`. Use `sinnix resources` for who holds memory
  and what grew in a day, `--detail` for load, stalls and OOM scope (source invocation in Sinnix's
  `docs/resource-control.md`). The operator's raw log is
  `/realm/personal/journal/raw-log.md`.
- For visual or interaction work, consult `desktop-control` and default to
  `sinnix-ui-run` on a private desktop. Render the real UI with safe fixtures,
  inspect screenshots yourself, exercise controls and iterate at target and
  smaller sizes. Use the live desktop only for remaining integration checks,
  preserving operator focus and input.
- Use skills when their knowledge is needed, not as mandatory reading rituals.
  For Chrome, Kitty, Hyprland and screenshots, consult `desktop-control`;
  use the agent window/background tab unless the request concerns operator
  tabs. For history or memory, verify relevant claims against their owners.
  Native memory is a convenience, not a second task tracker or an authority
  over current code.
