"""Adapter layer for real-time bus arrival estimates (EMT València SAE).

Isolates all external real-time arrival fetching behind `RealtimeTransitProvider`.
If EMT adopts GTFS-RT or changes the geoportal endpoint in the future, only this
module needs to be updated.
"""

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
from datetime import datetime
import re
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

import httpx

from backend.config import (
    EMT_SAE_URL,
    SAE_CACHE_TTL_SECONDS,
    SAE_MAX_CONCURRENCY,
    SAE_TIMEOUT_SECONDS,
)
from backend.http_utils import create_async_client


@dataclass
class BusArrival:
    line: str
    destination: str
    wait_min: float
    raw_text: str
    source: str = "sae"  # "sae" | "gtfs"


@dataclass
class StopRealtimeResult:
    stop_id: str
    arrivals: List[BusArrival]
    fetched_at: float
    from_cache: bool = False
    ok: bool = True
    error: Optional[str] = None


class RealtimeTransitProvider(ABC):
    """Abstract interface for real-time transit arrival providers."""

    @abstractmethod
    async def get_stop_arrivals(self, stop_id: str) -> StopRealtimeResult:
        raise NotImplementedError

    @abstractmethod
    async def get_stops_arrivals(self, stop_ids: List[str]) -> Dict[str, StopRealtimeResult]:
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> None:
        raise NotImplementedError


def _parse_minutes(min_text: Optional[str], hora_text: Optional[str], now_dt: datetime) -> Optional[Tuple[float, str]]:
    if min_text:
        t = min_text.strip()
        low = t.lower()
        if low.startswith("pr") or "inmediat" in low or "llegando" in low:
            return (0.5, "Próximo")
        m = re.search(r"(\d+)", t)
        if m:
            val = float(int(m.group(1)))
            return (val, f"{int(val)} min")

    if hora_text:
        ht = hora_text.strip()
        m = re.match(r"^(\d{1,2}):(\d{2})$", ht)
        if m:
            hh, mm = int(m.group(1)), int(m.group(2))
            target_min = hh * 60 + mm
            now_min = now_dt.hour * 60 + now_dt.minute + now_dt.second / 60.0
            diff = target_min - now_min
            if diff < -720:  # crossed midnight
                diff += 1440
            if -1.0 <= diff <= 120.0:
                return (max(0.5, round(diff, 1)), ht)
    return None


def parse_sae_xml(xml_text: str, now_dt: Optional[datetime] = None) -> Tuple[List[BusArrival], Optional[str]]:
    if now_dt is None:
        now_dt = datetime.now()
    arrivals: List[BusArrival] = []
    root = ET.fromstring(xml_text.strip())
    if root.tag != "estimacion":
        return [], "Unexpected XML root tag"

    last_error = None
    for bus_el in root.findall(".//bus"):
        linea = (bus_el.findtext("linea") or "").strip()
        destino = (bus_el.findtext("destino") or "").strip()
        minutos = (bus_el.findtext("minutos") or "").strip()
        hora = (bus_el.findtext("horaLlegada") or "").strip()
        err = (bus_el.findtext("error") or "").strip()

        if err:
            last_error = err
            continue
        if not linea:
            continue

        # Normalize occasional latin-1/utf-8 quirks
        try:
            if "Ã" in destino:
                destino = destino.encode("latin-1").decode("utf-8")
        except Exception:
            pass

        parsed = _parse_minutes(minutos, hora, now_dt)
        if parsed is None:
            continue
        wait_min, raw_label = parsed
        arrivals.append(
            BusArrival(
                line=linea.upper(),
                destination=destino,
                wait_min=wait_min,
                raw_text=raw_label,
                source="sae",
            )
        )

    arrivals.sort(key=lambda a: a.wait_min)
    return arrivals, last_error


class EmtGeoportalSaeProvider(RealtimeTransitProvider):
    """EMT València SAE provider with per-stop TTL cache, request deduplication,
    bounded concurrency, and graceful error handling."""

    def __init__(
        self,
        cache_ttl: float = SAE_CACHE_TTL_SECONDS,
        timeout: float = SAE_TIMEOUT_SECONDS,
        max_concurrency: int = SAE_MAX_CONCURRENCY,
    ) -> None:
        self._cache_ttl = cache_ttl
        self._client: httpx.AsyncClient = create_async_client(timeout=timeout)
        self._sem = asyncio.Semaphore(max_concurrency)
        self._cache: Dict[str, StopRealtimeResult] = {}
        self._inflight: Dict[str, asyncio.Future] = {}
        self.stats = {"hits": 0, "misses": 0, "errors": 0}

    async def get_stop_arrivals(self, stop_id: str) -> StopRealtimeResult:
        now = time.monotonic()
        cached = self._cache.get(stop_id)
        if cached is not None and (now - cached.fetched_at) < self._cache_ttl:
            self.stats["hits"] += 1
            return StopRealtimeResult(
                stop_id=cached.stop_id,
                arrivals=cached.arrivals,
                fetched_at=cached.fetched_at,
                from_cache=True,
                ok=cached.ok,
                error=cached.error,
            )

        # Deduplicate concurrent requests for the same stop
        if stop_id in self._inflight:
            return await self._inflight[stop_id]

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._inflight[stop_id] = fut
        self.stats["misses"] += 1

        try:
            res = await self._fetch_stop(stop_id)
            self._cache[stop_id] = res
            if not fut.done():
                fut.set_result(res)
            return res
        except Exception as exc:
            self.stats["errors"] += 1
            fallback = StopRealtimeResult(
                stop_id=stop_id,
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
            self._inflight.pop(stop_id, None)

    async def _fetch_stop(self, stop_id: str) -> StopRealtimeResult:
        params = {
            "sec": "getSAE",
            "parada": stop_id,
            "adaptados": "false",
            "idioma": "es",
        }
        headers = {
            "Accept": "application/xml, text/xml, */*",
            "Referer": "https://geoportal.emtvalencia.es/visor?lang=es",
        }
        async with self._sem:
            resp = await self._client.get(EMT_SAE_URL, params=params, headers=headers)
            resp.raise_for_status()
            arrivals, xml_err = parse_sae_xml(resp.text)
            ok = True
            if not arrivals and xml_err and "SIN ESTIMACIONES" not in xml_err.upper():
                ok = False
            return StopRealtimeResult(
                stop_id=stop_id,
                arrivals=arrivals,
                fetched_at=time.monotonic(),
                from_cache=False,
                ok=ok,
                error=xml_err if not arrivals else None,
            )

    async def get_stops_arrivals(self, stop_ids: List[str]) -> Dict[str, StopRealtimeResult]:
        unique_ids = list(dict.fromkeys(stop_ids))
        tasks = [self.get_stop_arrivals(sid) for sid in unique_ids]
        results = await asyncio.gather(*tasks)
        return {r.stop_id: r for r in results}

    async def close(self) -> None:
        await self._client.aclose()
