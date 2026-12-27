# Preference ranking

One engine, one tool. Anything the operator can compare two of — backlog
items, wallpapers, generated options, activities — is ranked by the same
Plackett-Luce fit, selected by the same selector, over an append-only
comparison log, through `sinnix-rank`.

## The engine

`pkgs/sinnix-rank-core` (`rank_core`) is importable and renders nothing:

- `store` — one directory per domain: `items.jsonl` (append-only registry,
  last write per id wins) and `comparisons.jsonl` (append-only, deleted only
  by a tombstone record, so undo and audit stay possible). `read_log` replays
  any such log — the live records, every id it has ever carried, and the
  tombstoned ones — and `append_log` writes one entry to it;
- `fit` — Plackett-Luce top-1 MM with virtual-tie anchors, returning theta,
  standard error, comparison count, and connected component per item. A pair
  is the size-2 case of a choice set, so there is one code path; a pair with
  no winner is a tie, fitted as two half-weight records;
- `stopping` — `top_k_stability`: sample theta from its posterior repeatedly
  and report how often the top-k set comes out the same;
- `selection` — which set to present next: uncertainty anchor plus a
  rank-window companion, periodic random exploration, recency exclusion, no
  re-asking of a set already put to the operator, and cross-component bridging
  on the first pick of a disconnected domain. Every surface enters through
  `build_selector(item_ids, comparisons, fit)`, so one domain state has one
  next question whichever surface asks it;
- `draw` — which item to hand over now: `top`, `softmax`, or Thompson
  sampling (the default).

Domains live at `/realm/activity/shared/ranking/<domain>/`
(`SINNIX_RANK_ROOT` moves the root for fixtures). Comparisons are never pruned
and the fit is recomputed from them on every read; no fit is stored. A missing
domain is new; unreadable or malformed files are errors.

The registered items are the domain's roster. A comparison naming an id that
is not registered stays in the log but is left out of the fit: the member is
dropped from its set, and a set left with fewer than two members, or without
its winner, carries no evidence.

## `sinnix-rank`

Domain names are paths under the ranking root (nested domains are fine);
anything resolving outside it is refused.

```bash
sinnix rank add <domain> --items items.jsonl   # register options
sinnix rank compare <domain> --rounds 20       # the operator's own loop
sinnix rank next <domain> --json               # one set, no TTY
sinnix rank record <domain> --set A,B --winner A   # or --tie
sinnix rank retract <domain> --comparison <id>
sinnix rank export <domain> --raw > FILE       # everything recorded
sinnix rank import <domain> --from FILE        # restore, or add answers
sinnix rank status <domain> --json             # order + evidence
sinnix rank spin <domain>                      # draw one
sinnix rank list                               # every domain
```

`next`/`record` exist for agents, which hold the conversation instead of a
terminal; `compare` is the interactive loop.

`next --json` carries each item's metadata and the evidence so far. `record`
and `retract` take `--next`: they then print one JSON object with what was
done, the next set and the evidence, so a front end that runs its own loop
needs one process per answer. Pi's `/compare <domain>` command and
`rank_options` tool (`dots/pi/extensions/compare.ts`) are such a front end.

`add` takes a JSON array or JSONL of `{id, label, ...}`; every other field
(`image`, `description`, `features`) is kept on the item. It refuses to reuse
an id with a different label (`--revise` relabels the same option) and
refuses two options with the same label (`--allow-duplicate-labels`
overrides).

`status --json` carries an `evidence` block — comparison counts, connected
components, items with no comparisons, the stopping threshold, and
`settled` with the reasons it is not. A total order always exists; whether it
means anything is what `evidence` answers.

`relocate <domain> --under DIR` finds registered files that moved. It rebinds
an item only to a file with the recorded content hash and appends the new
path, so ids, comparisons and earlier rows stay as they were.

### What an answer keeps

Every line of `comparisons.jsonl` stands alone. It can be read, moved and
restored without a database, an index or the item registry:

