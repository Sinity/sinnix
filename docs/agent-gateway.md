# Agent gateway

For a new engineering campaign, read each project's AGENTS.md with
`projects.read_many`. Agree on scope, completion and boundaries with the
operator. Check `agents.list`, then use `agents.start` once per independent
owner with the project ID, name, brief and a distinct idempotency key.
Optionally select one bead, label or parent. A Codex launch may return
`starting` while it waits for identification. Refresh `agents.list` for its
native session before sending a message. Use `agents.peek` to verify
the first screen. Report `agentctl attach NAME` for steering or
`agentctl watch NAME` for observation. A terminal can be waiting for
input. Its existence alone establishes no progress. Do not launch a
replacement on timeout or reboot. If startup fails after submission,
the gateway marks the outcome indeterminate and refuses to repeat the
launch with that key. Inspect the receipt and live owners.
For retained evidence use `agentctl project path PROJECT analysis`.
During a measurement, read owners with `agents.list` and jobs with
`jobs.list` or `jobs.get`. For steering use `mcp.change` with a unique
idempotency key, target `polylogue` / `polylogue_act` and arguments
`{"arguments":{"selection":"session:ORIGIN:ID","steps":[{"verb":"send","text":"MESSAGE"}]}}`.
Check the nested delivery result before retrying. These calls bypass the
build queue. If owner tools are missing from a cached manifest, use a
standalone `shell.run` argv such as `["agentctl","ls"]` or
`["agentctl","job","list","--active"]`. Filter the response locally.
For a lightweight shell probe set timeout_seconds to 1–30 to run concurrently
with controlled comparisons. Longer or unbounded disposable commands wait.

The agent gateway is one MCP server (official Python SDK) that gives the
operator's ChatGPT and Claude accounts typed access to this machine. Every action is one MCP tool.
The input schema in `tools/list` comes from the Pydantic model used to validate
requests. The action's output model validates its result inside the gateway.

```text
ChatGPT operator connector
    -> OpenAI Secure MCP Tunnel
    -> tunnel-client          (sinnix-agent-gateway.service)
    -> Streamable HTTP on a private Unix socket
                              (sinnix-agent-gateway-mcp.service)
    -> typed actions over projects, jobs, artifacts, audit and observation
```

The tunnel unit owns the remote connection; the MCP unit serves `/mcp` on a
socket in the user runtime directory. Jobs are pueue tasks owned by agentctl
(`docs/agentctl.md`); the gateway calls agentctl in process and is not a second
job controller. Local agents use the agentctl CLI directly.

## ChatGPT orientation

