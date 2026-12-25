# Desktop file navigation

Skwir opens folders and handles Show in Folder. Its file chooser is the
preferred portal, with GTK as fallback. Yazi is the terminal route.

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
