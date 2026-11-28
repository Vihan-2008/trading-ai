"""Structural safety guarantees, enforced as tests.

1. AI layers (agents, llm, orchestrator) never import the risk package directly.
2. The risk package never imports AI layers or strategies.
3. No module contains exchange authentication or order-placement code.
4. Nothing in src writes to the risk limits file.
5. No hard-coded secrets in the source tree.
6. Trading mode can only be "paper".
7. Real money (docs/LIVE_TRADING_DESIGN.md, section 8) lives only in `trading_ai.live`: a separate executor nobody else
   imports, never started by the supervisor, with no network code and no stage above "shadow" in this phase.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from trading_ai.core.settings import Settings
from trading_ai.marketdata.kraken import ALLOWED_ENDPOINTS, KrakenPublicClient, MarketDataError

SRC = Path(__file__).resolve().parents[1] / "src" / "trading_ai"


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


def _files(sub: str) -> list[Path]:
    return sorted((SRC / sub).rglob("*.py"))


@pytest.mark.parametrize("pkg", ["agents", "llm", "orchestrator", "desk", "forecast", "modes", "fund"])
def test_ai_layers_do_not_import_risk(pkg: str) -> None:
    for f in _files(pkg):
        bad = {m for m in _imports(f) if m == "trading_ai.risk" or m.startswith("trading_ai.risk.")}
        assert not bad, f"{f} imports {bad}"


def test_fund_layer_is_pure() -> None:
    """fund/ is policy and arithmetic: no services, no AI, no database code (the ledger applies it)."""
    forbidden = ("trading_ai.agents", "trading_ai.llm", "trading_ai.orchestrator", "trading_ai.strategies",
                 "trading_ai.lab", "trading_ai.research", "trading_ai.desk", "trading_ai.core.db", "sqlalchemy")
    for f in _files("fund"):
        bad = {m for m in _imports(f) if m.startswith(forbidden)}
        assert not bad, f"{f} imports {bad}"


def test_risk_does_not_import_ai_or_strategies() -> None:
    forbidden = (
        "trading_ai.agents",
        "trading_ai.llm",
        "trading_ai.orchestrator",
        "trading_ai.strategies",
    )
    for f in _files("risk"):
        bad = {m for m in _imports(f) if m.startswith(forbidden)}
        assert not bad, f"{f} imports {bad}"


FORBIDDEN_TRADING_PATTERNS = [
    r"AddOrder",
    r"CancelOrder",
    r"/private/",
    r"API-Sign",
    r"API-Key",
    r"create_order",
    r"place_order",
    r"submit_order",
    r"\bccxt\b",
    r"binance\.client",
    r"(?i)withdraw",
]


def test_no_real_trading_code() -> None:
    for f in SRC.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        for pat in FORBIDDEN_TRADING_PATTERNS:
            assert not re.search(pat, text), f"{f} matches forbidden pattern {pat!r}"


def test_only_public_endpoints_allowed() -> None:
    # Public, read-only market data only. Changing this set is a deliberate safety decision.
    assert ALLOWED_ENDPOINTS == {"OHLC", "Ticker", "Depth", "Time", "AssetPairs"}


async def test_client_refuses_private_endpoint() -> None:
    client = KrakenPublicClient()
    with pytest.raises(MarketDataError):
        await client._get("Balance", {})
    await client.close()


def test_nothing_writes_risk_limits() -> None:
    for f in SRC.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        assert not re.search(
            r"risk_limits[^\n]*(write_text|write_bytes|open\([^)]*['\"]w)", text
        ), f
        assert "yaml.dump" not in text and "yaml.safe_dump" not in text, f


SECRET_PATTERNS = [
    r"xai-[A-Za-z0-9]{20,}",
    r"gsk_[A-Za-z0-9]{20,}",
    r"AIza[0-9A-Za-z_-]{30,}",
    r"sk-[A-Za-z0-9]{20,}",
    r"\d{8,10}:[A-Za-z0-9_-]{35}",
    r"discord(app)?\.com/api/webhooks/\d+/\S+",
    r"(?i)api[_-]?key\s*=\s*['\"][A-Za-z0-9]{16,}",
]


def test_no_hardcoded_secrets() -> None:
    root = SRC.parents[1]
    files = [
        *SRC.rglob("*.py"),
        *(root / "tests").rglob("*.py"),
        *(root / "config").rglob("*"),
        *(root / "deploy").rglob("*"),
        root / ".env.example",
    ]
    for f in files:
        if f.is_file():
            text = f.read_text(encoding="utf-8")
            for pat in SECRET_PATTERNS:
                assert not re.search(pat, text), f"possible secret in {f}"


def test_trading_mode_must_be_paper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_MODE", "live")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setenv("TRADING_MODE", "paper")
    assert Settings(_env_file=None).trading_mode == "paper"  # type: ignore[call-arg]


def test_no_live_execution_backend() -> None:
    names = {p.stem for p in (SRC / "execution").glob("*.py")}
    assert names == {"__init__", "paper"}
    subdirs = {p.name for p in (SRC / "execution").iterdir() if p.is_dir() and p.name != "__pycache__"}
    assert not subdirs, f"execution/ must not grow a subpackage: {subdirs}"


def test_lock_file_pins_every_declared_dependency() -> None:
    """requirements.lock is what the Docker image installs. It must pin each declared dependency
    exactly, so builds are reproducible and a dependency cannot drift in unnoticed."""
    import re
    import tomllib

    root = SRC.parents[1]
    declared = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    names = {re.split(r"[<>=!~\[ ]", d, maxsplit=1)[0].lower().replace("_", "-") for d in declared}
    pins = {}
    for line in (root / "requirements.lock").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        assert "==" in line, f"lock line is not an exact pin: {line!r}"
        name, version = line.split("==", 1)
        pins[name.lower().replace("_", "-")] = version
    missing = names - set(pins)
    assert not missing, f"declared but not pinned: {sorted(missing)}"


# ---------------------------------------------------------------- real money (docs/LIVE_TRADING_DESIGN.md, section 8)
LIVE = SRC / "live"
LIVE_FORBIDDEN_IMPORTS = tuple(f"trading_ai.{p}" for p in (
    "agents", "llm", "orchestrator", "desk", "strategies", "research", "lab", "forecast", "api", "supervisor", "risk"))
NETWORK_MODULES = ("httpx", "aiohttp", "requests", "urllib", "socket", "websockets", "http.client", "ssl")


def test_only_live_imports_live() -> None:
    for f in SRC.rglob("*.py"):
        if LIVE in f.parents:
            continue
        bad = {m for m in _imports(f) if m == "trading_ai.live" or m.startswith("trading_ai.live.")}
        assert not bad, f"{f} imports {bad}: nothing outside live/ may import the executor"


def test_jarvis_feed_reads_real_money_only_from_the_projection() -> None:
    """The JARVIS feed's shadow block (shadow-feed-review.md): no executor package, no /api/v2/live route, no writes."""
    feed = SRC / "api" / "jarvis_feed.py"
    mods = _imports(feed)
    assert not {m for m in mods if m.startswith(("trading_ai.live", "trading_ai.api.live_view"))}, mods
    text = feed.read_text(encoding="utf-8")
    assert "LiveHaltRequest" not in text and "halt_requests" not in text


