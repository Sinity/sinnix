---
name: agent-gateway
description: Use Sinnix Agent Gateway for project status, active agents, what to continue next, workstation inspection and declared operations over MCP.
---

# Agent Gateway

Use the named MCP tools. The client gets their schemas from `tools/list`.
Locally, run `sinnix-agent-gateway call <action> --input '<json>'` or
`sinnix-agent-gateway manifest --tool <action>`.

## ChatGPT instructions

```text
For questions about my computer, projects, agents, progress, what to do next or where to resume, first discover the enabled Sinnix Agent Gateway tools. Skip this for unrelated questions. Verify access with a small read. Resolve the project and active work from current evidence. Treat remembered IDs as leads. If several sessions fit, label the candidates and ask before acting on one.

Start with projects.context for a named project. Check each component’s availability and date even when the call succeeds. If incomplete, use the relevant owner directly. Use Beads for obligations, Polylogue for conversations, Sinex for captured evidence, live agents and jobs for execution, Git and the forge for delivery, and test results or installed behavior for verification. Report these separately. Distinguish the time of a read from the latest indexed evidence.

Check nested results. An empty answer, missing coverage, a timeout and a permission denial mean different things. Narrow oversized reads. Follow original sources when available. Respect denials. Use a local executor only for an authorized capability missing from direct tools. Status requests are read-only. Do not start workers, builds, refreshes or paid calls to answer them.
```

## Interactive reads

Resolve an unknown checkout with `projects.list`. `projects.context` lists
live owners working in the project's checkouts separately from queued jobs;
read one with `agents.peek`. Its `hosted` part and `cloud.list` hold the Codex
and Claude sessions that run at a provider, as they were at `as_of`. To look
again or to answer one, use `operations.run` on `sinnix` with operation `cloud`
and arguments `["refresh"]` or `["send", SESSION_ID, "--message", TEXT]`.
If your tool list lacks `agents.*` although
`projects.context` reports owners, the client cached an older manifest:
refresh the connector rather than infer that no owner exists. For a missing job
component use `jobs.list` scoped to the project, then inspect the relevant
result. When a Beads list exceeds the response limit, try a narrower
summary or `beads.get` with a project and unique `title_contains`. An
ambiguous title needs another distinguishing fact. For a brokered call
inspect the nested response for an upstream error before quoting it.
A missing session tool limits what you can establish about live ownership.

## Campaigns

For a new engineering campaign, read each project's AGENTS.md with
`projects.read_many`. Agree on scope, completion and boundaries with the
operator. Check `agents.list`, then use `agents.start` once per independent
owner with the project ID, name, brief and a distinct idempotency key.
Optionally select one bead, label or parent. Use `agents.peek` to verify
the first screen. Report `agentctl attach NAME` for steering or
`agentctl watch NAME` for observation. A terminal can be waiting for
input. Its existence alone establishes no progress. Do not launch a
replacement on timeout or reboot. Inspect the receipt and live owners.
For retained evidence use `agentctl project path PROJECT analysis`.
During a measurement, read owners with `agents.list` and jobs with
`jobs.list` or `jobs.get`. For steering use `mcp.change` with a unique
idempotency key, target `polylogue` / `polylogue_act` and arguments
`{"arguments":{"selection":"session:ORIGIN:ID","steps":[{"verb":"send","text":"MESSAGE"}]}}`.
Check the nested delivery result before retrying. These calls bypass the
build queue. If owner tools are missing from a cached manifest, use a
standalone `shell.run` argv such as `["agentctl","ls"]` or
`["agentctl","job","list","--active"]`. Filter the response locally.
Pipes, command chains and project scripts wait behind measurements.

- Use `projects.context` for current Git, Beads and job evidence about one
  project. Use `projects.diff` for its changes and `projects.read_many` for
  several files in a checkout. Use `machine.units.get` and
  `machine.units.logs` to inspect services.
- Use `mcp.tools` with `server=polylogue` or `server=sinex` to find upstream
  tools, then use `mcp.call` with the owner's arguments.
- Use `operations.run` for declared jobs and `shell.run` for remote commands.
  Pass the returned target to `jobs.wait`. It carries the queue's numeric
  `task_id` and the stable string `job_id`. Reuse the returned output offset
  to read only new bytes if the job is still running.
- Use `results.get` for retained snapshots and `artifacts.read` for large
  results. Follow the returned cursors and offsets.
- Supply an `idempotency_key` for changes. When a response is lost, use
  `audit.operation` with the action and key to recover the receipt before
  retrying. For file changes, pass the observed revision or content hash as
  the precondition.

See `docs/agent-gateway.md` in Sinnix for deployment and client verification.