```json
{
  "id": "0b8e…",
  "at": "2026-01-31T12:00:00Z",
  "kind": "pair",
  "set": ["timeline-2", "themes-1"],
  "winner": "themes-1",
  "said": "I see the reasons sooner",
  "shown": [
    {
      "id": "timeline-2",
      "label": "Timeline",
      "content": "sha256:…",
      "meta": { "features": { "density": "high" }, "refs": ["note:7@3"] }
    },
    { "id": "themes-1", "label": "Themes", "content": "sha256:…", "meta": {} }
  ],
  "provenance": {
    "question": "Which explains the decision better?",
    "criterion_ref": "explains@2",
    "shown_with": ["session:12@4"],
    "presentation": { "width": 1280 }
  }
}
```

- `set` is the order shown. `shown` describes each item as it was at that
  moment: label, content hash and every stated fact. `refs` are stable
  references of any kind, a Sinex or Polylogue id among them, with a revision
  where there is one. None is needed to read the line.
- `provenance.question` is the exact wording. If it is absent, none was
  recorded; nothing fills it in later. `criterion_ref` can point to a versioned
  text. `shown_with`, `presentation` and unknown fields are kept and never
  interpreted.
- `kind` is `pair` (without a winner a tie), `choice-set`, `skip`,
  `neither` (both unwanted, which is not a tie), `incomparable`, `unknown` or
  `remark` (words without a choice). Only the first two are evidence of a
  preference.
- `said` holds the person's own words, verbatim.
- `{"id", "at", "delete": ID}` undoes an answer, or an undo.

A changed item should get a new id. If its content changes under the same id,
old answers keep and cite the old content, and reports count them.

`import` checks all lines before it writes any, skips ids it has, refuses an
id that stands for another answer, and registers items it does not know. A copy
of `comparisons.jsonl` therefore restores a domain. Answers from before
2026-12-28 do not describe their items and need the item list or
`export --raw`, which describes them as registered now and marks that with
`"described": "later"`. `import` says when it cannot tell what an answer was
about. `export --raw` also adds the items never shown, the settings,
hypotheses and readings. Another program can
record answers the same way: pipe lines to `import --from -`.

What answers mean is kept apart. `interpret` adds a reading to
`readings.jsonl`: the answers it came from, who made it, a text and optionally
a topic. A reading can replace another, `readings` lists the current ones and
marks those that rest on an undone answer, and no model uses them. Whether two
wordings ask the same is such a reading too; `transfer` can measure it.

## Learning from the choices

`pkgs/sinnix-rank-learn` (`sinnix_rank_learn`) works on any domain. The engine
above orders the items that were compared. This package predicts choices
between items that were not, says what the choices have in common, and tests
those explanations.

```bash
sinnix rank serve <domain> --open       # compare, discover, read findings
sinnix rank serve <domain> --criterion "originality of the idea" --open
sinnix rank explain <domain>            # the findings as text or --json
sinnix rank discover <domain>           # unjudged items worth a look
sinnix rank hypothesis <domain> list    # guesses and how their tests stand
sinnix rank export <domain>             # choices by content hash, no paths
sinnix rank transfer <domain> <domain>  # does the taste in one help in the other
sinnix rank vectors <domain>            # which embeddings are present
```

### Three kinds of statement

Every report keeps these apart, in its JSON and on the page:

- **observed**: what was recorded. Choices, ties, skips, sides, repeats.
- **computed**: what a model derives from those records. It can be deleted
  and rebuilt.
- **hypothesis**: a guess about the person, stated before it is tested.

With fewer than 30 choices nothing personal is computed, and `discover` only
shows items that differ from each other.

### How a question is chosen

| Arm        | Question                                            | Used for                       |
| ---------- | --------------------------------------------------- | ------------------------------ |
| `random`   | two items drawn evenly                              | the only score that is trusted |
| `learn`    | the pair whose answer should say most               | training                       |
| `discover` | an unjudged item that may be liked, against a known | training, finding new things   |
| `repeat`   | an earlier question with its sides swapped          | how consistent the answers are |
| `probe`    | two items alike except in one property              | testing one hypothesis         |
| `cover`    | several items never shown; the best is picked       | training, a first look at all  |
| `decide`   | the difference most likely to change a choice       | scenarios, see below           |
| `explore`  | one difference between variants drawn evenly        | scenarios, see below           |

The arm is stored with the answer (`provenance` in `comparisons.jsonl`) and is
not shown on the page. Sides are drawn at random and the model allows for a
pull to one side. A tie is evidence that two items are close. A skip is
recorded but is not evidence. Undo adds a tombstone; undoing the undo restores
the answer.

