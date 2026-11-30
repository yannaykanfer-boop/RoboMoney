"""Offline tests for veto_desk.py (paper-only memecoin veto desk). No network: a fake data source."""
import os, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import veto_desk as vd  # noqa: E402

NOW = 1_800_000_000.0


def coin(**kw):
    c = {"pool": "POOL", "name": "TEST / SOL", "mint": "MINT", "dex": "pump-fun", "created": NOW - 3600,
         "liquidity": 100_000.0, "fdv": 500_000.0, "price": 0.001, "trades_h1": 400, "volume_h24": 150_000.0}
    c.update(kw)
    return c


class FakeSource:
    def __init__(self, coins, mint=None, holders=None, fail=False):
        self.coins = {c["pool"]: c for c in coins}
        self.mint_info = mint or {"mint_authority": None, "freeze_authority": None, "supply": 1000, "decimals": 6}
        self.holder_list = holders if holders is not None else [("POOL", 600), ("a", 20), ("b", 20)]
        self.fail, self.rpc_calls = fail, 0
    def new_pools(self): return list(self.coins.values())
    def pools(self, addrs): return [self.coins[a] for a in addrs if a in self.coins]
    def mint(self, m):
        self.rpc_calls += 1
        if self.fail: raise RuntimeError("429")
        return self.mint_info
    def holders(self, m):
        if self.fail: raise RuntimeError("429")
        return self.holder_list


def threats(vetoes, verified=True):
    return [v["threat"] for v in vetoes if v["verified"] == verified]


class AgentTests(unittest.TestCase):
    def test_sniper(self):
        self.assertIn("only 5 min old", threats(vd.sniper(coin(created=NOW - 300), NOW))[0])
        self.assertEqual(threats(vd.sniper(coin(), NOW)), [])          # old enough...
        self.assertTrue(threats(vd.sniper(coin(), NOW), False))         # ...but sniper wallets unchecked

    def test_liquidity_rules(self):
        self.assertEqual(threats(vd.liquidity(coin(), prev_liquidity=100_000)), [])
        cases = [(dict(liquidity=30_000.0), "under $40,000"), (dict(fdv=2_000_000.0), "% of FDV"),
                 (dict(trades_h1=100), "under 150"), (dict(volume_h24=400_000.0), "wash trading")]
        for kw, expect in cases:
            with self.subTest(expect=expect):
                self.assertTrue(any(expect in t for t in threats(vd.liquidity(coin(**kw), 100_000))))
        self.assertIn("jumped 25%", threats(vd.liquidity(coin(liquidity=125_000.0), 100_000))[0])
        self.assertTrue(threats(vd.liquidity(coin(), None), False))      # first sighting: jump unknown

    def test_rug(self):
        open_mint = {"mint_authority": "dev", "freeze_authority": "dev", "supply": 1000, "decimals": 6}
        t = threats(vd.rug(coin(), open_mint, [("POOL", 600)]))
        self.assertTrue(any("mint authority" in x for x in t) and any("freeze authority" in x for x in t))
        # The pool's vault (600) isn't counted as a whale; the other 10 own 40% -> kill.
        whales = [("POOL", 600)] + [(f"w{i}", 40) for i in range(10)]
        self.assertIn("top 10 holders own 40%", threats(vd.rug(coin(), FakeSource([]).mint_info, whales))[0])
        self.assertEqual(threats(vd.rug(coin(), FakeSource([]).mint_info, [("POOL", 900), ("a", 50)])), [])
        self.assertTrue(any("LP burned" in x for x in threats(vd.rug(coin(dex="raydium"), FakeSource([]).mint_info,
                                                                       []), False)))
        self.assertEqual(threats(vd.rug(coin(), None, None), False), ["mint account couldn't be read"])

    def test_court_names_the_worst_death_and_pass_is_default(self):
        vetoes = vd.sniper(coin(created=NOW - 60), NOW) + [vd.veto("RUG", "mint authority is open")]
        self.assertEqual(vd.court(vetoes), ("PASS", "RUG: mint authority is open"))
        self.assertEqual(vd.court([vd.veto("NARRATIVE", "unknown", False)])[0], "PASS")   # unknown = no
        self.assertEqual(vd.court([]), ("BUY", "no death visible yet"))


