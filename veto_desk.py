"""Veto desk: a PAPER-ONLY risk filter for brand-new Solana memecoins.

Before every (paper) buy it asks one question: how does THIS coin kill me? Six agents, one threat each.
Any of them can say no, and none can buy alone. One veto kills: no vote, no override. PASS is the default.

    1. RUG         mint or freeze authority still open, top 10 holders own over 30%, liquidity that can
                   be pulled, a dev holding over 3%, linked wallet networks
    2. SNIPER      coin younger than 20 minutes, or early sniper wallets still holding over 10%
    3. LIQUIDITY   under $40k liquidity, under 8% of FDV, liquidity jumped 20%+ in one scan, under 150
                   trades an hour, or 24h volume over 3x liquidity
    4. NARRATIVE   the story on X: stage, shill pattern, catalysts, dev red flags (needs an X data source)
    5. COURT       final judge: names how the coin most likely kills a buyer, BUY only if nothing above
                   vetoed and the narrative is early and organic
    6. EXIT GUARD  re-runs the kill checks on every open paper position; any kill = paper sell

Honest limits:
  * No wallet, no private keys, no orders. The "book" is a JSON file of pretend positions.
  * A check this code can't run counts as a veto ("can't rule it out"). Not checked yet: linked wallet
    networks, dev holdings and early sniper wallets (they need transaction-history analysis), LP locks on
    pools that have LP tokens, and anything on X (needs a paid X or xAI key). Until NARRATIVE has a source,
    COURT says PASS to everything. That's the prompt's own rule, not a bug.
  * Most new coins die. A filter like this can avoid some known traps; it can't find winners.

Data: GeckoTerminal (free, no key) for new pools, liquidity, FDV, trades and volume; the public Solana
RPC for mint/freeze authority and the biggest holders.

    python veto_desk.py --once                 # one scan, print every verdict
    python veto_desk.py --minutes 30           # scan every 60s, watch paper positions every 15s
    python veto_desk.py --report               # what killed the coins so far
"""

import argparse
import json
import os
import time
import urllib.request
from datetime import datetime, timezone

