"""`trading-ai-live`: the executor's own command line, run inside the executor container on the server.

    trading-ai-live run                    # the executor loop (Phase 1: shadow only)
    trading-ai-live check-config           # validate live_limits.yaml and print its fingerprint
    trading-ai-live status                 # stages, halts, shadow money and positions
    trading-ai-live readiness [BOOK]       # the evidence report for each live book
    trading-ai-live halt (BOOK|all)        # stop new real-money orders (no confirmation needed to stop)
    trading-ai-live resume (BOOK|all)      # clear halts: a person at a terminal, typing a confirmation phrase
    trading-ai-live flatten BOOK           # sell everything the book holds (typed phrase)
    trading-ai-live set-sell-code BOOK     # set the book's one-time sell code secret for the dashboard's Sell all
    trading-ai-live clear-sell-code BOOK   # remove it: the dashboard can no longer sell that book
    trading-ai-live unlock-sell            # lift the lock after five wrong sell codes

Commands that loosen anything or sell (`resume`, `flatten`, the sell-code commands; `arm`, `approve`, `allocate` in
later phases) refuse to run without an interactive terminal, so no script, AI or dashboard can run them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from trading_ai.core.timeutil import now_ts

HUMAN_ONLY = ("resume", "flatten", "set-sell-code", "clear-sell-code", "unlock-sell")
SET_CODE_TRIES = 3


def _limits(settings: Any) -> tuple[Any, str]:
    from trading_ai.live.limits import load_live_limits

    return load_live_limits(settings.limits_path)


def _journal(settings: Any) -> Any:
    from trading_ai.live.journal import Journal

    return Journal(settings.journal_path)


def _sell_codes(settings: Any) -> Any:
    from trading_ai.live.sellcode import SellCodeStore

    return SellCodeStore(settings.sell_code_dir)


def _live_book(book: str) -> str:
    from trading_ai.live.limits import LIVE_BOOKS

    valid = sorted(b for ids in LIVE_BOOKS.values() for b in ids)
    if book not in valid:
        raise SystemExit(f"unknown book {book}; use one of {valid}")
    return book


def set_sell_code(settings: Any, book: str, read: Callable[[str], str] = input,
                  now: Callable[[], float] = now_ts) -> bool:
    """Make a new secret, show it once, and keep it only after the owner types a code their app shows for it."""
    from trading_ai.live.sellcode import matching_step, new_secret, otpauth_uri

    store = _sell_codes(settings)
    if store.has(book):
        print(f"A sell code is already set for {book}. A new one replaces it; the old one stops working.")
    if not confirm(f"SET SELL CODE {book}", read):
        print("not confirmed; nothing changed")
        return False
    secret = new_secret()
    print("\nAdd this to your authenticator app. It is shown only now; nobody else needs it.")
    link = otpauth_uri(secret, book)
    if show_qr(link):
        print("Scan this code with the app, or type the key below.")
    print(f"  key:  {secret}")
    print(f"  link: {link}")
    for _ in range(SET_CODE_TRIES):
        code = read("\nType the 6-digit code your app shows now: ").strip()
        step = matching_step(secret, code, now(), range(-1, 2))
        if step is not None:
            j = _journal(settings)
            try:
                store.set(book, secret)
                j.start_sell_steps(book, step)  # the code just typed cannot be used again
            finally:
                j.close()
            print(f"Sell code set for {book}. The dashboard's Sell all and Remove now ask for it.")
            return True
        print("That code does not match. Check that the phone's time is set automatically, then try again.")
    print("not set; nothing changed")
    return False


def main_database(url: str) -> str:
    """The main database URL, refused when it names a SQLite file that does not exist: opening it would create an
    empty database, which means the app's data volume is not mounted into the executor."""
    m = re.fullmatch(r"sqlite\+aiosqlite:///(.+)", url)
    if m and m.group(1) != ":memory:" and not Path(m.group(1)).is_file():
        raise SystemExit(f"the main database {m.group(1)} does not exist. Is the app's data volume mounted? "
                         "Nothing was created.")
    return url


