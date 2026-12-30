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

Start anywhere. Resolve `agentctl project list` and read
`agentctl project instructions PROJECT`. Use the agreed scope to launch
directly. Check `agentctl ls` for existing owners and `agentctl cloud list`
for hosted sessions first. Never dispatch
work just because the queue is nonempty. Describe the agreed stopping
condition in the brief. Use hosted sessions only within the operator’s
publication and disclosure scope. Keep work on this host when it needs private data
or host-only checks, and for landing.

### Hosted sessions

```sh
agentctl job start sinnix cloud -- codex polylogue --brief 'Fix the parser and push it' --result-branch codex/parser
agentctl cloud list                 # what needs somebody, from recorded evidence
agentctl cloud refresh              # look at the sessions now
agentctl cloud send SESSION_ID --message 'Also cover the empty file'
agentctl cloud ack SESSION_ID       # reviewed
```

Push the intended base first. A hosted session sees GitHub, not local edits,
local MCP servers or credentials. Its brief leaves this host, so put no
private material in it. Name every repository and permission that the work
needs at launch. A session that asks for more later waits until somebody opens
it, and Claude's client does not report that. `quiet` in the list is the sign.

The receipt keeps the provider's session ID. Use that ID to follow the work,
since the local client can end while the remote task continues. An ended client,
an ended turn, a pushed commit and passing checks are four separate facts. After
an uncertain or failed submission look at the receipt, the session and the
result branch before anything else. Never submit again while the first one may
be running, and do not switch to a local run on your own. A pushed branch is a
proposal: a local owner reviews, checks and lands it. See Sinnix's
`docs/hosted-work.md`.

### Local owners

Each local owner runs an interactive Claude Code or
Codex CLI in a private tmux server under the user's agent CLI slice.
These are alternative examples with an existing selection in Beads.

```sh
agentctl start polylogue archive query --label campaign --brief 'Consolidate duplicate read paths'
agentctl start polylogue storage --harness codex --parent project-abc
agentctl start polylogue reader --bead project-xyz
agentctl start polylogue scout --interactive --harness codex
```

Replace the project ID with a checkout path for intentional isolation. One `--brief` alone can specify a
bounded outcome. `--model` and `--effort` override the harness defaults. Choose capability by
the judgment required, following the current Model selection section in the
shared operator instructions. Set the model and supported reasoning effort
explicitly for substantive dispatches, including audit-only assignments.
Check actual routing and the [model notes](references/model-landscape.md).

```sh
agentctl ls
agentctl peek archive
agentctl watch query
agentctl attach archive
```

`start` checks for a new Claude brief or a Codex check-in. Codex can
return `starting` after ten seconds. Refresh `agentctl ls` to find its
session before sending a message. If either CLI shows a trust or permission
prompt, report it to the operator and never answer it. The operator
can steer in the native prompt with `attach`. Press Ctrl-b then d to detach.
Interactive launches and bare resumes stay open until you exit the CLI. `watch` attaches read-only. Never type blindly
into a peer's terminal.

Owners run `agentctl agent identify` in their own shell. The identified flag
records that check-in only. The command lists project peers across worktrees.
Refresh `agentctl ls` to identify overlapping edits or deployments.
Submit ready work directly to the landing service. The queue handles
capacity across owners. Do not wait for a peer to release a check slot. Use the native reference in `agentctl ls`
with `polylogue session:ORIGIN:ID send 'TEXT'` for peer messages. Check the
conversation if delivery is uncertain. Queuing alone proves no action. Ask
the delegating owner to reach its own native child helpers through the
harness. Give independent work its own terminal.

Use `agentctl project path PROJECT analysis` for evidence worth keeping.
Do not derive the project home from a worktree. For ChatGPT, use the
gateway's `agents.list`, `agents.start` and `agents.peek`. Return the owner
names and attach commands. Stop after the requested launches and initial
checks unless the operator asks for ongoing monitoring.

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

## Finish a scoped assignment

The launching session may already be gone. Finish your helpers, wait for
your jobs and confirm any handoff with the peer taking it. Remove your
scratch and retire published temporary worktrees you created with
`agentctl worktree clean PROJECT --path PATH`. Leave shared checkouts alone.
Record unresolved dependencies on the original issues and release claims
you can no longer advance. Keep the terminal open while waiting for work
you still own, an answer or a peer.

After reporting the result of a brief or Beads selection, end the final
answer with a line containing only `Finished NAME.` (substitute the actual
owner name from identify). This signals that it is safe for the Stop hook
to exit the native CLI. Never use it for an intermediate turn. The hook
keeps the session open if it detects claims, active jobs, a prompt or
attached clients. An idle session alone does not establish completion.

## Recovery

After a CLI exit or reboot, reconcile its session and claims. Find the ID
in Polylogue or the harness and use the same name and checkout with
`agentctl start PROJECT NAME --resume ORIGIN:UUID`. A resumed CLI can
wait at the prompt. Supply `--brief` for an explicit next turn. An idle
terminal, missing process or ended chat alone does not determine work status.

AgentCTL has no persistent queue or restart
daemon. It leaves the current campaign intact and claims work only through
owners that actually take a turn.
