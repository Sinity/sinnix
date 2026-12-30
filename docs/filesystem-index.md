# Filesystem index

`sinnix fs` (package `sinnix-fs`) keeps an inventory of directories, bounded
content fingerprints, and views of the authored file judgments. It does not own
payload storage and never deletes or deduplicates indexed files. Nothing runs
a scan on a schedule; `agentctl job start sinnix fs_index_scan` runs
`sinnix fs scan --out-dir /realm/state/fs-index` on request, and
`fs_index_refresh` rebuilds classifications from the current scan in minutes.

## Commands

```text
sinnix fs scan --out-dir INDEX         # fresh scan into a new generation
sinnix fs refresh --index-dir INDEX    # reuse the last scan, refresh classifications
sinnix fs status --index-dir INDEX    # validity, freshness, coverage, last attempt
sinnix fs query --index-dir INDEX 'SELECT * FROM coverage'   # read-only SQL
sinnix fs classify explain|audit|report|import|vocabulary
sinnix fs links notes --root DIR [--reference-root DIR]       # plan wiki-link repairs
sinnix fs layout --refs            # literal /realm paths in source must exist
```

## Generations

Each `scan` or `refresh` builds a complete generation in a private directory,
reopens and validates every relation in `inventory.duckdb`, then switches one
`current` pointer. Queries and status checks can read the previous generation
during a scan. The publisher waits for those readers at the switch, then
rechecks the judgment ledger while imports are excluded. If an import changed
the ledger during the build, the previous generation stays current and
`status` reports stale classifications. A failed build retains its candidate.

The publisher records the switch before retiring old generations and abandoned
candidates. A cleanup failure leaves the new inventory current.
`refresh --retained-inputs PATH` preserves prior scan evidence for explicit
reconciliation. It records that the restored scan was not fresh.

Use `status.scan.finished_at` and `scan_age_seconds` to date observations.
Age is unknown for undated retained inputs. `published_at` dates the
generation, and `operation` distinguishes a scan, classification refresh,
restore or unknown historical publication. `scan_roots_match_defaults`
compares the recorded roots with today's defaults. A valid generation and
an up-to-date judgment ledger say nothing about later filesystem changes.
Check coverage and the recorded exclusions before using absence as evidence.

The walkers write directory and content rows to zstd-compressed JSONL in
job-owned scratch, and one DuckDB transaction reads them. A pipe would be
smaller still, but DuckDB cannot spill `read_json`'s input buffers from a
pipe; a seekable file lets it stream and spill. Compression keeps that copy
to about a tenth of the plain JSON. The transaction checkpoints at commit (`wal_autocheckpoint=0B`) so the new tables
are written directly instead of being journaled and then checkpointed again. `nodes` and `files` each have one
stored representation. `inventory` and content comparison views query those
tables; the derived `all_paths` table groups paths once for classification. JSONL and Parquet scan copies are no longer published.
`query` uses `inventory.duckdb` for content and directory relations. Refreshing
a legacy generation imports its content table once into the unified database.

Consumer census (2026-10-27): searches for `fs-index`, `files.jsonl`,
`nodes.jsonl`, `inventory.duckdb`, `content.duckdb`, `files.parquet` and
`nodes.parquet` across Sinnix `scripts/`, `pkgs/`, `modules/` (including
`pkgs/sinnix-agent-gateway/`) and `/realm/project/sinity-lynchpin/repo` found:

- `sinnix_fs/inventory.py` materializes observations, refreshes the database
  and serves status and queries. The walkers in `observations.py` stream rows.
  `generations.py` owns the pointer and reader lifetimes. `judgments.py` owns
  imports and reports independently of the rebuildable database.
- `pkgs/sinnix-fs/tests/test_integrity.py` and `test_materialization.py`:
  synthetic scanner inputs and database readers, updated with the publisher.
- No gateway or Lynchpin fs-index table reader.
  `/realm/project/lynchpin/repo` is absent on this host.

A synthetic test requires compressed scratch inputs, compares the scan's
tables with a plain-file build and checks that the scratch is removed. A
representative 35,000-directory scan (2026-12-21) wrote 1.22 times its
19.7 MB generation, against 2.9 times with plain JSONL scratch. A full scan's
systemd write accounting is not yet measured (target <=1.5 times the
resulting generation size).

