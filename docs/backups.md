# Backups

The data products, Sinex and Polylogue, are backed up four times a day with restic into
repositories on Realm's drive (see "restic: Sinex and Polylogue").
Borg archives the other scheduled datasets to the HDD at
`/outer-realm/backup/`. Nothing is stored off-site.

## How the jobs run

Every backup unit runs one command of `sinnix-backup`, the Python package in
`pkgs/sinnix-backup/`: `drain persist|realm|genome`, `nightly`,
`take-snapshots`, `sinex-stores`, `polylogue-dumps`,
`polylogue-state`, `hourly-persist`, `hourly-live`, `maintain`,
`expire-dumps`, `check-repositories`, `audit-realm`,
`check-beads-restore`, `custody` and `custody-sample`. The capacity record runs its own
`sinnix-backup-capacity` script. Every command reads its paths, repositories,
exclusions and settings from `/etc/sinnix/backup.json`, which
`modules/backup.nix` builds; `modules/lib/backup/units.nix` declares the
units, their dependencies, deadlines and timers.

`sinnix.backup.archive.enable = false` pauses archive backups: every Borg
unit stays defined and starts by hand (`systemctl start <unit>`), but no
timer starts the drain coordinator, the hourly jobs, capacity, verification,
the Beads restore check or the sampled restores, and the repository upkeep
lanes (integrity, maintenance, capacity) leave the health sweep. The copy and
restore-check lanes stay: a paused series leaves its datasets without a
current second copy, and the sweep says so. The `btrbk-*` timers keep taking snapshots and deleting them by count. The
nightly dumps (Polylogue, telemetry) are started only by the coordinator, so
they pause too. The restic backups have their own timers and do not pause.

On sinnix-prime the HDD is writable again. The recovered collection on
Realm is a separate subvolume. The Realm group snapshots the whole collection
under `.btrfs/recovery`. The `recovery-*` series in the Realm repository
archives those cuts except for the two `sinnix.backup.recovery.localOnly`
paths (acquired datasets and the disk image). Local snapshots share the
source disk. Losing that disk loses those local-only paths.

The Realm archive job processes the task stores first. If one source fails,
it still tries the remaining independent cuts and reports failure. When the
weekly Beads drill and nightly coordinator start together after downtime,
the drill waits for the coordinator to finish before looking for an archive.

`sinnix backup plan <label>` (including `realm`, `recovery` and `beads-state`) shows what the
drain would do, without taking the Borg lock or changing anything: the policy
hash, each queued snapshot with the archive name and complete `borg create`
arguments it would get, and the snapshots the drain would then delete. If a
local snapshot cannot be verified for deletion, `prune_error` gives the
reason and the archive queue is still shown.
`sinnix backup maintain --dry-run` previews retention. The health probes run
`sinnix-backup freshness <label>`, `acquisition-freshness` and
`audit-status`.

The backup tests use the evaluated test-host policy. The
`backup-unit-suite` runs in the ordinary Nix builder and covers the files
cache, retention and other tests that can run with its syscall filter.
`backup-suite` runs the tests marked `filesystem_metadata` in a VM so
Borg can read and write real extended attributes and ACLs.

## restic: Sinex and Polylogue

Sinex keeps its live store on the Kingston drive (`/mnt/nvme-1tb`) and
Polylogue its archive on Realm's drive, for which the second repository below
is the copy on another drive. The backups go to restic repositories on Realm's drive,
under `/realm/backup/restic/`, a nested Btrfs subvolume that Realm's snapshots
leave out. `modules/backup-restic.nix` declares the directory, the Polylogue
job and its restore check; `modules/services/sinex/bridge.nix` points Sinex's
own backup service at its repositories. `restic-layout.service` creates the
subvolume and each repository directory for its owner, and every restic unit
requires it: systemd-tmpfiles refuses root- or `sinex`-owned paths below
`/realm`, which belongs to the operator.

| Repository                        | Holds                                                                                            | Written by                                                           |
| --------------------------------- | ------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------- |
| `/realm/backup/restic/sinex`      | Sinex's prepared backup: database dump, committed segment prefixes, producer state and manifest  | `sinex-backup` as the `sinex` user, at 04:30, 10:30, 16:30 and 22:30 |
| `/realm/backup/restic/sinex-keys` | the wrapped data-key dump of the same hold, and the same manifest                                | the same run                                                         |
| `/realm/backup/restic/polylogue`  | Polylogue's `archive/`: `archive.json`, the four databases with their WAL files, and `segments/` | `polylogue-restic-backup` as root, at 00:30, 06:30, 12:30 and 18:30  |

All three use one password, the agenix secret `restic-password`; Polylogue's
job and Sinex's units receive it as a systemd credential. Sinex's backup and
both weekly restore checks have persistent timers, so a run missed while the
machine was off starts at boot. The Polylogue backup starts when
`btrbk-development.service` succeeds, which includes that unit's persistent
catch-up cut at boot, so the catch-up backs up the new cut rather than only
the previous one; its :30 timer retries a run that failed. The backups run as ordinary
`system.slice` services at default CPU and I/O priority (`Nice=0`,
best-effort I/O); nothing lowers them, and on the NVMe drives, which have no
I/O scheduler, an idle I/O class would not be enforced anyway
(`docs/resource-control.md`, "CPU and I/O"). Their interference is bounded by
running every six hours, not by scheduling class. A Sinex run takes four to five minutes and reads about 33 GB; a
Polylogue run takes two to three minutes and reads the whole archive (about
100 GB) back from the repository to check its packs.

**Freshness.** The health sweep alerts, like a failed unit, when a receipt
is not rewritten in time: `polylogue-backup.json` and Sinex's
`latest-complete.json` after 30 hours, the two restore-check receipts after
eight days. A job that stops running is noticed as well as one that fails.
The sweep reads only each file's time: Sinex's artifact directory carries an
execute-only ACL entry for the operator, and `latest-complete.json` is a link
into a private run directory, so the sweep takes the link's own time.

`pkgs.restic` on this host is Sinex's restic package
(`flake/overlay/package/restic.nix`): restic with its local backend also
syncing the parent of each directory it creates, which upstream does not, so
a power loss soon after a repository is created cannot drop a pack directory
with the packs synced into it. Sinex's `nix/restic.nix` holds the patch.
Every unit runs restic with `--no-cache`: the repositories are local, and no
cache answers for them.

**Sinex.** `sinex-backup` takes a new hold through `sinexctl backup
prepare`, snapshots the `main` and `keys` parts into their two repositories
(each snapshot holds `main/...` or `keys/...` and carries a `hold:` tag),
reads each snapshot back by that tag, reads every pack the snapshot uses
(`restic check --read-data` restricted to it), and only then releases the
hold. A failed run keeps its staging directory and hold under
`/var/lib/sinex-current/daemon/backups/<run>`; `latest-attempt` names the last
run and `latest-complete.json` the last completed pair. Sinex's
`docs/operations.md` ("The deployed archive pair") is the full contract.

