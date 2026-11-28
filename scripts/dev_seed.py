"""Build a FIXTURE database for GUI development and screenshots. Not market data you can rely on.

    .venv/Scripts/python scripts/dev_seed.py <path/to/dev.db> [--fresh] [--legacy]

--fresh  : no books (first-run onboarding)
--legacy : also create a pre-upgrade single account (migration flow)
Otherwise: books in all three markets with fills, stops, decisions (incl. a deferred one), a
forecast row, contributions and a transfer. Prices are synthetic; every fill is a paper fill made
by the real ledger code; desk decisions use a fake model transport (labelled as such).
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402
from tests.desk_fixtures import FakeXAI, seed_flat, seed_pullback  # noqa: E402
from tests.v2_helpers import (  # noqa: E402
    Clock,
    investing_cfg,
    ledger,
    set_crypto,
    set_fx,
    set_quote,
    setup_books,
    trading_cfg,
)

from trading_ai.core.config import load_app_config  # noqa: E402
from trading_ai.core.db import init_db, make_engine, make_session_factory  # noqa: E402
from trading_ai.core.models import Account, Forecast, Position, ProtectiveOrder  # noqa: E402
from trading_ai.desk.budget import Budget  # noqa: E402
from trading_ai.desk.caller import ModelCaller  # noqa: E402
from trading_ai.desk.runner import Desk  # noqa: E402
from trading_ai.desk.scheduler import Scheduler  # noqa: E402
from trading_ai.markets.fees import load_fee_schedules  # noqa: E402
from trading_ai.modes.requests import request_movement, request_transfer  # noqa: E402


async def main(db: Path, fresh: bool, legacy: bool) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite+aiosqlite:///{db.as_posix()}")
    cfg = load_app_config(ROOT / "config" / "app.yaml")
    sf = make_session_factory(engine)
    now = time.time()
    clock = Clock(now)
    if legacy:
        async with engine.begin() as conn:
            from trading_ai.core.models import Base

            await conn.run_sync(Base.metadata.create_all)
        async with sf() as s:
            s.add(Account(id=1, cash=5476.51, starting_cash=10_000.0, peak_equity=10_000.0, day="2026-11-12",
                          day_start_equity=10_000.0, updated_at=now))
            s.add(Position(symbol="BTC/USD", qty=0.03242, avg_price=69790.89, realized_pnl=0.0, updated_at=now))
            s.add(Position(symbol="ETH/USD", qty=1.14501, avg_price=1974.51, realized_pnl=0.0, updated_at=now))
            await s.commit()
    await init_db(engine)
    await set_crypto(sf, "BTC/USD", 69_250.0, now)
    await set_crypto(sf, "ETH/USD", 1_960.0, now)
    if fresh:
        await engine.dispose()
        print(f"fresh fixture DB ready: {db}")
        return
    await set_fx(sf, 94.04, "2026-11-12")
    led = ledger(cfg, sf, clock)
    await setup_books(sf, [
        {"book_id": "investing:crypto", "capital": 6_000,
         "config": investing_cfg({"BTC/USD": 0.6, "ETH/USD": 0.4}, max_order_notional=3000)},
        {"book_id": "trading:crypto", "capital": 4_000, "config": trading_cfg(["BTC/USD", "ETH/USD"])},
        {"book_id": "investing:us", "capital": 8_000,
         "config": investing_cfg({"US:VTI": 0.7, "US:AAPL": 0.3}, max_order_notional=3000)},
        {"book_id": "investing:in", "capital": 300_000,
         "config": investing_cfg({"NSE:INFY": 0.5, "NSE:RELIANCE": 0.5}, max_order_notional=100_000)},
    ], setup_id="fixture")
    await led.step()
    # Crypto: trading desk decision on a pullback (fake model transport), entry, stop armed.
    last = await seed_pullback(sf, "BTC/USD", now - 60)
    await set_crypto(sf, "BTC/USD", last, now)
    for sym, px in (("BTC/USD", last), ("ETH/USD", 1_960.0)):
        await seed_flat(sf, sym, now, 1440, n=120, price=px)
    fake = FakeXAI(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 900)))
    caller = ModelCaller(cfg.desk, Budget(cfg.desk, sf), fake.client())
    desk = Desk(cfg, sf, caller, clock=clock)
    fees = load_fee_schedules(ROOT / "config" / "fee_schedules.yaml")
    from trading_ai.risk.limits import load_limits, order_bounds_dict

    sched = Scheduler(cfg, sf, desk, order_bounds_dict(load_limits(ROOT / "config" / "risk_limits.yaml")[0]),
                      fees, clock=clock)
    await sched.scan()
    await sched.work()
    await led.step()
    # Investing crypto: scheduled purchase (force due by moving creation back a week).
    from trading_ai.core.models import Book

    async with sf() as s:
        for b in (await s.execute(select(Book))).scalars():
            b.created_at = now - 8 * 86400
        await s.commit()
    await sched.scan()
    await sched.work()
    await led.step()
    # US + India quotes (fixture), purchases go through the same ledger rules.
    for sym, px in (("US:VTI", 312.4), ("US:AAPL", 228.1)):
        await set_quote(sf, sym, "us", px, now, bid=px - 0.02, ask=px + 0.02)
        await seed_flat(sf, sym, now, 1440, n=120, price=px)
    for sym, px in (("NSE:INFY", 1151.2), ("NSE:RELIANCE", 1339.7)):
        await set_quote(sf, sym, "in", px, now - 86400, kind="official_close",
                        session_date=time.strftime("%Y-%m-%d", time.gmtime(now - 86400)), lot=1.0, daily_value=8e9)
        await seed_flat(sf, sym, now, 1440, n=120, price=px)
    await sched.scan()
    await sched.work()
    await led.step()
    async with sf() as s:
        await request_movement(s, "fixture-contrib", "investing:crypto", "contribution", 500, "user", "fixture contribution")
        await request_transfer(s, "fixture-fx", "investing:us", "investing:in", 500, "user")
        s.add(Forecast(symbol="BTC/USD", interval_min=60, cutoff_ts=now - 60 - (now - 60) % 3600, horizon_steps=12,
                       status="ok", model_id="NeoQuasar/Kronos-small", model_revision="fixture-not-real",
                       tokenizer_id="NeoQuasar/Kronos-Tokenizer-base", tokenizer_revision="fixture-not-real",
                       code_revision="fixture", context_len=400, sample_count=8, params={"T": 1.0, "top_p": 0.9},
                       last_close=last, path=[[now + i * 3600, last * (1 + 0.0004 * i), last * (1 - 0.003 * i ** 0.5),
                                               last * (1 + 0.004 * i ** 0.5)] for i in range(1, 13)],
                       range_method="FIXTURE: 10th-90th percentile of 8 sampled paths (synthetic numbers)",
                       generated_at=now))
        await s.commit()
    await led.step()
    # A deferred decision (model timed out) to show degraded states.
    fake2 = FakeXAI(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), fail={"*": "timeout"})
    desk2 = Desk(cfg, sf, ModelCaller(cfg.desk, Budget(cfg.desk, sf), fake2.client()), clock=clock)
    await seed_pullback(sf, "ETH/USD", now - 60, seed=4, base=1960)
    await Scheduler(cfg, sf, desk2, sched.hard, fees, clock=clock).scan()
    await Scheduler(cfg, sf, desk2, sched.hard, fees, clock=clock).work()
    async with sf() as s:
        n = len((await s.execute(select(ProtectiveOrder))).scalars().all())
    await led.mark_books(force_snapshot=True)
    await engine.dispose()
    print(f"fixture DB ready: {db} (protective orders: {n})")


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    asyncio.run(main(Path(args[0]), "--fresh" in args, "--legacy" in args))
