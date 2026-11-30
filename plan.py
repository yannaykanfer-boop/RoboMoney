"""The trade plan: the one document every agent on the desk works on.

ANALYST writes it, SKEPTIC tries to reject it, RISK sizes it, EXECUTOR checks it and builds the order
from it, and LOGGER keeps a copy. A plan with any required field empty is BLOCKED.

Signatures: each approving agent stores a fingerprint (SHA-256) of the plan as it stood when it
signed. If anything it signed changes afterwards, the fingerprint no longer matches and EXECUTOR
refuses the plan. ANALYST and SKEPTIC sign the thesis (what to trade, why, entry, invalidation, exit);
RISK signs the thesis plus its size. This catches a plan edited after approval; it doesn't prove
which code signed, since every agent runs in the same program.
"""

import hashlib
import json
from dataclasses import dataclass, field, asdict

# Every field the operator's checklist requires, in the order the dashboard shows them.
REQUIRED = ("asset", "market", "side", "timestamp", "data_time", "sources", "reason", "entry_condition",
            "invalidation", "exit_condition", "max_position", "fees_slippage", "known_risks",
            "evidence_against", "required_approvals")
# What ANALYST and SKEPTIC sign. RISK signs these plus SIZE_FIELDS.
THESIS_FIELDS = ("asset", "market", "side", "timestamp", "data_time", "sources", "reason", "entry_condition",
                 "invalidation", "exit_condition", "requested_size", "known_risks", "evidence_against",
                 "required_approvals")
SIZE_FIELDS = ("max_position", "fees_slippage")
SIZED_BY = {"risk"}           # agents whose signature covers the size too
APPROVERS = ("analyst", "skeptic", "risk")


def _empty(value):
    return value is None or value == "" or value == [] or value == {}


@dataclass
class TradePlan:
    asset: str
    side: str                                   # "buy" (sells follow the exit rules of the plan that bought)
    market: str = ""
    timestamp: float = 0.0                      # when ANALYST wrote it
    data_time: float = None                     # time of the newest price bar behind it
    sources: list = field(default_factory=list)
    reason: str = ""
    entry_condition: str = ""
    invalidation: str = ""
    exit_condition: str = ""
    requested_size: float = 0.0                 # ANALYST's ask: the operator's stake for this stock
    max_position: float = None                  # RISK: dollars for this order (never above requested_size)
    fees_slippage: float = None                 # RISK: estimated round-trip fees + slippage, dollars
    known_risks: list = field(default_factory=list)
    evidence_against: list = field(default_factory=list)
    required_approvals: list = field(default_factory=lambda: list(APPROVERS))
    author: str = "analyst"
    approvals: dict = field(default_factory=dict)   # agent -> "agent:fingerprint"
    status: str = "draft"                       # draft | rejected | blocked | approved | executed
    problems: list = field(default_factory=list)

    # -- checks ------------------------------------------------------------------------------
    def missing(self, fields=REQUIRED):
        return [f for f in fields if _empty(getattr(self, f))]

    def data_age_minutes(self, now):
        return None if self.data_time is None else max(0.0, (now - self.data_time) / 60)

    # -- signatures --------------------------------------------------------------------------
    def fingerprint(self, agent):
        fields = THESIS_FIELDS + (SIZE_FIELDS if agent in SIZED_BY else ())
        body = json.dumps({f: getattr(self, f) for f in fields}, sort_keys=True, default=str)
        return hashlib.sha256(body.encode()).hexdigest()[:16]

    def sign(self, agent):
        self.approvals[agent] = f"{agent}:{self.fingerprint(agent)}"

    def signature_ok(self, agent):
        return self.approvals.get(agent) == f"{agent}:{self.fingerprint(agent)}"

    @property
    def plan_id(self):
        return f"{self.asset}-{int(self.timestamp)}-{self.fingerprint('analyst')[:6]}"

    # -- state -------------------------------------------------------------------------------
    def reject(self, status, problem):
        self.status = status
        self.problems.append(problem)

    def to_dict(self):
        return {"id": self.plan_id, **asdict(self)}
