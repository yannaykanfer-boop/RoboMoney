"""Offline tests for the six-agent trading desk: SCOUT, ANALYST, SKEPTIC, RISK (agents.py), EXECUTOR
(desk.py), LOGGER (audit.py), the trade plan (plan.py) and how bot.py wires them together."""
import json, logging, os, sys, tempfile, time, unittest, unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import agents  # noqa: E402
import audit  # noqa: E402
from agents import Verdict  # noqa: E402
from desk import Executor  # noqa: E402
from desk_limits import OPEN, open_limits  # noqa: E402
from plan import TradePlan, REQUIRED  # noqa: E402


class Patch:
    """Temporarily set config values: `with Patch(STAKES={...}, TOTAL_BUDGET=500):`"""
    def __init__(self, **kw): self.kw, self.old = kw, {}
    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = getattr(config, k); setattr(config, k, v)
        return self
    def __exit__(self, *a):
        for k, v in self.old.items(): setattr(config, k, v)


NOW = 1_800_000_000.0


def good_news(tk, now=NOW):
    return [{"id": f"{tk}-1", "t": now - 600, "headline": f"{tk} beats estimates, raises guidance", "summary": "",
             "url": "https://example.com/a"},
            {"id": f"{tk}-2", "t": now - 1200, "headline": f"Analysts upgrade {tk}", "summary": ""}]


def signed_plan(symbol="AAPL", size=25.0, requested=200.0, now=NOW, live=False):
    """A plan that has been through ANALYST, SKEPTIC and RISK."""
    p = TradePlan(asset=symbol, side="buy", market="US stocks via Alpaca (paper account)", timestamp=now,
                  data_time=now - 60, sources=["https://example.com/a"], reason="good news",
                  entry_condition="buy now", invalidation="below $190", exit_condition="trailing stop",
                  requested_size=requested, known_risks=["r"], evidence_against=["e"],
                  required_approvals=["analyst", "skeptic", "risk"] + (["operator"] if live else []))
    p.sign("analyst"); p.sign("skeptic")
    p.max_position, p.fees_slippage = size, 2.0
    p.sign("risk")
    return p


# ---------------- SCOUT ----------------

class ScoutTests(unittest.TestCase):
    def test_reports_with_timestamps_and_sources_and_never_recommends(self):
        v, rep = agents.scout("AAPL", "news", [200, 200.5], good_news("AAPL"), NOW - 120, NOW)
        self.assertEqual(v.agent, "scout")
        self.assertIn(v.action, ("signal", "quiet"))
        self.assertNotRegex(v.note.lower(), r"\b(buy|sell)\b")
        self.assertEqual(rep["data_time"], NOW - 120)
        self.assertEqual(rep["data_age_min"], 2.0)
        self.assertIn("https://example.com/a", rep["sources"])
        self.assertIn("alpaca-news:AAPL-2", rep["sources"])                 # no URL: the article id instead
        self.assertTrue(rep["sources"][0].startswith("https://data.alpaca.markets"))
        self.assertTrue(rep["unusual"])
        self.assertEqual(rep["headlines"][0]["t"], NOW - 600)

    def test_says_when_a_source_is_down(self):
        v, rep = agents.scout("AAPL", "news", [200, 200.5], [], NOW, NOW, news_error="timeout")
        self.assertIn("news source unavailable (timeout)", v.note)
        self.assertEqual(rep["news_error"], "timeout")


# ---------------- ANALYST ----------------

