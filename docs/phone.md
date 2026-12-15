# The phone

`dev.sinnix.phone` is the phone-side app: ambient capture, instruments, quick
input, and a remote for prime. The phone is a Redmi Note 11 NFC running
Evolution X (Android 16), bootloader-unlocked and rooted with Magisk. The app
targets API 33.

## What it does

- **Remote:** prime's status, what agents are doing, and answering an agent's
  question.
- **Capture:** ambient audio, light and motion, notifications, location,
  Health Connect, power and thermal events.
- **Instruments:** short measurement sessions (a "Check" of two to four
  instruments, under three minutes) plus decks pushed from prime.
- **Input:** share sheet, Mark (one tap, a timestamped word), hold-to-talk.

## Where it lives

| Piece                    | Path                                                                 |
| ------------------------ | -------------------------------------------------------------------- |
| App source and packaging | github:Sinity/sinnix-phone-app (`pkg.nix`, `deps.json`); flake input |
| Desktop CLI              | `scripts/sinnix-phone` (`sinnix phone ...`)                          |
| Prime's receiving side   | `pkgs/sinnix-phone-dispatcher`, routes in `modules/services/hub.nix` |
| System-log and call pull | `modules/services/phone-logcat.nix`                                  |

## Build and install

A normal Kotlin/Compose/Gradle project; `gradle.fetchDeps` records every
dependency into `deps.json`.

```bash
nix build .#sinnix-phone-app      # unsigned APK
$(nix-build . -A packages.x86_64-linux.sinnix-phone-app.mitmCache.updateScript)
                                  # regenerate deps.json (needs network)
```

Pinned versions: `targetSdk = 33` (API 34 forbids starting a microphone
foreground service at boot, and capture must start before first unlock),
`compileSdk = 36` (required by current AndroidX), `buildToolsVersion =
"36.0.0"` (unset, the sandbox build fails misleadingly). R8 is off.
`sinnix-phone-app-install` signs with a persistent keystore at
`~/.local/share/sinnix-phone-app/keystore.jks`; a new key per build would
force uninstalls, which drop the app's grants.

## Operating it

```text
sinnix phone app-install     # build, sign, install, grant, start
sinnix phone app-status      # is capture alive and producing?
sinnix phone app-start       # restart after the app was stopped
sinnix phone app-grants      # re-apply permissions and appops
sinnix phone app-soak [s]    # watch screen/foreground/mute and measure chunks
sinnix phone logcat          # pull the system log (what the timer runs)
sinnix phone pull-ambient    # rescue chunks the app could not upload
sinnix phone ambient-audit   # decode chunks and record their levels
sinnix phone health-sync     # press Mi Fitness's Sync button (UI automation)
sinnix phone unlock [s]      # temporary maintenance unlock (see below)
sinnix phone adb-restore     # re-enable wireless debugging over USB
sinnix phone adb-connect     # connect to wireless debugging
sinnix phone nix-switch      # activate the Nix-on-Droid profile
sinnix phone chroot [cmd]    # enter the Debian arm64 chroot
```

`app-install` needs ADB over USB or the tailnet, and Android still wants the
phone unlocked for some package operations. When ADB is unavailable,
`app-status` reads the newest uploaded events instead and says which source it
used.

`app-grants` applies `RECORD_AUDIO`, `POST_NOTIFICATIONS`, `CAMERA`, legacy
storage access, `READ_PHONE_STATE`, `BLUETOOTH_CONNECT`, and coarse, fine,
then background location. It also applies `MANAGE_EXTERNAL_STORAGE` as an
appop at both package and uid scope, the Doze whitelist, and the
notification-listener binding. `RECORD_AUDIO` is left at its default
foreground mode, which a running microphone service satisfies.

The capture service records Wi-Fi, Bluetooth, call and network state,
headset and airplane mode, unlocks, ringer/DND and doze transitions, and
package installs/removals through the event log. The notification listener
observes active MediaSessions. Initial state records carry `reason: snapshot`;
permission/API failures emit `signal_unavailable`. SSID access also requires
device location to be enabled. Call-state observations omit phone numbers.

