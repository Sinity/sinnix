# Desktop file navigation

Skwir opens folders and handles Show in Folder. Its file chooser is the
preferred portal, with GTK as fallback. Yazi is the terminal route.

**Development projects** and **Realm projects** open the two project homes
when they are on separate volumes. The Projects home shortcut still points
to Realm. **Sinnix source** opens the checkout. **Sinnix analyses** opens
its sibling reports folder. For other projects use the analysis links in
**File catalog → NAVIGATION.md** or `agentctl project path ID analysis`.

A project home groups its checkout (`repo`), dated findings (`analysis`)
and other project material. `/realm/project` contains the Realm subset.
Use `agentctl project list` for current checkouts on either disk and
`agentctl project path ID home` for the owning directory. Review a project
home in Skwir to include its prepared reports. Review just `analysis` to
limit the scope. **Folder** in Decisions opens any parent of the focused
file in Skwir, including its project home, without guessing a checkout.

**Torrent inbox** opens Transmission’s download directory. Keep seeding
layouts intact.

## Reviewing files in Skwir

Open **Saved** in the sidebar. A saved search reruns its expression, so a
replacement under the same name can enter a review and a rename can take
an item out. Removing the search leaves the files and their tags in place.

- For a reading list, group by **Tags**. Narrow it with a subject tag or
  search comments for a title or author, for example `comment:"Jane Doe"`.
  Select a result and press Space to preview it.
- For matching files, group by **Folder** to compare their locations.
  Check the bytes again before removing a copy. Even identical files can
  have different comments, tags and application references. Different
  editions of the same work may have different content.
- For a suspicious download, compare its size and preview with the other
  versions. A numbered suffix can belong to the only successful download.

On Linux, Skwir reads comma-separated tags from `user.xdg.tags` and text
from `user.xdg.comment`. Other tools that preserve extended attributes can
carry these annotations with a file. A plain upload may lose them or share
them with the recipient. Keep private reasoning out of portable metadata.

## Skwir video previews

In Grid view, Skwir reads video thumbnails from the shared desktop cache.
For a larger preview select a video, then press Space to peek or F11 for
the preview panel. Playback starts paused by default.

The desktop video thumbnailer asks FFmpeg for one frame a second into the
first video stream, skipping embedded cover images. If the clip is shorter
or seeking fails, it decodes the opening frame. Each attempt has four
seconds within Skwir's ten-second deadline. When the thumbnailer changes,
reopen Skwir to rediscover the providers and retry previously failed files.

- `modules/features/desktop/common-apps.nix` declares Skwir, desktop
  thumbnailers and sidebar places.
- `modules/features/desktop/ui.nix` selects portal backends.
- `modules/features/desktop/mime.nix` declares MIME handlers.

## Projected video previews

Yazi uses `media-preview-cache` for video previews. It projects spherical and
fisheye video into a centered, 90° horizontal view from one eye. Scrolling
changes the preview time. Ordinary video uses the existing thumbnailer.
Yazi requests thumbnails for the selected video. To precompute thumbnails
for a directory, run `media-preview-cache warm DIR`.

Desktop launches of MPV accept a file drop into an empty window and exit
after the last playlist item. Use `mpv --idle=yes` to keep the window open
between playlists. MPV skips the global MangoHud overlay to avoid its Vulkan
shutdown delay. Projection inspection runs alongside playback, so a newly
opened spherical video can briefly show the original image before detection.

Use `video-projection inspect FILE` to see how a local file was identified.
Projection comes from a saved correction, then embedded metadata, then the
filename. A video known to be VR whose projection is still open is assumed
to be 180° equirectangular from its frame shape: a 2:1 frame holds two eyes
side by side, a 1:1 frame holds them top and bottom (`"source": "shape"` in
the output). A name marking side-by-side or top-and-bottom with such square
eyes counts as VR. `--vr` adds outside evidence, such as a library tag, for a
file that otherwise looks flat. Other shapes stay `unknown`. If a video is missing projection or eye layout information, save the correction
with `video-projection set`. Other local players using this command share the
correction. The field of view describes the source image per eye.

```bash
video-projection set grid_LR_180.mp4 --projection equirect --layout sbs --hfov 180
video-projection clear grid_LR_180.mp4
```

In mpv, use Alt+arrow keys to look around, Alt+Page Up and Alt+Page Down
to zoom, and Alt+Home to recenter. Ctrl+Alt+O toggles the original video
and Ctrl+Alt+V opens projection and eye layout settings.

## Verification

