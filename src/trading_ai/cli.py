"""Command-line entry point: `trading-ai <command>` or `python -m trading_ai <command>`."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import sys
from typing import Any

from trading_ai.core.archive import not_archived
from trading_ai.core.config import AppConfig, load_app_config
from trading_ai.core.db import init_db, make_engine, make_session_factory
from trading_ai.core.logging import setup_logging
from trading_ai.core.settings import Settings, get_settings

log = logging.getLogger("trading_ai.cli")
SERVICES = ("marketdata", "risk", "orchestrator", "api", "supervisor", "pipeline", "stocks", "forecast",
            "smartmoney", "research")


def _show(text: object) -> str:
    """Make text from outside (exchange, AI model) safe to print: no terminal control codes."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


def _load() -> tuple[Settings, AppConfig]:
    settings = get_settings()
    cfg = load_app_config(settings.app_config_path)
    return settings, cfg


async def _run_service(name: str, settings: Settings, cfg: AppConfig) -> None:
    engine = make_engine(settings.database_url)
    sf = make_session_factory(engine)
    try:
        if name == "marketdata":
            from trading_ai.marketdata.kraken import KrakenPublicClient
            from trading_ai.marketdata.request_budget import CORE, LIVE_POLICY
            from trading_ai.marketdata.service import MarketDataService

            live_budget = settings.kraken_live_budget_db_path if settings.live_feed_budget else None
            client = KrakenPublicClient(budget_path=live_budget, priority=CORE, policy=LIVE_POLICY)
            await MarketDataService(cfg, sf, client=client).run_forever()
        elif name == "risk":
            from trading_ai.markets.fees import load_fee_schedules
            from trading_ai.risk.limits import load_limits
            from trading_ai.risk.runtime import run_risk_process

            limits, digest = load_limits(settings.risk_limits_path)
            await run_risk_process(cfg, sf, limits, digest, load_fee_schedules(settings.fee_schedules_path))
        elif name == "orchestrator":
            # v2: the event-driven six-role desk. The legacy rules-only strategy cycle is retired: it
            # traded the single pre-upgrade account, which is migrated into a book on setup.
            from trading_ai.desk.runtime import run_desk
            from trading_ai.markets.fees import load_fee_schedules
            from trading_ai.risk.limits import load_limits, order_bounds_dict

            limits, _ = load_limits(settings.risk_limits_path)
            hard = order_bounds_dict(limits)
            await run_desk(settings, cfg, sf, load_fee_schedules(settings.fee_schedules_path), hard,
                           settings.forecast_policy_path)
        elif name == "stocks":
            from trading_ai.marketdata.stocks_service import StocksService

            await StocksService(cfg, sf, settings).run_forever()
        elif name == "smartmoney":
            from trading_ai.marketdata.smartmoney import SmartMoneyService

            await SmartMoneyService(cfg, sf, settings).run_forever()
        elif name == "research":
            from trading_ai.markets.fees import load_fee_schedules
            from trading_ai.research.service import ResearchService
            from trading_ai.risk.limits import load_limits

            limits, _ = load_limits(settings.risk_limits_path)
            await ResearchService(sf, limits, load_fee_schedules(settings.fee_schedules_path)).run_forever()
        elif name == "forecast":
            from trading_ai.forecast.runtime import run_forecast

            await run_forecast(settings, cfg, sf)
        elif name == "api":
            import uvicorn

            from trading_ai.api.app import create_app

            pw = (
                settings.dashboard_password.get_secret_value()
                if settings.dashboard_password
                else None
            )
            pw_hash = _dashboard_hash(settings)
            if settings.api_host not in ("127.0.0.1", "localhost", "::1") and not (pw or pw_hash):
                raise SystemExit(
                    "Refusing to expose the dashboard without DASHBOARD_PASSWORD_HASH_B64 set."
                )
            async def _alert(kind: str, severity: str, message: str) -> None:
                from trading_ai.supervisor.alerts import send_alert

                await send_alert(settings, kind, message)

            app = create_app(
                sf,
                pw,
                settings.dashboard_user,
                cfg.portfolio.starting_cash,
                on_alert=_alert,
                password_hash=pw_hash,
                pipeline_db_path=settings.pipeline_db_path,
                v2=_v2_context(settings, cfg, sf),
            )
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host=settings.api_host,
                    port=settings.api_port,
                    log_level="warning",
                    server_header=False,  # do not advertise the server software
                )
            )
            await server.serve()
        elif name == "pipeline":
            await _run_pipeline(settings, cfg)
        elif name == "supervisor":
            from trading_ai.supervisor.service import Supervisor

            await Supervisor(settings, cfg, sf).run_forever()
    finally:
        await engine.dispose()


