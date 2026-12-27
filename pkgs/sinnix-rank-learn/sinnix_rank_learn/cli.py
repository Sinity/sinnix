"""The learning commands of `sinnix rank`."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from . import hypotheses, observed, represent, words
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
    titles = {
        "likely": "Likely to suit you",
        "unsure": "Worth asking about",
        "different": "Unlike anything you have judged"
        if found["personal"]
        else "A varied start",
        "favourites": "Your favourites so far",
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
        image = any(item.meta.get("image") for item in study.items.values())
        row = hypotheses.state(
            domain_dir,
            args.value,
            -1 if args.less else 1,
            study.data,
            "stated by hand",
            noun="picture" if image else "item",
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
    from .serve import question_for

    study = Study(args.domain, domain_dir)
    path = study.store.comparisons_path
    raw = (
        [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
        if path.exists()
        else []
    )
    for row in observed.export(args.domain, study.items, raw, question_for(domain_dir)):
        print(json.dumps(row, ensure_ascii=False))
    return 0


def cmd_vectors(args, domain_dir: Path) -> int:
    study = Study(args.domain, domain_dir)
    if args.jobs:
        jobs = represent.embedding_jobs(domain_dir, study.items)
        Path(args.jobs).write_text(json.dumps(jobs, indent=0))
        print(f"{len(jobs)} entries. Runs belong in {study.derived / 'vectors'}")
        return 0
    loaded = represent.load_vectors(study.derived / "vectors")
    for name, vectors in loaded.items():
        have = sum(
            represent.content_id(item) in vectors.rows for item in study.items.values()
        )
        phrases = represent.concept_phrases(domain_dir, study.items)
        known = sum(represent.slug(p) in vectors.rows for p in phrases)
        print(
            f"{name}: {have}/{len(study.items)} items, {known}/{len(phrases)} concepts"
        )
    if not loaded:
        print(f"no vectors in {study.derived / 'vectors'}")
    return 0


def cmd_serve(args, domain_dir: Path) -> int:
    from . import serve

    if args.question:
        (domain_dir / "domain.json").write_text(
            json.dumps({"question": args.question}) + "\n"
        )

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

    return serve.run(
        args.domain, domain_dir, args.host, args.port, opener if args.open else None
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
    serve.add_argument(
        "--question", help="what to ask about each pair; kept for the domain"
    )
    serve.add_argument(
        "--open", action="store_true", help="open the page with xdg-open"
    )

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

    command(
        "export", cmd_export, "recorded choices as records that name content, not paths"
    )

    vectors = command(
        "vectors", cmd_vectors, "coverage of embedding runs, or the job file for one"
    )
    vectors.add_argument(
        "--jobs", metavar="FILE", help="write the shared runner's lookup file"
    )


def dispatch(args: argparse.Namespace, domain_dir: Path) -> int:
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
