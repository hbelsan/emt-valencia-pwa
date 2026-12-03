"""Time-Dependent & Hyperroute (Common Lines) Routing Engine for EMT València.

Implements:
- Spatial pruning of the 1,149-stop network to walkable origin/destination stops
  and key transfer hubs, capping live SAE queries to <= 12 stops per search.
- Traffic-adjusted segment travel times (with official bus-lane attenuation).
- Common Lines (Hyperroute) bundling on both first legs and transfer legs.
- Real-time SAE wait integration with automatic GTFS schedule fallback and
  frequency-based expected wait E[W] = 1 / (2 * sum(lambda_i)) for transfers
  beyond the SAE horizon.
- Comparative result selection: Fastest (Hyperroute/Combined), Direct, and Alternative.
"""

import bisect
from collections import defaultdict
from datetime import datetime, timedelta
import math
import time
from typing import Dict, List, Optional, Tuple
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None

from backend.config import (
    DEFAULT_TRANSFER_PENALTY_MIN,
    MAX_DEST_WALK_FALLBACK_M,
    MAX_DEST_WALK_M,
    MAX_ORIGIN_WALK_FALLBACK_M,
    MAX_ORIGIN_WALK_M,
    MAX_SAE_STOPS_PER_QUERY,
    MIN_TRANSFER_BUFFER_MIN,
    SAE_HORIZON_MIN,
    WALK_SPEED_MPS,
)
from backend.preprocess import haversine_m
from backend.providers.realtime import BusArrival, RealtimeTransitProvider, StopRealtimeResult
from backend.providers.traffic import TrafficManager


def now_valencia() -> datetime:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo("Europe/Madrid")).replace(tzinfo=None)
        except Exception:
            pass
    return datetime.now()


def _day_type_for_dt(dt: datetime) -> str:
    wd = dt.weekday()
    if wd == 5:
        return "saturday"
    if wd == 6:
        return "sunday"
    return "weekday"


def _walk_time_min(dist_m: float) -> float:
    # 1.25x street detour factor over straight-line haversine distance
    return (dist_m * 1.25) / (WALK_SPEED_MPS * 60.0)


def _gtfs_next_wait_and_freq(
    pattern: dict,
    stop_pos: int,
    day_type: str,
    now_sec: int,
) -> Tuple[Optional[float], float]:
    """Return (next_wait_min, freq_buses_per_min) at `stop_pos` for a pattern."""
    deps = pattern["departures"].get(day_type)
    if not deps:
        # Fallback to weekday if weekend list is empty
        deps = pattern["departures"].get("weekday", [])
    if not deps:
        return None, 0.0

    offset_s = pattern["cum_times_s"][stop_pos]
    target_start_s = now_sec - offset_s

    idx = bisect.bisect_left(deps, target_start_s)
    next_wait_min = None
    if idx < len(deps):
        wait_s = (deps[idx] + offset_s) - now_sec
        if 0 <= wait_s <= 5400:  # up to 90 min
            next_wait_min = round(wait_s / 60.0, 1)

    # Frequency lambda (buses/min) in window [target - 30m, target + 60m]
    lo = bisect.bisect_left(deps, target_start_s - 1800)
    hi = bisect.bisect_right(deps, target_start_s + 3600)
    count = max(0, hi - lo)
    freq_per_min = count / 90.0
    return next_wait_min, freq_per_min


def _match_sae_wait(
    sae_res: Optional[StopRealtimeResult],
    line_short_name: str,
    min_arrival_min: float,
) -> Optional[BusArrival]:
    """Find earliest live SAE arrival for `line_short_name` at or after `min_arrival_min`."""
    if not sae_res or not sae_res.arrivals:
        return None
    target = line_short_name.strip().upper()
    for arr in sae_res.arrivals:
        if arr.line == target and arr.wait_min >= min_arrival_min:
            return arr
    return None