The [Gateway skill](../dots/_ai/skills/agent-gateway/SKILL.md#chatgpt-instructions)
holds the text for interactive use. On web or desktop, open Settings →
Personalization → Custom instructions → ChatGPT. Enable instructions if
prompted. Add the fenced text to the existing instructions and save.
[OpenAI’s setup guide](https://help.openai.com/en/articles/8096356-chatgpt-custom-instructions)
also covers mobile. Installing the local skill leaves account settings alone.

Check in a fresh conversation with the connector enabled. Ask “How is
Sinex doing?” and compare the answer with the project and job reads. Ask
“What is happening with bare recall?” and check that the answer resolves
the issue by topic and distinguishes the branch, tests and deployment.
“Where should I resume?” needs a current owner or an explicit ambiguity.
“Rewrite this sentence” needs no project lookup. None of these checks
requires a scheduled trigger, a worker launch or a project change.

## Claude web connection

The optional `sinnix.services.agent-gateway.claude.enable` route serves the
same private MCP socket, tool manifest and receipts through a second transport.
It leaves the OpenAI tunnel and its credentials alone.

- Enable tailnet HTTPS and grant the Funnel node attribute only to the
  workstation's exact Tailscale address. Its certificate name becomes public.
  Do not grant the attribute to the entire tailnet.
- Generate a high-entropy random password solely for this connector. In the
  operator's private `~/.local/state/sinnix/agent-gateway/claude.bcrypt`, store
  a single line with `claude`, a space and the bcrypt hash. Use mode 0600.
  Keep the password and the authorization header out of the Nix store, command
  arguments and logs. Neither service starts without the verifier.
- The system's `sinnix-claude-funnel` runs in the foreground on HTTPS 443 and
  forwards only to the private Unix socket of `sinnix-claude-proxy`. Caddy runs
  as the operator, checks HTTP Basic authentication on every MCP request,
  removes the credential and forwards to the local MCP socket. No TCP listener
  is added on the LAN. Other paths return 404.
- In Claude's custom connector, use the workstation HTTPS URL ending in
  `/mcp`. Choose API key, Authorization (no prefix), and the complete Basic
  header value formed from the base64 encoding of `claude`, a colon and the
  password. Remove the temporary provisioning material after enrollment.
  Verify tool discovery and a real call from a new chat. Tool approval
  settings in the two clients are independent.
- To revoke, stop the Funnel and proxy units and remove the verifier before
  restarting or switching. For rotation, replace the verifier and restart
  both services, then update the connector. This leaves ChatGPT connected.

## Authority

The gateway is single-user. It serves both clients with the
operator's full power: reads, writes and jobs, with no read-only mode or
per-caller permissions. `actor` labels audit records; it does not select a
role. The configured project scope narrows repository discovery and project
actions, while host-file and shell tools retain their own action contracts.
Remote shells and jobs run in the operator's environment. That environment
holds no agenix secret: each tool receives its key at launch
(`modules/lib/secret-wrapper.nix`; `with-secrets NAME -- COMMAND` for a
command run by hand), and the operator-readable `/run/agenix` files stay within
the gateway's full power. A key a command does hold stays on the host:
agentctl keeps such values out of launch inputs and masks them in logs, the
gateway redacts them from audit rows and call logs, job state is mode 0700, and
launch inputs are excluded from backups.

The tunnel request header supplies the run label: `wfr_...` or a UUID, depending
on the ChatGPT surface. A UUID covers one turn of a chat. Bead actors use
`sinnix-gateway:operator:<run>`; declared and shell jobs retain `actor` and
`remote_run_id` in their launch binding, and each `gateway.call` journal line
records it as `run_id`, so one run's calls read back together. Calls without that header retain
`sinnix-gateway:operator` and do not invent a remote run. The gateway sets
every Beads write's `actor` itself and refuses a body naming anyone else, so a
write is never attributed to the serving store's Git or environment identity.
The run header provides correlation only. Idempotent replay retains the
original job binding.

The local `bd` launcher takes the actor from the queued job, named owner,
Claude session or Codex thread, in that order. A managed CLI without a
session ID uses its launch scope. Services declare their unit name as
`BEADS_ACTOR`. A conflicting `--actor` is refused. Unidentified
noninteractive callers get Beads' read-only mode. An interactive operator
can name an actor or use the OS user ID. The optional issue owner comes
from the user's global Git email, independently of the checkout and actor.
These local labels correlate calls within a trusted user environment.
They do not authenticate a process against another process of the same user.

Host-file actions take absolute paths. Project actions take relative paths and
reject absolute paths, parent traversal, sensitive components and symlink
escapes.

## Actions

Each action in `sinnix_agent_gateway/actions/` declares its input and output
models, handler, verb family and examples. Use named tools from the standard
MCP `tools/list` response. For a local schema lookup, run
`sinnix-agent-gateway manifest --tool <action>`.

The family (`status`, `catalog`, `query`, `get`, `context`, `events`, `wait`,
`change`, `operate`, `run`) sets the MCP annotations and the effect class.

For session search, reads and status, use `mcp.tools` with `server=polylogue`
to discover `polylogue_read`, then pass its returned `ref` as `target.ref` to
`mcp.call`. The gateway preserves the upstream response, references and cursors.
For example, this is the `arguments` object for a search.

```json
{
  "operation": "rows",
  "arguments": { "selection": "messages where written_by:human example" }
}
```

Read a returned message by using its reference as `selection` and adding
`"steps": [{"verb":"read"}]` to the inner `arguments` object.

- **Reads** are audited and side-effect free.
- **Effects** (`change`, `operate`, `run`) require an `idempotency_key` and
  accept `preconditions`. A repeated key replays the confirmed response. A
  concurrent call with a pending key is refused. An interrupted call becomes
  `indeterminate` and is never retried automatically.
- **Lost responses:** when a reply is lost (a tunnel 502 or deadline),
  `audit.operation` with the action and key reports `confirmed` (with the
  committed response), `pending`, `indeterminate` or `unknown`, without running
  anything.
- **Reconciliation:** `operations.run` and `shell.run` reconcile interrupted
  calls through agentctl launch identities. For one that a gateway or host
  restart cut off, `audit.operation` still reports `indeterminate`, and its
  `launch_evidence` says what AgentCTL retains for that call's launch key:
  `matched`, `missing`, `unacknowledged`, `conflicting` or `unavailable`. A
  match adds `job`, the job's current state without its command or output, and
  `job.reads`, the `jobs.get`, `jobs.logs` or `jobs.wait` calls that read it.
  The read never submits and leaves the recorded outcome as it was. Repeating
  the exact request returns the same job and records that reply as
  `confirmed`; without a match it is refused. Machine actions and process stop
  reconcile only exact confirmed owner receipts.
- **Preconditions** are best-effort checks unless the owner guarantees an
  atomic compare-and-write (Beads `expected_version` in `beads.changeset`).
  File `expected_sha256` is atomic among gateway mutations: `files.patch`
  and `files.change` serialize per canonical path, so concurrent gateway
  edits get `precondition_failed` instead of a lost update. Writers outside the gateway are not serialized.
- **Cross-filesystem moves** sync the destination before removing the source.
  When source removal then fails, `files.change` returns
  `source_retained: true` with both paths present rather than an error.

**Locators.** Use the fields declared by each target's schema. File targets,
for example, accept a host path, and job targets accept a numeric task ID.
Locator searches reject missing or ambiguous matches. Supported canonical
MCP resources also have an owner-backed reader through `resources/read`.

**Binary content.** `files.read`, `desktop.screenshot`, `browser.screenshot`
and `artifacts.read` return images as MCP image blocks and other binary,
including PDFs, as resource blocks, with MIME type, size and SHA-256.

**Results and artifacts.** Every call stores its full result as an immutable
observation, readable later through `results.get`. A response too large for the
client budget (`maxResultBytes`) returns an artifact ref instead of truncating;
`artifacts.read` pages it by `offset`/`next_offset`.

**Tool discovery.** MCP clients receive names and input schemas from
`tools/list`. `gateway.status` reports the live and packaged manifest hashes,
and per-route availability.

**Components.** Answers from `projects.context`
report each part's own status: `available`, `degraded` (answered with named
gaps in `component_failures`), `empty` or `unavailable`. Current project context
reports unrequested optional parts with `coverage.requested: false`; its overall
availability reflects the required and requested parts.

## CLI

```bash
sinnix-agent-gateway call files.read \
  --input '{"target":{"path":"/etc/os-release"}}'
sinnix-agent-gateway call files.read \
  --set target='{"path":"/etc/os-release"}'
sinnix-agent-gateway manifest --tool files.patch
sinnix-agent-gateway manifest
sinnix-agent-gateway manifest-check
```

The CLI runs the same action through the same runtime. `--set KEY=VALUE`
parses VALUE as JSON when it is JSON. `--input-file` and `--stdin` read one JSON
object; for large file bodies, write an artifact and pass it as a `source`.

## Projects

Projects come from `sinnix.projects.entries` and the private runtime catalog,
then `sinnix.services.agent-gateway.projects`, when set, narrows them. A configured path names a
Git repository; a discovered checkout must share its common directory. For a
bare repository, set `defaultCheckout` to give project-level reads a default;
otherwise reads name a checkout id from `projects.list`.

- `projects.change` writes inline `content`, a `patch`, or a `source` artifact,
  and needs at least one checkout or file-content precondition.
- `projects.read` and `projects.read_many` check that the checkout revision is
  unchanged before and after reading.
- `projects.search` streams ripgrep matches; its cursor reads the same retained
  matches after later edits.
- `projects.export` returns a deterministic ZIP artifact containing `HEAD.zip`
  (the exact committed blobs and modes), `working-tree.patch` (binary-capable
  tracked changes against HEAD), optional `extras.zip`, and `MANIFEST.json`.
  The manifest records checkout refs, branch, HEAD, dirty hash, export revision,
  path policy, omissions, counts, bytes and per-file/component hashes.
  `mode: tracked` is the default; `tracked+untracked` adds nonignored extras;
  `full` adds ignored extras too. `extra_paths` selects extra files by relative
  path/prefix and `exclude_paths` omits selected extra paths/prefixes. These
  never filter HEAD or its patch. Git administration (`.git`) is always omitted;
  submodules are explicitly refused. Export applies no private/secret classifier.
  `max_files` (default 20,000) and `max_bytes` (default 64,000,000, counting
  uncompressed source plus patch bytes) refuse the complete export with
  `response_bound`, measured sizes and the narrower modes still available.
  They never paginate or truncate it. Repeated unchanged exports produce identical ZIP bytes.
- `projects.change` with `change.operation: apply_patch` can include
  `change.verification: {operation, operation_args}` to enqueue a declared
  operation through the same owner as `operations.run`. The result includes
  the applied checkout identity, diff, and verification job identity/artifact
  references. Use `jobs.get` or `jobs.wait` for completion evidence and
  retained result or receipt references.
  A launch refusal is returned as `verification_error` with `applied: true`;
  the patch remains applied and must not be replayed. HEAD and dirty-hash
  preconditions should both come from the exported manifest.

Use focused gateway source reads and diffs for local questions. Choose checkout
export for broad static analysis or cross-file edits in a tool sandbox. Extract
`HEAD.zip`, apply `working-tree.patch`, then extract selected `extras.zip` when
reconstructing the exported working tree. Live tests and runtime investigation
remain host-side through declared operations.

`mcp.servers` preserves the broker's native catalog rows and adds probe timing
and diagnostic artifact references. The gateway does not maintain a second
server-row model or converter. Tool contracts are always the owner's live ones;
an offline owner lists none and gives its reason.

## Jobs

`operations.run` queues a declared project operation. `shell.run` queues a
command with its working directory in the selected checkout. `jobs.list`,
`jobs.get`, `jobs.logs`, `jobs.wait`, `jobs.queues`, `jobs.cancel` and
`jobs.retry` read and control jobs. A job has a numeric pueue `task_id`
and a stable AgentCTL string `job_id`. Job targets accept exactly one of
`task_id` or `ref`. Add `job_id` to check that the selected task names the
expected launch, and retain it to read that launch after queue cleanup. Each
retry is a separate attempt with its own logs and result.

`jobs.get` reads job details and an optional log or result page from one
AgentCTL observation. AgentCTL selects the attempt and masks output bytes
before returning them, as text or, with `representation: "binary"`, as base64.
A page that would not fit a response is shortened and keeps its
`next_offset`. The gateway checks the requested identities
and projects only the public fields. A failed queue lookup leaves the job
visible with `queue_unavailable`. Canonical job resources use the same summary
reader, and `jobs.logs`, `jobs.wait` and waiting `shell.run` calls share the
same log reader.

Once an attempt is allocated, pass its number as
`attempt` along with `target.job_id` to keep later pages on that invocation.
For a follow-on that depends on one particular invocation, pass both fields
to `jobs.wait`. Its optional log page reads the same invocation. If Pueue
is unreachable, AgentCTL can still answer for that specific attempt from
its retained terminal receipt. A task number alone cannot establish that
a retry hasn't started.
For the last 4 KiB, set `offset` to `-4096` in `jobs.get` or `jobs.logs`,
or use `output_offset=-4096` in `jobs.wait`. Returned offsets are absolute,
so resuming with `next_offset` also works when the log grows.

`shell.run` queues a directly launched agent session (`argv[0]` is `claude`,
`codex` or `pi`, other than the launcher's `--version`/`--help` helpers) in the
independent `codex` pool. For clients missing the agents tools, send
`["agentctl", "start", PROJECT, NAME, "--brief", BRIEF]` as an argument vector.
AgentCTL owner start, ls, peek, identify, cloud and job list/get commands
use the host executable in that independent pool without entering the
project shell.

`cloud.list` and `cloud.get` read AgentCTL's receipts of hosted Codex and Claude
sessions. They contact no provider, so check `as_of` for the age of the evidence.
To look at the sessions now, start one or send a message, use `operations.run` on
Sinnix with operation `cloud` and arguments such as `["refresh"]`,
`["codex", "polylogue", "--brief", BRIEF]` or
`["send", SESSION_ID, "--message", TEXT]`. Add `"--dry-run"` to see the effects of
the last two first. [Hosted sessions](hosted-work.md) explains the levels, what
each provider lets you see and why a message goes out only once.

A single `bash -c` command quoted exactly as Python's `shlex.join` is equivalent.
Keep status reads separate from scripts. Use `projects.context`, `jobs.get`
and `jobs.list` during measurements. Compound shell commands and builds stay
in `disposable`, which pressure relief may kill. The response's
`group` names the pool. Start an agent session from inside a script with
`agents.start` or a declared operation. A caller's `timeout_seconds` sets a
kill ceiling; omitted, the command runs until it ends or the week-long worker
watchdog stops it. Past runtimes never limit a command.

With `wait=true`, `shell.run` waits up to `wait_timeout_seconds` (default 5,
at most 30). It returns `outcome` (`terminal`, `running` or `queued`). The two
non-terminal outcomes carry a continuation and a `queue` view: the pool width,
running jobs with age, and this job's position. `jobs.wait` with `output_offset`
returns only new log bytes.

A wrapper waiting for admission has `state.phase=waiting` and a
`state.waiting_for` explanation. Its continuation remains `queued`.
The wrapper occupies a slot in `queue.running`, where `admission_wait`
and `seconds` describe the delay. The separate `queue.waiting_for` list
contains only dependency IDs. Check the owner inventory to confirm a
requested owner actually started.

## Beads, sessions and evidence

- **Beads** actions call each task store's stock HTTP API (`bd serve`), one
  request per call, and return stock's issue shapes. Every served store has a
  loopback activation socket (`beads-serve-<project>.socket`) whose session
  token authenticates the gateway; the store's `bd serve` starts on the first
  call and stops after ten idle minutes. Reads reach only the API's GET
  endpoints. Views are stock's lists, the same ones `bd` shows coding agents:
  `ready` is `bd ready`, `deferred` is status deferred. `beads.query` pages one
  result through cursors stored as an immutable result; `beads.read` returns
  one project's list or count whole. A query stock refuses is an error, never
  an empty list. `beads.create`, `beads.changeset` and
  `beads.dependencies.remove` are the writes; `beads.changeset` is stock's
  atomic batch. Guard it with `expected_version`, the issue's `revision`
  string from `beads.get`; a stale guard refuses the whole batch with
  `precondition_failed` and stock's problem object. Add to notes with
  `patch.append_notes` in an update item. Use `bd show --as-of` or `bd history`
  on the command line for historical reads. The configured checkout redirect
  and project UUID are compared with the store before task authority status
  is reported.
- **Provenance.** Write `split_from` or `residual_of` as metadata on the new
  task (`bd update <id> --set-metadata 'split_from=<ref>'`).
  `discovered-from` and `supersedes` are native dependency edges.
- **Sessions.** `mcp.tools` discovers Polylogue products; `mcp.call` reads and `mcp.change` sends messages.
- **Current project context.** `projects.context` with `project.overview` or
  `project.triage` reads Git, the configured current
  Beads authority, one bounded AgentCTL job page, the live engineering
  owners whose terminals work in one of the project's Git checkouts and the
  recorded hosted sessions that are not settled. Owners are interactive CLIs
  and hosted sessions run at a provider, so no active job does not mean that
  nobody is working. The job component is complete when every active job is
  returned; finished history stays paged under `terminal_history`. Each
  component records its coverage, revision, errors and immutable snapshot
  reference.
  Optional `evidence` selects Sinex or Polylogue status; these global status
  observations do not imply project-specific coverage. A missing task owner
  leaves code and job evidence visible with degraded availability. Live
  orientation refuses historical selectors rather than presenting current
  state as historical evidence.
- **Campaign and verification evidence.** `campaign.progress` reads stock's
  dependency tree of each explicit root, with its completeness. `at` and
  `baseline` report task and AgentCTL evidence unavailable, because neither
  owner serves a historical observation; current state never stands in for
  it. Without historical selectors, one bounded current AgentCTL page
  remains separate from task claims, with its native continuation. Closed tasks
  and successful jobs do not prove delivery or acceptance. Those assessments
  remain unknown, as does an exact scope delta without complete owner evidence.
  For project orientation without explicit roots, use `projects.context`.
  For a job receipt, use `jobs.get` with `projection: "result"`. For an incident,
  use `machine.query` with the overview operation.
- **Machine.** `machine.snapshot` and `machine.query` delegate to
  `sinnix-observe`; the `machine.units.*` actions read systemd and the journal.

For activity history, discover `sinex_read` with `mcp.tools` and call it through
`mcp.call`. Sinex owns source coverage and the decision to omit clipboard
content marked sensitive. A source excluded from Sinex has no history on
this route. Capture freshness waits and route checks inspect file metadata
only. They make no claim about the contents or completeness of a lane.
The operator can still read capture files directly through `files.read`.
Those originals can include private selections and passwords. The file
reader does not apply Sinex's clipboard policy.

## Audit and events

Every call, including reads, appends a receipt to a private SQLite ledger and
stores its result. `audit.verify` checks the receipt chain. `events.tail` merges
audit receipts, Git revisions, Beads revisions, job state and runtime
transitions, rotating between sources so a busy one cannot starve the rest.
Runtime continuations bind to the configured `runtimeTransitions` ledger's
device/inode generation. The default `/run/sinnix/health-transitions.jsonl` is
separate from the AgentCTL spool configured as `eventSpool`, so compacting that
spool preserves existing gateway runtime cursors. Replacing the actual runtime
ledger makes them stale; restart `events.tail` without a cursor and continue
with its new cursor in that case. See
[event log compaction](agentctl.md#event-log-compaction) for the maintenance
procedure and CLI follower behavior.

Each remote call also writes one `gateway.call` JSON line to the MCP unit's
journal: action, outcome, redacted arguments, timings and the receipt id. Its
`request_id` matches the tunnel's `cmd_request_id`.

## Remote deadline

OpenAI's control plane drops a tunnelled response after about 120 s. To stay
inside that:

- Handlers run blocking work in worker threads; the tunnel client dispatches up
  to 32 calls at once.
- A remote read still running at 100 s returns a typed `deadline` error.
- Waits (`jobs.wait`, `wait.for`) cap a
  remote `timeout_seconds` at 90 and return a continuation.
- Long work runs as a job and returns its handle.

## Brokered MCP tools

The gateway brokers the MCP servers in `flake/data/mcp-registry.nix`. A brokered
call counts as a read only if the owner annotates the tool read-only, or the
registry lists it in `gatewayReadOnlyTools` or `gatewayReadOnlyRoutes`. A route
names one tool plus argument values that must all match. Reads go through
`mcp.call`; everything else needs `mcp.change`. Every
call checks the live server and current policy.

Reading `sinnix://mcp/{server}/tools/{tool}` probes only that server and
selects the tool before the aggregate catalog's response limit applies.

Upstream connections default to `per-call`: discovery and each invocation use
fresh sessions, so one caller cannot inherit another caller's connection-local
context. Session-local cursors and contexts across calls are unsupported; use
owner references that carry their state explicitly. An owner whose complete
contract is stateless may opt into warm shared connections with
`gatewaySessionPolicy = "stateless"` in the registry. This asserts that no
connection-local state or visibility belongs to a logical caller. The broker
catalog reports `session_policy`; an upstream failure is returned to the caller
without replaying the request. Current production owners use `per-call`.

## Filesystem moves

Same-filesystem moves use one `renameat2(RENAME_NOREPLACE)`: never a link and
unlink, and never an overwrite. Cross-filesystem moves copy, verify, then remove
the source. If removal fails, both paths remain and the receipt says so. A batch
returns a partial receipt; there is no batch rollback.

## Package tests

For checkout feedback, use `agentctl job start sinnix test_package -- sinnix-agent-gateway`
with optional pytest arguments. Its shell supplies all the external programs
so a single invocation can run every test.

For installed coverage, run
`agentctl job start sinnix check_focused -- --max-jobs 1 -L .#checks.x86_64-linux.sinnix-agent-gateway-suite`.
The result links four separately cached pytest runs. Each records the exact
Gateway output and module origins before and after testing. Disposable test
directories use the Nix sandbox's private tmpfs.

- `core` covers the Gateway itself, including installed CLI and transport tests.
- `native` exercises Capture and a private stock Beads server.
- `products` covers product adapters, broker contracts and resilience.
- `polylogue` runs the pinned daemon and reads synthetic history through MCP.

`heavyChecks.x86_64-linux.polylogue-gateway` uses the same `products` and
`polylogue` results. A Polylogue pin alone reruns only the daemon test.

## Configuration and deployment

```nix
sinnix.services.agent-gateway.enable = true;
# The tunnel id and runtime key are the agenix secrets openai-tunnel-id and
# openai-tunnel-runtime-key.
```

**Units.** The gateway runs a tunnel unit and an MCP unit, keeps its state in
`~/.local/state/sinnix/agent-gateway/operator`, and serves tunnel health and admin only on the operator's socket
`$XDG_RUNTIME_DIR/sinnix-agent-tunnel/health.sock`; its admin API starts Codex
threads, so it never listens on TCP. The tunnel client also starts a
`codex app-server`, so ChatGPT can reach the local Codex.

- **MCP unit:** runs in `agent-tool.slice`, with agent work's priority ([resource control](resource-control.md)).
  On SIGTERM it drains for 5 s and exits by 8 s.
- **Restarts:** activation restarts the tunnel only when its own inputs change.
  Gateway code changes restart only the MCP unit, and the tunnel reconnects.

**Manifest check.** At startup the MCP unit compares its live tool schemas with
the package-generated manifest. `manifest-check` runs the same comparison.

**Deploying.** After provisioning the tunnel id and runtime key:

1. `switch`.
2. Check `/healthz` and `/readyz`:
   `curl --unix-socket "$XDG_RUNTIME_DIR/sinnix-agent-tunnel/health.sock" http://localhost/readyz`.
3. Refresh the ChatGPT connector, then inspect the schema it actually exposes.
   For example, `jobs.wait` takes a target with numeric `task_id` and optional
   string `job_id`. If the client still requires numeric `job_id`, its cached
   schema is stale; refresh or reconnect that client before using job controls.
4. Run `gateway.status` and compare the live and package manifest hashes.
   Verify the current typed calls in a fresh ChatGPT conversation. The live
   and packaged hashes describe the server.

To stop per-call approval prompts, enable the app's **Allow all actions**
permission in ChatGPT settings. That setting is client-side and changes nothing
in the gateway's own checks.