def show_qr(link: str, isatty: Callable[[], bool] | None = None, columns: int | None = None) -> bool:
    """Draw the link as a QR code, only on the owner's own interactive terminal (never piped into a file or a log),
    and only when it fits. Returns whether it was drawn; the key is printed either way."""
    import shutil

    from trading_ai.live import qr

    if not (isatty() if isatty is not None else sys.stdout.isatty()):
        return False
    matrix = qr.encode(link.encode("ascii"))
    cols = columns if columns is not None else shutil.get_terminal_size((0, 0)).columns
    if cols < qr.width(matrix):
        print(f"(Widen the terminal to at least {qr.width(matrix)} columns to see a QR code, or type the key.)")
        return False
    print()
    for line in qr.terminal_lines(matrix):
        print(line)
    return True


def books_without_code(settings: Any) -> list[str]:
    """The switched-on live books that have no sell code yet, in the limits file's order."""
    limits, _ = _limits(settings)
    store = _sell_codes(settings)
    return [b for ml in limits.markets.values() if ml.enabled for b in ml.books if not store.has(b)]


def _jsonable(v: Any) -> Any:
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def require_terminal(command: str, isatty: Callable[[], bool] | None = None) -> None:
    ok = isatty() if isatty is not None else (sys.stdin.isatty() and sys.stdout.isatty())
    if not ok:
        raise SystemExit(f"`{command}` must be typed by a person at an interactive terminal; refusing to run.")


def confirm(phrase: str, read: Callable[[str], str] = input) -> bool:
    print(f"\nType exactly:  {phrase}")
    return read("> ").strip() == phrase


async def _run(settings: Any) -> None:
    from trading_ai.core.db import make_engine, make_session_factory
    from trading_ai.live.broker.fake import FakeBroker
    from trading_ai.live.executor import Executor
    from trading_ai.live.journal import single_instance

    url = main_database(settings.database_url)  # before anything is opened or created
    limits, digest = _limits(settings)
    log = logging.getLogger("trading_ai.live")
    with single_instance(settings.journal_path):
        journal = _journal(settings)
        engine = make_engine(url)
        # Phase 1 has no broker connection: the fake venue only supplies conservative lot and minimum-order rules.
        ex = Executor(limits, digest, journal, make_session_factory(engine), {m: FakeBroker(m) for m in limits.markets},
                      settings.image_commit, sell_codes=_sell_codes(settings))
        log.info("live executor started (shadow only), limits %s, image %s", digest[:16], settings.image_commit)
        try:
            while True:
                try:
                    out = await ex.step()
                    if out["proposals"] or out["halts"]:
                        log.info("loop: %s", out)
                except Exception:  # keep running; nothing is ever sent, and the next loop retries
                    log.exception("executor loop failed")
                await asyncio.sleep(settings.loop_seconds)
        finally:
            journal.close()
            await engine.dispose()


async def _readiness(settings: Any, only: str | None) -> list[dict[str, Any]]:
    from trading_ai.core.db import make_engine, make_session_factory
    from trading_ai.live.limits import LIVE_BOOKS, source_book
    from trading_ai.live.readiness import paper_evidence, readiness

    journal = _journal(settings)
    engine = make_engine(main_database(settings.database_url))
    out = []
    try:
        async with make_session_factory(engine)() as s:
            for ids in LIVE_BOOKS.values():
                for b in ids:
                    if only and b != only:
                        continue
                    paper = await paper_evidence(s, source_book(b))
                    out.append({"book": b} | readiness(source_book(b).split(":")[0], paper,
                                                       journal.proposal_stats(b), now_ts()))
    finally:
        journal.close()
        await engine.dispose()
    return out


