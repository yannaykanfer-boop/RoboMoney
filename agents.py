"""The trading desk's agents: one job each, and each one explains itself.

Every agent is a plain function that looks at data and returns a Verdict. None of them touch the
broker, so they're easy to test offline and none of them can place an order. bot.py runs them in
this order for every stock, every cycle, and no stage can be skipped:

    SCOUT     watches price, data age and news; reports what it sees with timestamps and source
              links. Never recommends a trade.
    ANALYST   checks SCOUT's evidence with the chosen strategy and, for a buy, writes the trade plan:
              reason, entry, invalidation, exit, known risks, evidence against. Also watches open
              positions against the exit rules (stop-loss, downtrend, trailing stop, time limit).
    SKEPTIC   tries to reject every buy plan: missing fields, stale or undated data, no sources, a
              stock that is crashing, the same news story behind another bet. A rejection is final.
    RISK      house rules (trading hours, window, cooldown, daily limit, kill switch) and the size:
              Kelly, then the operator's position and exposure limits. May shrink or block a buy,
              never grow it.
    EXECUTOR  desk.py: checks every approval and builds the order from the signed plan, unchanged.
    LOGGER    audit.py: writes everything down in a log that can't be quietly rewritten.

These are rule-based functions, not LLMs. Signals come from the strategy code, not from judgment.
"""

from dataclasses import dataclass, asdict
from datetime import datetime, timezone

import config
import exits
import news
import strategy
from plan import TradePlan, REQUIRED, SIZE_FIELDS

OVERRIDE_TAGS = ("stop-loss", "downtrend-stop", "trailing-stop", "time-limit")
PRICE_SOURCE = "https://data.alpaca.markets/v2/stocks/bars?symbols={symbol}&timeframe=1Min"


@dataclass
class Verdict:
    agent: str        # scout | analyst | skeptic | risk | executor
    action: str       # scout: signal/quiet · analyst: buy/sell/hold · others: ok/veto
    note: str = ""    # plain-English reason, shown on the dashboard
    tag: str = ""     # short machine tag, e.g. "stop-loss" (becomes the trade's reason)

    def to_dict(self):
        return {k: v for k, v in asdict(self).items() if v != ""}


def _iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if t else "unknown time"


def _move_pct(closes):
    return (closes[-1] - closes[0]) / closes[0] * 100 if len(closes) >= 2 and closes[0] else 0.0


def article_link(a):
    return a.get("url") or (f"alpaca-news:{a['id']}" if a.get("id") is not None else None)


# ---------------- SCOUT ----------------

def scout(symbol, strat, closes, series, data_time, now, news_error=None):
    """SCOUT: what's happening with this stock, with timestamps and sources. Returns (Verdict, report).
    The report is the evidence ANALYST and SKEPTIC work from; SCOUT itself never says buy or sell."""
    price = closes[-1] if closes else None
    move = _move_pct(closes)
    sources = [PRICE_SOURCE.format(symbol=symbol)] if closes else []
    age = None if data_time is None else max(0.0, (now - data_time) / 60)
    parts = [f"price ${price:.2f}" if price else "no price", f"{move:+.2f}% over {len(closes)} bars",
             f"last bar {_iso(data_time)}" + (f" ({age:.0f} min old)" if age is not None else "")]
    unusual = abs(move) >= config.NEWS_MAX_RUNUP_PCT
    report = {"symbol": symbol, "t": now, "price": price, "move_pct": round(move, 3), "bars": len(closes),
              "data_time": data_time, "data_age_min": None if age is None else round(age, 1)}
    if strat == "news":
        if news_error:
            parts.append(f"news source unavailable ({news_error})")
            report["news_error"] = str(news_error)[:200]
        else:
            score, n, top = news.sentiment(series, now)
            recent = sorted(series, key=lambda a: a.get("t", 0), reverse=True)[:3]
            links = [x for x in (article_link(a) for a in recent) if x]
            sources += links
            report.update(news_score=round(score, 3), articles=n, top_headline=top,
                          headlines=[{"t": a.get("t"), "headline": (a.get("headline") or "")[:120],
                                      "source": article_link(a)} for a in recent])
            parts.append(f"news score {score:+.2f} from {n} article(s)")
            if top:
                parts.append(f'top: "{top[:70]}"')
            unusual = unusual or score >= config.NEWS_BUY_THRESHOLD or score <= config.NEWS_SELL_THRESHOLD
    report["sources"] = sources
    report["unusual"] = unusual
    return Verdict("scout", "signal" if unusual else "quiet", " · ".join(parts)), report