"I don't know it" is a third kind of reply. It is stored as `unknown`, names
the item, and is never read as a dislike. The item is not asked about again
until it is judged by choice. A pick among several is one answer when answers
are counted, although the model reads it as several pairs.

### Asking by any criterion

The items of a domain can be compared by anything, in words chosen at that
moment: with `--criterion` or by "By another criterion" on the page. Nothing
has to be declared before.

- The words are kept exactly as typed, in every answer and in the folder's
  `domain.json`. Beside them each answer has the `lead`, the few words the page
  adds, such as "Which has more of it?".
- The answers stay apart. A criterion is a domain of its own in
  `<domain>/asked/<short name>-<hash of the words>/`, with links to the items
  and vectors of the domain it asks about. More originality never counts as
  being preferred, and `explain`, `transfer` and the other commands take the
  folder like any domain.
- Other words are another criterion, even if only a letter differs. Whether
  two mean the same is not assumed. `transfer` measures whether one helps to
  predict the other.
- Tie, skip and "Don't know it" are always there. A wording is offered again
  once it has an answer.

`--question` changes the domain's own question instead. It is refused once
there are answers, because they would be read as answers to the new words.

### What a domain can state

All of it is optional and lives in the domain's `domain.json`:

| Key           | Effect                                                           |
| ------------- | ---------------------------------------------------------------- |
| `question`    | the words above each comparison                                  |
| `criterion`   | the question is about a quality, not about a preference          |
| `noun`        | what one item is called                                          |
| `captions`    | show title, maker and a link below a picture                     |
| `unknown`     | offer "Don't know it"                                            |
| `cover`       | begin by showing every item once, this many at a time            |
| `across`      | compare any two items, for a domain that needs one order         |
| `separate`    | facts and measured pictures are inputs of their own              |
| `hold_out`    | what to hold out whole: `family`, `creator`; the first one leads |
| `controls`    | item fields that sway a pick without being a taste               |
| `near_copies` | false: only stated families count, close vectors do not make one |

With `across`, held-out scores train on choices that touch neither item's
block, so a held-out item is never seen in training.

An item can state a `content_id` that stays the same when its title or picture
changes, a `family` and a `creator`, and `fragments`: the vector ids of each of
its inputs, such as `{"sound": ["a", "b"], "text": "c"}`. Several ids of one
input are averaged. An item without an input is unlike every other item in that
respect and just as uncertain; it is not treated as average. A property an item
has no value for says nothing about its choices. With `separate`, features that
fewer than half of the items have are inputs of their own. What an input adds
is measured only on questions where both items have it. `set_aside` keeps an
item's answers and stops asking about it.

### The model and its test

The model is a Gaussian process over the items' worth, fitted to pair choices,
with one source of similarity per kind of input: named features, each embedding
model, and an item's own part. Of several embedding models each input uses the
one that explains the choices best. For a score that is settled without the
answers being predicted; the learning curve settles it once, on all answers, so
its later points can look slightly better than the score. The strength of each
source is chosen by marginal likelihood.

Near-related items form families, and families are dealt into five blocks.
Both items of a question come from the same block, so holding out a block
holds out whole families. `explain` compares named features with embeddings
on the `random` questions of held-out blocks only, gives intervals, and shows
accuracy by the number of answers learned from. A model is said to have skill
only if its interval excludes guessing. The share of repeats answered the same
way limits what any model can reach.

`controls` name what can sway a pick without being a taste: the channel, the
version, how well something is known. A control is a label, a number, or
`{"times": 12, "sure": 0.8}` for how often something was met; an item that
does not state it is unknown, not zero. Every input is fitted beside the
controls and compared with the controls alone. Controls are never offered as
an explanation.

### Explanations

Named properties are measured picture features, given numbers and labels,
matched prompts and single phrases. The last two are placed in the same vector
space as the items. `contrasts.json` and `concepts.json` in the domain replace
the lists shipped for pictures.

A matched prompt is a pair of opposite phrases, such as "a calm picture" and
"a restless picture"; the property is the difference between them, so what all
captions share cancels out:

```json
[
  {
    "name": "bright rather than dark sound",
    "measured": "brightness of the sound",
    "inputs": ["sound"],
    "pairs": [
      ["bright, sharp music", "dark, muffled music"],
      ["shimmering high tones", "deep low tones"]
    ]
  }
]
```

