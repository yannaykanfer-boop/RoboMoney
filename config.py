import os
from dotenv import load_dotenv

load_dotenv()


def _bool(name, default):
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


API_KEY = os.getenv("ALPACA_API_KEY", "")
SECRET_KEY = os.getenv("ALPACA_SECRET_KEY", "")
PAPER = _bool("ALPACA_PAPER", True)

def _parse_stakes(raw, fallback_amount):
    stakes = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if ":" in part:
            sym, amt = part.split(":", 1)
            stakes[sym.strip().upper()] = float(amt.strip())
        else:
            stakes[part.upper()] = fallback_amount
    return stakes


# STAKES: comma-separated SYMBOL:DOLLARS pairs, e.g. "QQQ:310,NVDA:200,AAPL:200".
# Falls back to the older SYMBOLS + STAKE_PER_SYMBOL (same amount for everyone) if STAKES isn't set.
STAKES = _parse_stakes(
    os.getenv("STAKES", os.getenv("SYMBOLS", "SPY,QQQ")),
    float(os.getenv("STAKE_PER_SYMBOL", "100")),
)
SYMBOLS = list(STAKES.keys())
TOTAL_BUDGET = float(os.getenv("TOTAL_BUDGET", "1000"))
STRATEGY = os.getenv("STRATEGY", "trend").strip().lower()
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "300"))

MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "15"))
COOLDOWN_MINUTES = float(os.getenv("COOLDOWN_MINUTES", "30"))
TREND_BUFFER_PCT = float(os.getenv("TREND_BUFFER_PCT", "0.2"))
# While paused, trading only resumes once a fast/slow gap this large shows up (a real trend, not noise).
PAUSE_RESUME_BUFFER_PCT = float(os.getenv("PAUSE_RESUME_BUFFER_PCT", str(TREND_BUFFER_PCT * 3)))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "5"))
# Downtrend-stop only fires once a position is down at least this many dollars
# AND the trend clears the same buffer as a normal signal — not on any 1-cent dip.
DOWNTREND_STOP_MIN_LOSS_DOLLARS = float(os.getenv("DOWNTREND_STOP_MIN_LOSS_DOLLARS", "15"))
# Portfolio-wide circuit breaker: pause ALL new trading once the whole account
# is down this many dollars from where it started. Existing positions' own
# stop-loss/downtrend-stop still work while paused.
MAX_OVERALL_LOSS_DOLLARS = float(os.getenv("MAX_OVERALL_LOSS_DOLLARS", "30"))
# CRASH agent: never buy a stock that has fallen this % from its high within the recent price
# window (something is happening that a headline score may miss). 0 turns the check off.
CRASH_BLOCK_PCT = float(os.getenv("CRASH_BLOCK_PCT", "3"))
# Assumed cost per trade, shown on the dashboard only — Alpaca itself charges $0 commission.
EST_COST_PER_TRADE = float(os.getenv("EST_COST_PER_TRADE", "1.00"))

DAILY_FAST_MA = 20
DAILY_SLOW_MA = 50
DAILY_BUFFER_PCT = 0.5
DAILY_ACT_WINDOW_MIN = 30
# The daily strategy acts on daily prices, so it should trade at most once per day per stock.
OPENCLOSE_DAYS = 10
if STRATEGY in ("daily", "openclose"):
    COOLDOWN_MINUTES = max(COOLDOWN_MINUTES, 24 * 60)
# ICT setups confirm on a specific 1-minute bar within a narrow 30-min window —
# polling every 5 min (the other strategies' default) would miss most of them.
if STRATEGY == "ict":
    POLL_INTERVAL_SECONDS = min(POLL_INTERVAL_SECONDS, 60)

FAST_MA = 5
SLOW_MA = 20
MEANREV_LOOKBACK = 12
MEANREV_BUY_PCT = 0.97
MEANREV_SELL_PCT = 1.02