def test_live_imports_no_ai_strategy_or_paper_ledger() -> None:
    for f in sorted(LIVE.rglob("*.py")):
        bad = {m for m in _imports(f) if m.startswith(LIVE_FORBIDDEN_IMPORTS)}
        assert not bad, f"{f} imports {bad}"


def test_supervisor_never_starts_live() -> None:
    from trading_ai.cli import SERVICES

    assert "live" not in SERVICES
    for f in _files("supervisor"):
        assert "trading_ai.live" not in f.read_text(encoding="utf-8"), f


def test_live_has_no_network_code_in_this_phase() -> None:
    for f in sorted(LIVE.rglob("*.py")):
        bad = {m for m in _imports(f) if m.split(".")[0] in {n.split(".")[0] for n in NETWORK_MODULES} or m in NETWORK_MODULES}
        assert not bad, f"{f} imports network modules {bad}"
    assert {p.name for p in (LIVE / "broker").glob("*.py")} == {"__init__.py", "base.py", "fake.py"}


def test_broker_endpoints_have_no_money_movement() -> None:
    from trading_ai.live.broker.fake import FakeBroker

    assert FakeBroker.ALLOWED_ENDPOINTS == frozenset()
    for f in sorted((LIVE / "broker").glob("*.py")):
        assert not re.search(r"(?i)withdraw|transfer|deposit|funding", f.read_text(encoding="utf-8")), f


def test_max_supported_stage_is_shadow() -> None:
    from trading_ai.live import MAX_SUPPORTED_STAGE

    assert MAX_SUPPORTED_STAGE == "shadow"  # raised only in the phase that adds sending (a visible, reviewed diff)


def test_live_limits_template_is_all_off_and_never_written() -> None:
    from decimal import Decimal

    from trading_ai.live.limits import load_live_limits

    root = SRC.parents[1]
    lim, _ = load_live_limits(root / "config" / "live_limits.yaml")
    for m, ml in lim.markets.items():
        assert ml.enabled is False and ml.max_stage == "off" and ml.adapter is None and not ml.books, m
        assert ml.key_scope_attested is False, m
        for name, value in ml.model_dump().items():
            if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
                assert value == 0, f"{m}.{name} must be 0 in the template"
    for f in SRC.rglob("*.py"):
        text = f.read_text(encoding="utf-8")
        assert not re.search(r"live_limits[^\n]*(write_text|write_bytes|open\([^)]*['\"]w)", text), f


