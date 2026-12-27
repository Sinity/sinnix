"""A report in plain sentences, each marked observed, computed or hypothesis."""

from __future__ import annotations


def percent(share: float) -> str:
    return f"{100 * share:.0f}%"


def _between(interval) -> str:
    return f"{percent(interval[0])} to {percent(interval[1])}"


def _observed(o: dict) -> list[dict]:
    lines = [
        f"You answered {o['choices']} questions "
        + (
            f"in {o['sessions']} sitting{'' if o['sessions'] == 1 else 's'} "
            if o["sessions"]
            else ""
        )
        + f"about {o['items_seen']} items: "
        f"{o['ties']} tie{'' if o['ties'] == 1 else 's'}, {o['skipped']} skipped."
    ]
    if n := o.get("neither"):
        lines.append(
            f"{n} time{'' if n == 1 else 's'} you wanted neither. That says nothing "
            "about which of the two is better, and the model does not use it."
        )
    if n := o.get("said"):
        lines.append(
            f"You added your own words {n} time{'' if n == 1 else 's'}. They are kept "
            "as they are, and the model does not read them."
        )
    if len(o.get("questions", [])) > 1:
        lines.append(
            f"The answers are to {len(o['questions'])} different wordings of the "
            "question and are read as one: "
            + "; ".join(f'"{q}"' for q in o["questions"][:5])
            + "."
        )
    if n := len(o.get("changed_since", [])):
        lines.append(
            f"{n} answer{' is' if n == 1 else 's are'} about an item whose content "
            "has changed since. The model reads them as if it had not."
        )
    if o.get("not_known"):
        lines.append(
            f"{o['not_known']} item{' is' if o['not_known'] == 1 else 's are'} set aside "
            f"because you do not know {'it' if o['not_known'] == 1 else 'them'}. "
            "That does not count as an answer."
        )
    if o["repeats"]:
        text = f"Asked the same question again, you gave the same answer {o['same_answer']} of {o['repeats']} times."
        if "best_possible_accuracy" in o:
            text += (
                f" At that consistency no model can match more than about "
                f"{percent(o['best_possible_accuracy'])} of your answers."
            )
        lines.append(text)
    if o["sided_choices"] >= 30:
        low, high = o["left_share_interval"]
        text = (
            f"You picked the left item {o['left_picks']} of {o['sided_choices']} times"
        )
        lines.append(
            text
            + (
                ", more or less evenly."
                if low <= 0.5 <= high
                else ", which is a pull to one side. The model allows for it."
            )
        )
    return [{"text": t} for t in lines]


TITLES = {
    "features": "The named features",
    "measured picture": "The measured look of the pictures",
    "controls only": "The controls alone",
    "everything": "All inputs together",
}


def _title(name: str) -> str:
    if name.startswith("control: "):
        return f"The control “{name.removeprefix('control: ')}”"
    return TITLES.get(name, f"The model on {name}")


def _skill(name: str, row: dict) -> str:
    name = _title(name)
    score = row["random_questions"]
    if row["verdict"] == "too few choices":
        return f"{name}: too few random questions so far ({score['choices']} of 30)."
    right = (
        f"{score['right']} of {score['of_decided']} right on families it had not seen "
        f"({_between(score['accuracy_interval'])})"
    )
    over = {
        "first is better": " It says more than the controls alone.",
        "second is better": " The controls alone do better.",
        "not separated": " It cannot be told apart from the controls alone yet.",
    }.get(row.get("over_controls", {}).get("reading"), "")
    return f"{name}: {right}. {row['verdict'].capitalize()}.{over}"


def _computed(c: dict) -> list[dict]:
    if c["status"] == "too few choices":
        return [
            {
                "text": f"Nothing yet. {c['have']} of at least {c['need']} answers are in."
            }
        ]
    lines = []
    if c["status"] != "evaluated":
        lines.append(
            {
                "text": f"The items form only {c['have']} separate families. Holding some out to "
                f"test a model takes {c['need']}, so its skill is not known."
            }
        )
    for name, row in c.get("models", {}).items():
        if not name.startswith("all but "):
            lines.append({"text": _skill(name, row)})
    lines += _reach(c) + _inputs(c.get("inputs", {}))
    for name, row in c.get("vectors_against_features", {}).items():
        name = _title(name)
        reading = {
            "first is better": f"{name} predicts better than the named features",
            "second is better": f"The named features predict better than {name}",
            "not separated": f"{name} and the named features cannot be told apart yet",
        }.get(row["reading"])
        if reading:
            lines.append(
                {
                    "text": f"{reading} ({row['bits']:+.3f} bits a question, "
                    f"{row['interval'][0]:+.3f} to {row['interval'][1]:+.3f})."
                }
            )
    points = c.get("learning_curve", {}).get("points", [])
    if len(points) > 1:
        steps = ", ".join(
            f"{p['trained_on']}: {percent(p['accuracy'])}" for p in points
        )
        lines.append(
            {
                "text": f"Right on unseen families, by number of answers learned from: {steps}."
            }
        )
    return lines


