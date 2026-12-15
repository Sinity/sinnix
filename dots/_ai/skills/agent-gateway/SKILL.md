---
name: agent-gateway
description: Use Sinnix Agent Gateway to read projects and files, inspect the workstation, or run and follow declared operations over MCP.
---

# Agent Gateway

Use the named MCP tools. The client gets their schemas from `tools/list`.
Locally, run `sinnix-agent-gateway call <action> --input '<json>'` or
`sinnix-agent-gateway manifest --tool <action>`.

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
If the client has cached an older manifest, use `shell.run` with the
same AgentCTL arguments after checking the installed CLI version with
`agentctl agent --help`.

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
