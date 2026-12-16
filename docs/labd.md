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

From the product checkout, run the prebuilt measurement driver on the
candidate release. Use the exact Nix output fetched by update.

    labd rehearse sinex PACKAGE /absolute/path/to/xtask
    labd rehearse polylogue PACKAGE /absolute/path/to/xtask EXPECTED_MESSAGES

The helper passes the candidate executable to the product's xtask.
Polylogue must complete a profiled reindex of stored originals within an
hour and verify the independently supplied message count. Sinex must report
a successful upgrade check. Only a successful rehearsal qualifies a release.
The host trusts the operator's build of xtask. The result expires after 24
hours and identifies the running package, system profile and candidate.
After test-system activates the candidate, the original result still covers
promotion from the same system profile.

Update compares the candidate against the running generation and the system
profile that a switch will displace. A durable difference or unknown prior
format is IRREVERSIBLE. A change confined to derived data is REBUILD.
An unchanged package is SAFE even during bootstrap. A changed package must
export its formats. Switch, test-system and boot check these results before
changing the profile. Boot checks and snapshots when staging the boot default.

Run `labd root` to locate the read-only cuts. The rollback link points to
the cut from before the last successful activation. When sinexd exits 78,
pre-upgrade keeps the original cut through retries of the manual schema
step. The next successful activation promotes that cut to rollback.
See [restore a state cut](backups.md#restore-a-state-cut) before restoring.

Run the Sinnix `verify_labs` operation to exercise startup under ordinary
load, network isolation, forced cleanup, PostgreSQL recovery and format
refusal. A complete Polylogue rebuild needs an independent message count
for the same archive cut. It cannot be scheduled unattended without that
check.
