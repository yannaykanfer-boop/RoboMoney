# Trading bot (Alpaca, rule-based)

Same moving-average / mean-reversion logic as the UNIT7 demo, but wired to a
real broker (Alpaca) instead of a simulated random walk. Defaults to **paper
trading** (fake money, real prices) so you can watch it work before any real
money is involved.

## How it runs (no Terminal needed)

- **GitHub Actions** runs one bot cycle per run (`.github/workflows/trade.yml`), in paper mode, and commits
  the results to `state.json` for the dashboard. GitHub's own schedule for it is unreliable (it often runs
  once a day, after the close), so:
- **A Claude scheduled task** starts the workflow every hour on weekdays, 10:07 AM to 3:07 PM New York time.
- **The control page** (https://robomoney-replay.vercel.app, source in `site/`) has a **Start bot** button,
  plain-English status and the 90-day simulation. See `site/README.md` for its one-time setup.

## Setup

1. Create a free account at https://alpaca.markets and generate **paper**
   API keys from the dashboard (Paper Trading section).
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and paste in your API key/secret. Leave
   `ALPACA_PAPER=true`.
4. Run one test cycle:
   ```bash
   python bot.py --once
   ```
5. If that looks right, run it continuously:
   ```bash
   python bot.py
   ```

Watch `trading_bot.log` (and the console) for buy/sell decisions.

## Going live (real money)

Only after you've watched paper trading behave the way you expect for a few
days:

1. Generate **live** API keys from Alpaca and put them in `.env`.
2. Set `ALPACA_PAPER=false` in `.env`.
3. Run with the explicit flag: `python bot.py --live`
4. You'll be asked to type a confirmation phrase before any real order is
   placed.

## Configuration (`.env`)

- `SYMBOLS` — tickers to trade, comma-separated.
- `STAKE_PER_SYMBOL` — dollars allocated to each symbol (not total).
- `STRATEGY` — `trend` (moving-average crossover) or `meanrev` (buy dips,
  sell pops).
- `POLL_INTERVAL_SECONDS` — how often it re-checks prices.

## News strategy (`STRATEGY=news`)

An event-driven mode that reads live headlines for each symbol (Alpaca News
API — same keys, no extra signup) and trades on them:

1. **Reads news**: last `NEWS_LOOKBACK_HOURS` (24) of headlines per symbol.
   Some companies' news sits under another ticker: Alpaca files Alphabet's under GOOG, so a bot trading
   GOOGL also reads GOOG's headlines (`NEWS_ALIASES`, default `GOOGL:GOOG`).
2. **Scores it**: a transparent finance keyword lexicon ("beats estimates",
   "downgrade", "investigation"…), with negation handling, weighted toward
   recent stories (`NEWS_HALF_LIFE_HOURS`, 6). A single headline is
   discounted; it takes several before the score counts as a trend.
3. **Checks if it's priced in**: buys only if the score is at least `NEWS_BUY_THRESHOLD`
   *and* price hasn't already moved more than `NEWS_MAX_RUNUP_PCT` (1.5%)
   over the last `NEWS_PRICE_WINDOW_BARS` minute bars. If the price already
   ran, it skips.
4. **Exits** when news turns negative (`NEWS_SELL_THRESHOLD`), on the normal stop-loss, or on
   two rules in `exits.py`. **Time limit:** sell after `NEWS_MAX_HOLD_DAYS` (3) trading days,
   unless the news is still strong. **Trailing stop:** once a position is up `TRAIL_ACTIVATE_PCT`
   (3%), sell if it falls `TRAIL_PCT` (3%) from its high since the buy.
   Every run's decisions and reasons are shown in the dashboard's Execution Log.
5. **Sizes with fractional Kelly**: win rate and payoff come from the bot's
   *own* closed trades, blended with a conservative prior (55% / 1:1, worth 20
   trades) until real history builds up. Default is quarter-Kelly
   (`KELLY_FRACTION=0.25`), capped at each symbol's `STAKES` amount. If its
   record shows no edge, Kelly comes out ≤ 0 and **it stops buying**.

All existing guardrails (paper default, daily trade limit, cooldown, circuit
breaker, stop-loss) still apply. Run the offline tests with
`python -m unittest discover tests`.

Be realistic: headline sentiment on large caps is heavily competed. Funds
react in milliseconds, and this bot polls every few minutes. Treat it as an
experiment and paper-trade it for weeks before any real money. Beat
buy-and-hold first.

## The trading desk (six agents)

Every run, each stock goes past six agents, in this order. Each one has one job, explains its call, and
keeps its own record on the dashboard's **Desk** tab. They're plain rule-based functions (`agents.py`,
`desk.py`, `audit.py`), not LLMs. Signals come from the strategy code, and nothing here can promise a
profit.

| Agent | Job |
|---|---|
| **SCOUT** | Watches price, data age and news. Reports what it sees with timestamps and source links. Never recommends a trade. |
| **ANALYST** | Checks SCOUT's evidence with your `STRATEGY` and, for a buy, writes the **trade plan**. Also watches open positions against the exit rules (stop-loss, downtrend stop, trailing stop, time limit), even while paused. |
| **SKEPTIC** | Tries to reject every buy: a missing field, price data older than `DATA_AGE_LIMIT`, no source link, a stock down `CRASH_BLOCK_PCT` from its recent high, or the same news story already behind another bet. A rejected plan can't continue. |
| **RISK** | Applies the operator's limits: trading hours, kill switch, window, cooldown, daily trade limit. Then it sets the size: Kelly (news strategy), capped by `MAX_POSITION_PCT` and `MAX_EXPOSURE_PCT` of the bot's equity. It can shrink or block a buy but **never make it bigger** than ANALYST asked. |
| **EXECUTOR** | Builds the order only from a plan signed by ANALYST, SKEPTIC and RISK, without changing the stock, side or size. On a live account it asks you to approve each new plan. It **never blocks a sell**, because stopping a stop-loss would remove the safety net. |
| **LOGGER** | Writes every signal, source, decision, rejection, approval, broker call, proposed order and result to `audit/YYYY-MM-DD.jsonl` *before* the result is known. |

**The trade plan** (`plan.py`) has every field the operator checklist asks for: stock and market, timestamp
and data freshness, source links, reason, entry, invalidation and exit conditions, maximum position, estimated
fees and slippage, known risks, evidence against, and required approvals. If any field is empty, the plan is
**BLOCKED**. Each approving agent signs a fingerprint of the plan as it stood. If anything it signed changes
afterwards, EXECUTOR refuses the plan. A signed plan stays with its position in `state.json` until the
position is sold.

**No agent approves its own work.** Each stage is checked by a different agent. EXECUTOR also redoes the
budget, stake, position and exposure checks itself instead of trusting RISK's math.

**Operator limits** are required, and there are no defaults: the bot refuses to start and names any that are
missing. They're set in `.github/workflows/trade.yml` (or `.env`):

| Setting | Meaning |
|---|---|
| `STAKES` | The stocks it may trade (the markets) and the most per stock |
| `MAX_POSITION_PCT` | One stock, at cost, as % of the bot's equity |
| `MAX_EXPOSURE_PCT` | All stocks together, at cost, as % of the bot's equity |
| `DAILY_LOSS_LIMIT` | Dollars lost in one day → kill switch |
| `MAX_DRAWDOWN_PCT` | % below the bot's best equity → kill switch |
| `DATA_AGE_LIMIT` | Minutes. Older price data can't back a buy |
| `TRADING_HOURS` | `HH:MM-HH:MM` New York time. Buys and non-emergency sells only inside these hours |

The bot's equity is `TOTAL_BUDGET` plus the profit or loss since it started (not the ~$100k paper balance).

**Kill switch:** when the daily loss or drawdown limit is reached, new buys stop, stop-losses keep working, and
the Desk tab shows ⚑. It stays on until you reset it: **Actions → Trade → Run workflow → tick "reset kill
switch"** (or `python bot.py --reset-kill-switch`). Look at why it tripped first.

**Audit log:** each line holds the hash of the line before it, so editing, deleting or reordering any earlier
line breaks the chain. The newest entry number is also kept in `state.json`, so lines cut off the end show
too. Check it with `python audit.py --verify` (every Trade run does, on its Summary page), or read it with
`python audit.py --tail 20`. This catches changes to the log. It doesn't stop someone who can rewrite the
whole repository and its history.

EXECUTOR raises an alert (⚑ on the Desk tab) only when a person should look: the kill switch or circuit
breaker tripped, it had to block something the other agents let through, an order failed, a data source was
down, or SKEPTIC stopped a crashing stock ANALYST liked.

Not on this desk: copying "whale" wallets (no clean free equivalent for stocks) and social-media
hype tracking (needs paid APIs).

### Desk sim

`desk_sim.py` replays past prices and headlines through the **real** bot: the same
`bot.run_cycle`, all six agents, Kelly sizing, cooldowns and the circuit breaker.
Only the broker and the clock are simulated, and it never places an order. It uses the live
workflow's settings, checks every 15 minutes of market hours, and reports profit and loss against
just holding, plus what each agent did.

```bash
python desk_sim.py --days 90 --compare   # real history (needs Alpaca keys); also runs with the crash check off
python desk_sim.py --synthetic           # made-up data, no keys: checks the plumbing only
```

On GitHub: **Actions → Desk sim → Run workflow**. It also runs on pull requests that change the
bot. The report is on the run's Summary page. Fills are at the last 5-minute close, so real orders
would do slightly worse, and past results don't predict future ones.

## Crypto trend pullback (research, not live)

`crypto_pullback.py` is a rule-based, long-only, no-leverage strategy for BTC/USD and ETH/USD with its own
backtester. It never places orders.

- **Stays flat unless** the higher-timeframe trend is up (close above EMA200, EMA50 above EMA200 and
  rising), volatility is in a workable band, and there was no shock bar in the last 6 bars.
- **Buys** a pullback to the EMA20 that held above the EMA50, once price closes back above the EMA20
  and the previous bar's high, with RSI 40-65. The order fills at the **next** bar's open.
- **Risk:** stop under the pullback low, sized so a stop-out loses 1% of equity including fees;
  at most 50% of equity per position, 2 positions, no leverage; no new trades after a 3% losing day.
- **Exits:** stop, take-profit at 2R, stop to break-even at +1R, a time limit, or a trend break.
  If a bar touches both the stop and the target, the backtest counts the stop.
- **No lookahead:** decisions use closed bars only; the trend filter uses the last *closed* higher-
  timeframe bar. A test rewrites future prices and checks no earlier signal changes.
- **Live orders:** Alpaca crypto accepts only simple orders (market, limit, stop_limit; gtc or ioc), no
  bracket or OCO. `order_plan()` therefore puts a resting stop-limit on the exchange as soon as the
  entry fills and has the script manage the take-profit, so the stop survives a disconnect.

```bash
python crypto_pullback.py --download            # ~5 years of hourly bars, no keys needed
python crypto_pullback.py --version A           # 1H entries, 4H trend
python crypto_pullback.py --version B           # 4H entries, daily trend
```

**Results, Jan 2022 to Nov 2026, 0.25% fee per side plus slippage: both versions lose.** Version A:
-83.6% over 509 trades. Its stops sit about 1% away, so costs take about half the risk on every trade, and
even with zero costs its entries matched coin-flip odds. Version B (fixed before it was run): -36.3% over
127 trades, losing in every year it traded, though its trend filter kept it out of the 2022 crash
entirely. Neither is fit for paper or real money as is. Change the rules only for a reason stated in
advance, and never tune them until a backtest looks good.

## Memecoin veto desk (paper only)

`veto_desk.py` is a separate research tool for brand-new Solana memecoins. It isn't connected to the stock
bot. It has **no wallet and no keys, and places no orders**: its "book" is a file of pretend positions.
Before every paper buy it asks one question: how does this coin kill me? Six agents, one threat each,
and **one veto kills**:

| Agent | Kills a coin when |
|---|---|
| **RUG** | mint or freeze authority is open, the top 10 holders (not counting the pool) own over 30%, the LP isn't 95% burned or locked, a dev holds over 3%, or wallets are linked |
| **SNIPER** | it's under 20 minutes old, or early sniper wallets still hold over 10% |
| **LIQUIDITY** | liquidity is under $40k or under 8% of FDV, it jumped 20%+ in one scan, there were under 150 trades in the last hour, or 24h volume is over 3x liquidity |
| **NARRATIVE** | the story on X looks late or paid (needs an X data source) |
| **COURT** | names the likeliest death, and says BUY only if nobody vetoed |
| **EXIT GUARD** | re-runs the kill checks on paper positions every 15 seconds, and paper-sells on any kill |

**What it can't check yet counts as a no.** It has no X data, so NARRATIVE can't clear anything, and
COURT says **PASS to every coin**. That's the prompt's own rule ("PASS is the default"), not a bug. Also not
checked yet: linked wallets, dev holdings, sniper wallets and LP locks (these need transaction-history
analysis). The public Solana network also often refuses the top-holder lookup; a free RPC key in
`SOLANA_RPC_URL` fixes that.

Data: GeckoTerminal (free, no key) and the public Solana RPC.

```bash
python veto_desk.py --once         # one scan, every verdict
python veto_desk.py --minutes 30   # keep scanning; prints the coins that got far
python veto_desk.py --report       # what killed them so far
```

On GitHub: **Actions → Memecoin veto desk (paper) → Run workflow**. The report is on the run's Summary page.

Be realistic: almost every new memecoin goes to zero, and many are built to trap buyers. This tool can
avoid some known traps. It can't find winners, and a prompt (Grok's or anyone's) doesn't change that.

## What this is and isn't

- It's a deterministic rule-based bot, not an LLM deciding trades live —
  same as most real algo-trading setups. Predictable and debuggable.
- It only ever holds **one long position per symbol** — buys with the
  configured stake, sells the whole position on the opposite signal. No
  leverage, no shorting, no options.
- Not financial advice. You are responsible for the strategy, the capital,
  and monitoring the account. Start small, watch it run in paper mode first,
  and only allocate money you can afford to lose.
