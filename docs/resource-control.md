# Resource control

Ordinary builds can use idle CPU, memory and swap. The desktop gets
priority during contention. Sustained stalls on the host and in applications
trigger selective termination of disposable work. Severe memory stalls can
also stop a runaway terminal process. F9 remains limited to disposable work.
An operation can also declare [unit properties](agentctl.md).
`verify_job_limits` exercises a job's zero swap and explicit I/O limits in a test job. The filesystem
index sizes DuckDB from its operations' declared `MemoryMax`
([filesystem index](filesystem-index.md)).

## Who holds the memory

`sinnix resources` prints two tables that add up: what RAM holds, and which
programs hold the memory, in RAM and in swap, with the change over the last
24 hours. Each program is counted once. The collector records the same owners
every ten seconds; `machine_telemetry/ledger.py` names them.

## Pressure incidents

`sinnix resources --incidents` lists the last week's incidents. Add an ID from
the list to see its timeline, the groups at the worst stall and `/dev/shm`.
An incident without an end row was cut off by a reboot or a collector restart.

`machine_telemetry/flight.py` reads host counters every second and keeps the
last 30 seconds in memory. It writes them, and starts detailed samples, when
one of these holds:

| Reason | Condition |
| --- | --- |
| `memory_stall` | All tasks were stalled on memory for 30 % of the last five samples |
| `exhausted` | Under 5 % of RAM available and under 5 % of swap free |
| `oom_kill` | The kernel killed a process, in any cgroup |
| `desktop` | The compositor took a second or longer to answer |

Samples come every second for a minute after each new reason, then every five
seconds, until 30 seconds pass without a reason. The recorder only observes:
it changes no limit and stops nothing.

| Field | Meaning |
| --- | --- |
| `stall_pct` | Share of this sample's time spent stalled, from the PSI totals |
| `avail_mib`, `free_mib`, `active_file_mib`, `inactive_file_mib` | Available memory estimates what could be reclaimed as well as what is free. Active files may have to be read again |
| `zram_orig_mb`, `zram_mem_used_mb` | Logical MiB stored and physical MiB allocated, including overhead. The timeline shows the latter as zRAM |
| `in_mib_s`, `out_mib_s` | Swap traffic in MiB/s over the actual interval. A large quiet swap differs from a hot working set being reread |
| `vm`, `direct_efficiency` | Counter changes. Efficiency is pages reclaimed per page scanned by stalled allocations; null means no such scan |
| `leaves` | The eight largest cgroups without children and up to six fast-growing ones: RAM, swap, `anon`, `file`, `shmem`, growth over `growth_s`, stalls over `over_s` |
| `oom`, `gone` | Groups with new OOM events, and groups of 256 MiB or more that ended |
| `dev_shm` | Every 30 seconds: occupancy and the largest objects by kind, user and unit |
| `desktop_ms` | Longest wait for the compositor since the last sample; null means it was not asked or not reachable |
| `late_ms` | How late the recorder itself ran, which can also explain a slow answer |

A null growth or stall means that there was no earlier reading. A group that
starts and ends between two scans leaves only its kill, reported at its parent
with `ended_child`; `kill_event` has the kernel's own line. Object names in
`/dev/shm` are never stored. Objects that are unlinked and only mapped count as
`unattributed`; the `shmem` of the cgroups shows who was charged for them.

The heartbeat sends an empty Wayland `sync` over one connection, every five
seconds and every second during an incident, with at most one outstanding. It
times the event loop that serves all windows, not the drawing of frames.

Rows are committed with a disk sync about every two seconds, apart from the
ten-second sample. A forced reboot can lose the last few seconds. An incident
stores at most 2 MiB and a UTC day 16 MiB, or 24 MiB when incidents are severe;
`dropped` in the end row counts what did not fit. End rows are always written.

The rows are in `pressure_sample` (`observed_at`, `host`, `boot_id`,
`incident`, `kind`, JSON `data`; kinds `before`, `sample` and `end`) and follow
the weekly segments, archive and daily dump. For raw data, or a restored copy:

```sh
sqlite3 -readonly telemetry.sqlite "SELECT observed_at, kind, data
  FROM pressure_sample WHERE incident = 'ID' ORDER BY id"
```

Older segments have no such table.

## Physical fragmentation

Run `sinnix resources --fragmentation` for the last five minutes of this boot.
The report includes the actual sample interval, the latest count and minimum
of free buddy blocks at order 3 and above in each zone, empty-poll counts,
counter changes and the most recent triggered observation. On 4 KiB systems
an order-3 allocation needs eight physically contiguous, aligned pages.
A larger free block counts once even if it can be split. Zone watermarks,
reserves, and the request's allocation flags can still prevent its use.
Never sum per-zone minima to infer simultaneous exhaustion.

The machine-telemetry collector polls `/proc/buddyinfo` every 250 ms and
stores five-second summaries with the next heartbeat. Its bounded queue
keeps slow optional probes and database locks out of the polling loop.
The existing SQLite segment lifecycle covers `fragmentation_sample`.
Use `observed_at`, `host`, `boot_id`, `kind` and the JSON column `data`.
Earlier segments may lack this table.

| Kind | Contents |
| --- | --- |
| `sample` | `buddy` counts indexed by order and `window` triples of polls, minimum and empty polls per node and zone. Cumulative VM counters, pressure, THP policy and zram original, compressed and allocated bytes. |
| `detail` | Once per minute, migration types and free lists, fragmentation indexes where available, largest slab caches and positive allocation growth since the previous observation. |
| `incident` | Simultaneous zone counts at the trigger and one second of allocation, reclaim, wakeup, migration and compaction events, followed by a physical sample of up to 256 aligned 512-page regions in Normal memory. |

An incident starts when a Normal zone has eight or fewer eligible blocks,
or a sampling interval records 50 compaction stalls, 1,000 THP fault
fallbacks or an OOM kill. A five-minute cooldown bounds tracing. The private
tracefs instance uses 64 KiB per CPU. Only aggregates survive. Event counts
are partial if fewer events were buffered than written. Allocation and
fallback events cover orders 3 and above, plus lower-order unmovable
fallbacks. A request can cause multiple compaction attempts. Executable and service names
are best-effort lookups at drain time with a thread-name fallback.
The trigger can miss an earlier transient. Page flags measure overlap with
slab and page tables, without establishing the cause of a failed migration.

The workstation retains opportunistic huge pages with THP defragmentation
set to `never`. Ordinary advised faults can use base pages immediately when
large blocks are scarce. Background collapse has a separate policy.
For a regression check, compare equal-work Nix evaluations and first writes
to aligned, advised mappings. Record fault fallbacks, direct reclaim and
wall time, and check order-3 availability independently. Successful huge
page allocation and whole-system latency depend on the concurrent load.

## Compare resource use since boot

Run `sinnix resources --detail` and then, for example,
`sinnix resources --owner user.agent` to compare one owner's memory composition. From a checkout before activation use
`PYTHONPATH=pkgs/machine-telemetry:pkgs/sinnix-lib python3 -B -m machine_telemetry.resources`.

The report reads the collector's active and sealed files under its shared
lock. It uses this boot's minutes 5–10 as a fixed post-startup reference
and the last five minutes as the recent window. The reference appears only
after minute ten. Windows can overlap early in a boot. Check sample counts,
times, load, CPU package power and pressure before assuming similar work.
A busy post-startup reference cannot establish idle growth. Gauges are
medians over available samples. Rates use the first and last counters.
A dash means missing evidence, including absent cgroups or a reset counter.

- Compare available memory with anonymous memory and file cache. File
  includes shared memory. Swap occupancy can persist when swap traffic is
  quiet. Compare pages moved per second with direct reclaim, refaults and
  memory stalls. The zram0 original size and its RAM cost overlap swap and
  resident memory respectively.
- Live cores measure CPU time consumed over about half a second. Host
  iowait is idle CPU time with outstanding I/O. PSI percentages measure
  stalls over a longer interval (avg10). High I/O pressure alongside low
  core use suggests waiting. Load alone includes blocked tasks.