EMA check-ins are retired. App upgrades withdraw notification 4713 and remove
channel `sinnix-ema`; historical EMA events remain readable. Prime no longer
accepts new `ema_answer` intents.

Nix-on-Droid owns the routine CLI profile; the `sinnix_debian_chroot` Magisk
module provides Debian Trixie arm64 for native toolchains (`chroot-build`,
`chroot-install`, `chroot-bootstrap`, `chroot-verify`). Termux owns SSH and
Android integrations.

### Connecting

SSH to the phone uses one pinned host key (the `known_hosts` file in the phone
state directory, or `SINNIX_PHONE_KNOWN_HOSTS`) across the tailnet, mDNS and
LAN addresses; discovery checks the host key and login before remembering an
address. ADB uses the serial enrolled over USB (`adb-serial` in the phone
state directory, or `SINNIX_PHONE_ADB_SERIAL`; `SINNIX_PHONE_ADB_ENDPOINT` for
an explicit address) and finds wireless debugging through Avahi. Legacy port
5555 is never opened. Prime allows incoming mDNS on its wired LAN interface so
the next pull can find the phone when its wireless debugging port changes.

`adb-restore --persistent` installs a Magisk boot hook that re-enables
wireless debugging whenever the phone joins a trusted Wi-Fi network (it checks
every ten seconds). Delete `/data/adb/service.d/sinnix-wireless-adb.sh` to
remove it.

Android can stop Tailscale during an update or memory pressure while still
listing it as the always-on VPN. The same persistent phone hook checks once
per minute, independently of Wi-Fi, ADB connectivity and the workstation.
It requests the Android VPN service only after the primary user has unlocked
the phone, when Tailscale is still selected, its process is absent and the
package is installed without a force-stop. A running client is left alone.
The scheduled logcat pull can also recover the client when ADB works.
Neither path changes the VPN selection or lockdown setting.

Syncthing's receive-only DCIM folder and the phone dispatcher's camera
uploads are separate copies. Both normally depend on the same tailnet.
Compare the newest camera file and its digest at each destination after
recovery. The dispatcher can still be draining queued uploads.

Do not start Termux daemons through `adb shell run-as com.termux`: they land in
an SELinux domain that cannot read `/storage` but reports success. Restart the
Termux app instead (`am force-stop com.termux`, then start
`com.termux/com.termux.app.TermuxActivity`); its profile starts `sshd`.

### Maintenance unlock

`sinnix phone unlock [seconds]` (default 60, maximum 600) temporarily disables
the lock screen through the ROM's profile service, keeping the PIN. A root
watchdog restores the lock policy when the window ends, even if the command or
ADB connection dies, and a Magisk boot hook
(`/data/adb/service.d/sinnix-keyguard-recovery.sh`) restores it after a
reboot. The phone must already have been unlocked once since boot. The command
stays in the foreground until the window ends and the lock is back, so work
that needs the unlocked phone runs beside it: start `unlock` in the
background, wait for its `KEYGUARD_DISMISSED` line, then run the work.

## Transport

Every action in the app is a local write that the app then uploads, so the app
works offline and delivers everything when it next has a network. Files are
deleted on the phone only after prime confirms the exact bytes (size and
SHA-256). Uploads to `/phone/v1/*` go to `sinnix-phone-dispatcher` on port 8940,
tailnet only; requests carrying browser `Origin` or Fetch-Metadata headers are
refused.

