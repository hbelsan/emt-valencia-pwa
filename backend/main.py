"""FastAPI application for the València Multimodal Route Optimizer PWA.

Open direct access (no login/password gate), keeping crawler/bot privacy headers.
Unifies:
- EMT València Bus (live SAE + municipal real-time traffic + bus lanes)
- Metrovalencia FGV Metro & Tram (live Geoportal next departures + GTFS)
- Bilingual Castellano/Valencià & exact Catastro portal geocoding
- Live-updating Origin -> Destination favorites
"""

from contextlib import asynccontextmanager
from datetime import datetime
import logging
import pickle
import re
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.config import (
    DEFAULT_TRANSFER_PENALTY_MIN,
    FRONTEND_DIR,
    GRAPH_PATH,
)
from backend.db import (
    add_saved_route,
    delete_saved_route,
    init_db,
    list_saved_routes,
)
from backend.geocode import search_valencia_places
from backend.http_utils import create_async_client
from backend.preprocess import build_network_graph
from backend.providers.fgv_realtime import FgvGeoportalRealtimeProvider
from backend.providers.realtime import EmtGeoportalSaeProvider
from backend.providers.traffic import TrafficManager
from backend.router import EmtRouter, now_valencia

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("emt.api")

state = {}

BLOCKED_UA_SUBSTRINGS = (
    "gptbot",
    "chatgpt-user",
    "oai-searchbot",
    "claudebot",
    "claude-web",
    "anthropic-ai",
    "perplexitybot",
    "ccbot",
    "google-extended",
    "bytespider",
    "amazonbot",
    "meta-externalagent",
)


class FavoriteRouteIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    origin_name: str = Field(..., min_length=1, max_length=160)
    origin_lat: float = Field(..., ge=39.25, le=39.65)
    origin_lon: float = Field(..., ge=-0.55, le=-0.20)
    dest_name: str = Field(..., min_length=1, max_length=160)
    dest_lat: float = Field(..., ge=39.25, le=39.65)
    dest_lon: float = Field(..., ge=-0.55, le=-0.20)
    default_time: Optional[str] = Field(None, max_length=10)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    graph = None
    if GRAPH_PATH.exists():
        try:
            with open(GRAPH_PATH, "rb") as f:
                loaded = pickle.load(f)
            if loaded.get("version") == 2:
                graph = loaded
        except Exception as exc:
            logger.warning("Could not load cached graph (%s), rebuilding...", exc)

    if graph is None:
        logger.info("Building multimodal EMT + Metrovalencia network graph...")
        graph = build_network_graph(force_download=False)

    traffic = TrafficManager(graph)
    traffic.start()
    realtime = EmtGeoportalSaeProvider()
    fgv_realtime = FgvGeoportalRealtimeProvider()
    router = EmtRouter(graph=graph, traffic=traffic, realtime=realtime, fgv_realtime=fgv_realtime)
    geocode_client = create_async_client(timeout=7.0)

    state["graph"] = graph
    state["traffic"] = traffic
    state["realtime"] = realtime
    state["fgv_realtime"] = fgv_realtime
    state["router"] = router
    state["geocode_client"] = geocode_client
    logger.info(
        "València Multimodal Router ready: %d stops/stations, %d patterns",
        len(graph["stops"]),
        len(graph["patterns"]),
    )

    yield

    await traffic.stop()
    await realtime.close()
    await fgv_realtime.close()
    await geocode_client.aclose()


app = FastAPI(
    title="VLC Transit",
    version="3.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)


@app.middleware("http")
async def privacy_headers_middleware(request: Request, call_next):
    path = request.url.path
    ua = (request.headers.get("user-agent") or "").lower()
    if path != "/robots.txt" and not path.startswith("/api/health"):
        if any(tok in ua for tok in BLOCKED_UA_SUBSTRINGS):
            return PlainTextResponse("Access denied.", status_code=403)
    response = await call_next(request)
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive, nosnippet, noai, noimageai"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    return (
        "User-agent: *\n"
        "Disallow: /\n\n"
        "User-agent: GPTBot\nDisallow: /\n\n"
        "User-agent: ClaudeBot\nDisallow: /\n\n"
        "User-agent: Google-Extended\nDisallow: /\n\n"
        "User-agent: CCBot\nDisallow: /\n"
    )


@app.get("/api/health")
async def health():
    graph = state["graph"]
    return {
        "status": "ok",
        "stops": len(graph["stops"]),
        "patterns": len(graph["patterns"]),
        "modes": ["bus", "metro", "tram"],
    }


# ---------- Favorites (Origin -> Destination pairs) ----------

@app.get("/api/favorites/routes")
async def get_favorite_routes():
    return {"routes": list_saved_routes()}


@app.post("/api/favorites/routes")
async def create_favorite_route(payload: FavoriteRouteIn):
    route = add_saved_route(
        payload.name,
        payload.origin_name,
        payload.origin_lat,
        payload.origin_lon,
        payload.dest_name,
        payload.dest_lat,
        payload.dest_lon,
        payload.default_time,
    )
    return {"route": route}


@app.delete("/api/favorites/routes/{route_id}")
async def remove_favorite_route(route_id: int):
    delete_saved_route(route_id)
    return {"ok": True}


