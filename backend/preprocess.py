"""Phase 2: Geospatial Preprocessing Pipeline for EMT València.

Downloads (or loads cached):
1. Static GTFS feed from Open Data València (resolved dynamically via CKAN API)
2. Real-time traffic segments geometry (MapServer layer 192)
3. Official municipal bus lanes (MapServer layer 241 segregated & layer 242 standard)

Builds a compact, RAM-ready network graph (`data/network_graph.pkl`) containing:
- Stops (1,149) and routes (50)
- Deduplicated service patterns (route + ordered stop sequence) with:
  - Median inter-stop travel times
  - Departure timetables by day type (weekday/saturday/sunday) for GTFS fallback
    and theoretical frequency (lambda) estimation
- Stop-to-stop polyline segments sliced cleanly from shapes.txt using shape_dist_traveled
- Geospatial mapping from each bus segment to intersecting municipal traffic `idtramo`s
  and official bus-lane coverage (segregated / standard / none) via Shapely STRtree
- Precomputed walking transfer edges (<= 250 m) between stops
"""

import csv
import io
import json
import math
import pickle
import statistics
import time
import zipfile
from collections import defaultdict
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


def download_datasets(force: bool = False) -> Tuple[Path, dict, dict]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with create_sync_client(timeout=45.0) as client:
        # 1. GTFS ZIP
        if force or not GTFS_ZIP_PATH.exists():
            print("[1/3] Resolving latest GTFS URL from Open Data València CKAN...")
            pkg_resp = client.get(CKAN_GTFS_PACKAGE_URL)
            pkg_resp.raise_for_status()
            resources = pkg_resp.json()["result"]["resources"]
            zip_url = next(
                (r["url"] for r in resources if r.get("format", "").upper() == "ZIP" or r.get("url", "").endswith(".zip")),
                None,
            )
            if not zip_url:
                raise RuntimeError("Could not find ZIP resource in CKAN google-transit package")
            print(f"      Downloading GTFS from {zip_url} ...")
            zresp = client.get(zip_url)
            zresp.raise_for_status()
            GTFS_ZIP_PATH.write_bytes(zresp.content)
            print(f"      Saved {len(zresp.content):,} bytes -> {GTFS_ZIP_PATH}")
        else:
            print(f"[1/3] Using cached GTFS: {GTFS_ZIP_PATH}")

        # 2. Traffic GeoJSON
        print("[2/3] Downloading municipal real-time traffic geometry (MapServer/192)...")
        tresp = client.get(TRAFFIC_GEOJSON_URL)
        tresp.raise_for_status()
        traffic_gj = tresp.json()
        TRAFFIC_SNAPSHOT_PATH.write_text(json.dumps(traffic_gj), encoding="utf-8")
        print(f"      Loaded {len(traffic_gj.get('features', []))} traffic segments")

        # 3. Bus Lanes GeoJSON (241 segregated + 242 standard)
        if force or not BUS_LANES_PATH.exists():
            print("[3/3] Downloading official municipal bus lanes (MapServer/241 & 242)...")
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
            print(f"[3/3] Using cached bus lanes: {BUS_LANES_PATH}")

    return GTFS_ZIP_PATH, traffic_gj, bus_lanes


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

    # Thin dense points (>25 points) while keeping endpoints for lightweight GeoJSON responses
    if len(coords) > 24:
        step = max(1, len(coords) // 20)
        thinned = coords[::step]
        if thinned[-1] != coords[-1]:
            thinned.append(coords[-1])
        coords = thinned
    return coords


def build_network_graph(force_download: bool = False) -> dict:
    t0 = time.time()
    gtfs_path, traffic_gj, bus_lanes = download_datasets(force=force_download)

    print("\nParsing GTFS archive...")
    zf = zipfile.ZipFile(gtfs_path)

    # 1. Feed info
    feed_info = {}
    if "feed_info.txt" in zf.namelist():
        with zf.open("feed_info.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                feed_info = dict(row)
                break

    # 2. Routes
    routes = {}
    with zf.open("routes.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            color = (r.get("route_color") or "E30613").strip().lstrip("#")
            routes[r["route_id"].strip()] = {
                "route_id": r["route_id"].strip(),
                "short_name": r["route_short_name"].strip(),
                "long_name": r["route_long_name"].strip(),
                "color": f"#{color}" if color else "#E30613",
            }

    # 3. Stops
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
            }

    # 4. Calendar -> map service_id to day types {"weekday", "saturday", "sunday"}
    service_day_types: Dict[str, set] = defaultdict(set)
    with zf.open("calendar.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
            sid = r["service_id"].strip()
            if any(r.get(d) == "1" for d in ("monday", "tuesday", "wednesday", "thursday", "friday")):
                service_day_types[sid].add("weekday")
            if r.get("saturday") == "1":
                service_day_types[sid].add("saturday")
            if r.get("sunday") == "1":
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
    print("Grouping 619k+ stop_times into deduplicated service patterns...")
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

    # Deduplicate into patterns keyed by (route_id, tuple(stop_ids))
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

        # Sample segment durations (cap samples per segment for speed)
        if len(acc["seg_durations"][0]) < 40:
            for i in range(len(seq_list) - 1):
                dt_s = max(15, seq_list[i + 1][2] - seq_list[i][2])
                acc["seg_durations"][i].append(dt_s)

    print(f"Identified {len(pattern_acc)} unique route patterns across {len(routes)} lines.")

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
            traffic_geoms.append(line.buffer(22.0))  # 22m street corridor buffer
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

    # 9. Build deduplicated stop-to-stop segments with geospatial traffic & bus-lane mapping
    print("Mapping shapes.txt segments to traffic tramos & official bus lanes...")
    segments = {}  # seg_key -> segment dict
    patterns = []
    stop_to_patterns: Dict[str, List[Tuple[int, int]]] = defaultdict(list)  # stop_id -> [(pattern_idx, stop_pos)]

    mapped_traffic_segs = 0
    segregated_bus_segs = 0
    standard_bus_segs = 0

    for pidx, (pkey, acc) in enumerate(pattern_acc.items()):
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

            # Reuse segment geometry if same (u, v, shape_id) already built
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

                # Traffic intersection
                tramo_weights: Dict[int, float] = defaultdict(float)
                if traffic_tree is not None:
                    cand_idxs = traffic_tree.query(seg_line)
                    for ci in cand_idxs:
                        inter = seg_line.intersection(traffic_geoms[ci])
                        if not inter.is_empty and inter.length > 5.0:
                            tramo_weights[traffic_ids[ci]] += inter.length / seg_len

                if tramo_weights:
                    mapped_traffic_segs += 1
                    # Normalize weights capped at 1.0
                    total_w = sum(tramo_weights.values())
                    if total_w > 1.0:
                        tramo_list = [(tid, round(w / total_w, 3)) for tid, w in tramo_weights.items()]
                    else:
                        tramo_list = [(tid, round(w, 3)) for tid, w in tramo_weights.items()]
                else:
                    tramo_list = []

                # Bus lane coverage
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
                "route_id": acc["route_id"],
                "route_short_name": route["short_name"],
                "route_long_name": route["long_name"],
                "route_color": route["color"],
                "headsign": acc["headsign"] or route["long_name"],
                "stop_ids": stop_ids,
                "stop_index": {sid: pos for pos, sid in enumerate(stop_ids)},
                "segment_ids": seg_ids,
                "base_seg_times_s": base_seg_times,
                "cum_times_s": cum_times,
                "departures": {
                    dt: sorted(times) for dt, times in acc["departures"].items()
                },
            }
        )
        for pos, sid in enumerate(stop_ids):
            stop_to_patterns[sid].append((pidx, pos))

    # 10. Precompute walking transfers (<= 250 m) between stops
    print(f"Computing walking transfer graph (<= {MAX_TRANSFER_WALK_M:.0f}m)...")
    stop_id_list = list(stops.keys())
    stop_pts = [Point(to_xy(stops[s]["lon"], stops[s]["lat"])) for s in stop_id_list]
    stop_tree = STRtree(stop_pts)
    transfers: Dict[str, List[Tuple[str, float, float]]] = defaultdict(list)
    transfer_count = 0
    for idx, sid in enumerate(stop_id_list):
        buf = stop_pts[idx].buffer(MAX_TRANSFER_WALK_M)
        for cand_idx in stop_tree.query(buf):
            if cand_idx == idx:
                continue
            other_id = stop_id_list[cand_idx]
            dist_m = haversine_m(
                stops[sid]["lat"], stops[sid]["lon"],
                stops[other_id]["lat"], stops[other_id]["lon"],
            )
            if dist_m <= MAX_TRANSFER_WALK_M:
                # Street-network factor 1.25x over straight-line distance
                walk_m = round(dist_m * 1.25, 1)
                walk_min = round(walk_m / (WALK_SPEED_MPS * 60.0), 2)
                transfers[sid].append((other_id, walk_m, walk_min))
                transfer_count += 1

    # Also compute stop "hub score" (number of distinct lines serving the stop)
    stop_lines: Dict[str, set] = defaultdict(set)
    for p in patterns:
        for sid in p["stop_ids"]:
            stop_lines[sid].add(p["route_short_name"])
    for sid, s in stops.items():
        s["lines"] = sorted(stop_lines.get(sid, set()))
        s["hub_score"] = len(s["lines"])

    graph = {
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
    print(f"\nDONE in {elapsed:.2f}s! Graph saved to {GRAPH_PATH} ({GRAPH_PATH.stat().st_size / 1024 / 1024:.2f} MB)")
    print(f"  Stops: {len(stops):,} | Routes: {len(routes)} | Patterns: {len(patterns)}")
    print(f"  Segments: {len(segments):,} (mapped to traffic: {mapped_traffic_segs:,}, "
          f"segregated bus lane: {segregated_bus_segs}, standard bus lane: {standard_bus_segs})")
    print(f"  Walking transfer links: {transfer_count:,}")
    return graph


if __name__ == "__main__":
    if GRAPH_PATH.exists():
        print(f"Preprocessed graph already exists at {GRAPH_PATH} ({GRAPH_PATH.stat().st_size / 1024 / 1024:.2f} MB). Skipping rebuild.")
    else:
        build_network_graph(force_download=False)
