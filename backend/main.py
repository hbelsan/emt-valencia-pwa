"""FastAPI application for the EMT València Private Route Optimizer PWA.

Includes:
- Anti-crawler / anti-LLM bot protection (robots.txt, X-Robots-Tag, UA filter)
- Lightweight user registration & cookie-based persistent sessions
- Per-user favorite places & favorite routes (SQLite + client mirror)
- Bilingual València geocoder (Calle/Carrer equivalence + portal numbers)
- Real-time SAE + Scheduled departure routing engine
"""

from contextlib import asynccontextmanager
from datetime import datetime
import logging
import pickle
import re
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.auth import (
    auth_rate_limiter,
    clear_session_cookie,
    create_session_token,
    get_current_user_optional,
    hash_password,
    is_blocked_bot,
    require_user,
    set_session_cookie,
    verify_password,
)
from backend.config import (
    DEFAULT_TRANSFER_PENALTY_MIN,
    FRONTEND_DIR,
    GRAPH_PATH,
)
from backend.db import (
    add_favorite_place,
    add_favorite_route,
    create_user,
    delete_favorite_place,
    delete_favorite_route,
    get_user_by_username,
    init_db,
    list_favorite_places,
    list_favorite_routes,
)
from backend.geocode import search_valencia_places
from backend.http_utils import create_async_client
from backend.preprocess import build_network_graph
from backend.providers.realtime import EmtGeoportalSaeProvider
from backend.providers.traffic import TrafficManager
from backend.router import EmtRouter, now_valencia

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("emt.api")

state = {}


# ---------- Pydantic Schemas ----------

class AuthPayload(BaseModel):
    username: str = Field(..., min_length=2, max_length=40)
    password: str = Field(..., min_length=4, max_length=128)
    display_name: Optional[str] = Field(None, max_length=60)


class FavoritePlaceIn(BaseModel):
    label: str = Field(..., min_length=1, max_length=60)
    address: str = Field(..., min_length=1, max_length=160)
    lat: float = Field(..., ge=39.25, le=39.65)
    lon: float = Field(..., ge=-0.55, le=-0.20)


class FavoriteRouteIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    origin_name: str = Field(..., min_length=1, max_length=160)
    origin_lat: float = Field(..., ge=39.25, le=39.65)
    origin_lon: float = Field(..., ge=-0.55, le=-0.20)
    dest_name: str = Field(..., min_length=1, max_length=160)
    dest_lat: float = Field(..., ge=39.25, le=39.65)
    dest_lon: float = Field(..., ge=-0.55, le=-0.20)
    default_time: Optional[str] = Field(None, max_length=10)


# ---------- Lifespan ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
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
    geocode_client = create_async_client(timeout=7.0)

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
    title="Transit VLC",
    version="2.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)


# ---------- Security, Privacy & Anti-Bot Middleware ----------

@app.middleware("http")
async def security_and_bot_middleware(request: Request, call_next):
    path = request.url.path
    ua = request.headers.get("user-agent", "")

    # Block known search crawlers, AI scrapers & automated bots from UI
    if path != "/robots.txt" and not path.startswith("/api/health"):
        if is_blocked_bot(ua):
            return PlainTextResponse("Access denied.", status_code=403)

    response = await call_next(request)
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive, nosnippet, noai, noimageai"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    return (
        "User-agent: *\n"
        "Disallow: /\n\n"
        "User-agent: GPTBot\nDisallow: /\n\n"
        "User-agent: ChatGPT-User\nDisallow: /\n\n"
        "User-agent: ClaudeBot\nDisallow: /\n\n"
        "User-agent: Google-Extended\nDisallow: /\n\n"
        "User-agent: CCBot\nDisallow: /\n\n"
        "User-agent: PerplexityBot\nDisallow: /\n"
    )


# ---------- Health ----------

@app.get("/api/health")
async def health():
    return {"status": "ok"}


# ---------- Authentication ----------

