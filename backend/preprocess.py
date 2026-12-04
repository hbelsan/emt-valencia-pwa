"""Multimodal Geospatial Preprocessing Pipeline (EMT València + Metrovalencia FGV).

Downloads (or loads cached):
1. Static GTFS feed of EMT València (resolved dynamically via Open Data València CKAN)
2. Static GTFS feed of Metrovalencia / FGV (Metro L1-L3, L5, L7, L9 & Tram L4, L6, L8, L10)
3. Real-time municipal traffic geometry (MapServer layer 192)
4. Official municipal bus lanes (MapServer layer 241 segregated & layer 242 standard)

Builds a unified, RAM-ready multimodal network graph (`data/network_graph.pkl`):
- EMT Bus stops (1,149) + FGV Metro/Tram stations (144)
- Deduplicated service patterns for Bus, Metro, and Tram with median travel times
  and day-type departure timetables (weekday / saturday / sunday)
- Stop-to-stop geometry segments mapped to municipal traffic tramos & official bus lanes
  (rail/tram segments are marked `rail` and exempt from road traffic penalties)
- Multimodal walking transfer graph (<= 300 m) connecting EMT <-> EMT, EMT <-> Metro/Tram,
  and Metro <-> Tram
"""

import csv
import io
import json
import math
import pickle
import statistics
import time
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from shapely.geometry import LineString, MultiLineString, Point, shape as shp_shape
from shapely.strtree import STRtree

from backend.config import (
    BUS_LANE_SEGREGATED_URL,
    BUS_LANE_STANDARD_URL,
    BUS_LANES_PATH,
    CKAN_GTFS_PACKAGE_URL,
    DATA_DIR,
    FGV_GTFS_URL,
    FGV_GTFS_ZIP_PATH,
    FGV_LINE_COLORS,
    FGV_TRAM_LINES,
    GRAPH_PATH,
    GTFS_ZIP_PATH,
    MAX_TRANSFER_WALK_M,
    TRAFFIC_GEOJSON_URL,
    TRAFFIC_SNAPSHOT_PATH,
    WALK_SPEED_MPS,
)
from backend.http_utils import create_sync_client

# Local equirectangular projection around València center for fast meter-accurate geometry ops
REF_LAT = 39.4699
REF_LON = -0.3763
M_PER_DEG_LAT = 111132.92
M_PER_DEG_LON = 111412.84 * math.cos(math.radians(REF_LAT))


def to_xy(lon: float, lat: float) -> Tuple[float, float]:
    return ((lon - REF_LON) * M_PER_DEG_LON, (lat - REF_LAT) * M_PER_DEG_LAT)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def parse_gtfs_time(t_str: str) -> int:
    parts = t_str.strip().split(":")
    return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])