def _reach(c: dict) -> list[dict]:
    """How far the learned part carries: known items, new ones, new makers."""
    lines = []
    for by, row in c.get("also_held_out", {}).items():
        kind = {"creator": "maker"}.get(by, by)
        if "models" not in row:
            lines.append(
                {
                    "text": f"There are only {row['groups']} {kind}s, too few to hold out."
                }
            )
        for name, model in row.get("models", {}).items():
            text = _skill(name, model)
            text = text.replace(
                "on families it had not seen", f"on {kind}s it had not seen"
            )
            lines.append({"text": f"With every {kind} held out whole. {text}"})
    known = c.get("known_items", {})
    alone, both = known.get("item_alone", {}), known.get("with_shared", {})
    if min(alone.get("choices", 0), both.get("choices", 0)) >= 30:
        lines.append(
            {
                "text": "Between items you have judged before, their own record gets "
                f"{alone['right']} of {alone['of_decided']} right, and "
                f"{both['right']} of {both['of_decided']} together with what items "
                "share. Only the shared part says anything about new items."
            }
        )
    return lines


def _inputs(inputs: dict) -> list[dict]:
    """What each input adds, and what cannot be known for want of it."""
    lines = []
    for name, row in inputs.items():
        have = f"{_title(name)}: {row['items_with_it']} items have it"
        adds = row["adds"]
        if adds is None or adds["reading"] == "too few choices":
            count = adds["choices"] if adds else 0
            text = (
                f"{have}. Only {count} random questions were about two such items, "
                "too few to say what it adds."
            )
        else:
            low, high = adds["interval"]
            reading = {
                "first is better": "It adds something the others lack",
                "second is better": "It makes the prediction worse",
                "not separated": "It cannot be told apart from adding nothing",
            }[adds["reading"]]
            text = (
                f"{have}. {reading} ({adds['bits']:+.3f} bits a question, "
                f"{low:+.3f} to {high:+.3f}, on {adds['choices']} questions)."
            )
        lines.append({"text": text})
    return lines


def _held_out(row: dict) -> str:
    seen = row.get("on_unseen")
    if not seen or not seen["choices"]:
        return ""
    return (
        f" In families set aside while it was found, picks went the same way "
        f"{seen['as_predicted']} of {seen['choices']} times ({_between(seen['share_interval'])})."
    )


def _prompts(checks: dict) -> list[dict]:
    """Which contrasts were not used, and why."""
    odd = [n for n, c in checks.items() if c["agreement"] <= c["needed"]]
    off = [n for n, c in checks.items() if not c["used"] and n not in odd]
    lines = []
    if odd:
        lines.append(
            f"Not used, because different wordings put the items in different orders: "
            f"{', '.join(odd)}."
        )
    for name in off:
        m = checks[name]["measured"]
        lines.append(
            f"Not used, because it does not follow the measured {m['feature']}: {name}."
        )
    return [{"text": t} for t in lines]


def _properties(c: dict) -> list[dict]:
    lines, unclear = [], []
    for row in c.get("properties", []):
        counted = row["counted"]
        if not row["clear"]:
            unclear.append(
                f"{'more' if row['weight'] > 0 else 'less'} “{row['property']}”"
            )
            continue
        lines.append(
            {
                "text": f"{'More' if row['weight'] > 0 else 'Less'} “{row['property']}”: picked "
                f"{counted['in_that_direction']} of {counted['clear_differences']} times when two "
                f"items clearly differed in it ({_between(counted['share_interval'])}).{_held_out(row)}",
                "examples": counted["examples"],
                "counterexamples": counted["counterexamples"],
            }
        )
    if c.get("properties") and c.get("properties_alone", {}).get("of_decided"):
        alone = c["properties_alone"]
        lines.append(
            {
                "text": f"The properties the model leans on alone get {alone['right']} of {alone['of_decided']} "
                f"answers right on unseen families, all kinds of question counted."
            }
        )
    if unclear:
        lines.append(
            {
                "text": f"The model also leans on {', '.join(unclear)}. "
                "So far that could be luck."
            }
        )
    if lines:
        lines += _prompts(c.get("prompts", {}))
    missed = c.get("missed", {})
    for row in missed.get("properties", []):
        lines.append(
            {
                "text": f"The model's mistakes lean towards {'more' if row['direction'] > 0 else 'less'} "
                f"“{row['property']}” than it expects."
            }
        )
    if missed.get("surprises"):
        lines.append(
            {
                "text": "Choices the model least expected:",
                "examples": missed["surprises"][:4],
            }
        )
    return lines