**Polylogue.** The job backs up every btrbk cut of the archive subvolume
(`/realm/.btrfs/polylogue-archive/`; btrbk cuts it at 00, 06, 12 and
18 when it changed) newer than the newest cut already backed up, oldest first,
so snapshot times follow cut order. It holds a shared lock on each cut so the
count-based deletion passes it over, and backs it up from inside the cut, so
every snapshot holds the archive's files at its root and all cuts form one
series. Each snapshot carries a `cut:` tag. When the newest cut is more than
13 hours old (two missed cuts) and the live archive changed after it, the job
fails instead of reporting nothing to do: the cuts have stopped. The previous
snapshot is the parent, so restic reads only files whose size, times or inode
changed; a cut keeps unchanged files' inodes and times, so unchanged segments
are not read again. `-shm` files are left out. The index and staging scratch
are siblings of `archive/`, outside the cut, and are rebuilt from it. restic
chunks every file by content (about 1 MiB chunks, zstd compression), so a
grown segment adds its new bytes and a changed database the chunks around its
changed pages. The job checks all new snapshot IDs together, reading each
pack they use once, including packs only an intermediate cut needs. It keeps
all the cuts locked until the check finishes. If the run fails, the previous
receipt stands and the next run replaces the unverified snapshots for the
pending cuts. Only after a successful check does it publish the newest
snapshot’s receipt, `/realm/backup/restic/polylogue-backup.json`: the
snapshot, the cut, the parent, restic's counts of new, changed and unchanged
files, the bytes added, the duration, the number of snapshots and the
repository size. The units run with `TZ=UTC`, so snapshot times compare as
strings.

**Second repository.** `sinnix.backup.restic.second` keeps Polylogue's archive
in a repository on another drive too, for the time its live archive and the
first repository share one. `polylogue-restic-second-backup` runs daily from
the same cuts and does not read the first repository, so a fault there cannot
spread. It fails before writing when less than the declared space could stay
free. Create the repository once with
`systemctl start polylogue-restic-second-init`. Both restore checks use a private
`/var/cache/polylogue-restic-verify` on the system SSD. The offline reader
performs many small random reads. Each restore checks free space against the
whole cut before extraction and cleans up its own working directory. One
lock serializes the secondary copy and both restores across timer starts.
A primary backup can proceed independently.

**Retention.** Nothing runs `restic forget`, so every snapshot is kept;
nothing deletes a recovery point by age. Unchanged chunks are stored once, so
the repositories grow by what changed: the bytes appended to segments, the
changed database chunks and each run's Sinex dump. In December 2026 Polylogue
added about 1.2 GB a day and Sinex about 1 GB per daily run. Removing old
recovery points is a deliberate act: `restic forget <id>` followed by
`restic prune`; a retention policy is the operator's decision.

**First run** after an activation that adds these units:

```sh
sudo systemctl start sinex-backup-init.service polylogue-restic-init.service
agentctl job start sinnix backup_restic_sinex
agentctl job start sinnix backup_restic_polylogue
agentctl job start sinnix backup_restore_database_check_sinex
agentctl job start sinnix backup_restore_check_polylogue
```

The two init units create the repositories once and do nothing when they
exist; nothing else creates a repository, so a missing mount or a wrong path
fails the backup instead of starting an empty series elsewhere.

**Restore checks.** Each runs weekly on its own timer, ordered after a backup
queued with it (the backup's `restic check` takes the repository's exclusive
lock), is one declared operation, and writes a receipt.

- `backup_restore_database_check_sinex` (`sinex-backup-restore-check.service`)
  restores the newest pair (the main snapshot of the newest hold that has
  exactly one keys snapshot) into
  `/realm/tmp/sinex-restore-check/` (bound over the service's own scratch
  directory, since the copy is larger than the live database), requires both
  manifests to be identical and name that hold, and checks every manifest
  file by length and BLAKE3. It then restores the database in a private
  PostgreSQL cluster and compares the restored commit position with the
  manifest before publishing the receipt. Thursday 07:30. Receipt:
  `/var/lib/sinex-current/daemon/backups/latest-restore-check.json`.
- `backup_restore_check_polylogue` (`polylogue-restic-restore-check.service`)
  restores the newest snapshot into `/realm/tmp/restic-restore-check/` and
  compares every file and BLAKE3 hash with the pinned btrbk cut. The
  selected Polylogue runs `dev verify HOME --json` on the stopped copy.
  A nonzero exit, missing answer, problems or incomplete recovery fail
  the check. The first compatible Polylogue is the release containing
  6adfe68e7b (the offline verifier and `recovery.complete`). Keep the
  earlier restore unit until that release and its archive layout are in
  place. Snapshot creation and repository readback work across the switch
  without Polylogue. Wednesday 07:30. Receipt:
  `/realm/backup/restic/polylogue-restore-check.json`. The cut must still
  exist (btrbk keeps eight, two days); otherwise run the backup first.

Both checks read the repository directly and remove their scratch copy.