| File on the phone                         | Direction | Route and destination                                 |
| ----------------------------------------- | --------- | ----------------------------------------------------- |
| `ambient-*.opus`                          | out       | `POST /chunk?lane=ambient` → capture store            |
| `sensor-*.bin` + `.json`                  | out       | `POST /chunk?lane=outbox`                             |
| `events/events-*.jsonl`                   | out       | `POST /events?day=&offset=` → that day's file         |
| `outbox/intent-*.json`                    | out       | `POST /intent` → executed, receipt sent back          |
| `outbox/{voice,trace,shared}-*` + `.json` | out       | `POST /chunk?lane=outbox`                             |
| `/sdcard/DCIM`                            | out       | `POST /chunk?lane=camera` (`SINNIX_PHONE_CAMERA_DIR`) |
| `/sdcard/Download`                        | out       | `POST /chunk?lane=download`                           |
| `inbox/glance.json`                       | in        | built on request (`GET /inbox/file`)                  |
| `inbox/receipts/*`, `inbox/notify/*`      | in        | fetched, confirmed, shown, then deleted               |
| `inbox/decks/*`                           | in        | fetched and kept; adds instruments                    |
| `status.json`                             | read      | over ADB by `app-status`                              |
| logcat                                    | pulled    | `sinnix phone logcat` over ADB                        |
| BCR call recordings                       | pulled    | scheduled ADB pull → `phone-calls` lane               |

Retries are safe: an event batch is written at the offset it declares, a chunk
prime already has is acknowledged again, and each intent carries a token so a
repeated request returns the earlier receipt instead of acting twice. An
intent whose outcome is unclear is kept for review, never replayed
automatically. Unit actions (`start`/`stop`/`restart`) are never queued: if
prime is unreachable, the app says so instead.

Two things are still pulled by prime over ADB, because the app cannot do them:
the system log (needs `READ_LOGS`) and call recordings, which belong to the
separate BCR app. The pull runs every 30 minutes and works over USB too. Each
new call recording is decoded and its level recorded in
`/realm/device/shared/phone/calls/levels.jsonl`; a silent recording fails the
run. BCR's own staging copy is preferred over its export, which can be
truncated. The same pull warns when finished ambient chunks pile up on the
phone (capture works, upload does not).

`/sdcard/sinnix-ambient` is the upload queue: each chunk is deleted after a
confirmed upload. `/sdcard/sinnix-phone` holds the app's own events, outbox,
inbox and epoch; event files are never deleted, because they are also the
app's history.

## Ambient capture

Mono 48 kHz Ogg Opus, encoder at 16 kbps, in 300 s chunks (about 1 MB).
Speech recognition on prime finds the same speech spans and text as it did
from the earlier 96 kbps AAC. Android's MP4 writer takes no Opus track, and
its WebM writer holds the whole file until the recorder stops, which would
blind the growth check below; Ogg grows live but spends a page per 20 ms
packet (about 11 kbps), so the file runs near 27 kbps. The lake's older
`.m4a` chunks were re-encoded in place to 24 kbps Opus in MP4 under their
original names; a few `.webm` chunks date from the changeover.

A microphone foreground service with a persistent notification is the only way
to record with the screen off, which is why this is an app.

The app reads the microphone itself: one thread wakes once a second, takes
what the audio buffer holds, and pushes it through the platform Opus encoder
and Ogg writer in one burst. `MediaRecorder` ran the same encoder and writer
inside `mediaserver` and moved every 20 ms frame through three processes as it
arrived, which kept most of a core busy around the clock. The microphone stays
open when a chunk ends, so consecutive chunks are contiguous; each file gets
its own encoder instance and is a complete Opus stream.

Files are named `ambient-<UTC basic ISO time>.opus` (the storage layer rejects
colons). A chunk is written as `.opus.part` in private storage and published only
after the muxer closes it and its duration is checked; a `.part` left by a
crashed recorder becomes `.opus.orphan` and is still uploaded.

The app checks amplitude (the largest sample the microphone delivered) and
file growth every 20 s. Four exact-zero samples in a row restart the recorder. No growth for 90 s, or growth under
1 kbps, also restarts it. Each closed chunk's encoded duration is compared
with elapsed time. On prime, `sinnix phone ambient-audit`
decodes every chunk into
`ambient-levels.jsonl` and flags all-zero audio.

Another app using the microphone does not stop capture (they use separate
inputs); phone calls do, by Android policy. Capture restarts on app open, on a
10-minute alarm, through `START_STICKY`, and at boot. Stopping capture in the
app is remembered, so the watchdog does not undo it.