class EmtRouter:
    def __init__(
        self,
        graph: dict,
        traffic: TrafficManager,
        realtime: RealtimeTransitProvider,
    ) -> None:
        self.graph = graph
        self.traffic = traffic
        self.realtime = realtime
        self.stops = graph["stops"]
        self.patterns = graph["patterns"]
        self.segments = graph["segments"]
        self.stop_to_patterns = graph["stop_to_patterns"]
        self.transfers = graph["transfers"]

    def find_nearby_stops(
        self,
        lat: float,
        lon: float,
        max_dist_m: float,
        fallback_dist_m: float,
        limit: int = 12,
    ) -> List[Tuple[str, float, float]]:
        """Return [(stop_id, straight_dist_m, walk_min)] sorted by distance."""
        cands = []
        for sid, s in self.stops.items():
            # Fast bounding-box pre-filter (~0.012 deg ~ 1.3 km)
            if abs(s["lat"] - lat) > 0.015 or abs(s["lon"] - lon) > 0.018:
                continue
            d = haversine_m(lat, lon, s["lat"], s["lon"])
            if d <= fallback_dist_m:
                cands.append((sid, d, round(_walk_time_min(d), 1)))
        cands.sort(key=lambda x: x[1])
        within = [c for c in cands if c[1] <= max_dist_m]
        if within:
            return within[:limit]
        return cands[:limit]

    def _compute_ride_metrics(
        self,
        pattern: dict,
        pos_start: int,
        pos_end: int,
    ) -> Tuple[float, float, List[dict], bool]:
        """Return (adjusted_min, base_min, alerts, has_bus_lane)."""
        base_s = 0.0
        adj_s = 0.0
        alerts_by_street = {}
        bus_lane_segs = 0
        total_segs = pos_end - pos_start

        for i in range(pos_start, pos_end):
            seg_key = pattern["segment_ids"][i]
            bt = float(pattern["base_seg_times_s"][i])
            alpha, alert = self.traffic.get_segment_factor(seg_key)
            base_s += bt
            adj_s += bt * alpha
            seg = self.segments.get(seg_key)
            if seg and seg.get("bus_lane_type", "none") != "none":
                bus_lane_segs += 1
            if alert:
                st = alert["street"]
                if st not in alerts_by_street or alert["multiplier"] > alerts_by_street[st]["multiplier"]:
                    alerts_by_street[st] = alert

        has_bus_lane = total_segs > 0 and (bus_lane_segs / total_segs) >= 0.25
        return (
            round(adj_s / 60.0, 1),
            round(base_s / 60.0, 1),
            list(alerts_by_street.values()),
            has_bus_lane,
        )

    def _build_ride_geometry(self, pattern: dict, pos_start: int, pos_end: int) -> List[List[float]]:
        coords: List[List[float]] = []
        for i in range(pos_start, pos_end):
            seg = self.segments.get(pattern["segment_ids"][i])
            if not seg:
                continue
            sc = seg["coords"]
            if coords and sc and coords[-1] == sc[0]:
                coords.extend(sc[1:])
            else:
                coords.extend(sc)
        return coords

    async def plan_route(
        self,
        origin_lat: float,
        origin_lon: float,
        dest_lat: float,
        dest_lon: float,
        transfer_penalty_min: float = DEFAULT_TRANSFER_PENALTY_MIN,
        now_dt: Optional[datetime] = None,
        departure_dt: Optional[datetime] = None,
    ) -> dict:
        t0 = time.perf_counter()
        current_dt = now_dt.replace(tzinfo=None) if now_dt else now_valencia()
        if departure_dt is not None:
            dep_naive = departure_dt.replace(tzinfo=None)
            delta_s = abs((dep_naive - current_dt).total_seconds())
            use_realtime = delta_s <= 900  # within +-15 min uses live SAE
            query_dt = current_dt if use_realtime else dep_naive
        else:
            use_realtime = True
            query_dt = current_dt

        day_type = _day_type_for_dt(query_dt)
        now_sec = query_dt.hour * 3600 + query_dt.minute * 60 + query_dt.second

        direct_walk_m = haversine_m(origin_lat, origin_lon, dest_lat, dest_lon)
        direct_walk_min = round(_walk_time_min(direct_walk_m), 1)

        # 1. Spatial Pruning: find walkable origin & destination stops
        origin_stops = self.find_nearby_stops(
            origin_lat, origin_lon, MAX_ORIGIN_WALK_M, MAX_ORIGIN_WALK_FALLBACK_M, limit=10
        )
        dest_stops = self.find_nearby_stops(
            dest_lat, dest_lon, MAX_DEST_WALK_M, MAX_DEST_WALK_FALLBACK_M, limit=12
        )

        if not origin_stops or not dest_stops:
            return {
                "options": [],
                "meta": {
                    "compute_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "direct_walk_min": direct_walk_min,
                    "error": "No se encontraron paradas de EMT cercanas al origen o destino.",
                },
            }

        origin_map = {sid: (d, w) for sid, d, w in origin_stops}
        dest_map = {sid: (d, w) for sid, d, w in dest_stops}
        dest_stop_set = set(dest_map.keys())

        # 2. Fast in-memory topology scan (Direct + 1-Transfer candidates)
        # 2a. Direct rides: group by (origin_stop, dest_stop, line_short_name) keeping fastest pattern
        direct_best: Dict[Tuple[str, str, str], dict] = {}
        # 2b. First-leg reachability: origin_stop -> mid_stop -> best pattern per line
        first_legs_by_mid: Dict[str, List[dict]] = defaultdict(list)

        for o_sid, (_, o_walk_min) in origin_map.items():
            seen_mid_line: Dict[Tuple[str, str], dict] = {}
            for pidx, pos_o in self.stop_to_patterns.get(o_sid, []):
                pat = self.patterns[pidx]
                line = pat["route_short_name"]
                stop_ids = pat["stop_ids"]
                # Check downstream stops
                for pos_k in range(pos_o + 1, len(stop_ids)):
                    k_sid = stop_ids[pos_k]
                    # Direct destination hit
                    if k_sid in dest_stop_set:
                        adj_min, base_min, alerts, has_bl = self._compute_ride_metrics(pat, pos_o, pos_k)
                        key = (o_sid, k_sid, line)
                        if key not in direct_best or adj_min < direct_best[key]["ride_min"]:
                            direct_best[key] = {
                                "o_sid": o_sid,
                                "d_sid": k_sid,
                                "o_walk_min": o_walk_min,
                                "d_walk_min": dest_map[k_sid][1],
                                "pattern_id": pidx,
                                "pos_o": pos_o,
                                "pos_d": pos_k,
                                "line": line,
                                "color": pat["route_color"],
                                "headsign": pat["headsign"],
                                "ride_min": adj_min,
                                "base_ride_min": base_min,
                                "alerts": alerts,
                                "has_bus_lane": has_bl,
                            }
                    # Intermediate transfer hub candidate (only stops served by >= 2 lines or with walk transfers)
                    if self.stops[k_sid]["hub_score"] >= 2 or k_sid in self.transfers:
                        approx_ride_min = (pat["cum_times_s"][pos_k] - pat["cum_times_s"][pos_o]) / 60.0
                        if approx_ride_min > 45.0:
                            continue
                        ml_key = (k_sid, line)
                        if ml_key not in seen_mid_line or approx_ride_min < seen_mid_line[ml_key]["approx_min"]:
                            seen_mid_line[ml_key] = {
                                "o_sid": o_sid,
                                "m_sid": k_sid,
                                "o_walk_min": o_walk_min,
                                "pattern_id": pidx,
                                "pos_o": pos_o,
                                "pos_m": pos_k,
                                "line": line,
                                "approx_min": approx_ride_min,
                            }
            for item in seen_mid_line.values():
                first_legs_by_mid[item["m_sid"]].append(item)

        # 2c. Second-leg reachability from destination stops backwards
        second_legs_by_board: Dict[str, Dict[str, dict]] = defaultdict(dict)  # m2_sid -> {line: best_leg}
        for d_sid, (_, d_walk_min) in dest_map.items():
            for pidx, pos_d in self.stop_to_patterns.get(d_sid, []):
                pat = self.patterns[pidx]
                line = pat["route_short_name"]
                stop_ids = pat["stop_ids"]
                for pos_m2 in range(0, pos_d):
                    m2_sid = stop_ids[pos_m2]
                    if m2_sid in origin_map:
                        continue
                    approx_ride_min = (pat["cum_times_s"][pos_d] - pat["cum_times_s"][pos_m2]) / 60.0
                    if approx_ride_min > 45.0:
                        continue
                    score = approx_ride_min + d_walk_min
                    prev = second_legs_by_board[m2_sid].get(line)
                    if prev is None or score < prev["score"]:
                        second_legs_by_board[m2_sid][line] = {
                            "m2_sid": m2_sid,
                            "d_sid": d_sid,
                            "d_walk_min": d_walk_min,
                            "pattern_id": pidx,
                            "pos_m2": pos_m2,
                            "pos_d": pos_d,
                            "line": line,
                            "color": pat["route_color"],
                            "headsign": pat["headsign"],
                            "approx_min": approx_ride_min,
                            "score": score,
                        }

        # 2d. Match 1-transfer pairs (m_sid -> m2_sid via same stop or walk <= 250m)
        # Group into Hyperroute pairs keyed by (o_sid, m_sid, m2_sid)
        transfer_candidates = []
        for m_sid, leg1_list in first_legs_by_mid.items():
            # Possible transfer board stops: same stop (0m) + nearby stops (<=250m)
            m2_options = [(m_sid, 0.0, 0.0)]
            for nb_sid, wm, wmin in self.transfers.get(m_sid, []):
                if nb_sid in second_legs_by_board:
                    m2_options.append((nb_sid, wm, wmin))

            # Group leg1_list by origin stop o_sid (to form Common Lines bundles from o_sid -> m_sid!)
            leg1_by_o: Dict[str, List[dict]] = defaultdict(list)
            for l1 in leg1_list:
                leg1_by_o[l1["o_sid"]].append(l1)

            for m2_sid, tw_m, tw_min in m2_options:
                leg2_map = second_legs_by_board.get(m2_sid)
                if not leg2_map:
                    continue
                # Useful lines for leg2: within 4 min of the fastest leg2 from m2_sid
                leg2_sorted = sorted(leg2_map.values(), key=lambda x: x["score"])
                best_l2_score = leg2_sorted[0]["score"]
                useful_leg2 = [x for x in leg2_sorted if x["score"] <= best_l2_score + 4.0][:5]
                leg2_lines_set = {x["line"] for x in useful_leg2}

                for o_sid, o_legs1 in leg1_by_o.items():
                    # Exclude leg1 lines that already serve leg2 (that would be a redundant transfer)
                    o_legs1_sorted = sorted(o_legs1, key=lambda x: x["approx_min"])
                    best_l1_min = o_legs1_sorted[0]["approx_min"]
                    # Common Lines bundle on leg 1: lines within 3.5 min of fastest from o_sid -> m_sid
                    useful_leg1 = [x for x in o_legs1_sorted if x["approx_min"] <= best_l1_min + 3.5][:5]
                    leg1_lines_set = {x["line"] for x in useful_leg1}
                    if leg1_lines_set.issubset(leg2_lines_set):
                        continue

                    est_total = (
                        origin_map[o_sid][1]
                        + best_l1_min
                        + tw_min
                        + best_l2_score
                        + transfer_penalty_min
                    )
                    transfer_candidates.append(
                        {
                            "o_sid": o_sid,
                            "m_sid": m_sid,
                            "m2_sid": m2_sid,
                            "transfer_walk_m": tw_m,
                            "transfer_walk_min": tw_min,
                            "leg1_options": useful_leg1,
                            "leg2_options": useful_leg2,
                            "est_total": est_total,
                        }
                    )

        transfer_candidates.sort(key=lambda x: x["est_total"])
        top_transfers = transfer_candidates[:40]

        # 3. Select <= MAX_SAE_STOPS_PER_QUERY stops for live SAE fetching
        sae_stop_priority: List[str] = []
        # Priority 1: Origin stops actually used by direct or top transfer candidates (up to 8)
        used_origin_stops = []
        for sid, _, _ in origin_stops:
            if any(d["o_sid"] == sid for d in direct_best.values()) or any(t["o_sid"] == sid for t in top_transfers):
                used_origin_stops.append(sid)
        sae_stop_priority.extend(used_origin_stops[:8])

        # Priority 2: Top transfer boarding stops m2 whose expected arrival is within SAE horizon
        for tc in top_transfers:
            if len(sae_stop_priority) >= MAX_SAE_STOPS_PER_QUERY:
                break
            m2 = tc["m2_sid"]
            est_arr = origin_map[tc["o_sid"]][1] + tc["leg1_options"][0]["approx_min"] + tc["transfer_walk_min"] + 4.0
            if est_arr <= SAE_HORIZON_MIN and m2 not in sae_stop_priority:
                sae_stop_priority.append(m2)

        sae_stop_priority = sae_stop_priority[:MAX_SAE_STOPS_PER_QUERY] if use_realtime else []
        sae_results = await self.realtime.get_stops_arrivals(sae_stop_priority) if use_realtime else {}

        # 4. Score Direct Options (including Common Lines direct corridors!)
        scored_direct = []
        # Group direct rides by (o_sid, d_sid) to detect direct Common Lines corridors!
        direct_by_pair: Dict[Tuple[str, str], List[dict]] = defaultdict(list)
        for d in direct_best.values():
            direct_by_pair[(d["o_sid"], d["d_sid"])].append(d)

        for (o_sid, d_sid), rides in direct_by_pair.items():
            rides.sort(key=lambda x: x["ride_min"])
            best_ride_min = rides[0]["ride_min"]
            corridor_rides = [r for r in rides if r["ride_min"] <= best_ride_min + 3.5]

            # Evaluate each line's real wait (SAE or GTFS fallback)
            evaluated_lines = []
            for r in corridor_rides:
                pat = self.patterns[r["pattern_id"]]
                sae_arr = _match_sae_wait(sae_results.get(o_sid), r["line"], max(0.0, r["o_walk_min"] - 0.5))
                if sae_arr is not None:
                    wait_min = max(0.0, round(sae_arr.wait_min - r["o_walk_min"], 1))
                    wait_source = "sae"
                    eta_label = sae_arr.raw_text
                else:
                    gtfs_w, _ = _gtfs_next_wait_and_freq(pat, r["pos_o"], day_type, now_sec + int(r["o_walk_min"] * 60))
                    if gtfs_w is None:
                        continue
                    wait_min = gtfs_w
                    wait_source = "gtfs"
                    eta_label = f"~{int(round(gtfs_w + r['o_walk_min']))} min (horario)"

                total_min = round(r["o_walk_min"] + wait_min + r["ride_min"] + r["d_walk_min"], 1)
                evaluated_lines.append({**r, "wait_min": wait_min, "wait_source": wait_source, "eta_label": eta_label, "total_min": total_min})

            if not evaluated_lines:
                continue

            evaluated_lines.sort(key=lambda x: x["total_min"])
            best = evaluated_lines[0]
            pat = self.patterns[best["pattern_id"]]
            common_lines = [e["line"] for e in evaluated_lines[:4]]
            is_common = len(common_lines) > 1

            traffic_delta = round(best["ride_min"] - best["base_ride_min"], 1)
            scored_direct.append(
                {
                    "kind": "direct_common" if is_common else "direct",
                    "perceived_min": best["total_min"],
                    "total_min": best["total_min"],
                    "walk_min": round(best["o_walk_min"] + best["d_walk_min"], 1),
                    "wait_min": best["wait_min"],
                    "bus_min": best["ride_min"],
                    "traffic_delay_min": max(0.0, traffic_delta),
                    "transfers": 0,
                    "primary_lines": common_lines,
                    "signature": ("D", best["line"], o_sid, d_sid),
                    "alerts": best["alerts"],
                    "legs": [
                        {
                            "type": "walk",
                            "from_name": "Tu ubicación",
                            "to_name": self.stops[o_sid]["name"],
                            "to_stop_id": o_sid,
                            "duration_min": best["o_walk_min"],
                            "distance_m": round(origin_map[o_sid][0] * 1.25),
                            "coords": [[origin_lat, origin_lon], [self.stops[o_sid]["lat"], self.stops[o_sid]["lon"]]],
                        },
                        {
                            "type": "bus",
                            "line": best["line"],
                            "common_lines": common_lines,
                            "common_line_etas": [
                                {"line": e["line"], "wait_min": e["wait_min"], "eta_label": e["eta_label"], "source": e["wait_source"]}
                                for e in evaluated_lines[:4]
                            ],
                            "color": best["color"],
                            "headsign": best["headsign"],
                            "from_stop_id": o_sid,
                            "from_name": self.stops[o_sid]["name"],
                            "to_stop_id": d_sid,
                            "to_name": self.stops[d_sid]["name"],
                            "stops_count": best["pos_d"] - best["pos_o"],
                            "wait_min": best["wait_min"],
                            "wait_source": best["wait_source"],
                            "eta_label": best["eta_label"],
                            "duration_min": best["ride_min"],
                            "base_duration_min": best["base_ride_min"],
                            "traffic_delay_min": max(0.0, traffic_delta),
                            "has_bus_lane": best["has_bus_lane"],
                            "alerts": best["alerts"],
                            "coords": self._build_ride_geometry(pat, best["pos_o"], best["pos_d"]),
                        },
                        {
                            "type": "walk",
                            "from_name": self.stops[d_sid]["name"],
                            "from_stop_id": d_sid,
                            "to_name": "Destino",
                            "duration_min": best["d_walk_min"],
                            "distance_m": round(dest_map[d_sid][0] * 1.25),
                            "coords": [[self.stops[d_sid]["lat"], self.stops[d_sid]["lon"]], [dest_lat, dest_lon]],
                        },
                    ],
                }
            )

        # 5. Score 1-Transfer Hyperroute Options
        scored_transfers = []
        for tc in top_transfers:
            o_sid = tc["o_sid"]
            m_sid = tc["m_sid"]
            m2_sid = tc["m2_sid"]
            o_walk_min = origin_map[o_sid][1]

            # Evaluate Leg 1 bundle (Common Lines from o_sid -> m_sid)
            eval_l1 = []
            for l1 in tc["leg1_options"]:
                pat1 = self.patterns[l1["pattern_id"]]
                ride1_min, base1_min, alerts1, bl1 = self._compute_ride_metrics(pat1, l1["pos_o"], l1["pos_m"])
                sae_arr = _match_sae_wait(sae_results.get(o_sid), l1["line"], max(0.0, o_walk_min - 0.5))
                if sae_arr is not None:
                    w1 = max(0.0, round(sae_arr.wait_min - o_walk_min, 1))
                    w1_src = "sae"
                    w1_lbl = sae_arr.raw_text
                else:
                    gtfs_w, _ = _gtfs_next_wait_and_freq(pat1, l1["pos_o"], day_type, now_sec + int(o_walk_min * 60))
                    if gtfs_w is None:
                        continue
                    w1 = gtfs_w
                    w1_src = "gtfs"
                    w1_lbl = f"~{int(round(gtfs_w + o_walk_min))} min (horario)"
                eval_l1.append(
                    {
                        **l1,
                        "ride_min": ride1_min,
                        "base_ride_min": base1_min,
                        "alerts": alerts1,
                        "has_bus_lane": bl1,
                        "wait_min": w1,
                        "wait_source": w1_src,
                        "eta_label": w1_lbl,
                        "arr_m_min": o_walk_min + w1 + ride1_min,
                    }
                )
            if not eval_l1:
                continue
            eval_l1.sort(key=lambda x: x["arr_m_min"])
            best1 = eval_l1[0]
            pat1 = self.patterns[best1["pattern_id"]]
            l1_common = [e["line"] for e in eval_l1[:4]]

            # Arrival time at transfer boarding stop m2_sid (in minutes from now)
            arr_m2_min = best1["arr_m_min"] + tc["transfer_walk_min"]
            min_board_m2 = arr_m2_min + MIN_TRANSFER_BUFFER_MIN

            # Evaluate Leg 2 bundle (Common Lines from m2_sid -> d_sid)
            # Rule from Section 4:
            # - If within SAE horizon and SAE covers it -> use real SAE arrival with safety margin
            # - Otherwise -> joint expected wait E[W] = 1 / (2 * sum(lambda_i)) across useful lines
            sae_m2 = sae_results.get(m2_sid)
            sae_leg2_hits = []
            sum_lambda = 0.0
            eval_l2 = []
            for l2 in tc["leg2_options"]:
                pat2 = self.patterns[l2["pattern_id"]]
                ride2_min, base2_min, alerts2, bl2 = self._compute_ride_metrics(pat2, l2["pos_m2"], l2["pos_d"])
                _, freq = _gtfs_next_wait_and_freq(pat2, l2["pos_m2"], day_type, now_sec + int(min_board_m2 * 60))
                sum_lambda += freq
                sae_hit = _match_sae_wait(sae_m2, l2["line"], min_board_m2) if arr_m2_min <= SAE_HORIZON_MIN else None
                item2 = {
                    **l2,
                    "ride_min": ride2_min,
                    "base_ride_min": base2_min,
                    "alerts": alerts2,
                    "has_bus_lane": bl2,
                    "freq": freq,
                    "sae_hit": sae_hit,
                }
                eval_l2.append(item2)
                if sae_hit is not None:
                    sae_leg2_hits.append(item2)

            if not eval_l2:
                continue

            if sae_leg2_hits:
                sae_leg2_hits.sort(key=lambda x: (x["sae_hit"].wait_min - arr_m2_min) + x["ride_min"] + x["d_walk_min"])
                best2 = sae_leg2_hits[0]
                w2 = max(MIN_TRANSFER_BUFFER_MIN, round(best2["sae_hit"].wait_min - arr_m2_min, 1))
                w2_src = "sae"
                w2_lbl = f"{int(round(w2))} min (SAE)"
            else:
                eval_l2.sort(key=lambda x: x["ride_min"] + x["d_walk_min"])
                best2 = eval_l2[0]
                if sum_lambda > 0.02:
                    exp_wait = 1.0 / (2.0 * sum_lambda)
                    w2 = round(max(MIN_TRANSFER_BUFFER_MIN, min(25.0, exp_wait)), 1)
                else:
                    gtfs_w2, _ = _gtfs_next_wait_and_freq(
                        self.patterns[best2["pattern_id"]],
                        best2["pos_m2"],
                        day_type,
                        now_sec + int(min_board_m2 * 60),
                    )
                    if gtfs_w2 is None:
                        continue
                    w2 = round(max(MIN_TRANSFER_BUFFER_MIN, gtfs_w2), 1)
                w2_src = "frequency" if len(eval_l2) > 1 and sum_lambda > 0.02 else "gtfs"
                w2_lbl = f"~{int(round(w2))} min (frec. conjunta)" if w2_src == "frequency" else f"~{int(round(w2))} min (horario)"

            pat2 = self.patterns[best2["pattern_id"]]
            l2_common = [e["line"] for e in eval_l2[:4]]
            d_sid = best2["d_sid"]

            walk_total = round(o_walk_min + tc["transfer_walk_min"] + best2["d_walk_min"], 1)
            wait_total = round(best1["wait_min"] + w2, 1)
            bus_total = round(best1["ride_min"] + best2["ride_min"], 1)
            total_min = round(walk_total + wait_total + bus_total, 1)
            perceived_min = round(total_min + transfer_penalty_min, 1)

            td1 = max(0.0, round(best1["ride_min"] - best1["base_ride_min"], 1))
            td2 = max(0.0, round(best2["ride_min"] - best2["base_ride_min"], 1))
            combined_alerts = best1["alerts"] + [
                a for a in best2["alerts"] if a["street"] not in {x["street"] for x in best1["alerts"]}
            ]

            legs = [
                {
                    "type": "walk",
                    "from_name": "Tu ubicación",
                    "to_name": self.stops[o_sid]["name"],
                    "to_stop_id": o_sid,
                    "duration_min": o_walk_min,
                    "distance_m": round(origin_map[o_sid][0] * 1.25),
                    "coords": [[origin_lat, origin_lon], [self.stops[o_sid]["lat"], self.stops[o_sid]["lon"]]],
                },
                {
                    "type": "bus",
                    "line": best1["line"],
                    "common_lines": l1_common,
                    "common_line_etas": [
                        {"line": e["line"], "wait_min": e["wait_min"], "eta_label": e["eta_label"], "source": e["wait_source"]}
                        for e in eval_l1[:4]
                    ],
                    "color": pat1["route_color"],
                    "headsign": pat1["headsign"],
                    "from_stop_id": o_sid,
                    "from_name": self.stops[o_sid]["name"],
                    "to_stop_id": m_sid,
                    "to_name": self.stops[m_sid]["name"],
                    "stops_count": best1["pos_m"] - best1["pos_o"],
                    "wait_min": best1["wait_min"],
                    "wait_source": best1["wait_source"],
                    "eta_label": best1["eta_label"],
                    "duration_min": best1["ride_min"],
                    "base_duration_min": best1["base_ride_min"],
                    "traffic_delay_min": td1,
                    "has_bus_lane": best1["has_bus_lane"],
                    "alerts": best1["alerts"],
                    "coords": self._build_ride_geometry(pat1, best1["pos_o"], best1["pos_m"]),
                },
            ]

            if m_sid != m2_sid:
                legs.append(
                    {
                        "type": "walk",
                        "is_transfer": True,
                        "from_stop_id": m_sid,
                        "from_name": self.stops[m_sid]["name"],
                        "to_stop_id": m2_sid,
                        "to_name": self.stops[m2_sid]["name"],
                        "duration_min": tc["transfer_walk_min"],
                        "distance_m": round(tc["transfer_walk_m"]),
                        "coords": [
                            [self.stops[m_sid]["lat"], self.stops[m_sid]["lon"]],
                            [self.stops[m2_sid]["lat"], self.stops[m2_sid]["lon"]],
                        ],
                    }
                )

            legs.append(
                {
                    "type": "bus",
                    "line": best2["line"],
                    "common_lines": l2_common,
                    "common_line_etas": [
                        {
                            "line": e["line"],
                            "wait_min": round(max(MIN_TRANSFER_BUFFER_MIN, e["sae_hit"].wait_min - arr_m2_min), 1)
                            if e["sae_hit"]
                            else w2,
                            "eta_label": e["sae_hit"].raw_text if e["sae_hit"] else w2_lbl,
                            "source": "sae" if e["sae_hit"] else w2_src,
                        }
                        for e in eval_l2[:4]
                    ],
                    "color": pat2["route_color"],
                    "headsign": pat2["headsign"],
                    "from_stop_id": m2_sid,
                    "from_name": self.stops[m2_sid]["name"],
                    "to_stop_id": d_sid,
                    "to_name": self.stops[d_sid]["name"],
                    "stops_count": best2["pos_d"] - best2["pos_m2"],
                    "wait_min": w2,
                    "wait_source": w2_src,
                    "eta_label": w2_lbl,
                    "duration_min": best2["ride_min"],
                    "base_duration_min": best2["base_ride_min"],
                    "traffic_delay_min": td2,
                    "has_bus_lane": best2["has_bus_lane"],
                    "alerts": best2["alerts"],
                    "coords": self._build_ride_geometry(pat2, best2["pos_m2"], best2["pos_d"]),
                }
            )
            legs.append(
                {
                    "type": "walk",
                    "from_stop_id": d_sid,
                    "from_name": self.stops[d_sid]["name"],
                    "to_name": "Destino",
                    "duration_min": best2["d_walk_min"],
                    "distance_m": round(dest_map[d_sid][0] * 1.25),
                    "coords": [[self.stops[d_sid]["lat"], self.stops[d_sid]["lon"]], [dest_lat, dest_lon]],
                }
            )

            scored_transfers.append(
                {
                    "kind": "hyperroute",
                    "perceived_min": perceived_min,
                    "total_min": total_min,
                    "walk_min": walk_total,
                    "wait_min": wait_total,
                    "bus_min": bus_total,
                    "traffic_delay_min": round(td1 + td2, 1),
                    "transfers": 1,
                    "transfer_stop_name": self.stops[m_sid]["name"],
                    "primary_lines": list(dict.fromkeys(l1_common[:3] + l2_common[:2])),
                    "signature": ("T", best1["line"], best2["line"], m_sid),
                    "alerts": combined_alerts,
                    "legs": legs,
                }
            )

        # 6. Select 2-3 clear comparative options:
        #    - Fastest overall (Hyperroute or Direct)
        #    - Best Direct (if not already #1)
        #    - Best Hyperroute / Combined (if not already #1, and reasonably competitive)
        #    - Distinct Alternative
        scored_direct.sort(key=lambda x: x["perceived_min"])
        scored_transfers.sort(key=lambda x: x["perceived_min"])

        selected = []
        used_sigs = set()

        def _add_option(opt: dict, badge: str, subtitle: str) -> None:
            sig = opt["signature"]
            if sig in used_sigs:
                return
            used_sigs.add(sig)
            opt_copy = {k: v for k, v in opt.items() if k != "signature"}
            opt_copy["badge"] = badge
            opt_copy["summary"] = subtitle
            selected.append(opt_copy)

        def _build_summary(opt: dict) -> str:
            bus_legs = [l for l in opt["legs"] if l["type"] == "bus"]
            if len(bus_legs) == 1:
                bl = bus_legs[0]
                if len(bl["common_lines"]) > 1:
                    lines_str = ", ".join(bl["common_lines"][:3])
                    return f"Coge el primero ({lines_str}) en {int(round(bl['wait_min']))} min · Directo"
                return f"Línea {bl['line']} directa (espera {int(round(bl['wait_min']))} min)"
            bl1, bl2 = bus_legs[0], bus_legs[1]
            l1_str = "/".join(bl1["common_lines"][:3])
            l2_str = "/".join(bl2["common_lines"][:3])
            return (
                f"Coge {l1_str} en {int(round(bl1['wait_min']))} min → "
                f"Transbordo en {opt.get('transfer_stop_name', 'parada')} → {l2_str}"
            )

        best_d = scored_direct[0] if scored_direct else None
        best_t = scored_transfers[0] if scored_transfers else None

        if best_t and (not best_d or best_t["perceived_min"] <= best_d["perceived_min"]):
            _add_option(best_t, "Más rápida (Combinada)", _build_summary(best_t))
            if best_d:
                _add_option(best_d, "Opción directa", _build_summary(best_d))
        elif best_d:
            badge_d = "Más rápida (Líneas comunes)" if best_d["kind"] == "direct_common" else "Más rápida (Directa)"
            _add_option(best_d, badge_d, _build_summary(best_d))
            if best_t and best_t["total_min"] <= best_d["total_min"] + 12.0:
                _add_option(best_t, "Alternativa combinada", _build_summary(best_t))

        # Add a distinct 3rd option if available
        pool = sorted(scored_direct + scored_transfers, key=lambda x: x["perceived_min"])
        for cand in pool:
            if len(selected) >= 3:
                break
            if cand["signature"] in used_sigs:
                continue
            # Ensure different primary line from already selected options
            cand_main_line = next((l["line"] for l in cand["legs"] if l["type"] == "bus"), None)
            existing_main_lines = {
                next((l["line"] for l in s["legs"] if l["type"] == "bus"), None) for s in selected
            }
            if cand_main_line not in existing_main_lines or len(selected) < 2:
                label = "Otra directa" if cand["transfers"] == 0 else "Alternativa combinada"
                _add_option(cand, label, _build_summary(cand))

        compute_ms = round((time.perf_counter() - t0) * 1000, 1)
        sae_ok_count = sum(1 for r in sae_results.values() if r.ok)
        sae_cache_hits = sum(1 for r in sae_results.values() if r.from_cache)

        for opt in selected:
            arr_dt = query_dt + timedelta(minutes=float(opt["total_min"]))
            opt["departure_time"] = query_dt.strftime("%H:%M")
            opt["arrival_time"] = arr_dt.strftime("%H:%M")

        return {
            "options": selected,
            "meta": {
                "mode": "realtime" if use_realtime else "scheduled",
                "planned_date": query_dt.strftime("%Y-%m-%d"),
                "planned_time": query_dt.strftime("%H:%M"),
                "day_type": day_type,
                "compute_ms": compute_ms,
                "direct_walk_min": direct_walk_min,
                "direct_walk_m": round(direct_walk_m),
                "sae_stops_queried": len(sae_stop_priority),
                "sae_stops_ok": sae_ok_count,
                "sae_cache_hits": sae_cache_hits,
                "traffic_updated_at": self.traffic.last_updated,
                "traffic_summary": self.traffic.summary,
                "timestamp": query_dt.isoformat(),
            },
        }
