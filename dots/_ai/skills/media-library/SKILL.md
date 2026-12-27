---
name: media-library
description: Maintain Biblioteka filmów, the offline library of translated films. Verify an edition, repair catalog links, make TV or USB copies, publish a reviewed revision or roll one back. Use for biblioteka, wydania and pendrive with localized media. Skip translation itself, generic file sorting, public uploads and other private media catalogs.
---

# Maintain the offline library

`sinnix media library --help` lists the commands. One manifest,
`techniczne/katalog.json`, describes the titles. The viewer and the playlists are
rebuilt from it. Media files are never changed in place, so a rollback restores
an earlier manifest and rebuilds.

- Title, language edition, performance and physical encode are different
  things. Check the streams and the digest, not the filename.
- `publish` needs the digest of the file that was reviewed. Give `--listening`
  with the listener's record. Without it a dub is shown as "nieodsłuchane". Do
  not add or edit a record to remove that label: only a session that heard this
  exact file may write one.
- A wrong translation or bad sound goes to translate-media. A broken link is
  repaired by digest. Do not pick a file that merely looks alike.
- Keep reference voices, notes, private analysis and agent records out of the
  library.
- Copies for a drive or a TV are 1080p.

Read [publication](references/publication.md) before changing a destination.
Report the edition, what was checked at each destination, how to roll back and
which destinations were not available.