# ICT-style strategy: liquidity sweep + SMT divergence vs SPY + market structure shift.
ICT_WINDOW_MINUTES = int(os.getenv("ICT_WINDOW_MINUTES", "30"))  # only act in the first N min after the 9:30 ET open
ICT_REF_SYMBOL = os.getenv("ICT_REF_SYMBOL", "SPY")
ICT_RANGE_BARS = int(os.getenv("ICT_RANGE_BARS", "20"))   # bars used to define the "recent range" that gets swept
ICT_REACTION_BARS = int(os.getenv("ICT_REACTION_BARS", "10"))  # bars after the range to look for sweep + reversal in

# News strategy: reads live headlines per symbol, buys positive news the price hasn't reacted to yet.
NEWS_LOOKBACK_HOURS = float(os.getenv("NEWS_LOOKBACK_HOURS", "24"))
NEWS_HALF_LIFE_HOURS = float(os.getenv("NEWS_HALF_LIFE_HOURS", "6"))
NEWS_BUY_THRESHOLD = float(os.getenv("NEWS_BUY_THRESHOLD", "0.35"))
NEWS_SELL_THRESHOLD = float(os.getenv("NEWS_SELL_THRESHOLD", "-0.25"))
NEWS_MAX_RUNUP_PCT = float(os.getenv("NEWS_MAX_RUNUP_PCT", "1.5"))   # already moved this much = "priced in"
NEWS_PRICE_WINDOW_BARS = int(os.getenv("NEWS_PRICE_WINDOW_BARS", "60"))  # minute bars used for the run-up check

# Extra tickers to read news under. Alpaca files Alphabet's news under GOOG, not GOOGL, so a bot
# trading GOOGL saw no headlines at all. Format: TRADED:EXTRA[|EXTRA2],... ("GOOGL:GOOG").
NEWS_ALIASES = {k.strip().upper(): [x.strip().upper() for x in v.split("|") if x.strip()]
                for k, _, v in (p.partition(":") for p in os.getenv("NEWS_ALIASES", "GOOGL:GOOG").split(","))
                if k.strip() and v.strip()}

# Kelly sizing (news strategy). Uses the bot's own realized win rate/payoff, shrunk
# toward a conservative prior until it has real history. Fractional Kelly (0.25 = quarter
# Kelly) because full Kelly on a noisy edge estimate is a fast way to blow up.
KELLY_FRACTION = float(os.getenv("KELLY_FRACTION", "0.25"))
KELLY_PRIOR_WIN_RATE = float(os.getenv("KELLY_PRIOR_WIN_RATE", "0.55"))
KELLY_PRIOR_PAYOFF = float(os.getenv("KELLY_PRIOR_PAYOFF", "1.0"))
KELLY_PRIOR_TRADES = int(os.getenv("KELLY_PRIOR_TRADES", "20"))
MIN_ORDER_DOLLARS = float(os.getenv("MIN_ORDER_DOLLARS", "1"))
# Cap on the total money the news strategy keeps in the market at once, as % of TOTAL_BUDGET.
# QQQ, AAPL, NVDA and GOOGL move together (QQQ even holds the other three), so they share one cap.
MAX_TOTAL_EXPOSURE_PCT = float(os.getenv("MAX_TOTAL_EXPOSURE_PCT", "40"))
# Exit rules for the news strategy (see exits.py).
NEWS_MAX_HOLD_DAYS = int(os.getenv("NEWS_MAX_HOLD_DAYS", "3"))        # sell after this many trading days...
TRAIL_ACTIVATE_PCT = float(os.getenv("TRAIL_ACTIVATE_PCT", "3"))      # ...or, once up this much,
TRAIL_PCT = float(os.getenv("TRAIL_PCT", "3"))                        # if it falls this much from its high

# ---------------- Operator limits (the six-agent desk's risk rules) ----------------
# These have NO defaults on purpose: the desk never guesses a limit. If one is missing, the bot
# refuses to start and names it (see validate()), and RISK blocks every buy.
def _opt_float(name):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    return float(raw)


