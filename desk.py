"""EXECUTOR: the last check before the broker, and the only agent that builds orders.

It never invents trades and never edits a plan. It keeps its own count of what happened this cycle
instead of trusting the other agents, so a bug in one of them (a size that's too big, a second buy
of the same stock) is caught by a second, independent check.

Rules:
  * A buy needs a complete plan (any empty field = BLOCKED), valid signatures from ANALYST, SKEPTIC
    and RISK on exactly the plan as it stands, no veto from any agent, a real price, a size above
    zero and within the stock's stake, ANALYST's request and the operator's position and exposure
    limits, no earlier trade in this stock this cycle, room under the daily trade limit, and money in
    stocks (at cost) staying within TOTAL_BUDGET. On a live account it also needs the operator to
    approve that plan.
  * The order is built from the plan: same stock, same side, the size RISK signed. Nothing else.
  * Sells are always approved. They carry out the exit rules a plan committed to when it bought, and
    blocking a stop-loss would remove the safety net, so EXECUTOR records exits and never stops them.
  * It raises an alert only when a person should look: the kill switch or circuit breaker tripped,
    it had to block something the other agents let through, an order failed, or SKEPTIC stopped a
    crashing stock ANALYST liked.
"""

import time

import config
import agents
from plan import APPROVERS

MAX_NOTE = 300


