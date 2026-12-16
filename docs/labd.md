# Real-state labs

Run from a development checkout or AgentCTL job:

    labd run polylogue -- /absolute/program args...
    labd run sinex -- /absolute/program args...

The unit inherits stdout, stderr and the command exit status. Its network
has only loopback. The checkout is read-only at the same absolute path.
The Nix store, /run/current-system/sw, scratch HOME and /tmp are available.
Use absolute paths for binaries outside the system PATH.

LAB_STATE=/lab is writable. Polylogue gets /lab/data/polylogue with archive,
index and scratch. Sinex gets /lab/postgresql (stale postmaster.pid removed)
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

The helper supplies the deployed and candidate executables. Only a successful
rehearsal with the product's final PASS verdict produces a receipt. A normal
run cannot qualify a release. The host trusts the operator's build of xtask.
Receipts expire after 24 hours and identify both resolved Nix packages.

Update compares the candidate against the running generation and the system
profile that a switch will displace. A durable difference or unknown prior
format is IRREVERSIBLE. For the first upgrade, the guard knows the exact
prior Polylogue store output from revision c6c8fbcfd1 and its schema snapshot
35. This baseline applies only to a previous reader. A change confined to derived data is REBUILD.
An unchanged package is SAFE even during bootstrap. A changed package must
export its formats. Switch, test-system and boot check receipts before
changing the profile. Boot checks and snapshots when staging the boot default.

The rollback link under the volume's state/.labd points to the last successful
activation's read-only cut. Restore on a stopped system with all writers
quiescent. Make writable snapshots of sinex and polylogue, then place the
archive and scratch snapshots over the empty data/polylogue stubs. Preserve
post-cut writes separately before any rollback. A failed switch leaves its
cut and the previous rollback intact until the next successful switch.

At 03:00 the user timer submits Polylogue's bench full through AgentCTL.
The exclusive measurement role drains and pauses disposable work.
At 05:00 the timer cancels only the job it submitted. Missed nights do
not start during the day. Run the Sinnix verify_labs operation in its exclusive
measurement pool to exercise
network isolation, forced cleanup, PostgreSQL recovery and format refusal.