**Restoring by hand.** As root (or as `sinex` for Sinex's repositories):

```sh
export RESTIC_PASSWORD_FILE=/run/agenix/restic-password
restic --repo=/realm/backup/restic/polylogue snapshots
restic --repo=/realm/backup/restic/polylogue restore <id> --target=/realm/tmp/restore/archive
```

**Polylogue restore.** A snapshot restores as the contents of `archive/`
(Polylogue's `docs/installing.md`, "Backup and restore").

1. Stop the daemon, the archive's only writer:
   `systemctl --user stop polylogue-live`. Hooks and browser capture are thin
   clients: while it is stopped they keep writing to their spools under
   `~/.local/state/polylogue`, outside the archive, and the daemon takes them
   in when it starts. Stop `btrbk-development.timer` and the restic timers too, so no cut or
   backup reads a half-restored archive.
2. The archive must be a Btrfs subvolume at its path,
   `/realm/state/polylogue/data/polylogue/archive`, owned by the
   operator, mode 0700: btrbk cuts that subvolume, and a plain directory
   there would leave Polylogue without cuts or restic backups. Move the old
   one aside (`mv archive archive.before-restore`), then
   `btrfs subvolume create archive`, then give it to the operator with mode 0700.
3. Restore into it as root: `restic restore <id> --target=<that path>`;
   restic keeps the recorded owners and modes.
4. Start the daemon and run `polylogue status --verify`. Remove the set-aside
   copy once the restored archive serves.

**Sinex restore.** Take the main and keys snapshots of one hold, restore both
into one directory (they land as `main/` and `keys/`) and follow Sinex's
`docs/operations.md` ("Restore"). First stop `sinex-backup.timer` (and the
restore check's timer), so no backup takes a hold against the stopped or
half-restored deployment, and start them again after Sinex serves. On this
host the parts go back to:

| Restored path                            | Host path                                                                                                                                                                        | Owner and mode                                   |
| ---------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| `main/sinex.dump`, `keys/data-keys.dump` | the database, through `sinexd admin restore-database --from <restore directory>`                                                                                                 | PostgreSQL superuser                             |
| `main/segments/`                         | `/var/lib/sinex-current/daemon/store/segments/`                                                                                                                                  | `sinex:sinex`, directory 0770, files 0600        |
| `main/producers/session-sinnix-prime/`   | the session producer's state, `/var/lib/sinex-current/session/`: `positions/`, and `spool/<n>` to the input that entry `n` of its `bindings.json` names (`session/spool/<name>`) | the operator, directories 0700, files 0600       |
| `main/local-sources/`                    | the daemon's own capture spools: `spool/<n>` to the input that entry `n` of its `bindings.json` names (`/var/lib/sinex-current/daemon/spool/journald`, `.../telemetry`)          | `sinex:sinex`, `journald` 0755, `telemetry` 0770 |

Producer state is optional: without it producers start over from their
sources. Commits Sinex acknowledged after the backup's hold are lost; a
producer resends only what is still in its source or spool, so data whose
source cannot be read again (clipboard, notifications, window focus, journal
entries already rotated away) is gone. Restoring the newest of the four daily
pairs bounds that loss to about six hours.

With Sinex d99496f5dead or older, a restored producer reads the spool file that
was open at the backup again from its start, because Sinex knows such a file by
its inode and a restored copy has a new one. Some kinds are then stored twice,
up to about an hour per source. `sxnext-oyz` lists them and says how to find
and archive the second set; Sinex #3521 fixes it. A state cut is not affected:
a Btrfs snapshot keeps the inodes.

`docs/key-recovery.md` covers recovering the password without this machine.

**Off-site.** None yet. Adding a destination means a second repository there,
filled with `restic copy` from each local repository after its snapshot, or
a restic repository created directly on an S3, B2 or SFTP backend; contents
and file names are encrypted before they leave.

### Retained Sinex deployments

Stopped Sinex deployments listed in `sinnix.services.sinex.retainedStores`
(none today) are archived whole by the `borgbackup-job-sinex-blobs` job until
their import into the running Sinex has been compared.

### Local Sinex cuts

btrbk also cuts Sinex's current state, the Kingston volume's `sinex`
subvolume mounted at `/var/lib/sinex-current` (database cluster, daemon
state, store and session state), into `/mnt/nvme-1tb/.btrfs/sinex/` (root
only, 0700) with the other sources at 00, 06, 12 and 18. `take-snapshots`
keeps the newest two. No Borg series reads them; they are local,
crash-consistent recovery points on the same drive, and the restic pair is
the backup. Each cut pins the database pages PostgreSQL rewrites until it is
deleted, twelve hours later.

### Restore a state cut

For an activation rollback use the read-only cuts under
`$(labd root)/rollback`, or `pre-upgrade` during a pending Sinex schema step.
Preserve post-cut writes separately. For Polylogue, stop the daemon and
other writers, set the original state aside, restore a writable snapshot of
`polylogue` and put writable snapshots of `archive` and `scratch` at their
empty stubs under `data/polylogue` before restarting. Take each part from
the volume it belongs to: parts of a home on /realm lie under
`/realm/state/.labd` with the same cut name. If the part `polylogue` has
expired, create the home and its empty stubs anew; the daemon then fills an
empty index from the archive, which takes about two hours. For Sinex, substitute
the cut’s `sinex` subvolume for the btrbk snapshot in step 3 below.

To return to a cut, the services must end up on the replacement subvolume,
not on the one a rename only hid. `/var/lib/sinex-current` is its own mount
of `state/sinex` by path, and renaming the subvolume through the Kingston
top-level mount does not move that mount.

1. Stop the timers and units that write or read it: `btrbk-development.timer`,
   `sinex-backup.timer`, `sinex-backup-restore-check.timer`, then
   `sinex-session` (user unit), `sinex-capture-journald`, `sinexd`,
   `sinex-nats`, `postgresql`, and any running `btrbk-development` or `sinex-backup`.
   `systemctl list-dependencies --reverse 'var-lib-sinex\x2dcurrent.mount'`
   lists the current system units.
2. Unmount `/var/lib/sinex-current` and confirm nothing holds it
   (`findmnt /var/lib/sinex-current` prints nothing).
3. In `/mnt/nvme-1tb/state`, rename `sinex` to a dated name; keep it until
   the end. Create the replacement with
   `btrfs subvolume snapshot /mnt/nvme-1tb/.btrfs/sinex/<cut> /mnt/nvme-1tb/state/sinex`
   (without `-r`, so it is writable).
4. Mount it again (`systemctl start 'var-lib-sinex\x2dcurrent.mount'`) and
   check that `btrfs subvolume show /var/lib/sinex-current` reports the new
   subvolume's ID and UUID, not the preserved one's.
5. Start `postgresql`, `sinex-nats`, `sinexd`, then the producers and the
   timers. Read recent events through Sinex and let PostgreSQL's recovery
   complete before deleting the preserved subvolume.

## Retention

`borgbackup-maintenance` runs after the archive jobs in the nightly
coordinator. A completed pass is due again after 20 hours. Lock contention
leaves it due for the next coordinator attempt. A completion older than 48
hours is unhealthy.

Active series retain every archive from the last 48 hours, then 14 daily,
8 weekly and 12 monthly recovery points. These are counts of periods containing
backups, not elapsed-age limits. Retired series (`sinnix-prime-realm-*`,
`sinnix-prime-persist-*`, `machine-telemetry-dumps-*`, and `genome-genome.*` on a
host without a separate genome volume) retain six monthly
milestones; archives older than 365 days expire even when the series has stopped.
A version present only in a removed recovery point is no longer recoverable.

When removing a local copy that must survive rolling retention, archive the
specific files in the same repository under a `cold-history-*` name. Ordinary
maintenance selects only the configured rotating series, so that name keeps
the cold archive outside automatic expiry and lets Borg share chunks with the
rolling backups. Record the new archive ID and restore the files to verify
their bytes before releasing the local copy. Any later removal of the cold
archive needs its own custody decision.

For files already in a rolling archive, use Borg's `recreate --target` with
exact path selection and no recompression or rechunking. Verify the target's
membership and the original archive ID after the copy.

Each pass records archive names and IDs before and after pruning under
`/persist/root/.cache/borg-drain/retention/`. Compaction, which releases
unreferenced chunks, runs on the first pass at least 6.5 days after the last
one: at every pass it rewrote hundreds of gigabytes of segments a week to
return space. Shared chunks remain until their last reference is removed.
`agentctl job start sinnix backup_retention_plan` previews the installed policy
(`borgbackup-retention-plan` runs `sinnix-backup maintain --dry-run`);
`agentctl job start sinnix backup_maintenance` runs it when due.
Both run the systemd service, so inspect its journal for archive
selection and statistics. A deferred run does not mean pruning completed.

`borgbackup-capacity` runs every six hours at :45, recording allocated repository
sizes, filesystem free bytes and the time of the last compaction in
`/persist/root/.cache/borg-drain/capacity.json`. Free space falls
between the weekly compactions, which return what pruning freed, so it
forecasts at two paces, each the median of the last five weeks:

- What each compaction leaves, compared with the one before. The unit fails
  when this projects the destination full within 30 days, the time to buy and
  seed another disk. It needs compactions at least six days apart, and starts
  again after a measurement gap longer than a week.
- What a week uses before its compaction. The unit fails when the space left
  would not last until the next compaction (counted as at least two days away).

One large archive does not set either pace for good, so the alert clears once
ordinary weeks follow or space is freed. The failure message names the three
repositories that grew most over the last five weeks. A new destination starts
a new history.
`agentctl job start sinnix backup_capacity` measures immediately. A failing
exit still records the measurement; the unit's failure notification carries it.

For archive-level size diagnosis, `agentctl job start sinnix
backup_archive_inventory -- --repository <repository> --archive <archive>` reads
one archive's metadata and reports logical bytes by path prefix. Shared chunks
make these different from reclaimable physical bytes. To check the path end to
end, take a new cut with `backup_snapshot`, then archive it with
`backup_drain`; inspect both units and their snapshot markers afterwards.

For local cleanup candidates, `agentctl job start sinnix filesystem_usage --
<absolute-path> ...` measures allocated directory bytes to depth two, without
crossing filesystem boundaries, at idle I/O priority. The filesystem index can
suggest roots, but its dated observations need a fresh measurement. Directory
totals include shared extents and do not predict reclaimed filesystem space;
`filesystem_accounting` provides compression and sharing details for explicit
paths. Neither measurement establishes that a directory is disposable.

## What is backed up

| Source                                        | How                                                                                                                                                                             | When                                             | Repository                                                    |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ | ------------------------------------------------------------- |
| `/realm`                                      | btrbk read-only snapshot, archived by the Borg job                                                                                                                              | snapshots 00/06/12/18:00, drain nightly 03:05    | `borg-realm-v2`                                               |
| `/persist`                                    | btrbk read-only snapshot, archived by the Borg job                                                                                                                              | same as `/realm`                                 | `borg-persist-v1`                                             |
| Running Sinex                                 | `sinex-backup`: a backup Sinex prepares at one held boundary (database, keys, segments, producer state), snapshotted into two restic repositories (see "restic" above)          | 04:30, 10:30, 16:30, 22:30                       | restic `sinex`, `sinex-keys` on `/realm`                      |
| Running Sinex, local cuts                     | btrbk read-only snapshot of `/var/lib/sinex-current`, the newest eight kept (see "Local Sinex cuts")                                                                            | 00/06/12/18:00                                   | none, same drive                                              |
| Polylogue archive, restic                     | every btrbk cut of `archive/`, snapshotted into restic (see "restic" above)                                                                                                     | 00:30, 06:30, 12:30, 18:30                       | restic `polylogue` on `/realm`                                |
| Retained Sinex deployments                    | the whole stopped deployment read in place, its PostgreSQL cluster included                                                                                                     | nightly coordinator                              | `borg-sinex-blobs-v1`                                         |
| Polylogue state                               | hooks archived directly from a read-only snapshot of its subvolume                                                                                                              | nightly coordinator                              | `borg-polylogue-state-v1`                                     |
| Polylogue live archive                        | Dedicated Btrfs snapshot on Sinnix Prime, covering the archive databases and segments together. Other hosts keep it in the Realm snapshot.                                      | six-hour cuts only when changed, drained nightly | `borg-realm-v2`, `polylogue-archive-*` series on Sinnix Prime |
| Polylogue live spools                         | `~/.local/state/polylogue` (hook, browser and collector spools; the AI Studio Drive token), persisted on `/persist`                                                             | same as `/persist`                               | `borg-persist-v1`                                             |
| Polylogue archive databases, hourly           | `.dump` of `inputs.db`, `authored.db` and `queries.db`, each streamed in one read transaction to its own archive series. Restore a complete archive from the `/realm` snapshot. | hourly at :47                                    | `borg-live-small-v1`                                          |
| Beads task databases and Sinex spools, hourly | the `state/tasks` tree and the producer spools, read in place                                                                                                                   | hourly at :47                                    | `borg-live-small-v1`, `live-small-*` series                   |
| Telemetry database dumps                      | `--rsyncable` zstd copies in `state/db-dumps/`, archived with `/realm`                                                                                                          | dumps before nightly cut, seal Sunday            | `borg-realm-v2`                                               |

Each archive leaves out regenerable and re-acquirable paths; "Exclusions and
why" below lists them with their reasons.

`borg-root-snapshots-v1` holds a finished series: root filesystems from before
each wipe, 31 May to 17 November 2026. Nothing writes, prunes or expires it;
the weekly integrity check reads it.

The coordinator runs nightly at 03:05 and once 45 minutes after boot. The
persistent calendar catches a missed nightly window; the independent boot
trigger also catches a night interrupted after its calendar event fired. Both
triggers start the same service, which cannot overlap itself. Resume
an interrupted or failed pass manually with
`agentctl job start sinnix backup_drain` after checking its units and which
process holds the Borg lock.

It starts the configured telemetry and Polylogue SQLite dump units, then asks
each `btrbk-<group>.service` for a normal acquisition containing those new
dumps; a failed group does not stop the others, but the acquisition then does
not count as complete. If a dump fails, it skips that additional cut and still attempts the independent archive
and maintenance jobs, returning failure at the end. The existing six-hour
btrbk schedule remains; no queued restore point is dropped or coalesced.

An acquisition receipt, written to disk before it counts, records only
successful dumps plus a completed btrbk acquisition. Its 20-hour freshness and dump/snapshot-policy hash
avoid repeating dumps and extra cuts when the boot and calendar wakes follow
each other. An interrupted archive phase reuses that acquisition while the
per-snapshot receipts decide its remaining queue. Changed policy,
missing/invalid receipts or a stale acquisition make dumps and acquisition due.
Direct Polylogue/Sinex archive calls and local dump expiry likewise reuse their
existing success markers only within 20 hours and with matching input policy.
Starting a unit by hand skips these checks.

The sequence first archives daily Polylogue state and the retained Sinex
deployments, then runs Realm, optional
genome, Persist and root snapshot archival, followed
by retention maintenance, the due Realm coverage audit and verified local dump expiry. These jobs have
no independent timers on backup hosts. Telemetry-only hosts retain their dump
timer. Each job keeps its own resources, proof, due checks and deadline.
The coordinator owns no Borg lock while waiting for children; the children
acquire and release it themselves. Stopping the coordinator propagates to its
children, preserving their existing failed-cut and unacknowledged-source rules.
Adding or re-enabling the boot timer on a machine already past 45 minutes
can start this full sequence immediately during activation. With a retained
persistent trigger timestamp, systemd can instead suppress that already-past
boot expression; inspect the actual next trigger and service state.
The normal boot trigger is scheduled when the timer starts before 45 minutes.
Use the declared `backup_drain` operation for deployment recovery when no
automatic start is pending. Sequence activation and recovery with other
IO-heavy jobs and inspect the retained queue first.
Activation does not restart the coordinator or any other backup unit.
Polylogue state keeps its 90-minute deadline; Sinex blobs have a six-hour
start deadline instead of an infinite one. A timeout keeps canonical input
and failed hook cuts for recovery. Its overall deadline is 56h15m, or
80h15m with genome, so a large retained
backlog can extend beyond one night. The `backup_drain` caller runs as an independent service
without an outer AgentCTL deadline. The systemd coordinator keeps its finite 80h15m maximum;
systemd remains the owner of child deadlines and cancellation.
This maximum is not a nightly SLA or
a waiver of the 36-hour source alert: a large retained backlog can fail that
alert while remaining safely resumable. A successful unit start alone is not
proof every source has an accepted archive; inspect the per-source receipts.

Daily direct-path archives run before complete historical snapshot queues so
a multi-day Realm/genome backlog cannot consume their daily start window.
That trades their runtime before Realm's space-sensitive drain; each drain
processes the finite queue of cuts still kept locally, newest first.

The Realm, Persist and genome drains take the global Borg lock once per
snapshot: for one cut's create, verification and acknowledgement, and again
for each snapshot deletion, which first rechecks that snapshot's archive and
identity because maintenance may have changed archives in between. When
another job holds the lock at startup, the drain waits within its systemd
deadline. After verifying the newest queued cut, the drain can release older
acknowledged cuts before archiving the rest of the backlog. The newest verified cut stays for
the independent audit. Other Borg
jobs waiting for the lock run between those steps, including while the drain
waits for the Btrfs cleaner after a deletion. If host I/O pressure is then
high, the drain leaves the remaining verified cuts for its next run.
Markers are written to a temporary file, fsynced, renamed into place, and the
parent directory is fsynced; nothing else on the filesystem is flushed.

The drain keeps the newest archived snapshot for the independent audit,
within the local count. When no cuts are queued it validates existing acknowledgements and leaves a
running repository integrity check alone. A pending snapshot, or a receipt it
cannot read, can preempt the resumable weekly check; the independent coverage
audit is never preempted. The coordinator decides this from local receipts
only; the drains check archives themselves under the Borg lock.

### Snapshot units, one per filesystem

The AgentCTL operation `backup_snapshot` starts the same units as the
nightly job, from `nightly.snapshot_units` in the installed backup
configuration. The groups are `btrbk-realm` (root and recovery collection),
`btrbk-persist`, `btrbk-development` (including the Polylogue archive,
Sinex state, Codex, Beads and the project homes) and, when configured,
`btrbk-genome` (the HDD).
Each requires only its own volumes, runs `btrbk run <group>` under its own
lock, keeps only its own sources by count, and has its own persistent timer
at 00, 06, 12 and 18. The genome disk is optional at boot; when it is absent
or failing, `btrbk-genome` fails and notifies while the SSDs keep taking and
expiring snapshots. Only `btrbk-genome` publishes the genome acquisition
inventory.

A nested subvolume appears in its parent's cut only as an empty stub, so the
Realm cut, its archive and a successful coverage audit all omit its contents.
After each Realm cut and retention, `btrbk-realm` lists the live nested
subvolumes and fails, naming them, when one is neither a regenerable root
(the Realm coverage's noncanonical paths) nor declared in
`jobs.nested_boundaries.realm.covered` with the source that covers it. Give
retained material its own backup source or verified cold archive before
declaring it; a declaration alone is not coverage.

### Local snapshots are kept by count

`sinnix-backup take-snapshots <group>`, which runs btrbk, keeps the newest eight
`/realm` and `/persist` snapshots (`localSnapshots` in `modules/backup.nix`)
and deletes older ones whether or not Borg has archived them, so a paused or
failing backup never pins deleted data on those filesystems. It deletes under
the Borg lock, taken without waiting: while a backup job holds it, the
deletion waits for the next snapshot run. A snapshot the drain is archiving or
the independent audit is reading also holds a shared lock on its directory and
stays until a later run. The drain archives the newest
snapshot first and skips a queued one that has meanwhile been deleted.

The drain also releases a cut as soon as its own archive exists and a coverage
check confirms every path that should be in it is there. Paths deliberately
excluded from the archive are listed for the check too, so an exclusion is
never read as missing data. If the check fails, the snapshot stays until the
count removes it. The newest archived cut stays until a newer one is archived
or the count removes it, so the independent audit has an unchanging source
while backups keep up; when they fall two days behind, the audit and the local
dump expiry wait for a new archive.

Genome cuts are not counted: the genome drain deletes each only after its own
checked archive.

On sinnix-prime the archive, index and staging scratch live under
`/realm/state/polylogue/data/polylogue`. Btrbk
snapshots the authoritative `archive/` subvolume, which holds the original
records and purchased vectors. The index and scratch stay outside its
snapshot stream. The daemon verifies that they lie on Realm's drive before
opening the archive. After restoring the disk, start the unit again.

Snapshot inputs are bind-mounted at stable paths under
`/run/borgbackup-snapshot-inputs`. Borg keeps `ctime,size,inode` validation;
Btrfs snapshots preserve inode numbers. Hourly jobs use a separate cache
directory and do not age the nightly Realm files cache.

On sinnix-prime the genome workspace is an ordinary directory,
`/realm/health/genome`, and the Realm series archives it. The older
`genome-genome.*` archives are a retired series and expire by age.

A host can instead keep the workspace on the HDD: `sinnix.backup.genomeRoot`
names a subvolume there and a declared mount preserves `/realm/health/genome`
for its callers. A Realm snapshot does not cross that mount. The genome
subvolume then has its own immutable cuts, archive receipts and freshness check. Its `genome-*`
archives (`genome-genome.*`) share the Realm repository for deduplication and have independent
retention, so a Realm recovery point cannot displace a genome recovery point
from the same day. Genome uses Borg's `BORG_FILES_CACHE_SUFFIX=genome`
(`sources.genome.files_cache_suffix` in the policy file) to keep its files
metadata cache independent of Realm create-count aging. The
repository and chunk index stay shared, and `ctime,size,inode` validation
remains unchanged. This namespace starts cold; its first create can reread
the source before later unchanged cuts can benefit. No live cache is migrated.
Raw reads, supplied alignments, vendor files, manifests,
source/WIP and analysis results stay covered. Exclusions name the public
reference/catalogue caches, downloaded tools and dependency environments;
unclassified cache children remain covered.

`/neo-outer-realm/inbox/clips` (formerly `inbox/p2`, the media intake moved
off `/realm/inbox/download/p`) is unbacked bulk intake by operator choice.

Polylogue hooks are read directly from a verified read-only Btrfs cut through
a private temporary path view that preserves `realm/state/polylogue/hooks` in
the archive. No hook cache is copied or synced. The cut is deleted only after
Borg exits successfully and its UUID, parent UUID and read-only flag still
match. Failures retain the cut under `state/cache/polylogue-backup-hooks/cuts`
for recovery; the temporary view is removed on exit. An absent hooks directory
is archived as empty, while unavailable roots and nested subvolumes fail.

The Python-era Polylogue state that this Borg job and its hook cut were built
for was retired on 15 December 2026 to `/realm/archive/app-state/polylogue/`.
On sinnix-prime `polylogueStateRoot` names that retired tree, still a Btrfs
subvolume, and the nightly sequence archives it with the `polylogue-state` job.
The option's default, `~/.local/share/polylogue`, is an ordinary directory, and
the job would fail there at the cut. The live archive is covered by its btrbk
cuts and restic.

### Telemetry

The coordinator's final `borgbackup-local-dumps` job keeps at least the seven newest daily
dumps in each telemetry or PostgreSQL environment stream. Additional dumps
must be older than seven days by both filename timestamp and modification time.
Before deleting each local file, the job restores its entire archived copy and
compares SHA-256 and length, checking the accepted archive ID and source UUID
before and after. A missing, changed or unreadable archive leaves the local file.
Partial files, unknown names and sealed legacy artifacts are retained. The job
shares Borg's global lock and skips a night when it is held; it never delays
or makes a new dump depend on the backup disk. Run it through the declared
`backup_local_dumps` operation. Released bytes stay pinned by the local
snapshots until they are deleted (see the local count above).

The collector writes `/realm/state/machine-telemetry/telemetry.sqlite`. Every
Sunday `machine-telemetry-seal` closes that file, makes it immutable under a
dated name, and starts a new one; `telemetry.sqlite.segments.json` lists the
sealed files and the active one, and Lynchpin reads that list. Each sealed file
is then compressed into `/realm/state/db-dumps/machine-telemetry/` and checked
with SQLite's structural check, both exactly once, with results kept under
`verified/`. The daily backup compresses only the small active file. Dumps are written
with `zstd --rsyncable`, so unchanged pages compress to identical bytes and
Borg stores mostly new data; the `/realm` snapshots archive them.

Receipt metadata under `/persist/root/.cache/borg-drain` is root-owned and
traversable by the operator's `users` group (0750). Published receipts remain
read-only to that group. Creating jobs and tmpfiles use the same directory
policy, including the exact Realm, Persist and Genome `.by-snapshot` receipt
namespaces. Tmpfiles also migrates existing namespace directories before probes
run; it does not recursively change receipt files. Borg repositories, key
material and chunk caches remain root-private.

Realm and Persist freshness alerts allow 30 hours from the accepted source
cut: the approved 24-hour archival cadence plus 6 hours of grace. The broader coordinator timeout does not extend this alert budget or establish
an eight-hour recovery-point objective.

Genome acquisition is `onchange`, so an old accepted cut can remain current.
On every successful btrbk acquisition, including an unchanged source,
the root producer atomically publishes a metadata-only inventory under the
receipt directory. It records the observed UTC time, current policy and source
identity, plus immutable snapshot UUIDs, generations, IDs and cut times. This
runs on the existing six-hour schedule and the coordinator's acquisition;
there is no extra observer timer. Private snapshot access stays with root.

The operator's probe reads that projection and the matching current-policy
accepted receipt. It opens neither private snapshots nor Borg credentials.
A failed btrbk producer, missing/corrupt/future observation or observation
older than 18 hours (three acquisition periods) fails the probe. With no newer
observed acquired generation it is healthy regardless of the old accepted
cut's age; otherwise the oldest pending newer cut has the 36-hour archival
budget. Future cut times fail, and new arrivals cannot reset old debt. An
archive accepted after inventory publication can be recognized immediately
without waiting for another acquisition. This describes the latest observed
acquired generation, not instantaneous live contents, a repository integrity
check or a claim that every write between acquisitions is already archived.

## Exclusions and why

`modules/backup.nix` declares each snapshot source's exclusions once
(`persistExclusions`, `realmExclusions`, `genomeExclusions`): exact paths
relative to the snapshot root, each marked `mayBeMissing` or not. From them
Nix derives Borg's `--exclude` patterns and the coverage policy's
`noncanonical` roots, the paths whose absence from an archive the coverage
check accepts. The policy goes into `/etc/sinnix/backup.json`, and its JSON,
entries and order included, is hashed into every archive record. Changing an
entry therefore makes the next archive of that source a new policy: Persist
runs a full content comparison, the Realm audit reports stale until it runs
again, and local dump expiry and genome freshness wait for an archive under
the new policy.

For a Realm snapshot, a closed capture under the activity root can be left
out only when the current Sinex backup and restore check identify the same
hold and both archive snapshots. All required producers must be present.
The restore check must be within its weekly budget and bind the SHA-256 of
`capture-files.jsonl`. Each row names a Realm-relative path, byte length,
BLAKE3 digest and explicit closure state. The backup reads the immutable
snapshot without following links and compares the complete file before
excluding that exact path. Changed files and open captures stay covered.
A missing, empty, malformed or stale inventory excludes nothing.

Borg matches an exclusion against the full path it walks, which begins with
the snapshot's bind mount, so plain entries are qualified with that path and
`**` patterns stay match-anywhere. Patterns keep Borg's default fnmatch style,
because `pp:` prefixes cannot express the Chrome extension wildcards.
`--exclude-caches`, `--exclude-if-present` and broad globs are not used: a tag
file or a directory name does not show that the contents beside it can be
recreated, and the coverage check waives only roots listed here. Borg stops
at an excluded directory, so a child cannot be included again under it; an
exclusion names the regenerable child itself, such as Steam's `steamapps`
rather than the whole Steam tree.

`/realm` leaves out, all marked `mayBeMissing`:

- Re-acquirable downloads. Model weight stores under `library/model`
  (`ollama`, `gguf`, `sherpa`, `photoprism`, `sd-checkpoints`, `tts`,
  `embedding`); the model directory itself stays covered, so authored control
  vectors and new, unclassified children are archived. Steam's games,
  runtimes and client package, which the client downloads again; `userdata`
  beside them (cloud saves and recordings) stays covered. The public reference
  data, downloaded tools and Python libraries under `health/genome` (its
  `cache/README.md` says how to fetch them); the raw reads in `genotype/` and
  everything computed from them stay covered. Container image layers in
  `state/containers`, pulled again by the digests the modules pin; the
  containers keep their data on bind mounts under `library/` and `state/`,
  so a named volume created in `state/containers` would not be archived.
- `library/games/steam/steamapps` and `library/models`, earlier locations
  that older snapshots still hold.
- Caches and scratch: `state/cache`, and the top-level `tmp`, `worktree` and
  `worktrees`, which `/realm/INVENTORY.md` declares unbacked (agent checkouts'
  commits live in their origin repositories). A `tmp/` inside a dataset stays
  covered, and so does `inbox/`, where downloads land and exist nowhere else.
  The pytest caches at `/realm` and `/realm/project`, and the trash
  `.Trash-1000`.
- Build and environment trees that hold only rebuildable content: the named
  Cargo `target/` and project `.venv` directories, Stash's analysis cache,
  generated media and GPU virtualenv, and the ComfyUI virtualenv.
- The generated filesystem index under `state/fs-index/generations`. The
  authored judgments and references beside it stay covered. Run a fresh scan
  after restoring the authored inputs to regenerate the index.
- Polylogue's `index/` and `scratch/` directories, plus `index.db`, its WAL
  and SHM files, and `index-rebuild/` in the earlier layout. The atomic
  snapshot holds the archive databases and segments used to rebuild the index.

Evaluation asserts that the scratch roots in
`modules/lib/storage/scratch-roots.nix` stay within these exclusions, and that no
exclusion covers a Beads task store, the ranking domains or
`library/model/control-vector`, or any of their parents.
The boot migration also moves generated filesystem indexes, downloaded GGUF
weights and Steam's installed games into nested subvolumes, and on the
development volume Codex's downloaded app-server releases, which the
`codex-state` archive excludes. New snapshots then stop holding their blocks
after removal.
Steam's Proton data stays in the Realm snapshot.
Existing snapshots retain their original contents until they are deleted.

`/persist` leaves out, marked `mayBeMissing`: user caches (`~/.cache`, Hugging
Face, Spotify) and Borg's cache in `/root/.cache`; package registries and
environments fetched again on demand (Cargo's registry and git checkouts,
npm's cache and `npx`, `uv`, the Hermes agent's virtualenvs, Mason); agent CLI
installs the bootstrap reinstalls, while their ledgers stay covered; Hyprland
logs and systemd core dumps; AgentCTL launch inputs, transient launch
documents that do not belong in an archive, while job results and logs stay
covered; and Chrome's GPU, shader, dictionary and component caches. Two
exclusions are not marked: the Steam directory and `/var/lib/sinex` (Sinex
state, which Sinex's own tooling backs up) are left out of the archive, but
the check does not excuse them, so content there that an archive lacks keeps
the snapshot. The Chrome extension cache wildcards are excused only through
`chrome_extension_caches`, which accepts a wildcard that is a Chrome
extension ID (32 lowercase letters a to p) ending in one of the listed caches.

`/persist/staging` is the place for large data that only passes through the
SSD, such as files copied off a failing disk before they go to `/realm`. It is
its own Btrfs subvolume, so the `/persist` snapshots and archives never hold
it, and deleting from it frees the space at once. Nothing there has a backup
and nothing removes it by age. Data put anywhere else on `/persist` for one
snapshot stays in Borg for as long as retention keeps that archive.

The genome source leaves out its public reference and catalogue caches,
downloaded tools, Python libraries, snpEff data, GWAS summary statistics and
`.direnv`; raw reads, alignments, vendor files, manifests, work in progress
and results stay covered.

The Polylogue state archive leaves out the live databases the dump job copies
and their WAL and SHM files, so it never copies a database mid-write, plus the
live hook tree, which it reads from a read-only cut; retired database files
beside them stay covered. The hourly live-small archive leaves out
Dolt server logs under `state/tasks`.

The initrd keeps three local pre-wipe root snapshots on the root filesystem.

## Custody

`modules/backup.nix` declares one custody inventory: each dataset whose bytes
nothing else can recreate (Realm, Persist, the development, Codex and Beads
subvolumes, Polylogue's archive and predecessor state, running and retained
Sinex, the genome workspace), its root, the copies that hold it elsewhere and
the checks that restored from those copies. Each copy and check has a receipt
and an age budget. A copy counts while its receipt is younger than the budget,
a check only while its record says that a restore succeeded within it.
The snapshot sources' Borg exclusions are the datasets' `exclusions`, so what
a dataset leaves out is declared beside what holds it.

`sinnix backup custody` gives each dataset one verdict, printed in words and
kept as a token in `--json`:

- "copied and restore-checked" (`held`): a current copy and a current restore check;
- "copied, no recent restore check" (`unchecked`): a current copy that nothing
  has restored from within budget;
- "NO CURRENT COPY" (`no-current-copy`): no copy within budget.

It ends with how many datasets are copied and restore-checked, and exits
non-zero unless all are. It only reads these files and names a record its user
may not read. The health sweep watches
the same receipts, whether or not archives are scheduled.

`sinnix backup custody-sample [dataset ...]` (unit
`sinnix-backup-custody-sample`) restores one file from each dataset's newest
Borg copy. It lists the first 4,096 members under the dataset's root, chooses a
regular file of at most 64 MiB, and extracts it. The restored length must equal
the listed one. The record keeps the member, its SHA-256 and whether it matches
the live file (`false` when the file changed since, `null` when it is gone), as
well as the archive's original size. A sample counts only when its extraction
time is within budget and its record
names the dataset, a configured Borg copy and a member under the dataset root.
A missing or malformed record leaves independent restore checks in effect; those
count by their own record's result and time, not by the file's age.
A failed sample keeps the previous record, so its check goes stale.
Read-only repositories are read with `--bypass-lock`.
Restic copies have their own full restore checks.

## Is it healthy?

For a preserved filesystem tree, run
`agentctl job start sinnix compare_preserved_tree -- -- /absolute/source/ /absolute/copy/`.
This runs rsync with checksums, metadata comparison and dry-run deletion
reporting. It writes neither tree. Keep the trailing slashes and capture the
job's complete output and exit status. Exit zero means the comparison ran;
equality also requires no itemized changes or deletion entries. Record source
and destination identities before and after, and keep the source stable during
the comparison. This checks a tree copy, not a Borg archive.

- **Notifications.** A failed backup unit, each `btrbk-*` unit included, raises
  a critical desktop notification, repeated daily while it stays failed. So
  does a stale restic receipt (see "Freshness").
- **Do not trust `systemctl --failed` alone.** Every NixOS switch resets the
  failed state of all units. Use the health sweep's view
  (`sinnix status`) or the journal.
- **Journal.** Drains log `backup_phase=create` and `backup_phase=verify`
  lines: `journalctl -u borgbackup-job-realm -u borgbackup-job-persist`.
- **Markers.** Per-repository state, including the latest archived snapshot
  and coverage results, lives in `/persist/root/.cache/borg-drain/`.
- **Snapshots piling up** in `/realm/.btrfs/snapshot/` or `/persist/.btrfs/snapshot/`
  means archives are not being accepted.

## Checks that run on their own

| Check                    | Unit                              | When                                         | What it shows                                                                                                                                                        |
| ------------------------ | --------------------------------- | -------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Polylogue restic restore | `polylogue-restic-restore-check`  | Wednesday 07:30                              | the newest snapshot restores to the same bytes as its cut; Polylogue verifies the stopped archive                                                                    |
| Sinex restic restore     | `sinex-backup-restore-check`      | Thursday 07:30                               | the newest pair restores and every manifest file matches by length and BLAKE3                                                                                        |
| restic receipt freshness | health sweep                      | every minute                                 | backup receipts younger than 30 hours, restore-check receipts younger than eight days                                                                                |
| Sealed telemetry         | `machine-telemetry-seal`          | Sunday 04:30                                 | each sealed SQLite file passes a structural check once                                                                                                               |
| Repository integrity     | `borgbackup-verify`               | paused with archives; Sunday 13:00 when on   | Borg's segment CRCs, advanced in time-limited partial passes                                                                                                         |
| `/realm` coverage sample | `borgbackup-coverage-audit-realm` | paused with archives                         | all paths and metadata match, plus up to 128 files / 1 GiB of contents compared                                                                                      |
| Beads restore check      | `sinnix-borg-beads-check`         | paused with archives; Thursday 12:00 when on | every task database restored from the latest archive of its owning snapshot source and opened offline; waits up to three hours for the Borg lock and fails past that |
| Sampled restore          | `sinnix-backup-custody-sample`    | paused with archives; Thursday 13:00 when on | one file per dataset restored from its newest Borg copy: length against the listing, SHA-256 against the live file                                                   |

While `sinnix.backup.archive.enable` is false, the
Borg checks have no timer and run only when started by hand.

The coverage sample checks only the newest archive, so files that exist only
in older archives are covered by the repository check, not by a content
comparison.

The weekly repository checker covers every declared repository, each with
its own partial-check budget (`jobs.integrity.repositories` in
`modules/backup.nix`; a repository without a budget fails evaluation): realm
7,200 seconds, persist and Sinex blobs 1,800 each, `polylogue-state`
and `live-small` 600 each and the finished `root-snapshots` 300, all within
the 4h30m service deadline. A failing repository does not stop the others;
the integrity record lists each repository's result and elapsed time, and
any failure fails the run. Each pass is also appended to the check log, where
`sinnix-backup integrity-status` finds every repository's last successful one.
The health sweep asks it every minute and alerts after three weeks without a
success; a skipped or failed run does not count. Checks resume Borg's
saved segment cursor and verify segment CRCs. They do not cryptographically
verify archive contents. The checker sets no I/O priority,
weight or device bandwidth cap.

Keep the weekly window. The 20 December 2026 scheduled run finished at
16:31, ahead of the 18:00 snapshot. Between the saved Realm cursor and
the new one, 2,676 of the 8,706 surviving segments fell in the checked
range, or 1.37 of 4.07 TB. At that rate a pass takes about 3.25 weeks by
segment count and three weeks by bytes. Allow four Sunday runs. Segment
numbers have gaps and compaction changes the population, so this estimates
coverage without promising a deadline for any particular segment.

These CRC checks restore no files. The separate Realm coverage audit
compares the full path and metadata inventory and samples file contents.
Each snapshot still needs its own archive verification and receipt.

Borg archive, maintenance and restore-check commands use a stable
`BORG_HOST_ID` built from the hostname and machine ID. Borg recognizes and
removes abandoned locks from that identity. The weekly check's systemd
`TimeoutStartSec=4h30m` ends overrunning checks and records a unit failure.

The Beads restore check shares the Borg lock with archive jobs, maintenance,
independent coverage checks and manual commands. It keeps its three-hour lock
wait because `After=` orders systemd starts but cannot order manual commands.

Snapshot archives use the source cut time for Borg retention, including delayed
backfills. The drain and acknowledgement marker still order snapshots by Btrfs
generation, so clock skew can make retention time differ from freshness order.
Existing archives keep their recorded timestamps. Retention counts are unchanged.

## Restoring

The repositories use `repokey-blake2`. The passphrase is the agenix secret
`borg-passphrase` (`/run/agenix/borg-passphrase`); `docs/key-recovery.md`
covers recovering it without this machine.

```sh
export BORG_PASSCOMMAND='cat /run/agenix/borg-passphrase'
borg list file:///outer-realm/backup/borg-realm-v2
# Extract into an empty directory; paths are relative to the snapshot root.
mkdir -p /realm/tmp/restore && cd /realm/tmp/restore
borg extract file:///outer-realm/backup/borg-realm-v2::<archive> state/some/path
# Or stream one file without writing a tree:
borg extract --stdout file:///outer-realm/backup/borg-realm-v2::<archive> state/some/file > file
```

Run Borg as root. To test a restore of a small file against its recorded
digest, use:

```sh
agentctl job start sinnix verify_snapshot_restore -- --scope realm --target <private-receipt.json> --version new
```

For a Persist archive, select `--scope persist`. The scope binds the archive name and
installed backup owner together. The private receipt supplies the exact archive ID,
snapshot UUID, relative path, byte count and complete SHA-256 digest. Extraction
stays in memory and shares the Borg lock. For a compressed telemetry dump, `agentctl job start sinnix verify_telemetry_restore
-- <file.sqlite.zst>`.

## Known gaps

- **Resumed archives need verification.** Check current receipts with
  `sinnix backup custody`. A writable destination alone proves no coverage.
- **No off-site copy.** A failed HDD loses every Borg backup. The restic
  repositories share the machine with the live stores, on another drive.
- **Other files share the backup disk.** Its free space includes changes
  outside the repositories. Check the disk inventory before any removal.