A direct-boot-aware service records into device-protected storage before the
first unlock and moves the data after unlock. That buffer is capped, so a very
long locked period drops its oldest audio.

The capture, grants and transport screens grade each source as **evidenced**,
**unverified** or **broken**; nothing is shown as OK without a measurement
behind it. The grants screen tests storage access by writing a real file.

The sensor lane records raw accelerometer and light readings continuously in
five-minute binary chunks (`sinnix.phone.sensor-binary/1`) with their
timestamps; a minute-level `ambient_context` event summarizes them. The
sensor hub buffers samples and delivers them in batches at most 30 s apart,
each with its own hardware timestamp; the minute summary asks the hub for what
it still holds before it is written. A chunk can therefore begin with samples
up to 30 s older than the start time in its header; the header pair still
maps every sample timestamp to wall time.

## Instruments

A Check is chosen by policy, not from a menu: a PVT if none in the last twelve
hours, then instruments for hours never sampled, then the stated energy level;
auditory instruments only with headphones. Five engines (reaction, forced
choice, staircase, hold-still, counting) run every instrument; a deck from
prime names an engine and its settings, so new instruments need no app
release. A deck for an unknown engine is shown as not runnable.

Reaction timing uses the presented frame's timestamp and the touch event's
hardware time, minus the calibrated touch latency when there is one. An
"epoch" is the build fingerprint plus that calibration; results compare only
within an epoch. Interrupted trials are discarded and repeated. Auditory
staircases play both intervals from one audio buffer, so device latency
cancels out.

The phone timestamps and records raw signals; prime does the scoring
(`scripts/sinnix-score`) and sends receipts back. Raw pulse and accelerometer
samples spill to an unlinked temporary file; timing intervals, history keys,
and sorted discovery inventories use temporary SQLite storage in owner-only
directories removed when their reader closes, including on errors. SQLite uses
a fixed 1 MiB page cache and disk-backed sorting. Signal arithmetic preserves
sample and sorted-interval order. Derived signal grids retain the existing
one-million-sample limit; parsing still allocates one complete input record.

Deliberately not built: screen-based flicker fusion and contrast sensitivity
(the display is not a calibrated light source), pupillometry and saccades
(need a vision model), n-back and digit span (practice effects dominate).
Torch-based flicker fusion first measures whether the torch can switch fast
enough.

## Input

- **Share sheet:** URLs, text, images and PDFs go into the outbox. Shared
  `content://` files are copied immediately, because the read grant expires.
  This is also the way to send phone clipboard text to the desktop.
- **Mark:** one tap from a tile, widget or sheet records a timestamped word.
- **Talk:** hold to record on a second recorder; ambient capture keeps
  running. Transcription happens on prime.
- **Notifications:** a notification listener logs posted and removed
  notifications, and its own binding changes, as events.

## Other phone lanes

- **Location** from the framework fused provider, with geofence transitions.
- **Health Connect**, read directly by the app.
- **Power and thermal** events (`thermal_headroom` is null on this device,
  which does not implement it).
- **Sleep estimate** from motion, light, screen and charging.
- **Xiaomi cloud** band data, independent of Health Connect: `sinnix
capture-xiaomi-cloud` syncs once; `sinnix xiaomi-cloud-login` prints a
  `LOGIN_URL` to confirm in a logged-in browser after the credential expires.
  Runs overlap seven days; `agentctl job start sinnix xiaomi_cloud_backfill`
  covers 35 days after an outage.

## Screenshots

`sinnix phone screenshot [--out PATH]` saves to `Pictures/sinnix-phone/`
by default. Pictures follows the declared `sinnix.paths.photosRoot`, also
used by phone camera uploads; the subdirectory records the CLI producer.
Use `--out /mnt/nvme-1tb/development/scratch/shot.png` for an explicitly disposable capture.
The command pulls into a temporary file beside the destination, validates
PNG framing and checksums, then renames atomically. Failed pulls or validation
leave the device staging copy intact and preserve any existing destination.
Only a published screenshot permits deletion of device staging.