def _v2_context(settings: Settings, cfg: AppConfig, sf: Any) -> Any:
    from trading_ai.api.v2 import V2Context
    from trading_ai.desk.budget import Budget
    from trading_ai.markets.fees import load_fee_schedules
    from trading_ai.risk.limits import load_limits

    limits, digest = load_limits(settings.risk_limits_path)
    return V2Context(cfg=cfg, limits=limits, limits_hash=digest, budget_summary=Budget(cfg.desk, sf).summary,
                     fees=load_fee_schedules(settings.fee_schedules_path))


async def _run_pipeline(settings: Settings, cfg: AppConfig) -> None:
    """Shadow pipeline process. Refuses to start without its paths, and never opens the live database for writing."""
    from trading_ai.marketdata.discovery import DiscoveryConfig  # noqa: F401 - type anchor for the config object
    from trading_ai.pipeline.service import PipelineService
    from trading_ai.supervisor.alerts import send_alert

    if not settings.pipeline_db_path or not settings.kraken_pipeline_budget_db_path:
        raise SystemExit("pipeline needs PIPELINE_DB_PATH and KRAKEN_PIPELINE_BUDGET_DB_PATH")
    from trading_ai.llm.budget_store import SharedBudget

    ai_budget = SharedBudget(settings.llm_budget_db_path) if settings.llm_budget_db_path else None
    reviewer = None
    if settings.gemini_api_key and settings.gemini_api_key.get_secret_value():
        from trading_ai.pipeline.skeptic import GeminiReviewer

        if ai_budget is None:
            raise SystemExit("a Gemini key needs LLM_BUDGET_DB_PATH so its daily cap is enforced")
        reviewer = GeminiReviewer(settings.gemini_api_key.get_secret_value(), model=settings.gemini_model,
                                  budget=ai_budget, cap_requests=cfg.pipeline.gemini_requests_per_day,
                                  cap_tokens=cfg.pipeline.gemini_daily_token_budget)

    async def _notify(text: str) -> None:
        await send_alert(settings, "pipeline-weekly", text, force=True)

    # Groq for NEWS triage and STRATEGIST choice, through the shared LLM budget (counts every attempt, retries too).
    llm = build_llm_client(settings, cfg) if settings.llm_budget_db_path else None
    alpha = settings.alpha_vantage_api_key.get_secret_value() if settings.alpha_vantage_api_key else None
    ndkey = settings.newsdata_api_key.get_secret_value() if settings.newsdata_api_key else None

    svc = PipelineService(
        llm=llm,
        ai_budget=ai_budget,
        alpha_key=alpha,
        newsdata_key=ndkey,
        cfg=cfg.pipeline,
        pipeline_db=settings.pipeline_db_path,
        live_db_url=settings.database_url,
        kraken_budget_db=settings.kraken_pipeline_budget_db_path,
        limits_path=str(settings.shadow_limits_path),
        discovery_cfg=cfg.market_data.discovery,
        taker_fee=cfg.pipeline.assumed_taker_fee,
        reviewer=reviewer,
        notify=_notify,
    )
    await svc.run_forever()


async def _db_init(settings: Settings) -> None:
    from pathlib import Path

    engine = make_engine(settings.database_url)
    db = engine.url.database if engine.dialect.name == "sqlite" else None
    backup_dir = Path(db).parent / "backups" if db and db != ":memory:" else None
    applied = await init_db(engine, settings.agent_db_role, backup_dir=backup_dir)
    await engine.dispose()
    for m in applied:
        print(f"migration {m['version']}: {m['name']}")
    print("database initialised")


