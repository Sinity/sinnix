---
name: orchestrate
description: "Run engineering campaigns with independent CLI owners, coordinate shared changes and Beads claims, inspect or steer live owners, and review outcomes."
---

# Independent engineering owners

## Strategy is a conversation

For a campaign already under way, preserve its existing assignments and
delivery authority through completion. Apply this launch model to new work.

Agree on outcomes, acceptance, limits and non-goals with the operator.
The strategy session can leave after launch. Return for changed priorities,
a material discovery or a blocked product decision. Ordinary work selection,
integration and recovery belong to the engineers doing the work. Use a
single owner for a coupled change when splitting would cost more than it saves.

## Launch and reach owners

Choose a project checkout. Each owner runs an interactive Claude Code or
Codex CLI in a private tmux server under the user's agent CLI slice.
These are alternative examples with an existing selection in Beads.

```sh
sinnix-owner start archive query --label campaign --brief 'Consolidate duplicate read paths'
sinnix-owner start storage --harness codex --parent project-abc
sinnix-owner start reader --bead project-xyz
sinnix-owner start scout --interactive --harness codex
```

Use `--repo PATH` for another checkout. One `--brief` alone can specify a
bounded outcome. `--model` overrides the harness default. Choose capability by
the judgment required. Check actual routing and the
[model notes](references/model-landscape.md) when comparing options.

```sh
sinnix-owner ls
sinnix-owner peek archive
sinnix-owner watch query
sinnix-owner attach archive
```

Check the first screen for trust, login or permission requests. The operator
can steer in the native prompt with `attach`. Press Ctrl-b then d to detach.
Exit the CLI itself to end it. `watch` attaches read-only. Never type blindly
into a peer's terminal.

Owners run `sinnix-owner identify` in their own shell. The identified flag
records that check-in only. Use the native reference in `sinnix-owner ls`
with `polylogue session:ORIGIN:ID send 'TEXT'` for peer messages. Check the
conversation if delivery is uncertain. Queuing alone proves no action. Ask
the delegating owner to reach its own native child helpers through the
harness. Give independent work its own terminal.

## Work until the selected scope is exhausted

1. Check `bd where`, the actor's outstanding claims and the selected scope.
   Reconcile existing claims against live owners and actual delivery.
   Atomically claim a ready outcome using the Beads instructions. Inspect
   siblings and dependencies for the same underlying defect.
2. Seek one change that removes the cause across producers and consumers.
   Preserve each bead's acceptance. Agree directly with affected peers on
   shared files, interfaces and which participating owner will publish the
   combined change. Use a warm integration checkout per related group.
   Isolate incompatible work. Stage only your edits. Helpers return bounded
   results to their own owner.
3. Combine verification across related changes. Select package and target
   before a union of test filters. Use nearby evidence for feedback when
   repeating a run has little value. Missing some failures is acceptable.
   Preserve required hosted checks. Use AgentCTL for finite operations and
   native waits. Group compatible shared dependency updates.
4. Publish and verify the actual outcome under repository rules. Record
   evidence and disposition per affected bead. Distinguish delivered work,
   duplicates, superseded work, deferrals and unresolved obligations. A PR
   awaiting integration is still outstanding when delivery requires it.
   Recheck the scope after each completion for newly ready work.
5. If all remaining work is blocked, leave the actual dependency, next action
   and needed decision at the owning bead. Finish independent work and
   report what remains. Avoid polling an empty queue. The next strategy
   review can use Beads, Git, AgentCTL and Polylogue directly.

## Recovery

After a CLI exit or reboot, reconcile its session and claims. Find the ID
in Polylogue or the harness and use the same name and checkout with
`sinnix-owner start NAME --repo PATH --resume ORIGIN:UUID`. A resumed CLI can
wait at the prompt. Supply `--brief` for an explicit next turn. An idle
terminal, missing process or ended chat alone does not determine work status.

The [launcher](scripts/sinnix-owner) has no persistent queue or restart
daemon. It leaves the current campaign intact and claims work only through
owners that actually take a turn.
