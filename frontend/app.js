// EMT València — Optimizador de Rutas & Hiperrutas (PWA Frontend)

const VALENCIA_CENTER = [39.4699, -0.3763];

const state = {
  origin: { lat: 39.4698, lon: -0.3764, name: "Plaça de l'Ajuntament" },
  dest: null,
  pickMode: false,
  trafficVisible: false,
  stopsVisible: true,
  options: [],
  selectedIdx: 0,
};

// Initialize Leaflet Map
const map = L.map("map", { zoomControl: false }).setView(VALENCIA_CENTER, 14);
L.control.zoom({ position: "bottomright" }).addTo(map);

L.tileLayer("https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png", {
  attribution: "&copy; OpenStreetMap &copy; CARTO",
  maxZoom: 19,
}).addTo(map);

const trafficLayer = L.layerGroup();
const stopsLayer = L.layerGroup().addTo(map);
const routeLayer = L.layerGroup().addTo(map);
const pinsLayer = L.layerGroup().addTo(map);

// DOM elements
const originInput = document.getElementById("origin-input");
const destInput = document.getElementById("dest-input");
const originSug = document.getElementById("origin-suggestions");
const destSug = document.getElementById("dest-suggestions");
const btnGps = document.getElementById("btn-gps");
const btnSwap = document.getElementById("btn-swap");
const btnCalc = document.getElementById("btn-calc");
const btnTraffic = document.getElementById("btn-traffic");
const btnStops = document.getElementById("btn-stops");
const btnPickMap = document.getElementById("btn-pick-map");
const trafficLegend = document.getElementById("traffic-legend");
const transferPref = document.getElementById("transfer-pref");
const statusBar = document.getElementById("status-bar");
const resultsEl = document.getElementById("results");

// Helper: Pin Markers
function renderPins() {
  pinsLayer.clearLayers();
  if (state.origin) {
    L.circleMarker([state.origin.lat, state.origin.lon], {
      radius: 9,
      fillColor: "#2563eb",
      color: "#ffffff",
      weight: 3,
      fillOpacity: 1,
    })
      .bindPopup(`<b>Origen</b><br>${state.origin.name}`)
      .addTo(pinsLayer);
  }
  if (state.dest) {
    L.circleMarker([state.dest.lat, state.dest.lon], {
      radius: 9,
      fillColor: "#e30613",
      color: "#ffffff",
      weight: 3,
      fillOpacity: 1,
    })
      .bindPopup(`<b>Destino</b><br>${state.dest.name}`)
      .addTo(pinsLayer);
  }
}

// Nearby Stops Layer with On-Demand Live SAE Popup
async function loadNearbyStops(lat, lon) {
  if (!state.stopsVisible) return;
  try {
    const resp = await fetch(`/api/stops/nearby?lat=${lat}&lon=${lon}&radius_m=550&limit=16`);
    const data = await resp.json();
    stopsLayer.clearLayers();
    for (const s of data.stops || []) {
      const marker = L.circleMarker([s.lat, s.lon], {
        radius: 5.5,
        fillColor: "#f8fafc",
        color: "#e30613",
        weight: 2,
        fillOpacity: 0.95,
      });
      marker.bindPopup(`<b>Parada ${s.stop_id}</b><br>${s.name}<br><small>Cargando tiempos SAE...</small>`);
      marker.on("click", async () => {
        try {
          const r = await fetch(`/api/stops/${s.stop_id}/sae`);
          const sae = await r.json();
          const rows = (sae.arrivals || [])
            .slice(0, 6)
            .map((a) => `<div><b>L${a.line}</b> ${a.destination} — <b>${a.raw_text}</b></div>`)
            .join("");
          marker.setPopupContent(
            `<b>Parada ${s.stop_id} · ${s.name}</b><br>` +
              (rows || `<small>${sae.error || "Sin estimaciones SAE ahora"}</small>`) +
              `<br><small style="color:#64748b">${sae.from_cache ? "Caché SAE" : "SAE en vivo"}</small>`
          );
        } catch {
          marker.setPopupContent(`<b>Parada ${s.stop_id} · ${s.name}</b><br><small>Error consultando SAE</small>`);
        }
      });
      marker.addTo(stopsLayer);
    }
  } catch (e) {
    console.warn("Nearby stops error:", e);
  }
}

