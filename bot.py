"""Trading bot entrypoint.

Defaults to PAPER trading no matter what's in .env. To place real orders
against a live account you must pass --live AND have ALPACA_PAPER=false
in .env AND type the confirmation phrase when prompted. This is deliberately
annoying so real money is never risked by accident.
"""

import argparse
from datetime import datetime
from zoneinfo import ZoneInfo
import logging
import json
import os
import time
import sys

import config
from broker import Broker
import strategy
import state
import news
import exits
import real_portfolio
import agents
import audit
from desk import Executor

LIVE_CONFIRM_PHRASE = "trade real money"
NY = ZoneInfo("America/New_York")


def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(config.LOG_FILE),
        ],
    )


def confirm_live_trading():
    print("\n*** LIVE TRADING REQUESTED ***")
    print(f"Symbols: {', '.join(config.SYMBOLS)}")
    print(f"Stakes: {', '.join(f'{k} ${v:g}' for k, v in config.STAKES.items())}")
    print("This will place REAL orders with REAL money.")
    answer = input(f"Type '{LIVE_CONFIRM_PHRASE}' to continue: ").strip().lower()
    return answer == LIVE_CONFIRM_PHRASE


def has_strong_signal(closes):
    fast = strategy.moving_avg(closes, config.FAST_MA)
    slow = strategy.moving_avg(closes, config.SLOW_MA)
    if fast is None or slow is None:
        return False
    return abs((fast - slow) / slow * 100) > config.PAUSE_RESUME_BUFFER_PCT


class _SymbolNotes(logging.Handler):
    """Collects this run's log messages that start with 'SYMBOL:' so the dashboard can show why
    the bot did (or didn't) trade each stock."""
    def __init__(self, symbols):
        super().__init__(level=logging.INFO)
        self.symbols, self.notes = set(symbols), {}

    def emit(self, record):
        msg = record.getMessage()
        sym, sep, rest = msg.partition(": ")
        if sep and sym in self.symbols:
            self.notes.setdefault(sym, []).append(rest.strip())


def run_cycle(broker, log, operator_approve=None):
    """One pass of the desk over every stock. operator_approve(plan) -> bool is asked before any
    live-account buy; without it, live buys are blocked."""
    notes = _SymbolNotes(config.SYMBOLS)
    old_level = log.level
    if log.getEffectiveLevel() > logging.INFO:
        log.setLevel(logging.INFO)  # the reasons are logged at INFO; make sure they reach the recorder
    log.addHandler(notes)
    record = audit.AuditLog()
    try:
        _run_cycle(audit.RecordingBroker(broker, record), log, notes, record, operator_approve)
    finally:
        record.flush_tool_calls()   # only non-empty if the cycle stopped early
        log.removeHandler(notes)
        log.setLevel(old_level)


def _alerted_recently(prior, symbol, text, seconds=3600):
    return any(x.get("symbol") == symbol and text in x.get("message", "") and time.time() - x.get("t", 0) < seconds
               for x in prior.get("desk_alerts", []))


def check_kill_switch(prior, bot_equity, today_iso):
    """Daily-loss and drawdown limits. Returns (kill_switch or None, day_start, equity_peak, tripped_now).
    Once on, it stays on until the operator resets it (bot.py --reset-kill-switch)."""
    day = prior.get("day_start") or {}
    if day.get("date") != today_iso:
        day = {"date": today_iso, "equity": round(bot_equity, 2)}
    peak = max(prior.get("equity_peak") or bot_equity, bot_equity)
    kill = prior.get("kill_switch")
    if kill:
        return kill, day, peak, False
    reason = None
    lost_today = day["equity"] - bot_equity
    drawdown = (peak - bot_equity) / peak * 100 if peak > 0 else 0.0
    if config.DAILY_LOSS_LIMIT is not None and lost_today >= config.DAILY_LOSS_LIMIT:
        reason = f"down ${lost_today:.2f} today, daily loss limit ${config.DAILY_LOSS_LIMIT:g}"
    elif config.MAX_DRAWDOWN_PCT is not None and drawdown >= config.MAX_DRAWDOWN_PCT:
        reason = (f"${bot_equity:.2f} is {drawdown:.1f}% below the ${peak:.2f} high, "
                  f"drawdown limit {config.MAX_DRAWDOWN_PCT:g}%")
    if reason:
        return {"t": time.time(), "reason": reason}, day, peak, True
    return None, day, peak, False