def main(argv: list[str] | None = None) -> None:
    from trading_ai.live.settings import LiveSettings

    ap = argparse.ArgumentParser(prog="trading-ai-live", description="real-money executor (Phase 1: shadow only)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("check-config")
    sub.add_parser("status")
    p = sub.add_parser("readiness")
    p.add_argument("book", nargs="?")
    p = sub.add_parser("halt")
    p.add_argument("scope")
    p.add_argument("--reason", default="halted from the server")
    p = sub.add_parser("resume")
    p.add_argument("scope")
    for name in ("flatten", "set-sell-code", "clear-sell-code"):
        p = sub.add_parser(name)
        p.add_argument("book")
    sub.add_parser("unlock-sell")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = LiveSettings()

    if args.cmd in HUMAN_ONLY:
        require_terminal(args.cmd)
    if args.cmd == "run":
        asyncio.run(_run(settings))
    elif args.cmd == "check-config":
        from trading_ai.live import MAX_SUPPORTED_STAGE

        limits, digest = _limits(settings)
        print(json.dumps({"limits_sha256": digest, "max_supported_stage": MAX_SUPPORTED_STAGE,
                          "markets": {m: {"enabled": ml.enabled, "max_stage": ml.max_stage, "books": list(ml.books)}
                                      for m, ml in limits.markets.items()}}, indent=2))
    elif args.cmd == "status":
        from trading_ai.live.limits import LIVE_BOOKS

        j = _journal(settings)
        try:
            books = {b: {"shadow_money": j.shadow_book(b), "positions": j.positions(b), "halts": [h.reason for h in
                     j.halts_for(b)]} for ids in LIVE_BOOKS.values() for b in ids}
            print(json.dumps(_jsonable({"books": books, "active_halts": [h.__dict__ for h in j.active_halts()]}),
                             indent=2))
        finally:
            j.close()
    elif args.cmd == "readiness":
        print(json.dumps(asyncio.run(_readiness(settings, args.book)), indent=2))
    elif args.cmd == "set-sell-code":
        if args.book == "all":  # every switched-on portfolio still without a code, one confirmation each
            todo = books_without_code(settings)
            if not todo:
                print("Every switched-on portfolio already has a sell code.")
            for book in todo:
                print(f"--- {book} ---")
                if not set_sell_code(settings, book):
                    raise SystemExit(1)
        elif not set_sell_code(settings, _live_book(args.book)):
            raise SystemExit(1)
    elif args.cmd == "clear-sell-code":
        book = _live_book(args.book)
        if not confirm(f"CLEAR SELL CODE {book}"):
            raise SystemExit("not confirmed; nothing changed")
        print("removed" if _sell_codes(settings).clear(book) else "no sell code was set")
    elif args.cmd == "unlock-sell":
        j = _journal(settings)
        try:
            if not j.sell_locked():
                print("selling from the dashboard is not locked")
                return
            if not confirm("UNLOCK SELL"):
                raise SystemExit("not confirmed; nothing changed")
            j.unlock_sell()
            print("unlocked. Real-money books stay halted until you run `resume`.")
        finally:
            j.close()
    elif args.cmd == "flatten":
        import uuid

        from trading_ai.live.sellcode import sale_deadline

        book = _live_book(args.book)
        limits, _ = _limits(settings)
        j = _journal(settings)
        try:
            held = j.positions(book)
            if not held:
                print("nothing held")
                return
            for sym, (q, _c) in sorted(held.items()):
                print(f"  {sym}: {q}")
            if not confirm(f"FLATTEN {book}"):
                raise SystemExit("not confirmed; nothing changed")
            now = now_ts()
            j.accept_sale(str(uuid.uuid4()), book, "flatten", None, "cli",
                          sale_deadline(limits.market_of_book(book), now), now)
            print("sale queued: the running executor halts the book and sells it on its next loop")
        finally:
            j.close()
    elif args.cmd in ("halt", "resume"):
        from trading_ai.live.limits import LIVE_BOOKS

        valid = {b for ids in LIVE_BOOKS.values() for b in ids} | {"all"}
        if args.scope not in valid:
            raise SystemExit(f"unknown scope {args.scope}; use one of {sorted(valid)}")
        j = _journal(settings)
        try:
            if args.cmd == "halt":
                j.halt(args.scope, args.reason, "cli", now_ts())
                print(f"halted: {args.scope}")
            else:
                halts = [h for h in j.active_halts() if args.scope == "all" or h.scope == args.scope]
                if not halts:
                    print("nothing to resume")
                    return
                for h in halts:
                    print(f"  {h.scope}: {h.reason} (from {h.source})")
                if not confirm(f"RESUME {args.scope}"):
                    raise SystemExit("not confirmed; nothing changed")
                print(f"cleared {j.clear_halts(args.scope, 'cli', now_ts())} halt(s)")
        finally:
            j.close()


if __name__ == "__main__":
    main()
