# Real-state labs

Run from a development checkout or AgentCTL job:

    labd run polylogue -- /absolute/program args...
    labd run sinex -- /absolute/program args...

The unit inherits stdout, stderr and the command exit status. Its network
has only loopback. The checkout is read-only at the same absolute path.
The Nix store, /run/current-system/sw, scratch HOME and /tmp are available.
Use absolute paths for binaries outside the system PATH.

LAB_STATE=/lab is writable. Polylogue gets /lab/data/polylogue with archive,
index and empty writable scratch. Sinex gets /lab/postgresql (stale postmaster.pid removed)
and /lab/daemon/store mapped to the caller. Start a private postmaster
with a private socket directory, configuration and port. The lab provides
`nats-server` for a private JetStream instance on loopback. No live sockets,
home directory or daemon tokens are mounted.

Products export share/PRODUCT/formats.json in the binary package, containing
two maps of component names to format versions, e.g.
`{"durable":{"inputs":6},"rebuild":{"index":35}}`.

## Release checks

Use the exact Nix output fetched by update. Queue correctness checks as
ordinary work. For a prebuilt command use the product's `lab` operation.
For a release driver use the product's `exec` operation where available,
for example

    agentctl job start polylogue exec -- -u VOYAGE_API_KEY /run/current-system/sw/bin/labd rehearse polylogue PACKAGE SECONDS

A sampling deadline alone does not require exclusive access. Use `job start --controlled`
only for a timing comparison that requires a quiet host. Keep durable-data
verification outside the timed interval. Set a measured job memory limit
when needed. The lab unit inherits the effective ceiling, but its memory
use is accounted separately from the launcher.

Direct commands inside the job are

    labd rehearse sinex PACKAGE /absolute/path/to/xtask
    labd rehearse polylogue PACKAGE SECONDS
    labd rehearse-store PACKAGE NEW_HOME COMPARISON SECONDS --full-audit

Sinex: run it from the product checkout. The helper passes the candidate
executable to the product's xtask, which must report a successful upgrade
check.

For Polylogue the helper opens a writable snapshot with sources disabled.
The running and rollback packages must both agree with the candidate on the
durable store and format versions. A disposable index rebuild is allowed.
For the optional long extent lookup, deploy a package that accepts the
index before a package that installs it. Both running and rollback readers
must ship the same SQL as the installing package. The first installation
requires the bounded rebuild rehearsal. Roll back to that reader if needed.
A binary older than the reader cannot open a copy carrying the index.
Returning to the reader leaves the index in place. A further downgrade
that loses reader support needs a bounded rehearsal on a snapshot, even
when neither current profile names the writer anymore.

The candidate answers status and searches, stops cleanly, then does so again.
SECONDS bounds startup and sets the first work interval. The index need
not finish filling.

Before starting and after each stop the helper reads committed SQLite state
including the WAL. It checks archive identity, commit floors, the original
input and authored commit identities, and records at both ends of the
revision, blob, annotation, query and vector tables. It also checks the
committed lengths and up to three 4 KiB ranges of the first and last
segments. A failed check stops the rehearsal. The receipt records the
comparison mode. The service and stopped check report elapsed time and
physical reads separately where Linux provides process I/O accounting.
These samples can catch a broken restore or restart. They cannot establish
equality of every record or certify a durable migration.

**Stop for recovery review** if a durable format changes, a format is
unknown, or the sampled checks cannot establish compatibility. Explain the
need and expected I/O before choosing a full audit. No failed check or
timeout escalates to one. Only for a deliberately selected recovery audit,
append `--full-audit VERIFY_SECONDS` to the Polylogue rehearsal command.
That runs the product's exhaustive comparison against the original cut
after each stop. VERIFY_SECONDS bounds each comparison independently.
Allow for a full read of the archive on each pass.

Polylogue with a new store: such a release refuses the old archive, so it is
tried with `rehearse-store` instead. NEW_HOME is the finished new archive,
STATE/data/polylogue, where STATE and its `archive` are subvolumes on the
development volume or on /realm. The lab gets copies of both and requires, in
this order, that the candidate

1. refuses the old archive with exit status 78 and its fixed message, and
   leaves every entry of the archive and the index as it was,
2. opens the new archive, answers, checks every stored byte and stops,
3. leaves nothing missing according to COMPARISON, a program that gets the two
   homes as arguments and exits 0 when the new one holds what it must,

