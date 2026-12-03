"""FastAPI application for the EMT València Route Optimizer PWA.

Serves:
- /api/health           -> service status, graph stats, SAE cache stats, traffic status
- /api/stops/nearby     -> nearby EMT stops around (lat, lon)
- /api/stops/{id}/sae   -> live cached SAE arrivals for a single stop
- /api/traffic          -> live municipal traffic GeoJSON (refreshed every 3 min)
- /api/geocode          -> València-restricted autocomplete (Photon / Nominatim proxy)
- /api/route            -> optimal Direct & Hyperroute combinations in real time
- /                     -> Mobile-first PWA frontend (static files)
"""

from contextlib import asynccontextmanager
import logging
import pickle
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.config import (
    DEFAULT_TRANSFER_PENALTY_MIN,
    FRONTEND_DIR,
    GRAPH_PATH,
    VALENCIA_BBOX,
)
from backend.http_utils import create_async_client
from backend.preprocess import build_network_graph
from backend.providers.realtime import EmtGeoportalSaeProvider
from backend.providers.traffic import TrafficManager
from backend.router import EmtRouter

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("emt.api")

state = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not GRAPH_PATH.exists():
        logger.info("Network graph not found at %s — running preprocessing pipeline...", GRAPH_PATH)
        graph = build_network_graph(force_download=False)
    else:
        logger.info("Loading preprocessed EMT network graph from %s ...", GRAPH_PATH)
        with open(GRAPH_PATH, "rb") as f:
            graph = pickle.load(f)

    traffic = TrafficManager(graph)
    traffic.start()
    realtime = EmtGeoportalSaeProvider()
    router = EmtRouter(graph=graph, traffic=traffic, realtime=realtime)
    geocode_client = create_async_client(timeout=6.0)

    state["graph"] = graph
    state["traffic"] = traffic
    state["realtime"] = realtime
    state["router"] = router
    state["geocode_client"] = geocode_client
    logger.info(
        "EMT València Router ready: %d stops, %d routes, %d patterns",
        len(graph["stops"]),
        len(graph["routes"]),
        len(graph["patterns"]),
    )

    yield

    await traffic.stop()
    await realtime.close()
    await geocode_client.aclose()


app = FastAPI(
    title="EMT València — Optimizador de Rutas en Tiempo Real",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def health():
    graph = state["graph"]
    traffic: TrafficManager = state["traffic"]
    realtime: EmtGeoportalSaeProvider = state["realtime"]
    return {
        "status": "ok",
        "stops": len(graph["stops"]),
        "routes": len(graph["routes"]),
        "patterns": len(graph["patterns"]),
        "feed_info": graph.get("feed_info", {}),
        "traffic_updated_at": traffic.last_updated,
        "traffic_summary": traffic.summary,
        "sae_cache_stats": realtime.stats,
    }


@app.get("/api/stops/nearby")
async def nearby_stops(
    lat: float = Query(..., ge=39.2, le=39.7),
    lon: float = Query(..., ge=-0.6, le=-0.1),
    radius_m: float = Query(500.0, ge=100.0, le=1500.0),
    limit: int = Query(15, ge=1, le=40),
):
    router: EmtRouter = state["router"]
    found = router.find_nearby_stops(lat, lon, radius_m, radius_m, limit=limit)
    stops = state["graph"]["stops"]
    return {
        "stops": [
            {
                "stop_id": sid,
                "name": stops[sid]["name"],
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
async def stop_sae(stop_id: str):
    if stop_id not in state["graph"]["stops"]:
        raise HTTPException(status_code=404, detail="Parada no encontrada")
    realtime: EmtGeoportalSaeProvider = state["realtime"]
    res = await realtime.get_stop_arrivals(stop_id)
    return {
        "stop_id": stop_id,
        "stop_name": state["graph"]["stops"][stop_id]["name"],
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
async def geocode(q: str = Query(..., min_length=2, max_length=120)):
    """Autocomplete places & EMT stops restricted to the València metro area."""
    q_low = q.strip().lower()
    results = []

    # 1. Instant local match against EMT stop names & stop IDs
    for sid, s in state["graph"]["stops"].items():
        if q_low in s["name"].lower() or q_low == sid:
            results.append(
                {
                    "label": f"Parada {sid} · {s['name']}",
                    "sublabel": f"Líneas: {', '.join(s.get('lines', [])[:6])}",
                    "lat": s["lat"],
                    "lon": s["lon"],
                    "kind": "stop",
                }
            )
            if len(results) >= 3:
                break

    # 2. Photon (OpenStreetMap) biased & bounded to València
    try:
        client = state["geocode_client"]
        resp = await client.get(
            "https://photon.komoot.io/api/",
            params={
                "q": q.strip(),
                "lat": 39.4699,
                "lon": -0.3763,
                "bbox": f"{VALENCIA_BBOX['min_lon']},{VALENCIA_BBOX['min_lat']},{VALENCIA_BBOX['max_lon']},{VALENCIA_BBOX['max_lat']}",
                "limit": 6,
            },
        )
        if resp.status_code == 200:
            feats = resp.json().get("features", [])
            for f in feats:
                coords = (f.get("geometry") or {}).get("coordinates")
                props = f.get("properties") or {}
                if not coords or len(coords) < 2:
                    continue
                lon, lat = float(coords[0]), float(coords[1])
                name = props.get("name") or props.get("street") or ""
                housenumber = props.get("housenumber") or ""
                street = props.get("street") or ""
                district = props.get("district") or props.get("city") or "València"
                title = f"{name} {housenumber}".strip() if name else f"{street} {housenumber}".strip()
                if not title:
                    continue
                sub_parts = [p for p in (street if street != name else "", district) if p]
                results.append(
                    {
                        "label": title,
                        "sublabel": ", ".join(sub_parts) or "València",
                        "lat": lat,
                        "lon": lon,
                        "kind": "place",
                    }
                )
    except Exception as exc:
        logger.debug("Photon geocode fallback: %s", exc)

    return {"results": results[:8]}


@app.get("/api/route")
async def compute_route(
    origin_lat: float = Query(..., ge=39.25, le=39.65),
    origin_lon: float = Query(..., ge=-0.55, le=-0.20),
    dest_lat: float = Query(..., ge=39.25, le=39.65),
    dest_lon: float = Query(..., ge=-0.55, le=-0.20),
    transfer_penalty: Optional[float] = Query(DEFAULT_TRANSFER_PENALTY_MIN, ge=0.0, le=15.0),
):
    router: EmtRouter = state["router"]
    return await router.plan_route(
        origin_lat=origin_lat,
        origin_lon=origin_lon,
        dest_lat=dest_lat,
        dest_lon=dest_lon,
        transfer_penalty_min=transfer_penalty if transfer_penalty is not None else DEFAULT_TRANSFER_PENALTY_MIN,
    )


# Mount static PWA assets & index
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
