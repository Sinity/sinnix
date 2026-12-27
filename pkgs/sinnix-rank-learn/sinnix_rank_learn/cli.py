"""The learning commands of `sinnix rank`."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from rank_core import Store, portable
from rank_core.store import read_records

from . import criteria, hypotheses, observed, represent, settings, words
from .study import MIN_CHOICES, Study


def _print_findings(study: Study, report: dict) -> None:
    kinds = {
        "observed": "observed",
        "computed": "worked out by a model",
        "hypothesis": "not established",
    }
    for section in words.findings(report, study.standing(report)):
        print(f"\n{section['heading']} ({kinds[section['kind']]})")
        for line in section["lines"]:
            print(f"  {line['text']}")
            for name, label in (
                ("examples", "picked"),
                ("counterexamples", "but picked"),
            ):
                for case in line.get(name, [])[:2]:
                    picked, over = (
                        study.items.get(study.cited.get(case[key]))
                        for key in ("picked", "over")
                    )
                    if picked:
                        print(
                            f"    {label} {picked.label}"
                            + (f" over {over.label}" if over else "")
                        )


def cmd_explain(args, domain_dir: Path) -> int:
    study = Study(args.domain, domain_dir)
    report = study.report()
    path = study.save(report)
    if args.propose:
        report["hypotheses"] = (study.propose(report), study.tests())[1]
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    _print_findings(study, report)
    print(f"\nreport: {path}")
    return 0


def cmd_discover(args, domain_dir: Path) -> int:
    study = Study(args.domain, domain_dir)
    pools = {item.meta.get("pool") for item in study.items.values()}
    pool = None if args.all or "discovery" not in pools else "discovery"
    found = study.discover(study.fit(), args.count, pool)
    if args.json:
        print(json.dumps(found, indent=2, ensure_ascii=False))
        return 0
    if not found["personal"]:
        print(
            f"Not personal yet: {found['choices']} of at least {MIN_CHOICES} choices. "
            "These are picked to differ from each other."
        )
    more = study.settings.criterion
    titles = {
        "likely": "Likely to have most of it" if more else "Likely to suit you",
        "unsure": "Worth asking about",
        "different": "Unlike anything you have judged"
        if found["personal"]
        else "A varied start",
        "favourites": "Highest so far" if more else "Your favourites so far",
    }
    for name, cards in found["groups"].items():
        if cards:
            print(f"\n{titles[name]}")
        for card in cards:
            chance = (
                f"{card['chance_against_typical']:.0%} " if found["personal"] else ""
            )
            print(f"  {chance}{card['label']}")
            for key in ("image", "page"):
                if key in card:
                    print(f"      {card[key]}")
    return 0


def cmd_hypothesis(args, domain_dir: Path) -> int:
    study = Study(args.domain, domain_dir)
    if args.action == "add":
        if study.level(args.value) is None:
            names = study.properties[0]
            print(
                f"no property {args.value!r}. Known: {', '.join(names)}",
                file=sys.stderr,
            )
            return 2
        row = hypotheses.state(
            domain_dir,
            args.value,
            -1 if args.less else 1,
            study.data,
            "stated by hand",
            noun=study.noun,
        )
        print(f"{row['id']}  {row['statement']}")
        return 0
    if args.action == "retire":
        try:
            hypotheses.retire(domain_dir, args.value)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
    tests = study.tests()
    if args.json:
        print(json.dumps(tests, indent=2, ensure_ascii=False))
        return 0
    for row in tests:
        print(f"{row['id']}  {words.hypothesis_line(row)}")
    if not tests:
        print("no hypotheses")
    return 0


def cmd_export(args, domain_dir: Path) -> int:
    store = Store(domain_dir)
    if args.raw:
        rows = portable.lines(store)
    else:
        raw = list(read_records(store.comparisons_path))
        rows = observed.export(args.domain, store.load_items(), raw)
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    return 0


def cmd_transfer(args, root) -> int:
    from . import transfer

    named = []
    for text in args.domains:
        name, part = text, ""
        if ":" in text and not (root(text) / "items.jsonl").exists():
            name, _, part = text.rpartition(":")
        if not (root(name) / "items.jsonl").exists():
            print(f"domain {name!r} has no items", file=sys.stderr)
            return 1
        named.append((name, root(name), part))
    if len(set(named)) < 2:
        print("transfer needs two domains or two inputs", file=sys.stderr)
        return 2
    try:
        report = transfer.report(named, args.vectors)
    except transfer.NotComparable as error:
        print(error, file=sys.stderr)
        return 1
    path = transfer.save(report, named[0][1])
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    for section in words.transfer(report):
        print(f"\n{section['heading']}")
        for line in section["lines"]:
            print(f"  {line}")
    print(f"\nreport: {path}")
    return 0


def cmd_vectors(args, domain_dir: Path) -> int:
    study = Study(args.domain, domain_dir)
    if args.jobs:
        jobs = represent.embedding_jobs(study.items, study.phrases)
        Path(args.jobs).write_text(json.dumps(jobs, indent=0))
        print(f"{len(jobs)} entries. Runs belong in {study.derived / 'vectors'}")
        return 0
    loaded = represent.load_vectors(study.derived / "vectors")
    for name, vectors in loaded.items():
        have = sum(
            any(i in vectors.rows for ids in parts.values() for i in ids)
            for parts in map(represent.fragments, study.items.values())
        )
        known = sum(represent.slug(p) in vectors.rows for p in study.phrases)
        print(
            f"{name}: {have}/{len(study.items)} items, "
            f"{known}/{len(study.phrases)} phrases"
        )
    if not loaded:
        print(f"no vectors in {study.derived / 'vectors'}")
    return 0


def cmd_scenario(args, domain_dir: Path) -> int:
    """Keep a scenario, say what to ask next, or how the choice stands."""
    import random

    from . import decide, scenario

    if args.action == "make":
        if not args.file:
            print("scenario make needs the scenario's file", file=sys.stderr)
            return 2
        kept = scenario.keep(domain_dir, Path(args.file))
        variants = scenario.Variants(domain_dir)
        belief = decide.Belief(kept, [], kept.combinations())
        first = [belief.default, *(c for pair in belief.contrasts() for c in pair)]
        made = {
            item.id: item
            for item in (variants.get(kept, c, again=True) for c in _once(first))
        }
        report = {
            "domain": args.domain,
            "question": kept.question,
            "combinations": len(belief.combinations),
            "made": list(made),
            "notes": variants.notes,
        }
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0
        print(
            f"{args.domain}: {len(belief.combinations)} combinations, "
            f"{len(made)} made for the first questions"
        )
        for note in variants.notes:
            print(f"  {note}")
        print(f"ask on a page: sinnix rank serve {args.domain} --open")
        return 0

    if not scenario.exists(domain_dir) and args.action == "next":
        print(f"{args.domain} has no scenario: `scenario make`", file=sys.stderr)
        return 1
    kept, variants = scenario.load(domain_dir), scenario.Variants(domain_dir)
    comparisons = Store(domain_dir).load_comparisons()
    belief = decide.Belief(
        kept, decide.read(kept, comparisons, variants.items), kept.combinations()
    )
    if args.action == "next":
        question = belief.next(random.Random())
        if "set" in question:
            items = [variants.get(kept, c) for c in question["set"]]
            question["set"] = [
                {"id": item.id, "levels": c, "file": str(variants.path(item.id))}
                for item, c in zip(items, question["set"], strict=True)
            ]
        print(
            json.dumps(
                {"question": kept.question, "context": kept.context} | question,
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    result = belief.result()
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    if not result["choice"]:
        print("no answers about levels, and no scenario that states a default")
        return 0
    told = ", ".join(f"{k} {v}" for k, v in result["choice"].items())
    print(f"{'the default' if result['is_default'] else 'the choice'}: {told}")
    if result["is_default"] and not result["answers_used"]:
        print(f"no answers yet. {kept.because}".strip())
    for row in result["dimensions"]:
        print(f"  {row['name']}: {row['told']}")
    if result["answers_not_used"]:
        left = ", ".join(f"{n} {why}" for why, n in result["answers_not_used"].items())
        print(f"not counted for the choice: {left}")
    if result["use"]:
        print(f"to use it: {result['use']}")
    return 0


def _once(rows: list[dict]) -> list[dict]:
    return [row for i, row in enumerate(rows) if row not in rows[:i]]


def cmd_serve(args, domain_dir: Path) -> int:
    from . import scenario, serve, workbench

    place = criteria.Place.beside(args.domain, domain_dir)
    if args.question and args.question != settings.load(domain_dir).question:
        if Store(domain_dir).load_comparisons():
            print(
                f"{args.domain} has answers to another question, and they would be "
                "read as answers to this one. To ask beside it: --criterion",
                file=sys.stderr,
            )
            return 2
        path = domain_dir / "domain.json"
        kept = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps(kept | {"question": args.question}) + "\n")

    def opener(url):
        try:
            subprocess.Popen(
                ["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except OSError as exc:
            print(
                f"could not open a browser ({exc}); the URL above still works",
                file=sys.stderr,
            )

    domain, also = args.domain, None
    if args.criterion is not None:
        try:
            folder = place.prepare(args.criterion)
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
        also = {place.of.name: (place.domain.rpartition("/")[0], place.of)}
        domain, domain_dir = place.name(folder), folder
    if scenario.exists(domain_dir):
        return workbench.run(
            domain, domain_dir, args.host, args.port, opener if args.open else None
        )
    return serve.run(
        domain,
        domain_dir,
        args.host,
        args.port,
        opener if args.open else None,
        also=also,
        place=place,
    )


def add_commands(sub: argparse._SubParsersAction) -> None:
    def command(name, func, text):
        parser = sub.add_parser(name, help=text, description=text)
        parser.add_argument("domain")
        parser.set_defaults(learn=func)
        return parser

    serve = command(
        "serve", cmd_serve, "compare, discover and read findings on a local page"
    )
    serve.add_argument("--host", default="127.0.0.1")
    # Ephemeral by default: a foreground process must not claim a port that
    # flake/data/ports.nix arbitrates.
    serve.add_argument("--port", type=int, default=0)
    asking = serve.add_mutually_exclusive_group()
    asking.add_argument(
        "--question",
        help="what to ask about each pair; kept for the domain, before any answers",
    )
    asking.add_argument(
        "--criterion",
        metavar="WORDS",
        help="ask about these items by anything else, such as 'originality of the "
        "idea'; kept apart from other answers",
    )
    serve.add_argument(
        "--open", action="store_true", help="open the page with xdg-open"
    )

    design = command(
        "scenario",
        cmd_scenario,
        "a design question as controlled variants: keep it, ask, read the choice",
    )
    design.add_argument(
        "action", nargs="?", choices=["result", "make", "next"], default="result"
    )
    design.add_argument("file", nargs="?", help="for `make`: the scenario as JSON")
    design.add_argument("--json", action="store_true")

    explain = command(
        "explain",
        cmd_explain,
        "what the choices show, what a model predicts, and guesses",
    )
    explain.add_argument(
        "--propose", action="store_true", help="state new guesses to be tested"
    )
    explain.add_argument("--json", action="store_true")

    discover = command(
        "discover", cmd_discover, "unjudged items: likely, unsure and different"
    )
    discover.add_argument("-n", "--count", type=int, default=12)
    discover.add_argument(
        "--all", action="store_true", help="not only the discovery pool"
    )
    discover.add_argument("--json", action="store_true")

    guess = command(
        "hypothesis", cmd_hypothesis, "state, list or withdraw a guess to be tested"
    )
    guess.add_argument("action", choices=["list", "add", "retire"])
    guess.add_argument(
        "value", nargs="?", help="the property to add, or the id to retire"
    )
    guess.add_argument(
        "--less", action="store_true", help="less of the property is preferred"
    )
    guess.add_argument("--json", action="store_true")

    out = command(
        "export", cmd_export, "recorded choices as records that name content, not paths"
    )
    out.add_argument(
        "--raw",
        action="store_true",
        help="everything recorded, with what was shown, for `import`",
    )

    text = "whether the taste in one domain helps to predict another, each way"
    carry = sub.add_parser("transfer", help=text, description=text)
    carry.add_argument(
        "domains", nargs="+", metavar="DOMAIN[:INPUT]", help="two or more"
    )
    carry.add_argument("--vectors", metavar="MODEL", help="the vector model to use")
    carry.add_argument("--json", action="store_true")
    carry.set_defaults(learn=cmd_transfer)

    vectors = command(
        "vectors", cmd_vectors, "coverage of embedding runs, or the job file for one"
    )
    vectors.add_argument(
        "--jobs", metavar="FILE", help="write the shared runner's lookup file"
    )


def dispatch(args: argparse.Namespace, root: Callable[[str], Path]) -> int:
    """Run a command; `root` gives the directory of a domain by name."""
    if args.command == "transfer":
        return cmd_transfer(args, root)
    domain_dir = root(args.domain)
    if args.command == "scenario":
        try:
            return args.learn(args, domain_dir)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(error, file=sys.stderr)
            return 1
    if not (domain_dir / "items.jsonl").exists():
        print(
            f"domain {args.domain!r} has no items -- `sinnix rank add {args.domain} --items ...`",
            file=sys.stderr,
        )
        return 1
    if args.command == "hypothesis" and args.action != "list" and not args.value:
        print(f"hypothesis {args.action} needs a value", file=sys.stderr)
        return 2
    return args.learn(args, domain_dir)