class AnalystTests(unittest.TestCase):
    def test_writes_a_complete_signed_plan(self):
        with Patch(STAKES={"AAPL": 200.0, "NVDA": 200.0}, SYMBOLS=["AAPL", "NVDA"], PAPER=True):
            found = agents.search("news", [200, 200.5], good_news("AAPL"), False)
            self.assertEqual((found.agent, found.action), ("analyst", "buy"))
            _, rep = agents.scout("AAPL", "news", [200, 200.5], good_news("AAPL"), NOW - 60, NOW)
            p = agents.write_plan("AAPL", "news", [200, 200.5], good_news("AAPL"), found, rep, [], NOW)
        self.assertEqual(p.missing(), ["max_position", "fees_slippage"])   # RISK fills these in
        self.assertEqual(p.requested_size, 200.0)
        self.assertTrue(p.signature_ok("analyst"))
        self.assertEqual(p.required_approvals, ["analyst", "skeptic", "risk"])
        self.assertIn("NVDA", " ".join(p.known_risks))                  # correlated with the rest of the desk
        self.assertTrue(any("closed trade" in e for e in p.evidence_against))
        self.assertIn("stop-loss", p.exit_condition)

    def test_live_plans_need_the_operator_too(self):
        with Patch(STAKES={"AAPL": 200.0}, SYMBOLS=["AAPL"], PAPER=False):
            found = agents.search("news", [200, 200.5], good_news("AAPL"), False)
            _, rep = agents.scout("AAPL", "news", [200, 200.5], good_news("AAPL"), NOW - 60, NOW)
            p = agents.write_plan("AAPL", "news", [200, 200.5], good_news("AAPL"), found, rep, [], NOW)
        self.assertIn("operator", p.required_approvals)
        self.assertIn("LIVE", p.market)

    def test_exit_rules(self):
        with Patch(STOP_LOSS_PCT=5):
            v, peak = agents.exit_watch("news", [94], 94.0, 1, 100.0, 110.0, None, 0, [], "hold")
            self.assertEqual((v.agent, v.action, v.tag, peak), ("analyst", "sell", "stop-loss", 110.0))
        with Patch(STOP_LOSS_PCT=5, TRAIL_ACTIVATE_PCT=3, TRAIL_PCT=3):
            v, peak = agents.exit_watch("news", [101.8], 101.8, 1, 100.0, 105.0, None, 0, [], "hold")
            self.assertEqual((v.tag, peak), ("trailing-stop", 105.0))
            v, peak = agents.exit_watch("news", [106], 106.0, 1, 100.0, 105.0, None, 0, [], "hold")
            self.assertEqual((v, peak), (None, 106.0))
        v, peak = agents.exit_watch("meanrev", [101.8], 101.8, 1, 100.0, None, None, 0, [], "hold")
        self.assertEqual((v, peak), (None, None))


# ---------------- SKEPTIC ----------------

class SkepticTests(unittest.TestCase):
    def fresh(self, **kw):
        p = signed_plan()
        p.approvals.pop("skeptic"); p.approvals.pop("risk"); p.max_position = p.fees_slippage = None
        for k, v in kw.items():
            setattr(p, k, v)
        return p

    def test_passes_and_signs_a_sound_plan(self):
        with open_limits(DATA_AGE_LIMIT=20), Patch(CRASH_BLOCK_PCT=3):
            p = self.fresh()
            v = agents.skeptic(p, [200, 200.5], NOW)
        self.assertEqual((v.agent, v.action), ("skeptic", "ok"))
        self.assertTrue(p.signature_ok("skeptic"))

    def test_rejections(self):
        cases = [
            (dict(reason=""), {}, None, "incomplete", "blocked"),
            (dict(evidence_against=[]), {}, None, "incomplete", "blocked"),
            (dict(data_time=None), {}, None, "incomplete", "blocked"),     # undated = a missing field
            (dict(data_time=NOW - 30 * 60), {}, None, "stale", "rejected"),
            (dict(sources=["a rumour"]), {}, None, "no-source", "rejected"),
            ({}, dict(closes=[100, 106, 100.5]), None, "crash", "rejected"),
            ({}, {}, "NVDA", "same-story", "rejected"),
        ]
        for fields, extra, winner, tag, status in cases:
            with self.subTest(tag=tag, fields=fields), open_limits(DATA_AGE_LIMIT=20), Patch(CRASH_BLOCK_PCT=3):
                p = self.fresh(**fields)
                v = agents.skeptic(p, extra.get("closes", [200, 200.5]), NOW, winner)
                self.assertEqual((v.agent, v.action, v.tag), ("skeptic", "veto", tag))
                self.assertEqual(p.status, status)
                self.assertNotIn("skeptic", p.approvals)

    def test_no_data_age_limit_means_no_buy(self):
        with open_limits(DATA_AGE_LIMIT=None):
            v = agents.skeptic(self.fresh(), [200, 200.5], NOW)
        self.assertEqual(v.tag, "no-limit")

    def test_crash_guard(self):
        with Patch(CRASH_BLOCK_PCT=3):
            v = agents.crash_guard([100, 101, 99, 97.5])
            self.assertEqual((v.agent, v.action, v.tag), ("skeptic", "veto", "crash"))
            self.assertIn("3.5%", v.note)
            self.assertIsNone(agents.crash_guard([100, 101, 99.5]))
        with Patch(CRASH_BLOCK_PCT=0):
            self.assertIsNone(agents.crash_guard([100, 50]))