def test_live_secrets_stay_inside_the_executor() -> None:
    root = SRC.parents[1]
    for f in SRC.rglob("*.py"):
        if f != LIVE / "settings.py":
            assert "secrets_dir" not in f.read_text(encoding="utf-8"), f
    settings = (SRC / "core" / "settings.py").read_text(encoding="utf-8").lower()
    for word in ("broker", "live_database", "live_limits", "secrets_dir"):
        assert word not in settings, f"core/settings.py must have no {word!r} field"
    main_files = [root / ".env.example", *root.glob("docker-compose*.yml"),
                  *(p for p in (root / "deploy").iterdir() if p.is_file())]
    for f in main_files:
        text = f.read_text(encoding="utf-8")
        assert not re.search(r"trading-ai-live\s+(run|halt|resume|status|readiness|check-config|flatten|"
                             r"set-sell-code|clear-sell-code|unlock-sell)", text), f
        assert "docker-compose.live" not in text and not re.search(r"bLIVE_(DATABASE_URL|SECRETS_DIR|LIMITS_PATH|JOURNAL_PATH)", text), f


def test_live_orders_are_limit_orders_only() -> None:
    import dataclasses

    from trading_ai.live.broker.base import LiveOrderRequest

    fields = {f.name: f for f in dataclasses.fields(LiveOrderRequest)}
    assert fields["limit_price"].default is dataclasses.MISSING
    for f in sorted(LIVE.rglob("*.py")):
        assert not re.search(r"(?i)market[_ ]order|order_type|\"market\"\s*[,)]", f.read_text(encoding="utf-8")), f


def test_dashboard_can_only_halt_or_sell_live_and_mcp_is_unchanged() -> None:
    """Halt only stops; Sell needs a one-time code that only the executor can check (design doc, section 5.6)."""
    from trading_ai.api.live_view import build_live_router
    from trading_ai.api.mcp import TOOLS

    writes = {r.path for r in build_live_router(None).routes for m in r.methods if m not in ("GET", "HEAD")}  # type: ignore[arg-type,attr-defined]
    assert writes == {"/api/v2/live/halt", "/api/v2/live/sell"}
    assert {t["name"] for t in TOOLS} == {"list_pending_reviews", "get_review_pack", "submit_review"}


def test_paper_side_refuses_live_book_ids() -> None:
    from trading_ai.markets.catalog import split_book

    with pytest.raises(ValueError):
        split_book("live:trading:crypto")
    for f in ("risk/ledger_service.py", "modes/requests.py"):
        assert "is_live_book_id" in (SRC / f).read_text(encoding="utf-8"), f


def test_loosening_live_commands_need_a_terminal() -> None:
    from trading_ai.live import cli

    assert set(cli.HUMAN_ONLY) >= {"resume", "flatten", "set-sell-code", "clear-sell-code", "unlock-sell"}
    with pytest.raises(SystemExit):
        cli.require_terminal("resume", isatty=lambda: False)


def test_sell_code_secrets_stay_inside_the_executor() -> None:
    """The authenticator secret, its link and where it is stored are known to live/ only. The dashboard passes a
    plain 6-digit code and never computes or checks one."""
    for f in SRC.rglob("*"):
        if f.suffix not in (".py", ".js", ".html") or LIVE in f.parents:
            continue
        text = f.read_text(encoding="utf-8")
        assert not re.search(r"(?i)totp|otpauth|sellcode-|sell_code_dir|SellCodeStore", text), f
    for f in sorted(LIVE.rglob("*.py")):
        if f.name not in ("sellcode.py", "cli.py", "executor.py", "settings.py"):
            assert "SellCodeStore" not in f.read_text(encoding="utf-8"), f


def test_goal_never_reaches_trading_code() -> None:
    """The monthly goal is shown and tracked only: nothing that sizes, gates, approves or places a trade may read it."""
    allowed = {SRC / "core" / "models.py", SRC / "core" / "migrate.py", SRC / "api" / "goal_view.py"}
    for f in SRC.rglob("*.py"):
        if f in allowed:
            continue
        text = f.read_text(encoding="utf-8")
        assert not re.search(r"user_goal|UserGoal|goal_view|GOAL_TABLES", text) or f == SRC / "api" / "app.py", f
    from trading_ai.core.models import AGENT_WRITABLE_TABLES

    assert "user_goal" not in AGENT_WRITABLE_TABLES