// Traffic Layer (MapServer/192 via /api/traffic)
function trafficColor(estado) {
  if (estado === 0 || estado === 5) return "#22c55e";
  if (estado === 1 || estado === 6) return "#f59e0b";
  if (estado === 2 || estado === 7) return "#ef4444";
  if (estado === 3 || estado === 8) return "#111827";
  return "#94a3b8";
}

const ESTADO_TEXT = {
  0: "Fluido",
  1: "Denso",
  2: "Congestionado",
  3: "Cortado",
  4: "Sin datos",
  5: "Fluido (túnel)",
  6: "Denso (túnel)",
  7: "Congestionado (túnel)",
  8: "Cortado (túnel)",
  9: "Sin datos",
};

async function loadTrafficLayer() {
  try {
    const resp = await fetch("/api/traffic");
    const data = await resp.json();
    trafficLayer.clearLayers();
    L.geoJSON(data.geojson, {
      style: (feat) => {
        const est = feat.properties?.estado;
        return {
          color: trafficColor(est),
          weight: est === 2 || est === 3 || est === 7 || est === 8 ? 5 : 3,
          opacity: est === null || est === 4 || est === 9 ? 0.25 : 0.78,
        };
      },
      onEachFeature: (feat, layer) => {
        const p = feat.properties || {};
        const lbl = ESTADO_TEXT[p.estado] || "Sin datos";
        layer.bindPopup(`<b>${p.denominacion || "Tramo"}</b><br>Estado: <b>${lbl}</b>`);
      },
    }).addTo(trafficLayer);
  } catch (e) {
    console.warn("Traffic load error:", e);
  }
}

// Autocomplete Geocode (València bounded)
function setupAutocomplete(inputEl, sugEl, onSelect) {
  let timer = null;
  inputEl.addEventListener("input", () => {
    clearTimeout(timer);
    const q = inputEl.value.trim();
    if (q.length < 2) {
      sugEl.classList.add("hidden");
      return;
    }
    timer = setTimeout(async () => {
      try {
        const resp = await fetch(`/api/geocode?q=${encodeURIComponent(q)}`);
        const data = await resp.json();
        const items = data.results || [];
        if (!items.length) {
          sugEl.classList.add("hidden");
          return;
        }
        sugEl.innerHTML = items
          .map(
            (it, idx) => `
          <div class="suggestion-item" data-idx="${idx}">
            <div class="s-title">${it.kind === "stop" ? "🚏 " : "📍 "}${it.label}</div>
            <div class="s-sub">${it.sublabel}</div>
          </div>`
          )
          .join("");
        sugEl.classList.remove("hidden");
        sugEl.querySelectorAll(".suggestion-item").forEach((el) => {
          el.addEventListener("click", () => {
            const picked = items[Number(el.dataset.idx)];
            inputEl.value = picked.label;
            sugEl.classList.add("hidden");
            onSelect({ lat: picked.lat, lon: picked.lon, name: picked.label });
          });
        });
      } catch {
        sugEl.classList.add("hidden");
      }
    }, 260);
  });

  document.addEventListener("click", (e) => {
    if (!sugEl.contains(e.target) && e.target !== inputEl) {
      sugEl.classList.add("hidden");
    }
  });
}

setupAutocomplete(originInput, originSug, (loc) => {
  state.origin = loc;
  renderPins();
  map.panTo([loc.lat, loc.lon]);
  loadNearbyStops(loc.lat, loc.lon);
});