READINGS = {
    "helps": "The other answers help here.",
    "hurts": "The other answers make the prediction worse, even with the model free to ignore them.",
    "different taste": "Treating both as one makes the prediction worse. Weighed by how alike "
    "they seem, the other answers have not been shown to help either.",
    "no better than a shuffled source": "The gain is no larger than with a shuffled source, so it "
    "says nothing about something the two share.",
    "not separated": "Whether the other answers help cannot be told yet.",
}


def transfer(report: dict) -> list[dict]:
    """The result of `sinnix rank transfer`, one section per direction."""
    out = []
    for way in report["ways"]:
        section = {
            "heading": f"{' and '.join(way['from'])} to {way['to']}",
            "lines": [],
        }
        out.append(section)
        say = section["lines"].append
        if way["status"] != "evaluated":
            say("Too little to say. There are " + "; ".join(way["missing"]) + ".")
            continue
        names = {
            "alone": "its own answers",
            "source_only": "only the other answers",
            "one_taste": "both as one",
            "together": "both, as alike as they turn out to be",
        }
        gains = "; ".join(
            f"{names[n]} {m['bits_saved']:+.3f} ({m['right']} of {m['of_decided']} right)"
            for n, m in way["models"].items()
        )
        alike, against = way["alike"], way["together_against"]["alone"]
        low, high = alike["interval"]
        say(f"{READINGS[way['reading']]}")
        say(
            f"With the other answers it saves {against['bits']:+.3f} bits a question more "
            f"({against['interval'][0]:+.3f} to {against['interval'][1]:+.3f}), "
            f"on {against['choices']} random questions about unseen items."
        )
        say(f"Bits saved a question, where guessing saves 0: {gains}.")
        say(
            f"How alike the two are in what the answers follow, from -1 (opposite) to 1 (the same): "
            f"{alike['estimate']:+.2f} ({low:+.2f} to {high:+.2f})."
        )
        if points := way.get("learning_curve"):
            steps = ", ".join(
                f"{p['trained_on']}: {p['alone']:+.2f} and {p['together']:+.2f}"
                for p in points
            )
            say(
                f"Bits saved by its own answers so far, without and with the others: {steps}."
            )
    told = {n: r for n, r in report["properties"].items() if r["reading"] != "unclear"}
    if told:
        lines = []
        for name, row in told.items():
            steps = ", ".join(
                f"{d} {v['worth_per_step']:+.2f}" for d, v in row["domains"].items()
            )
            lines.append(f"{row['reading'].capitalize()}: {name} ({steps}).")
        out.append({"heading": "The same properties in each domain", "lines": lines})
    return out


def hypothesis_line(row: dict) -> str:
    source = f"Made from {row['made_from_choices']} earlier choices, none of which count here."
    if row["retired"]:
        return f"{row['statement']} Withdrawn."
    if row["status"] == "property not available":
        return f"{row['statement']} It cannot be tested: that property is no longer measured."
    if row["status"] == "being tested":
        return f"{row['statement']} {row['answers']} of {row['planned']} test questions answered. {source}"
    result = f"{row['for']} for, {row['against']} against, {row['ties']} ties"
    ending = {
        "held up": "It held up. That shows a pattern in what you pick, not the reason for it.",
        "contradicted": "You tend to pick the other one.",
        "undecided": "That does not settle it.",
    }[row["status"]]
    return f"{row['statement']} {result}. {ending} {source}"


def findings(report: dict, standing: dict | None = None) -> list[dict]:
    """Sections in reading order: heading, kind and lines with their cases."""
    computed = report["computed"]
    out = [
        {
            "heading": "What you did",
            "kind": "observed",
            "lines": _observed(report["observed"]),
        },
        {
            "heading": "What a model can predict",
            "kind": "computed",
            "lines": _computed(computed),
        },
    ]
    if properties := _properties(computed):
        out.append(
            {
                "heading": "What your choices have in common",
                "kind": "computed",
                "lines": properties,
            }
        )
    tests = report["hypotheses"]
    out.append(
        {
            "heading": "Guesses about you",
            "kind": "hypothesis",
            "lines": [{"text": hypothesis_line(row)} for row in tests]
            or [
                {
                    "text": "None stated yet. They need enough answers to come from, and new answers to be tested on."
                }
            ],
        }
    )
    if standing and standing["stale"]:
        reasons = [
            f"{standing['undone_choices_used']} choices it used were undone"
        ] * bool(standing["undone_choices_used"])
        reasons += ["the items changed"] * standing["items_changed"]
        reasons += ["the method changed"] * standing["recipe_changed"]
        out.insert(
            0,
            {
                "heading": "Out of date",
                "kind": "computed",
                "lines": [
                    {"text": f"This was worked out before {' and '.join(reasons)}."}
                ],
            },
        )
    elif standing and standing["newer_choices"]:
        out[1]["lines"].insert(
            0,
            {
                "text": f"{standing['newer_choices']} newer answers are not included yet."
            },
        )
    return out
