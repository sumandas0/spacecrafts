"""Finance agent: how much risk to take, given where we stand, and where the next dollar should go.

The other money agents protect cash. This one decides how hard to push. A company that is far behind
gains nothing by finishing a safe 80th: only variance can move it up, so the reserve comes down and
the stake cap goes up. A company near the top does the opposite.

  posture       DEFEND / BALANCED / AGGRESSIVE from our rank, the gap to the leader and the ticks left,
                as a cash reserve, a cap on one unproven stake and whether to draw credit
  kelly         the growth-optimal share of the bankroll for one bet: p - (1 - p) / b
  funding plan  campaigns ranked by expected profit per dollar per tick, funded greedily from the
                bankroll (cash above the reserve, plus unused credit when the posture allows it)
  probe or not  if the small first test costs nearly as much as the real thing, skip it: fly the
                full load, which teaches the same lesson and pays if it works

Advisory. It prints the two supervisor settings that carry a posture (`FORTRESS_RESERVE_USD`,
`KELLY_CAP_FRAC`) and never changes them itself.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class Posture:
    name: str
    reserve_usd: float
    unproven_cap_frac: float
    use_credit: bool
    why: str


def posture(our_nev_usd: float, leader_nev_usd: float, rank: int, companies: int, ticks_left: int) -> Posture:
    behind = leader_nev_usd / our_nev_usd if our_nev_usd > 0 else math.inf
    top_share = rank / max(1, companies)
    if top_share <= 0.10 and behind < 2.0:
        return Posture("DEFEND", 1_000_000.0, 0.15, False,
                       f"rank {rank} of {companies}, within {behind:.1f}x of the leader: protect the position")
    if top_share <= 0.35 or behind < 4.0:
        return Posture("BALANCED", 600_000.0, 0.25, False,
                       f"rank {rank} of {companies}, {behind:.1f}x behind the leader: press, but keep a cushion")
    gap = "not yet positive" if behind == math.inf else f"{behind:.0f}x behind the leader"
    return Posture("AGGRESSIVE", 350_000.0, 0.40, ticks_left > 600,
                   f"rank {rank} of {companies}, {gap}, {ticks_left} ticks left: a safe finish changes nothing, so take variance")


def kelly_fraction(p_success: float, profit_usd: float, cost_usd: float) -> float:
    """Share of the bankroll that maximises long-run growth for a bet that pays `profit` on `cost` with
    probability p and loses the cost otherwise. Zero when the bet is not worth taking."""
    if cost_usd <= 0 or profit_usd <= 0:
        return 0.0
    b = profit_usd / cost_usd
    return max(0.0, min(1.0, p_success - (1.0 - p_success) / b))


@dataclass(frozen=True)
class Opportunity:
    key: str
    title: str
    cost_usd: float              # one full cycle
    revenue_usd: float
    p_success: float
    cycle_ticks: int
    probe_cost_usd: Optional[float] = None
    probe_revenue_usd: Optional[float] = None

    @property
    def expected_profit_usd(self) -> float:
        return self.p_success * self.revenue_usd - self.cost_usd

    @property
    def ev_per_dollar_tick(self) -> float:
        return self.expected_profit_usd / self.cost_usd / max(1, self.cycle_ticks) if self.cost_usd > 0 else 0.0

    @property
    def skip_probe(self) -> bool:
        """True when the probe costs at least 70% of a full cycle: it buys the same proof for less return."""
        return self.probe_cost_usd is not None and self.probe_cost_usd >= 0.7 * self.cost_usd


@dataclass(frozen=True)
class Allocation:
    key: str
    title: str
    cycles: int
    spend_usd: float
    expected_profit_usd: float
    expected_usd_per_tick: float
    kelly: float
    note: str


def funding_plan(opps: List[Opportunity], cash_usd: float, debt_usd: float, credit_limit_usd: float, pos: Posture,
                 ticks_left: int) -> Dict[str, Any]:
    """Fund the best opportunities first until the bankroll or the Kelly stake runs out."""
    credit = max(0.0, credit_limit_usd - debt_usd) if pos.use_credit else 0.0
    bankroll = max(0.0, cash_usd - pos.reserve_usd) + credit
    total = cash_usd + credit
    left, out, skipped = bankroll, [], []
    for o in sorted(opps, key=lambda o: -o.ev_per_dollar_tick):
        if o.expected_profit_usd <= 0:
            skipped.append(f"{o.title}: expected profit is negative at a {o.p_success:.0%} success chance")
            continue
        if o.cycle_ticks >= ticks_left:
            skipped.append(f"{o.title}: one cycle takes {o.cycle_ticks} ticks and {ticks_left} are left")
            continue
        k = kelly_fraction(o.p_success, o.revenue_usd - o.cost_usd, o.cost_usd)
        stake = min(left, k * total)
        cycles = int(stake // o.cost_usd)
        if cycles == 0 and left >= o.cost_usd and k >= pos.unproven_cap_frac:
            cycles = 1          # the posture accepts one full stake when Kelly is at least as bold as its own cap
        if cycles == 0:
            short = o.cost_usd - left
            skipped.append(f"{o.title}: one cycle costs ${o.cost_usd:,.0f}; " + (
                f"${short:,.0f} short of it" if short > 0 else f"Kelly allows only {k:.0%} of ${total:,.0f}"))
            continue
        spend = cycles * o.cost_usd
        left -= spend
        note = "skip the probe and fly a full load: the probe costs nearly as much and returns a third" if o.skip_probe else ""
        out.append(Allocation(o.key, o.title, cycles, spend, cycles * o.expected_profit_usd,
                              cycles * o.expected_profit_usd / max(1, o.cycle_ticks), k, note))
    return {"bankroll_usd": bankroll, "credit_used_usd": max(0.0, sum(a.spend_usd for a in out) - max(0.0, cash_usd - pos.reserve_usd)),
            "unspent_usd": left, "allocations": out, "skipped": skipped,
            "expected_usd_per_tick": sum(a.expected_usd_per_tick for a in out)}


def supervisor_settings(pos: Posture) -> Dict[str, str]:
    """The environment settings that put this posture into the live treasury guard."""
    return {"FORTRESS_RESERVE_USD": f"{pos.reserve_usd:.0f}", "KELLY_CAP_FRAC": f"{pos.unproven_cap_frac:.2f}"}