setupAutocomplete(destInput, destSug, (loc) => {
  state.dest = loc;
  renderPins();
  calculateRoutes();
});

// Geolocation API
function detectGPS(silent = false) {
  if (!navigator.geolocation) {
    if (!silent) alert("Tu navegador no soporta geolocalización.");
    return;
  }
  btnGps.textContent = "…";
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      btnGps.textContent = "◎";
      const { latitude, longitude } = pos.coords;
      // Only adopt GPS if user is reasonably inside València area
      if (latitude >= 39.30 && latitude <= 39.58 && longitude >= -0.52 && longitude <= -0.25) {
        state.origin = { lat: latitude, lon: longitude, name: "Mi ubicación (GPS)" };
        originInput.value = state.origin.name;
        map.setView([latitude, longitude], 15);
        renderPins();
        loadNearbyStops(latitude, longitude);
      } else if (!silent) {
        alert("Tu GPS está fuera del área metropolitana de València. Usando Plaça de l'Ajuntament como origen.");
      }
    },
    () => {
      btnGps.textContent = "◎";
      if (!silent) alert("No se pudo obtener tu ubicación GPS.");
    },
    { enableHighAccuracy: true, timeout: 8000 }
  );
}

btnGps.addEventListener("click", () => detectGPS(false));

btnSwap.addEventListener("click", () => {
  if (!state.origin || !state.dest) return;
  const tmp = state.origin;
  state.origin = state.dest;
  state.dest = tmp;
  originInput.value = state.origin.name;
  destInput.value = state.dest.name;
  renderPins();
  calculateRoutes();
});

btnTraffic.addEventListener("click", async () => {
  state.trafficVisible = !state.trafficVisible;
  btnTraffic.classList.toggle("active", state.trafficVisible);
  trafficLegend.classList.toggle("hidden", !state.trafficVisible);
  if (state.trafficVisible) {
    await loadTrafficLayer();
    trafficLayer.addTo(map);
  } else {
    map.removeLayer(trafficLayer);
  }
});

btnStops.addEventListener("click", () => {
  state.stopsVisible = !state.stopsVisible;
  btnStops.classList.toggle("active", state.stopsVisible);
  if (state.stopsVisible) {
    stopsLayer.addTo(map);
    if (state.origin) loadNearbyStops(state.origin.lat, state.origin.lon);
  } else {
    map.removeLayer(stopsLayer);
  }
});

btnPickMap.addEventListener("click", () => {
  state.pickMode = !state.pickMode;
  btnPickMap.classList.toggle("active", state.pickMode);
  map.getContainer().style.cursor = state.pickMode ? "crosshair" : "";
});

map.on("click", (e) => {
  if (!state.pickMode) return;
  state.pickMode = false;
  btnPickMap.classList.remove("active");
  map.getContainer().style.cursor = "";
  const { lat, lng } = e.latlng;
  state.dest = { lat, lon: lng, name: `Punto (${lat.toFixed(4)}, ${lng.toFixed(4)})` };
  destInput.value = state.dest.name;
  renderPins();
  calculateRoutes();
});

// Quick demo chips
document.querySelectorAll(".quick-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    state.origin = {
      lat: Number(chip.dataset.olat),
      lon: Number(chip.dataset.olon),
      name: chip.dataset.oname,
    };
    state.dest = {
      lat: Number(chip.dataset.dlat),
      lon: Number(chip.dataset.dlon),
      name: chip.dataset.dname,
    };
    originInput.value = state.origin.name;
    destInput.value = state.dest.name;
    renderPins();
    loadNearbyStops(state.origin.lat, state.origin.lon);
    calculateRoutes();
  });
});

btnCalc.addEventListener("click", calculateRoutes);
transferPref.addEventListener("change", () => {
  if (state.origin && state.dest) calculateRoutes();
});