async def _with_session(settings: Settings, fn: Any) -> Any:
    engine = make_engine(settings.database_url)
    sf = make_session_factory(engine)
    try:
        async with sf() as s:
            result = await fn(s)
            await s.commit()
            return result
    finally:
        await engine.dispose()


async def _status(settings: Settings) -> None:
    from sqlalchemy import select

    from trading_ai.core.models import Account, Heartbeat, Position, StrategyVersion, SystemState
    from trading_ai.core.timeutil import now_ts

    async def q(s: Any) -> None:
        now = now_ts()
        acct = await s.get(Account, 1)
        print("MODE: paper (no real-money trading)")
        if acct:
            print(
                f"cash={acct.cash:.2f} start={acct.starting_cash:.2f} peak={acct.peak_equity:.2f}"
            )
        for p in (await s.execute(select(Position))).scalars():
            if p.qty > 0:
                print(
                    f"  {p.symbol}: qty={p.qty:.8f} avg={p.avg_price:.2f} realized={p.realized_pnl:.2f}"
                )
        for st in (await s.execute(select(SystemState))).scalars():
            if st.key in ("kill_switch", "trading_paused", "legacy_migrated", "desk_provider"):
                print(f"flag {st.key}: {json.dumps(st.value)}")
        for h in (await s.execute(select(Heartbeat))).scalars():
            print(f"service {h.service:<12} {h.status:<9} last beat {now - h.ts:6.0f}s ago")
            if h.service in ("stocks", "smartmoney", "research"):  # per-feed status: a missing key shows here, not as "down"
                for m, feed in (h.info or {}).items():
                    if isinstance(feed, dict) and "status" in feed:
                        why = f" ({feed['reason']})" if feed.get("reason") else ""
                        print(f"  data {m:<10} {feed['status']}{why}")
        from trading_ai.core.models import Book, BookPosition, Decision

        for b in (await s.execute(select(Book).order_by(Book.id))).scalars():
            n = len([p for p in (await s.execute(select(BookPosition).where(
                BookPosition.book_id == b.id, BookPosition.qty != 0))).scalars()])
            print(f"book {b.id:<18} {b.status:<8} cash={b.cash:,.2f} {b.currency} contributed={b.net_contributed:,.2f} "
                  f"positions={n}{' HALTED: ' + b.halted_reason if b.halted_reason else ''}")
        for d in (await s.execute(select(Decision).where(not_archived(Decision.book_id))
                                  .order_by(Decision.id.desc()).limit(5))).scalars():
            print(f"decision #{d.id} {d.book_id} {d.symbol or ''} {d.kind} -> {d.status}/{d.action or '-'}")
        prov = await s.get(SystemState, "desk_provider")
        print(f"AI desk provider: {(prov.value or {}).get('provider') if prov else 'config default'}")
        for v in (
            await s.execute(
                select(StrategyVersion).where(
                    StrategyVersion.status.in_(("champion", "challenger", "pending_approval"))
                )
            )
        ).scalars():
            print(f"strategy v{v.id} {v.status:<16} {v.strategy_name} {json.dumps(v.params)}")

    await _with_session(settings, q)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="trading-ai", description="Autonomous crypto PAPER trading.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("db-init", help="create tables (and restricted grants on PostgreSQL)")
    sub.add_parser("run", help="start the supervisor, which runs all services")
    sp = sub.add_parser("service", help="run one service in the foreground")
    sp.add_argument("name", choices=SERVICES)
    sub.add_parser("backfill", help="fetch recent public candles")
    sub.add_parser("status", help="print portfolio, flags and service health")
    sub.add_parser("check-config", help="validate config files and print the risk limits hash")
    sub.add_parser("rollback-check", help="exit 1 if a rollback to an image without short selling is unsafe now")
    ks = sub.add_parser("kill-switch", help="inspect or reset the kill switch (human only)")
    ks.add_argument("action", choices=["status", "reset", "resume-trading"])
    jt = sub.add_parser("jarvis-token", help="the read-only token for the JARVIS desktop app's status feed (human only)")
    jt.add_argument("action", choices=["new", "revoke", "status"])
    st = sub.add_parser("strategy", help="manage strategy versions (human only)")
    st.add_argument("action", choices=["list", "approve", "reject", "rollback"])
    st.add_argument("version_id", nargs="?", type=int)
    sub.add_parser("llm-test", help="check the configured AI model provider and key")
    sub.add_parser("hash-password", help="print an Argon2id hash of a password read from stdin")
    mk = sub.add_parser("markets", help="scan Kraken's listed pairs (read-only)")
    mk.add_argument("action", choices=["scan"])
    bt = sub.add_parser("backtest", help="backtest a strategy on stored candles")
    bt.add_argument("--strategy", default=None)
    bt.add_argument("--param", action="append", default=[], help="name=value")
    lab = sub.add_parser("lab", help="Strategy Lab research on stored daily prices (read-only)")
    lab.add_argument("tool", choices=["backtest", "walk_forward", "sensitivity", "learn", "montecarlo", "pairs", "stat_arb"])
    lab.add_argument("--symbols", nargs="+", default=[], help="e.g. US-SPY US-QQQ or BTC-USD ETH-USD")
    lab.add_argument("--market", choices=["crypto", "us", "in"], default=None)
    lab.add_argument("--strategy", default="ma_crossover")
    lab.add_argument("--param", action="append", default=[], help="name=value")
    lab.add_argument("--folds", type=int, default=4)
    lab.add_argument("--pair", nargs=2, default=None, help="two settings for the sensitivity heat map")
    lab.add_argument("--book", default=None, help="e.g. trading-crypto (Monte Carlo)")
    lab.add_argument("--horizon", type=int, default=21)
    lab.add_argument("--paths", type=int, default=5000)
    lab.add_argument("--json", action="store_true", help="print the full result as JSON")
    args = p.parse_args(argv)

    settings, cfg = _load()
    setup_logging(settings.log_level, args.name if args.cmd == "service" else args.cmd)

    if args.cmd == "db-init":
        asyncio.run(_db_init(settings))
    elif args.cmd == "run":
        asyncio.run(_db_init(settings))
        try:
            asyncio.run(_run_service("supervisor", settings, cfg))
        except KeyboardInterrupt:
            pass
    elif args.cmd == "service":
        try:
            asyncio.run(_run_service(args.name, settings, cfg))
        except KeyboardInterrupt:
            pass
    elif args.cmd == "backfill":

        async def _bf() -> None:
            from trading_ai.marketdata.service import MarketDataService

            engine = make_engine(settings.database_url)
            await init_db(engine)
            svc = MarketDataService(cfg, make_session_factory(engine))
            print(await svc.backfill())
            await svc.client.close()
            await engine.dispose()

        asyncio.run(_bf())
    elif args.cmd == "status":
        asyncio.run(_status(settings))
    elif args.cmd == "check-config":
        from trading_ai.risk.limits import load_limits

        limits, digest = load_limits(settings.risk_limits_path)
        print(
            f"app config OK: {len(cfg.market_data.symbols)} symbols, "
            f"{cfg.market_data.candle_interval_minutes}m candles"
        )
        print(f"risk limits OK sha256={digest}")
        print(json.dumps(limits.model_dump(), indent=2))
        from trading_ai.llm.providers import resolve_llm

        llm = resolve_llm(settings)
        if llm.provider and llm.api_key:
            print(f"AI model: {llm.label} / {llm.model} ({'free tier' if llm.free else 'paid'})")
        else:
            print("AI model: none configured (rules-only mode)")
    elif args.cmd == "rollback-check":
        return asyncio.run(_rollback_check(settings))
    elif args.cmd == "llm-test":
        return asyncio.run(_llm_test(settings, cfg))
    elif args.cmd == "markets":
        return asyncio.run(_markets_scan(cfg))
    elif args.cmd == "hash-password":
        return _hash_password()
    elif args.cmd == "kill-switch":
        return asyncio.run(_kill_switch(settings, args.action))
    elif args.cmd == "jarvis-token":
        return asyncio.run(_jarvis_token(settings, args.action))
    elif args.cmd == "strategy":
        return asyncio.run(_strategy(settings, args.action, args.version_id))
    elif args.cmd == "backtest":
        return asyncio.run(_backtest(settings, cfg, args.strategy, args.param))
    elif args.cmd == "lab":
        return asyncio.run(_lab(settings, args))
    return 0


