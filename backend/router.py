"""Multimodal Time-Dependent & Hyperroute (Common Lines) Routing Engine for València.

Unifies:
- EMT València Bus (live SAE + municipal real-time traffic + official bus lanes)
- Metrovalencia FGV Metro (L1-L3, L5, L7, L9) & Tram (L4, L6, L8, L10)
  (live Geoportal next departures + GTFS timetables + traffic-immune rail corridors)

Handles realistic boarding/access overhead (underground metro turnstiles,
platform-to-platform transfers, walking links between EMT stops and Metro/Tram
stations), Common Lines hyperroute bundling across all modes, and scheduled
future departures.
"""

import asyncio
import bisect
from collections import defaultdict
from datetime import datetime, timedelta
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
    MAX_FGV_STATIONS_PER_QUERY,
    MAX_ORIGIN_WALK_FALLBACK_M,
    MAX_ORIGIN_WALK_M,
    MAX_SAE_STOPS_PER_QUERY,
    METRO_ACCESS_MIN,
    METRO_PLATFORM_TRANSFER_MIN,
    MIN_TRANSFER_BUFFER_MIN,
    SAE_HORIZON_MIN,
    TRAM_ACCESS_MIN,
    WALK_SPEED_MPS,
)
from backend.preprocess import haversine_m
from backend.providers.fgv_realtime import FgvGeoportalRealtimeProvider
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
    return (dist_m * 1.25) / (WALK_SPEED_MPS * 60.0)


def _access_overhead_min(mode: str) -> float:
    if mode == "metro":
        return METRO_ACCESS_MIN
    if mode == "tram":
        return TRAM_ACCESS_MIN
    return 0.0


def _display_line_code(mode: str, line: str) -> str:
    if mode == "metro":
        return f"M{line}"
    if mode == "tram":
        return f"T{line}"
    return line


def _gtfs_next_wait_and_freq(
    pattern: dict,
    stop_pos: int,
    day_type: str,
    now_sec: int,
) -> Tuple[Optional[float], float]:
    """Return (next_wait_min, freq_buses_per_min) at `stop_pos` for a pattern."""
    deps = pattern["departures"].get(day_type)
    if not deps:
        deps = pattern["departures"].get("weekday", [])
    if not deps:
        return None, 0.0

    offset_s = pattern["cum_times_s"][stop_pos]
    target_start_s = now_sec - offset_s

    idx = bisect.bisect_left(deps, target_start_s)
    next_wait_min = None
    if idx < len(deps):
        wait_s = (deps[idx] + offset_s) - now_sec
        if 0 <= wait_s <= 5400:
            next_wait_min = round(wait_s / 60.0, 1)

    lo = bisect.bisect_left(deps, target_start_s - 1800)
    hi = bisect.bisect_right(deps, target_start_s + 3600)
    count = max(0, hi - lo)
    freq_per_min = count / 90.0
    return next_wait_min, freq_per_min


def _match_live_wait(
    rt_res: Optional[StopRealtimeResult],
    line_short_name: str,
    min_arrival_min: float,
    headsign_hint: Optional[str] = None,
) -> Optional[BusArrival]:
    """Find earliest live arrival for `line_short_name` at or after `min_arrival_min`."""
    if not rt_res or not rt_res.arrivals:
        return None
    target = line_short_name.strip().upper()
    hint_low = (headsign_hint or "").strip().lower()

    # Prefer matching destination direction when available (important for bidirectional FGV stations!)
    line_matches = [a for a in rt_res.arrivals if a.line == target and a.wait_min >= min_arrival_min]
    if not line_matches:
        return None
    if hint_low:
        for arr in line_matches:
            dest_low = (arr.destination or "").lower()
            if dest_low and (dest_low in hint_low or hint_low in dest_low):
                return arr
    return line_matches[0]