# ---------------- RISK ----------------

class RiskTests(unittest.TestCase):
    def test_rules_in_order(self):
        with Patch(MAX_TRADES_PER_DAY=5):
            self.assertEqual(agents.risk("buy", "daily", False, True, 9).tag, "window")
            self.assertEqual(agents.risk("buy", "news", True, True, 9).tag, "cooldown")
            self.assertEqual(agents.risk("sell", "news", True, False, 5).tag, "daily-limit")
            self.assertEqual(agents.risk("buy", "news", True, False, 4).action, "ok")

    def test_operator_gate(self):
        with open_limits(TRADING_HOURS="09:30-16:00"):
            self.assertIsNone(agents.operator_gate("buy", 10 * 60, None))
            self.assertEqual(agents.operator_gate("buy", 9 * 60, None).tag, "hours")
            self.assertEqual(agents.operator_gate("sell", 16 * 60, None).tag, "hours")
            self.assertEqual(agents.operator_gate("buy", 10 * 60, {"reason": "x"}).tag, "kill-switch")
            self.assertIsNone(agents.operator_gate("sell", 10 * 60, {"reason": "x"}))   # selling cuts risk
        with open_limits(DAILY_LOSS_LIMIT=None):
            v = agents.operator_gate("buy", 10 * 60, None)
            self.assertEqual(v.tag, "no-limit")
            self.assertIn("DAILY_LOSS_LIMIT", v.note)

    def test_size_never_grows_and_obeys_the_operator(self):
        with open_limits(MAX_POSITION_PCT=10, MAX_EXPOSURE_PCT=50), Patch(MIN_ORDER_DOLLARS=1, EST_COST_PER_TRADE=1.0,
                                                                         EST_SLIPPAGE_PCT=0.05):
            p = signed_plan(); p.max_position = p.fees_slippage = None; p.approvals.pop("risk")
            v = agents.size_plan(p, 500.0, 1000.0, 0.0, 0.0, 0.0)     # Kelly wants 500, ANALYST asked 200
            self.assertEqual((v.action, p.max_position), ("ok", 100.0))   # position limit: 10% of $1000
            self.assertEqual(p.fees_slippage, 2.1)
            self.assertTrue(p.signature_ok("risk"))
            p2 = signed_plan(); p2.max_position = None; p2.approvals.pop("risk")
            self.assertEqual(agents.size_plan(p2, 20.0, 1000.0, 0.0, 0.0, 0.0).action, "ok")
            self.assertEqual(p2.max_position, 20.0)                     # smaller ask stays small
            p3 = signed_plan(); p3.max_position = None; p3.approvals.pop("risk")
            v = agents.size_plan(p3, 50.0, 1000.0, 0.0, 495.0, 5.0)     # exposure full
            self.assertEqual((v.action, v.tag, p3.status), ("veto", "size", "rejected"))
            self.assertIn("exposure limit", v.note)

    def test_kelly_part(self):
        calls = []
        with Patch(KELLY_FRACTION=0.25, MAX_TOTAL_EXPOSURE_PCT=40):
            stake, v = agents.size_news([], 200.0, 1000.0, lambda: calls.append(1) or 0.0, 0.0)
        self.assertEqual((stake, v.agent, v.action, len(calls)), (25.0, "risk", "ok", 1))


# ---------------- EXECUTOR ----------------