GECKO = "https://api.geckoterminal.com/api/v2/networks/solana"
RPC = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
OUT_DIR = os.getenv("VETO_DESK_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "memecoin"))
PAPER_STAKE = float(os.getenv("VETO_PAPER_STAKE", "10"))   # pretend dollars per paper buy
WATCH_HOURS = 6        # keep re-checking a coin this long after launch (it can't pass SNIPER for 20 min)

# The prompt's numbers.
TOP10_MAX_PCT = 30
DEV_MAX_PCT = 3
LP_BURNED_MIN_PCT = 95
MIN_AGE_MIN = 20
SNIPER_MAX_PCT = 10
MIN_LIQUIDITY = 40_000
MIN_LIQ_FDV_PCT = 8
MAX_LIQ_JUMP_PCT = 20
MIN_TRADES_HOUR = 150
MAX_VOL_LIQ = 3
BONDING_CURVE_DEXES = {"pump-fun"}   # no LP tokens: nobody can pull the liquidity out of the curve


# ---------------- data ----------------

def _get_json(url, body=None, tries=3):
    for attempt in range(tries):
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                     headers={"content-type": "application/json", "accept": "application/json",
                                              "user-agent": "veto-desk-paper/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            if isinstance(data, dict) and data.get("error", {}).get("code") == 429:
                raise RuntimeError("rate limited")
            return data
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(2 ** attempt)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_pool(p):
    """GeckoTerminal pool -> the fields the agents use."""
    a, rel = p["attributes"], p.get("relationships", {})
    tx = a.get("transactions", {}).get("h1", {})
    created = a.get("pool_created_at")
    return {"pool": a["address"], "name": a.get("name", "?"),
            "mint": rel.get("base_token", {}).get("data", {}).get("id", "").removeprefix("solana_"),
            "dex": rel.get("dex", {}).get("data", {}).get("id", ""),
            "created": datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp() if created else None,
            "liquidity": _f(a.get("reserve_in_usd")), "fdv": _f(a.get("fdv_usd")),
            "price": _f(a.get("base_token_price_usd")),
            "trades_h1": (tx.get("buys") or 0) + (tx.get("sells") or 0) if tx else None,
            "volume_h24": _f(a.get("volume_usd", {}).get("h24"))}


class Sources:
    """Live data. Tests swap this for a fake."""

    def new_pools(self):
        return [parse_pool(p) for p in _get_json(f"{GECKO}/new_pools?page=1")["data"]]

    def pools(self, addresses):
        out = []
        for i in range(0, len(addresses), 30):
            out += [parse_pool(p) for p in _get_json(f"{GECKO}/pools/multi/{','.join(addresses[i:i + 30])}")["data"]]
        return out

    def _rpc(self, method, params):
        res = _get_json(RPC, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if "error" in res:
            raise RuntimeError(res["error"].get("message", "rpc error"))
        return res["result"]

    def mint(self, mint):
        info = self._rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])["value"]["data"]["parsed"]["info"]
        return {"mint_authority": info.get("mintAuthority"), "freeze_authority": info.get("freezeAuthority"),
                "supply": int(info["supply"]), "decimals": info["decimals"]}

    def holders(self, mint):
        """Biggest token accounts as [(owner, raw amount)], largest first."""
        accts = self._rpc("getTokenLargestAccounts", [mint])["value"]
        owners = self._rpc("getMultipleAccounts", [[a["address"] for a in accts], {"encoding": "jsonParsed"}])["value"]
        return [((o or {}).get("data", {}).get("parsed", {}).get("info", {}).get("owner"), int(a["amount"]))
                for a, o in zip(accts, owners)]


# ---------------- agents ----------------

def veto(agent, threat, verified=True):
    return {"agent": agent, "threat": threat, "verified": verified}


def sniper(c, now):
    age = (now - c["created"]) / 60 if c["created"] else None
    if age is None:
        return [veto("SNIPER", "launch time unknown", False)]
    if age < MIN_AGE_MIN:
        return [veto("SNIPER", f"only {age:.0f} min old (under {MIN_AGE_MIN}): snipers and bundles still unload")]
    return [veto("SNIPER", f"early sniper wallets' share (limit {SNIPER_MAX_PCT}%) not checked", False)]


def liquidity(c, prev_liquidity=None):
    out, liq, fdv = [], c["liquidity"], c["fdv"]
    if liq is None:
        return [veto("LIQUIDITY", "liquidity unknown", False)]
    if liq < MIN_LIQUIDITY:
        out.append(veto("LIQUIDITY", f"liquidity ${liq:,.0f}, under ${MIN_LIQUIDITY:,}: you can't get out"))
    if fdv and liq / fdv * 100 < MIN_LIQ_FDV_PCT:
        out.append(veto("LIQUIDITY", f"liquidity is {liq / fdv * 100:.1f}% of FDV, under {MIN_LIQ_FDV_PCT}%"))
    if prev_liquidity is None:
        out.append(veto("LIQUIDITY", "liquidity jump can't be judged until the next scan", False))
    elif prev_liquidity > 0 and (liq / prev_liquidity - 1) * 100 >= MAX_LIQ_JUMP_PCT:
        out.append(veto("LIQUIDITY", f"liquidity jumped {(liq / prev_liquidity - 1) * 100:.0f}% since the last "
                                     f"scan: often fake liquidity before a pull"))
    if c["trades_h1"] is not None and c["trades_h1"] < MIN_TRADES_HOUR:
        out.append(veto("LIQUIDITY", f"{c['trades_h1']} trades in the last hour, under {MIN_TRADES_HOUR}"))
    if c["volume_h24"] and liq and c["volume_h24"] > MAX_VOL_LIQ * liq:
        out.append(veto("LIQUIDITY", f"24h volume is {c['volume_h24'] / liq:.1f}x liquidity (over {MAX_VOL_LIQ}x): "
                                     f"likely wash trading"))
    return out


def rug(c, mint_info, holders):
    out = []
    if mint_info is None:
        return [veto("RUG", "mint account couldn't be read", False)]
    if mint_info["mint_authority"]:
        out.append(veto("RUG", "mint authority is open: the dev can print more coins"))
    if mint_info["freeze_authority"]:
        out.append(veto("RUG", "freeze authority is open: the dev can freeze your coins so you can't sell"))
    if holders is None:
        out.append(veto("RUG", "top holders couldn't be read", False))
    elif mint_info["supply"]:
        # The pool's own vault holds the liquidity; it isn't a whale.
        others = [amt for owner, amt in holders if owner != c["pool"]]
        top10 = sum(sorted(others, reverse=True)[:10]) / mint_info["supply"] * 100
        if top10 > TOP10_MAX_PCT:
            out.append(veto("RUG", f"top 10 holders own {top10:.0f}% (over {TOP10_MAX_PCT}%)"))
    if c["dex"] not in BONDING_CURVE_DEXES:
        out.append(veto("RUG", f"LP burned/locked share (need {LP_BURNED_MIN_PCT}%) not checked on {c['dex'] or '?'}",
                        False))
    out.append(veto("RUG", f"dev holding (limit {DEV_MAX_PCT}%) and linked wallet networks not checked", False))
    return out


def narrative(c):
    return [veto("NARRATIVE", "no X data source connected, so the story and shill pattern are unknown", False)]


def court(vetoes):
    """COURT: names the likeliest death. BUY only if nobody vetoed."""
    if not vetoes:
        return "BUY", "no death visible yet"
    # A rug or no way out is a worse death than "too young", which time fixes.
    rank = {"RUG": 0, "LIQUIDITY": 1, "SNIPER": 2, "NARRATIVE": 3}
    proven = sorted((v for v in vetoes if v["verified"]), key=lambda v: rank.get(v["agent"], 9))
    worst = (proven or vetoes)[0]
    return "PASS", f"{worst['agent']}: {worst['threat']}"


def judge(c, now, src, prev_liquidity=None, rpc_cache=None):
    """Runs the agents cheapest-first. Coins dead on free data skip the on-chain lookups (one veto kills).
    Returns a verdict dict."""
    vetoes = sniper(c, now) + liquidity(c, prev_liquidity)
    checked = ["SNIPER", "LIQUIDITY"]
    if not [v for v in vetoes if v["verified"]]:
        cache = rpc_cache if rpc_cache is not None else {}
        hit = cache.get(c["mint"])
        if not hit or now - hit[0] > 600:
            try:
                m = src.mint(c["mint"])
            except Exception:
                m = None
            try:
                h = src.holders(c["mint"]) if m else None
            except Exception:
                h = None
            hit = cache[c["mint"]] = (now, m, h)
        vetoes += rug(c, hit[1], hit[2]) + narrative(c)
        checked += ["RUG", "NARRATIVE"]
    decision, death = court(vetoes)
    return {"t": now, "pool": c["pool"], "mint": c["mint"], "name": c["name"], "decision": decision,
            "likeliest_death": death, "vetoes": vetoes, "checked": checked,
            "snapshot": {k: c[k] for k in ("liquidity", "fdv", "price", "trades_h1", "volume_h24", "created", "dex")}}


# ---------------- desk ----------------

class Desk:
    def __init__(self, src=None, out_dir=OUT_DIR):
        self.src, self.dir = src or Sources(), out_dir
        os.makedirs(self.dir, exist_ok=True)
        self.book_path = os.path.join(self.dir, "paper_book.json")
        self.book = self._load()
        self.rpc_cache = {}

    def _load(self):
        try:
            with open(self.book_path) as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return {"watch": {}, "open": {}, "closed": [], "stats": {"scanned": 0, "pass": 0, "buy": 0, "deaths": {}}}

    def _save(self):
        tmp = self.book_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.book, f, indent=1)
        os.replace(tmp, self.book_path)

    def _log(self, entry):
        with open(os.path.join(self.dir, "verdicts.jsonl"), "a") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")

    def scan(self, now=None):
        """SCAN: new launches join the watchlist; every watched coin goes past the agents."""
        now = now or time.time()
        watch = self.book["watch"]
        for c in self.src.new_pools():
            watch.setdefault(c["pool"], {"first_seen": now, "liquidity": None})
        for pool in [p for p, w in watch.items() if now - w["first_seen"] > WATCH_HOURS * 3600]:
            del watch[pool]
        coins = self.src.pools([p for p in watch if p not in self.book["open"]]) if watch else []
        verdicts = []
        for c in coins:
            v = judge(c, now, self.src, watch[c["pool"]]["liquidity"], self.rpc_cache)
            watch[c["pool"]]["liquidity"] = c["liquidity"]
            stats = self.book["stats"]
            stats["scanned"] += 1
            stats["pass" if v["decision"] == "PASS" else "buy"] += 1
            killer = v["likeliest_death"].split(":")[0]
            stats["deaths"][killer] = stats["deaths"].get(killer, 0) + (v["decision"] == "PASS")
            if v["decision"] == "BUY" and c["price"]:
                self.book["open"][c["pool"]] = {"name": c["name"], "mint": c["mint"], "t": now, "price": c["price"],
                                                "dollars": PAPER_STAKE, "entry_liquidity": c["liquidity"]}
            self._log(v)
            verdicts.append(v)
        self._save()
        return verdicts

    def guard(self, now=None):
        """EXIT GUARD: any kill check firing on an open paper position = paper sell."""
        now = now or time.time()
        if not self.book["open"]:
            return []
        sold = []
        for c in self.src.pools(list(self.book["open"])):
            pos = self.book["open"][c["pool"]]
            v = judge(c, now, self.src, pos["entry_liquidity"], self.rpc_cache)
            proven = [x for x in v["vetoes"] if x["verified"]]
            if proven and c["price"]:
                pnl = pos["dollars"] * (c["price"] / pos["price"] - 1)
                self.book["closed"].append({**pos, "exit_t": now, "exit_price": c["price"], "pnl": round(pnl, 2),
                                            "why": f"{proven[0]['agent']}: {proven[0]['threat']}"})
                del self.book["open"][c["pool"]]
                sold.append(self.book["closed"][-1])
                self._log({"t": now, "pool": c["pool"], "decision": "PAPER SELL", "why": sold[-1]["why"]})
        self._save()
        return sold

    def report(self):
        s = self.book["stats"]
        lines = [f"Veto desk (paper only): {s['scanned']} checks, {s['pass']} PASS, {s['buy']} paper BUY",
                 "What killed them (likeliest death named by COURT):"]
        for k, n in sorted(s["deaths"].items(), key=lambda kv: -kv[1]):
            lines.append(f"  {k:<10} {n}")
        lines.append(f"Open paper positions: {len(self.book['open'])} · closed: {len(self.book['closed'])}, "
                     f"paper P&L ${sum(x['pnl'] for x in self.book['closed']):+.2f}")
        return "\n".join(lines)


def _line(v):
    return f"{v['decision']:<4}  {v['name'][:28]:<28}  {v['likeliest_death'][:110]}"


def main():
    p = argparse.ArgumentParser(description="Paper-only veto desk for new Solana memecoins.")
    p.add_argument("--once", action="store_true", help="one scan, print every verdict")
    p.add_argument("--minutes", type=float, default=0, help="scan every 60s and guard every 15s for this long")
    p.add_argument("--report", action="store_true")
    args = p.parse_args()
    desk = Desk()
    if args.report:
        print(desk.report())
        return
    if args.once or not args.minutes:
        for v in desk.scan():
            print(_line(v))
        print("\n" + desk.report())
        return
    end, next_scan = time.time() + args.minutes * 60, 0
    while time.time() < end:
        if time.time() >= next_scan:
            for v in desk.scan():
                if v["decision"] == "BUY" or "RUG" in v["checked"]:
                    print(_line(v), flush=True)
            next_scan = time.time() + 60
        for s in desk.guard():
            print(f"PAPER SELL {s['name']}: {s['why']} (${s['pnl']:+.2f})", flush=True)
        time.sleep(15)
    print("\n" + desk.report())


if __name__ == "__main__":
    main()