- Owners are monitored slices and units observed in either window, matched
  by scope, label and path. A path can outlive a service restart. Parents
  include children. The local OOM column counts events at that boundary,
  while kills include victims below it even under global pressure.
- The kernel's boot kill counter covers all scopes. The separate journal
  counts use explicit OOM constraint records observed by the collector
  during this boot. Backfill, gaps and multiple victims per event prevent
  a one-to-one match. A victim's cgroup alone cannot identify the cause.

## Where things run

In the user manager, every kind of agent work runs below `agent.slice`:
interactive agent CLIs (`agent-cli.slice`), their tool commands and stdio MCP
servers (`agent-tool.slice`), the AgentCTL job plane (`agent-ctl.slice`
and its per-pool children, [agentctl](agentctl.md)), and the shared Rust
compiler cache (`sccache.service`). Its siblings are the
operator's: `app.slice` (applications, the browser, terminals, the Polylogue
daemon), `session.slice` (compositor, Xwayland, PipeWire), `desktop.slice`
(the desktop shell) and `background.slice` (capture producers and the minute
health and desktop snapshot jobs). Login restore stays in `app.slice`.
On the system side, `user.slice`
holds the user manager and `system.slice` the system services, PostgreSQL and
the Sinex daemon among them.

Each agent tool command or stdio MCP server started from an agent CLI runs in
a transient scope under `agent-tool.slice` (`scripts/agent-tool-command`).
Systemd stops the scope and all its processes when the agent's unit ends. The
command keeps its environment, working directory, PID, signals, and terminal.
Short hooks and the status line stay in the agent's unit. Commands in queued
jobs stay in the job's unit. Agent CLI version and help queries and Codex's
`app-server proxy` run in the caller's unit.

Claude Code uses its shell prefix. For Codex, Zsh enters the scope at
startup, before expanding any filenames. The tool call ID identifies plain
`zsh -c` calls as well as login shells. To check a live agent, ask it to run
`cat /proc/$$/cgroup` directly. Its tool shell should show a scope below
`agent-tool.slice` while the supervising CLI stays in `agent-cli.slice`.

A `systemd-run --user` issued from agent work lands in agent work too.
`~/.local/bin/systemd-run` (`scripts/agent-systemd-run`) adds
`--slice-inherit` when the caller is under `agent.slice` and names no slice,
so the unit runs in the caller's slice (`agent-tool.slice` for a tool command,
the pool's slice for a job) with agent work's OOM score. A call whose own
options, before the command, name a slice (`--slice`, `--slice-inherit`,
`-p Slice=`) passes unchanged: a
deliberate exception, such as an approved offline index build in `app.slice`,
is visible because it names its slice. Outside agent work the wrapper is the
system's binary.

The rebuild's evaluation runs in its own `nix-build.slice`, outside agent
work, so nothing done to agent work stops an activation. The Nix daemon and
its builders run in `nix-daemon.service` with Nix's default parallelism.

## Memory protection

A cgroup's `memory.low` gives its working set a preference during reclaim.
The effective protection depends on the allowance along the whole path.
With `memory_recursiveprot`, children share the part of their parent's
protection they do not claim explicitly, in proportion to their use.
The declarations in `flake/data/runtime-defaults.nix`,
`modules/profiles/workstation.nix` and `hosts/sinnix-prime/default.nix`
cover the whole path for each group.