DuckDB chooses the buffer pool size and worker count for each session.
It sizes the pool at about 80% of its cgroup's `memory.max`, or of physical
RAM when the cgroup has no limit (24.9 GiB on this host). AgentCTL no longer
bounds job memory, so `fs_index_scan`, `fs_index_refresh` and `fs_index_restore` declare
`MemoryMax=6G` in `.agentctl/project.toml`; DuckDB then takes about 4.7 GiB
and spills larger joins to scratch.
Prefix judgments use disjoint lexical intervals so the join can spill to
scratch. Writers use a private spill directory and remove it when the
statement ends. An engine error retains DuckDB's own diagnostic. For
SIGKILL check the pressure service and kernel logs to determine the cause.
Read-only queries run in DuckDB's safe mode and cannot write files.

## Content fingerprints

The walker probes MIME types with up to 96 paths per `file` process, across
directory boundaries. NUL-delimited names and answers must match the request
in order. Failed batches split down to individual paths as needed. Each
fingerprint still checks the version observed before the probe. Eligible
excerpts and line counts come from the same validated bytes as the full
digest. No payloads or MIME results are cached between walks.

Files up to 8 MiB get a full SHA-256 (`fingerprint_kind: sha256-full`). Larger
files get `sample_sha256` from the first MiB, the last MiB and the size
(`sha256-head-tail-size-v1`). Matching samples are candidates only; the
`duplicates` view uses full digests, and `sampled_duplicate_candidates` is
separate. Even a full-digest match does not mean a copy may be deleted.

Each file's identity and modification time are checked before and after it is
read; symlinks and special files are never opened. Version-1 scans stored both
kinds of digest in one `sha256` column; on import, values for files over 8 MiB
are treated as samples.

## Coverage and boundaries

The scanner stops at configured boundaries (temporary work trees, Polylogue's
archives (the live one and its preserved copies), Stashbox's store, build and
dependency directories) and records a `collection_boundary` row with the
reason, never a guessed file count. A
boundary does not mean empty or unimportant. Missing roots, unreadable
directories and files that fail to read are recorded as errors, and
`status` reports coverage as incomplete when any exist. Directory totals above
an error are marked incomplete too. Roots are resolved to absolute paths
before matching exclusions, so an alias cannot bypass a boundary.

## Judgments

`judgments.jsonl` in the index directory holds authored
records, not derived data. `judgments` reads them directly, without DuckDB or
a rescan:

- `explain PATH`: the winning value for each facet (topic, role,
  maintenance_owner, preservation) with its source line. Operator decisions
  win, then the latest, then the most specific path. Equal-ranked
  disagreements are reported as ambiguous. An explicit `unknown` on a child
  masks a parent's value.
- `audit [--check-paths]`: invalid, ambiguous and noncanonical records; with
  `--check-paths`, also paths that no longer exist (history is kept as is).
- `report [--group-by role] [--role R] [--current-only]`: a Markdown
  projection of the ledger.
- `import FILE [--expected-sha256 HASH] [--allow-legacy-roles]`: validates the
  whole batch, locks the ledger and appends new records atomically; repeating
  an import is a no-op.
- `vocabulary`: the role codes (`collection-role-v2`). A role is a broad
  function; `detail` keeps the original wording.

Reads are capped at 8 MiB and 25,000 records. Exit 2 means an input or access
failure; exit 1 means audit findings or an ambiguous answer. A role,
maintenance owner or preservation note is never deletion permission or a
backup guarantee. The SQL `coverage` table summarizes legacy `subject`
decisions; inspection progress lives in the [file catalog](file-catalog.md).

## Note links

`note-links` plans repairs for wiki-style Markdown links in the chosen roots,
using unique front-matter IDs, aliases or exact filenames; `--reference-root`
directories provide targets but are never edited. It prints proposals with
source and target hashes and writes nothing. Ambiguous, self-referencing or
anchored links are left alone, and an incomplete scan yields no proposals.
Exit 2 means incomplete input, 1 that links were found, 0 none.

## Literal references

`sinnix fs layout --refs` finds literal `/realm` paths in sinnix,
Lynchpin and Polylogue source and exits 1 when a referenced path is missing.
The audit retains fixtures, examples, help text, historical inputs, selectors
and output locations with their source roles. Only required input literals
assert current availability. Explicit optional, historical, migration, pattern
and output roles use an inline `# sinnix-path: ROLE` marker at their consumer;
unknown roles fail the audit. `--refs --json` reports every role and the missing
required paths. Missing examples and retired-address migration guards do not
claim a broken consumer. An unreachable repository exits 2.