```bash
nix build .#checks.x86_64-linux.desktop-file-navigation           # declared contract
nix build .#checks.x86_64-linux.desktop-file-navigation-previews  # helpers really thumbnail
nix build .#checks.x86_64-linux.desktop-file-navigation-places    # clean-profile bookmarks
nix build .#checks.x86_64-linux.desktop-file-navigation-mime      # declared handlers win
```

On the live session after a switch: `xdg-mime query default inode/directory`
answers `org.skwir.skwir.desktop`, and the portal journal
(`journalctl --user -u xdg-desktop-portal`) shows no "last-resort fallback"
for FileChooser.

## Prepared decisions

Open **Skwir Decisions** with Super+Alt+E or `skwir-decisions`. In Skwir,
use **Review decisions** on files or folders. Files match originals, moved
paths and comparison references. Folders match original, current and comparison paths
below them in the prepared queue. No directory walk is needed. Clear the
selection filter to see the full queue.
Skwir imports this action from the
Sinnix service menu, leaving personal custom actions editable.

Start in **Pending**. Choose **Keep defaults** in the action filter to
select eligible articles in the current collection. **Same instruction**
combines matching recommendations across collections, separating moves
from reviews. **Folder** groups by current directory. **Across collections**
shows every match. Use **Catalog** for rows with catalog descriptions or
**Comparisons** for rows with companions. Search and filters apply before
**Select group** (Ctrl+Shift+A).

For a batch, check the selected count. Ctrl-click to omit once, or select
exceptions and press **Exclude** before choosing the batch. Changing filters
or reloading rebuilds the selection. **Accept…** shows collection totals,
paths, evidence, cautions and skipped files. Confirming a keep default
records Reviewed without modifying any file. Switch to **Reviewed** to undo.
Changing to a completed state clears the Keep defaults filter.

**Exclude** keeps selected rows out of Pending across restarts and feed reordering for
this revision. Use Excluded → Undo / reopen to restore them. **Defer**
saves work for later. Select Deferred to accept it directly, including any
edited destination. Stop after this file leaves unfinished decisions in
their prior state. Space or double-click
previews the focused file. Compare opens two Skwir previews. Verify hashes
the focused file and compares the chosen related file. Add to shelf uses the
open Skwir window with agent control enabled. The shelf is independent of
decisions and can contain old paths after a move.

F2 edits the focused destination. Clear the path for review only. Accept
checks the selection and lists skipped rows, collections and exact paths.
Cancel leaves the selection unchanged. Confirmation rechecks each ready
file, including comparison hashes and feed freshness. A previously moved
companion is followed by recorded path and identity. A withdrawn proposal
cannot be accepted. A review without a destination
just records Reviewed. Defer and Dismiss persist immediately. Select the
corresponding state and Undo / reopen to bring a decision back. For Moved
this previews the reverse move. Empty directories created along the way
remain. Moves are individual, never overwrite and cannot cross filesystems.
Changed content, links and collisions require inspection. An interrupted
move is reconciled at startup or F5 by file identity and digest. If ambiguous,
inspect both locations under Check paths before reloading.

Publish a private UTF-8 JSON Lines batch by atomic replacement at
`~/.local/share/skwir/decisions/proposals.jsonl`. Each source occurs once.
Required strings are id, revision, collection, title, source, destination,
action (move or review), sha256 (lowercase), evidence and exceptions.
Use absolute file paths and an empty destination for review. Optional
related is a list of absolute paths. Change revision when the recommendation
changes. Rows with related paths and rows with 64-character revisions use
the skwir-prepare fingerprint. Hash the UTF-8 bytes of Python
`json.dumps([row_without_revision, related_hashes], sort_keys=True)` with
SHA-256, using lowercase hex digests in sorted pathlib.Path order.
An unverifiable comparison requires fresh preparation. F5 reloads. The sibling review.sqlite stores operator decisions,
including the original evidence required to undo a move after batch refresh.

### Prepare a local batch

Keep the plan and results in a private directory outside the checkout. Use
a dedicated plan directory per scan. The following example uses synthetic
paths. Rules match the entire relative path, case-insensitively, first match
wins. Keep active, sensitive, backed-up and application-managed trees outside
the selected roots. Use real directories on noatime mounts.

```json
{
  "catalog": "/data/catalog.json",
  "exclude_dirs": ["partial", "managed"],
  "roots": {
    "/data/incoming": [
      { "match": "draft/.*", "skip": true },
      {
        "match": "prints/.*[.]png",
        "label": "File prints",
        "destination": "/data/art",
        "caution": "Check attribution first."
      },
      {
        "match": "manuals/.*[.]pdf",
        "label": "Compare manuals",
        "compare_only": true
      }
    ]
  }
}
```