# ---------------- ANALYST ----------------

def search(strat, closes, series, has_position, ict_ref_bars=None):
    """ANALYST's first step: what the strategy says about this stock (buy / sell / hold) and why."""
    if strat == "ict":
        action = strategy.decide_ict(series, ict_ref_bars, has_position)
        return Verdict("analyst", action, strategy.describe_ict(series, ict_ref_bars))
    if strat == "news":
        action, note = news.decide_news(closes, series, has_position)
        return Verdict("analyst", action, note)
    return Verdict("analyst", strategy.decide(series, has_position), strategy.describe(series))


def exit_rules(strat):
    """The exit logic a plan commits to, in words. Sells later follow exactly these rules."""
    if strat == "news":
        rule = (f"sell when the news score falls to {config.NEWS_SELL_THRESHOLD:+.2f} or lower; after "
                f"{config.NEWS_MAX_HOLD_DAYS} trading days unless the news is still strong; or, once up "
                f"{config.TRAIL_ACTIVATE_PCT:g}%, if it falls {config.TRAIL_PCT:g}% from its high")
    elif strat == "trend":
        rule = (f"sell when the {config.FAST_MA}-bar average crosses below the {config.SLOW_MA}-bar average, "
                f"or once down ${config.DOWNTREND_STOP_MIN_LOSS_DOLLARS:g} with the trend turned down")
    else:
        rule = f"sell when the {strat} strategy signals sell"
    return rule + f"; always sell on the {config.STOP_LOSS_PCT:g}% stop-loss"


def write_plan(symbol, strat, closes, series, found, report, trades, now):
    """ANALYST: turn a buy signal into a full trade plan and sign it as its author."""
    price = closes[-1]
    others = [s for s in config.SYMBOLS if s != symbol]
    stop = price * (1 - config.STOP_LOSS_PCT / 100)
    invalidation = f"price below ${stop:.2f} ({config.STOP_LOSS_PCT:g}% under the ~${price:.2f} entry)"
    risks = ["a rule-based signal; past results don't predict future ones",
             "market order: the fill can be worse than the last price"]
    if others:
        risks.append(f"moves with the desk's other stocks ({', '.join(others)}): one market drop hits all")
    against = []
    move = report.get("move_pct", 0.0)
    if strat == "news":
        score, n = report.get("news_score", 0.0), report.get("articles", 0)
        entry = (f"market buy at about ${price:.2f} now, while the news score is at least "
                 f"{config.NEWS_BUY_THRESHOLD:+.2f} (it is {score:+.2f}) and price is within "
                 f"±{config.NEWS_MAX_RUNUP_PCT:g}% of the window start (it is {move:+.2f}%)")
        invalidation += f", or the news score falls to {config.NEWS_SELL_THRESHOLD:+.2f} or lower"
        risks += ["keyword scoring can misread a headline",
                  "big funds react to news in milliseconds; this desk checks every few minutes"]
        if n < 3:
            against.append(f"only {n} article(s) behind the score")
        if move < 0:
            against.append(f"price is down {move:.2f}% over the window while the news is positive")
        if any("?" in (h.get("headline") or "") for h in report.get("headlines", [])):
            against.append("some headlines are questions (speculation, not news)")
    else:
        entry = f"market buy at about ${price:.2f} now: {found.note}"
        if strat == "trend" and move < 0:
            against.append(f"price fell {move:.2f}% over the window despite the trend signal")
    closed = len(news.round_trip_returns(trades))
    if closed < config.KELLY_PRIOR_TRADES:
        against.append(f"no proven edge yet: only {closed} closed trade(s) on record")
    age = report.get("data_age_min")
    if age is not None and age >= 5:
        against.append(f"price data is {age:.0f} minutes old")
    if not against:
        against.append("nothing specific found in the data checked, which isn't proof there is nothing")
    approvals = ["analyst", "skeptic", "risk"] + ([] if config.PAPER else ["operator"])
    p = TradePlan(asset=symbol, side="buy",
                  market=f"US stocks via Alpaca ({'paper' if config.PAPER else 'LIVE'} account)",
                  timestamp=now, data_time=report.get("data_time"), sources=list(report.get("sources", [])),
                  reason=found.note, entry_condition=entry, invalidation=invalidation,
                  exit_condition=exit_rules(strat), requested_size=config.STAKES.get(symbol, 0.0),
                  known_risks=risks, evidence_against=against, required_approvals=approvals)
    p.sign("analyst")
    return p


