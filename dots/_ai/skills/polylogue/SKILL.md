---
name: polylogue
description: "Query past AI sessions through Polylogue, message another running agent session and check delivery, or develop Polylogue itself: ingestion, queries, CLI, MCP, daemon, verification."
---

# Polylogue

Polylogue archives AI conversations and agent sessions. The installed
`polylogue` command uses the live archive, shared with the daemon, hooks,
browser host and `mcp-polylogue`.

## Read history

1. The MCP server exposes `polylogue_read`, `polylogue_write` and
   `polylogue_act`. The tool schemas name operations and step fields; `help`
   with a verb as `topic` gives that step's field types and allowed values.
   For CLI syntax, use `polylogue --help` and `polylogue help read`.
2. Put the quoted selection first, then the verb and its options. Use
   `polylogue 'repo:NAME since:7d'` to list sessions, or
   `polylogue 'session:ORIGIN:ID' read --view dialogue` to read one session.
   Keep returned IDs intact, including colons.
3. Follow the returned continuation through the relevant messages before
   making a claim about prior work. A reply's `next: LABEL: CALL` lines run
   unchanged; a step's cursor stays inside that step. Ask for
   `format: "json"` only when a program needs the structured answer. Check `polylogue status --json` for
   freshness when a result is incomplete or empty. When the archive cannot
   serve Claude history, [claude-sessions](../claude-sessions/SKILL.md) reads
   the original transcripts.

## Reach another session

1. Find it: `polylogue running` lists live sessions with their directories.
   Address a main session; a subagent cannot be addressed.
2. Send with a `send` step of `polylogue_act`, so the message is authored by
   you. From a subagent, the command line (`polylogue 'session:ID' send`)
   records your parent session as the sender. Add `--dry-run` (MCP:
   `dry_run`) to see the route without sending.
3. Write for the recipient. An idle Claude Code session here starts a turn
   on your message at once, so send only what it needs to act on and say
   whether you want a reply.
4. Read the outcome. Idle Claude Code: the send waits up to 3 s and
   replies `in_conversation` once the session shows it. Busy: `prepared`,
   then `delivered` once, at its next tool result or prompt. Ended: resumed
   headlessly with your text, `started`. Later:
   `polylogue 'deliveries where id:DELIVERY'`. An `unknown` message may
   already be in the conversation: wait for its outcome instead of sending
   it again.
5. The recipient answers with a send or with a note replying to your
   message; `polylogue 'annotations where links_to:annotation:MESSAGE'`
   lists the notes, MESSAGE being the annotation the send's reply names. A
   message from a subagent names its parent as where a send goes.
6. Waking an idle or ended session and starting one are allowed only to the
   operator at a terminal and to an identified agent session. A command run
   from a queued job or a service is refused with a reason naming its
   kind; a busy session's mailbox still takes its message.
7. Codex sessions are not yet tested with real sends. A dry run shows the
   route: an ended one is resumed headlessly, a running one with Polylogue's
   hook takes the message at its next tool result or prompt. Check the
   outcome afterwards.

## Develop Polylogue

Read the target checkout's `AGENTS.md`, `README.md`, `docs/architecture.md`
and `docs/README.md`, then the design page for the area. The main repository is
`/mnt/nvme-1tb/development/project/polylogue/repo`. They own the current commands, crate
boundaries, archive schema and verification policy.

Use synthetic temporary archives. Run a checkout's binary explicitly with
its own archive when checking source changes; the ambient command is bound
to the operator's live archive. Builds and tests run through the checkout's
declared AgentCTL operations.

To read traces that are not the operator's own, such as a public dataset or a
colleague's export, start with `polylogue corpus datasets`; the checkout's
`docs/corpora.md` has the rest. Every later command needs `--corpus NAME`:
without it, it acts on the operator's archive. If the answer is `not_a_verb`,
the installed version is older than the feature.

`cargo xtask bench scale --out DIR` checks that delivery-history and
side-file path reads do not grow with history. It counts SQLite steps on
synthetic data in under a second, unaffected by host load; add a case there
for another read with that risk. To reproduce one
slow behaviour at two sizes (a growing file, copied prefixes, one huge output,
repeated media) use `bench case`, then `bench exponent`. For a synthetic
workload shaped like measured sessions, and what it can stand for, `bench fit`.
When a running
daemon answers slowly, export its own request samples with
`polylogue status --details --json | cargo xtask bench flight --out DIR`
(`missing flight samples`: that daemon is older than the feature). Both and
the paired benchmarks are in the checkout's `docs/testing.md`. Keep the
output private.

Sinnix owns installed commands, capture hooks, MCP launchers and the
`polylogue-live.service` user unit. A source edit changes nothing installed
until a Sinnix activation, which follows Sinnix `AGENTS.md`; then verify the
installed executable and live archive. Lynchpin reads its other owner-native sources independently; it has
no Polylogue archive or library dependency.
