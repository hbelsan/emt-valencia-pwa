# Optimizador de Rutas y Combinaciones EMT València (PWA)

Aplicación Web Progresiva (PWA) móvil-first para calcular las mejores combinaciones de autobuses de la **EMT València** en tiempo real, resolviendo el **Problema de las Líneas Comunes (Common Lines Problem)**, integrando el **tráfico municipal en tiempo real** (actualizado cada 3 minutos), los **carriles bus oficiales** y las **estimaciones reales SAE**.

## Arquitectura

- `backend/`: API REST y motor de enrutamiento en **Python (FastAPI)**.
  - `preprocess.py`: Descarga GTFS, carriles bus (capas 241 y 242) y tramos de tráfico (capa 192) y genera el grafo geoespacial preprocesado (`data/network_graph.pkl`).
  - `providers/realtime.py`: Interfaz abstracta `RealtimeTransitProvider` y adaptador `EmtGeoportalSaeProvider` con caché TTL de 40s y fallback automático a GTFS.
  - `providers/traffic.py`: Worker asíncrono (cada 3 min) que actualiza los factores de congestión sobre los segmentos del grafo.
  - `router.py`: Motor de búsqueda de rutas directas e hiperrutas (combinaciones inteligentes de líneas comunes con transbordo).
  - `main.py`: Servidor FastAPI que expone `/api/*` y sirve la PWA estática.
- `frontend/`: PWA móvil-first con mapa interactivo (**Leaflet**), geolocalización GPS, autocompletado restringido a València, capa de tráfico en vivo, `manifest.json` y Service Worker (`sw.js`).

## Inicio rápido

```powershell
py -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
python -m backend.preprocess
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

## Licencias y Atribución

- Datos GTFS, estado del tráfico y carriles bus: **Ayuntamiento de València — Open Data València** (CC BY 4.0) y **EMT València**.
- Cartografía y geocodificación: **© OpenStreetMap contributors**, **CARTO** y **Photon (Komoot)**.