class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.p = Patch(STAKES={"AAPL": 200.0, "NVDA": 200.0}, TOTAL_BUDGET=500.0, MAX_TRADES_PER_DAY=10, PAPER=True)
        self.p.__enter__()
        self.lim = open_limits(); self.lim.__enter__()
        self.d = Executor(1)

    def tearDown(self):
        self.lim.__exit__(); self.p.__exit__()

    def proposed(self, sym="AAPL"):
        self.d.hear(sym, Verdict("analyst", "buy", "good news"))

    def test_approves_a_clean_buy_and_builds_the_order_from_the_plan(self):
        self.proposed()
        plan = signed_plan()
        self.assertEqual(self.d.review_buy("AAPL", plan, 200.0, 0.0, 0, equity=1000.0), (True, "approved"))
        self.assertEqual(self.d.alerts, [])
        self.assertEqual(plan.status, "approved")
        self.assertEqual(Executor.order_for(plan), {"symbol": "AAPL", "side": "BUY", "dollars": 25.0,
                                                    "plan": plan.plan_id})

    def test_blocks_and_alerts(self):
        def changed_after_signing(p): p.exit_condition = "never sell"
        def bigger_after_risk(p): p.max_position = 50.0
        def unsigned_by_skeptic(p): p.approvals.pop("skeptic")
        def missing_field(p): p.evidence_against = []
        def risk_grew_it(p): p.requested_size = 10.0; p.sign("analyst"); p.sign("skeptic"); p.sign("risk")
        def author_is_skeptic(p): p.author = "skeptic"
        cases = [
            (lambda: None, None, {}, "ANALYST never proposed"),
            (lambda: (self.proposed(), self.d.hear("AAPL", Verdict("skeptic", "veto", "x"))), None, {}, "vetoed by SKEPTIC"),
            (self.proposed, changed_after_signing, {}, "plan changed after ANALYST approved it"),
            (self.proposed, bigger_after_risk, {}, "plan changed after RISK approved it"),
            (self.proposed, unsigned_by_skeptic, {}, "SKEPTIC never approved"),
            (self.proposed, missing_field, {}, "plan BLOCKED — missing evidence_against"),
            (self.proposed, risk_grew_it, {}, "more than ANALYST"),
            (self.proposed, author_is_skeptic, {}, "can't also approve"),
            (self.proposed, None, dict(price=0), "no valid price"),
            (self.proposed, None, dict(trades_today=10), "daily limit"),
            (self.proposed, None, dict(open_value=480.0), "over the $500.00 budget"),
            (self.proposed, None, dict(equity=100.0), "position limit"),
        ]
        for setup, mutate, kw, expect in cases:
            with self.subTest(expect=expect):
                self.d = Executor(1)
                setup()
                plan = signed_plan()
                if mutate:
                    mutate(plan)
                if expect == "position limit":
                    config.MAX_POSITION_PCT = 10
                args = dict(price=200.0, open_value=0.0, trades_today=0, equity=1000.0); args.update(kw)
                ok, why = self.d.review_buy("AAPL", plan, args["price"], args["open_value"], args["trades_today"],
                                            equity=args["equity"])
                config.MAX_POSITION_PCT = OPEN["MAX_POSITION_PCT"]
                self.assertFalse(ok)
                self.assertIn(expect, why)
                self.assertEqual(len(self.d.alerts), 1)

    def test_no_plan_no_order(self):
        self.proposed()
        ok, why = self.d.review_buy("AAPL", None, 200.0, 0.0, 0)
        self.assertEqual((ok, why), (False, "no signed plan"))

    def test_live_orders_need_the_operator(self):
        for answer, expect in ((None, False), (lambda p: False, False), (lambda p: True, True)):
            with self.subTest(answer=answer):
                self.d = Executor(1, operator_approve=answer)
                self.proposed()
                plan = signed_plan(live=True)
                ok, why = self.d.review_buy("AAPL", plan, 200.0, 0.0, 0, equity=1000.0)
                self.assertEqual(ok, expect)
                if not ok:
                    self.assertIn("operator approval", why)
                else:
                    self.assertIn("operator", plan.approvals)

    def test_counts_its_own_spending_and_repeat_trades(self):
        self.proposed("AAPL"); self.proposed("NVDA")
        self.assertTrue(self.d.review_buy("AAPL", signed_plan(size=200.0), 1.0, 250.0, 0)[0])
        self.d.filled("AAPL", "BUY", 200.0)
        self.assertIn("budget", self.d.review_buy("NVDA", signed_plan("NVDA", 100.0), 1.0, 250.0, 1)[1])
        self.proposed("AAPL")
        self.assertIn("already traded", self.d.review_buy("AAPL", signed_plan(size=10.0), 1.0, 0.0, 1)[1])

    def test_sells_are_never_blocked(self):
        self.d.hear("AAPL", Verdict("risk", "veto", "nope"))
        self.assertEqual(self.d.review_sell("AAPL", "stop-loss"), (True, "approved"))
        self.assertEqual(self.d.alerts, [])

    def test_report_and_log(self):
        self.proposed(); self.d.review_buy("AAPL", signed_plan(), 200.0, 0.0, 0); self.d.done("AAPL", "buy")
        r = self.d.report()
        self.assertEqual(r["symbols"]["AAPL"]["final"], "buy")
        self.assertEqual([v["agent"] for v in r["symbols"]["AAPL"]["verdicts"]], ["analyst", "executor"])


