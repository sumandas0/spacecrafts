"""Portfolio agent: turn candidate bets into a ranked, sized queue of proposals.

Advisory only. A bet is anything that costs cash now for income later. The agent answers four
questions for each one: what is it worth, how likely must it be to break even, how much may we
stake under the treasury rules, and what would make us stop.

Treasury rules are the repo's (CLAUDE.md section 2): keep the fortress `max($1M, 20% of cash)`, and
never stake more than 15% of cash on something unproven. A bet that has worked once is "proven"
and may use everything above the fortress, plus credit when it pays back quickly.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

FORTRESS_FLOOR_USD = 1_000_000.0
FORTRESS_CASH_FRACTION = 0.20
UNPROVEN_STAKE_FRACTION = 0.15
CREDIT_LIMIT_USD = 2_500_000.0
# Borrow only for bets that return the loan well inside the time left.
MAX_PAYBACK_SHARE_FOR_CREDIT = 1.0 / 3.0


@dataclass(frozen=True)
class Treasury:
    cash_usd: float
    debt_usd: float = 0.0
    credit_limit_usd: float = CREDIT_LIMIT_USD

    @property
    def fortress_usd(self) -> float:
        return max(FORTRESS_FLOOR_USD, FORTRESS_CASH_FRACTION * self.cash_usd)

    @property
    def spendable_usd(self) -> float:
        return max(0.0, self.cash_usd - self.fortress_usd)

    @property
    def credit_available_usd(self) -> float:
        return max(0.0, self.credit_limit_usd - self.debt_usd)

    @property
    def unproven_cap_usd(self) -> float:
        return UNPROVEN_STAKE_FRACTION * self.cash_usd


@dataclass(frozen=True)
class Bet:
    key: str                          # stable id, so a re-run updates the same proposal
    title: str
    source: str                       # which agent proposed it
    cost_usd: Optional[float]         # None = nobody has costed it yet
    gain_usd_per_tick: Optional[float]
    p_success: float                  # an assumption until the calibrator has outcomes to fit
    ticks_to_revenue: int = 0
    proven: bool = False
    first_test: str = ""              # cheapest action that would tell us if the bet is real
    kill_condition: str = ""          # what we would see that means stop
    notes: str = ""


@dataclass(frozen=True)
class SizedBet:
    bet: Bet
    earning_ticks: int
    ev_usd: Optional[float]
    win_usd: Optional[float]          # profit if it works
    breakeven_p: Optional[float]      # success chance at which EV is zero
    payback_ticks: Optional[float]
    stake_cap_usd: float
    funding: str                      # "cash" | "credit" | "too big" | "not costed" | "none"
    verdict: str


def size_bet(bet: Bet, treasury: Treasury, ticks_remaining: int) -> SizedBet:
    earning = max(0, int(ticks_remaining) - int(bet.ticks_to_revenue))
    cap = (treasury.spendable_usd + treasury.credit_available_usd) if bet.proven else treasury.unproven_cap_usd
    if bet.cost_usd is None or bet.gain_usd_per_tick is None:
        return SizedBet(bet, earning, None, None, None, None, cap, "not costed",
                        "PROBE: run the first test to get a cost and a yield")
    gross = bet.gain_usd_per_tick * earning
    win = gross - bet.cost_usd
    ev = bet.p_success * gross - bet.cost_usd
    breakeven = (bet.cost_usd / gross) if gross > 0 else None
    payback = (bet.cost_usd / bet.gain_usd_per_tick) if bet.gain_usd_per_tick > 0 else None
    if ev <= 0:
        return SizedBet(bet, earning, ev, win, breakeven, payback, cap, "none", "SKIP: expected value is negative")
    if bet.cost_usd > cap:
        why = "over the 15% cap for unproven bets; prove it at smaller scale first" if not bet.proven \
            else "more than cash above the fortress plus credit"
        return SizedBet(bet, earning, ev, win, breakeven, payback, cap, "too big", f"SHRINK: {why}")
    if bet.cost_usd <= treasury.spendable_usd:
        return SizedBet(bet, earning, ev, win, breakeven, payback, cap, "cash", "GO: fund from cash above the fortress")
    quick = payback is not None and earning > 0 and payback <= MAX_PAYBACK_SHARE_FOR_CREDIT * earning
    if quick and bet.cost_usd <= treasury.spendable_usd + treasury.credit_available_usd:
        return SizedBet(bet, earning, ev, win, breakeven, payback, cap, "credit",
                        "GO ON CREDIT: cash is at the fortress, payback is inside a third of the time left")
    return SizedBet(bet, earning, ev, win, breakeven, payback, cap, "none",
                    "WAIT: cash is at the fortress and payback is too slow to borrow for")


def rank(bets: List[Bet], treasury: Treasury, ticks_remaining: int) -> List[SizedBet]:
    """Costed bets by expected value, then uncosted probes (each needs its first test before it can be ranked)."""
    sized = [size_bet(b, treasury, ticks_remaining) for b in bets]
    return sorted(sized, key=lambda s: (s.ev_usd is None, -(s.ev_usd or 0.0), s.bet.key))


def growth_needed_usd_per_tick(our_nev: float, our_rate: float, leader_nev: float, leader_rate: float,
                               ticks_remaining: int) -> float:
    """Extra NEV per tick, starting now, to draw level with the leader by the last tick (0 if already ahead)."""
    if ticks_remaining <= 0:
        return 0.0
    return max(0.0, (leader_nev - our_nev) / ticks_remaining + leader_rate - our_rate)