Every contrast needs at least two wordings. It is used only if its wordings
order the items alike, more than unrelated phrases do, and if it follows the
measured feature it names. The report lists the ones that failed. An encoder
does not hear or see everything it can name, so name a measurement where one
exists. With several encoders each contrast is read by the one that passes
these checks best, and the more encoders there are, the more wordings must
agree.

A sparse model keeps the few properties that hold up when the choices are
resampled, each with counted cases, examples and exceptions. One is claimed
only if both of these hold:

- Its count beats the best count that random answers give to any property,
  since among many properties one always looks good by luck.
- It still counts beside the controls and every item's own worth, so that two
  favourites shown often do not pass for a liking of what they share.

Next to it stands how often it went the same way in choices of families that
were left out when the property and its direction were picked. Choices the
model got wrong are searched for a shared property in the same way.

`explain --propose`, or the button on the Findings page, turns the strongest
into hypotheses. Each records the choices it came from. Only `probe` answers
given later count for or against it. A hypothesis that holds up is a pattern
in the choices, not the reason for them.

### Design questions as controlled variants

A design is not one item among many but a combination of decisions. A
_scenario_ (`scenario.json`) names those dimensions, their levels, a default
with its reason, and how one combination is made: an address, a command or
files. How to write one and how to ask is in the `rank-options` skill
(`references/preference-questions.md`).

```bash
sinnix rank scenario <domain> make FILE   # keep it, make the first variants
sinnix rank serve <domain> --open         # compare them
sinnix rank scenario <domain> next        # one question, for a conversation
sinnix rank scenario <domain>             # the choice and what it rests on
```

- **What is shown is kept.** A variant is frozen when it is first needed:
  `variants/<sha256>.<type>`. Styles, scripts and pictures of a page's own
  server are written into the file, and what comes from elsewhere is left out
  and reported. The variant is an ordinary item whose `features` are its
  levels, so answers have the format above and every other command works. On
  the page a variant runs in a sandbox without network access.
- **What an answer says.** The worth of a combination is the sum of what its
  levels are worth, plus a part for pairs declared `together`, in the model
  below. An answer about one difference counts for every combination with that
  difference, so the choice can be one that nobody has seen. The page says so,
  and offers it for one comparison with the default.
- **Which question is next.** Two variants differ in one dimension, or in as
  few as the scenario allows. The question (`decide`) is the one whose answer
  is expected to add most to the choice made afterwards, per second of
  attention. An answer that could not change the choice adds nothing.
  `reuse` adds what later choices would gain. The seconds are the stated ones
  at first and then those the answers took. One question in seven (`explore`)
  is a difference between variants drawn evenly from all, which tests whether
  what was learned near the choice holds elsewhere.
- **When it stops.** When the best question is worth less than 0.035 of the
  model's unit per 20 seconds, or after `sitting` questions if the person does
  not go on. "No difference" closes that pair of levels, and a variant pair is
  never repeated. Leaving the default for another level has to be worth 0.2
  units, so a coin's toss does not move it.
- **What the numbers are based on.** Simulated people with six dimensions and
  144 combinations, 120 of each kind. What the choice still misses after 8 and
  12 answers was 1.7 and 1.1 for chosen questions and 3.0 and 2.2 for random
  single differences, from 7.2 at the default. Asking stopped after 14
  questions in the median, after 14 for people who guess, and after 9 for those
  who say that they see no difference. Going on to 26 questions would have
  brought 0.8 down to 0.4. Real people are not simulated ones:
  `tests/test_scenario.py` checks the direction, not that the figures hold.
- **Where it may run.** `make` allows this machine to make the variants, by a
  hash of how they are made in `derived/`. `import` brings a scenario and its
  answers, but nothing is run, read or fetched for it until `make` is run on
  it here, and again after a change. Answers name variants by levels and hash.
  The variants themselves are not part of an export: to keep or move them,
  copy the domain's folder with `variants/`.
- **Without the scenario** the answers alone still give the counts and
  preferences by level. There is no default then and nothing more to ask.
  Another wording is another domain, or a criterion with the same variants.

### Between domains

