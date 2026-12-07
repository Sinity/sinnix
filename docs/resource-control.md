# Resource control

Sinnix leaves memory, CPU and disk scheduling to the kernel and systemd. It
declares one limit of its own: an emergency memory ceiling on agent work.

## The agent ceiling

Every kind of agent work runs below `agent.slice` in the user manager:
interactive agent CLIs (`agent-cli.slice`), their tool commands and MCP
servers (`agent-tool.slice`), and the agentctl job plane (`agent-ctl.slice`
and its per-pool children). `agent.slice` has `MemoryMax=16G` and
`MemorySwapMax=4G` (`flake/data/runtime-defaults.nix`). The swap limit is
part of the ceiling: zram's compressed pages are charged to no cgroup, so
without it agent work could fill the swap the desktop's cold pages live in.
On 2026-12-07, before this ceiling, the whole machine ran out with agent
work at 11.5 GiB resident and 2.6 GiB swapped, the browser at 4.6 GiB
resident and 10.4 GiB swapped, and zram full.

At the ceiling the kernel reclaims page cache inside agent work, swaps its
cold pages to zram, and then kills the largest process inside agent work. A
job unit carries `OOMPolicy=kill`, so the whole job ends and agentctl reports
it `out-of-memory`. The kernel log line names the cgroup: `oom_memcg=` ending
in `agent.slice` means the ceiling, a missing `oom_memcg` means the whole
machine ran out.

Nothing else is capped, weighted or protected: no `MemoryMin`/`MemoryLow`
guarantees, no per-pool or per-service ceilings, no CPU weights, no OOM
score adjustments, no user-space out-of-memory killer. When the whole machine
runs out, the kernel's own killer takes the largest process.

The rebuild's evaluation runs in its own `nix-build.slice`, outside agent
work, so the ceiling never kills an activation. The Nix daemon and its
builders run in `nix-daemon.service` with Nix's default parallelism.

Each agent tool command or stdio MCP server started from an agent CLI runs in
a transient scope under `agent-tool.slice`. Systemd stops the scope and all
its processes when the agent's unit ends. The command keeps its environment,
working directory, PID, signals, and terminal. Short hooks and the status line
stay in the agent's unit; commands in queued jobs stay in the job's unit.
Agent CLI version and help queries and Codex's `app-server proxy` run in the
caller's unit.

## Queue

Pueue groups (`sinnix.services.agentctl.pools`) set how many jobs of a pool
run at once. `measure` runs one job at a time so a measurement has the host to
itself; `system-build` runs one so activations stay ordered.

## Swap and kernel settings

zram is the only swap, zstd, sized at all of RAM (31 GiB logical; the
module's default is half). It holds the browser's and idle sessions' cold
pages at about a third of their size: 12.6 GiB in 4.3 GiB of RAM on an idle
evening, and full at 16 GiB in every load check that day. Reclaim, swappiness, watermarks, dirty-page limits, the
multi-generation LRU and the block schedulers are the kernel's defaults. `/tmp`
is a tmpfs of the module's default size (half of RAM).

## PostgreSQL

PostgreSQL keeps 1 GiB of shared buffers in ordinary shared memory, charged to
`postgresql.service`. Reads outside shared buffers go through the
kernel's page cache. The pool is too small if, at steady state, the buffer hit
ratio in `pg_stat_database` (`blks_hit / (blks_hit + blks_read)`) falls well
below 99% while `pg_buffercache` shows most buffers at usage count 4-5 and the
unit's `workingset_refault_file` climbs.

The PostgreSQL maintenance database exposes `pg_stat_statements` for the
Sinex cluster. Compare statement read blocks and read time over one window
with the unit's physical device reads. PostgreSQL buffer misses also count
reads supplied by the kernel page cache. Use `pg_stat_io` to distinguish
client work from workers such as autovacuum.

### Live archive activation

Home Manager uses sd-switch's keep-old policy for Polylogue: switching
the workstation installs the unit configuration but never restarts its
existing process. For an intentional product or archive upgrade, verify
the live status, prepare the new archive and explicitly restart
polylogue-live.service only at the chosen cutover. Do not treat successful
activation alone as evidence of a running daemon upgrade. The service keeps
normal automatic recovery after an unexpected exit.
