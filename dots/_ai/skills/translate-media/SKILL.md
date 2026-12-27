---
name: translate-media
description: Translate, subtitle, dub or correct a film, talk, short or music video in Polish or English. Use for napisy, lektor, dubbing, on-screen text, timed lyrics, pronunciation, retakes, sound mix and review of an existing language edition. Skip ordinary prose translation, general music generation and player-only changes.
---

# Translate a recording

## Who does the sound

GPT-6.3 Astra with working audio input owns dubbing: choosing references,
listening, wording by ear, retakes and approval of the final mix. Claude models
cannot hear. If you are not that listener:

- You may prepare text, timing, subtitles, files and takes.
- Hand the sound to one Astra owner, with the job folder and what is open:
  `agentctl start PROJECT NAME --harness codex --model gpt-6.3-astra --brief '...'`
- Until its listening record exists, call the sound **unreviewed** in every
  report and label. Speech recognition, similarity scores and loudness figures
  find candidates for a retake. They never show that a dub is good.

Whoever listens starts with `sinnix media probe FOLDER`, plays the tones and
gives the answer. If the answer fails, audio does not reach the session: leave
the work unreviewed and hand it on. Listening is silent: audio goes into the
model, never to a player or the speakers. See [listening](references/listening.md).

## Work

1. Settle the request. Napisy are captions. A narrator, a dub in each
   speaker's voice and a film set to a supplied vocal are different jobs. For a
   correction, find the exact edition and the earliest wrong decision.
2. Read [meaning](references/meaning.md), then what the job needs:
   [subtitles](references/subtitles.md), [speech](references/speech.md),
   [music](references/music.md).
3. Use `sinnix media` (`--help` lists the commands). It carries its own fonts,
   programs and speech environment, works from any folder and needs no other
   checkout. `sinnix media models` shows whether the voices are ready. Each
   command writes a new folder, so a revision never overwrites an approved one.
   Private media stays on this machine.
4. Do not deliver the first draft. Review the whole text for meaning, correct
   it, then review the corrections: they introduce errors of their own.
5. Rerun only what a correction touches. `sinnix media stale` names results
   whose inputs changed. Check the final encoded file, not its parts.
6. For the film library, a drive or a TV, pass the reviewed files to
   media-library. Uploading needs an explicit request.

Report the file, language and edition, what was heard or watched and by whom,
what was not, and any doubtful words. A delivered file is not an accepted one:
only the operator accepts.
