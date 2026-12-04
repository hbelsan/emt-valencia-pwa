"""Real-time / Next Departures Provider for Metrovalencia (FGV — Metro & Tram).

Uses the official Ayuntamiento de València Geoportal endpoint:
`https://geoportal.valencia.es/geoportal-services/api/v1/salidas-metro.html?estacion={code}&lang=es`

Includes per-station TTL cache (45s), request deduplication, bounded concurrency,
and graceful fallback to the static FGV GTFS schedule.
"""

import asyncio
from datetime import datetime
import re
import time
from typing import Dict, List, Optional

import httpx

from backend.config import (
    FGV_CACHE_TTL_SECONDS,
    FGV_SALIDAS_URL,
    SAE_MAX_CONCURRENCY,
    SAE_TIMEOUT_SECONDS,
)
from backend.http_utils import create_async_client
from backend.providers.realtime import BusArrival, StopRealtimeResult

# Matches entries like:
# <span>3 - Machado - Aeroport</span>, <span>Destino</span> <b>Aeroport</b> - <span>05:01:00</span>
_ROW_RE = re.compile(
    r"<span>\s*(\d{1,2})\s*-\s*([^<]+)</span>,\s*<span>[^<]*</span>\s*<b>([^<]+)</b>\s*-\s*<span>(\d{2}:\d{2}:\d{2})</span>",
    re.IGNORECASE,
)


def parse_fgv_salidas_html(html_text: str, now_dt: datetime) -> List[BusArrival]:
    now_min = now_dt.hour * 60 + now_dt.minute + now_dt.second / 60.0
    arrivals: List[BusArrival] = []

    for m in _ROW_RE.finditer(html_text):
        line = m.group(1).strip()
        destino = m.group(3).strip()
        hhmmss = m.group(4).strip()
        parts = hhmmss.split(":")
        dep_min = int(parts[0]) * 60 + int(parts[1]) + int(parts[2]) / 60.0
        diff = dep_min - now_min
        if diff < -720:  # crossed midnight
            diff += 1440
        if -0.5 <= diff <= 90.0:
            wait = max(0.5, round(diff, 1))
            label = "Próximo" if wait <= 1.0 else f"{int(round(wait))} min ({hhmmss[:5]})"
            arrivals.append(
                BusArrival(
                    line=line.upper(),
                    destination=destino,
                    wait_min=wait,
                    raw_text=label,
                    source="fgv_live",
                )
            )

    arrivals.sort(key=lambda a: a.wait_min)
    return arrivals


class FgvGeoportalRealtimeProvider:
    def __init__(
        self,
        cache_ttl: float = FGV_CACHE_TTL_SECONDS,
        timeout: float = SAE_TIMEOUT_SECONDS,
        max_concurrency: int = SAE_MAX_CONCURRENCY,
    ) -> None:
        self._cache_ttl = cache_ttl
        self._client: httpx.AsyncClient = create_async_client(timeout=timeout)
        self._sem = asyncio.Semaphore(max_concurrency)
        self._cache: Dict[str, StopRealtimeResult] = {}
        self._inflight: Dict[str, asyncio.Future] = {}
        self.stats = {"hits": 0, "misses": 0, "errors": 0}

    async def get_station_departures(self, fgv_code: str, now_dt: datetime) -> StopRealtimeResult:
        now = time.monotonic()
        cached = self._cache.get(fgv_code)
        if cached is not None and (now - cached.fetched_at) < self._cache_ttl:
            self.stats["hits"] += 1
            return StopRealtimeResult(
                stop_id=f"FGV_{fgv_code}",
                arrivals=cached.arrivals,
                fetched_at=cached.fetched_at,
                from_cache=True,
                ok=cached.ok,
                error=cached.error,
            )

        if fgv_code in self._inflight:
            return await self._inflight[fgv_code]

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._inflight[fgv_code] = fut
        self.stats["misses"] += 1

        try:
            async with self._sem:
                resp = await self._client.get(
                    FGV_SALIDAS_URL,
                    params={"estacion": fgv_code, "lang": "es"},
                )
                resp.raise_for_status()
                arrivals = parse_fgv_salidas_html(resp.text, now_dt)
                res = StopRealtimeResult(
                    stop_id=f"FGV_{fgv_code}",
                    arrivals=arrivals,
                    fetched_at=time.monotonic(),
                    from_cache=False,
                    ok=True,
                    error=None,
                )
            self._cache[fgv_code] = res
            if not fut.done():
                fut.set_result(res)
            return res
        except Exception as exc:
            self.stats["errors"] += 1
            fallback = StopRealtimeResult(
                stop_id=f"FGV_{fgv_code}",
                arrivals=[],
                fetched_at=time.monotonic(),
                from_cache=False,
                ok=False,
                error=str(exc),
            )
            if not fut.done():
                fut.set_result(fallback)
            return fallback
        finally:
            self._inflight.pop(fgv_code, None)

    async def get_stations_departures(
        self, fgv_codes: List[str], now_dt: datetime
    ) -> Dict[str, StopRealtimeResult]:
        unique_codes = list(dict.fromkeys(fgv_codes))
        tasks = [self.get_station_departures(code, now_dt) for code in unique_codes]
        results = await asyncio.gather(*tasks)
        return {r.stop_id: r for r in results}

    async def close(self) -> None:
        await self._client.aclose()
