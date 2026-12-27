# Which design does the operator prefer?

For a design with several independent decisions (layout, order, wording,
density, defaults), ask with controlled variants instead of a list of finished
proposals. You name the dimensions and their levels in one file. The tool makes
variants that differ in one dimension, asks about the one whose answer is most
likely to change the choice, and stops when more answers would hardly change
it. Any domain works that can be shown as a web page, a picture or text. No
interface has to be written.

Use the four commands of the skill instead when the options are separate
things (names, plans, ideas) and not combinations of levels.

## Before you ask

1. **Build the default first**, good enough to be used if nobody ever answers,
   and write down why it is the default.
2. **Find the dimensions.** Look at the real task and content, not at style
   words. A dimension is one decision with two to four levels that somebody
   could sensibly want. Drop what you can settle from evidence, from a rule or
   from what the operator already said (search their earlier words). Levels
   should be clearly different, or the answer will be "no difference".
3. **Hold everything else equal.** The same content, the same data, the same
   quality of execution in every variant. A level with a bug or worse text
   answers another question.
4. **Word the question as a use**, not as taste: "In which would you rather
   find out why this was decided?" The words are stored exactly. Other words
   are another question with its own domain.

## The scenario

A scenario can contain a command, so read one from somebody else before you
`make` it. An imported scenario shows its answers and runs nothing until then.

[fixtures/notice/scenario.json](../fixtures/notice/scenario.json) is complete
and has nothing to do with web pages: the wording of a notice, made by a small
script.

| Key          | What it says                                                                            |
| ------------ | --------------------------------------------------------------------------------------- |
| `question`   | the exact words shown                                                                   |
| `context`    | what the choice is for, one line above the question                                     |
| `dimensions` | `name`, `what` differs in words the operator reads, `levels` with what each does        |
| `default`    | one level of every dimension; `because` gives the reason                                |
| `variant`    | how one is made: `address`, `command` (a list) or `files`, with `{dimension}` in braces |
| `use`        | the command or setting that would apply the choice; shown, never run                    |
| `pinned`     | levels that are not up for choice                                                       |
| `excluded`   | combinations that make no sense                                                         |
| `together`   | pairs of dimensions that may only matter together                                       |
| `sitting`    | questions before the operator is asked whether to go on (12)                            |

In a dimension, `within` limits it to certain levels of an earlier one,
`reuse` says how many later choices are likely to use the answer, and
`seconds` how long one look takes (20). In `variant`, `{levels}` stands for
all levels as `name=level&…`, and `width` is the width a page is meant for.
A scenario about a page that takes its look from the address needs one line:

```json
"variant": {"address": "http://127.0.0.1:8000/report?{levels}", "width": 1400}
```

[fixtures/polylogue-page/scenario.json](../fixtures/polylogue-page/scenario.json)
asks how an authored Polylogue page should be drawn. Copy it, put the name of a
real page where it says `PAGE` and use a page the operator wants to read
anyway. `polylogue PAGE read` and the page in the web reader work without it.

## Ask

```bash
sinnix rank scenario <domain> make scenario.json   # check it and make the first variants
sinnix rank serve <domain> --open                  # the operator compares on a page
sinnix rank scenario <domain>                      # the choice and what it rests on
```

Look at the variants yourself before you show them. On the page the operator
prefers one, sees no difference, wants neither, skips, undoes, says anything in
their own words, keeps a level, or builds and compares a combination of their
own. Tell them it is optional and that the default stands without it.

In a conversation, use `sinnix rank scenario <domain> next` where the skill
says `sinnix rank next`: it chooses by the effect on this choice, and answers
`"stop"` with a reason when nothing is worth asking. Show both files, ask the
question as worded, and record each answer with the `arm` as `next` returned
it:

```bash
sinnix rank record <domain> --set A,B --winner B --arm ARM \
    --question "the exact words" --said "their own words, if any"
```

In place of `--winner B`, `--tie` records no difference, `--kind neither` that
both are unwanted, and `--kind skip` that they did not want to answer. The
three mean different things to the tool.

## Afterwards

- Report the choice as `scenario <domain>` tells it, with what is unclear or
  was not asked. For a scenario this command and the reason it stopped count.
  `status` orders the variants that were shown as unrelated items, and its
  `evidence.settled` says nothing about the choice.
- Pass on how sure it is. "65% likely to be preferred" is a small lean and
  enough to choose by, since the choice can be taken back. It is not a firm
  preference. A level nobody was asked about is the default and no preference
  at all.
- Two "neither" about the same dimension mean that a level is missing. Design
  it, add it to the file and `make` again. Changed variants become new items;
  answers keep what they were about.
- What you think the answers mean goes into
  `sinnix rank interpret <domain> --about ID,ID --by MODEL --text …`. It is
  kept apart, can be replaced, and is marked when an answer is undone.
- Apply the choice only when asked to, in the setting that owns it, and say
  how to take it back. Never vary something the operator is using in order to
  observe them.
- Private pages stay private: variants are kept in the domain's folder on this
  machine. Do not copy them, or what the operator said, into tracked files.