def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@app.post("/api/auth/register")
async def register(payload: AuthPayload, request: Request, response: Response):
    auth_rate_limiter.check(_client_ip(request))
    username = re.sub(r"\s+", "", payload.username.strip().lower())
    if not re.match(r"^[a-z0-9._-]{2,40}$", username):
        raise HTTPException(
            status_code=400,
            detail="El usuario solo puede contener letras, números, puntos, guiones o guiones bajos.",
        )

    existing = get_user_by_username(username)
    if existing:
        raise HTTPException(status_code=409, detail="Ese nombre de usuario ya existe. Inicia sesión.")

    display = (payload.display_name or payload.username).strip()
    user = create_user(username=username, display_name=display, password_hash=hash_password(payload.password))
    token = create_session_token(user["id"], user["username"], user["display_name"])
    set_session_cookie(response, request, token)
    return {"user": user}


@app.post("/api/auth/login")
async def login(payload: AuthPayload, request: Request, response: Response):
    auth_rate_limiter.check(_client_ip(request))
    username = payload.username.strip().lower()
    user = get_user_by_username(username)
    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos.")

    token = create_session_token(user["id"], user["username"], user["display_name"])
    set_session_cookie(response, request, token)
    return {
        "user": {
            "id": user["id"],
            "username": user["username"],
            "display_name": user["display_name"],
        }
    }


@app.post("/api/auth/logout")
async def logout(response: Response):
    clear_session_cookie(response)
    return {"ok": True}


@app.get("/api/auth/me")
async def auth_me(request: Request):
    user = get_current_user_optional(request)
    if not user:
        return {"authenticated": False, "user": None}
    return {
        "authenticated": True,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "display_name": user["display_name"],
        },
    }


# ---------- Favorites (Per-User) ----------

@app.get("/api/favorites")
async def get_favorites(user: dict = Depends(require_user)):
    if user.get("ephemeral"):
        return {"places": [], "routes": []}
    return {
        "places": list_favorite_places(user["id"]),
        "routes": list_favorite_routes(user["id"]),
    }


@app.post("/api/favorites/places")
async def create_favorite_place(payload: FavoritePlaceIn, user: dict = Depends(require_user)):
    if user.get("ephemeral"):
        return {"place": {"id": int(datetime.now().timestamp() * 1000), **payload.model_dump()}}
    place = add_favorite_place(user["id"], payload.label, payload.address, payload.lat, payload.lon)
    return {"place": place}


@app.delete("/api/favorites/places/{place_id}")
async def remove_favorite_place(place_id: int, user: dict = Depends(require_user)):
    if not user.get("ephemeral"):
        delete_favorite_place(user["id"], place_id)
    return {"ok": True}


@app.post("/api/favorites/routes")
async def create_favorite_route(payload: FavoriteRouteIn, user: dict = Depends(require_user)):
    if user.get("ephemeral"):
        return {"route": {"id": int(datetime.now().timestamp() * 1000), **payload.model_dump()}}
    route = add_favorite_route(
        user["id"],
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
async def remove_favorite_route(route_id: int, user: dict = Depends(require_user)):
    if not user.get("ephemeral"):
        delete_favorite_route(user["id"], route_id)
    return {"ok": True}


# ---------- Transit & Geocoding API (Protected) ----------

@app.get("/api/stops/nearby")
async def nearby_stops(
    lat: float = Query(..., ge=39.2, le=39.7),
    lon: float = Query(..., ge=-0.6, le=-0.1),
    radius_m: float = Query(500.0, ge=100.0, le=1500.0),
    limit: int = Query(15, ge=1, le=40),
    _user: dict = Depends(require_user),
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
async def stop_sae(stop_id: str, _user: dict = Depends(require_user)):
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
async def get_traffic(_user: dict = Depends(require_user)):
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
    _user: dict = Depends(require_user),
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
    _user: dict = Depends(require_user),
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