// Draw Selected Route on Map
function renderRouteOnMap(option) {
  routeLayer.clearLayers();
  if (!option) return;
  const allCoords = [];

  for (const leg of option.legs) {
    if (!leg.coords || leg.coords.length < 2) continue;
    allCoords.push(...leg.coords);
    if (leg.type === "walk") {
      L.polyline(leg.coords, {
        color: "#38bdf8",
        weight: 4,
        dashArray: "6 8",
        opacity: 0.9,
      }).addTo(routeLayer);
    } else if (leg.type === "bus") {
      // White halo + official EMT color line
      L.polyline(leg.coords, { color: "#ffffff", weight: 8, opacity: 0.85 }).addTo(routeLayer);
      L.polyline(leg.coords, { color: leg.color || "#e30613", weight: 5, opacity: 1 }).addTo(routeLayer);

      // Boarding & Alighting stop dots
      const startPt = leg.coords[0];
      const endPt = leg.coords[leg.coords.length - 1];
      L.circleMarker(startPt, {
        radius: 6,
        fillColor: "#ffffff",
        color: leg.color || "#e30613",
        weight: 3,
        fillOpacity: 1,
      })
        .bindPopup(`<b>Subir: ${leg.from_name}</b><br>Líneas: ${leg.common_lines.join(", ")}<br>Espera: ${leg.eta_label}`)
        .addTo(routeLayer);

      L.circleMarker(endPt, {
        radius: 6,
        fillColor: "#facc15",
        color: "#0f172a",
        weight: 2.5,
        fillOpacity: 1,
      })
        .bindPopup(`<b>Bajar: ${leg.to_name}</b>`)
        .addTo(routeLayer);
    }
  }

  if (allCoords.length >= 2) {
    map.fitBounds(L.latLngBounds(allCoords), { padding: [36, 36] });
  }
}

function badgeClass(badge) {
  const b = badge.toLowerCase();
  if (b.includes("rápida")) return "badge-fast";
  if (b.includes("directa")) return "badge-direct";
  return "badge-alt";
}

