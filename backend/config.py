from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
FRONTEND_DIR = BASE_DIR / "frontend"

GRAPH_PATH = DATA_DIR / "network_graph.pkl"
GTFS_ZIP_PATH = DATA_DIR / "google_transit.zip"
FGV_GTFS_ZIP_PATH = DATA_DIR / "fgv_metrovalencia.zip"
TRAFFIC_SNAPSHOT_PATH = DATA_DIR / "traffic_latest.geojson"
BUS_LANES_PATH = DATA_DIR / "bus_lanes.geojson"

# Verified Open Data València, EMT València & Metrovalencia (FGV) endpoints
CKAN_GTFS_PACKAGE_URL = (
    "https://opendata.vlci.valencia.es/api/3/action/package_show"
    "?id=google-transit-lines-stops-bus-schedules"
)
FGV_GTFS_URL = (
    "https://storage.googleapis.com/storage/v1/b/mdb-latest/o/"
    "es-valenciana-metrovalencia-gtfs-1054.zip?alt=media"
)
FGV_SALIDAS_URL = "https://geoportal.valencia.es/geoportal-services/api/v1/salidas-metro.html"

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

# Metrovalencia (FGV) official line metadata
FGV_TRAM_LINES = {"4", "6", "8", "10"}
FGV_LINE_COLORS = {
    "1": "#D9A404",   # Amarillo (alta legibilidad)
    "2": "#DB2777",   # Rosa
    "3": "#DC2626",   # Rojo
    "4": "#2563EB",   # Azul (Tranvía)
    "5": "#16A34A",   # Verde
    "6": "#7C3AED",   # Morado (Tranvía)
    "7": "#EA580C",   # Naranja
    "8": "#0284C7",   # Azul celeste (Tranvía)
    "9": "#92400E",   # Marrón
    "10": "#65A30D",  # Verde lima (Tranvía)
}

# Routing & operational parameters
WALK_SPEED_MPS = 1.25  # ~4.5 km/h
MAX_ORIGIN_WALK_M = 650.0
MAX_ORIGIN_WALK_FALLBACK_M = 1150.0
MAX_DEST_WALK_M = 650.0
MAX_DEST_WALK_FALLBACK_M = 1150.0
MAX_TRANSFER_WALK_M = 300.0  # Covers EMT <-> Metro/Tram & Alacant <-> Xàtiva

# Realistic station boarding/platform access overhead
METRO_ACCESS_MIN = 1.5   # Underground metro stairs/turnstiles
TRAM_ACCESS_MIN = 0.4    # Surface tram stop
METRO_PLATFORM_TRANSFER_MIN = 2.0  # Platform-to-platform change inside same station

MAX_SAE_STOPS_PER_QUERY = 12  # Respects 8-15 EMT stops budget
MAX_FGV_STATIONS_PER_QUERY = 6
SAE_CACHE_TTL_SECONDS = 40.0  # Respects 30-45s TTL
FGV_CACHE_TTL_SECONDS = 45.0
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
    "rail": 1.0,  # Dedicated rail / tram corridor unaffected by road traffic
    "none": 0.0,
}

# València bounding box for validation & geocoding bias
VALENCIA_BBOX = {
    "min_lat": 39.30,
    "max_lat": 39.58,
    "min_lon": -0.52,
    "max_lon": -0.25,
}