## Tests

`pkgs/sinnix-fs/tests` uses small synthetic files and real DuckDB databases,
including same-sample-different-middle files, legacy digest demotion, files
changing during a scan, FIFOs, aliases and malformed JSON.

## Maintenance

`sinnix fs maintain plan` emits a bounded JSON plan without traversing payloads.
It reports mounted-volume availability and the 15% Realm / 10% outer-volume
targets. `sinnix fs maintain admission` admits discretionary work at or above
10% / 5%, and exits 1 below either floor or when a required observation is
unavailable. The fresh-scan CLI and scheduled Lynchpin units
select their Realm output volume for this live condition. `--volume /outer-realm`
checks an outer-disk writer explicitly; an offline selected destination defers.
An unrelated full media disk does not block Realm-only work. The existing timers
retry on their next firing; there is no separate paused-job scheduler. Manual
Lynchpin operations, retained-input recovery, captures, backups and maintenance
remain available. No running job is interrupted and no space is reserved.
`sinnix fs maintain forecast` and the maintenance plan read capacity history
through the machine-telemetry segment owner. Its existing collector records
exact block counts and fragment size every five minutes, with filesystem UUID,
mount root, host and observed boot/mount identity. Existing sealed history is
retained; files predating this table remain explicit coverage absences.
The reader holds the owner's shared lock, validates membership and opens SQLite
read-only. Missing or changed members make the forecast unavailable.

The projection horizon is 30 days and requires 30 days of comparable observations,
with no gap over 30 minutes and a latest observation at most 15 minutes old.
UUID, mount root or total-capacity changes split the series. It sums positive
decreases in available bytes over the observed span; cleanup increases do not
cancel consumption. Rates, projections and threshold-crossing times use exact
rationals. The output names the selected segment/row identities, actual coverage
and assumptions. Until this history exists it reports insufficient history.
Admission uses current availability independently of this projection.

Offline outer mounts
are not activated for a capacity check. Mount IDs and an open mount descriptor
bind each capacity observation, so an unmount race cannot silently probe a
different filesystem. Filesystem availability is not an
estimate of exclusive or reclaimable Btrfs extents.

One executable lifecycle is `uv cache prune`: uv owns dangling entries
and in-use refusal. The plan binds the physical cache root's device, inode
and owner. Apply checks the exact plan SHA-256, refuses a replaced or symlinked
root, and pins the reviewed directory through an inherited descriptor. No force
flag or command from the plan is executed. Queue the operation with
`agentctl job start sinnix filesystem_maintenance -- PLAN --expected-sha256 SHA`.
The native exit status and output remain visible; a filesystem-space delta
includes concurrent activity and is not attributed wholly to pruning.

Historical scan inputs, manifests, AgentCTL events, genomes and uncertain
subvolumes are retained. The maintenance surface does not authorize deleting
them by age, size or a generated label. Their owners must establish exact
rebuildability, references and preservation before another lifecycle can retire
them. Plans are transient review inputs, not another state database.

Use `sinnix fs maintain account ABSOLUTE_PATH...` through the declared
`filesystem_accounting` operation for compression and sharing measurements.
It invokes the packaged native `compsize` and `btrfs filesystem du` tools with
noninteractive read-only root access, retains their complete output and exit
statuses, and returns incomplete on either failure. Physical roots and native
output distinguish requested addresses from current extent observations.
Protected paths are resolved and inspected with the same read-only root access.
`compsize` counts referenced extents once, including compression; those
extents can also belong to files outside the selected set. Reported bytes
therefore do not equal reclaimable bytes. Neither measurement is a backup
check or deletion decision.

`plan --owner nix-store` selects native Nix garbage collection. Review native
unreachable paths with the `filesystem_store_gc_plan` operation, then apply the
digest-bound plan through `filesystem_maintenance`. The local Nix daemon owns
GC roots, concurrent temporary roots and collection locks. This route never
removes profile or generation roots and never uses forced store-path deletion.
Nix configuration environment overrides are removed before calling the fixed
local daemon route. Its complete output and failure status remain in the receipt.