| cgroup                                               | `MemoryLow`                      | what it covers                                                                                                        | measurement                                                                                                                                                                                                              |
| ---------------------------------------------------- | -------------------------------- | --------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `user.slice`, `user-1000.slice`, `user@1000.service` | 11.5 GiB                         | the sum of the three user slices below, so none is left over for agent work                                           |                                                                                                                                                                                                                          |
| `app.slice`                                          | 10 GiB                           | the Polylogue daemon's claim plus the share left to applications                                                      | browsers held about 1.7 GiB resident and 2.1 GiB swapped, terminals under 0.5 GiB                                                                                                                                        |
| `polylogue-live.service`                             | 6 GiB (claim within `app.slice`) | the daemon's working set                                                                                              | idle heap about 3.9 GiB plus about 2 GiB of hot file cache; peak 6.3 GiB after a restart; anon 0.6 to 7.0 GiB over three days. Unprotected, it refaulted about 22 GiB of swapped heap in its first hour under agent load |
| `session.slice`                                      | 1 GiB                            | compositor, Xwayland, PipeWire                                                                                        | peak 0.9 GiB                                                                                                                                                                                                             |
| `desktop.slice`                                      | 512 MiB                          | desktop shell                                                                                                         | peak 0.41 GiB                                                                                                                                                                                                            |
| `system.slice`                                       | 2.5 GiB, shared by use           | PostgreSQL (1 GiB of shared buffers; 1.2 GiB resident and 0.6 GiB swapped at the time) and the Sinex daemon (0.4 GiB) | system swap 0.2 to 1.2 GiB over three days; the nightly backup and telemetry reach 9.8 GiB, mostly file cache, and stay unprotected                                                                                      |

The preferred working sets total 14 GiB. `MemoryMin` additionally protects
up to 512 MiB already in use by the session and 128 MiB by the desktop,
with the same 640 MiB allowance on every ancestor. The resident pressure
handler claims 32 MiB within the session. Unused protection leaves RAM
available for builds. Agent slices carry no protection.

The kernel counts a low event before it tries to evict pages. Use
[`memory.events.local`](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory)
to distinguish a group's events from those of its descendants. Check actual
reclaim, anonymous refaults and full stalls in `memory.stat` and
`memory.pressure` over the same interval. The event count alone cannot
tell how many pages were lost or how long an application waited.