class Executor:
    def __init__(self, cycle_t=None, operator_approve=None):
        self.t = cycle_t or time.time()
        self.operator_approve = operator_approve   # live accounts: fn(plan) -> True/False
        self.verdicts = {}      # symbol -> [verdict dicts, in the order the agents spoke]
        self.final = {}         # symbol -> final action this cycle
        self.alerts = []
        self.traded = set()     # symbols bought or sold this cycle (EXECUTOR's own count)
        self.spent = 0.0        # dollars bought this cycle (EXECUTOR's own count)

    # -- listening ---------------------------------------------------------------------------
    def hear(self, symbol, verdict):
        if verdict is None:
            return
        d = verdict.to_dict()
        d["note"] = d.get("note", "")[:MAX_NOTE]
        self.verdicts.setdefault(symbol, []).append(d)

    def alert(self, symbol, message, level="warn"):
        self.alerts.append({"t": time.time(), "symbol": symbol, "level": level, "message": message[:MAX_NOTE]})

    # -- reviewing ---------------------------------------------------------------------------
    def _plan_problem(self, plan, symbol, stake):
        if plan is None:
            return "no signed plan"
        missing = plan.missing()
        if missing:
            plan.status = "blocked"
            return f"plan BLOCKED — missing {', '.join(missing)}"
        if plan.asset != symbol or plan.side != "buy":
            return f"order ({symbol} buy) doesn't match the plan ({plan.asset} {plan.side})"
        for agent in APPROVERS:
            if agent not in plan.required_approvals:
                return f"plan doesn't require {agent.upper()}'s approval"
            if not plan.signature_ok(agent):
                return (f"{agent.upper()} never approved this plan" if agent not in plan.approvals
                        else f"plan changed after {agent.upper()} approved it")
        if plan.author in ("skeptic", "risk", "executor"):
            return f"{plan.author.upper()} wrote the plan, so it can't also approve it"
        if abs(stake - plan.max_position) > 0.005:
            return f"order size ${stake:.2f} isn't the ${plan.max_position:.2f} RISK approved"
        if plan.max_position > plan.requested_size + 0.01:
            return f"RISK's ${plan.max_position:.2f} is more than ANALYST's ${plan.requested_size:.2f} request"
        return None

    def review_buy(self, symbol, plan, price, open_value, trades_today, equity=None, position_cost=0.0):
        """Returns (approved, note). open_value: dollars already put into open positions in earlier
        cycles, at cost. equity: the bot's equity, for re-checking the operator's limits."""
        stake = plan.max_position if plan is not None and plan.max_position is not None else 0.0
        said = self.verdicts.get(symbol, [])
        problem = None
        if not any(v["agent"] == "analyst" and v["action"] == "buy" for v in said):
            problem = "ANALYST never proposed this buy"
        elif any(v["action"] == "veto" for v in said):
            vetoers = sorted({v["agent"].upper() for v in said if v["action"] == "veto"})
            problem = f"vetoed by {', '.join(vetoers)}"
        else:
            problem = self._plan_problem(plan, symbol, stake)
        if problem is None:
            if not price or price <= 0:
                problem = "no valid price"
            elif not stake or stake <= 0:
                problem = "size is zero"
            elif stake > config.STAKES.get(symbol, 0) + 0.01:
                problem = f"size ${stake:.2f} is over this stock's ${config.STAKES.get(symbol, 0):.2f} stake"
            elif symbol in self.traded:
                problem = "already traded this stock this cycle"
            elif trades_today >= config.MAX_TRADES_PER_DAY:
                problem = f"daily limit of {config.MAX_TRADES_PER_DAY} trades reached"
            elif open_value + self.spent + stake > config.TOTAL_BUDGET + 0.01:
                problem = (f"would have ${open_value + self.spent + stake:.2f} put into stocks, "
                           f"over the ${config.TOTAL_BUDGET:.2f} budget")
            elif equity is not None and config.missing_limits():
                problem = f"operator limit(s) not set: {', '.join(config.missing_limits())}"
            elif equity is not None:
                room, cap_note = agents.operator_caps(equity, position_cost, open_value, self.spent)
                if stake > room + 0.01:
                    problem = f"size ${stake:.2f} is over the room left under the {cap_note}"
        if problem is None and "operator" in plan.required_approvals:
            approved = bool(self.operator_approve and self.operator_approve(plan))
            if approved:
                plan.approvals["operator"] = f"operator:{plan.fingerprint('risk')}"
            else:
                problem = "operator approval needed for a live order, and it wasn't given"
        if problem:
            if plan is not None and plan.status not in ("blocked", "rejected"):
                plan.reject("blocked", problem)
            self._note(symbol, "veto", f"blocked buy: {problem}")
            self.alert(symbol, f"EXECUTOR blocked a ${stake or 0:.2f} buy — {problem}. "
                               f"Another agent let this through; worth a look.")
            return False, problem
        plan.status = "approved"
        self._note(symbol, "approve", f"approved buy ${stake:.2f} @ ~${price:.2f} (plan {plan.plan_id})")
        return True, "approved"

    @staticmethod
    def order_for(plan):
        """The order, built only from the signed plan."""
        return {"symbol": plan.asset, "side": plan.side.upper(), "dollars": plan.max_position, "plan": plan.plan_id}

    def review_sell(self, symbol, reason):
        """Exits are never blocked; this only records them."""
        self._note(symbol, "approve", f"approved sell ({reason})")
        return True, "approved"

    def filled(self, symbol, side, dollars=0.0):
        self.traded.add(symbol)
        if side == "BUY":
            self.spent += dollars

    def done(self, symbol, action):
        self.final[symbol] = action

    def _note(self, symbol, action, note):
        self.verdicts.setdefault(symbol, []).append({"agent": "executor", "action": action, "note": note[:MAX_NOTE]})

    # -- reporting ---------------------------------------------------------------------------
    def report(self):
        """This cycle, per symbol: every agent's verdict in order and the final action."""
        return {"t": self.t,
                "symbols": {s: {"final": self.final.get(s, "hold"), "verdicts": v} for s, v in self.verdicts.items()}}

    def log_entries(self):
        """Flat per-agent records, so each agent keeps its own history on the dashboard. SCOUT's quiet
        reports are left out (they'd crowd out everything else); they're still in the audit log."""
        return [{"t": self.t, "symbol": s, **v} for s, vs in self.verdicts.items() for v in vs
                if not (v["agent"] == "scout" and v["action"] == "quiet")]
