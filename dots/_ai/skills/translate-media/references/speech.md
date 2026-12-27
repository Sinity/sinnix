# Speech

## Voices

- Every speaker has their own voice, guests and inserted clips included. A
  shared or stock voice is a narrator job, only when that was asked for.
- Use only voices the operator has authorized for this work. Look for an
  existing reference of the same person first.
- The reference matters more than any setting. Prefer 5 to 10 s of clean speech
  in the mood of the passage, ideally the passage itself. A good clean Polish
  take as reference reduces a foreign accent.
- One speaker only, cut at the end of a word, with the exact words as text.
  Leftovers in a reference appear as stray syllables in the takes. The tool adds
  half a second of silence after it.
- Under 3 s of reference, hear every line made from it.
- Never change pitch to correct a voice. Choose another reference.
- Check the licence of the voice model before a dub leaves private use:
  `sinnix media models` and the record in the takes folder name it.

## Lines

- Keep the caption spelling and the spoken spelling apart. Write numbers,
  names and acronyms as the voice should say them, then check by ear.
- Length is set when a line is recorded. `speak` chooses a calm length that fits
  the window. If a line does not fit, shorten the wording. Do not speed it up.
- Start with a pilot: a few lines per voice with names, acronyms and the very
  first line. Listen before recording the rest.

```sh
sinnix media speak script.json takes-1
sinnix media speak script.json takes-2 --reuse takes-1   # only changed lines
```

`takes.json` marks some lines with `listen_first`: a cut ending, or a short sound
standing apart from the words. Hear those places first, then hear everything. About
one good line in six is marked, and wrong or missing words are never marked. An
unmarked line is not a checked line.

`script.json` holds `voices` (`wav`, `text`) and `lines` (`id`, `start`, `end`,
`voice`, `text`, optional `seed` and `duration`).

## Retakes

Change one thing: a new `seed` for the same words, or other words when several
readings fail in the same place. Look for all lines with the same fault, such
as every line from one bad reference.

A buzz after a line and a clipped last sound are opposite faults. `fit` removes
a short burst after a clear pause and nothing else. For a wrong cut give the
line its own `from`, `to` or `"trim": false`.

## Under the voice

The original language must not remain, and the music must not suffer for it.
Take the voice out with separation, not by turning down the middle channel. Keep
laughter, sighs and effects from the original. Never leave digital silence and
never loop a piece of room tone.