`sinnix rank transfer wallpaper video/visuals:frames video/song:sound` asks
whether answers in one domain help to predict another, for every ordered pair
and, with three or more, for all others together. `:INPUT` names an item's
input; without it the item's only vector is used. All must have vectors from
the same model. Each domain is centred and scaled by itself, since sounds and
pictures sit apart even in a shared space.

The model learns how alike the tastes are, from -1 (opposite) over 0
(unrelated) to 1 (the same). On random questions about unseen items of the
target it compares its own answers alone, the other domain's answers alone,
both as one taste, and both weighed by how alike they seem. What is held out
in the target is held out in the source too: the same thing, its family, and
everything either domain lists in `hold_out`.

The source is said to help only if it beats the target's own answers and also
the same source with its vectors dealt out at random and with its answers
flipped at random. It is said to hurt if it makes the prediction worse. The
learning curve shows both by the number of target answers. With too few
answers, random questions or groups, the command prints what is missing and
claims nothing. The last section lists the matched prompts that point the same
way, or opposite ways, in both domains.

### Files

```
<domain>/items.jsonl, comparisons.jsonl   recorded, append-only
<domain>/hypotheses.jsonl                 stated and withdrawn, append-only
<domain>/readings.jsonl                   what answers were taken to mean
<domain>/domain.json                      optional: the question and settings
<domain>/asked/<criterion>/               the same again, for other questions
<domain>/concepts.json, contrasts.json    optional: single and matched phrases
<domain>/scenario.json, variants/         a design question and what was shown
<domain>/derived/                         can be deleted and rebuilt
    vectors/<run>/                        recipe.json, rows.ndjson, vectors.bin
    strengths.json                        how much each input counted last
    runs/<run>/report.json                inputs, recipe and results
    transfer/<run>/report.json            the same for several domains
```

A report names the choices, skips, items, code, seed and vector recipes it
used, and cites items by content hash, as `export` does. It is `stale` when an
answer it used is undone or the items, their features or the method change, and
`behind` when there are newer or restored answers. The export names no path,
but the hash of a short text can be guessed: treat it as personal. Embeddings come from the shared local models:
`vectors <domain> --jobs FILE` writes the lookup of content hash to file or
text, and a finished run is put in `derived/vectors/`. Without vectors
everything works on the named features alone.

### The page

`serve` listens on this machine only, on a port it prints. Two items fill the
screen: left and right arrows or 1 and 2 pick, `t` tie, `s` skip, `u` undo,
`r` redo, Space shows each picture full screen in turn. Titles and makers are
left out for pictures, because they can sway the pick. The model learns from
each answer before it chooses the question after next. Only registered
pictures are served.

### Wallpapers

```bash
sinnix wallpaper gather fetch --max-gb 5   # download; continues where it stopped
sinnix wallpaper gather verify             # bytes, decoding, sources, near copies
sinnix wallpaper gather withdraw ID --reason "a chart"
sinnix wallpaper gather items | sinnix rank add wallpaper --items -
sinnix wallpaper import FILE --mood evening --mode dark   # use one
```

`gather` collects featured and quality pictures and public domain art from
Wikimedia Commons, by a plan of subjects (`wallpaper_sources.json`). It keeps
only public domain, CC0, CC BY and CC BY-SA files that fill a 4K screen, drops
near copies by perceptual hash, and records page, creator and licence for each
file. The pool is separate from the rotation. Nothing in it reaches the
desktop until `import`.

## A YouTube playlist

`sinnix playlist` makes a playlist the second real domain. It asks three
separate questions about each video: which one to watch again whole, which
song is better, and which looks better. Each is a domain of its own
(`music/replay`, `music/song`, `music/visuals`) with the same item ids.

```bash
sinnix playlist setup PLAYLIST --library ~/Videos   # its address, your own files
sinnix playlist refresh            # read the list; --details adds years and tags
sinnix playlist compare            # answer questions on a local page
sinnix playlist compare --criterion "originality of the story"
sinnix playlist orders --open      # compare orders; changes nothing
sinnix playlist exposure           # what was on, from logs on this machine
sinnix playlist windows            # cut your own files into aligned pieces
sinnix playlist vectors --jobs F   # the lookup file for the embedding runner
sinnix playlist matching           # do sound and picture meet in a model?
```

`compare`, `orders` and `plan` also take `--criterion` with any words. Such a
question has its own answers and its own order; without at least 30 answers to
exactly these words no order is proposed. Looking at `orders` for a criterion
records nothing and makes no folder.