Run `agentctl job start --wait sinnix skwir_prepare -- /private/plan.json`.
Inspect the adjacent preview.jsonl and coverage.json. Add `--sample 10` for
a limited preview per root. Add `--publish` to a full run to append new sources.
Existing rows stay intact. A conflicting ID, changed existing row or concurrent
feed change stops publication. Review the preview and resolve conflicts
before trying again. Publishers share the sibling `publish.lock`. Reload with F5. The producer leaves decisions
and source files alone. Use `agentctl job start --wait sinnix skwir_prepare_test`
for synthetic checks.

### Review classification exceptions

Use the same preparation command with a separate private JSON plan containing
`generation` (absolute directory of one published fs generation, never a
moving symlink), `catalog` (absolute catalog filename) and `inspections`
(a list of existing inspection JSON files relative to the plan). It reads
the existing proposals and index without walking collections. The preview
is `context.json` beside the plan. With `--publish` it atomically replaces
only that sidecar beside the feed. Reload to pick it up. Rebuild the context
after changing sources, proposals or generations.

Start with **Review reason** and **Exceptions**. Select **Hash matches**
to compare paths across collections. Verify checks the selected pair.
Accept rechecks all linked digest matches, including ones hidden by filters.
A match in history can be evidence for keeping both copies. Former catalog
paths are searchable history only. Context is attached by source, revision
and digest and stays out of the decision database.

**Topic** shows the inherited topic or a folder rule for unindexed paths.
On mixed reading shelves a catalog tag can suggest a narrower group, marked
**Catalog**. Check the original description before using it. Folder rules
and text after an access marker establish neither subject nor completeness.
No context group grants permission to move, tag or discard anything.

### Group offline reading archives

For a directory of saved HTML fragments, set `"top_level_only": true` on
the plan to skip child directories and use a rule such as
`{"match":"[0-9]{8}_.*[.]html","article":true,"label":"Local essays"}`.
Put explicit skip rules for already covered sources and unwanted series
first. Article rules require review-only HTML up to 1 MiB. Preparation
reads local bytes again, without rendering or fetching linked resources.
A plain leading H1 and at least 250 paragraph words support keeping a
local copy in place. They cannot establish completeness or authorship.
Rule cautions, access and script markers, short captures, catalog or export references,
format problems and comparisons stay outside the default. Edited targets
are always separate. Existing proposals and decisions retain their keys.

### Review catalog records without walking folders

For a bounded selection, add a top-level `catalog_ids` object to the plan.
Its keys must match the roots exactly. Each value is a nonempty list of
asset IDs from the private catalog. For example, with just the incoming
root above, use `"catalog_ids": {"/data/incoming": ["manual-id"]}` and
remove rules with destinations. Only the selected current paths undergo
inspection. The usual relative path rules and age, size and open-file
checks still apply. Coverage counts the selected files only. Missing,
unavailable or linked paths stop preparation. Hardlinked files are skipped.

Search for a catalog title or ID with Ctrl+F. Check the evidence before
accepting a group. A catalog description can be based on an excerpt.
Matching inode, size and modification time alone cannot establish byte
continuity. A conflicting identity or digest withholds the description.
Keep the plan and generated evidence private. No tags are written.

### Compare related files

Use `reference_only: true` to include comparison evidence without another
queue row. For a known set of companion formats, give all members the same
unique `bundle` string. On the one visible row set `members` to the expected
total including that row. Full preparation stops on incomplete sets.
For small PDF, HTML and Markdown revision families, use a common `revisions`
string. The closest match shows the intersection divided by the union of
distinct word triples when at least 15% overlap. This heuristic ignores
layout and retains no passages. MOBI and AZW reader metadata describes
the container only. Open descriptors are checked where visible under /proc.

A rule without a destination produces review rows. Use `series` with the
same string to connect a set, `text_compare` for PDF text comparisons,
`clean_name` to suggest shorter acquisition names, or `compare_only` to
surface just matches and anomalies. For still images, `ocr` splits filing groups by detected word count and
holds possible private details for review. Only coarse results are saved.
Local OCR can miss sensitive material. Files over 1 GiB need an explicit
`max_bytes`. Recent files (mtime within a day), hardlinks and symlinks
are skipped. An existing destination, catalog record, export record or
competing version prevents a prefilled move. Only approve after checking
external dependencies. A digest match says nothing about backup coverage.

The private inspection.json cache reuses results by path, device, inode,
size, mtime, ctime and link count. Remove it to reread all bytes. IDs use
the source path. Revisions bind the recommendation and related content.
A changed comparison can therefore reopen a decision. Coverage counts
regular files after directory exclusions. Errors and format alerts need
inspection even when the rest of the batch is usable.