def build_llm_client(settings: Settings, cfg: AppConfig, usage: Any = None) -> Any:
    from trading_ai.llm.budget_store import SharedBudget
    from trading_ai.llm.grok import LLMClient
    from trading_ai.llm.providers import resolve_llm

    r = resolve_llm(settings)
    shared = SharedBudget(settings.llm_budget_db_path) if settings.llm_budget_db_path else None
    return LLMClient(
        r.api_key,
        r.base_url,
        r.model,
        cfg.llm,
        usage,
        provider=r.provider,
        label=r.label,
        extra_params=r.extra,
        shared_budget=shared,
    )


def _dashboard_hash(settings: Settings) -> str | None:
    """Decode DASHBOARD_PASSWORD_HASH_B64. Base64 keeps the '$' characters of the hash out of .env."""
    if not settings.dashboard_password_hash_b64:
        return None
    raw = settings.dashboard_password_hash_b64.get_secret_value()
    try:
        return base64.b64decode(raw, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as e:
        raise SystemExit("DASHBOARD_PASSWORD_HASH_B64 is not valid base64 text.") from e


def _hash_password() -> int:
    """Read one password from stdin and print its Argon2id hash. Nothing is logged or stored."""
    from trading_ai.api.security import hash_password

    password = sys.stdin.readline().rstrip("\r\n")
    if len(password) < 12:
        print("password must be at least 12 characters", file=sys.stderr)
        return 2
    print(hash_password(password))
    return 0


async def _markets_scan(cfg: AppConfig) -> int:
    from trading_ai.marketdata.discovery import scan
    from trading_ai.marketdata.kraken import KrakenPublicClient

    client = KrakenPublicClient(timeout=cfg.market_data.request_timeout_seconds)
    try:
        reports = await scan(client, cfg.market_data.discovery)
    finally:
        await client.close()
    print(f"{'pair':<12}{'ws name':<12}{'status':<9}{'24h vol (quote)':>18}{'spread':>9}  verdict")
    for r in reports:
        vol = f"{r.quote_volume_24h:,.0f}" if r.quote_volume_24h is not None else "-"
        spr = f"{r.spread_pct:.3%}" if r.spread_pct is not None else "-"
        verdict = "ELIGIBLE" if r.eligible else "; ".join(r.reasons)
        print(f"{_show(r.pair):<12}{_show(r.wsname):<12}{_show(r.status):<9}{vol:>18}{spr:>9}  {_show(verdict)}")
    print("Read-only. Trading stays limited to config/app.yaml and risk_limits.yaml.")
    return 0


async def _llm_test(settings: Settings, cfg: AppConfig) -> int:
    from trading_ai.llm.grok import LLMUnavailable

    client = build_llm_client(settings, cfg)
    try:
        if not client.enabled:
            print("No AI model configured (rules-only mode). Set LLM_PROVIDER and LLM_API_KEY.")
            return 1
        print(f"Testing {client.label} / {client.model} ...")
        try:
            r = await client.complete_json(
                "Reply with a JSON object only.", 'Return {"ok": true, "word": "hello"}'
            )
            print(
                f"OK: {_show(json.dumps(r.content, ensure_ascii=True)[:500])}  "
                f"({r.prompt_tokens}+{r.completion_tokens} tokens, "
                f"{r.latency_ms} ms)"
            )
            return 0
        except LLMUnavailable as e:
            print(f"FAILED: {_show(e)}")
            try:
                models = await client.list_models()
                print(f"Models this key can use ({len(models)}): " + _show(", ".join(models[:40])))
                print("Set LLM_MODEL to one of these if the default is not available.")
            except Exception as e2:  # noqa: BLE001
                print(f"Could not list models either ({type(e2).__name__}); check the API key.")
            return 1
    finally:
        await client.close()


async def _rollback_check(settings: Settings) -> int:
    from trading_ai.core.rollback import report, short_rollback_blockers

    rep = report(await _with_session(settings, short_rollback_blockers))
    if rep["safe"]:
        print(f"rollback OK: no short positions or short orders (images at or before {rep['pre_short_commit']} "
              "also need deploy/rollback/pre-short-market_limits.yaml)")
        return 0
    print("rollback NOT safe: images without short selling cannot see these")
    for b in rep["blockers"]:
        print(f"  - {b}")
    return 1


async def _kill_switch(settings: Settings, action: str) -> int:
    from trading_ai.core.ops import KILL_SWITCH, TRADING_PAUSED, get_state, set_state
    from trading_ai.core.timeutil import now_ts

    async def fn(s: Any) -> None:
        if action == "status":
            print("kill_switch:", await get_state(s, KILL_SWITCH))
            print("trading_paused:", await get_state(s, TRADING_PAUSED))
        elif action == "reset":
            from sqlalchemy import select

            from trading_ai.core.models import Account, MarketSnapshot, Position

            await set_state(s, KILL_SWITCH, {"active": False, "reset_at": now_ts()}, "human_cli")
            acct = await s.get(Account, 1)
            if acct:
                marks = {
                    m.symbol: (m.bid + m.ask) / 2
                    for m in (await s.execute(select(MarketSnapshot))).scalars()
                }
                equity = acct.cash + sum(
                    p.qty * marks.get(p.symbol, p.avg_price)
                    for p in (await s.execute(select(Position))).scalars()
                )
                # re-baseline drawdown and daily-loss measurement from current equity
                acct.peak_equity = acct.day_start_equity = equity
                print(f"kill switch reset; drawdown re-baselined at equity {equity:.2f}")
        elif action == "resume-trading":
            await set_state(
                s,
                TRADING_PAUSED,
                {"active": False, "resumed_by": "human_cli", "ts": now_ts()},
                "human_cli",
            )
            print("trading_paused cleared")

    await _with_session(settings, fn)
    return 0


async def _jarvis_token(settings: Settings, action: str) -> int:
    """The token JARVIS uses for GET /api/jarvis/v1/status (read only; api/jarvis_feed.py). Only its hash is kept, and
    only here is it written: no route can make, change or show it. `new` replaces any earlier token."""
    import secrets

    from trading_ai.api.jarvis_feed import TOKEN_PREFIX, TOKEN_STATE, token_hash
    from trading_ai.core.ops import get_state, set_state
    from trading_ai.core.timeutil import iso, now_ts

    async def fn(s: Any) -> int:
        if action == "new":
            token = TOKEN_PREFIX + secrets.token_urlsafe(32)
            await set_state(s, TOKEN_STATE, {"sha256": token_hash(token), "created_at": now_ts()}, "human_cli")
            print("New read-only token for JARVIS (shown once; any earlier one stops working):")
            print(token)
            print("In JARVIS, type /trading and paste it with this dashboard's address.")
        elif action == "revoke":
            await set_state(s, TOKEN_STATE, {"sha256": "", "revoked_at": now_ts()}, "human_cli")
            print("The JARVIS token is revoked: the status feed refuses every call until a new one is made.")
        else:
            st = await get_state(s, TOKEN_STATE) or {}
            print(f"JARVIS token made {iso(st['created_at'])}" if st.get("sha256") and st.get("created_at")
                  else "No JARVIS token: the status feed refuses every call.")
        return 0

    return int(await _with_session(settings, fn))


async def _strategy(settings: Settings, action: str, version_id: int | None) -> int:
    from trading_ai.core.models import StrategyVersion
    from trading_ai.strategies import registry

    async def fn(s: Any) -> int:
        if action == "list":
            for v in await registry.list_versions(s):
                print(
                    f"v{v.id:<4} {v.status:<17} {v.strategy_name:<16} by={v.created_by:<10} "
                    f"{json.dumps(v.params)}"
                )
            return 0
        if action == "rollback":
            prev = await registry.rollback(s, "manual rollback", "human_cli")
            print(f"reinstated v{prev.id}" if prev else "nothing to roll back to")
            return 0
        if version_id is None:
            print("version_id required", file=sys.stderr)
            return 2
        if action == "approve":
            cur = await s.get(StrategyVersion, version_id)
            if cur is None:
                print(f"v{version_id} not found", file=sys.stderr)
                return 2
            if cur.status != registry.PENDING_APPROVAL:
                print(
                    f"v{version_id} is {cur.status}. Only versions that passed shadow testing "
                    "(pending_approval) can be approved.",
                    file=sys.stderr,
                )
                return 2
            v = await registry.promote(s, version_id, "approved by human", "human_cli")
            print(f"v{v.id} is now champion")
        elif action == "reject":
            await registry.set_status(
                s, version_id, registry.REJECTED, "rejected by human", "human_cli"
            )
            print(f"v{version_id} rejected")
        return 0

    return int(await _with_session(settings, fn))


async def _lab(settings: Settings, args: argparse.Namespace) -> int:
    from pydantic import ValidationError

    from trading_ai.lab.data import LabError
    from trading_ai.lab.service import LabRequest, run_tool
    from trading_ai.markets.fees import load_fee_schedules
    from trading_ai.risk.limits import load_limits

    try:
        params = {k: float(v) for k, v in (x.split("=", 1) for x in args.param)}
        req = LabRequest(tool=args.tool, symbols=args.symbols, market=args.market, strategy=args.strategy,
                         params=params, folds=args.folds, pair=args.pair,
                         book=args.book.replace("-", ":", 1) if args.book else None,
                         horizon=args.horizon, paths=args.paths)
    except (ValueError, ValidationError) as e:
        print(f"bad request: {_show(e)}", file=sys.stderr)
        return 2
    limits, _ = load_limits(settings.risk_limits_path)
    engine = make_engine(settings.database_url)
    try:
        out = await run_tool(make_session_factory(engine), req, limits,
                             load_fee_schedules(settings.fee_schedules_path))
    except LabError as e:
        print(f"lab: {_show(e)}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    if args.json:
        print(json.dumps(out, indent=1))
        return 0
    brief = {k: v for k, v in out.items() if "curve" not in k and k not in ("fan", "folds", "sweeps", "heatmap")}
    if "results" in brief:
        brief["results"] = [{k: v for k, v in x.items() if "curve" not in k} for x in brief["results"]]
    print(json.dumps(brief, indent=1))
    return 0


async def _backtest(settings: Settings, cfg: AppConfig, name: str | None, params: list[str]) -> int:
    from trading_ai.agents.data import load_candles
    from trading_ai.backtest.engine import BacktestParams, load_simulation_limits, run_backtest
    from trading_ai.strategies import build_strategy

    kv = dict(x.split("=", 1) for x in params)
    strat = build_strategy(name or cfg.strategy.default_strategy, kv)
    md = cfg.market_data

    async def fn(s: Any) -> dict[str, Any]:
        return {
            sym: await load_candles(s, sym, md.candle_interval_minutes, 100_000)
            for sym in md.symbol_names
        }

    candles = await _with_session(settings, fn)
    bp = BacktestParams(
        cfg.portfolio.starting_cash,
        cfg.execution.taker_fee_bps,
        cfg.execution.extra_slippage_bps,
        cfg.strategy.rebalance_threshold,
        md.bars_per_year,
    )
    res = run_backtest(
        strat,
        candles,
        load_simulation_limits(settings.risk_limits_path),
        bp,
        start=strat.warmup_bars,
    )
    print(json.dumps({"strategy": strat.name, "params": strat.params, **res.metrics}, indent=2))
    print("Note: backtests are simulations on past data and do not predict future returns.")
    return 0