Reading takes metadata and thumbnails only, from the public page or, after a
login, from the API. Nothing is played and no music is fetched. "Watch" is a
plain link to YouTube that you click. Every entry of the list is kept as its
own occurrence, so a video listed twice stays listed twice, and hidden or
deleted entries keep their place.

### What the model sees

Title and tags, thumbnail, and for videos you own a file of: sound, stills and
movement. A file is cut into six windows of ten seconds, and sound, clip and
stills of one window cover the same moment. Clips have no sound track, so that
movement cannot carry the music. What a video lacks is unknown to the model,
not average.

Tempo, bass, sharpness, beat, cuts and movement are measured in the same
windows. Tempo is known up to a factor of two: 174 beats a minute can be read
as 87. Channel, version (live, remix) and exposure are controls. The current
place in the playlist is not an input, since it would teach the model the
order it is meant to question.

`matching` needs no answers. It asks whether a model puts the sound of a video
nearer to its own pictures than to those of other videos, against shuffled
partners. Where it does not, carrying a taste from pictures to sound with that
model means little.

### Exposure

`exposure` joins the browser log, which knows the video, with the player log,
which knows title and position. Overlapping spans count once. Every span says
how it was matched, and what fits several videos stays undecided. The title
rule is tested where the browser knows the answer.

It says what was on, not what was liked or even heard: a playlist goes on in
an empty room, and play time follows the order of the list. It becomes a
control with its uncertainty, never an answer.

### Orders

| Order     | What it does                                                    |
| --------- | --------------------------------------------------------------- |
| `strict`  | best first                                                      |
| `tiers`   | groups that clearly differ; within one, today's order stays     |
| `variety` | the tiers, with videos of one channel spread out inside each    |
| `novelty` | the tiers, with what was on least and longest ago first in each |

`orders` shows for each how many moves it takes, how often one channel follows
itself, and how well the ranking predicted random questions it had not seen. With few
answers it says so. Variety and novelty are choices about a sequence, not
about taste, and do not change what the model learns.

### Rearranging it on YouTube

```bash
sinnix playlist setup --client-file client.json     # once: your OAuth client
sinnix playlist login              # once: opens Google's consent page
sinnix playlist plan tiers         # work out the moves; sends nothing
sinnix playlist show PLAN          # the moves, and how far a plan got
sinnix playlist apply PLAN         # asks you to type the number of moves
sinnix playlist rollback PLAN      # plan the way back
```

Only `apply` writes, and only from a terminal, after a typed confirmation, as
the owner of the playlist, which must be sorted manually. It needs an OAuth
client of the type "Desktop app" with the YouTube Data API enabled. `plan`
needs the login as well: only the API names the single entries of a list.

A plan keeps the longest run of entries that are already in order and moves
the rest, one `playlistItems.update` each. A move costs 50 units of the daily
10,000 and the checks between them a few, so somewhat fewer than 200 fit in a
day. `apply` stops when the quota is used and goes on the next day.

Before the first write the whole list is saved. Every state between two moves
is known in advance, so after a lost reply or an interruption `apply` reads
the list, finds which state it is in and continues. YouTube can show an old
order for a while after a write. A move that arrived is not repeated because
of that; if the old order stays, the run stops and asks to be continued later.

If somebody adds or removes an entry, the run stops before the next move. A
change of the order alone is noticed within ten moves. Then a new plan is
needed. At the end the list is read again and compared. `rollback` makes a
plan like any other, from the list as it is now to the saved order.

YouTube does not move entries whose video is private or deleted. They keep
their place, and the others are ordered around them.

The login, the count of the day's quota and the lock that lets only one run
touch a playlist are kept in `$XDG_STATE_HOME/sinnix/playlist/`, readable by
you only. `logout --withdraw` also ends the permission at Google.

### Its files

```
/realm/activity/shared/ranking/<name>/
    playlist.json           which playlist, and where your files are
    replay/ song/ visuals/  the three domains
    asked/                  questions in other words, one folder for each
    inventory.jsonl         every entry as it was read, append-only
    videos.jsonl            what is known about each video, append-only
    thumbnails/             pictures by video id
    windows/, vectors/      derived from your own files
    plans/                  each plan with its snapshot and progress
    exposure.json           per video, with every span's certainty
```

