"""Real-time Municipal Traffic Manager (Open Data València — MapServer/192).

Polls the municipal traffic GeoJSON every 3 minutes in a background task and
updates per-segment speed/delay multipliers across the in-memory transit graph,
attenuating congestion on official segregated and standard bus lanes.
"""

import asyncio
from datetime import datetime, timezone
import json
import logging
from typing import Dict, Optional, Tuple

from backend.config import (
    BUS_LANE_ATTENUATION,
    TRAFFIC_GEOJSON_URL,
    TRAFFIC_LABELS,
    TRAFFIC_MULTIPLIERS,
    TRAFFIC_REFRESH_SECONDS,
    TRAFFIC_SNAPSHOT_PATH,
)
from backend.http_utils import create_async_client

logger = logging.getLogger("emt.traffic")


class TrafficManager:
    def __init__(self, graph: dict) -> None:
        self.graph = graph
        self.tramo_states: Dict[int, Optional[int]] = {}
        self.tramo_names: Dict[int, str] = {}
        self.latest_geojson: Optional[dict] = None
        self.last_updated: Optional[str] = None
        self.summary: Dict[str, int] = {}
        # seg_key -> (effective_multiplier, worst_alert_dict_or_None)
        self.segment_factors: Dict[str, Tuple[float, Optional[dict]]] = {}
        self._task: Optional[asyncio.Task] = None
        self._client = create_async_client(timeout=20.0)

        # Load cached snapshot if available for instant startup
        if TRAFFIC_SNAPSHOT_PATH.exists():
            try:
                gj = json.loads(TRAFFIC_SNAPSHOT_PATH.read_text(encoding="utf-8"))
                self._apply_geojson(gj, source="cached_snapshot")
            except Exception as exc:
                logger.warning("Failed to load cached traffic snapshot: %s", exc)

    def _apply_geojson(self, gj: dict, source: str = "live") -> None:
        feats = gj.get("features", [])
        states: Dict[int, Optional[int]] = {}
        names: Dict[int, str] = {}
        counts = {"fluido": 0, "denso": 0, "congestionado": 0, "cortado": 0, "sin_datos": 0}

        for feat in feats:
            props = feat.get("properties") or {}
            tid = props.get("idtramo")
            if tid is None:
                continue
            tid = int(tid)
            est = props.get("estado")
            est_int = int(est) if est is not None else None
            states[tid] = est_int
            names[tid] = props.get("denominacion") or f"Tramo {tid}"

            if est_int in (0, 5):
                counts["fluido"] += 1
            elif est_int in (1, 6):
                counts["denso"] += 1
            elif est_int in (2, 7):
                counts["congestionado"] += 1
            elif est_int in (3, 8):
                counts["cortado"] += 1
            else:
                counts["sin_datos"] += 1

        self.tramo_states = states
        self.tramo_names = names
        self.latest_geojson = gj
        self.summary = counts
        self.last_updated = datetime.now(timezone.utc).isoformat()
        self._recompute_segment_factors()
        logger.info("Traffic updated (%s): %s", source, counts)

    def _recompute_segment_factors(self) -> None:
        factors: Dict[str, Tuple[float, Optional[dict]]] = {}
        for seg_key, seg in self.graph["segments"].items():
            tramos = seg.get("traffic_tramos") or []
            if not tramos:
                factors[seg_key] = (1.0, None)
                continue

            weighted_mult = 0.0
            total_w = 0.0
            worst_state = 0
            worst_mult = 1.0
            worst_tramo_name = None

            for tid, w in tramos:
                est = self.tramo_states.get(tid)
                mult = TRAFFIC_MULTIPLIERS.get(est, 1.0)
                weighted_mult += w * mult
                total_w += w
                if mult > worst_mult:
                    worst_mult = mult
                    worst_state = est if est is not None else 0
                    worst_tramo_name = self.tramo_names.get(tid, f"Tramo {tid}")

            # Uncovered portion of segment defaults to 1.0
            if total_w < 1.0:
                weighted_mult += (1.0 - total_w) * 1.0
            raw_alpha = max(1.0, weighted_mult)

            # Attenuate congestion if segment has official municipal bus lane
            lane_type = seg.get("bus_lane_type", "none")
            lane_ratio = seg.get("bus_lane_ratio", 0.0)
            att = BUS_LANE_ATTENUATION.get(lane_type, 0.0) * lane_ratio
            # Road closure (cortado: 3/8) is less attenuated than regular congestion
            if worst_state in (3, 8):
                att *= 0.35

            eff_alpha = 1.0 + (raw_alpha - 1.0) * (1.0 - att)

            alert = None
            if worst_state in (1, 2, 3, 6, 7, 8):
                alert = {
                    "estado": worst_state,
                    "label": TRAFFIC_LABELS.get(worst_state, "Incidencia"),
                    "street": worst_tramo_name,
                    "multiplier": round(eff_alpha, 2),
                    "bus_lane_mitigated": lane_type != "none",
                }

            factors[seg_key] = (round(eff_alpha, 3), alert)

        self.segment_factors = factors

    async def refresh_once(self) -> bool:
        try:
            resp = await self._client.get(TRAFFIC_GEOJSON_URL)
            resp.raise_for_status()
            gj = resp.json()
            if gj.get("features"):
                self._apply_geojson(gj, source="live")
                return True
        except Exception as exc:
            logger.warning("Failed to refresh live traffic: %s", exc)
        return False

    async def _loop(self) -> None:
        while True:
            await self.refresh_once()
            await asyncio.sleep(TRAFFIC_REFRESH_SECONDS)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self._client.aclose()

    def get_segment_factor(self, seg_key: str) -> Tuple[float, Optional[dict]]:
        return self.segment_factors.get(seg_key, (1.0, None))