function renderResults() {
  if (!state.options.length) {
    resultsEl.innerHTML = `<div class="empty-state"><strong>Sin rutas disponibles</strong><p>Prueba con otro punto dentro de València.</p></div>`;
    return;
  }

  resultsEl.innerHTML = state.options
    .map((opt, idx) => {
      const isSelected = idx === state.selectedIdx;
      const busLegs = opt.legs.filter((l) => l.type === "bus");
      const pillsHtml = busLegs
        .map((bl) => {
          const group = (bl.common_lines || [bl.line])
            .map((ln) => `<span class="line-pill" style="background:${bl.color || "#e30613"}">${ln}</span>`)
            .join(`<span class="line-sep">/</span>`);
          return group;
        })
        .join(`<span class="line-sep">→</span>`);

      const usesSae = busLegs.some((b) => b.wait_source === "sae");
      const hasBusLane = busLegs.some((b) => b.has_bus_lane);
      const alertsHtml = (opt.alerts || []).length
        ? `<div class="alert-box">⚠️ Tráfico en ruta: ${opt.alerts
            .slice(0, 2)
            .map((a) => `${a.street} (${a.label}${a.bus_lane_mitigated ? ", mitigado por carril bus" : ""})`)
            .join(" · ")}</div>`
        : "";

      const legsHtml = isSelected
        ? `<div class="legs-detail">
            ${opt.legs
              .map((leg) => {
                if (leg.type === "walk") {
                  return `<div class="leg-item">
                    <div class="leg-icon">🚶</div>
                    <div class="leg-body">
                      <b>${leg.is_transfer ? "Transbordo a pie" : "Camina"}</b> hasta ${leg.to_name}
                      <div class="leg-meta">${leg.duration_min} min · ${leg.distance_m} m</div>
                    </div>
                  </div>`;
                }
                const etas = (leg.common_line_etas || [])
                  .map((e) => `L${e.line}: ${e.eta_label}`)
                  .join(" · ");
                return `<div class="leg-item">
                  <div class="leg-icon">🚌</div>
                  <div class="leg-body">
                    <b>${leg.common_lines.length > 1 ? `Primero de (${leg.common_lines.join(", ")})` : `Línea ${leg.line}`}</b>
                    · ${leg.from_name} → ${leg.to_name}
                    <div class="leg-meta">Espera: <b>${leg.eta_label}</b> · En bus: ${leg.duration_min} min (${leg.stops_count} paradas)${
                      leg.traffic_delay_min > 0 ? ` · +${leg.traffic_delay_min} min tráfico` : ""
                    }${leg.has_bus_lane ? " · 🛡️ Carril bus" : ""}</div>
                    ${leg.common_lines.length > 1 ? `<div class="leg-meta">${etas}</div>` : ""}
                  </div>
                </div>`;
              })
              .join("")}
          </div>`
        : "";

      return `
        <article class="route-card ${isSelected ? "selected" : ""}" data-idx="${idx}">
          <div class="card-top">
            <div>
              <span class="badge ${badgeClass(opt.badge)}">${opt.badge}</span>
              <div class="line-pills">${pillsHtml}</div>
            </div>
            <div class="total-time">${Math.round(opt.total_min)} <small>min</small></div>
          </div>
          <div class="card-summary">${opt.summary}</div>
          <div class="metrics-row">
            <span class="metric-chip">🚶 ${opt.walk_min} min</span>
            <span class="metric-chip ${usesSae ? "sae" : ""}">⏱️ ${opt.wait_min} min ${usesSae ? "(SAE)" : "(GTFS)"}</span>
            <span class="metric-chip">🚌 ${opt.bus_min} min</span>
            ${opt.traffic_delay_min > 0 ? `<span class="metric-chip warn">🚦 +${opt.traffic_delay_min} min</span>` : ""}
            ${hasBusLane ? `<span class="metric-chip lane">🛡️ Carril bus</span>` : ""}
          </div>
          ${alertsHtml}
          ${legsHtml}
        </article>`;
    })
    .join("");

  resultsEl.querySelectorAll(".route-card").forEach((card) => {
    card.addEventListener("click", () => {
      state.selectedIdx = Number(card.dataset.idx);
      renderResults();
      renderRouteOnMap(state.options[state.selectedIdx]);
    });
  });
}

async function calculateRoutes() {
  if (!state.origin || !state.dest) {
    alert("Selecciona un origen y un destino en València.");
    return;
  }
  btnCalc.disabled = true;
  btnCalc.textContent = "Calculando…";
  statusBar.classList.remove("hidden");
  statusBar.textContent = "Consultando SAE en tiempo real y estado del tráfico…";

  try {
    const params = new URLSearchParams({
      origin_lat: state.origin.lat,
      origin_lon: state.origin.lon,
      dest_lat: state.dest.lat,
      dest_lon: state.dest.lon,
      transfer_penalty: transferPref.value,
    });
    const resp = await fetch(`/api/route?${params}`);
    const data = await resp.json();
    state.options = data.options || [];
    state.selectedIdx = 0;

    const m = data.meta || {};
    statusBar.innerHTML = `<span>⚡ ${m.compute_ms || 0} ms · ${m.sae_stops_ok || 0}/${m.sae_stops_queried || 0} paradas SAE</span><span>🚶 Directo a pie: ${m.direct_walk_min || "-"} min</span>`;
    renderResults();
    if (state.options.length) {
      renderRouteOnMap(state.options[0]);
    }
  } catch (e) {
    statusBar.textContent = "Error al calcular la ruta. Comprueba la conexión.";
    console.error(e);
  } finally {
    btnCalc.disabled = false;
    btnCalc.textContent = "Calcular";
  }
}

// Register PWA Service Worker
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  });
}

// Initial state
originInput.value = state.origin.name;
renderPins();
loadNearbyStops(state.origin.lat, state.origin.lon);
detectGPS(true);