and that the running release still serves from the old archive. SECONDS bounds
each step. The live service may go on during the rehearsal. What it records
after the new archive was filled is for COMPARISON to judge and for the
cutover to carry over.

Only a successful rehearsal qualifies a release.
The host trusts the operator's build of xtask. The result expires after 24
hours and identifies the running package, system profile and candidate.
After test-system activates the candidate, the original result still covers
promotion from the same system profile.

Update compares the candidate against the running generation and the system
profile that a switch will displace. MIGRATION means the durable format
versions differ. UNKNOWN means format information is missing. REBUILD
means only derived formats changed. All three require a successful
rehearsal for activation. These labels describe compatibility and do
not require separate operator approval. An older binary may be unable
to read converted data. Verify recovery before switching and preserve
writes made after the cut if restoring. See the rollback lifetime below.
NEW STORE means the numbers count from another store: `formats.json` names it
in its optional `store` key, and a file without the key is the first store.
Polylogue began its numbers again on 28 December 2026 without that key. The
guard knows those releases by their `index` object. It lets them follow only
the last formats before the change, and refuses an ordinary switch back to a
release from before it, which could not open the new archive. To go back,
activate the previous system itself; that does not pass this guard.
Activation then requires the receipt of `rehearse-store`, which an upgrade
rehearsal cannot replace, and requires that the new system's archive path is
the rehearsed new archive. The receipt expires after 24 hours like the other.
As long as the system profile still holds the old store, a later activation
needs a fresh one.
Inside one store a durable number may not fall below the running release's,
except when the candidate is the system profile's own package.
An emergency rollback does not depend on these checks: start an older
generation from the boot menu, or run its `bin/switch-to-configuration`.
An unchanged package is SAFE even during bootstrap. A changed package must
export its formats. Switch, test-system and boot check these results before
changing the profile. Boot checks and snapshots when staging the boot default.
A Sinex candidate with an unchanged schema number is also asked, before the
switch and over a read-only connection to the live database, whether it would
start on it (`sinexd admin schema`): its declarations can differ under the
same number.

On a normal switch, changed Sinex units restart after the new definitions
are loaded. This keeps capture and the writer running during activation.
The order between database setup, NATS and the writer still comes from
systemd. The producers can spool while disconnected. If you add an
`ExecStop` command, check that the new command can stop the old process.

For Sinex maintenance, create `/var/lib/sinex-current/maintenance-hold` on
the mounted state volume, then stop and verify any already running jobs.
The file survives reboot. It blocks starts of PostgreSQL, NATS, Sinex setup,
upgrade, daemon, backups and restore checks, the development snapshot and
the nightly Borg coordinator, including their timers. Producers keep spooling.
Switch, test-system and boot refuse before the live schema probe. A direct
Sinex lab or rollback snapshot also refuses before reading PostgreSQL.
Removing the file starts nothing. Then start `postgresql`, `sinex-nats` and
`sinexd`, and the timers `sinex-backup`, `sinex-backup-restore-check`,
`btrbk-development` and `borgbackup-drain-coordinator`. Start the
coordinator's service once by hand if a night was skipped. If the state volume
is absent, the nightly backup of the other drives still runs.

Run `labd root` to locate the read-only cuts. A btrfs snapshot stays on the
filesystem of its source, so a part taken from another volume lies there, in
`state/.labd` under the same cut name (`/realm/state/.labd/cut-…`). When
Polylogue's `index` is a link to another volume, the cut has a part `index`,
taken before `archive`; a lab shows that copy in place of the link.
`labd-expire-index` drops the index from cuts older than a day: the part
`index`, or the part `polylogue` when the index lies in the home. Polylogue
builds the index again from the archive. The rollback link points to
the cut from before the last successful activation. Every switch replaces it
and deletes the cut before it, also when no product changes; if someone still
needs that cut, copy it first and announce the switch. When sinexd exits 78,
pre-upgrade keeps the original cut through retries of the manual schema
step. The next successful activation promotes that cut to rollback.
See [restore a state cut](backups.md#restore-a-state-cut) before restoring.

Run the Sinnix `verify_labs` operation to exercise startup under ordinary
load, network isolation, forced cleanup, PostgreSQL recovery and format
refusal.
