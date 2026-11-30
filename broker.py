"""Thin wrapper around the Alpaca API: market data + order execution."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from alpaca.common.enums import Sort
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, NewsRequest
from alpaca.data.historical.news import NewsClient
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

import config
import news


def in_regular_session(t_ny, sessions):
    """True if a bar starting at t_ny (New York time) is inside that day's regular session.
    sessions: {date: (open, close)} from the market calendar; falls back to 9:30-16:00."""
    s = sessions.get(t_ny.date())
    if s:
        return s[0] <= t_ny < s[1]
    mins = t_ny.hour * 60 + t_ny.minute
    return 9 * 60 + 30 <= mins < 16 * 60


class Broker:
    def __init__(self):
        self.trading = TradingClient(config.API_KEY, config.SECRET_KEY, paper=config.PAPER)
        self.data = StockHistoricalDataClient(config.API_KEY, config.SECRET_KEY)
        self.news = NewsClient(config.API_KEY, config.SECRET_KEY)

    def recent_news(self, symbol, hours=24, limit=50):
        """Headlines mentioning `symbol` (or its NEWS_ALIASES) in the last `hours`, oldest first."""
        req = NewsRequest(
            symbols=news.news_symbols(symbol),
            start=datetime.now(timezone.utc) - timedelta(hours=hours),
            limit=limit,
            sort=Sort.DESC,
        )
        articles = self.news.get_news(req).data.get("news", [])
        # "id" is Alpaca's article ID. One article that mentions several tickers comes
        # back with the same ID for each of them, which is how the bot spots "same story".
        out = [{"id": getattr(a, "id", None), "t": a.created_at.timestamp(), "headline": a.headline or "",
                "summary": a.summary or "", "source": a.source, "url": getattr(a, "url", None) or None}
               for a in articles]
        return sorted(news.dedupe(out), key=lambda a: a["t"])

    def data_time(self, symbol):
        """When the newest price bar fetched for `symbol` this run started (epoch seconds), or None."""
        return getattr(self, "_bar_times", {}).get(symbol)

    def _saw(self, symbol, rows):
        if rows:
            self.__dict__.setdefault("_bar_times", {})[symbol] = max(b.timestamp.timestamp() for b in rows)

    def account_summary(self):
        acct = self.trading.get_account()
        return {
            "equity": float(acct.equity),
            "cash": float(acct.cash),
            "buying_power": float(acct.buying_power),
            "paper": config.PAPER,
        }

    def is_market_open(self):
        clock = self.trading.get_clock()
        return clock.is_open

    def get_position_qty(self, symbol):
        try:
            pos = self.trading.get_open_position(symbol)
            return float(pos.qty)
        except Exception:
            return 0.0

    def minutes_to_close(self):
        clock = self.trading.get_clock()
        return (clock.next_close - clock.timestamp).total_seconds() / 60

    def minutes_since_open(self):
        clock = self.trading.get_clock()
        if not clock.is_open:
            return None
        ny = ZoneInfo("America/New_York")
        now_ny = clock.timestamp.astimezone(ny)
        today_open = now_ny.replace(hour=9, minute=30, second=0, microsecond=0)
        return (now_ny - today_open).total_seconds() / 60

    def recent_bars(self, symbol, lookback=60):
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame.Minute,
            start=datetime.now(timezone.utc) - timedelta(days=3),
            limit=lookback,
            sort=Sort.DESC,
        )
        rows = self.data.get_stock_bars(req).data.get(symbol, [])
        self._saw(symbol, rows)
        return [
            {"open": float(b.open), "high": float(b.high), "low": float(b.low), "close": float(b.close), "t": b.timestamp}
            for b in reversed(rows)
        ]

    def daily_closes(self, symbol, days=120):
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame.Day,
            start=datetime.now(timezone.utc) - timedelta(days=days),
        )
        rows = self.data.get_stock_bars(req).data.get(symbol, [])
        return [float(b.close) for b in rows]

    def close_on_or_before(self, symbol, day):
        """Daily close on `day` (a date), or the last trading day before it."""
        end = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1)
        req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame.Day,
                               start=end - timedelta(days=10), end=end)
        rows = self.data.get_stock_bars(req).data.get(symbol, [])
        return float(rows[-1].close) if rows else None

    def market_sessions(self, days=10):
        """{date: (open, close)} in New York time from Alpaca's market calendar, so early-close days
        (the day after Thanksgiving, Christmas Eve) end at 1 PM. Empty if the calendar can't be read."""
        if getattr(self, "_sessions", None) is not None:
            return self._sessions
        ny = ZoneInfo("America/New_York")
        try:
            from alpaca.trading.requests import GetCalendarRequest
            today = datetime.now(ny).date()
            cal = self.trading.get_calendar(GetCalendarRequest(start=today - timedelta(days=days), end=today))
            as_ny = lambda dt: dt.replace(tzinfo=ny) if dt.tzinfo is None else dt.astimezone(ny)
            self._sessions = {c.date: (as_ny(c.open), as_ny(c.close)) for c in cal}
        except Exception:
            self._sessions = {}
        return self._sessions

    def session_bars(self, symbol):
        """Regular-hours 5-minute closes for the latest session (the market calendar's hours, so a
        1 PM early close isn't followed by after-hours prices; 9:30-16:00 ET if unknown).
        Returns (session_date, [(epoch, close), ...], previous_session_close)."""
        ny = ZoneInfo("America/New_York")
        req = StockBarsRequest(symbol_or_symbols=symbol, timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                               start=datetime.now(timezone.utc) - timedelta(days=7))
        sessions = self.market_sessions()
        by_day = {}
        for b in self.data.get_stock_bars(req).data.get(symbol, []):
            t = b.timestamp.astimezone(ny)
            if in_regular_session(t, sessions):  # skip pre-market / after-hours
                by_day.setdefault(t.date(), []).append((b.timestamp.timestamp(), float(b.close)))
        if not by_day:
            return None, [], None
        days = sorted(by_day)
        prev = by_day[days[-2]][-1][1] if len(days) > 1 else None
        return days[-1], by_day[days[-1]], prev

    def daily_bars(self, symbol, days=120):
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame.Day,
            start=datetime.now(timezone.utc) - timedelta(days=days),
        )
        rows = self.data.get_stock_bars(req).data.get(symbol, [])
        self._saw(symbol, rows)
        return [(float(b.open), float(b.close)) for b in rows]

    def get_position(self, symbol):
        try:
            p = self.trading.get_open_position(symbol)
            return {
                "qty": float(p.qty),
                "entry": float(p.avg_entry_price),
                "cost": float(p.cost_basis),
                "value": float(p.market_value),
                "pnl": float(p.unrealized_pl),
            }
        except Exception:
            return None

    def get_entry_price(self, symbol):
        try:
            return float(self.trading.get_open_position(symbol).avg_entry_price)
        except Exception:
            return None

    def recent_closes(self, symbol, lookback=30):
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame.Minute,
            start=datetime.now(timezone.utc) - timedelta(days=7),
            limit=lookback,
            sort=Sort.DESC,
        )
        bars = self.data.get_stock_bars(req)
        rows = bars.data.get(symbol, [])
        self._saw(symbol, rows)
        return [float(b.close) for b in reversed(rows)]

    def buy_notional(self, symbol, dollars):
        order = MarketOrderRequest(
            symbol=symbol,
            notional=round(dollars, 2),
            side=OrderSide.BUY,
            time_in_force=TimeInForce.DAY,
        )
        return self.trading.submit_order(order)

    def sell_all(self, symbol):
        qty = self.get_position_qty(symbol)
        if qty <= 0:
            return None
        order = MarketOrderRequest(
            symbol=symbol,
            qty=qty,
            side=OrderSide.SELL,
            time_in_force=TimeInForce.DAY,
        )
        return self.trading.submit_order(order)