class JudgeTests(unittest.TestCase):
    def test_dead_on_free_data_skips_the_chain_lookups(self):
        src = FakeSource([])
        v = vd.judge(coin(created=NOW - 60), NOW, src, 100_000)
        self.assertEqual((v["decision"], v["checked"], src.rpc_calls), ("PASS", ["SNIPER", "LIQUIDITY"], 0))

    def test_survivor_gets_every_check_and_still_passes_without_x_data(self):
        src = FakeSource([])
        v = vd.judge(coin(), NOW, src, 100_000)
        self.assertEqual(v["checked"], ["SNIPER", "LIQUIDITY", "RUG", "NARRATIVE"])
        self.assertEqual(v["decision"], "PASS")
        self.assertTrue(any(x["agent"] == "NARRATIVE" for x in v["vetoes"]))
        self.assertFalse([x for x in v["vetoes"] if x["verified"]])      # nothing proven, still a no

    def test_rpc_failure_is_a_veto_not_a_pass(self):
        v = vd.judge(coin(), NOW, FakeSource([], fail=True), 100_000)
        self.assertIn("mint account couldn't be read", [x["threat"] for x in v["vetoes"]])
        self.assertEqual(v["decision"], "PASS")


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def test_scan_watches_logs_and_counts(self):
        src = FakeSource([coin(created=NOW - 60), coin(pool="P2", liquidity=5_000.0)])
        d = vd.Desk(src, self.dir)
        out = d.scan(NOW)
        self.assertEqual([v["decision"] for v in out], ["PASS", "PASS"])
        self.assertEqual(d.book["stats"]["deaths"], {"SNIPER": 1, "LIQUIDITY": 1})
        self.assertEqual(set(d.book["watch"]), {"POOL", "P2"})
        self.assertEqual(len(open(os.path.join(self.dir, "verdicts.jsonl")).readlines()), 2)
        self.assertEqual(vd.Desk(src, self.dir).book["stats"]["scanned"], 2)          # saved to disk
        self.assertIn("2 PASS, 0 paper BUY", d.report())

    def test_watchlist_forgets_old_coins(self):
        d = vd.Desk(FakeSource([coin()]), self.dir)
        d.scan(NOW)
        d.src = FakeSource([])
        d.scan(NOW + (vd.WATCH_HOURS + 1) * 3600)
        self.assertEqual(d.book["watch"], {})

    def test_paper_buy_and_exit_guard(self):
        # Force COURT to see no vetoes, to check the paper book and EXIT GUARD plumbing.
        src = FakeSource([coin()])
        d = vd.Desk(src, self.dir)
        orig = vd.judge
        try:
            vd.judge = lambda c, now, s, prev=None, cache=None: dict(orig(c, now, s, prev, cache), decision="BUY",
                                                                     vetoes=[])
            d.scan(NOW)
        finally:
            vd.judge = orig
        self.assertIn("POOL", d.book["open"])
        self.assertEqual(d.guard(NOW + 15), [])                           # nothing proven wrong: hold
        src.coins["POOL"] = coin(liquidity=20_000.0, price=0.0005)        # liquidity pulled
        sold = d.guard(NOW + 30)
        self.assertEqual(len(sold), 1)
        self.assertEqual(sold[0]["pnl"], -5.0)
        self.assertIn("LIQUIDITY", sold[0]["why"])
        self.assertEqual(d.book["open"], {})


class ParseTests(unittest.TestCase):
    def test_parse_pool(self):
        raw = {"attributes": {"address": "P", "name": "X / SOL", "pool_created_at": "2026-11-30T22:17:17Z",
                              "reserve_in_usd": "2623.6", "fdv_usd": "3671.5", "base_token_price_usd": "0.000005",
                              "transactions": {"h1": {"buys": 33, "sells": 19}}, "volume_usd": {"h24": "3070.1"}},
               "relationships": {"base_token": {"data": {"id": "solana_MINTpump"}}, "dex": {"data": {"id": "pump-fun"}}}}
        c = vd.parse_pool(raw)
        self.assertEqual((c["mint"], c["dex"], c["trades_h1"], c["liquidity"]), ("MINTpump", "pump-fun", 52, 2623.6))


if __name__ == "__main__":
    unittest.main()