# ---------------- trade plan ----------------

class PlanTests(unittest.TestCase):
    def test_required_fields_match_the_operator_checklist(self):
        self.assertEqual(len(REQUIRED), 15)
        p = TradePlan(asset="AAPL", side="buy")
        self.assertIn("evidence_against", p.missing())
        self.assertNotIn("required_approvals", p.missing())         # filled in by default

    def test_signatures_cover_what_each_agent_approved(self):
        p = signed_plan()
        p.max_position = 24.0                       # only RISK signed the size
        self.assertTrue(p.signature_ok("analyst") and p.signature_ok("skeptic"))
        self.assertFalse(p.signature_ok("risk"))


# ---------------- LOGGER ----------------

class AuditTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def write(self, n=5):
        log = audit.AuditLog(self.dir)
        for i in range(n):
            log.record("verdict", agent="analyst", symbol="AAPL", note=f"entry {i}")
        return log

    def lines(self):
        path = audit._files(self.dir)[0]
        return path, open(path).read().splitlines()

    def test_chain_is_intact_and_continues_across_runs(self):
        self.write(3)
        log = self.write(2)                          # a later run picks up where the last one stopped
        self.assertEqual(audit.verify(self.dir, head=log.head), (True, 5, None))

    def test_edit_delete_and_truncation_are_caught(self):
        log = self.write(5)
        path, lines = self.lines()
        edited = lines[:]; edited[1] = edited[1].replace("entry 1", "entry 1 (better reasoning)")
        open(path, "w").write("\n".join(edited) + "\n")
        ok, _, problem = audit.verify(self.dir)
        self.assertFalse(ok); self.assertIn("contents changed", problem)
        open(path, "w").write("\n".join(lines[:2] + lines[3:]) + "\n")
        ok, _, problem = audit.verify(self.dir)
        self.assertFalse(ok); self.assertIn("removed or reordered", problem)
        open(path, "w").write("\n".join(lines[:3]) + "\n")
        self.assertTrue(audit.verify(self.dir)[0])                   # looks fine on its own...
        ok, _, problem = audit.verify(self.dir, head=log.head)        # ...but state.json knows better
        self.assertFalse(ok); self.assertIn("missing from the end", problem)

    def test_recording_broker_logs_every_call(self):
        log = audit.AuditLog(self.dir)
        class B:
            def recent_closes(self, s, lookback=30): return [1.0]
            def boom(self, s): raise ValueError("down")
        rb = audit.RecordingBroker(B(), log)
        self.assertEqual(rb.recent_closes("AAPL", lookback=5), [1.0])
        with self.assertRaises(ValueError):
            rb.boom("AAPL")
        self.assertFalse(hasattr(rb, "data_time"))
        self.assertEqual([c[0] for c in log.tool_calls], ["recent_closes", "boom"])
        self.assertEqual(log.tool_calls[1][2], "error")


# ---------------- config ----------------

class ConfigTests(unittest.TestCase):
    def test_missing_limits_are_named(self):
        with open_limits(MAX_DRAWDOWN_PCT=None, TRADING_HOURS=None):
            self.assertEqual(config.missing_limits(), ["MAX_DRAWDOWN_PCT", "TRADING_HOURS"])
            self.assertTrue(any("MAX_DRAWDOWN_PCT, TRADING_HOURS" in p for p in config.validate()))

    def test_trading_hours(self):
        for raw, want in (("09:30-16:00", (570, 960)), ("00:00-24:00", (0, 1440)), ("16:00-09:30", None),
                          ("9.30-4", None), (None, None)):
            with self.subTest(raw=raw), Patch(TRADING_HOURS=raw):
                self.assertEqual(config.trading_hours(), want)


# ---------------- the whole cycle ----------------