## Continuity

- **Desktop → phone clipboard:** `sinnix phone clip-push` sends the desktop
  CLIPBOARD (text only) to the phone; `sinnix-phone-clip-watch.service` does it
  on every change.
- **Phone → desktop clipboard:** Android blocks background clipboard reads;
  use the share sheet. Android has no PRIMARY selection.
- **Phone → desktop notifications:** the dispatcher mirrors newly uploaded
  non-ongoing notifications. Reposts of one Android notification key less than
  60 seconds apart form one interruption; dismissal ends that lifetime. Only
  the presentation is coalesced: every original post and removal is captured.
- **Desktop → phone notifications:** `sinnix-phone-dispatcher notify TITLE
BODY [--route R]` queues one in the existing durable inbox. AgentCTL job
  outcomes and health alarm transitions (including scheduled-unit failures)
  also queue notifications there. The phone drains them when reachable.
  The sink suppresses the same key for five minutes, bounds local enqueueing
  to two seconds, and silently skips failures without caller retries.

Whether KDE Connect should take over commodity continuity is open in
`sinnix-z8iq.5`; remaining continuity work is `sinnix-uyvt.5`.

## Local models over the tailnet

With Tailscale up, open `http://sinnix-prime:8881/`; Open WebUI starts on the
first request. Inference runs on the workstation; the phone is only a browser. See
[local AI activation](local-ai-activation.md#open-webui).

## Known limits

- Media mirroring resumes from the newest acknowledged file; files that appear
  later with older timestamps need an explicit rescan.

### System log chunks

The timer writes raw UTC, year-bearing threadtime pulls under
`/realm/device/shared/phone/logcat/logcat-YYYYMMDD-HHMMSS-<unique>.txt`.
Readers must include both these chunks and historical `logcat-YYYYMMDD.txt`
files. Each pull is staged on that filesystem and published by rename; old
`.logcat-pull.*` files remain recovery evidence and are excluded from readers.
Counts and the resume cursor come only from the new pull.

A pull stops after 120 seconds or 256 MiB. A same-basename `.json` sidecar
records the bound, byte count, complete record count, cursor and estimated
most frequent tag; the journal also warns with that tag. The raw bytes remain
unchanged, including any final partial line. Only complete timestamped lines
advance the cursor. Logcat's inclusive `-T` resume can repeat boundary records;
ring-buffer overwrite can still lose records if the phone produces faster than
scheduled drains. Transport failures retain staging bytes and keep the old
cursor. `SINNIX_LOGCAT_MAX_BYTES` and `SINNIX_LOGCAT_TIMEOUT_SECONDS` override
the limits for controlled tests.

After activation, check `nixos-version --configuration-revision`, then run
`systemctl --user start sinnix-phone-logcat.service` and
`journalctl --user -u sinnix-phone-logcat.service -n 50 --no-pager`.
Confirm a new chunk under the path above, its last complete UTC timestamp
against `/realm/state/sinnix-phone/logcat.cursor`, and any bound sidecar.

## Phone inbox share

On the enrolled phone, connect Tailscale and open **Inbox** in Material Files
for browsing and copies or in VLC for playback. Both favorites use
`smb://<sinnix-prime Tailscale IPv4>/Inbox` with the `inbox-phone` login.
The share reads the existing media files directly from the inbox.

To enroll a replacement, find its exact IPv4 address in `tailscale status`.
As root, replace `/var/lib/samba/private/inbox-phone.conf` with one line,
`hosts allow = <phone Tailscale IPv4>`, owned by root with mode 0600.
Run `smbpasswd -a inbox-phone` as root to set a fresh dedicated password,
then `systemctl restart samba-smbd`. Save the new login in both apps.
The address and Samba account database persist with `/var/lib/samba`.

To revoke access immediately, stop `samba-smbd` and move the enrollment
file aside. To remove the share from the running configuration, disable
`sinnix.services.phone-inbox` on `sinnix-prime` and switch.