# ---------- Multimodal Transit & Geocoding API ----------

@app.get("/api/stops/nearby")
async def nearby_stops(
    lat: float = Query(..., ge=39.2, le=39.7),
    lon: float = Query(..., ge=-0.6, le=-0.1),
    radius_m: float = Query(600.0, ge=100.0, le=1500.0),
    limit: int = Query(20, ge=1, le=40),
):
    router: EmtRouter = state["router"]
    found = router.find_nearby_stops(lat, lon, radius_m, radius_m, limit=limit)
    stops = state["graph"]["stops"]
    return {
        "stops": [
            {
                "stop_id": sid,
                "name": stops[sid]["name"],
                "agency": stops[sid].get("agency", "EMT"),
                "mode": stops[sid].get("mode", "bus"),
                "lat": stops[sid]["lat"],
                "lon": stops[sid]["lon"],
                "lines": stops[sid].get("lines", []),
                "distance_m": round(dist_m),
                "walk_min": walk_min,
            }
            for sid, dist_m, walk_min in found
        ]
    }


@app.get("/api/stops/{stop_id}/sae")
async def stop_live_arrivals(stop_id: str):
    stops = state["graph"]["stops"]
    if stop_id not in stops:
        raise HTTPException(status_code=404, detail="Parada o estación no encontrada")
    s_obj = stops[stop_id]
    if s_obj.get("agency") == "FGV":
        fgv: FgvGeoportalRealtimeProvider = state["fgv_realtime"]
        res = await fgv.get_station_departures(s_obj["fgv_code"], now_valencia())
    else:
        realtime: EmtGeoportalSaeProvider = state["realtime"]
        res = await realtime.get_stop_arrivals(stop_id)
    return {
        "stop_id": stop_id,
        "stop_name": s_obj["name"],
        "agency": s_obj.get("agency", "EMT"),
        "mode": s_obj.get("mode", "bus"),
        "ok": res.ok,
        "from_cache": res.from_cache,
        "error": res.error,
        "arrivals": [
            {
                "line": a.line,
                "destination": a.destination,
                "wait_min": a.wait_min,
                "raw_text": a.raw_text,
                "source": a.source,
            }
            for a in res.arrivals
        ],
    }


@app.get("/api/traffic")
async def get_traffic():
    traffic: TrafficManager = state["traffic"]
    if not traffic.latest_geojson:
        await traffic.refresh_once()
    return JSONResponse(
        content={
            "updated_at": traffic.last_updated,
            "summary": traffic.summary,
            "geojson": traffic.latest_geojson or {"type": "FeatureCollection", "features": []},
        }
    )


@app.get("/api/geocode")
async def geocode(
    q: str = Query(..., min_length=2, max_length=120),
    portal: Optional[str] = Query(None, max_length=12),
):
    results = await search_valencia_places(
        client=state["geocode_client"],
        stops=state["graph"]["stops"],
        query=q,
        portal=portal,
    )
    return {"results": results}


def _parse_departure(departure_time: Optional[str], departure_date: Optional[str]) -> Optional[datetime]:
    if not departure_time:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})$", departure_time.strip())
    if not m:
        raise HTTPException(status_code=400, detail="Formato de hora inválido (usa HH:MM).")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise HTTPException(status_code=400, detail="Hora fuera de rango.")
    base = now_valencia()
    if departure_date:
        try:
            d = datetime.strptime(departure_date.strip(), "%Y-%m-%d")
            return d.replace(hour=hh, minute=mm, second=0, microsecond=0)
        except ValueError:
            raise HTTPException(status_code=400, detail="Formato de fecha inválido (usa YYYY-MM-DD).")
    return base.replace(hour=hh, minute=mm, second=0, microsecond=0)


@app.get("/api/route")
async def compute_route(
    origin_lat: float = Query(..., ge=39.25, le=39.65),
    origin_lon: float = Query(..., ge=-0.55, le=-0.20),
    dest_lat: float = Query(..., ge=39.25, le=39.65),
    dest_lon: float = Query(..., ge=-0.55, le=-0.20),
    transfer_penalty: Optional[float] = Query(DEFAULT_TRANSFER_PENALTY_MIN, ge=0.0, le=15.0),
    departure_time: Optional[str] = Query(None, max_length=5),
    departure_date: Optional[str] = Query(None, max_length=10),
):
    dep_dt = _parse_departure(departure_time, departure_date)
    router: EmtRouter = state["router"]
    return await router.plan_route(
        origin_lat=origin_lat,
        origin_lon=origin_lon,
        dest_lat=dest_lat,
        dest_lon=dest_lon,
        transfer_penalty_min=transfer_penalty if transfer_penalty is not None else DEFAULT_TRANSFER_PENALTY_MIN,
        departure_dt=dep_dt,
    )


# ---------- Static PWA Shell ----------

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

    @app.get("/manifest.json")
    async def manifest():
        return FileResponse(FRONTEND_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js")
    async def service_worker():
        return FileResponse(FRONTEND_DIR / "sw.js", media_type="application/javascript")

    @app.get("/")
    async def index():
        return FileResponse(FRONTEND_DIR / "index.html")
