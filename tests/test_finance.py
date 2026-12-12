"""Finance agent: posture follows the race, stakes follow Kelly, and a costly probe is skipped."""
from __future__ import annotations

import pytest

from ground_segment.advisors import finance as fin


def test_posture_gets_bolder_the_further_behind_we_are() -> None:
    assert fin.posture(50e6, 56e6, 2, 100, 4000).name == "DEFEND"
    assert fin.posture(20e6, 56e6, 30, 100, 4000).name == "BALANCED"
    far = fin.posture(1.5e6, 56e6, 75, 128, 4000)
    assert (far.name, far.reserve_usd, far.unproven_cap_frac, far.use_credit) == ("AGGRESSIVE", 350_000.0, 0.40, True)
    assert fin.posture(-0.9e6, 56e6, 90, 100, 4000).name == "AGGRESSIVE"       # negative value: no ratio, still aggressive
    assert fin.posture(1.5e6, 56e6, 75, 128, 400).use_credit is False            # too late to borrow for a slow bet
    assert fin.supervisor_settings(far) == {"FORTRESS_RESERVE_USD": "350000", "KELLY_CAP_FRAC": "0.40"}


def test_kelly_fraction() -> None:
    assert fin.kelly_fraction(0.6, 1_000_000, 1_000_000) == pytest.approx(0.2)   # even money at 60%
    assert fin.kelly_fraction(0.5, 1_000_000, 1_000_000) == 0.0                  # a coin flip at even money is not a bet
    assert fin.kelly_fraction(0.9, 2_000_000, 1_000_000) == pytest.approx(0.85)
    assert fin.kelly_fraction(0.9, -1.0, 1_000_000) == 0.0


def _bio(p: float = 0.6) -> fin.Opportunity:
    return fin.Opportunity("export:bio", "export biopharma", 900_000.0, 1_970_000.0, p, 40, 880_000.0, 668_000.0)


def test_funding_plan_is_greedy_within_kelly_and_skips_a_costly_probe() -> None:
    pos = fin.posture(1.5e6, 56e6, 75, 128, 4000)
    weak = fin.Opportunity("export:semi", "export semiconductors", 1_000_000.0, 1_100_000.0, 0.6, 40)
    plan = fin.funding_plan([weak, _bio()], cash_usd=1_480_000.0, debt_usd=0.0, credit_limit_usd=2_500_000.0, pos=pos, ticks_left=4000)
    assert plan["bankroll_usd"] == pytest.approx(1_480_000 - 350_000 + 2_500_000)
    [a] = plan["allocations"]
    assert a.key == "export:bio" and a.cycles == 1 and "skip the probe" in a.note
    assert a.expected_usd_per_tick == pytest.approx((0.6 * 1_970_000 - 900_000) / 40)
    assert "negative" in plan["skipped"][0]

    # More certainty buys more cycles; a defensive posture with little cash buys none.
    sure = fin.funding_plan([_bio(0.9)], 1_480_000.0, 0.0, 2_500_000.0, pos, 4000)
    assert sure["allocations"][0].cycles >= 3
    defend = fin.posture(50e6, 56e6, 2, 100, 4000)
    none = fin.funding_plan([_bio()], 1_480_000.0, 0.0, 2_500_000.0, defend, 4000)
    assert none["allocations"] == [] and "short" in none["skipped"][0]
    late = fin.funding_plan([_bio(0.9)], 5e6, 0.0, 2.5e6, pos, ticks_left=30)
    assert late["allocations"] == [] and "30 are left" in late["skipped"][0]
