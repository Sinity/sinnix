# Sinnix

Sinnix owns NixOS and Home Manager configuration, AgentCTL project operations
and the agent gateway. Configuration is declarative, generated files
reproducible, and host changes verified through live behavior.

## Ownership and layout

- `modules/` declares options, units, files, secrets, mounts and activation;
  `flake/data/` holds small declarative registries, `flake/tests/` their
  evaluation/runtime tests, `pkgs/` packages, `scripts/` independent
  utilities, and `dots/` managed user configuration.
- Systemd owns processes, limits and results; Pueue owns queues.
  AgentCTL owns project descriptors, queued-command inputs/results and
  checkout cleanup (`docs/agentctl.md`). The gateway delegates to native
  owners (`docs/agent-gateway.md`); it is not another job controller or
  product-domain authority. Do not duplicate product concurrency or state.
- Use `mkFeatureModule` for default-on features, `mkServiceModule` for
  default-off services, typed `sinnix.capture.producers` for capture,
  and `lib.sinnix.mkScheduledJob` for scheduled work. The latter owns
  timer, resource placement and failure notification. A module declares
  its own options; plain imported helpers stay outside auto-import sets.
- Registries describe capabilities and reject duplicate identities, not
  mirror effective unit policy. Each generated file has one source and
  renderer. Edit that source. Declare managed links with the module
  factory's `dotfiles` argument.
  Scripts declare `@sinnix-package` or its skip marker; Python imports
  belong in `pythonPackages`, not `runtimeInputs`.
- Keep pinned inputs and overrides explicit. Product pins move through
  `update <input>`, which fetches the signed published package before
  writing the lock. Do not rebuild products during a host switch.
- Keep secrets in declared inputs, never tracked files or exported state.
  Public docs, fixtures, commits and PR text must contain no private
  captures, credentials, private analysis or personal data.

## Runtime

Use measured resource placement: settings belong on the actual unit that
needs them. `docs/resource-control.md` describes the current policy.
The agent CLI, job and operator slices have distinct requirements; do not
add blanket resource limits. Respect upstream hardening; avoid arbitrary
sandboxing of Sinnix's own user services that require normal access.
Root-run destructive tools retain narrow write scope.

Declared operation pools are `sinnix.services.agentctl.pools`, each with its
own slice; a switch applies their widths (`agentctl pools apply`, which only
restores the declaration). Never restart pueued. Scheduled declared
operations use `agentctl job start --if-idle <project> <operation>`.
Do not add supervisors duplicating native service state.

Global instructions are `dots/_ai/AGENTS.md`, linked into the harness homes;
shared skills are in `dots/_ai/skills/`. Claude definitions/hooks are
`dots/claude/`, pi extensions `dots/pi/`. Edit the linked source; existing
sessions retain already loaded text. Adding, moving or removing a skill may
require activation of generated links. MCP profiles come from
`flake/data/mcp-registry.nix`; don't configure parallel per-client copies.
Claude Code accepts local inbound messages with the native
`crossSessionInbound` setting.

## Development and delivery

Sinnix publishes directly to `master`. Make a coherent tested commit (or
fast-forward a short-lived branch) and push; no PR requirement here.
Choose isolation for actual concurrent work, not one worktree per task.
Preserve unrelated edits and stage explicit paths. Retire abandoned work
with the native Git/AgentCTL lifecycle.

Use the devshell or `agentctl project operations sinnix` for commands.
For Python packages, `agentctl job start sinnix test_package -- <package>
[pytest args]` gives focused feedback; the corresponding Nix package suite
checks the actual runtime imports. For a module verify the evaluated
option, generated file or unit, not merely source text. Run the narrowest
checks that establish the changed contract; use one combined check for
coupled changes. Run `nix fmt` before a commit and include
`checks.x86_64-linux.treefmt` in the checks before a push: it covers format
and lint of every file. Test the replacement's behavior and evaluation, not the
absence of obsolete spellings. Commits explain why; pure lock bumps use
`chore(inputs): ...`.

## Activation and retirement

Use the devshell `switch`, `boot`, `test-system` or `test-vm` (or their
declared operations). For disruptive changes, preflight privileges, affected
writers, rollback and continuation before interrupting the operator or agent.
A vanished process is not a reason to kill another. Avoid competing writers
during a cutover. Verify `nixos-version --configuration-revision` and the
actual changed behavior after activation. A Sinex bump may need its manual
schema upgrade; `modules/services/sinex/bridge.nix` holds the procedure.

Use bounded Polylogue restart rehearsals for unchanged durable formats,
including index rebuilds (docs/labd.md). If a transition needs a full scan,
hold it and explain the need and I/O first. Reserve exhaustive comparison
for an explicitly chosen recovery or audit.

Use native temporary/job lifetimes rather than filesystem-wide permissions
or another cleanup registry.

`README.md` is the overview; module headers and `docs/` hold architecture,
`docs/agentctl.md` and tool help own operation syntax. Do not turn this file
into an inventory or incident diary.
