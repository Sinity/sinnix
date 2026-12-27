# Listening

## Make audio reach you

In Codex a clip is audible only as a native audio block:

```js
const r = await tools.exec_command({cmd: "base64 -w0 FILE", max_output_tokens: 1500000});
text("NAME"); audio({type: "audio", mimeType: "audio/wav", data: r.output});
```

Print the name before each clip and never print the base64. Use 24 kHz mono WAV
pieces of 15 s or less. A piece reported as omitted was not heard. About 20
minutes of audio fit one session, so listen in a fresh session, not a fork, and
pass on text only.

`sinnix media review FILM FOLDER` cuts the final sound into consecutive pieces.
`--passages` cuts only what changed.

## Two passes

One pass is not enough. In a blind test an Astra listener found a dropout, a
stray syllable and foreign speech, but missed a removed half second, a buzz
after the line and a clipped last sound.

1. Hear the piece as a viewer would: sense, tone, pace, person, music.
2. Hear it again with the spoken text open. Follow each word, then replay the
   last second of every line and the quiet after it.

Listen for: missing words, clipped first or last sounds, stray or repeated
syllables, breath inside an acronym, Polish function words read as English,
wrong endings, a voice that changes person or mood, a foreign accent, original
speech under the voice, pumping or garbled music, dead silence.

A cut at the edge of a piece is not a defect. Check the continuous file first.
Processing and likeness to a real person are where a listener's taste has
differed from the operator's. Offer those choices to the operator.

## Record it

Note line, time and fault while listening. After the retakes hear each
correction in the final encoded film, then write the record beside it:

```json
{"sha256": "...", "listener": {"model": "...", "session": "..."},
 "probe": "probe/probe.json", "heard": [[0, 812.4]],
 "findings": [{"start": 41.2, "note": "...", "resolution": "..."}]}
```

`heard` holds only times that really played, in this exact file. A finding
without a resolution keeps the film unreviewed. `sinnix media heard FILM RECORD`
checks it. If the file is encoded again, its sound needs a new record.

## Compare voices or mixes

Use one listener for all rounds. Give random names and order, level the volume,
repeat some pairs and plant a few known defects. Keep the key and all earlier
opinions out of its folder until the preferences are written, then compare them
with what the operator has said.