def _run_cycle(broker, log, notes, record, operator_approve=None):
    market_open = broker.is_market_open()
    if not market_open:
        log.info("Market closed — skipping trading, updating dashboard only.")

    in_act_window = True
    if market_open and config.STRATEGY in ("daily", "openclose"):
        in_act_window = broker.minutes_to_close() <= config.DAILY_ACT_WINDOW_MIN
    if market_open and config.STRATEGY == "ict":
        since_open = broker.minutes_since_open()
        in_act_window = since_open is not None and since_open <= config.ICT_WINDOW_MINUTES

    acct = broker.account_summary()
    positions = {}
    new_trades = []
    peaks = {}  # highest price since each open position was bought (filled in below)
    cycle_id = int(time.time())  # tags trades opened in this run, so Kelly can count them as one bet
    spent_this_cycle = 0.0
    bought_this_cycle = set()
    desk = Executor(cycle_id, operator_approve)
    last_trade = {}
    now_ny = datetime.now(NY)
    today = now_ny.date()
    minute_ny = now_ny.hour * 60 + now_ny.minute
    trades_today = 0
    prior = state.load()
    peaks.update(prior.get("peaks", {}))
    plans = dict(prior.get("plans", {}))   # the signed plan behind each open position
    for t in prior.get("trades", []):
        last_trade[t["symbol"]] = max(last_trade.get(t["symbol"], 0), t["t"])
        if datetime.fromtimestamp(t["t"], NY).date() == today:
            trades_today += 1

    paused = prior.get("paused", False)
    pause_note = prior.get("pause_note")

    # The bot's own equity: its budget plus whatever the (much bigger) paper account made or lost.
    baseline_equity = prior.get("baseline_equity", acct["equity"])
    bot_equity = config.TOTAL_BUDGET + acct["equity"] - baseline_equity
    kill, day_start, equity_peak, tripped = check_kill_switch(prior, bot_equity, today.isoformat())
    record.record("cycle", market_open=market_open, equity=round(bot_equity, 2), paused=paused,
                  kill_switch=kill, strategy=config.STRATEGY, paper=config.PAPER,
                  missing_limits=config.missing_limits())
    if tripped:
        log.warning(f"KILL SWITCH: {kill['reason']} — new buys blocked until you reset it.")
        desk.alert(None, f"Kill switch: {kill['reason']}. New buys are blocked until you reset it "
                         f"(Actions → Trade → Run workflow → reset kill switch).", level="error")
        record.record("kill_switch", agent="risk", **kill)

    ict_ref_bars = None
    if config.STRATEGY == "ict":
        ict_lookback = config.ICT_RANGE_BARS + config.ICT_REACTION_BARS + 5
        ict_ref_bars = broker.recent_bars(config.ICT_REF_SYMBOL, lookback=ict_lookback)

    price_data, data_times, news_errors = {}, {}, {}
    for symbol in config.SYMBOLS:
        if config.STRATEGY in ("daily", "openclose"):
            bars = broker.daily_bars(symbol)
            closes = [c for _, c in bars]
            series = [c - o for o, c in bars] if config.STRATEGY == "openclose" else closes
        elif config.STRATEGY == "ict":
            ohlc = broker.recent_bars(symbol, lookback=ict_lookback)
            closes = [b["close"] for b in ohlc]
            series = ohlc
        elif config.STRATEGY == "news":
            closes = broker.recent_closes(symbol, lookback=config.NEWS_PRICE_WINDOW_BARS)
            try:
                series = broker.recent_news(symbol, hours=config.NEWS_LOOKBACK_HOURS)
            except Exception as e:
                log.warning(f"{symbol}: news fetch failed ({e}) — treating as no news.")
                series, news_errors[symbol] = [], str(e)[:200]
        else:
            closes = broker.recent_closes(symbol, lookback=max(config.SLOW_MA, config.MEANREV_LOOKBACK) + 5)
            series = closes
        price_data[symbol] = (closes, series)
        # When the newest price bar is from. A broker that can't say leaves it unknown, and SKEPTIC
        # won't let undated data back a buy.
        data_times[symbol] = broker.data_time(symbol) if hasattr(broker, "data_time") else None

    if paused and market_open and config.STRATEGY == "trend":
        for symbol, (closes, _) in price_data.items():
            if closes and has_strong_signal(closes):
                paused, pause_note = False, None
                log.info(f"RESUMING: {symbol} shows a confirmed trend "
                         f"(gap over {config.PAUSE_RESUME_BUFFER_PCT}%), trading is back on.")
                break

    # Portfolio-wide circuit breaker: overrides everything above, including a
    # resume that just happened this same cycle — capital protection wins.
    overall_change = acct["equity"] - baseline_equity
    if overall_change <= -config.MAX_OVERALL_LOSS_DOLLARS and not paused:
        paused = True
        pause_note = (f"overall account down ${abs(overall_change):.2f}, "
                       f"past the ${config.MAX_OVERALL_LOSS_DOLLARS} limit — paused automatically")
        log.warning(f"CIRCUIT BREAKER: {pause_note}")
        # Alert once, when it first trips. A trend "resume" that the breaker cancels in the same run
        # would otherwise send the same alert every 15 minutes.
        if not prior.get("paused", False):
            desk.alert(None, f"Circuit breaker: {pause_note}. New trades are stopped until you look.", level="error")

    # Same-story check (news strategy): if one article is the main reason for buying
    # several symbols this cycle, buy only the symbol with the strongest news score.
    # Otherwise one headline turns into several correlated bets on the same idea.
    same_story_skip = {}
    if config.STRATEGY == "news" and market_open and not paused:
        candidates, held_stories = {}, {}
        for symbol, (closes, series) in price_data.items():
            if not closes:
                continue
            try:
                has_position = broker.get_position_qty(symbol) > 0
                if has_position and news.top_article_id(series) is not None:
                    held_stories[news.top_article_id(series)] = symbol
                if news.decide_news(closes, series, has_position)[0] == "buy":
                    candidates[symbol] = (news.sentiment(series)[0], news.top_article_id(series))
            except Exception as e:
                log.warning(f"{symbol}: same-story check failed ({e}) — not deduping it.")
        losers = news.same_story_losers(candidates, held_stories)
        for symbol in losers:
            winner = held_stories.get(candidates[symbol][1]) or max((s for s in candidates if candidates[s][1] == candidates[symbol][1]),
                         key=lambda s: candidates[s][0])
            same_story_skip[symbol] = winner

    def open_value():
        """Dollars already in the market from earlier cycles (this cycle's buys are counted separately)."""
        return news.held_exposure(
            {sym: (broker.get_position(sym) or {}).get("value", 0.0) for sym in config.SYMBOLS},
            bought_this_cycle)

    def committed():
        """Dollars put into open positions in earlier cycles, at cost. Budget and exposure checks use
        cost, not today's value, so a winning position growing doesn't block new buys."""
        return news.held_exposure(
            {sym: (broker.get_position(sym) or {}).get("cost", 0.0) for sym in config.SYMBOLS},
            bought_this_cycle)

    for symbol in config.SYMBOLS:
        try:
            closes, series = price_data[symbol]
            if not closes:
                log.warning(f"{symbol}: no price data returned, skipping.")
                continue

            price = closes[-1]
            qty = broker.get_position_qty(symbol)
            has_position = qty > 0

            if market_open:
                now = time.time()
                action, reason, plan, order = "hold", "signal", None, None

                # SCOUT: what's happening, with timestamps and sources. Never a recommendation.
                seen, report = agents.scout(symbol, config.STRATEGY, closes, series, data_times[symbol], now,
                                            news_errors.get(symbol))
                desk.hear(symbol, seen)
                if symbol in news_errors and not _alerted_recently(prior, symbol, "news source unavailable"):
                    desk.alert(symbol, f"{symbol}: news source unavailable ({news_errors[symbol]}). "
                                       f"No news buy can be checked until it's back.")

                # ANALYST: what the strategy says.
                if not paused:
                    found = agents.search(config.STRATEGY, closes, series, has_position, ict_ref_bars)
                    desk.hear(symbol, found)
                    action = found.action
                    if config.STRATEGY == "news" and action != "hold":
                        log.info(f"{symbol}: {found.note}")
                elif has_position:
                    log.info(f"{symbol}: trading paused, but still watching for stop-loss/downtrend on this open position.")

                # ANALYST (exit logic): protects open positions even while paused. Pausing means
                # "don't open new trades," not "remove the safety net."
                if has_position:
                    entry = broker.get_entry_price(symbol)
                    exit_v, peak = agents.exit_watch(
                        config.STRATEGY, closes, price, qty, entry, peaks.get(symbol),
                        exits.opened_at(prior.get("trades", []), symbol), now, series, action)
                    if peak is not None:
                        peaks[symbol] = peak
                    if exit_v:
                        desk.hear(symbol, exit_v)
                        log.info(f"{symbol}: {exit_v.note}")
                        action, reason = "sell", exit_v.tag

                is_override = reason in agents.OVERRIDE_TAGS

                # ANALYST writes the plan; SKEPTIC tries to reject it.
                if action == "buy":
                    plan = agents.write_plan(symbol, config.STRATEGY, closes, series, found, report,
                                             prior.get("trades", []) + new_trades, now)
                    doubt = agents.skeptic(plan, closes, now, same_story_skip.get(symbol))
                    desk.hear(symbol, doubt)
                    if doubt.action == "veto":
                        log.info(f"{symbol}: {doubt.note}")
                        if doubt.tag == "crash" and not _alerted_recently(prior, symbol, "SKEPTIC stopped"):
                            # One alert per stock per hour: a crash lasts several checks.
                            desk.alert(symbol, f"ANALYST wanted to buy {symbol}, but SKEPTIC stopped it: "
                                               f"{doubt.note.split('— ', 1)[-1]} Worth checking the news yourself.",
                                       level="info")
                        action = "hold"

                # RISK: operator limits, kill switch, trading hours, window, cooldown, daily limit.
                # Protective exits skip this.
                if action != "hold" and not is_override:
                    in_cooldown = (now - last_trade.get(symbol, 0)) < config.COOLDOWN_MINUTES * 60
                    rule = (agents.operator_gate(action, minute_ny, kill)
                            or agents.risk(action, config.STRATEGY, in_act_window, in_cooldown, trades_today))
                    desk.hear(symbol, rule)
                    if rule.action == "veto":
                        log.info(f"{symbol}: {rule.note}")
                        if plan:
                            plan.reject("rejected", rule.note)
                        action = "hold"

                # RISK: how many dollars. Never more than ANALYST asked for.
                position_cost = 0.0
                if action == "buy":
                    base, base_note = config.STAKES[symbol], ""
                    if config.STRATEGY == "news":
                        base, sized = agents.size_news(prior.get("trades", []) + new_trades, config.STAKES[symbol],
                                                       config.TOTAL_BUDGET, open_value, spent_this_cycle)
                        base_note = sized.note
                        if sized.action == "veto":
                            desk.hear(symbol, sized)
                            plan.reject("rejected", sized.note)
                            action = "hold"
                    if action == "buy":
                        position_cost = (broker.get_position(symbol) or {}).get("cost", 0.0)
                        sized = agents.size_plan(plan, base, bot_equity, position_cost, committed(),
                                                 spent_this_cycle, base_note)
                        desk.hear(symbol, sized)
                        if sized.action == "veto":
                            action = "hold"
                    for part in (base_note.split(" · ") if base_note else []):
                        log.info(f"{symbol}: {part}")

                # EXECUTOR: every approval present? Then the order comes from the plan, unchanged.
                if action == "buy":
                    ok, why = desk.review_buy(symbol, plan, price, committed(), trades_today, bot_equity,
                                              position_cost)
                    if ok:
                        order = desk.order_for(plan)
                    else:
                        log.warning(f"{symbol}: EXECUTOR blocked buy — {why}")
                        action = "hold"
                elif action == "sell":
                    desk.review_sell(symbol, reason)
                    order = {"symbol": symbol, "side": "SELL", "qty": qty, "reason": reason,
                             "plan": (plans.get(symbol) or {}).get("id")}

                # LOGGER: the whole decision is written down before the order goes out, so the
                # reasoning can't be rewritten once the result is known.
                record.record("decision", agent="logger", symbol=symbol, action=action, signal=report,
                              verdicts=desk.verdicts.get(symbol, []), plan=plan.to_dict() if plan else None)

                # EXECUTION: the only place orders are sent.
                if action == "buy":
                    record.record("order", agent="executor", symbol=symbol, stage="proposed", order=order)
                    try:
                        sent = broker.buy_notional(order["symbol"], order["dollars"])
                    except Exception as e:
                        record.record("result", agent="executor", symbol=symbol, ok=False, error=str(e)[:300])
                        raise
                    record.record("result", agent="executor", symbol=symbol, ok=True, order_id=str(sent.id))
                    stake = order["dollars"]
                    log.info(f"{symbol}: BUY ~${stake} (order id {sent.id})")
                    plan.status = "executed"
                    plans[symbol] = plan.to_dict()
                    new_trades.append({"t": time.time(), "symbol": symbol, "side": "BUY", "price": price, "dollars": stake,
                                       "cycle": cycle_id, "reason": reason, "est_cost": config.EST_COST_PER_TRADE,
                                       "plan": plan.plan_id})
                    desk.filled(symbol, "BUY", stake)
                    spent_this_cycle += stake
                    bought_this_cycle.add(symbol)
                    last_trade[symbol] = time.time()
                    trades_today += 1
                    qty = broker.get_position_qty(symbol)
                elif action == "sell":
                    record.record("order", agent="executor", symbol=symbol, stage="proposed", order=order)
                    try:
                        sent = broker.sell_all(symbol)
                    except Exception as e:
                        record.record("result", agent="executor", symbol=symbol, ok=False, error=str(e)[:300])
                        raise
                    record.record("result", agent="executor", symbol=symbol, ok=True,
                                  order_id=str(sent.id) if sent else None)
                    log.info(f"{symbol}: SELL all ({qty} shares, {reason}, order id {sent.id if sent else 'n/a'})")
                    new_trades.append({"t": time.time(), "symbol": symbol, "side": "SELL", "price": price, "qty": qty,
                                       "reason": reason, "est_cost": config.EST_COST_PER_TRADE,
                                       **({"plan": order["plan"]} if order.get("plan") else {})})
                    desk.filled(symbol, "SELL")
                    last_trade[symbol] = time.time()
                    trades_today += 1
                    qty = 0
                    peaks.pop(symbol, None)
                    plans.pop(symbol, None)
                else:
                    log.info(f"{symbol}: hold (price {price:.2f}, position {qty})")
                desk.done(symbol, action)

            pos = broker.get_position(symbol) if qty > 0 else None
            positions[symbol] = {
                "qty": qty,
                "price": price,
                "value": pos["value"] if pos else 0.0,
                "entry": pos["entry"] if pos else None,
                "cost": pos["cost"] if pos else 0.0,
                "pnl": pos["pnl"] if pos else 0.0,
                "signal": (strategy.describe_ict(series, ict_ref_bars) if config.STRATEGY == "ict"
                           else news.decide_news(closes, series, qty > 0)[1] if config.STRATEGY == "news"
                           else strategy.describe(series)),
            }

        except Exception as e:
            log.error(f"{symbol}: error during cycle — {e}")
            desk.alert(symbol, f"error during cycle — {e}", level="error")

    real, real_refs = real_portfolio.update(broker, prior, log)
    if real:
        log.info(f"Real portfolio (read-only): ${real['total']:.2f} ({real['since_snapshot']:+.2f} since {real['as_of']})")
    decisions = None
    if market_open:
        decisions = state.decisions_for_cycle(time.time(), config.SYMBOLS, notes.notes, new_trades,
                                              {s: p.get("signal") for s, p in positions.items()})
    for a in desk.alerts:
        record.record("alert", agent="executor", symbol=a["symbol"], level=a["level"], message=a["message"])
    record.flush_tool_calls()
    state.save(acct, market_open, positions, new_trades, paused=paused, pause_note=pause_note,
               real=real, real_ref_prices=real_refs, decisions=decisions,
               desk=desk.report() if market_open else None,
               desk_log=desk.log_entries() if market_open else None, desk_alerts=desk.alerts,
               # Drop a peak only once the position is known to be closed: a stock skipped this run
               # (no price, or its market is shut) keeps its high for the trailing stop.
               peaks={k: v for k, v in peaks.items() if positions.get(k, {"qty": 1}).get("qty", 0) > 0},
               extra={"kill_switch": kill, "day_start": day_start, "equity_peak": round(equity_peak, 2),
                      "bot_equity": round(bot_equity, 2), "audit_head": record.head,
                      "plans": {k: v for k, v in plans.items() if positions.get(k, {"qty": 1}).get("qty", 0) > 0},
                      "limits": {name: getattr(config, name) for name in config.OPERATOR_LIMITS}})


