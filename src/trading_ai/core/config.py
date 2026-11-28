"""Non-secret application configuration loaded from config/app.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SymbolConfig(_Cfg):
    symbol: str
    kraken_pair: str


class DiscoveryConfig(_Cfg):
    """Pair discovery filters. Read-only: it never changes what is traded.

    `enabled` lets the orchestrator run the scan every `market_scan_minutes`. The
    `trading-ai markets scan` command always works, whatever this flag says.
    """

    enabled: bool = False
    quote: str = "USD"
    min_quote_volume_24h: float = Field(1_000_000, ge=0)
    max_spread_pct: float = Field(0.005, gt=0, lt=1)
    top_n: int = Field(25, gt=0)
    # Stablecoins and fiat are not crypto trading targets.
    exclude_bases: tuple[str, ...] = (
        "USDT", "USDC", "DAI", "PYUSD", "TUSD", "EUR", "GBP", "CAD", "AUD", "JPY", "CHF"
    )


class MarketDataConfig(_Cfg):
    symbols: tuple[SymbolConfig, ...]
    candle_interval_minutes: int = Field(5, gt=0)
    poll_seconds: int = Field(15, gt=0)
    book_depth: int = Field(10, gt=0, le=500)
    stale_after_seconds: int = Field(120, gt=0)
    request_timeout_seconds: float = Field(10, gt=0)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)

    @property
    def bars_per_year(self) -> float:
        return 525_600 / self.candle_interval_minutes

    @property
    def symbol_names(self) -> list[str]:
        return [s.symbol for s in self.symbols]


class ExecutionConfig(_Cfg):
    taker_fee_bps: float = Field(80, ge=0)  # Kraken Tier 1 taker 0.80% (Kraken Pro fees page); see config/kraken_fee_schedule.yaml
    extra_slippage_bps: float = Field(2, ge=0)


class PortfolioConfig(_Cfg):
    starting_cash: float = Field(10_000, gt=0)
    quote_currency: str = "USD"


class StrategyConfig(_Cfg):
    default_strategy: str = "trend_following"
    rebalance_threshold: float = Field(0.02, ge=0, lt=1)


class ScheduleConfig(_Cfg):
    orchestrator_cycle_seconds: int = 20
    risk_loop_seconds: int = 2
    snapshot_seconds: int = 60
    market_analyst_llm_minutes: int = 60
    sentiment_minutes: int = 120
    evaluator_minutes: int = 60
    evaluator_llm_minutes: int = 360
    researcher_minutes: int = 360
    promotion_check_minutes: int = 60
    ops_agent_minutes: int = 15
    portfolio_minutes: int = 5  # read-only exposure check
    market_scan_minutes: int = 60  # read-only pair discovery (public API calls)


class LLMConfig(_Cfg):
    enabled: bool = True
    temperature: float = 0.2
    timeout_seconds: float = 60
    daily_token_budget: int = 150_000
    max_requests_per_day: int = 250
    circuit_breaker_failures: int = 3
    circuit_breaker_cooldown_seconds: int = 600
    cache_ttl_seconds: int = 300
    sentiment_max_age_minutes: int = 180


class EvaluationConfig(_Cfg):
    min_history_bars: int = 600
    walk_forward_folds: int = Field(3, ge=1)
    min_trades_backtest: int = 4
    min_sharpe_improvement: float = 0.10
    max_drawdown_tolerance: float = 1.10
    shadow_min_hours: float = 48
    shadow_min_trades: int = 3
    shadow_max_days: float = 7
    require_human_approval: bool = True
    rollback_min_hours: float = 6
    rollback_drawdown_pct: float = 0.05
    max_challengers: int = 3


class SupervisorConfig(_Cfg):
    check_seconds: int = 15
    heartbeat_timeout_seconds: int = 180
    max_restarts_per_hour: int = 10
    restart_backoff_seconds: int = 5
    error_window_minutes: int = 10
    error_threshold: int = 20
    services: tuple[str, ...] = ("marketdata", "risk", "orchestrator", "api")


class PipelineConfig(_Cfg):
    """Stage 3 shadow pipeline. Off by default. Shadow only: it never opens trades and never writes trading_ai.db."""

    enabled: bool = False
    # GDELT refused every request during testing (429, timeouts). Off by default; it never gates a decision alone.
    gdelt_enabled: bool = False
    # Alpha Vantage free tier: 25 requests a day. Keep this many back for candidate-specific queries.
    alpha_candidate_reserve: int = Field(5, ge=0, le=25)
    cycle_seconds: int = Field(300, ge=60)
    universe_refresh_hours: float = Field(24, gt=0)
    max_scan_symbols: int = Field(40, ge=1, le=200)
    candle_interval_min: int = Field(5, ge=1)
    memory_floor_mb: int = Field(150, ge=50)
    learning_enabled: bool = False
    weekly_summary_days: float = Field(7, gt=0)
    # Estimated costs, not measured. Kraken Pro page Tier 1 taker is 0.80% (sources disagree; see design R5).
    assumed_taker_fee: float = Field(0.0080, ge=0, lt=0.05)
    # Daily AI ceilings for the pipeline, enforced before each call through the shared LLM budget file
    # (design R12). Set from the DELAYED-NEWS measurement of 2026-11-10 (NewsData.io, about 12 hours old):
    # STRATEGIST choice about 264 tokens and 1 request; NEWS triage about 872 tokens for 10 headlines (up to about
    # 1,750 for 20); SKEPTIC about 1,000 tokens and 1 request.
    groq_reviews_per_day: int = Field(40, ge=0)   # STRATEGIST calls: <= ~10,600 tokens, 40 requests
    groq_triage_per_day: int = Field(12, ge=0)    # NEWS triage calls: <= ~21,000 tokens, 12 requests
    gemini_requests_per_day: int = Field(60, ge=0)  # SKEPTIC; free-tier limits unverified, billing off
    gemini_daily_token_budget: int = Field(100_000, ge=0)


Effort = Literal["low", "medium", "high", "xhigh"]


class RoleConfig(_Cfg):
    model: str = "grok-4.7"
    effort: Effort = "medium"
    escalation_effort: Effort | None = None  # one re-run at this effort on a material conflict
    timeout_seconds: float = Field(60, gt=0, le=600)
    max_output_tokens: int = Field(3000, ge=256, le=32000)  # includes reasoning tokens


def _default_roles() -> dict[str, RoleConfig]:
    return {
        "scout": RoleConfig(effort="low", max_output_tokens=1200, timeout_seconds=40),
        "news": RoleConfig(effort="low", escalation_effort="medium", max_output_tokens=2500, timeout_seconds=90),
        "chart": RoleConfig(effort="medium"),
        "strategist": RoleConfig(effort="medium"),
        "skeptic": RoleConfig(effort="medium", escalation_effort="high", max_output_tokens=4000),
        "lead": RoleConfig(effort="medium", escalation_effort="high", max_output_tokens=4000,
                           timeout_seconds=90),
    }


class ModelPrice(_Cfg):
    input_per_m: float = Field(ge=0)
    cached_input_per_m: float = Field(ge=0)
    output_per_m: float = Field(ge=0)


class DeskConfig(_Cfg):
    """Six-role Grok desk. Prices from docs.x.ai/developers/pricing (checked 2026-11-13)."""

    enabled: bool = True
    # grok_bot = your Grok plan's Grok Bot routine reviews decisions (no API key, plan usage);
    # xai_api  = the paid xAI Responses API (XAI_API_KEY), per-role effort and USD caps below.
    # rules    = no AI at all: code screens, sizes and decides (the strategy the replay evaluates).
    provider: Literal["grok_bot", "xai_api", "rules"] = "grok_bot"
    # Grok Bot runs come out of the SAME pool as the owner's own Grok work.
    grok_bot_max_reviews_per_day: int = Field(24, ge=0, le=500)    # routine runs per UTC day
    # routine runs per ISO week; None = no weekly limit (0 = no runs at all)
    grok_bot_max_reviews_per_week: int | None = Field(None, ge=0, le=2000)
    grok_bot_batch_minutes: int = Field(30, ge=1, le=1440)  # at most one run per window; it reviews everything waiting
    grok_bot_review_investing: bool = True  # Grok Bot reviews scheduled purchases/rebalances (about 1 run/book/week)
    grok_bot_opportunity_pct: float = Field(0.05, ge=0, le=0.25)  # max extra "opportunity" buys per review (book equity)
    grok_bot_min_horizon_days: int = Field(30, ge=7, le=3650)  # an opportunity thesis must be at least this long
    grok_bot_only_when_rules_act: bool = True  # the Bot can only skip/shrink: never spend a run when rules say skip
    grok_bot_deadline_trading_minutes: int = Field(20, ge=2, le=240)
    grok_bot_deadline_investing_minutes: int = Field(360, ge=10, le=2880)
    base_url: str = "https://api.x.ai/v1"
    roles: dict[str, RoleConfig] = Field(default_factory=_default_roles)
    prices: dict[str, ModelPrice] = Field(default_factory=lambda: {
        "grok-4.7": ModelPrice(input_per_m=2.0, cached_input_per_m=0.5, output_per_m=6.0),
    })
    web_search_per_call_usd: float = Field(0.005, ge=0)  # $5 / 1k calls
    estimated_searches_per_news_call: int = Field(3, ge=1, le=20)
    per_decision_usd: float = Field(0.30, ge=0)
    daily_usd: float = Field(3.0, ge=0)
    monthly_usd: float = Field(40.0, ge=0)
    attempts_per_call: int = Field(2, ge=1, le=4)  # each attempt reserves budget separately
    news_fresh_minutes_trading: int = Field(120, ge=5)
    news_fresh_minutes_investing: int = Field(1440, ge=30)
    news_allowed_domains: tuple[str, ...] = ()  # empty = model chooses; max 5 used
    decision_expiry_minutes_trading: int = Field(60, ge=5, le=1440)
    decision_expiry_minutes_investing: int = Field(1440, ge=60, le=10080)
    max_consecutive_losses: int = Field(4, ge=1, le=50)  # trading circuit breaker
    loss_cooldown_hours: float = Field(24, ge=0)
    backup_provider: Literal["", "groq", "gemini"] = ""  # JSON roles only; never search
    job_lease_seconds: int = Field(600, ge=30)
    scan_seconds: int = Field(30, ge=5)


# Big, heavily traded US ETFs and stocks with plain tickers (tight IEX quotes). Automatic US books
# choose from these (plus anything a book already holds); the hard limits still decide eligibility.
DEFAULT_US_UNIVERSE = (
    "US:SPY", "US:IVV", "US:VOO", "US:VTI", "US:QQQ", "US:IWM", "US:DIA", "US:EFA", "US:EEM", "US:TLT",
    "US:IEF", "US:GLD", "US:XLF", "US:XLV", "US:XLE",
    "US:AAPL", "US:MSFT", "US:NVDA", "US:AMZN", "US:GOOGL", "US:META", "US:AVGO", "US:TSLA", "US:JPM",
    "US:LLY", "US:V", "US:XOM", "US:UNH", "US:COST", "US:WMT",
)


class MarketsConfig(_Cfg):
    """Data sources per market. Eligibility is decided by risk_limits.yaml, not here."""

    crypto_universe_refresh_hours: float = Field(24, gt=0)
    crypto_max_tracked: int = Field(60, ge=1, le=500)  # symbols polled for books/candidates
    us_enabled: bool = True  # needs TIINGO_API_KEY
    us_poll_seconds: int = Field(90, ge=30)  # 50 requests/hour free tier: keep watchlists small
    us_max_symbols: int = Field(30, ge=1, le=500)
    # Candidates for automatic US books: daily history only (1 request per symbol per day, no quotes).
    us_universe: list[str] = Field(default_factory=lambda: list(DEFAULT_US_UNIVERSE), max_length=40)
    in_enabled: bool = True  # NSE bhavcopy, no key
    in_fetch_hour_ist: int = Field(19, ge=16, le=23)
    fx_enabled: bool = True  # USD/INR reference rate (ECB via Frankfurter), no key
    reporting_currency: Literal["USD", "INR"] = "USD"


class InstitutionConfig(_Cfg):
    cik: int = Field(gt=0)  # SEC filer id
    name: str = Field(min_length=1, max_length=60)
    kind: Literal["conviction", "insurer", "bank", "investment_bank"] = "bank"
    # How much its quarter-on-quarter changes count. Bank 13Fs are mostly client accounts and hedges.
    weight: float = Field(1.0, ge=0, le=5)


DEFAULT_INSTITUTIONS = (
    {"cik": 1067983, "name": "Berkshire Hathaway", "kind": "conviction", "weight": 2.0},
    {"cik": 1096343, "name": "Markel Group", "kind": "conviction", "weight": 1.5},
    {"cik": 60086, "name": "Loews", "kind": "conviction", "weight": 1.5},
    {"cik": 1137774, "name": "Prudential Financial", "kind": "insurer", "weight": 1.0},
    {"cik": 899051, "name": "Allstate", "kind": "insurer", "weight": 1.0},
    {"cik": 86312, "name": "Travelers", "kind": "insurer", "weight": 1.0},
    {"cik": 886982, "name": "Goldman Sachs", "kind": "investment_bank", "weight": 0.5},
    {"cik": 895421, "name": "Morgan Stanley", "kind": "investment_bank", "weight": 0.5},
    {"cik": 19617, "name": "JPMorgan Chase", "kind": "bank", "weight": 0.5},
    {"cik": 70858, "name": "Bank of America", "kind": "bank", "weight": 0.5},
    {"cik": 831001, "name": "Citigroup", "kind": "bank", "weight": 0.5},
    {"cik": 72971, "name": "Wells Fargo", "kind": "bank", "weight": 0.5},
)


class SmartMoneyConfig(_Cfg):
    """Public disclosures used as tips: US House members' trades and big institutions' 13F holdings.

    Both are delayed (trades up to 45 days, 13F up to 45 days after quarter end), so they nudge the
    ranking of automatic US picks and inform the desk; they never bypass a hard limit."""

    enabled: bool = True
    house_enabled: bool = True
    house_lookback_days: int = Field(120, ge=14, le=400)
    house_refresh_hours: float = Field(6, gt=0)
    house_reports_per_step: int = Field(20, ge=1, le=200)
    sec_enabled: bool = True  # also needs SEC_USER_AGENT (the owner's contact) in the environment
    sec_refresh_hours: float = Field(24, gt=0)
    institutions: list[InstitutionConfig] = Field(
        default_factory=lambda: [InstitutionConfig(**i) for i in DEFAULT_INSTITUTIONS], max_length=40)
    signal_window_days: int = Field(90, ge=7, le=365)  # disclosures newer than this count
    pick_weight: float = Field(0.3, ge=0, le=1)  # max share a tip can add to / take from a pick's score
    max_extra_candidates: int = Field(10, ge=0, le=30)  # tipped US symbols added to the candidate list
    repick_days: float = Field(7, ge=1, le=91)  # earliest re-pick of an automatic book when tips change


class JarvisFeedConfig(_Cfg):
    """The read-only JARVIS status feed (api/jarvis_feed.py).

    live_status: also send the real-money *shadow* status (off by default). Turning it off stops it at once,
    with no code change; the feed then sends `"live": null`."""

    live_status: bool = False


class AppConfig(_Cfg):
    market_data: MarketDataConfig
    execution: ExecutionConfig = ExecutionConfig()
    portfolio: PortfolioConfig = PortfolioConfig()
    strategy: StrategyConfig = StrategyConfig()
    schedule: ScheduleConfig = ScheduleConfig()
    llm: LLMConfig = LLMConfig()
    evaluation: EvaluationConfig = EvaluationConfig()
    supervisor: SupervisorConfig = SupervisorConfig()
    pipeline: PipelineConfig = PipelineConfig()
    desk: DeskConfig = DeskConfig()
    markets: MarketsConfig = MarketsConfig()
    smart_money: SmartMoneyConfig = SmartMoneyConfig()
    jarvis_feed: JarvisFeedConfig = JarvisFeedConfig()


LOCAL_SUFFIX = ".local.yaml"


def local_overlay_path(path: Path) -> Path:
    """`config/app.yaml` -> `config/app.local.yaml`: the owner's own changes, kept beside the shipped file.

    The overlay is git-ignored, so it is never in a deploy bundle and an update never overwrites or deletes it
    (deploy/deploy.ps1 unpacks `git archive HEAD` over the server folder). Hard limits are not overlaid: the
    risk, market and live limit files are separate and load only from their own paths.
    """
    return path.with_name(path.name.removesuffix(".yaml") + LOCAL_SUFFIX)


def _merge(base: Any, over: Any) -> Any:
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = _merge(base[k], v) if k in base else v
        return out
    return over  # scalars and lists replace


def load_app_config(path: Path) -> AppConfig:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    local = local_overlay_path(path)
    if local.is_file():
        with open(local, encoding="utf-8") as f:
            over = yaml.safe_load(f) or {}
        if not isinstance(over, dict):
            raise ValueError(f"{local} must be a mapping of app.yaml keys")
        data = _merge(data, over)
    return AppConfig.model_validate(data)