## `rank-options` skill

`dots/_ai/skills/rank-options` routes agent-generated shortlists through the
CLI above: register options with stable semantic ids, run a bounded pass,
report the fitted order with its uncertainty and the domain needed to resume.
Agent-generated suggestions may seed the item set; they are never recorded as
comparisons. For designs made of several decisions it leads to scenarios.

### Desktop comparison

Open **Compare** in the application launcher or run `sinnix rank desktop`.
Pass a domain name for saved image or text options, or `--files` followed
by media files or a folder. In Yazi, `g R` compares the selection or opens
the current directory. A connected library can supply additional sources.

The two items fill the screen on either side of a rail. At its top the rail
names the collection, video type and order (click to switch any of them),
shows progress through the pass, and keeps this sitting's tally: comparisons
made, files deleted and space freed. Below that it lines up the pair's facts
side by side (size, resolution, length, bitrate, codec, projection, plays)
with the stronger value lit. In Largest first a card shows the file the next
pair brings in, already prefetched. At the bottom are the choice buttons
(**Prefer left** and **Prefer right**, keys ← and → or 1 and 2), **Tie** (T)
and **Skip** (S), and the last few actions of the sitting with **Undo** (U).
Largest first reviews files in size order and keeps the preferred item on its side.
For a connected scene library, each scene appears once, represented by its
primary file when that file matches the collection filter. Most informative draws the next pair from the current evidence.
**Keys** (?) lists every shortcut.

Each pane's header holds the file's title and its own actions. Before playback, a video shows six frames from across its length; click
one to play from that point. During playback the frames shrink into a strip
under the video that also serves as its timeline: drag along it to scrub. The
selected pane has an outline and gets the sound and keyboard: click a pane or
press Tab to switch. Space pauses or resumes, J and L step back or forward ten
seconds, F expands the pane. Esc restores its contact sheet during playback. Pressing
Esc again restores the two-pane view. VR video fills the
pane; drag to look around and scroll to zoom. If the lens looks wrong, use the
pane's **More** menu to set projection and eyes. Saved per-file corrections
also apply to mpv and Yazi previews.

Preferring a file records a vote. To permanently remove a file, hold its
**Delete** button in the pane header until the bar fills; releasing early
cancels. Undo restores the preceding ranking decision. File removal is permanent.

Stash collections group comparisons by flat or VR video. Open the session
menu to choose a tag by name or alias, or use **No tags**. A tagged pass
resumes separately, and its votes feed the overall ranking for that medium.
Open **Saved views** in the collection picker to name the current view or open a
flat or VR view saved on either client. A saved view carries the medium, filters,
and comparison order.
Each scene has one position in a pass. Compare shows the primary file if
it belongs to the current medium, then the largest eligible file if the
primary is outside it. Votes record the exact files you saw. **All files**
and **Needs review** are inspection views.

**Results** shows rankings, unjudged scenes, and history for the current
collection. Rankings show the overall position within the medium, position
in the collection, and how many decisions support the estimate. Rows explain
limited evidence and isolated comparison groups. Inspect the suggested pair
to connect groups, evaluate an unjudged item, or revisit a close ranking.
Open a file to play it, or choose
**Play ranked** to play the current list in order. **Back to results** keeps
your place in the list. History can open the files recorded in a comparison
and shows the estimate from before the vote when one was saved.

The Compare window title identifies the displayed left and right files. For
Stash it includes both file IDs. Open **Comment…** from a video's **More**
menu to save or edit a private comment. Comments follow the file across pairs,
filters, and restarts.

For a connected scene library, Compare prepares six timestamps for each file in
the active collection. The current pair and next contender have priority. The
readiness count shows how many full sheets are available. **Pause** suspends
background preparation while the displayed files remain available for preview.
**Resume** continues from the frames already saved. Preparation continues after
the window closes. **Retry** repeats failed previews when the media is available.

**Review copies** opens attached versions and possible fingerprint matches side
by side. A pane's version count opens review at that scene. Compare files at
corresponding moments, select the preferred primary, or keep both. Confirm a
suspected match to group its scenes, or dismiss it. Hold the Delete control on
the unwanted file to remove that copy. Copy review leaves preference votes
unchanged.