Explicit claims inside a parent that add up to more than the parent's
protection are scaled down together, so an approved exception gets no
protection of its own. To protect one while it runs, raise its parent chain
by its claim at runtime and remove that afterwards. `systemctl set-property`
writes a drop-in named `50-<Property>.conf`, which overrides a value declared
in a unit file (`user-1000.slice`, Home Manager's services) but loses to the
`overrides.conf` drop-ins in which NixOS declares the settings of
`user.slice`, `user@1000.service` and the user slices, because drop-ins apply
in file-name order. A raise therefore goes in a drop-in that sorts after
`overrides.conf`:

```
printf '[Slice]\nMemoryLow=<sum>\n'   | sudo tee /run/systemd/system.control/user.slice.d/zz-<reason>.conf
printf '[Slice]\nMemoryLow=<sum>\n'   | sudo tee /run/systemd/system.control/user-1000.slice.d/zz-<reason>.conf
printf '[Service]\nMemoryLow=<sum>\n' | sudo tee /run/systemd/system.control/user@1000.service.d/zz-<reason>.conf
printf '[Slice]\nMemoryLow=<app + claim>\n' > /run/user/1000/systemd/user.control/app.slice.d/zz-<reason>.conf
systemctl --user set-property --runtime <unit> MemoryLow=<claim>
sudo systemctl daemon-reload; systemctl --user daemon-reload
```

(create a missing `.d` directory first). These files live under `/run` and
end at reboot; a switch does not remove them. Remove them by deleting each
file and running `daemon-reload` in its manager, then compare `memory.low`
in the cgroup files with the declared values. Never use `systemctl revert`:
on NixOS it also deletes the generated drop-ins under `/etc/systemd`.

## Build memory and parallelism

The shared agent tree has no blanket memory or swap ceiling. AgentCTL jobs
get no swap and a memory limit only when their caller declares one
([job memory](#job-memory)). Cargo selects its own worker count unless a caller
or project specifies one. Tighter invocation limits still apply. Direct agent shell
commands use the same pressure policy as builds. Their scopes cover argument
expansion before exec, so a runaway shell can be stopped independently
of the agent supervising it. Builds belong in declared operations.

The shared compiler server launches workers in its own unit. Cache misses
are charged there, outside the calling job's limits. The server takes the
same kernel OOM score as a job, and pressure relief considers its entire
cgroup. Stopping it interrupts all in-flight cache clients, including clients
outside the queue. Systemd restarts it. An idle cache with little anonymous
memory is left alone.

## CPU and I/O

`agent.slice` has `CPUWeight=20` against its siblings' default of 100: agent
work runs on idle cores and gets a sixth of contended CPU against one busy
operator slice. Weights compare siblings only, so the Polylogue daemon needs
none of its own; its competition for CPU is agent work, a sibling subtree.
CPU pressure was low when this was set (under 1% stalled for the daemon and
the session), so the weight is insurance against build waves.

No slice has an `io.latency` target. When a group misses its target the kernel
throttles the group's siblings, whichever of its members caused the miss.
`app.slice` holds Chrome and also bulk readers such as the Polylogue daemon, so
a target there slows agents and the desktop shell (`desktop.slice`) for the
daemon's own reads.

No I/O weight is enforced. The NVMe drives run without an I/O scheduler and the
SATA drives with `mq-deadline`; neither enforces `io.weight` unless the
`io.cost` controller is enabled on the device. `io.cost` charges reads,
page-cache misses and readahead included, to the cgroup that issues them, but
its automatic model is a generic SSD model of about 466 MiB/s: enabled on the
drive that holds the Polylogue archive, the agent worktrees, scratch and the
Cargo cache, one 768 MiB direct read fell from 663-808 MB/s to 304 MB/s. Weights
also compare siblings only, so PostgreSQL's bulk reads (`system.slice`) compete
with the whole user tree as an equal unless `system.slice` or
`postgresql.service` carries a weight too.

Enabling it is a measured step, run when the drive is quiet:

1. Measure the drive on a scratch file on its filesystem (never the raw
   device): `fio --filename=<mount>/iocost-probe --size=32G --direct=1
--ioengine=libaio --iodepth=64 --runtime=30 --time_based --name=p` with
   `--rw=read --bs=4M` (rbps), `--rw=read --bs=4k` (rseqiops),
   `--rw=randread --bs=4k` (rrandiops) and the same three with `write` and
   `randwrite` (wbps, wseqiops, wrandiops); delete the file afterwards.
2. Load the model and enable the controller (`MAJ:MIN` from
   `/sys/block/<dev>/dev`): `echo "MAJ:MIN ctrl=user model=linear rbps=…
rseqiops=… rrandiops=… wbps=… wseqiops=… wrandiops=…" >
/sys/fs/cgroup/io.cost.model`, then `echo "MAJ:MIN enable=1" >
/sys/fs/cgroup/io.cost.qos`.
3. Keep it only if a direct sequential read is as fast as with the
   controller off (`enable=0` reverts). Then set `IOWeight` on `agent.slice`
   at runtime and time a read through the live Polylogue daemon while an
   agent build reads and writes on the same drive, with and without the
   weight.
4. If the weight shortens the daemon's read, declare the model, the qos line
   and the weights here and in a unit that writes both files at boot.

## Out-of-memory order

The kernel can keep reclaiming pages while applications stall. If an
allocation ultimately triggers an OOM kill, the kernel considers memory
use and the following score adjustments.

| processes                                    | `oom_score_adj` | set by                                                                    |
| -------------------------------------------- | --------------- | ------------------------------------------------------------------------- |
| AgentCTL jobs and compiler cache             | 800             | `agentctl/run.py` and `modules/features/dev/languages.nix`                |
| agent tool commands and MCP servers          | 800             | `scripts/agent-tool-command` before entering the scope                    |
| units agents start with `systemd-run --user` | 800             | `scripts/agent-systemd-run`                                               |
| the devkit test database                     | 800             | `modules/services/devkit-pg.nix`                                          |
| agent CLIs                                   | 500             | the launchers' scope prelude (`modules/features/dev/agents/backends.nix`) |
| everything else in the user manager          | 200             | systemd's default for a user manager                                      |

The scores influence kernel selection. A job carries `OOMPolicy=kill`
so a kernel OOM kills the whole job. A user-requested or pressure-driven
`cgroup.kill` is a signal termination, recorded separately from kernel OOM.

## Job memory

AgentCTL keeps no memory budget and makes no memory admission decision.
The Lean and research operations start through `scripts/memory-door`, which
admits one at a time and waits for available memory: on 27 December 2026 jobs
of 4 to 8 GiB each started together, the host reread about 1 GB/s of evicted
files and pressure relief stopped 52 groups in six hours.
Declared pool widths bound how many jobs run at once; the kernel OOM killer
and systemd-oomd (below) are the backstop. Every job unit gets
`MemorySwapMax=0`, so one job cannot fill the host's swap: on 2026-12-21 a
check with 15.6 GiB of swap allowance did, and the kernel reaped agent
shells. A job gets a memory limit only when its caller declares one
(`unit_properties` or `--unit-limit`). An OOM ends the job; it is not
retried at a higher limit. Each outcome still records the measured peak
and timings as information and estimates, never as limits.

A unit's RuntimeMaxSec is only an explicit caller deadline; a declared
operation runs without one. A deadline learned from past runs killed commands
that shared an operation name with faster ones (December 2026 receipts: a
two-second limit after 0.62 s runs, nine-second limits after 4.22 s). Older
observations use attempt start and receipt publication. New ones measure the
command separately from admission and queueing.

Tool scopes get no memory limit and no swap: the kernel and systemd-oomd
stop a command that exhausts memory, and without swap it cannot stall in it.
Agent CLIs and service controllers remain independent of finite jobs.

## Automatic and manual recovery

`systemd-oomd` handles severe local stalls in tool and disposable pool
slices (80% memory pressure for 60 seconds). The user service
`sinnix-pressure.service` also watches for desktop distress when build
workers retain memory but show very little pressure themselves.

The handler has 32 MiB of protected memory and cannot be swapped out. Once
a second it reads the kernel's full pressure stall information (PSI). Full
swap alone is neither a failure to allocate nor evidence of current stalls.

**Terminal commands.** There is no per-pane memory or swap limit. The host
must be stalled on memory for at least 30% of both the kernel's ten-second
average and the latest interval. A gap over five seconds discards the
interval. A process must have at least 4 GiB of resident anonymous memory
plus swap and appear in two successive samples. It must also meet one of
these conditions.

- It gained at least 128 MiB/s or reached that size in its first ten seconds.
- It has at least 1 GiB in swap, takes at least 256 major faults/s, and its own
  scope shows at least 25% full memory stalls on the ten-second average.

Rapid growth takes priority over faults, then the larger process wins.
The handler looks in application and session scopes, including graphical
applications. It requires a controlling terminal and a separate job process
group with its terminal session leader in the same scope. This covers shell
jobs in the foreground and background. It excludes the session's own group,
detached processes, and jobs that moved into other services. Shared memory
and file cache charged to a scope do not count as a process's own allocation.
Many smaller workers may therefore escape this rule.

The handler pins the PID with a pidfd, rechecks identity, membership and
size, then sends SIGKILL to that process alone. Unsaved work in the process
can be lost. It logs the PID, scope and measurements without reading the
command line. It waits ten seconds before another automatic stop. A previous
build stop does not delay a terminal decision. The manual key cannot select
terminal jobs.

**Disposable work.** Automatic intervention requires host memory stalls
of at least 10% and either application I/O or application
memory stalls of at least 25%. It checks the same thresholds against
the change in cumulative stall time over the latest sampling interval.
This catches rapid growth without waiting another ten seconds and prevents
a stale average from stopping fresh work. Gaps over five seconds invalidate
the interval. It stops the largest eligible group with
at least 512 MiB of anonymous and shared memory, counting what it has in swap: a runaway already pushed into swap is still the cause of the stalls.
The Nix daemon accounts for all its clients' builders together, so its
total is recorded with each automatic decision but never attributed to a
client; a decision with no eligible group is logged and stops nothing.
Automatic stops of disposable groups are at least
ten seconds apart and require fresh evidence of stalls. A group that was
signalled but has not emptied (pages faulting back from swap, a process in D
state) is reported as dying, not as a failure, and is not chosen again for two
minutes. Read `journalctl --user -u sinnix-pressure` for the measurements and
each stopped group with its size and the command line of its largest process
(secret-named environment values masked).

**F9** requests immediate relief through a file in the user's runtime
directory. The binding also starts `nuke-builds --pending` as a fallback
if the resident handler has not taken the request after 1.5 seconds.
`nuke-builds` by itself requests the same action from a terminal.
It targets active units in disposable pools, direct tools (including stdio
MCP servers), and the busy compiler cache. A first press escalates: it stops
the largest group, measures the stalls for three seconds, and continues with
the next largest only while they go on. It never stops a group under 64 MiB,
such as an agent's running shell command. A second press within 30 seconds
stops every group. Each stop writes the kernel's `cgroup.kill` file and
waits up to two seconds for the group to empty. The notification says how
many groups were stopped and whether a second press would stop more. The agent CLI, service, merge check (`gate`),
measurement and activation pools and backup units are outside the target set.

Neither path holds back new work afterwards: another automatic action needs
fresh stalls, and any group that grows again is a candidate again. The
published job definitions determine which pools are disposable. Test with `agentctl job start sinnix verify_pressure`
in a private delegated cgroup with synthetic pressure and real processes.
The terminal fixture scales down the byte thresholds and checks that a
larger session leader survives the loss of its job on a real PTY.

## Image previews

For batches, the Kitty overlay pipelines one decoder with the sender.
The default transport streams through the terminal so slow consumers
apply backpressure. Single-image transport detection and explicit transport
choices are unchanged. This trades parallel batch decoding for bounded
in-flight images. A single huge image or animation can still be expensive.

## Swap and kernel settings

The kernel is the 7.3 series (`hosts/sinnix-prime/boot.nix`). On a kernel
without `btrfs_inhibit_eb_writeback` (6.18, the default series, and earlier),
sustained memory pressure can force a btrfs filesystem read-only: writeback of
tree blocks a transaction has just copied makes it copy them again until its
space reservation runs out, and the transaction aborts with `-28` although
the filesystem has free space. `grep btrfs_inhibit_eb_writeback /proc/kallsyms`
shows whether the running kernel has the fix.

zram is the only swap, zstd, sized at all of RAM (31 GiB logical).
Its compressed contents consume physical RAM. Compare `zramctl`, host PSI,
per-group anonymous refaults and device reads during load. The kernel's
swappiness, watermarks and block schedulers use their defaults; the
multi-generation LRU is off (below). Scratch lives on disk. `/tmp` is a tmpfs.

The multi-generation LRU swapped programs out while there was file cache to
drop. On 2026-12-27, under agent load with 5 to 11 GiB available, the two
modes alternated every 45 seconds: it swapped out 57, 103 and 50 MiB/s, the
classic LRU 37, 2 and 3. Memory stalls did not differ clearly, and the classic
LRU rereads more file cache. With it, removing every `MemoryLow` left swap-out
at 0 to 5 MiB/s but about doubled the applications' file rereads.

Other bounds that hold memory or set priority, each with its own reason at
its declaration: the browser's cache and temporary tmpfs (512 MiB each,
`noswap`; the cache once ran out of inodes), the devkit test database's
`/run/devkit-pg` tmpfs (2 GiB, `noswap`; a disposable `fsync=off` cluster),
PipeWire's realtime priority and `Nice=-11` (audio), the CPU package power
limit (thermal envelope, `modules/profiles/workstation.nix`), and pueued's
descriptor limit.

## Queue

The `gate`, `measurement` and `activation` groups each run one job at a time.
[Merge checks](agentctl.md#local-merge-checks) share one slot across products.
Labs, `measure`, `measure_run` and `bench` use the default `disposable` pool.
They can run alongside builds and yield to [controlled comparisons](agentctl.md)
requested with `--controlled`.
The `disposable`, `codex` and `service` groups impose no slot limit.
`agentctl pools apply` preserves paused groups and in-flight jobs.

## Activating changes to slices

`switch-to-configuration` stops a unit whose definition disappears from the
new generation, and a stopped slice ends everything in it, the desktop
session and every agent included. Keep an active retired slice declared,
even when it has no tasks. Remove its definition via `boot` and reboot,
or after verifying it is inactive in the relevant manager.
`switch` and `test-system` build the generation,
run `flake/activation-guard.py` on it, and refuse when its `dry-activate`
would stop or restart a slice, a user manager, a session scope, the display
manager, logind or the bus, or when a running slice's definition disappears
(both managers, compared from the two store paths). It also runs the user
manager's side without effect: the new generation's own user pass in its
dry-activate mode and Home Manager's `sd-switch --dry-run`, and refuses a
stop or restart of a user slice or scope, the session targets, the
compositor, a terminal or the bus, or of any unit whose cgroup holds an
agent CLI. Restarting a unit that is only `PartOf=graphical-session.target`
(the capture producers) does not end the session and passes. Ways in that
will restart (the keyboard remapper, the greeter, logind, `sshd`,
NetworkManager, the tailnet daemon) are printed first; after the activation
the operation checks that each one active before is active again and fails
loudly if not, and runs `flake/keyboard-probe.py`: the installed keyboard
remapper must pass letters and F9 on a synthetic keyboard. The probe grabs
the remapped device exclusively so F9 cannot reach the compositor. The remapper itself is never restarted by an activation, and it grabs a
keyboard only once no key on it is held (`hosts/sinnix-prime/input/`): a key
held at the grab stays pressed for the compositor and its later presses are
swallowed. In a planned reboot
window `SINNIX_SWITCH_ALLOW_DISRUPTION=1` lets it through.

A switch also starts units that a target wants and that are not running.
The user pass of `switch-to-configuration` would start the user targets
right after it reloads the user manager, before Home Manager has linked the
new generation, so a stopped Home Manager unit would start on its old
definition, and a keep-old unit such as the Polylogue daemon would then stay
on its old binary. The user targets therefore carry
`X-OnlyManualStart` (`modules/home-manager.nix`): Home Manager's sd-switch
starts the stopped units they want once the new units are linked, and its
activation then starts the targets, which starts the NixOS-declared user
units. With Home Manager's generation unchanged, a switch starts no user
unit through a target. The guard prints these starts in the switch's order:
system units, the user pass's own starts, Home Manager's, then the NixOS
user units.

Timers keep firing during a switch, and the guard does not list them. A
timer's unit starts on whichever definition its manager has loaded at that
moment (the old one until that manager's reload or Home Manager's relink),
runs once, and the next run uses the new one. The switch takes no lock such
a unit could hold. If the switch changes that unit while it runs, it
restarts it as it restarts any changed unit that is running.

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

## Polylogue live archive activation

Home Manager's `keep-old` policy leaves an existing Polylogue daemon running
through a switch, including while it rebuilds its index. Restart
`polylogue-live.service` explicitly at the chosen cutover. The daemon extends
its start timeout while opening the archive and signals readiness after
its socket answers. The product's 30-second watchdog then monitors the
serving loop. Exit 74 (failed disk sync) and 78 (refused archive) stop
automatic restarts. Other restarts back off to five minutes, and restarting
the daemon leaves hosted sessions running. Sinnix's unit failure hook
handles desktop and phone notices.

Polylogue's Home Manager module installs the native CLI, daemon, browser
host and Zsh completion. The CLI, daemon, browser host and hooks share
`$XDG_CONFIG_HOME/polylogue/polylogue.toml`. The archive runs standalone.
The daemon publishes its MCP link as `%t/polylogue-mcp.sock`. Managed agent
launchers use that link under the user's systemd runtime directory. For
isolated tests, use an explicit `--config` and `--no-sources` or give the
daemon its own `--state-home`. An explicit `--archive` still reads the
caller's XDG configuration. The `polylogue-state` backup covers the previous
databases on the XDG bind mount, which also holds Chrome's registered
unpacked extension.
