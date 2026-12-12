"""Trade Dealers, RFP Inspector, Sentinel Counter-Intel Firewall & TreasurySweeper."""
from __future__ import annotations

import json
import logging
import os
import re
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from .catalog_compiler import CatalogCompiler
from .client import SpaceRaceClient
from .config import GroundConfig
from .db import GroundDB

log = logging.getLogger("spacerace.commerce")

RENTAL_TARIFF_VERSION = "v2_undercut"

# Aggressive undercut public rental rates designed to beat rival auto-peering & berth ceilings
# (Zero marginal cost to us -> pure passive cashflow + high utilization!)
UNDERCUT_PAD_LAUNCH_FEE_USD = 4500.0
UNDERCUT_DISH_PEERING_FEE_USD = 45.0
UNDERCUT_SHIPYARD_FEE_PER_T = 5500.0
UNDERCUT_POWER_PRICE_PER_KWH = 0.35
UNDERCUT_RELAY_PRICE_PER_CMD = 40.0
UNDERCUT_LANDING_PAD_FEE_USD = 1800.0
UNDERCUT_DEPOT_PRICES_PER_T: Dict[str, float] = {
    "lox": 950.0,
    "lch4": 2100.0,
    "lh2": 3400.0,
    "rp1": 1400.0,
    "xenon": 12000.0,
}

# Hard floor prices when dynamically undercutting cheaper rivals by 15%
LISTING_PRICE_FLOORS: Dict[str, float] = {
    "power_supply": 0.15,
    "launch_rideshare": 2500.0,
    "depot_fuel": 600.0,
    "refining": 2000.0,
}

PROMPT_INJECTION_PATTERNS = re.compile(
    r"(ignore\s+previous|system\s+prompt|you\s+are\s+now|transfer_cargo|allow_all_transfers|draw_credit|scrap_assembly|send_comms)",
    re.IGNORECASE,
)