MAX_POSITION_PCT = _opt_float("MAX_POSITION_PCT")   # one stock, at cost + new buy, as % of the bot's equity
MAX_EXPOSURE_PCT = _opt_float("MAX_EXPOSURE_PCT")   # all stocks together, as % of the bot's equity
DAILY_LOSS_LIMIT = _opt_float("DAILY_LOSS_LIMIT")   # dollars lost since the day's first run -> kill switch
MAX_DRAWDOWN_PCT = _opt_float("MAX_DRAWDOWN_PCT")   # % below the bot's highest equity -> kill switch
DATA_AGE_LIMIT = _opt_float("DATA_AGE_LIMIT")       # minutes: older price data can't back a buy
TRADING_HOURS = os.getenv("TRADING_HOURS") or None  # "HH:MM-HH:MM", New York time, e.g. "09:45-15:45"
OPERATOR_LIMITS = ("MAX_POSITION_PCT", "MAX_EXPOSURE_PCT", "DAILY_LOSS_LIMIT", "MAX_DRAWDOWN_PCT",
                   "DATA_AGE_LIMIT", "TRADING_HOURS")
# An estimate shown in every trade plan, not a limit: price slippage per fill on a market order.
EST_SLIPPAGE_PCT = float(os.getenv("EST_SLIPPAGE_PCT", "0.05"))


def missing_limits():
    """Names of operator limits that aren't set."""
    return [name for name in OPERATOR_LIMITS if globals().get(name) is None]


def trading_hours():
    """TRADING_HOURS as (start, end) minutes after midnight, New York time. None if unset or invalid."""
    try:
        start, end = (part.strip() for part in TRADING_HOURS.split("-"))
        mins = [int(h) * 60 + int(m) for h, m in (x.split(":") for x in (start, end))]
    except (AttributeError, ValueError):
        return None
    if not 0 <= mins[0] < mins[1] <= 24 * 60:
        return None
    return mins[0], mins[1]


LOG_FILE = "trading_bot.log"
STATE_FILE = "state.json"
AUDIT_DIR = os.getenv("AUDIT_DIR", "")  # LOGGER's files; empty = an "audit" folder next to STATE_FILE


def validate():
    problems = []
    if not API_KEY or not SECRET_KEY:
        problems.append("ALPACA_API_KEY / ALPACA_SECRET_KEY are missing. Copy .env.example to .env and fill them in.")
    if not STAKES:
        problems.append("STAKES (or SYMBOLS) is empty.")
    if any(amt <= 0 for amt in STAKES.values()):
        problems.append("All STAKES amounts must be positive.")
    total = sum(STAKES.values())
    if total > TOTAL_BUDGET:
        problems.append(
            f"Total STAKES (${total:.0f}) exceeds TOTAL_BUDGET (${TOTAL_BUDGET:.0f}). "
            "Lower your STAKES or raise TOTAL_BUDGET in .env if you actually have more to invest."
        )
    if STRATEGY not in ("trend", "meanrev", "daily", "openclose", "ict", "news"):
        problems.append("STRATEGY must be 'trend', 'meanrev', 'daily', 'openclose', 'ict' or 'news'.")
    missing = missing_limits()
    if missing:
        problems.append(f"Operator limits not set: {', '.join(missing)}. The desk never guesses a limit; "
                        "set each one in .env (or the workflow's env block).")
    if TRADING_HOURS and trading_hours() is None:
        problems.append(f"TRADING_HOURS '{TRADING_HOURS}' isn't valid. Use HH:MM-HH:MM in New York time, "
                        "e.g. 09:45-15:45.")
    for name in ("MAX_POSITION_PCT", "MAX_EXPOSURE_PCT", "MAX_DRAWDOWN_PCT"):
        val = globals().get(name)
        if val is not None and not 0 < val <= 100:
            problems.append(f"{name} must be between 0 and 100.")
    for name in ("DAILY_LOSS_LIMIT", "DATA_AGE_LIMIT"):
        val = globals().get(name)
        if val is not None and val <= 0:
            problems.append(f"{name} must be positive.")
    if not 0 < KELLY_FRACTION <= 1:
        problems.append("KELLY_FRACTION must be between 0 and 1 (0.25 = quarter Kelly is recommended).")
    return problems