class FakeBroker:
    def __init__(self, closes, articles, equity=1000.0, qty=None, data_age=60):
        self.closes, self.articles, self.orders, self.qty = closes, articles, [], dict(qty or {})
        self.equity, self.data_age = equity, data_age
    def is_market_open(self): return True
    def account_summary(self): return {"equity": self.equity, "cash": self.equity, "buying_power": 1000.0, "paper": True}
    def data_time(self, s): return None if self.data_age is None else time.time() - self.data_age
    def recent_closes(self, s, lookback=30): return self.closes[s]
    def recent_news(self, s, hours=24): return self.articles[s]
    def get_position_qty(self, s): return self.qty.get(s, 0.0)
    def get_entry_price(self, s): return 100.0 if self.qty.get(s) else None
    def get_position(self, s):
        q = self.qty.get(s, 0)
        return {"qty": q, "entry": 100.0, "cost": 100.0 * q, "value": self.closes[s][-1] * q, "pnl": 0.0} if q else None
    def buy_notional(self, s, dollars):
        self.orders.append(("BUY", s, dollars)); self.qty[s] = dollars / self.closes[s][-1]
        return type("O", (), {"id": "fake"})()
    def sell_all(self, s):
        self.orders.append(("SELL", s)); self.qty[s] = 0
        return type("O", (), {"id": "fake"})()


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.patches = [Patch(STRATEGY="news", STATE_FILE=os.path.join(self.tmp, "s.json"), AUDIT_DIR="",
                              COOLDOWN_MINUTES=0, STAKES={"AAPL": 200.0, "NVDA": 200.0}, SYMBOLS=["AAPL", "NVDA"],
                              CRASH_BLOCK_PCT=3, TOTAL_BUDGET=1000.0, MAX_TOTAL_EXPOSURE_PCT=40, PAPER=True),
                        open_limits()]
        for p in self.patches:
            p.__enter__()

    def tearDown(self):
        for p in reversed(self.patches):
            p.__exit__()

    def run_bot(self, b):
        import bot
        bot.run_cycle(b, logging.getLogger("test-desk"))
        return json.load(open(config.STATE_FILE))

    def news_broker(self, **kw):
        now = time.time()
        return FakeBroker(closes={"AAPL": [200, 200.5], "NVDA": [100, 106, 100.5]},
                          articles={"AAPL": good_news("AAPL", now), "NVDA": good_news("NVDA", now)}, **kw)

    def test_full_pipeline_crash_veto_and_audit_trail(self):
        # AAPL: good news, steady price -> buy. NVDA: good news, but it spiked to 106 and fell 5% -> SKEPTIC.
        b = self.news_broker()
        st = self.run_bot(b)
        self.assertEqual(b.orders, [("BUY", "AAPL", 25.0)])
        syms = st["desk"]["symbols"]
        self.assertEqual(syms["AAPL"]["final"], "buy")
        self.assertEqual([v["agent"] for v in syms["AAPL"]["verdicts"]],
                         ["scout", "analyst", "skeptic", "risk", "risk", "executor"])
        self.assertEqual([v["agent"] for v in syms["NVDA"]["verdicts"]], ["scout", "analyst", "skeptic"])
        self.assertEqual(len(st["desk_alerts"]), 1)
        self.assertEqual(st["desk_alerts"][0]["symbol"], "NVDA")
        # The signed plan is kept with the position, and the trade points at it.
        self.assertEqual(st["plans"]["AAPL"]["status"], "executed")
        self.assertEqual(st["trades"][-1]["plan"], st["plans"]["AAPL"]["id"])
        self.assertEqual(sorted(st["plans"]["AAPL"]["approvals"]), ["analyst", "risk", "skeptic"])
        # LOGGER: chain intact, and the decision was written before the order and its result.
        ok, n, problem = audit.verify(head=st["audit_head"])
        self.assertTrue(ok, problem)
        entries = [json.loads(l) for f in audit._files(audit.audit_dir()) for l in open(f)]
        kinds = [(e["kind"], e.get("symbol")) for e in entries]
        self.assertLess(kinds.index(("decision", "AAPL")), kinds.index(("order", "AAPL")))
        self.assertLess(kinds.index(("order", "AAPL")), kinds.index(("result", "AAPL")))
        calls = [c[0] for e in entries if e["kind"] == "tool_calls" for c in e["data"]["calls"]]
        self.assertIn("buy_notional", calls)
        self.assertIn("recent_news", calls)

        # 15 minutes later, still crashing: SKEPTIC vetoes again but doesn't alert again.
        with unittest.mock.patch("time.time", lambda: b.articles["AAPL"][0]["t"] + 600 + 900):
            st = self.run_bot(b)
        self.assertEqual(st["desk"]["symbols"]["NVDA"]["verdicts"][-1]["agent"], "skeptic")
        self.assertEqual(len(st["desk_alerts"]), 1)
        self.assertTrue(audit.verify(head=st["audit_head"])[0])

    def test_stale_or_undated_data_blocks_the_buy(self):
        for age, tag in ((60 * 60, "stale"), (None, "incomplete")):
            with self.subTest(tag=tag), open_limits(DATA_AGE_LIMIT=20):
                os.path.exists(config.STATE_FILE) and os.remove(config.STATE_FILE)
                b = self.news_broker(data_age=age)
                st = self.run_bot(b)
                self.assertEqual(b.orders, [])
                self.assertEqual(st["desk"]["symbols"]["AAPL"]["verdicts"][-1]["tag"], tag)

    def test_missing_limit_blocks_buys(self):
        with open_limits(MAX_DRAWDOWN_PCT=None):
            b = self.news_broker()
            st = self.run_bot(b)
        self.assertEqual(b.orders, [])
        self.assertIn("MAX_DRAWDOWN_PCT", st["desk"]["symbols"]["AAPL"]["verdicts"][-1]["note"])

    def test_kill_switch_trips_blocks_buys_keeps_stop_losses_and_waits_for_reset(self):
        import bot
        json.dump({"history": [], "trades": [], "baseline_equity": 1000.0}, open(config.STATE_FILE, "w"))
        with open_limits(DAILY_LOSS_LIMIT=20):
            b = self.news_broker()
            self.run_bot(b)                               # day starts at $1000 of bot equity (buys AAPL)
            b.orders.clear(); b.qty.pop("AAPL")           # say AAPL was sold since, so it's buyable again
            b.equity = 975.0                              # down $25 today
            b.closes["NVDA"] = [94, 94]; b.qty["NVDA"] = 1.0   # NVDA held, 6% under its $100 entry
            st = self.run_bot(b)
            self.assertIn("daily loss limit", st["kill_switch"]["reason"])
            self.assertEqual(b.orders, [("SELL", "NVDA")])      # stop-loss still runs
            self.assertEqual(sum("Kill switch" in a["message"] for a in st["desk_alerts"]), 1)
            b.equity = 1000.0                             # recovering doesn't switch it off
            b.closes["NVDA"] = [100, 100.5]
            st = self.run_bot(b)
            self.assertTrue(st["kill_switch"])
            self.assertEqual(st["desk"]["symbols"]["AAPL"]["verdicts"][-1]["tag"], "kill-switch")
            bot.reset_kill_switch(logging.getLogger("test-desk"))
            st = json.load(open(config.STATE_FILE))
            self.assertIsNone(st["kill_switch"])
            self.assertTrue(audit.verify(head=st["audit_head"])[0])

    def test_drawdown_trips_the_kill_switch(self):
        import bot
        prior = {"equity_peak": 1100.0, "day_start": {"date": "2026-11-30", "equity": 1050.0}}
        with open_limits(MAX_DRAWDOWN_PCT=3, DAILY_LOSS_LIMIT=1000):
            kill, day, peak, tripped = bot.check_kill_switch(prior, 1070.0, "2026-11-30")   # 2.7% down
            self.assertEqual((kill, tripped), (None, False))
            kill, day, peak, tripped = bot.check_kill_switch(prior, 1065.0, "2026-12-01")
            self.assertEqual(day, {"date": "2026-12-01", "equity": 1065.0})     # new day, new baseline
            kill, day, peak, tripped = bot.check_kill_switch(prior, 1066.0, "2026-11-30")   # 3.1% down
            self.assertTrue(tripped)
            self.assertIn("drawdown limit 3%", kill["reason"])

    def test_breaker_alerts_once(self):
        closes = [100.0] * 15 + [100.0 + i for i in range(1, 11)]          # a strong uptrend: "resume"
        with Patch(STRATEGY="trend", STAKES={"AAPL": 100.0}, SYMBOLS=["AAPL"], MAX_OVERALL_LOSS_DOLLARS=30.0):
            json.dump({"history": [], "trades": [], "baseline_equity": 1100.0}, open(config.STATE_FILE, "w"))
            b = FakeBroker(closes={"AAPL": closes}, articles={"AAPL": []})
            for _ in range(3):
                st = self.run_bot(b)
            self.assertTrue(st["paused"])
            self.assertEqual(sum("Circuit breaker" in a["message"] for a in st["desk_alerts"]), 1)


if __name__ == "__main__":
    unittest.main()