def reset_kill_switch(log):
    """Operator action: turn the kill switch off. The daily-loss and drawdown baselines restart from
    the next run's equity, so it doesn't trip again straight away on the same loss."""
    data = state.load()
    was = data.get("kill_switch")
    data.update(kill_switch=None, day_start=None, equity_peak=None)
    tmp = config.STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, config.STATE_FILE)
    entry = audit.AuditLog().record("operator", agent="operator", action="reset kill switch", was=was)
    data["audit_head"] = {"seq": entry["seq"], "hash": entry["hash"]}
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, config.STATE_FILE)
    log.info(f"Kill switch reset (was: {was['reason'] if was else 'off'}).")


def ask_operator(plan):
    """Live accounts: show the plan and ask the operator to approve this one order."""
    if not sys.stdin.isatty():
        return False
    print(f"\n*** LIVE ORDER NEEDS YOUR APPROVAL (plan {plan.plan_id}) ***")
    for k in ("asset", "side", "max_position", "fees_slippage", "reason", "entry_condition", "invalidation",
              "exit_condition", "known_risks", "evidence_against", "sources"):
        print(f"  {k}: {getattr(plan, k)}")
    return input("Type 'approve' to send this order: ").strip().lower() == "approve"


def main():
    parser = argparse.ArgumentParser(description="Rule-based trading bot (Alpaca).")
    parser.add_argument("--live", action="store_true", help="Allow live (real-money) trading if .env also has ALPACA_PAPER=false.")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit, instead of looping.")
    parser.add_argument("--reset-kill-switch", action="store_true",
                        help="Operator only: turn the kill switch off after a daily-loss or drawdown stop, then exit.")
    args = parser.parse_args()

    setup_logging()
    log = logging.getLogger("bot")

    if args.reset_kill_switch:
        reset_kill_switch(log)
        return

    problems = config.validate()
    if problems:
        for p in problems:
            log.error(p)
        sys.exit(1)

    if not config.PAPER:
        if not args.live:
            log.error("ALPACA_PAPER=false in .env but --live was not passed. Refusing to start. "
                       "Pass --live if you really mean to trade real money, or set ALPACA_PAPER=true to test safely.")
            sys.exit(1)
        if not confirm_live_trading():
            log.info("Confirmation not received. Exiting without trading.")
            sys.exit(0)
    else:
        log.info("Running in PAPER mode (simulated money, real market data).")

    broker = Broker()
    acct = broker.account_summary()
    log.info(f"Account: equity=${acct['equity']:.2f} cash=${acct['cash']:.2f} paper={acct['paper']}")
    log.info(f"Strategy={config.STRATEGY} stakes={config.STAKES}")
    state.save(acct, broker.is_market_open(), {}, [])

    approve = None if config.PAPER else ask_operator

    if args.once:
        run_cycle(broker, log, approve)
        return

    log.info(f"Starting loop, polling every {config.POLL_INTERVAL_SECONDS}s. Ctrl+C to stop.")
    try:
        while True:
            run_cycle(broker, log, approve)
            time.sleep(config.POLL_INTERVAL_SECONDS)
    except KeyboardInterrupt:
        log.info("Stopped by user.")


if __name__ == "__main__":
    main()
