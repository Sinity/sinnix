"""A playlist as a preference domain: read it, compare its videos, see what an
order would change, and rearrange it when the owner says so.

Reading needs no account. Only `apply` changes anything on YouTube. It needs
the owner's login, a terminal and a typed confirmation.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sinnix_lib.atomic import atomic_publish

from . import exposure, inventory, library, matching, preview, reorder, roster, windows
from .home import QUESTIONS, Home, known_homes, playlist_id
from .login import Login, LoginNeeded
from .youtube import DAILY, Api, ApiError, Uncertain

#: Reading the pages of this many new videos is quick enough to do unasked.
A_FEW = 15


class Problem(Exception):
    """Something the person can act on; printed without a traceback."""


def say(text: str = "") -> None:
    print(text, flush=True)


def some(count: int, noun: str) -> str:
    many = noun[:-1] + "ies" if noun == "entry" else noun + "s"
    return f"{count} {noun if count == 1 else many}"


# Reading.
def cmd_setup(home: Home, args) -> int:
    given = {
        "playlist": playlist_id(args.playlist) if args.playlist else None,
        "client_file": str(Path(args.client_file).resolve())
        if args.client_file
        else None,
        "library": [str(Path(p).resolve()) for p in args.library] or None,
    }
    if not home.exists and not given["playlist"]:
        raise Problem("name the playlist: its ID or its address")
    home.configure(**given)
    say(f"{home.name} is set up in {home.path}\nNext: sinnix-playlist refresh")
    return 0


def login_of(home: Home) -> Login:
    client = home.config.get("client_file")
    if not client:
        raise Problem(
            "no OAuth client file is set. In a Google Cloud project with the "
            "YouTube Data API: create an OAuth client of the type Desktop app, "
            "download its file, then sinnix-playlist setup --client-file FILE"
        )
    return Login(Path(client), home.token_file)


def api_of(home: Home) -> Api:
    base = os.environ.get("SINNIX_PLAYLIST_API")
    more = {"base": base} if base else {}
    return Api(login_of(home).access, home.book.spend, **more)


def entries_now(home: Home, public: bool) -> tuple[list[dict], str]:
    if home.token_file.is_file() and not public:
        try:
            listed = reorder.read(api_of(home), home.playlist)
            return inventory.from_api(listed), "api"
        except (LoginNeeded, Uncertain, ApiError) as error:
            say(f"Read without the login, because: {error}")
    return inventory.read_page(home.playlist), "page"


def cmd_refresh(home: Home, args) -> int:
    stock = home.inventory
    entries, source = entries_now(home, args.public)
    if not entries:
        raise Problem("the playlist came back empty; the last reading is kept")
    first = stock.latest() is None
    found = stock.add(entries, source)
    say(f"{some(len(entries), 'entry')}, read from the {source}")
    if not first:
        for kind, rows in found.items():
            for row in rows[:20]:
                say(f"  {kind}: {row['title'] or row['video']} ({row['state']})")
            if len(rows) > 20:
                say(f"  {kind}: and {len(rows) - 20} more")
        if not any(found.values()):
            say("  nothing changed")
    videos = [r["video"] for r in entries if r["state"] == "ok"]
    missing = [v for v in dict.fromkeys(videos) if not stock.picture(v)]

    def picture(video):
        try:
            return stock.fetch_picture(video) is not None
        except OSError:
            return False

    with ThreadPoolExecutor(6) as pool:
        failed = list(pool.map(picture, missing)).count(False)
    if missing:
        say(f"{some(len(missing) - failed, 'thumbnail')} fetched, {failed} failed")
    lacking = stock.lacking()
    if lacking and (args.details or len(lacking) <= A_FEW):
        say(f"Reading the public pages of {some(len(lacking), 'video')}, slowly")
        done = 0
        for video, facts in inventory.read_details(lacking):
            stock.learn(video, "page", facts)
            done += 1
            if done % 25 == 0:
                say(f"  {done} of {len(lacking)}")
        say(f"  {done} read, {len(lacking) - done} not available")
    elif lacking:
        say(
            f"{some(len(lacking), 'video')} without year and tags yet: "
            "sinnix-playlist refresh --details reads them"
        )
    if roots := home.config.get("library"):
        files = library.find([Path(p) for p in roots], stock.videos())
        home.configure(files=files)
        say(f"{some(len(files), 'video')} found among your own files")
    say(f"{some(roster.update(home), 'item')} new or changed")
    return 0


def cmd_windows(home: Home, args) -> int:
    files = home.config.get("files", {})
    if not files:
        raise Problem("no own files are known: setup --library DIR, then refresh")
    failed = 0
    for n, (_, row) in enumerate(
        windows.cut_all(files, home.inventory.videos(), home.windows), 1
    ):
        if isinstance(row, Exception):
            failed += 1
            say(f"  {row}")
        elif n % 5 == 0:
            say(f"  {n} of {len(files)}")
    say(
        f"{some(len(files) - failed, 'video')} cut into aligned windows, {failed} failed"
    )
    say(f"{some(roster.update(home), 'item')} new or changed")
    return 0


def cmd_vectors(home: Home, args) -> int:
    count = roster.write_jobs(home, Path(args.jobs))
    say(
        f"{count} entries for the embedding runner in {args.jobs}\n"
        f"Its runs belong in {home.vectors}"
    )
    return 0


def cmd_matching(home: Home, args) -> int:
    from rank_core import Store
    from sinnix_rank_learn import represent

    items = Store(home.domain("replay")).load_items()
    parts = {i: item.meta.get("fragments", {}) for i, item in items.items()}
    loaded = represent.load_vectors(home.vectors)
    if not loaded:
        raise Problem(f"no vectors in {home.vectors} yet")
    out = {}
    for name, vectors in loaded.items():
        across = matching.between_videos(parts, vectors)
        within = matching.within_videos(parts, vectors)
        out[name] = {"between_videos": across, "within_videos": within}
        if not args.json:
            say("\n".join(matching.lines(name, across, within)))
    if args.json:
        say(json.dumps(out, indent=1))
    return 0


def cmd_exposure(home: Home, args) -> int:
    base = Path(args.browser).expanduser()
    if not base.is_file():
        raise Problem(f"no browser log at {base}")
    found = exposure.report(
        home.inventory.entries(),
        home.inventory.videos(),
        exposure.tabs(base),
        exposure.playing(exposure.player_rows(Path(args.player))),
        exposure.in_use(base),
    )
    text = json.dumps(found, indent=1, ensure_ascii=False)
    atomic_publish(home.exposure_file, text.encode(), fsync=False, mode=0o600)
    roster.update(home)
    if args.json:
        say(text)
        return 0
    for line in exposure.lines(found):
        say(line)
    rows = found["by_video"]
    most = sorted(rows, key=lambda v: -rows[v]["seconds"])[: args.count]
    known = home.inventory.videos()
    for video in most:
        row = rows[video]
        if row["seconds"]:
            say(
                f"  {row['seconds'] / 3600:5.1f} h, {row['certain_seconds'] / 3600:5.1f} "
                f"certain, on {some(row['days'], 'day')}: {known[video]['title']}"
            )
    say(f"Everything, per video: {home.exposure_file}")
    return 0


# Preferring.
def cmd_compare(home: Home, args) -> int:
    from sinnix_rank_learn import serve

    if args.criterion is not None:
        home.criteria.prepare(args.criterion)
    name, folder, _ = home.asked(args.question, args.criterion)
    also = {
        q: (f"{home.name}/{q}", home.domain(q))
        for q in QUESTIONS
        if home.domain(q) != folder
    }

    def opener(url):
        subprocess.Popen(
            ["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    return serve.run(
        name,
        folder,
        "127.0.0.1",
        args.port,
        opener if args.open else None,
        also=also,
        place=home.criteria,
    )


def judged(home: Home, args):
    """The model behind an order, or why there is none yet, and the question."""
    from sinnix_rank_learn.study import MIN_CHOICES, Study

    name, folder, words = home.asked(args.question, args.criterion)
    # Looking at an order nobody was asked about yet makes no folder for it.
    study = Study(name, folder if folder.is_dir() else home.domain("replay"))
    answers = study.answers if folder.is_dir() else 0
    if answers < MIN_CHOICES:
        return (
            study,
            None,
            (
                f"{answers} of at least {MIN_CHOICES} answers to "
                f'"{words}" are in, so there is no order to propose. '
                "This is the playlist as it is."
            ),
            words,
        )
    return study, study.fit(), "", words


def cost_line(cost: dict, entries: int) -> str:
    if not cost["moves"]:
        return "Nothing would move."
    what = f"{some(cost['moves'], 'move')} for {entries} entries, about"
    if cost["days"] <= 1:
        return f"{what} {cost['units']:,} of a day's {DAILY:,} quota units."
    return (
        f"{what} {cost['units']:,} quota units. A day has {DAILY:,}, "
        f"so this takes {cost['days']} days."
    )


def cmd_orders(home: Home, args) -> int:
    from . import orders

    rows, videos = home.inventory.entries(), home.inventory.videos()
    if not rows:
        raise Problem("the playlist was not read yet: sinnix-playlist refresh")
    study, model, why, words = judged(home, args)
    made, out = [], []
    for kind in orders.KINDS if model else ():
        order = orders.arrange(rows, model, kind, videos, roster.exposures(home))
        cost = orders.cost(rows, order)
        made.append((order, cost_line(cost, len(rows))))
        out.append({"order": kind} | cost | orders.quality(order, model, videos))
    tested = orders.tested(study) if model else None
    path = preview.write(
        home.path / "preview.html", rows, made, why, home.inventory.picture, words
    )
    if args.json:
        say(json.dumps({"why": why, "orders": out, "tested": tested}, indent=1))
        return 0
    if why:
        say(why)
    for row in out:
        say(
            f"{row['order']:8} {some(row['moves'], 'move'):>10}, {some(row['tiers'], 'tier')}, "
            f"{some(row['same_maker_in_a_row'], 'neighbour')} by one maker, model expects "
            f"{row['expected_right']:.0%} of pairs in the right order"
        )
    if tested:
        n = tested["answers"]
        said = tested["tiers_right"] + tested["tiers_wrong"]
        say(
            f"On {n} random questions left out of the fit: strict {tested['strict_right']} "
            f"right; tiers {tested['tiers_right']} right of {said} where they say anything"
        )
    elif model:
        say("Too few random questions so far to test an order on answers left out.")
    say(f"Side by side: {path.as_uri()}")
    if args.open:
        subprocess.Popen(
            ["xdg-open", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return 0


# Rearranging.
def show_plan(home: Home, plan: reorder.Plan, full: bool) -> None:
    done = home.book.done(plan.id)
    left = len(plan.moves) - done
    say(f"plan {plan.id}: {plan.why}")
    say(
        f"  {some(len(plan.order), 'entry')}, "
        f"{some(len(plan.moves), 'move')}, {done} done; "
        f"{plan.units(done):,} quota units for the rest, "
        f"{home.book.spent():,} of {DAILY:,} used by this tool today"
    )
    shown = plan.moves if full else plan.moves[:15]
    for n, move in enumerate(shown):
        entry = plan.entries[move.entry]
        mark = "done" if n < done else "    "
        say(f"  {mark} {move.origin + 1:4} -> {move.to + 1:4}  {entry['title']}")
    if len(plan.moves) > len(shown):
        say(f"  and {len(plan.moves) - len(shown)} more: show {plan.id} --all")
    if left:
        say(
            f"Nothing has been sent by this. To carry it out: sinnix-playlist apply {plan.id}"
        )


def cmd_plan(home: Home, args) -> int:
    from . import orders

    _, model, why, words = judged(home, args)
    if not model:
        raise Problem(why)
    listed = reorder.read(api_of(home), home.playlist)
    rows = inventory.from_api(listed)
    home.inventory.add(rows, "api")
    order = orders.arrange(
        rows, model, args.order, home.inventory.videos(), roster.exposures(home)
    )
    entry = {r["name"]: r["id"] for r in rows}
    plan = reorder.make(
        home.playlist,
        listed,
        [entry[name] for name in order.entries],
        f'{args.order} order by "{words}"',
    )
    if not plan.moves:
        say("The playlist is in this order already.")
        return 0
    home.book.save(plan)
    show_plan(home, plan, args.all)
    return 0


def cmd_show(home: Home, args) -> int:
    show_plan(home, home.book.load(args.plan), args.all)
    return 0


def confirmed(question: str, answer: str) -> bool:
    return input(f'{question}\nType "{answer}" to go on: ').strip() == answer


def cmd_apply(home: Home, args) -> int:
    plan, api = home.book.load(args.plan), api_of(home)
    if plan.playlist != home.playlist:
        raise Problem("this plan was made for another playlist")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise Problem(
            "this changes the playlist, so it must be confirmed in a terminal"
        )

    def progress(done, total, text):
        say(f"  {done:4} of {total}  {text}")

    runner = reorder.Runner(plan, api, home.book, budget=args.units, say=progress)
    try:
        with runner.alone():
            runner.afford()
            about = api.playlist(home.playlist)
            if not about or about["snippet"]["channelId"] not in api.my_channels():
                raise Problem("the account that logged in does not own this playlist")
            # The journal can be behind: the plan may have been undone since.
            left = runner.left()
            show_plan(home, plan, False)
            if not left:
                say("The playlist is in this order already.")
                return 0
            if not confirmed(
                f"This rearranges your playlist on YouTube: {some(left, 'move')}.",
                f"move {left}",
            ):
                say("Nothing was sent.")
                return 1
            runner.run(agreed=left)
    except reorder.Stopped as stopped:
        say(f"Stopped: {stopped}")
        if stopped.kind not in ("changed", "refused"):
            say(f"Continue with: sinnix-playlist apply {plan.id}")
        return 3
    except KeyboardInterrupt:
        say(f"\nPaused. Continue with: sinnix-playlist apply {plan.id}")
        return 130
    say(
        "Done, and checked by reading the playlist again. "
        f"To go back: sinnix-playlist rollback {plan.id}"
    )
    cmd_refresh(home, argparse.Namespace(public=False, details=False))
    return 0


def cmd_rollback(home: Home, args) -> int:
    old = home.book.load(args.plan)
    listed = reorder.read(api_of(home), home.playlist)
    wanted = [entry for entry in old.order if not entry.startswith("hidden:")]
    plan = reorder.make(
        home.playlist, listed, wanted, f"back to before {old.id}", undoes=old.id
    )
    if not plan.moves:
        say("The playlist is as it was before that plan already.")
        return 0
    home.book.save(plan)
    show_plan(home, plan, args.all)
    return 0


def cmd_login(home: Home, args) -> int:
    def show(url):
        say(
            "Open this address in the browser where you are logged in to YouTube. "
            "It asks for permission to manage your playlists:\n\n"
            f"{url}\n\nWaiting for the answer; Ctrl-C gives up."
        )

    login_of(home).ask(show)
    say(f"Logged in. The login is kept in {home.token_file}")
    return 0


def cmd_logout(home: Home, args) -> int:
    client = home.config.get("client_file") or ""
    Login(Path(client), home.token_file).forget(withdraw=args.withdraw)
    say("The saved login is deleted.")
    if not args.withdraw:
        say(
            "To end the permission at Google too: https://myaccount.google.com/connections"
        )
    return 0


def cmd_status(home: Home, args) -> int:
    from rank_core import Store

    latest = home.inventory.latest()
    say(f"{home.name}: {home.path}")
    if not latest:
        say("  not read yet: sinnix-playlist refresh")
        return 0
    rows = latest["entries"]
    videos = {r["video"] for r in rows}
    gone = sum(r["state"] != "ok" for r in rows)
    say(
        f"  {len(rows)} entries, {len(videos)} videos, {len(rows) - len(videos)} further "
        f"copies, {gone} unavailable; last change read {latest['at']} from the {latest['source']}"
    )
    say(f"  {len(home.config.get('files', {}))} among your own files")
    asked = {q: home.domain(q) for q in QUESTIONS}
    for folder, words in home.criteria.asked().items():
        asked[f'"{words}"'] = home.criteria.path / folder
    for question, folder in asked.items():
        log = Store(folder).load_comparisons()
        kinds = {k: sum(c.kind == k for c in log) for k in ("skip", "unknown")}
        answers = len(log) - sum(kinds.values())
        say(
            f"  {question}: {some(answers, 'answer')}, {kinds['skip']} skipped, "
            f"{kinds['unknown']} times not known"
        )
    say(f"  login: {'saved' if home.token_file.is_file() else 'none'}")
    for name in home.book.plans():
        events = home.book.events(name)
        state = events[-1]["event"] if events else "not started"
        plan = home.book.load(name)
        say(
            f"  plan {name}: {plan.why}, {home.book.done(name)} of {len(plan.moves)}, {state}"
        )
    if used := home.book.spent():
        say(
            f"  {used:,} quota units used today, new count at {reorder.quota_resets():%H:%M}"
        )
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="sinnix-playlist", description=__doc__)
    top.add_argument("--name", help="which playlist, if there are several")
    sub = top.add_subparsers(dest="command", required=True)

    def command(name, func, text):
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(func=func)
        return p

    def question(p):
        asking = p.add_mutually_exclusive_group()
        asking.add_argument("--question", choices=list(QUESTIONS), default="replay")
        asking.add_argument(
            "--criterion",
            metavar="WORDS",
            help="anything else, in your own words; its answers are kept apart",
        )

    p = command("setup", cmd_setup, "name the playlist and where things are")
    p.add_argument("playlist", nargs="?", help="its ID or address")
    p.add_argument("--client-file", help="Google OAuth client file, only for apply")
    p.add_argument(
        "--library", action="append", default=[], help="folder of videos you own"
    )
    p = command("refresh", cmd_refresh, "read the playlist and say what changed")
    p.add_argument("--details", action="store_true", help="also years and tags; slow")
    p.add_argument("--public", action="store_true", help="without the login")
    p = command("compare", cmd_compare, "answer questions on a local page")
    question(p)
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--open", action="store_true", help="open the page")
    p = command("orders", cmd_orders, "compare the orders without changing anything")
    question(p)
    p.add_argument("--open", action="store_true", help="open the page")
    p.add_argument("--json", action="store_true")
    p = command("exposure", cmd_exposure, "what was on, from logs on this machine")
    p.add_argument("--browser", default=exposure.BROWSER, help="ActivityWatch database")
    p.add_argument("--player", default=exposure.PLAYER, help="folder of the player log")
    p.add_argument("-n", "--count", type=int, default=10)
    p.add_argument("--json", action="store_true")
    command("windows", cmd_windows, "cut your own files into aligned pieces")
    p = command("vectors", cmd_vectors, "write the embedding runner's lookup file")
    p.add_argument("--jobs", metavar="FILE", required=True)
    p = command("matching", cmd_matching, "test whether sound and picture meet")
    p.add_argument("--json", action="store_true")

    p = command("plan", cmd_plan, "work out the moves for an order; sends nothing")
    p.add_argument("order", choices=("strict", "tiers", "variety", "novelty"))
    question(p)
    p.add_argument("--all", action="store_true", help="list every move")
    p = command("show", cmd_show, "show a plan and how far it got")
    p.add_argument("plan")
    p.add_argument("--all", action="store_true", help="list every move")
    p = command("apply", cmd_apply, "carry a plan out on YouTube, or continue it")
    p.add_argument("plan")
    p.add_argument(
        "--units", type=int, default=DAILY, help="stop at this much quota a day"
    )
    p = command("rollback", cmd_rollback, "plan the way back to before a plan")
    p.add_argument("plan")
    p.add_argument("--all", action="store_true", help="list every move")
    command("login", cmd_login, "give this tool permission to rearrange")
    p = command("logout", cmd_logout, "delete the saved login")
    p.add_argument(
        "--withdraw",
        action="store_true",
        help="also at Google, for every tool of the same Google project",
    )
    command("status", cmd_status, "readings, answers, plans and quota")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    names = known_homes()
    if not args.name and len(names) > 1:
        print(f"which one? --name {' or '.join(names)}", file=sys.stderr)
        return 2
    home = Home(args.name or (names[0] if names else "music"))
    try:
        if args.command != "setup":
            _ = home.config
        return args.func(home, args)
    except (Problem, LoginNeeded, ValueError, RuntimeError, reorder.Stopped) as error:
        print(error, file=sys.stderr)
        return 2
    except (ApiError, Uncertain) as error:
        print(f"YouTube: {error}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
