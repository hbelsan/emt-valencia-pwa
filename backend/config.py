from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
FRONTEND_DIR = BASE_DIR / "frontend"

GRAPH_PATH = DATA_DIR / "network_graph.pkl"
GTFS_ZIP_PATH = DATA_DIR / "google_transit.zip"
TRAFFIC_SNAPSHOT_PATH = DATA_DIR / "traffic_latest.geojson"
BUS_LANES_PATH = DATA_DIR / "bus_lanes.geojson"

# Verified Open Data València & EMT València endpoints (Phase 0)
CKAN_GTFS_PACKAGE_URL = (
    "https://opendata.vlci.valencia.es/api/3/action/package_show"
    "?id=google-transit-lines-stops-bus-schedules"
)
TRAFFIC_GEOJSON_URL = (
    "https://geoportal.valencia.es/server/rest/services/OPENDATA/Trafico/MapServer/192/query"
    "?where=1=1&outFields=*&f=geojson"
)
BUS_LANE_SEGREGATED_URL = (
    "https://geoportal.valencia.es/server/rest/services/OPENDATA/Trafico/MapServer/241/query"
    "?where=1=1&outFields=*&f=geojson"
)
BUS_LANE_STANDARD_URL = (
    "https://geoportal.valencia.es/server/rest/services/OPENDATA/Trafico/MapServer/242/query"
    "?where=1=1&outFields=*&f=geojson"
)
EMT_SAE_URL = "https://geoportal.emtvalencia.es/EMT/mapfunctions/MapUtilsPetitions.php"

# Routing & operational parameters
WALK_SPEED_MPS = 1.25  # ~4.5 km/h
MAX_ORIGIN_WALK_M = 600.0
MAX_ORIGIN_WALK_FALLBACK_M = 1100.0
MAX_DEST_WALK_M = 600.0
MAX_DEST_WALK_FALLBACK_M = 1100.0
MAX_TRANSFER_WALK_M = 250.0

MAX_SAE_STOPS_PER_QUERY = 12  # Respects 8-15 stops budget
SAE_CACHE_TTL_SECONDS = 40.0  # Respects 30-45s TTL
SAE_TIMEOUT_SECONDS = 3.5
SAE_MAX_CONCURRENCY = 6
TRAFFIC_REFRESH_SECONDS = 180.0  # Every 3 minutes

DEFAULT_TRANSFER_PENALTY_MIN = 3.0
MIN_TRANSFER_BUFFER_MIN = 1.5
SAE_HORIZON_MIN = 25.0

# Traffic state multipliers (Open Data València estado codes)
TRAFFIC_MULTIPLIERS = {
    0: 1.00,  # Fluido
    1: 1.25,  # Denso
    2: 1.60,  # Congestionado
    3: 3.50,  # Cortado (heavy penalty + alert)
    4: 1.00,  # Sin datos
    5: 1.00,  # Paso inferior fluido
    6: 1.25,  # Paso inferior denso
    7: 1.60,  # Paso inferior congestionado
    8: 3.50,  # Paso inferior cortado
    9: 1.00,  # Sin datos paso inferior
}

TRAFFIC_LABELS = {
    0: "Fluido",
    1: "Denso",
    2: "Congestionado",
    3: "Cortado",
    4: "Sin datos",
    5: "Fluido (paso inferior)",
    6: "Denso (paso inferior)",
    7: "Congestionado (paso inferior)",
    8: "Cortado (paso inferior)",
    9: "Sin datos",
}

# Bus lane attenuation of excess traffic delay (alpha - 1.0)
BUS_LANE_ATTENUATION = {
    "segregated": 0.65,
    "standard": 0.45,
    "none": 0.0,
}

# València bounding box for validation & geocoding bias
VALENCIA_BBOX = {
    "min_lat": 39.30,
    "max_lat": 39.58,
    "min_lon": -0.52,
    "max_lon": -0.25,
}
