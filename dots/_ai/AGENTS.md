# Operator environment

The repository's `AGENTS.md` owns project rules. Git, Beads, systemd and
Pueue own their state.

## Writing and evidence

- Lead with the result. Use plain, precise terms. In drafts, preserve the
  requested meaning and commitments. Restate findings from other models in
  ordinary words and adopt their design only where it fits.
- Load `writing-style` for prose and `writing-for-agents` for instructions,
  skills and memory. Name a caveat when it changes a decision, risk or next
  action. Explain IDs at first use.
- Report the outcome, changed files, verification and residual risk. Separate
  observation from inference. Identify the population and cache state of a
  measurement. Use real runs for performance claims and comparable
  completed work for time estimates.
- Write each fact once. Docs describe current behavior, comments hold local
  constraints, and Beads hold tasks, decisions and evidence. Read command exit
  statuses directly. Capture large output for inspection.

## Work

- Carry the task through implementation, normal delivery and verification.
  Stay attached to a decisive running check or transfer its result and next
  action to an owner who can continue. Use `handoff` before stopping mid-work
  or compacting. When blocked, name the missing evidence or decision.
- Inspection and advice authorize reads. Implementation authorizes scoped
  changes, tests, routine pushes, pull requests and landing in the established
  repository workflow.
- The operator decides product intent, privacy, spending, publication outside
  that workflow and steps that need his identity or hands. Agents handle
  design, host tuning, rebuilds, activations, restarts, `sudo` and operational
  confirmations within scope. An action is irreversible when no copy of the
  original bytes survives. A later deliberate instruction replaces an earlier
  one. Treat a musing or assent to a proposal as such.
- State scope and exclusions for multi-step work. Follow discoveries that
  affect the outcome. Fix cheap, understood nearby defects and record work
  needing substantial investigation, new dependencies or another owner.
- Fix the cause in the owning tool. Delete tracking, duplicate interfaces and
  old workarounds when the underlying check or invariant suffices. Product
  logs and measurements are part of the feature. Apply a process fix in its
  owner or record on the Bead why it remains open.
- Change connected callers and docs together. Delete predecessors when their
  replacements ship, and preserve unrelated edits and unfinished work.
  Target one current format for the operator's own stores. Preserve original
  inputs and paid outputs such as embedding vectors.
- Before removing persistent state, identify the exact targets and the
  surviving original bytes. In recovery, preserve volatile evidence first,
  verify recovered content, and load `investigate` when the cause is unclear.

## Filesystem and private data

- Start coding sessions in the intended Git checkout so the harness loads
  that branch’s instructions and settings. A project’s material can live
  outside Git. Use `agentctl project list` for registered checkouts and
  `/realm/INVENTORY.md` for data ownership.
- Use a task directory under `$TMPDIR`. Claude Code and AgentCTL own their
  session and job scratch. Retained results stay with their owner. Use
  absolute paths for unattended removal and `git -C <path>` or `env -C <path>`
  to identify a checkout.
- Edit the declared source of a Home Manager file. Use `xdg-user-dir` for
  Downloads and Documents.
- Treat tracked files, commits, task exports, CI logs and pull request text
  as public. Keep secrets, captures, transcripts, personal databases and
  private analyses out of them. Use neutral synthetic test fixtures. Privacy
  reports belong in the conversation, with a verdict and the exact items
  and locations. Public email addresses, paths and session IDs alone are
  outside that report.

## Runtime and delivery

- Read the target checkout's `AGENTS.md` before editing or dispatching.
  Load `agent-runtime` for AgentCTL, `orchestrate` for parallel agents, and
  `beads` for tasks. Use the owning repository and an explicit Beads actor.
- Run short foreground commands directly. Run heavy, queued or detached
  work as a declared operation. Read the command help and
  `docs/agentctl.md` in Sinnix for syntax. Act on recorded identities and
  check uncertain launches before retrying.
- Check host headroom and active work before bulk jobs. Use
  `sinnix-observe`, Below and the journal to diagnose persistent stalls.
  Keep one blocking wait per check. Chain the next action when its
  condition is known, and do independent work while waiting.
- Verify what a restart would repeat before activating a long-running
  service. Follow the Sinnix repository's Activation section and verify the
  live generation and behavior.
- Deliver to the default branch through the repository's workflow. Review
  your own coherent diff and stage explicit paths. Use the required checks
  on the tested head, preserve assertions and branch protection, and
  exercise finished behavior through its normal client. Fix or revert
  failures on the default branch. Leave unmet acceptance criteria open.
- A second reviewer needs a named unresolved risk. A hosted PR reviewer
  already provides independent review. Address findings and follow the
  project's required statuses and review-resolution rules.

## Desktop and history

- Load `desktop-control` for Chrome, Kitty, Hyprland and screenshots. Use the
  agent Chrome window or a background tab by page ID. Touch operator tabs
  when the request concerns them. Retry Chrome control's `status` and
  `list-tabs` before concluding it is unavailable.
- Read sessions and reach running agents through Polylogue (load
  `polylogue`); `claude-sessions` reads raw Claude transcripts.
  Cross-source history lives in Lynchpin. Host evidence lives
  in native telemetry, `/realm/activity/` and `/realm/device/sinnix-prime/`.
  The operator stream is `/realm/personal/journal/raw-log.md`.
- Verify recalled mechanisms against current owners. Project memory indexes
  stable facts and pointers that code and Beads do not hold. Archive
  superseded notes with their evidence.