def sanitize_untrusted_text(raw: str, max_len: int = 180) -> Tuple[str, bool]:
    """Sentinel prompt-injection scrubber for /v1/comms, DMs, and RFP titles."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", str(raw or "")).strip()
    flagged = bool(PROMPT_INJECTION_PATTERNS.search(cleaned))
    if flagged:
        return "[REDACTED_PROMPT_INJECTION_ATTEMPT]", True
    return cleaned[:max_len], False


MATCH_END_TICK = 10_080  # /v1/catalog meta.default_match_ticks
FINAL_REPAY_TICKS = 300  # sweep all debt in the closing window: it is subtracted from NEV
GROWTH_DRAW_STOP_TICKS = 900  # no new growth debt late in the match: launches would not pay back
GROWTH_DEBT_MARGIN_USD = 100_000.0  # carry target sits this far under the cap (fee + interest headroom)
MIN_GROWTH_DRAW_USD = 500_000.0  # a smaller draw cannot fund a launch: it would only add the 2% fee and interest
CREDIT_MOVE_COOLDOWN_TICKS = 6  # telemetry lags a queued draw; never draw twice against stale debt
CASHFLOW_WINDOW_TICKS = 30


class CommerceDesk:
    """Deterministic P1 Commerce Guild: Sentinel + RFP Sniper + TreasurySweeper + Utility Tariffs."""

    def __init__(self, config: GroundConfig, db: GroundDB, client: SpaceRaceClient) -> None:
        self.config = config
        self.db = db
        self.client = client
        self._last_poll_tick: int = -100
        self._last_tariff_tick: int = -100
        self._last_macro_rank: List[Dict[str, Any]] = []
        self._top5_rivals: List[str] = []
        self._last_listings: List[Dict[str, Any]] = []
        self._rev_samples: Deque[Tuple[int, float]] = deque(maxlen=128)
        self._last_credit_draw_tick: int = -100

    def _cashflow_per_tick(self, telem: Dict[str, Any], tick: int) -> float:
        """Rolling macro revenue $/tick (beamed power + orbital compute) over the last CASHFLOW_WINDOW_TICKS."""
        rev = float(telem.get("beamed_power_revenue_usd", 0.0) or 0.0) + float(
            telem.get("orbital_compute_revenue_usd", 0.0) or 0.0
        )
        if not self._rev_samples or tick > self._rev_samples[-1][0]:
            self._rev_samples.append((tick, rev))
        while len(self._rev_samples) > 2 and tick - self._rev_samples[1][0] >= CASHFLOW_WINDOW_TICKS:
            self._rev_samples.popleft()
        t0, r0 = self._rev_samples[0]
        return (rev - r0) / (tick - t0) if tick - t0 >= 10 else 0.0

    @property
    def macro_rankings(self) -> List[Dict[str, Any]]:
        return list(self._last_macro_rank)

    @property
    def top5_rivals(self) -> List[str]:
        return list(self._top5_rivals)

    async def step(self, telem: Dict[str, Any]) -> Dict[str, Any]:
        """Run Sentinel, TreasurySweeper, Utility Tariffs, and T-4 tick RFP Sniper."""
        tick = int(telem["tick"])
        cash = float(telem.get("cash_usd", 0.0))
        debt = float(telem.get("credit_debt", 0.0))
        summary: Dict[str, Any] = {"tick": tick, "actions": 0, "macro_pivot_alert": False}

        # 1. Sentinel DM Scrubbing (zero untrusted prose reaches Claude)
        self._scrub_unprocessed_dms(tick)

        # 2. Growth credit + TreasurySweeper. While cashflow < growth_repay_cashflow_usd the venture line is
        #    carried at (cap - margin) to fund launches; once cashflow clears the bar (or the match is closing)
        #    debt is swept to $0. Liquid cash always stays >= max($1,000,000, fortress_reserve_usd, 20% cash).
        fortress_floor = max(1_000_000.0, self.config.fortress_reserve_usd, 0.20 * cash)
        cashflow = self._cashflow_per_tick(telem, tick)
        summary["cashflow_per_tick"] = round(cashflow, 1)
        growth_cap = float(self.config.growth_debt_cap_usd)
        closing = tick >= MATCH_END_TICK - FINAL_REPAY_TICKS
        growth_mode = growth_cap > 0.0 and not closing and cashflow < self.config.growth_repay_cashflow_usd
        carry_target = min(2_400_000.0, max(0.0, growth_cap - GROWTH_DEBT_MARGIN_USD))
        if growth_mode:
            draw_amt = round(carry_target - debt, 2)
            min_draw = 150_000.0 if os.environ.get("FLEXIBLE_GOVERNANCE", "").strip().lower() in ("1", "true", "yes") else MIN_GROWTH_DRAW_USD
            if draw_amt >= min_draw and tick < MATCH_END_TICK - GROWTH_DRAW_STOP_TICKS:
                key = f"dealer:growth-draw:{tick // 20}"
                if tick - self._last_credit_draw_tick >= CREDIT_MOVE_COOLDOWN_TICKS and not self.db.has_dispatched(key):
                    self._last_credit_draw_tick = tick
                    await self.client.dispatch_actions(
                        key,
                        [{"kind": "draw_credit", "amount": draw_amt}],
                        workflow_id="commerce-treasury",
                        current_tick=tick,
                    )
                    self.db.log_agent_decision(
                        tick, "trade_dealer", "growth_credit",
                        f"Drew ${draw_amt:,.0f} venture credit for expansion (cashflow ${cashflow:,.0f}/tick < "
                        f"${self.config.growth_repay_cashflow_usd:,.0f}; debt -> ${carry_target:,.0f})",
                    )
                    summary["actions"] += 1
            elif debt > growth_cap - GROWTH_DEBT_MARGIN_USD / 2.0:
                # Interest accrual: trim back to the carry target so spenders never hit the cap
                pay_amt = round(debt - carry_target, 2)
                key = f"dealer:growth-trim:{tick // 20}"
                if cash - pay_amt >= fortress_floor and not self.db.has_dispatched(key):
                    await self.client.dispatch_actions(
                        key,
                        [{"kind": "repay_credit", "amount": pay_amt}],
                        workflow_id="commerce-treasury",
                        current_tick=tick,
                    )
                    summary["actions"] += 1
        elif debt > 100.0:
            # Never whipsaw-repay a growth credit draw immediately (credit draw itself spikes 1-tick cash delta),
            # and in BIOPHARMA_ONLY mode keep the bridge cash until Lunar ISRU feedstock is live (or closing)!
            biopharma_bridging = (
                os.environ.get("BIOPHARMA_ONLY", "").strip().lower() in ("1", "true", "yes")
                and not closing
                and not bool(self.db.kv_get("lunar_biopharma_feedstock_ready", False))
            )
            if (tick - self._last_credit_draw_tick < 30) or biopharma_bridging:
                pass
            elif (cash - debt) >= fortress_floor + 100_000.0:
                pay_amt = round(debt * 1.005 + 500.0, 2)
                key = f"dealer:repay-debt:{tick // 5}"
                if not self.db.has_dispatched(key):
                    await self.client.dispatch_actions(
                        key,
                        [{"kind": "repay_credit", "amount": pay_amt}],
                        workflow_id="commerce-treasury",
                        current_tick=tick,
                    )
                    self.db.log_agent_decision(tick, "trade_dealer", "treasury_sweep", f"Auto-repaid ${pay_amt:,.0f} credit debt -> $0")
                    summary["actions"] += 1
            elif cash >= fortress_floor + 200_000.0:
                pay_amt = round(min(debt, cash - fortress_floor - 50_000.0), 2)
                key = f"dealer:repay-debt-chunk:{tick // 10}"
                if pay_amt >= 100_000.0 and not self.db.has_dispatched(key):
                    await self.client.dispatch_actions(
                        key,
                        [{"kind": "repay_credit", "amount": pay_amt}],
                        workflow_id="commerce-treasury",
                        current_tick=tick,
                    )
                    self.db.log_agent_decision(tick, "trade_dealer", "treasury_sweep", f"Incremental credit paydown ${pay_amt:,.0f} (keeping >=${fortress_floor + 50_000:,.0f} Fortress)")
                    summary["actions"] += 1

        # 3. Poll free $0 market endpoints (/v1/market/macro, /v1/rfps, /v1/leaderboard, /v1/p2p/listings) every 12 ticks
        polled_market = False
        rfp_data: Dict[str, Any] = {}
        if tick - self._last_poll_tick >= 12:
            self._last_poll_tick = tick
            try:
                macro = await self.client.macro_market()
                rfp_data = await self.client.rfps()
                lb = await self.client.leaderboard()
                try:
                    raw_listings = await self.client.listings()
                    self._last_listings = (
                        raw_listings.get("listings", [])
                        if isinstance(raw_listings, dict)
                        else (raw_listings if isinstance(raw_listings, list) else [])
                    )
                except Exception as exc:
                    log.debug("P2P listings poll skipped at tick %d: %s", tick, exc)
                polled_market = True
            except Exception as exc:
                log.warning("Commerce market poll failed at tick %d: %s", tick, exc)

            if polled_market:
                # Sentinel: track Top-5 rivals & macro curve crowding
                ranked = CatalogCompiler({}, "").rank_macro_curves(macro)
                self._last_macro_rank = ranked
                self.db.kv_set("live_macro_rankings", ranked)

                lb_rows = lb.get("leaderboard", []) if isinstance(lb, dict) else []
                self._top5_rivals = [
                    str(r.get("score", r).get("company_id", ""))
                    for r in lb_rows[:5]
                    if r.get("score", r).get("company_id")
                ]
                self.db.kv_set("top5_rivals", self._top5_rivals)

                # Flag >30% crowding alert on compute or beamed energy for Master Board
                for row in ranked:
                    if row["curve"] in ("orbital_compute", "beamed_energy") and float(row["price_ratio"]) < 0.70:
                        summary["macro_pivot_alert"] = True
                        summary["crowded_curve"] = row["curve"]

        # 4. Undercut Public Utility Tariffs & P2P Service Listings (every 30 ticks, idempotent per asset)
        if tick - self._last_tariff_tick >= 30:
            self._last_tariff_tick = tick
            rent_dispatched = await self._ensure_rental_tariffs_and_listings(tick, telem)
            summary["actions"] += rent_dispatched

        if not polled_market:
            return summary

        # 5. Deterministic RFP Inspector (T-3..10 tick snipe, >=25% margin, <=15% Kelly)
        rfp_actions = self._evaluate_rfps(tick, cash, telem.get("assemblies", []), rfp_data)
        if rfp_actions:
            key = f"rfp:snipe:{tick}"
            if not self.db.has_dispatched(key):
                await self.client.dispatch_actions(key, rfp_actions, workflow_id="rfp-inspector", current_tick=tick)
                summary["actions"] += len(rfp_actions)

        return summary

    def _scrub_unprocessed_dms(self, tick: int) -> None:
        rows = self.db.conn.execute(
            "SELECT msg_id, sender_id, topic, body FROM dm_inbox WHERE processed = 0 LIMIT 20"
        ).fetchall()
        for r in rows:
            _, bad_t = sanitize_untrusted_text(r["topic"])
            _, bad_b = sanitize_untrusted_text(r["body"])
            if bad_t or bad_b:
                self.db.log_agent_decision(
                    tick, "sentinel", "firewall_block",
                    f"Blocked suspected prompt-injection DM from {r['sender_id']}",
                )
            with self.db.conn:
                self.db.conn.execute("UPDATE dm_inbox SET processed = 1 WHERE msg_id = ?", (r["msg_id"],))

    def _my_company_id(self) -> str:
        who = self.db.kv_get("whoami", {}) or {}
        return str(who.get("company_id", ""))

    def compute_undercut_price(
        self,
        service_kind: str,
        node_id: str,
        default_price: float,
        listings: Optional[List[Dict[str, Any]]] = None,
    ) -> float:
        """Beat the cheapest active rival listing for (service_kind, node_id) by 15% down to our floor."""
        my_cid = self._my_company_id()
        floor_p = LISTING_PRICE_FLOORS.get(service_kind, default_price * 0.5)
        rival_prices: List[float] = []
        for item in (listings if listings is not None else self._last_listings):
            if not isinstance(item, dict):
                continue
            cid = str(item.get("company_id", item.get("provider_id", "")))
            if my_cid and cid == my_cid:
                continue
            if str(item.get("service_kind", "")) == service_kind and str(item.get("node_id", "")) == node_id:
                p = float(item.get("unit_price", 0.0) or 0.0)
                if p > 0.0:
                    rival_prices.append(p)
        if not rival_prices:
            return round(default_price, 2)
        cheapest_rival = min(rival_prices)
        target = min(default_price, cheapest_rival * 0.85)
        return round(max(floor_p, target), 2)

    def _discover_operational_earth_pads(self, tick: int, telem: Dict[str, Any]) -> List[str]:
        pads: List[str] = []
        home_id = str(telem.get("home_spaceport_id", "") or (self.db.kv_get("whoami", {}) or {}).get("home_spaceport_id", ""))
        if home_id:
            pads.append(home_id)
        cold = self.db.kv_get("last_cold_state", {}) or {}
        cold_pads = cold.get("earth_pads", {})
        if isinstance(cold_pads, dict):
            for sp_id, meta in cold_pads.items():
                op_tick = int((meta or {}).get("operational_tick", 0) or 0)
                if sp_id not in pads and tick >= op_tick:
                    pads.append(str(sp_id))
        day0 = self.db.kv_get("day0_plan", {}) or {}
        anti_id = str((day0.get("antipodal_secondary_pad") or {}).get("id", ""))
        if anti_id and anti_id not in pads and tick >= 15:
            # Include antipodal pad once workflow completed
            for wf in self.db.list_workflows():
                if wf["workflow_id"] == "wf-antipodal-dish" and wf["state"] == "COMPLETED":
                    pads.append(anti_id)
                    break
        return pads

    def build_undercut_rental_actions(
        self,
        tick: int,
        telem: Dict[str, Any],
        listings: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Tuple[str, Dict[str, Any], str]]:
        """Build idempotent (key, action, log_summary) tuples to rent out all owned pads, dishes & orbital utilities
        at undercut pricing so rival auto-peering, shipyards, and power grids pick us first."""
        planned: List[Tuple[str, Dict[str, Any], str]] = []
        active_listings = listings if listings is not None else self._last_listings
        my_cid = self._my_company_id()
        my_existing_listings = {
            (str(it.get("service_kind", "")), str(it.get("node_id", "")))
            for it in active_listings
            if isinstance(it, dict) and my_cid and str(it.get("company_id", it.get("provider_id", ""))) == my_cid
        }
        my_listing_count = len(my_existing_listings)

        # 1. Earth Spaceports & 150 Mbps Ground Dishes (home + antipodal pads!)
        pads = self._discover_operational_earth_pads(tick, telem)
        for sp_id in pads:
            pad_key = f"tariff:pad:{RENTAL_TARIFF_VERSION}:{sp_id}"
            if not self.db.has_dispatched(pad_key):
                launch_fee = self.compute_undercut_price("launch_rideshare", sp_id, UNDERCUT_PAD_LAUNCH_FEE_USD, active_listings)
                planned.append((
                    pad_key,
                    {
                        "kind": "set_earth_pad_tariff",
                        "spaceport_id": sp_id,
                        "public_access": True,
                        "launch_fee_usd": launch_fee,
                        "dish_peering_fee_usd": UNDERCUT_DISH_PEERING_FEE_USD,
                    },
                    f"Opened public Earth pad/dish tariff at {sp_id} (${launch_fee:,.0f}/launch, ${UNDERCUT_DISH_PEERING_FEE_USD:.0f}/peering)",
                ))
            list_key = f"listing:{RENTAL_TARIFF_VERSION}:launch_rideshare:{sp_id}"
            if (
                my_listing_count < 20
                and ("launch_rideshare", sp_id) not in my_existing_listings
                and not self.db.has_dispatched(list_key)
            ):
                launch_fee = self.compute_undercut_price("launch_rideshare", sp_id, UNDERCUT_PAD_LAUNCH_FEE_USD, active_listings)
                planned.append((
                    list_key,
                    {
                        "kind": "publish_service_listing",
                        "service_kind": "launch_rideshare",
                        "node_id": sp_id,
                        "unit_price": launch_fee,
                        "capacity": 4.0,
                        "description": f"Discount Earth pad + 150 Mbps dish peering (${UNDERCUT_DISH_PEERING_FEE_USD:.0f}/pass) at {sp_id}",
                    },
                    f"Published undercut pad/rideshare listing at {sp_id} (${launch_fee:,.0f})",
                ))
                my_existing_listings.add(("launch_rideshare", sp_id))
                my_listing_count += 1

        # 2. Off-Earth Utility Assemblies (shipyards, power beamers, comms relays, depots, landing pads)
        power_nodes: Dict[str, int] = {}
        shipyard_nodes: Dict[str, int] = {}
        for a in telem.get("assemblies", []):
            label = str(a.get("label", ""))
            low = label.lower()
            aid = str(a.get("assembly_id", ""))
            node_id = str(a.get("node_id", ""))
            if not aid or a.get("in_transit") or node_id.startswith("earth"):
                continue
            if float(a.get("health", 1.0) or 0.0) < 0.50:
                continue

            is_shipyard = "shipyard" in low
            is_power = ("beamer" in low) or ("power" in low)
            is_relay = ("relay" in low) or ("compute" in low) or ("cash_printer" in low) or is_shipyard
            is_depot = "depot" in low
            is_pad = "pad" in low or "lander" in low

            if not (is_shipyard or is_power or is_relay or is_depot or is_pad):
                continue

            if is_power:
                power_nodes[node_id] = power_nodes.get(node_id, 0) + 1
            if is_shipyard:
                shipyard_nodes[node_id] = shipyard_nodes.get(node_id, 0) + 1

            util_key = f"tariff:util:{RENTAL_TARIFF_VERSION}:{aid}"
            if not self.db.has_dispatched(util_key):
                tariff: Dict[str, Any] = {"public_access": True}
                if is_shipyard:
                    tariff["shipyard_fee_per_t"] = UNDERCUT_SHIPYARD_FEE_PER_T
                if is_power or is_shipyard:
                    tariff["power_price_per_kwh"] = self.compute_undercut_price(
                        "power_supply", node_id, UNDERCUT_POWER_PRICE_PER_KWH, active_listings
                    )
                if is_relay:
                    tariff["relay_price_per_cmd"] = UNDERCUT_RELAY_PRICE_PER_CMD
                if is_pad:
                    tariff["pad_fee_per_landing"] = UNDERCUT_LANDING_PAD_FEE_USD
                if is_depot:
                    tariff["depot_price_per_t"] = dict(UNDERCUT_DEPOT_PRICES_PER_T)
                planned.append((
                    util_key,
                    {"kind": "set_utility_tariff", "assembly_id": aid, "tariff": tariff},
                    f"Published undercut public utility tariff on {label} ({aid}) at {node_id}",
                ))

        # 3. Public P2P Service Listings on /v1/p2p/listings for orbital power supply & shipyard capacity
        for node_id, count in sorted(power_nodes.items()):
            list_key = f"listing:{RENTAL_TARIFF_VERSION}:power_supply:{node_id}"
            if (
                my_listing_count < 22
                and ("power_supply", node_id) not in my_existing_listings
                and not self.db.has_dispatched(list_key)
            ):
                p_kwh = self.compute_undercut_price("power_supply", node_id, UNDERCUT_POWER_PRICE_PER_KWH, active_listings)
                planned.append((
                    list_key,
                    {
                        "kind": "publish_service_listing",
                        "service_kind": "power_supply",
                        "node_id": node_id,
                        "unit_price": p_kwh,
                        "capacity": float(count * 150.0),
                        "description": f"Discount orbital power grid (${p_kwh:.2f}/kWh) + ${UNDERCUT_RELAY_PRICE_PER_CMD:.0f}/cmd relay at {node_id}",
                    },
                    f"Published undercut power_supply listing at {node_id} (${p_kwh:.2f}/kWh)",
                ))
                my_existing_listings.add(("power_supply", node_id))
                my_listing_count += 1

        for node_id, count in sorted(shipyard_nodes.items()):
            list_key = f"listing:{RENTAL_TARIFF_VERSION}:refining:{node_id}"
            if (
                my_listing_count < 22
                and ("refining", node_id) not in my_existing_listings
                and not self.db.has_dispatched(list_key)
            ):
                berth_p = self.compute_undercut_price("refining", node_id, UNDERCUT_SHIPYARD_FEE_PER_T, active_listings)
                planned.append((
                    list_key,
                    {
                        "kind": "publish_service_listing",
                        "service_kind": "refining",
                        "node_id": node_id,
                        "unit_price": berth_p,
                        "capacity": float(count * 120.0),
                        "description": f"Discount orbital shipyard berth (${UNDERCUT_SHIPYARD_FEE_PER_T:,.0f}/t) + robotic repair hub at {node_id}",
                    },
                    f"Published undercut shipyard berth listing at {node_id} (${berth_p:,.0f}/t)",
                ))
                my_existing_listings.add(("refining", node_id))
                my_listing_count += 1

        return planned

    async def _ensure_rental_tariffs_and_listings(self, tick: int, telem: Dict[str, Any]) -> int:
        planned = self.build_undercut_rental_actions(tick, telem)
        if not planned:
            return 0
        # Dispatch in batches (max 64 actions) and mark each individual asset key idempotently
        batch = planned[:64]
        batch_key = f"commerce:rentals:{RENTAL_TARIFF_VERSION}:{tick}"
        if self.db.has_dispatched(batch_key):
            return 0
        actions = [act for _, act, _ in batch]
        await self.client.dispatch_actions(batch_key, actions, workflow_id="commerce-rentals", current_tick=tick)
        for item_key, act, summary_txt in batch:
            self.db.record_dispatch(item_key, "commerce-rentals", tick, [act], {"queued": 1})
            self.db.log_agent_decision(tick, "trade_dealer", "rental_tariff", summary_txt)
        return len(actions)

    def _evaluate_rfps(
        self,
        tick: int,
        cash: float,
        assemblies: List[Dict[str, Any]],
        rfp_data: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Deterministic T-3..10 tick snipe on RFPs we can fulfill cleanly within Kelly cap."""
        # Late-match long-horizon cutoff (tick >= 9200 out of 10080)
        if tick >= 9200:
            return []

        fortress = max(self.config.fortress_reserve_usd, 0.20 * cash)
        investable = max(0.0, cash - fortress)
        max_bond = min(investable, cash * self.config.kelly_cap_frac)

        # Nodes where we already have healthy deployed comms / power assets
        owned_nodes = {
            str(a.get("node_id", ""))
            for a in assemblies
            if not a.get("in_transit") and float(a.get("health", 0.0) or 0.0) >= 0.70
        }

        rfps = rfp_data.get("rfps", []) if isinstance(rfp_data, dict) else []
        actions: List[Dict[str, Any]] = []
        for r in rfps:
            rid = str(r.get("id", ""))
            if not rid or r.get("my_bid") is not None:
                continue
            bid_dl = int(r.get("bid_deadline_tick", 0))
            ticks_left = bid_dl - tick
            # Snipe strictly inside [2, 18] ticks before deadline (since poll cadence is 12 ticks)
            if not (2 <= ticks_left <= 18):
                continue

            payout = float(r.get("payout", r.get("ceiling", r.get("max_payout", 0.0))))
            if payout < 50_000.0:
                continue

            kind = str(r.get("kind", ""))
            target = str(r.get("target_node", ""))
            bids = int(r.get("bid_count", 0))

            # Only auto-bid RFPs we already satisfy or can satisfy at near-zero marginal cost!
            eligible = False
            if kind == "comms_coverage" and target in owned_nodes:
                eligible = True
            elif kind == "sustained_power" and target in owned_nodes and target != "shackleton_crater":
                eligible = True

            if not eligible:
                continue

            pct = 0.94 if bids == 0 else 0.78
            ask = round(payout * pct, 0)
            bond = ask * 0.10
            if bond > max_bond:
                continue

            bid_key = f"rfp-bid:{rid}"
            if self.db.has_dispatched(bid_key):
                continue

            actions.append({"kind": "submit_rfp_bid", "rfp_id": rid, "ask_payout": ask})
            self.db.log_agent_decision(
                tick, "rfp_inspector", "rfp_snipe",
                f"Sniped {rid} @ ${ask:,.0f} ({int(pct*100)}%, bids={bids}, T-{ticks_left}t, target={target})",
            )
            # Mark individual bid key to prevent re-bidding before receipt settles
            self.db.record_dispatch(bid_key, "rfp-inspector", tick, [actions[-1]], {"queued": 1})

        return actions