def download_datasets(force: bool = False) -> Tuple[Path, Optional[Path], dict, dict]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with create_sync_client(timeout=45.0) as client:
        # 1. EMT GTFS ZIP
        if force or not GTFS_ZIP_PATH.exists():
            print("[1/4] Resolving latest EMT GTFS URL from Open Data València CKAN...")
            pkg_resp = client.get(CKAN_GTFS_PACKAGE_URL)
            pkg_resp.raise_for_status()
            resources = pkg_resp.json()["result"]["resources"]
            zip_url = next(
                (r["url"] for r in resources if r.get("format", "").upper() == "ZIP" or r.get("url", "").endswith(".zip")),
                None,
            )
            if not zip_url:
                raise RuntimeError("Could not find ZIP resource in CKAN google-transit package")
            print(f"      Downloading EMT GTFS from {zip_url} ...")
            zresp = client.get(zip_url)
            zresp.raise_for_status()
            GTFS_ZIP_PATH.write_bytes(zresp.content)
            print(f"      Saved {len(zresp.content):,} bytes -> {GTFS_ZIP_PATH}")
        else:
            print(f"[1/4] Using cached EMT GTFS: {GTFS_ZIP_PATH}")

        # 2. FGV Metrovalencia GTFS ZIP
        fgv_path: Optional[Path] = FGV_GTFS_ZIP_PATH
        if force or not FGV_GTFS_ZIP_PATH.exists():
            print("[2/4] Downloading Metrovalencia (FGV) GTFS feed...")
            try:
                fresp = client.get(FGV_GTFS_URL)
                fresp.raise_for_status()
                FGV_GTFS_ZIP_PATH.write_bytes(fresp.content)
                print(f"      Saved {len(fresp.content):,} bytes -> {FGV_GTFS_ZIP_PATH}")
            except Exception as exc:
                print(f"      WARNING: Could not download FGV GTFS ({exc}); continuing with EMT only.")
                fgv_path = None
        else:
            print(f"[2/4] Using cached FGV GTFS: {FGV_GTFS_ZIP_PATH}")

        # 3. Traffic GeoJSON
        print("[3/4] Downloading municipal real-time traffic geometry (MapServer/192)...")
        tresp = client.get(TRAFFIC_GEOJSON_URL)
        tresp.raise_for_status()
        traffic_gj = tresp.json()
        TRAFFIC_SNAPSHOT_PATH.write_text(json.dumps(traffic_gj), encoding="utf-8")
        print(f"      Loaded {len(traffic_gj.get('features', []))} traffic segments")

        # 4. Bus Lanes GeoJSON (241 segregated + 242 standard)
        if force or not BUS_LANES_PATH.exists():
            print("[4/4] Downloading official municipal bus lanes (MapServer/241 & 242)...")
            seg_resp = client.get(BUS_LANE_SEGREGATED_URL)
            seg_resp.raise_for_status()
            std_resp = client.get(BUS_LANE_STANDARD_URL)
            std_resp.raise_for_status()
            bus_lanes = {
                "segregated": seg_resp.json().get("features", []),
                "standard": std_resp.json().get("features", []),
            }
            BUS_LANES_PATH.write_text(json.dumps(bus_lanes), encoding="utf-8")
            print(
                f"      Loaded {len(bus_lanes['segregated'])} segregated + "
                f"{len(bus_lanes['standard'])} standard bus lane features"
            )
        else:
            bus_lanes = json.loads(BUS_LANES_PATH.read_text(encoding="utf-8"))
            print(f"[4/4] Using cached bus lanes: {BUS_LANES_PATH}")

    return GTFS_ZIP_PATH, fgv_path, traffic_gj, bus_lanes


def geom_to_xy_lines(geom_dict: dict) -> List[LineString]:
    if not geom_dict:
        return []
    g = shp_shape(geom_dict)
    lines = []
    if isinstance(g, LineString):
        pts = [to_xy(lon, lat) for lon, lat in g.coords]
        if len(pts) >= 2:
            lines.append(LineString(pts))
    elif isinstance(g, MultiLineString):
        for sub in g.geoms:
            pts = [to_xy(lon, lat) for lon, lat in sub.coords]
            if len(pts) >= 2:
                lines.append(LineString(pts))
    return lines