class EmtRouter:
    def __init__(
        self,
        graph: dict,
        traffic: TrafficManager,
        realtime: RealtimeTransitProvider,
        fgv_realtime: Optional[FgvGeoportalRealtimeProvider] = None,
    ) -> None:
        self.graph = graph
        self.traffic = traffic
        self.realtime = realtime
        self.fgv_realtime = fgv_realtime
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
        include_fgv_bonus: bool = True,
    ) -> List[Tuple[str, float, float]]:
        """Return [(stop_id, straight_dist_m, walk_min)] balancing EMT stops & FGV stations."""
        emt_cands = []
        fgv_cands = []
        fgv_radius = max(max_dist_m, 850.0) if include_fgv_bonus else max_dist_m

        for sid, s in self.stops.items():
            if abs(s["lat"] - lat) > 0.016 or abs(s["lon"] - lon) > 0.020:
                continue
            d = haversine_m(lat, lon, s["lat"], s["lon"])
            if s.get("agency") == "FGV":
                if d <= max(fgv_radius, fallback_dist_m):
                    fgv_cands.append((sid, d, round(_walk_time_min(d), 1)))
            else:
                if d <= fallback_dist_m:
                    emt_cands.append((sid, d, round(_walk_time_min(d), 1)))

        emt_cands.sort(key=lambda x: x[1])
        fgv_cands.sort(key=lambda x: x[1])

        emt_within = [c for c in emt_cands if c[1] <= max_dist_m] or emt_cands[:6]
        fgv_within = [c for c in fgv_cands if c[1] <= fgv_radius] or fgv_cands[:2]

        # Reserve slots for up to 3 nearby Metro/Tram stations alongside EMT bus stops
        picked_fgv = fgv_within[:3]
        picked_emt = emt_within[: max(1, limit - len(picked_fgv))]
        combined = picked_emt + picked_fgv
        combined.sort(key=lambda x: x[1])
        return combined

    def _compute_ride_metrics(
        self,
        pattern: dict,
        pos_start: int,
        pos_end: int,
    ) -> Tuple[float, float, List[dict], bool]:
        """Return (adjusted_min, base_min, alerts, has_dedicated_corridor)."""
        base_s = 0.0
        adj_s = 0.0
        alerts_by_street = {}
        bus_lane_segs = 0
        total_segs = pos_end - pos_start
        is_rail = pattern.get("agency") == "FGV"

        for i in range(pos_start, pos_end):
            seg_key = pattern["segment_ids"][i]
            bt = float(pattern["base_seg_times_s"][i])
            base_s += bt
            if is_rail:
                adj_s += bt
            else:
                alpha, alert = self.traffic.get_segment_factor(seg_key)
                adj_s += bt * alpha
                seg = self.segments.get(seg_key)
                if seg and seg.get("bus_lane_type", "none") != "none":
                    bus_lane_segs += 1
                if alert:
                    st = alert["street"]
                    if st not in alerts_by_street or alert["multiplier"] > alerts_by_street[st]["multiplier"]:
                        alerts_by_street[st] = alert

        has_bus_lane = is_rail or (total_segs > 0 and (bus_lane_segs / total_segs) >= 0.25)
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
            use_realtime = delta_s <= 900
            query_dt = current_dt if use_realtime else dep_naive
        else:
            use_realtime = True
            query_dt = current_dt

        day_type = _day_type_for_dt(query_dt)
        now_sec = query_dt.hour * 3600 + query_dt.minute * 60 + query_dt.second

        direct_walk_m = haversine_m(origin_lat, origin_lon, dest_lat, dest_lon)
        direct_walk_min = round(_walk_time_min(direct_walk_m), 1)

        # 1. Multimodal Spatial Pruning (EMT Bus stops + FGV Metro/Tram stations)
        origin_stops = self.find_nearby_stops(
            origin_lat, origin_lon, MAX_ORIGIN_WALK_M, MAX_ORIGIN_WALK_FALLBACK_M, limit=12
        )
        dest_stops = self.find_nearby_stops(
            dest_lat, dest_lon, MAX_DEST_WALK_M, MAX_DEST_WALK_FALLBACK_M, limit=14
        )

        if not origin_stops or not dest_stops:
            return {
                "options": [],
                "meta": {
                    "mode": "realtime" if use_realtime else "scheduled",
                    "compute_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "direct_walk_min": direct_walk_min,
                    "error": "No se encontraron paradas de EMT o Metrovalencia cercanas.",
                },
            }

        origin_map = {sid: (d, w) for sid, d, w in origin_stops}
        dest_map = {sid: (d, w) for sid, d, w in dest_stops}
        dest_stop_set = set(dest_map.keys())

        # 2. Fast in-memory multimodal topology scan (Direct + 1-Transfer)
        direct_best: Dict[Tuple[str, str, str, str], dict] = {}
        first_legs_by_mid: Dict[str, List[dict]] = defaultdict(list)

        for o_sid, (_, o_walk_min) in origin_map.items():
            seen_mid_line: Dict[Tuple[str, str, str], dict] = {}
            for pidx, pos_o in self.stop_to_patterns.get(o_sid, []):
                pat = self.patterns[pidx]
                line = pat["route_short_name"]
                mode = pat.get("mode", "bus")
                agency = pat.get("agency", "EMT")
                access_min = _access_overhead_min(mode)
                stop_ids = pat["stop_ids"]

                for pos_k in range(pos_o + 1, len(stop_ids)):
                    k_sid = stop_ids[pos_k]
                    if k_sid in dest_stop_set:
                        adj_min, base_min, alerts, has_bl = self._compute_ride_metrics(pat, pos_o, pos_k)
                        key = (o_sid, k_sid, mode, line)
                        if key not in direct_best or adj_min < direct_best[key]["ride_min"]:
                            direct_best[key] = {
                                "o_sid": o_sid,
                                "d_sid": k_sid,
                                "o_walk_min": o_walk_min,
                                "o_access_min": access_min,
                                "d_walk_min": dest_map[k_sid][1],
                                "pattern_id": pidx,
                                "pos_o": pos_o,
                                "pos_d": pos_k,
                                "line": line,
                                "display_line": _display_line_code(mode, line),
                                "mode": mode,
                                "agency": agency,
                                "color": pat["route_color"],
                                "headsign": pat["headsign"],
                                "ride_min": adj_min,
                                "base_ride_min": base_min,
                                "alerts": alerts,
                                "has_bus_lane": has_bl,
                            }

                    if self.stops[k_sid]["hub_score"] >= 2 or k_sid in self.transfers:
                        approx_ride_min = (pat["cum_times_s"][pos_k] - pat["cum_times_s"][pos_o]) / 60.0
                        if approx_ride_min > 45.0:
                            continue
                        ml_key = (k_sid, mode, line)
                        if ml_key not in seen_mid_line or approx_ride_min < seen_mid_line[ml_key]["approx_min"]:
                            seen_mid_line[ml_key] = {
                                "o_sid": o_sid,
                                "m_sid": k_sid,
                                "o_walk_min": o_walk_min,
                                "o_access_min": access_min,
                                "pattern_id": pidx,
                                "pos_o": pos_o,
                                "pos_m": pos_k,
                                "line": line,
                                "display_line": _display_line_code(mode, line),
                                "mode": mode,
                                "agency": agency,
                                "color": pat["route_color"],
                                "headsign": pat["headsign"],
                                "approx_min": approx_ride_min,
                            }
            for item in seen_mid_line.values():
                first_legs_by_mid[item["m_sid"]].append(item)

        # 2c. Second-leg reachability backwards from destination stops
        second_legs_by_board: Dict[str, Dict[Tuple[str, str], dict]] = defaultdict(dict)
        for d_sid, (_, d_walk_min) in dest_map.items():
            for pidx, pos_d in self.stop_to_patterns.get(d_sid, []):
                pat = self.patterns[pidx]
                line = pat["route_short_name"]
                mode = pat.get("mode", "bus")
                agency = pat.get("agency", "EMT")
                stop_ids = pat["stop_ids"]
                for pos_m2 in range(0, pos_d):
                    m2_sid = stop_ids[pos_m2]
                    if m2_sid in origin_map:
                        continue
                    approx_ride_min = (pat["cum_times_s"][pos_d] - pat["cum_times_s"][pos_m2]) / 60.0
                    if approx_ride_min > 45.0:
                        continue
                    score = approx_ride_min + d_walk_min
                    ml2_key = (mode, line)
                    prev = second_legs_by_board[m2_sid].get(ml2_key)
                    if prev is None or score < prev["score"]:
                        second_legs_by_board[m2_sid][ml2_key] = {
                            "m2_sid": m2_sid,
                            "d_sid": d_sid,
                            "d_walk_min": d_walk_min,
                            "pattern_id": pidx,
                            "pos_m2": pos_m2,
                            "pos_d": pos_d,
                            "line": line,
                            "display_line": _display_line_code(mode, line),
                            "mode": mode,
                            "agency": agency,
                            "color": pat["route_color"],
                            "headsign": pat["headsign"],
                            "approx_min": approx_ride_min,
                            "score": score,
                        }

        # 2d. Match 1-transfer pairs (including Bus<->Metro, Bus<->Tram, Metro<->Tram, Metro<->Metro)
        transfer_candidates = []
        for m_sid, leg1_list in first_legs_by_mid.items():
            m2_options = [(m_sid, 0.0, 0.0)]
            for nb_sid, wm, wmin in self.transfers.get(m_sid, []):
                if nb_sid in second_legs_by_board:
                    m2_options.append((nb_sid, wm, wmin))

            # Group leg1 by (o_sid, mode) so Common Lines bundles keep same-mode corridors clean
            leg1_by_o: Dict[Tuple[str, str], List[dict]] = defaultdict(list)
            for l1 in leg1_list:
                leg1_by_o[(l1["o_sid"], l1["mode"])].append(l1)

            for m2_sid, tw_m, tw_min in m2_options:
                leg2_map = second_legs_by_board.get(m2_sid)
                if not leg2_map:
                    continue

                # Group leg2 by mode so Tram/Metro/Bus corridors bundle cleanly
                leg2_by_mode: Dict[str, List[dict]] = defaultdict(list)
                for l2 in leg2_map.values():
                    leg2_by_mode[l2["mode"]].append(l2)

                for mode2, l2_items in leg2_by_mode.items():
                    l2_sorted = sorted(l2_items, key=lambda x: x["score"])
                    best_l2_score = l2_sorted[0]["score"]
                    useful_leg2 = [x for x in l2_sorted if x["score"] <= best_l2_score + 4.0][:5]
                    leg2_keys_set = {(x["mode"], x["line"]) for x in useful_leg2}

                    for (o_sid, mode1), o_legs1 in leg1_by_o.items():
                        o_legs1_sorted = sorted(o_legs1, key=lambda x: x["approx_min"])
                        best_l1_min = o_legs1_sorted[0]["approx_min"]
                        useful_leg1 = [x for x in o_legs1_sorted if x["approx_min"] <= best_l1_min + 3.5][:5]
                        leg1_keys_set = {(x["mode"], x["line"]) for x in useful_leg1}
                        if leg1_keys_set.issubset(leg2_keys_set):
                            continue

                        # Realistic transfer overhead:
                        # - Same FGV station platform change (e.g. Metro->Tram at Benimaclet or Metro->Metro)
                        # - Entering underground metro from bus/street adds METRO_ACCESS_MIN
                        extra_xfer = 0.0
                        if m_sid == m2_sid and (mode1 in ("metro", "tram") or mode2 in ("metro", "tram")):
                            extra_xfer = METRO_PLATFORM_TRANSFER_MIN
                        elif m_sid != m2_sid and mode2 == "metro":
                            extra_xfer = METRO_ACCESS_MIN
                        elif m_sid != m2_sid and mode2 == "tram":
                            extra_xfer = TRAM_ACCESS_MIN

                        est_total = (
                            origin_map[o_sid][1]
                            + _access_overhead_min(mode1)
                            + best_l1_min
                            + tw_min
                            + extra_xfer
                            + best_l2_score
                            + transfer_penalty_min
                        )
                        transfer_candidates.append(
                            {
                                "o_sid": o_sid,
                                "m_sid": m_sid,
                                "m2_sid": m2_sid,
                                "transfer_walk_m": tw_m,
                                "transfer_walk_min": round(tw_min + extra_xfer, 1),
                                "leg1_options": useful_leg1,
                                "leg2_options": useful_leg2,
                                "est_total": est_total,
                                "is_multimodal": mode1 != mode2 or mode1 != "bus",
                            }
                        )

        transfer_candidates.sort(key=lambda x: x["est_total"])
        # Keep top 35 overall + top 20 multimodal/rail candidates so rail options are never pruned out
        top_overall = transfer_candidates[:35]
        top_rail = [c for c in transfer_candidates[35:] if c["is_multimodal"]][:20]
        top_transfers = top_overall + top_rail

        # 3. Fetch Live Real-Time Data (EMT SAE + FGV Metrovalencia Salidas) in parallel
        sae_stops: List[str] = []
        fgv_codes: List[str] = []

        if use_realtime:
            for sid, _, _ in origin_stops:
                s_obj = self.stops[sid]
                if s_obj.get("agency") == "FGV":
                    if s_obj["fgv_code"] not in fgv_codes and len(fgv_codes) < MAX_FGV_STATIONS_PER_QUERY:
                        fgv_codes.append(s_obj["fgv_code"])
                else:
                    if len(sae_stops) < 8:
                        sae_stops.append(sid)

            for tc in top_transfers:
                m2 = tc["m2_sid"]
                s_obj = self.stops[m2]
                est_arr = origin_map[tc["o_sid"]][1] + tc["leg1_options"][0]["approx_min"] + tc["transfer_walk_min"] + 4.0
                if est_arr > SAE_HORIZON_MIN:
                    continue
                if s_obj.get("agency") == "FGV":
                    if s_obj["fgv_code"] not in fgv_codes and len(fgv_codes) < MAX_FGV_STATIONS_PER_QUERY:
                        fgv_codes.append(s_obj["fgv_code"])
                else:
                    if m2 not in sae_stops and len(sae_stops) < MAX_SAE_STOPS_PER_QUERY:
                        sae_stops.append(m2)

            coros = [self.realtime.get_stops_arrivals(sae_stops)]
            if self.fgv_realtime and fgv_codes:
                coros.append(self.fgv_realtime.get_stations_departures(fgv_codes, query_dt))
            rt_batches = await asyncio.gather(*coros)
            live_results: Dict[str, StopRealtimeResult] = {}
            for b in rt_batches:
                live_results.update(b)
        else:
            live_results = {}

        # 4. Score Direct Options (Bus, Metro, or Tram — including Common Lines bundles!)
        scored_direct = []
        direct_by_pair: Dict[Tuple[str, str, str], List[dict]] = defaultdict(list)
        for d in direct_best.values():
            direct_by_pair[(d["o_sid"], d["d_sid"], d["mode"])].append(d)

        for (o_sid, d_sid, mode), rides in direct_by_pair.items():
            rides.sort(key=lambda x: x["ride_min"])
            best_ride_min = rides[0]["ride_min"]
            corridor_rides = [r for r in rides if r["ride_min"] <= best_ride_min + 3.5]

            evaluated_lines = []
            for r in corridor_rides:
                pat = self.patterns[r["pattern_id"]]
                board_ready_min = r["o_walk_min"] + r["o_access_min"]
                live_arr = _match_live_wait(
                    live_results.get(o_sid),
                    r["line"],
                    max(0.0, board_ready_min - 0.5),
                    headsign_hint=r["headsign"] if r["agency"] == "FGV" else None,
                )
                if live_arr is not None:
                    wait_min = max(0.0, round(live_arr.wait_min - board_ready_min, 1))
                    wait_source = live_arr.source
                    eta_label = live_arr.raw_text
                else:
                    gtfs_w, _ = _gtfs_next_wait_and_freq(pat, r["pos_o"], day_type, now_sec + int(board_ready_min * 60))
                    if gtfs_w is None:
                        continue
                    wait_min = gtfs_w
                    wait_source = "gtfs"
                    eta_label = f"~{int(round(gtfs_w + board_ready_min))} min (horario)"

                total_min = round(board_ready_min + wait_min + r["ride_min"] + r["d_walk_min"], 1)
                evaluated_lines.append({**r, "wait_min": wait_min, "wait_source": wait_source, "eta_label": eta_label, "total_min": total_min})

            if not evaluated_lines:
                continue

            evaluated_lines.sort(key=lambda x: x["total_min"])
            best = evaluated_lines[0]
            pat = self.patterns[best["pattern_id"]]
            common_lines = [e["display_line"] for e in evaluated_lines[:4]]
            common_colors = {e["display_line"]: e["color"] for e in evaluated_lines[:4]}
            is_common = len(common_lines) > 1
            traffic_delta = round(best["ride_min"] - best["base_ride_min"], 1)

            scored_direct.append(
                {
                    "kind": "direct_common" if is_common else "direct",
                    "modes": [mode],
                    "perceived_min": best["total_min"],
                    "total_min": best["total_min"],
                    "walk_min": round(best["o_walk_min"] + best["d_walk_min"], 1),
                    "wait_min": best["wait_min"],
                    "bus_min": best["ride_min"],
                    "traffic_delay_min": max(0.0, traffic_delta),
                    "transfers": 0,
                    "primary_lines": common_lines,
                    "signature": ("D", mode, best["line"], o_sid, d_sid),
                    "alerts": best["alerts"],
                    "legs": [
                        {
                            "type": "walk",
                            "from_name": "Tu ubicación",
                            "to_name": self.stops[o_sid]["name"],
                            "to_stop_id": o_sid,
                            "duration_min": round(best["o_walk_min"] + best["o_access_min"], 1),
                            "distance_m": round(origin_map[o_sid][0] * 1.25),
                            "coords": [[origin_lat, origin_lon], [self.stops[o_sid]["lat"], self.stops[o_sid]["lon"]]],
                        },
                        {
                            "type": "bus",
                            "mode": mode,
                            "agency": best["agency"],
                            "line": best["display_line"],
                            "raw_line": best["line"],
                            "common_lines": common_lines,
                            "common_line_colors": common_colors,
                            "common_line_etas": [
                                {"line": e["display_line"], "color": e["color"], "wait_min": e["wait_min"], "eta_label": e["eta_label"], "source": e["wait_source"]}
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

        # 5. Score 1-Transfer Multimodal Hyperroute Options
        scored_transfers = []
        for tc in top_transfers:
            o_sid = tc["o_sid"]
            m_sid = tc["m_sid"]
            m2_sid = tc["m2_sid"]
            o_walk_min = origin_map[o_sid][1]

            eval_l1 = []
            for l1 in tc["leg1_options"]:
                pat1 = self.patterns[l1["pattern_id"]]
                ride1_min, base1_min, alerts1, bl1 = self._compute_ride_metrics(pat1, l1["pos_o"], l1["pos_m"])
                board_ready1 = o_walk_min + l1["o_access_min"]
                live_arr = _match_live_wait(
                    live_results.get(o_sid),
                    l1["line"],
                    max(0.0, board_ready1 - 0.5),
                    headsign_hint=l1["headsign"] if l1["agency"] == "FGV" else None,
                )
                if live_arr is not None:
                    w1 = max(0.0, round(live_arr.wait_min - board_ready1, 1))
                    w1_src = live_arr.source
                    w1_lbl = live_arr.raw_text
                else:
                    gtfs_w, _ = _gtfs_next_wait_and_freq(pat1, l1["pos_o"], day_type, now_sec + int(board_ready1 * 60))
                    if gtfs_w is None:
                        continue
                    w1 = gtfs_w
                    w1_src = "gtfs"
                    w1_lbl = f"~{int(round(gtfs_w + board_ready1))} min (horario)"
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
                        "arr_m_min": board_ready1 + w1 + ride1_min,
                    }
                )
            if not eval_l1:
                continue
            eval_l1.sort(key=lambda x: x["arr_m_min"])
            best1 = eval_l1[0]
            pat1 = self.patterns[best1["pattern_id"]]
            l1_common = [e["display_line"] for e in eval_l1[:4]]
            l1_colors = {e["display_line"]: e["color"] for e in eval_l1[:4]}

            arr_m2_min = best1["arr_m_min"] + tc["transfer_walk_min"]
            min_board_m2 = arr_m2_min + MIN_TRANSFER_BUFFER_MIN

            live_m2 = live_results.get(m2_sid)
            live_leg2_hits = []
            sum_lambda = 0.0
            eval_l2 = []
            for l2 in tc["leg2_options"]:
                pat2 = self.patterns[l2["pattern_id"]]
                ride2_min, base2_min, alerts2, bl2 = self._compute_ride_metrics(pat2, l2["pos_m2"], l2["pos_d"])
                _, freq = _gtfs_next_wait_and_freq(pat2, l2["pos_m2"], day_type, now_sec + int(min_board_m2 * 60))
                sum_lambda += freq
                live_hit = (
                    _match_live_wait(
                        live_m2,
                        l2["line"],
                        min_board_m2,
                        headsign_hint=l2["headsign"] if l2["agency"] == "FGV" else None,
                    )
                    if arr_m2_min <= SAE_HORIZON_MIN
                    else None
                )
                item2 = {
                    **l2,
                    "ride_min": ride2_min,
                    "base_ride_min": base2_min,
                    "alerts": alerts2,
                    "has_bus_lane": bl2,
                    "freq": freq,
                    "live_hit": live_hit,
                }
                eval_l2.append(item2)
                if live_hit is not None:
                    live_leg2_hits.append(item2)

            if not eval_l2:
                continue

            if live_leg2_hits:
                live_leg2_hits.sort(key=lambda x: (x["live_hit"].wait_min - arr_m2_min) + x["ride_min"] + x["d_walk_min"])
                best2 = live_leg2_hits[0]
                w2 = max(MIN_TRANSFER_BUFFER_MIN, round(best2["live_hit"].wait_min - arr_m2_min, 1))
                w2_src = best2["live_hit"].source
                tag_src = "SAE" if w2_src == "sae" else "FGV"
                w2_lbl = f"{int(round(w2))} min ({tag_src})"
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
            l2_common = [e["display_line"] for e in eval_l2[:4]]
            l2_colors = {e["display_line"]: e["color"] for e in eval_l2[:4]}
            d_sid = best2["d_sid"]

            walk_total = round(o_walk_min + best1["o_access_min"] + tc["transfer_walk_min"] + best2["d_walk_min"], 1)
            wait_total = round(best1["wait_min"] + w2, 1)
            bus_total = round(best1["ride_min"] + best2["ride_min"], 1)
            total_min = round(walk_total + wait_total + bus_total, 1)
            perceived_min = round(total_min + transfer_penalty_min, 1)

            td1 = max(0.0, round(best1["ride_min"] - best1["base_ride_min"], 1))
            td2 = max(0.0, round(best2["ride_min"] - best2["base_ride_min"], 1))
            combined_alerts = best1["alerts"] + [
                a for a in best2["alerts"] if a["street"] not in {x["street"] for x in best1["alerts"]}
            ]
            modes_used = list(dict.fromkeys([best1["mode"], best2["mode"]]))

            legs = [
                {
                    "type": "walk",
                    "from_name": "Tu ubicación",
                    "to_name": self.stops[o_sid]["name"],
                    "to_stop_id": o_sid,
                    "duration_min": round(o_walk_min + best1["o_access_min"], 1),
                    "distance_m": round(origin_map[o_sid][0] * 1.25),
                    "coords": [[origin_lat, origin_lon], [self.stops[o_sid]["lat"], self.stops[o_sid]["lon"]]],
                },
                {
                    "type": "bus",
                    "mode": best1["mode"],
                    "agency": best1["agency"],
                    "line": best1["display_line"],
                    "raw_line": best1["line"],
                    "common_lines": l1_common,
                    "common_line_colors": l1_colors,
                    "common_line_etas": [
                        {"line": e["display_line"], "color": e["color"], "wait_min": e["wait_min"], "eta_label": e["eta_label"], "source": e["wait_source"]}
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

            if m_sid != m2_sid or tc["transfer_walk_min"] > 0:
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
                    "mode": best2["mode"],
                    "agency": best2["agency"],
                    "line": best2["display_line"],
                    "raw_line": best2["line"],
                    "common_lines": l2_common,
                    "common_line_colors": l2_colors,
                    "common_line_etas": [
                        {
                            "line": e["display_line"],
                            "color": e["color"],
                            "wait_min": round(max(MIN_TRANSFER_BUFFER_MIN, e["live_hit"].wait_min - arr_m2_min), 1)
                            if e["live_hit"]
                            else w2,
                            "eta_label": e["live_hit"].raw_text if e["live_hit"] else w2_lbl,
                            "source": e["live_hit"].source if e["live_hit"] else w2_src,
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
                    "modes": modes_used,
                    "perceived_min": perceived_min,
                    "total_min": total_min,
                    "walk_min": walk_total,
                    "wait_min": wait_total,
                    "bus_min": bus_total,
                    "traffic_delay_min": round(td1 + td2, 1),
                    "transfers": 1,
                    "transfer_stop_name": self.stops[m_sid]["name"],
                    "primary_lines": list(dict.fromkeys(l1_common[:3] + l2_common[:2])),
                    "signature": ("T", best1["display_line"], best2["display_line"], m_sid),
                    "alerts": combined_alerts,
                    "legs": legs,
                }
            )

        # 6. Select 3-4 diverse comparative options (Fastest, Direct, Cross-Mode Alternative)
        scored_direct.sort(key=lambda x: x["perceived_min"])
        scored_transfers.sort(key=lambda x: x["perceived_min"])

        selected = []
        used_sigs = set()

        def _mode_word(mode: str) -> str:
            return {"metro": "Metro", "tram": "Tranvía", "bus": "Bus"}.get(mode, "Bus")

        def _build_summary(opt: dict) -> str:
            t_legs = [l for l in opt["legs"] if l["type"] == "bus"]
            if len(t_legs) == 1:
                bl = t_legs[0]
                mw = _mode_word(bl["mode"])
                if len(bl["common_lines"]) > 1:
                    return f"{mw} · Coge el primero ({', '.join(bl['common_lines'][:3])}) en {int(round(bl['wait_min']))} min · Directo"
                return f"{mw} {bl['line']} directo (espera {int(round(bl['wait_min']))} min)"
            bl1, bl2 = t_legs[0], t_legs[1]
            l1_str = "/".join(bl1["common_lines"][:3])
            l2_str = "/".join(bl2["common_lines"][:3])
            return (
                f"{_mode_word(bl1['mode'])} {l1_str} en {int(round(bl1['wait_min']))} min → "
                f"Transbordo en {opt.get('transfer_stop_name', 'parada')} → {_mode_word(bl2['mode'])} {l2_str}"
            )

        def _add_option(opt: dict, badge: str) -> None:
            sig = opt["signature"]
            if sig in used_sigs:
                return
            used_sigs.add(sig)
            opt_copy = {k: v for k, v in opt.items() if k != "signature"}
            opt_copy["badge"] = badge
            opt_copy["summary"] = _build_summary(opt)
            selected.append(opt_copy)

        all_pool = sorted(scored_direct + scored_transfers, key=lambda x: x["perceived_min"])
        best_overall = all_pool[0] if all_pool else None
        best_direct = scored_direct[0] if scored_direct else None
        best_bus_only = next((o for o in all_pool if set(o["modes"]) == {"bus"}), None)
        best_rail = next((o for o in all_pool if "metro" in o["modes"] or "tram" in o["modes"]), None)

        if best_overall:
            has_rail = "metro" in best_overall["modes"] or "tram" in best_overall["modes"]
            if best_overall["transfers"] == 0:
                b_lbl = "Más rápida (Directa)"
            elif has_rail and "bus" in best_overall["modes"]:
                b_lbl = "Más rápida (Multimodal)"
            elif has_rail:
                b_lbl = "Más rápida (Metro / Tranvía)"
            else:
                b_lbl = "Más rápida (Combinada)"
            _add_option(best_overall, b_lbl)

        if best_direct and best_direct["signature"] not in used_sigs:
            _add_option(best_direct, "Opción directa")

        if best_rail and best_rail["signature"] not in used_sigs and len(selected) < 4:
            if not best_overall or best_rail["total_min"] <= best_overall["total_min"] + 15.0:
                lbl = "Opción Metro + Bus" if "bus" in best_rail["modes"] else "Opción Metro / Tranvía"
                _add_option(best_rail, lbl)

        if best_bus_only and best_bus_only["signature"] not in used_sigs and len(selected) < 4:
            if not best_overall or best_bus_only["total_min"] <= best_overall["total_min"] + 15.0:
                _add_option(best_bus_only, "Opción solo Bus EMT")

        for cand in all_pool:
            if len(selected) >= 3:
                break
            if cand["signature"] in used_sigs:
                continue
            cand_main = next((l["line"] for l in cand["legs"] if l["type"] == "bus"), None)
            existing_mains = {next((l["line"] for l in s["legs"] if l["type"] == "bus"), None) for s in selected}
            if cand_main not in existing_mains or len(selected) < 2:
                _add_option(cand, "Otra directa" if cand["transfers"] == 0 else "Alternativa combinada")

        compute_ms = round((time.perf_counter() - t0) * 1000, 1)
        sae_ok_count = sum(1 for k, r in live_results.items() if not k.startswith("FGV_") and r.ok)
        fgv_ok_count = sum(1 for k, r in live_results.items() if k.startswith("FGV_") and r.ok)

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
                "sae_stops_queried": len(sae_stops),
                "sae_stops_ok": sae_ok_count,
                "fgv_stations_queried": len(fgv_codes),
                "fgv_stations_ok": fgv_ok_count,
                "traffic_updated_at": self.traffic.last_updated,
                "traffic_summary": self.traffic.summary,
                "timestamp": query_dt.isoformat(),
            },
        }