def exit_watch(strat, closes, price, qty, entry, peak, opened_at, now, series, proposed_action):
    """ANALYST (exit logic): should an open position be sold to protect it? Returns (Verdict or None, peak).

    The peak (highest price since the buy) is only updated when the trailing-stop rules are checked;
    otherwise the incoming peak is handed back unchanged."""
    if entry and price < entry * (1 - config.STOP_LOSS_PCT / 100):
        return Verdict("analyst", "sell", f"stop-loss — now ${price:.2f}, bought ${entry:.2f} "
                                          f"(limit {config.STOP_LOSS_PCT:g}% down)", "stop-loss"), peak
    if entry and strat == "trend" and (entry - price) * qty >= config.DOWNTREND_STOP_MIN_LOSS_DOLLARS:
        fast = strategy.moving_avg(closes, config.FAST_MA)
        slow = strategy.moving_avg(closes, config.SLOW_MA)
        if fast is not None and slow is not None and fast < slow * (1 - config.TREND_BUFFER_PCT / 100):
            return Verdict("analyst", "sell", f"downtrend-stop — down ${(entry - price) * qty:.2f} and the "
                                              f"trend turned down", "downtrend-stop"), peak
    if strat == "news" and proposed_action != "sell":
        reason, peak = exits.check(entry, price, peak, opened_at, now, news.sentiment(series)[0])
        if reason:
            note = (f"{reason} — high ${peak:.2f}, now ${price:.2f}, bought ${entry:.2f}" if entry else reason)
            return Verdict("analyst", "sell", note, reason), peak
    return None, peak


# ---------------- SKEPTIC ----------------

def crash_guard(closes):
    """SKEPTIC: don't buy a stock that has fallen CRASH_BLOCK_PCT or more from its high in the recent
    price window. Returns a veto Verdict, or None (also when turned off with CRASH_BLOCK_PCT=0)."""
    if config.CRASH_BLOCK_PCT <= 0 or not closes:
        return None
    high, now = max(closes), closes[-1]
    drop = (high - now) / high * 100 if high else 0.0
    if drop >= config.CRASH_BLOCK_PCT:
        return Verdict("skeptic", "veto", f"buy blocked — price is down {drop:.1f}% from ${high:.2f} in the "
                                          f"recent window (limit {config.CRASH_BLOCK_PCT:g}%).", "crash")
    return None


def same_story(symbol, winner):
    """SKEPTIC (news): one headline should be one bet, not several correlated ones."""
    return Verdict("skeptic", "veto", f"buy skipped — same news story is already behind {winner}, "
                                      f"so this would be the same bet twice.", "same-story")


def skeptic(plan, closes, now, same_story_winner=None):
    """SKEPTIC: try to reject the plan. Returns a Verdict; on "ok" it signs the plan."""
    def no(note, tag, status="rejected"):
        plan.reject(status, note)
        return Verdict("skeptic", "veto", note, tag)

    missing = plan.missing(tuple(f for f in REQUIRED if f not in SIZE_FIELDS))
    if missing:
        return no(f"plan BLOCKED — missing {', '.join(missing)}", "incomplete", "blocked")
    if config.DATA_AGE_LIMIT is None:
        return no("rejected — operator limit DATA_AGE_LIMIT isn't set, so data freshness can't be judged",
                  "no-limit", "blocked")
    age = plan.data_age_minutes(now)       # never None here: an undated plan is missing data_time
    if age > config.DATA_AGE_LIMIT:
        return no(f"rejected — price data is {age:.0f} min old (limit {config.DATA_AGE_LIMIT:g} min)", "stale")
    if not any(s.startswith(("http", "alpaca-")) for s in plan.sources):
        return no("rejected — no source link behind the plan", "no-source")
    crash = crash_guard(closes)
    if crash:
        plan.reject("rejected", crash.note)
        return crash
    if same_story_winner:
        v = same_story(plan.asset, same_story_winner)
        plan.reject("rejected", v.note)
        return v
    plan.sign("skeptic")
    return Verdict("skeptic", "ok", f"couldn't reject it: data {age:.0f} min old, {len(plan.sources)} source(s), "
                                    f"no crash, {len(plan.evidence_against)} point(s) against noted")


# ---------------- RISK ----------------