def slice_shape_segment(
    shape_pts: List[Tuple[float, float, float]],
    d_start: float,
    d_end: float,
    fallback_from: Tuple[float, float],
    fallback_to: Tuple[float, float],
) -> List[List[float]]:
    """Extract [[lat, lon], ...] along a shape between d_start and d_end."""
    if not shape_pts or d_end <= d_start:
        return [[fallback_from[0], fallback_from[1]], [fallback_to[0], fallback_to[1]]]

    coords = []
    for lat, lon, dist in shape_pts:
        if d_start - 15.0 <= dist <= d_end + 15.0:
            coords.append([round(lat, 6), round(lon, 6)])

    if len(coords) < 2:
        return [[fallback_from[0], fallback_from[1]], [fallback_to[0], fallback_to[1]]]

    if len(coords) > 24:
        step = max(1, len(coords) // 20)
        thinned = coords[::step]
        if thinned[-1] != coords[-1]:
            thinned.append(coords[-1])
        coords = thinned
    return coords


def _parse_fgv_gtfs(
    fgv_path: Path,
    stops: dict,
    routes: dict,
    patterns: list,
    segments: dict,
    stop_to_patterns: Dict[str, List[Tuple[int, int]]],
) -> Tuple[int, int]:
    """Ingest Metrovalencia (FGV) GTFS into the unified multimodal graph."""
    print("\nParsing Metrovalencia (FGV) GTFS archive...")
    zf = zipfile.ZipFile(fgv_path)

    # 1. Routes (group route_ids to canonical line 1..10)
    fgv_route_meta = {}
    with zf.open("routes.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            rid = r["route_id"].strip()
            line = r["route_short_name"].strip()
            mode = "tram" if line in FGV_TRAM_LINES else "metro"
            color = FGV_LINE_COLORS.get(line, "#" + (r.get("route_color") or "2563EB").strip().lstrip("#"))
            fgv_route_meta[rid] = {
                "route_id": f"FGV_{line}",
                "short_name": line,
                "long_name": r["route_long_name"].strip(),
                "mode": mode,
                "color": color,
            }
            if f"FGV_{line}" not in routes:
                routes[f"FGV_{line}"] = {
                    "route_id": f"FGV_{line}",
                    "short_name": line,
                    "long_name": f"{'Tranvía' if mode == 'tram' else 'Metro'} L{line}",
                    "color": color,
                    "agency": "FGV",
                    "mode": mode,
                }

    # 2. Stops (144 stations prefixed with FGV_)
    fgv_stop_count = 0
    with zf.open("stops.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            raw_sid = r["stop_id"].strip()
            sid = f"FGV_{raw_sid}"
            stops[sid] = {
                "stop_id": sid,
                "fgv_code": raw_sid,
                "code": raw_sid,
                "name": r["stop_name"].strip(),
                "desc": "Metrovalencia",
                "lat": float(r["stop_lat"]),
                "lon": float(r["stop_lon"]),
                "agency": "FGV",
                "mode": "metro",  # refined below once lines are known
            }
            fgv_stop_count += 1

    # 3. Map service_ids to day types from calendar_dates.txt (FGV activates via exception_type=1)
    svc_day_hits: Dict[str, Counter] = defaultdict(Counter)
    if "calendar_dates.txt" in zf.namelist():
        with zf.open("calendar_dates.txt") as f:
            for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                if r.get("exception_type", "").strip() != "1":
                    continue
                svc_id = r["service_id"].strip()
                d_str = r["date"].strip()
                try:
                    wd = datetime.strptime(d_str, "%Y%m%d").weekday()
                except ValueError:
                    continue
                dt = "saturday" if wd == 5 else ("sunday" if wd == 6 else "weekday")
                svc_day_hits[svc_id][dt] += 1

    # 4. Trips
    trips = {}
    svc_trip_counts: Counter = Counter()
    with zf.open("trips.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            rid = r["route_id"].strip()
            if rid not in fgv_route_meta:
                continue
            sid = r["service_id"].strip()
            tid = r["trip_id"].strip()
            trips[tid] = {
                "meta": fgv_route_meta[rid],
                "service_id": sid,
                "headsign": (r.get("trip_headsign") or "").strip(),
            }
            svc_trip_counts[sid] += 1

    # Pick the single most representative service_id per day type (avoids duplicating schedules across holiday variants)
    best_svc_by_day: Dict[str, Optional[str]] = {"weekday": None, "saturday": None, "sunday": None}
    for dt in ("weekday", "saturday", "sunday"):
        cands = [
            (svc_trip_counts[svc_id], svc_day_hits[svc_id][dt], svc_id)
            for svc_id, counts in svc_day_hits.items()
            if counts[dt] > 0 and svc_trip_counts[svc_id] > 0
        ]
        if cands:
            cands.sort(reverse=True)
            best_svc_by_day[dt] = cands[0][2]
    print(f"  FGV representative service_ids: {best_svc_by_day}")

    active_svc_to_days: Dict[str, List[str]] = defaultdict(list)
    for dt, svc_id in best_svc_by_day.items():
        if svc_id:
            active_svc_to_days[svc_id].append(dt)

    # 5. Stop times (only for representative service_ids)
    trip_stops: Dict[str, List[Tuple[int, str, int]]] = defaultdict(list)
    with zf.open("stop_times.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            tid = r["trip_id"].strip()
            tinfo = trips.get(tid)
            if not tinfo or tinfo["service_id"] not in active_svc_to_days:
                continue
            raw_stop = r["stop_id"].strip()
            sid = f"FGV_{raw_stop}"
            if sid not in stops:
                continue
            trip_stops[tid].append((int(r["stop_sequence"]), sid, parse_gtfs_time(r["departure_time"])))

    # 6. Deduplicate into patterns keyed by (line_short_name, stop_tuple)
    pat_acc = {}
    for tid, seq_list in trip_stops.items():
        if len(seq_list) < 2:
            continue
        seq_list.sort(key=lambda x: x[0])
        tinfo = trips[tid]
        rmeta = tinfo["meta"]
        stop_tuple = tuple(x[1] for x in seq_list)
        pkey = (rmeta["short_name"], stop_tuple)

        if pkey not in pat_acc:
            pat_acc[pkey] = {
                "meta": rmeta,
                "headsign": tinfo["headsign"] or stops[stop_tuple[-1]]["name"],
                "stop_ids": list(stop_tuple),
                "seg_durations": [[] for _ in range(len(stop_tuple) - 1)],
                "departures": {"weekday": set(), "saturday": set(), "sunday": set()},
            }

        acc = pat_acc[pkey]
        start_t = seq_list[0][2]
        for dt in active_svc_to_days[tinfo["service_id"]]:
            acc["departures"][dt].add(start_t)

        if len(acc["seg_durations"][0]) < 30:
            for i in range(len(seq_list) - 1):
                dt_s = max(45, seq_list[i + 1][2] - seq_list[i][2])
                acc["seg_durations"][i].append(dt_s)

    # 7. Append FGV patterns & rail segments to unified graph
    fgv_patterns_added = 0
    stop_modes: Dict[str, set] = defaultdict(set)
    for _pkey, acc in pat_acc.items():
        rmeta = acc["meta"]
        stop_ids = acc["stop_ids"]
        seg_ids = []
        base_seg_times = []
        cum_times = [0]

        for i in range(len(stop_ids) - 1):
            u, v = stop_ids[i], stop_ids[i + 1]
            dur_s = int(round(statistics.median(acc["seg_durations"][i]))) if acc["seg_durations"][i] else 120
            base_seg_times.append(dur_s)
            cum_times.append(cum_times[-1] + dur_s)

            seg_key = f"FGV_{u}_{v}"
            if seg_key not in segments:
                su, sv = stops[u], stops[v]
                seg_len = max(1.0, haversine_m(su["lat"], su["lon"], sv["lat"], sv["lon"]))
                segments[seg_key] = {
                    "from_stop": u,
                    "to_stop": v,
                    "coords": [[round(su["lat"], 6), round(su["lon"], 6)], [round(sv["lat"], 6), round(sv["lon"], 6)]],
                    "length_m": round(seg_len, 1),
                    "traffic_tramos": [],  # Rail/Tram dedicated right-of-way
                    "bus_lane_type": "rail",
                    "bus_lane_ratio": 1.0,
                }
            seg_ids.append(seg_key)

        pidx = len(patterns)
        patterns.append(
            {
                "pattern_id": pidx,
                "agency": "FGV",
                "mode": rmeta["mode"],
                "route_id": rmeta["route_id"],
                "route_short_name": rmeta["short_name"],
                "route_long_name": rmeta["long_name"],
                "route_color": rmeta["color"],
                "headsign": acc["headsign"],
                "stop_ids": stop_ids,
                "stop_index": {sid: pos for pos, sid in enumerate(stop_ids)},
                "segment_ids": seg_ids,
                "base_seg_times_s": base_seg_times,
                "cum_times_s": cum_times,
                "departures": {dt: sorted(times) for dt, times in acc["departures"].items()},
            }
        )
        for pos, sid in enumerate(stop_ids):
            stop_to_patterns[sid].append((pidx, pos))
            stop_modes[sid].add(rmeta["mode"])
        fgv_patterns_added += 1

    # Refine station mode ("metro", "tram", or "metro_tram" for interchanges like Benimaclet)
    for sid, modes in stop_modes.items():
        if modes == {"tram"}:
            stops[sid]["mode"] = "tram"
        elif modes == {"metro"}:
            stops[sid]["mode"] = "metro"
        else:
            stops[sid]["mode"] = "metro_tram"

    print(f"  Added {fgv_stop_count} FGV stations and {fgv_patterns_added} Metro/Tram patterns.")
    return fgv_stop_count, fgv_patterns_added


def build_network_graph(force_download: bool = False) -> dict:
    t0 = time.time()
    gtfs_path, fgv_path, traffic_gj, bus_lanes = download_datasets(force=force_download)

    print("\nParsing EMT València GTFS archive...")
    zf = zipfile.ZipFile(gtfs_path)

    # 1. Feed info
    feed_info = {}
    if "feed_info.txt" in zf.namelist():
        with zf.open("feed_info.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                feed_info = dict(row)
                break

    # 2. Routes (EMT)
    routes = {}
    with zf.open("routes.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            color = (r.get("route_color") or "DC2626").strip().lstrip("#")
            routes[r["route_id"].strip()] = {
                "route_id": r["route_id"].strip(),
                "short_name": r["route_short_name"].strip(),
                "long_name": r["route_long_name"].strip(),
                "color": f"#{color}" if color else "#DC2626",
                "agency": "EMT",
                "mode": "bus",
            }

    # 3. Stops (EMT)
    stops = {}
    with zf.open("stops.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            sid = r["stop_id"].strip()
            stops[sid] = {
                "stop_id": sid,
                "code": (r.get("stop_code") or sid).strip(),
                "name": r["stop_name"].strip(),
                "desc": (r.get("stop_desc") or "").strip(),
                "lat": float(r["stop_lat"]),
                "lon": float(r["stop_lon"]),
                "agency": "EMT",
                "mode": "bus",
            }

    # 4. Calendar -> map service_id to day types
    service_day_types: Dict[str, set] = defaultdict(set)
    with zf.open("calendar.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            sid = r["service_id"].strip()
            if any(r.get(d, "").strip() == "1" for d in ("monday", "tuesday", "wednesday", "thursday", "friday")):
                service_day_types[sid].add("weekday")
            if r.get("saturday", "").strip() == "1":
                service_day_types[sid].add("saturday")
            if r.get("sunday", "").strip() == "1":
                service_day_types[sid].add("sunday")

    # 5. Trips
    trips = {}
    with zf.open("trips.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            trips[r["trip_id"].strip()] = {
                "route_id": r["route_id"].strip(),
                "service_id": r["service_id"].strip(),
                "headsign": (r.get("trip_headsign") or "").strip(),
                "shape_id": (r.get("shape_id") or "").strip(),
            }

    # 6. Shapes
    shapes: Dict[str, List[Tuple[int, float, float, float]]] = defaultdict(list)
    with zf.open("shapes.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            shapes[r["shape_id"].strip()].append(
                (
                    int(r["shape_pt_sequence"]),
                    float(r["shape_pt_lat"]),
                    float(r["shape_pt_lon"]),
                    float(r["shape_dist_traveled"] or 0.0),
                )
            )
    sorted_shapes: Dict[str, List[Tuple[float, float, float]]] = {}
    for sid, pts in shapes.items():
        pts.sort(key=lambda x: x[0])
        sorted_shapes[sid] = [(p[1], p[2], p[3]) for p in pts]

    # 7. Stop times -> group by trip_id
    print("Grouping EMT stop_times into deduplicated service patterns...")
    trip_stops: Dict[str, List[Tuple[int, str, int, float]]] = defaultdict(list)
    with zf.open("stop_times.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            tid = r["trip_id"].strip()
            if tid not in trips:
                continue
            trip_stops[tid].append(
                (
                    int(r["stop_sequence"]),
                    r["stop_id"].strip(),
                    parse_gtfs_time(r["departure_time"]),
                    float(r.get("shape_dist_traveled") or 0.0),
                )
            )

    pattern_acc = {}
    for tid, seq_list in trip_stops.items():
        if len(seq_list) < 2:
            continue
        seq_list.sort(key=lambda x: x[0])
        tmeta = trips[tid]
        route_id = tmeta["route_id"]
        stop_tuple = tuple(x[1] for x in seq_list)
        pkey = (route_id, stop_tuple)

        if pkey not in pattern_acc:
            pattern_acc[pkey] = {
                "route_id": route_id,
                "headsign": tmeta["headsign"],
                "shape_id": tmeta["shape_id"],
                "stop_ids": list(stop_tuple),
                "shape_dists": [x[3] for x in seq_list],
                "seg_durations": [[] for _ in range(len(stop_tuple) - 1)],
                "departures": {"weekday": set(), "saturday": set(), "sunday": set()},
            }

        acc = pattern_acc[pkey]
        start_time = seq_list[0][2]
        day_types = service_day_types.get(tmeta["service_id"], {"weekday"})
        for dt in day_types:
            acc["departures"][dt].add(start_time)

        if len(acc["seg_durations"][0]) < 40:
            for i in range(len(seq_list) - 1):
                dt_s = max(15, seq_list[i + 1][2] - seq_list[i][2])
                acc["seg_durations"][i].append(dt_s)

    print(f"Identified {len(pattern_acc)} unique EMT bus patterns across {len(routes)} lines.")

    # 8. Build spatial indices for Traffic (192) and Bus Lanes (241/242)
    print("Building Shapely STRtree spatial indices for traffic & bus lanes...")
    traffic_geoms = []
    traffic_ids = []
    traffic_meta = {}
    for feat in traffic_gj.get("features", []):
        props = feat.get("properties") or {}
        idtramo = props.get("idtramo")
        if idtramo is None:
            continue
        idtramo = int(idtramo)
        traffic_meta[idtramo] = {
            "idtramo": idtramo,
            "denominacion": props.get("denominacion") or f"Tramo {idtramo}",
            "estado": props.get("estado"),
        }
        for line in geom_to_xy_lines(feat.get("geometry")):
            traffic_geoms.append(line.buffer(22.0))
            traffic_ids.append(idtramo)
    traffic_tree = STRtree(traffic_geoms) if traffic_geoms else None

    seg_lane_geoms = []
    for feat in bus_lanes.get("segregated", []):
        for line in geom_to_xy_lines(feat.get("geometry")):
            seg_lane_geoms.append(line.buffer(16.0))
    seg_lane_tree = STRtree(seg_lane_geoms) if seg_lane_geoms else None

    std_lane_geoms = []
    for feat in bus_lanes.get("standard", []):
        for line in geom_to_xy_lines(feat.get("geometry")):
            std_lane_geoms.append(line.buffer(16.0))
    std_lane_tree = STRtree(std_lane_geoms) if std_lane_geoms else None

    # 9. Build EMT segments & patterns
    print("Mapping EMT shapes.txt segments to traffic tramos & official bus lanes...")
    segments = {}
    patterns = []
    stop_to_patterns: Dict[str, List[Tuple[int, int]]] = defaultdict(list)

    mapped_traffic_segs = 0
    segregated_bus_segs = 0
    standard_bus_segs = 0

    for pidx, (_pkey, acc) in enumerate(pattern_acc.items()):
        route = routes[acc["route_id"]]
        stop_ids = acc["stop_ids"]
        shape_pts = sorted_shapes.get(acc["shape_id"], [])
        shape_dists = acc["shape_dists"]

        seg_ids = []
        base_seg_times = []
        cum_times = [0]

        for i in range(len(stop_ids) - 1):
            u, v = stop_ids[i], stop_ids[i + 1]
            dur_s = int(round(statistics.median(acc["seg_durations"][i]))) if acc["seg_durations"][i] else 60
            base_seg_times.append(dur_s)
            cum_times.append(cum_times[-1] + dur_s)

            seg_key = f"{u}_{v}_{acc['shape_id']}"
            if seg_key not in segments:
                su, sv = stops[u], stops[v]
                coords = slice_shape_segment(
                    shape_pts,
                    shape_dists[i],
                    shape_dists[i + 1],
                    (su["lat"], su["lon"]),
                    (sv["lat"], sv["lon"]),
                )
                xy_pts = [to_xy(lon, lat) for lat, lon in coords]
                seg_line = LineString(xy_pts) if len(xy_pts) >= 2 else LineString([to_xy(su["lon"], su["lat"]), to_xy(sv["lon"], sv["lat"])])
                seg_len = max(1.0, seg_line.length)

                tramo_weights: Dict[int, float] = defaultdict(float)
                if traffic_tree is not None:
                    for ci in traffic_tree.query(seg_line):
                        inter = seg_line.intersection(traffic_geoms[ci])
                        if not inter.is_empty and inter.length > 5.0:
                            tramo_weights[traffic_ids[ci]] += inter.length / seg_len

                if tramo_weights:
                    mapped_traffic_segs += 1
                    total_w = sum(tramo_weights.values())
                    if total_w > 1.0:
                        tramo_list = [(tid, round(w / total_w, 3)) for tid, w in tramo_weights.items()]
                    else:
                        tramo_list = [(tid, round(w, 3)) for tid, w in tramo_weights.items()]
                else:
                    tramo_list = []

                seg_cov = 0.0
                if seg_lane_tree is not None:
                    for ci in seg_lane_tree.query(seg_line):
                        inter = seg_line.intersection(seg_lane_geoms[ci])
                        if not inter.is_empty:
                            seg_cov += inter.length / seg_len
                std_cov = 0.0
                if std_lane_tree is not None:
                    for ci in std_lane_tree.query(seg_line):
                        inter = seg_line.intersection(std_lane_geoms[ci])
                        if not inter.is_empty:
                            std_cov += inter.length / seg_len

                seg_cov = min(1.0, seg_cov)
                std_cov = min(1.0, std_cov)
                if seg_cov >= 0.30:
                    bus_lane_type = "segregated"
                    bus_lane_ratio = round(seg_cov, 2)
                    segregated_bus_segs += 1
                elif std_cov >= 0.30 or (seg_cov + std_cov) >= 0.35:
                    bus_lane_type = "standard"
                    bus_lane_ratio = round(min(1.0, seg_cov + std_cov), 2)
                    standard_bus_segs += 1
                else:
                    bus_lane_type = "none"
                    bus_lane_ratio = 0.0

                segments[seg_key] = {
                    "from_stop": u,
                    "to_stop": v,
                    "coords": coords,
                    "length_m": round(seg_len, 1),
                    "traffic_tramos": tramo_list,
                    "bus_lane_type": bus_lane_type,
                    "bus_lane_ratio": bus_lane_ratio,
                }
            seg_ids.append(seg_key)

        patterns.append(
            {
                "pattern_id": pidx,
                "agency": "EMT",
                "mode": "bus",
                "route_id": acc["route_id"],
                "route_short_name": route["short_name"],
                "route_long_name": route["long_name"],
                "route_color": "#DC2626",  # Clean EMT Signal Red
                "headsign": acc["headsign"] or route["long_name"],
                "stop_ids": stop_ids,
                "stop_index": {sid: pos for pos, sid in enumerate(stop_ids)},
                "segment_ids": seg_ids,
                "base_seg_times_s": base_seg_times,
                "cum_times_s": cum_times,
                "departures": {dt: sorted(times) for dt, times in acc["departures"].items()},
            }
        )
        for pos, sid in enumerate(stop_ids):
            stop_to_patterns[sid].append((pidx, pos))

    # 10. Ingest Metrovalencia (FGV) GTFS into the same unified graph!
    fgv_stops_n, fgv_pats_n = 0, 0
    if fgv_path and fgv_path.exists():
        fgv_stops_n, fgv_pats_n = _parse_fgv_gtfs(
            fgv_path, stops, routes, patterns, segments, stop_to_patterns
        )

    # 11. Precompute multimodal walking transfers (<= 300 m) across EMT + FGV
    print(f"\nComputing multimodal walking transfer graph (<= {MAX_TRANSFER_WALK_M:.0f}m)...")
    stop_id_list = list(stops.keys())
    stop_pts = [Point(to_xy(stops[s]["lon"], stops[s]["lat"])) for s in stop_id_list]
    stop_tree = STRtree(stop_pts)
    transfers: Dict[str, List[Tuple[str, float, float]]] = defaultdict(list)
    transfer_count = 0
    multimodal_transfers = 0

    for idx, sid in enumerate(stop_id_list):
        buf = stop_pts[idx].buffer(MAX_TRANSFER_WALK_M)
        s_ag = stops[sid]["agency"]
        for cand_idx in stop_tree.query(buf):
            if cand_idx == idx:
                continue
            other_id = stop_id_list[cand_idx]
            dist_m = haversine_m(
                stops[sid]["lat"], stops[sid]["lon"],
                stops[other_id]["lat"], stops[other_id]["lon"],
            )
            if dist_m <= MAX_TRANSFER_WALK_M:
                walk_m = round(dist_m * 1.25, 1)
                walk_min = round(walk_m / (WALK_SPEED_MPS * 60.0), 2)
                transfers[sid].append((other_id, walk_m, walk_min))
                transfer_count += 1
                if s_ag != stops[other_id]["agency"]:
                    multimodal_transfers += 1

    # Compute stop hub scores & lines served
    stop_lines: Dict[str, set] = defaultdict(set)
    for p in patterns:
        prefix = "M" if p["mode"] == "metro" else ("T" if p["mode"] == "tram" else "")
        lbl = f"{prefix}{p['route_short_name']}"
        for sid in p["stop_ids"]:
            stop_lines[sid].add(lbl)
    for sid, s in stops.items():
        s["lines"] = sorted(stop_lines.get(sid, set()))
        s["hub_score"] = len(s["lines"]) + (2 if s["agency"] == "FGV" else 0)

    graph = {
        "version": 2,
        "built_at": datetime.utcnow().isoformat() + "Z",
        "feed_info": feed_info,
        "stops": stops,
        "routes": routes,
        "patterns": patterns,
        "segments": segments,
        "stop_to_patterns": dict(stop_to_patterns),
        "transfers": dict(transfers),
        "traffic_meta": traffic_meta,
    }

    with open(GRAPH_PATH, "wb") as f:
        pickle.dump(graph, f, protocol=pickle.HIGHEST_PROTOCOL)

    elapsed = time.time() - t0
    print(f"\nDONE in {elapsed:.2f}s! Multimodal graph saved to {GRAPH_PATH} ({GRAPH_PATH.stat().st_size / 1024 / 1024:.2f} MB)")
    print(f"  Total stops/stations: {len(stops):,} (EMT: {len(stops)-fgv_stops_n:,} | FGV Metro/Tram: {fgv_stops_n})")
    print(f"  Total patterns: {len(patterns):,} (FGV: {fgv_pats_n}) | Segments: {len(segments):,}")
    print(f"  EMT traffic mapped: {mapped_traffic_segs:,} | Bus lanes: {segregated_bus_segs} seg + {standard_bus_segs} std")
    print(f"  Walking transfers: {transfer_count:,} (including {multimodal_transfers:,} EMT <-> Metro/Tram links)")
    return graph


if __name__ == "__main__":
    if GRAPH_PATH.exists():
        try:
            with open(GRAPH_PATH, "rb") as _f:
                _g = pickle.load(_f)
            if _g.get("version") == 2:
                print(f"Multimodal graph v2 already exists at {GRAPH_PATH} ({GRAPH_PATH.stat().st_size / 1024 / 1024:.2f} MB). Skipping rebuild.")
            else:
                build_network_graph(force_download=False)
        except Exception:
            build_network_graph(force_download=False)
    else:
        build_network_graph(force_download=False)