def risk(action, strat, in_act_window, in_cooldown, trades_today):
    """RISK: house rules for a non-emergency trade. Protective exits never come through here."""
    if not in_act_window:
        window = (f"first {config.ICT_WINDOW_MINUTES} min after open" if strat == "ict"
                  else f"last {config.DAILY_ACT_WINDOW_MIN} min of the day")
        return Verdict("risk", "veto", f"{action} signal noted outside the {window} — ignored.", "window")
    if in_cooldown:
        return Verdict("risk", "veto", f"{action} signal ignored (cooldown, avoids churning).", "cooldown")
    if trades_today >= config.MAX_TRADES_PER_DAY:
        return Verdict("risk", "veto", f"{action} signal ignored (daily limit of {config.MAX_TRADES_PER_DAY} "
                                       f"trades reached).", "daily-limit")
    return Verdict("risk", "ok", "within trading window, cooldown and daily limit")


def operator_gate(action, minute_ny, kill_switch):
    """RISK: the operator's limits. Buys need every limit set, no kill switch and the trading hours;
    a non-protective sell needs the trading hours. Returns a veto Verdict or None."""
    if action == "buy":
        missing = config.missing_limits()
        if missing:
            return Verdict("risk", "veto", f"buy blocked — operator limit(s) not set: {', '.join(missing)}",
                           "no-limit")
        if kill_switch:
            return Verdict("risk", "veto", f"buy blocked — kill switch is on ({kill_switch.get('reason', '')})",
                           "kill-switch")
    hours = config.trading_hours()
    if hours and not hours[0] <= minute_ny < hours[1]:
        return Verdict("risk", "veto", f"{action} signal outside the operator's trading hours "
                                       f"({config.TRADING_HOURS} New York) — ignored.", "hours")
    return None


def size_news(trades, stake_cap, budget, open_value_fn, spent_this_cycle):
    """RISK (news): fractional Kelly from the bot's own record, then the total-exposure cap.
    open_value_fn is only called if Kelly wants to buy. Returns (dollars, Verdict)."""
    stake, kelly_note = news.kelly_dollars(trades, stake_cap, budget)
    notes = [kelly_note]
    if stake > 0:
        stake, cap_note = news.cap_to_exposure(stake, open_value_fn(), spent_this_cycle, budget)
        notes.append(cap_note)
    return stake, Verdict("risk", "ok" if stake > 0 else "veto", " · ".join(notes))


def operator_caps(equity, position_cost, open_exposure, spent_this_cycle):
    """Dollars a new buy may add under MAX_POSITION_PCT and MAX_EXPOSURE_PCT of the bot's equity.
    Returns (room, note). Shared by RISK (to size) and EXECUTOR (to check RISK)."""
    pos_cap = equity * config.MAX_POSITION_PCT / 100
    exp_cap = equity * config.MAX_EXPOSURE_PCT / 100
    pos_room = pos_cap - position_cost
    exp_room = exp_cap - open_exposure - spent_this_cycle
    if pos_room <= exp_room:
        return pos_room, f"position limit {config.MAX_POSITION_PCT:g}% of ${equity:.2f} = ${pos_cap:.2f}"
    return exp_room, f"exposure limit {config.MAX_EXPOSURE_PCT:g}% of ${equity:.2f} = ${exp_cap:.2f}"


def size_plan(plan, base_stake, equity, position_cost, open_exposure, spent_this_cycle, base_note=""):
    """RISK: final size for a plan. Takes the smallest of the strategy's size, ANALYST's request and
    the operator's limits; never more. Signs the plan on "ok". Returns a Verdict."""
    notes = [base_note] if base_note else []
    if equity <= 0:
        plan.reject("rejected", "no equity")
        return Verdict("risk", "veto", "buy blocked — the bot's equity is zero or below", "equity")
    room, cap_note = operator_caps(equity, position_cost, open_exposure, spent_this_cycle)
    dollars = min(base_stake, plan.requested_size, room)
    if dollars < config.MIN_ORDER_DOLLARS:
        note = f"buy blocked — no room under the {cap_note}" if room < base_stake else "buy blocked — size is zero"
        plan.reject("rejected", note)
        return Verdict("risk", "veto", " · ".join(notes + [note]), "size")
    if dollars < base_stake - 0.005:
        notes.append(f"shrunk ${base_stake:.2f} -> ${dollars:.2f} by the {cap_note}")
    plan.max_position = round(dollars, 2)
    plan.fees_slippage = round(2 * config.EST_COST_PER_TRADE + 2 * dollars * config.EST_SLIPPAGE_PCT / 100, 2)
    plan.sign("risk")
    notes.append(f"approved ${plan.max_position:.2f}, est. fees+slippage ${plan.fees_slippage:.2f} round trip")
    return Verdict("risk", "ok", " · ".join(notes))
