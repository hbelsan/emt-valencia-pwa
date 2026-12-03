// VLC // TRANSIT — Private Mobile-First PWA (Monochrome Monospace UI)

const VALENCIA_CENTER = [39.4699, -0.3763];
const LS_GPS_KEY = "vlc_transit_last_gps";

// Inline Monochrome Geometric SVG Icons (Zero Emojis)
const ICONS = {
  walk: `<svg class="ico-xs" viewBox="0 0 24 24"><circle cx="12" cy="5" r="2"/><path d="M12 8l-2 6 4 2 1 5M10 14l-3 5M9 10l6 1"/></svg>`,
  bus: `<svg class="ico-xs" viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="14"/><path d="M4 11h16M7 18v2M17 18v2M7 14h2M15 14h2"/></svg>`,
  clock: `<svg class="ico-xs" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>`,
  traffic: `<svg class="ico-xs" viewBox="0 0 24 24"><polygon points="12 3 22 20 2 20"/><path d="M12 10v4M12 17h.01"/></svg>`,
  lane: `<svg class="ico-xs" viewBox="0 0 24 24"><path d="M5 4v16M19 4v16M12 4v4M12 10v4M12 16v4"/></svg>`,
  map: `<svg class="ico-xs" viewBox="0 0 24 24"><path d="M3 6l6-2 6 2 6-2v14l-6 2-6-2-6 2V6z"/><path d="M9 4v14M15 6v14"/></svg>`,
  star: `<svg class="ico-xs" viewBox="0 0 24 24"><polygon points="12 3 15 9.5 22 10.3 16.8 15 18.2 21.8 12 18.4 5.8 21.8 7.2 15 2 10.3 9 9.5 12 3"/></svg>`,
  trash: `<svg class="ico-xs" viewBox="0 0 24 24"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg>`,
};

const state = {
  user: null,
  authMode: "login",
  activeView: "route",
  origin: null,
  dest: null,
  options: [],
  selectedIdx: 0,
  // Plan view
  planOrigin: null,
  planDest: null,
  planOptions: [],
  planSelectedIdx: 0,
  // Favorites
  favPlaces: [],
  favRoutes: [],
  favFormOrigin: null,
  favFormDest: null,
  favFormPlace: null,
  // Optional Map modal (initialized lazily)
  map: null,
  mapTrafficLayer: null,
  mapStopsLayer: null,
  mapRouteLayer: null,
  mapPickLayer: null,
  mapTrafficOn: false,
  mapStopsOn: false,
  mapPickTarget: null, // "origin" | "dest" | null
  mapPickedPoint: null,
};

// ---------- Helpers ----------

function $(id) {
  return document.getElementById(id);
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function favLocalKey() {
  return `vlc_transit_favs_${state.user?.username || "anon"}`;
}

function saveFavsMirror() {
  try {
    localStorage.setItem(
      favLocalKey(),
      JSON.stringify({ places: state.favPlaces, routes: state.favRoutes })
    );
  } catch {}
}

function loadFavsMirror() {
  try {
    const raw = localStorage.getItem(favLocalKey());
    if (raw) return JSON.parse(raw);
  } catch {}
  return { places: [], routes: [] };
}

async function apiFetch(url, opts = {}) {
  const res = await fetch(url, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (res.status === 401 && !url.startsWith("/api/auth/")) {
    showAuthGate();
    throw new Error("Sesión expirada");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `Error ${res.status}`);
  }
  return data;
}

// ---------- Auth Gate ----------

function showAuthGate() {
  state.user = null;
  document.title = "Acceso Privado";
  $("auth-gate").classList.remove("hidden");
  $("app-shell").classList.add("hidden");
}

function showAppShell(user) {
  state.user = user;
  document.title = "VLC // TRANSIT";
  $("user-badge").textContent = user.display_name || user.username;
  $("auth-gate").classList.add("hidden");
  $("app-shell").classList.remove("hidden");
  initAfterLogin();
}

function setAuthMode(mode) {
  state.authMode = mode;
  $("tab-login").classList.toggle("active", mode === "login");
  $("tab-register").classList.toggle("active", mode === "register");
  $("auth-display-wrap").classList.toggle("hidden", mode !== "register");
  $("auth-password").autocomplete = mode === "register" ? "new-password" : "current-password";
  $("auth-submit").textContent = mode === "register" ? "CREAR CUENTA" : "ENTRAR";
  $("auth-error").classList.add("hidden");
}

$("tab-login").addEventListener("click", () => setAuthMode("login"));
$("tab-register").addEventListener("click", () => setAuthMode("register"));

$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = $("auth-error");
  errEl.classList.add("hidden");
  const btn = $("auth-submit");
  btn.disabled = true;

  try {
    const endpoint = state.authMode === "register" ? "/api/auth/register" : "/api/auth/login";
    const body = {
      username: $("auth-username").value.trim(),
      password: $("auth-password").value,
      display_name: state.authMode === "register" ? $("auth-display").value.trim() || null : null,
    };
    const data = await apiFetch(endpoint, { method: "POST", body: JSON.stringify(body) });
    showAppShell(data.user);
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  } finally {
    btn.disabled = false;
  }
});

$("btn-logout").addEventListener("click", async () => {
  await apiFetch("/api/auth/logout", { method: "POST" }).catch(() => {});
  showAuthGate();
});

// ---------- View Switching ----------

function switchView(viewName) {
  state.activeView = viewName;
  document.querySelectorAll(".view").forEach((el) => {
    el.classList.toggle("active", el.id === `view-${viewName}`);
  });
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  if (viewName === "favs") {
    renderFavorites();
  }
}

document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});

// ---------- Smart GPS (Zero Repeated Permission Prompts) ----------

function applyOrigin(loc) {
  state.origin = loc;
  $("origin-input").value = loc.name;
  $("origin-portal").value = loc.portal || "";
}

function applyDest(loc) {
  state.dest = loc;
  $("dest-input").value = loc.name;
  $("dest-portal").value = loc.portal || "";
}

function saveLastGps(lat, lon) {
  try {
    localStorage.setItem(LS_GPS_KEY, JSON.stringify({ lat, lon, ts: Date.now() }));
  } catch {}
}

function loadLastGps() {
  try {
    const raw = localStorage.getItem(LS_GPS_KEY);
    if (!raw) return null;
    const obj = JSON.parse(raw);
    if (obj && typeof obj.lat === "number" && typeof obj.lon === "number") return obj;
  } catch {}
  return null;
}

function requestGpsPosition(manual = false) {
  if (!navigator.geolocation) {
    if (manual) alert("Tu navegador no soporta geolocalización.");
    return;
  }
  const btn = $("btn-gps");
  if (manual) btn.classList.add("active");
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      btn.classList.remove("active");
      const { latitude, longitude } = pos.coords;
      if (latitude >= 39.28 && latitude <= 39.60 && longitude >= -0.54 && longitude <= -0.22) {
        saveLastGps(latitude, longitude);
        applyOrigin({ lat: latitude, lon: longitude, name: "Ubicación actual (GPS)", portal: "" });
      } else if (manual) {
        alert("Tu ubicación actual está fuera del área de València.");
      }
    },
    () => {
      btn.classList.remove("active");
      if (manual) alert("No se pudo obtener la ubicación GPS.");
    },
    { enableHighAccuracy: true, timeout: 8000, maximumAge: 60000 }
  );
}

async function initSmartGps() {
  // 1. Immediately restore saved GPS without asking permission again
  const saved = loadLastGps();
  if (saved) {
    applyOrigin({ lat: saved.lat, lon: saved.lon, name: "Ubicación actual (GPS)", portal: "" });
  } else {
    applyOrigin({ lat: 39.4698, lon: -0.3764, name: "Plaça de l'Ajuntament", portal: "" });
  }

  // 2. Only silently refresh GPS if permission was ALREADY granted (never prompts!)
  if (navigator.permissions && navigator.permissions.query) {
    try {
      const perm = await navigator.permissions.query({ name: "geolocation" });
      if (perm.state === "granted") {
        // Refresh silently only if saved is older than 2 min
        if (!saved || Date.now() - saved.ts > 120000) {
          requestGpsPosition(false);
        }
      }
    } catch {}
  }
}

$("btn-gps").addEventListener("click", () => requestGpsPosition(true));

// ---------- Bilingual Address + Portal Autocomplete ----------

function setupAddressSearch(inputEl, portalEl, sugEl, onSelect) {
  let timer = null;

  async function runSearch(autoPickFirst = false) {
    const q = inputEl.value.trim();
    const portal = portalEl ? portalEl.value.trim() : "";
    if (q.length < 2) {
      sugEl.classList.add("hidden");
      return;
    }
    try {
      const params = new URLSearchParams({ q });
      if (portal) params.set("portal", portal);
      const data = await apiFetch(`/api/geocode?${params}`);
      const items = data.results || [];
      if (!items.length) {
        sugEl.innerHTML = `<div class="suggestion-item"><div class="s-sub">Sin resultados en València</div></div>`;
        sugEl.classList.remove("hidden");
        return;
      }

      if (autoPickFirst && items[0]) {
        const picked = items[0];
        inputEl.value = picked.label;
        if (portalEl && picked.portal) portalEl.value = picked.portal;
        sugEl.classList.add("hidden");
        onSelect({ lat: picked.lat, lon: picked.lon, name: picked.label, portal: picked.portal || portal });
        return;
      }

      sugEl.innerHTML = items
        .map(
          (it, idx) => `
          <div class="suggestion-item" data-idx="${idx}">
            <div class="s-title">
              <span>${escapeHtml(it.label)}</span>
              ${it.exact_portal ? `<span class="s-badge">PORTAL</span>` : it.kind === "stop" ? `<span class="s-badge">EMT</span>` : ""}
            </div>
            <div class="s-sub">${escapeHtml(it.sublabel)}</div>
          </div>`
        )
        .join("");
      sugEl.classList.remove("hidden");
      sugEl.querySelectorAll(".suggestion-item").forEach((el) => {
        el.addEventListener("click", () => {
          const picked = items[Number(el.dataset.idx)];
          inputEl.value = picked.label;
          if (portalEl && picked.portal) portalEl.value = picked.portal;
          sugEl.classList.add("hidden");
          onSelect({ lat: picked.lat, lon: picked.lon, name: picked.label, portal: picked.portal || portal });
        });
      });
    } catch {
      sugEl.classList.add("hidden");
    }
  }

  inputEl.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => runSearch(false), 260);
  });

  if (portalEl) {
    portalEl.addEventListener("input", () => {
      if (inputEl.value.trim().length >= 2) {
        clearTimeout(timer);
        timer = setTimeout(() => runSearch(false), 320);
      }
    });
    portalEl.addEventListener("change", () => {
      if (inputEl.value.trim().length >= 2 && portalEl.value.trim()) {
        runSearch(true);
      }
    });
  }

  document.addEventListener("click", (e) => {
    if (!sugEl.contains(e.target) && e.target !== inputEl && e.target !== portalEl) {
      sugEl.classList.add("hidden");
    }
  });
}

// Helper: if user typed text without clicking dropdown, resolve it cleanly before routing
async function ensureResolved(loc, inputEl, portalEl) {
  const text = inputEl.value.trim();
  const portal = portalEl ? portalEl.value.trim() : "";
  if (loc && loc.name === text && (loc.portal || "") === portal) {
    return loc;
  }
  if (!text) return null;
  const params = new URLSearchParams({ q: text });
  if (portal) params.set("portal", portal);
  const data = await apiFetch(`/api/geocode?${params}`);
  const first = (data.results || [])[0];
  if (!first) return null;
  inputEl.value = first.label;
  if (portalEl && first.portal) portalEl.value = first.portal;
  return { lat: first.lat, lon: first.lon, name: first.label, portal: first.portal || portal };
}

setupAddressSearch($("origin-input"), $("origin-portal"), $("origin-suggestions"), (loc) => {
  state.origin = loc;
});
setupAddressSearch($("dest-input"), $("dest-portal"), $("dest-suggestions"), (loc) => {
  state.dest = loc;
});
setupAddressSearch($("plan-origin-input"), $("plan-origin-portal"), $("plan-origin-suggestions"), (loc) => {
  state.planOrigin = loc;
});
setupAddressSearch($("plan-dest-input"), $("plan-dest-portal"), $("plan-dest-suggestions"), (loc) => {
  state.planDest = loc;
});
setupAddressSearch($("fav-route-origin"), $("fav-route-origin-portal"), $("fav-route-origin-sug"), (loc) => {
  state.favFormOrigin = loc;
});
setupAddressSearch($("fav-route-dest"), $("fav-route-dest-portal"), $("fav-route-dest-sug"), (loc) => {
  state.favFormDest = loc;
});
setupAddressSearch($("fav-place-addr"), $("fav-place-portal"), $("fav-place-addr-sug"), (loc) => {
  state.favFormPlace = loc;
});

$("btn-swap").addEventListener("click", () => {
  const tmpLoc = state.origin;
  const tmpVal = $("origin-input").value;
  const tmpPortal = $("origin-portal").value;

  state.origin = state.dest;
  $("origin-input").value = $("dest-input").value;
  $("origin-portal").value = $("dest-portal").value;

  state.dest = tmpLoc;
  $("dest-input").value = tmpVal;
  $("dest-portal").value = tmpPortal;
});

// ---------- Route Cards Renderer (Shared by Route & Plan Views) ----------

function renderRouteCards(containerEl, options, selectedIdx, onSelect, context) {
  if (!options.length) {
    containerEl.innerHTML = `
      <div class="empty-box">
        <p class="empty-title">SIN RUTAS DISPONIBLES</p>
        <p class="empty-desc">Comprueba que origen y destino estén dentro del área de EMT València.</p>
      </div>`;
    return;
  }

  containerEl.innerHTML = options
    .map((opt, idx) => {
      const isSelected = idx === selectedIdx;
      const busLegs = opt.legs.filter((l) => l.type === "bus");
      const linesHtml = busLegs
        .map((bl, bi) => {
          const grp = (bl.common_lines || [bl.line])
            .map((ln) => `<span class="line-box ${bi > 0 ? "alt" : ""}">${escapeHtml(ln)}</span>`)
            .join(`<span class="line-sep">/</span>`);
          return grp;
        })
        .join(`<span class="line-sep">&rarr;</span>`);

      const usesSae = busLegs.some((b) => b.wait_source === "sae");
      const hasBusLane = busLegs.some((b) => b.has_bus_lane);
      const isPrimary = idx === 0;

      const alertsHtml = (opt.alerts || []).length
        ? `<div class="alert-strip">${ICONS.traffic}<span>${escapeHtml(
            opt.alerts
              .slice(0, 2)
              .map((a) => `${a.street} (${a.label}${a.bus_lane_mitigated ? ", atenuado carril bus" : ""})`)
              .join(" · ")
          )}</span></div>`
        : "";

      const detailHtml = isSelected
        ? `
          <div class="legs-detail">
            ${opt.legs
              .map((leg) => {
                if (leg.type === "walk") {
                  return `
                    <div class="leg-row">
                      <div class="leg-ico-box">${ICONS.walk}</div>
                      <div class="leg-content">
                        <div class="leg-title">${leg.is_transfer ? "Transbordo a pie" : "Caminar"} &rarr; ${escapeHtml(leg.to_name)}</div>
                        <div class="leg-meta">${leg.duration_min} min · ${leg.distance_m} m</div>
                      </div>
                    </div>`;
                }
                const etas = (leg.common_line_etas || [])
                  .map((e) => `L${e.line}: ${e.eta_label}`)
                  .join(" · ");
                return `
                  <div class="leg-row">
                    <div class="leg-ico-box">${ICONS.bus}</div>
                    <div class="leg-content">
                      <div class="leg-title">${
                        leg.common_lines.length > 1
                          ? `Primero de (${escapeHtml(leg.common_lines.join(", "))})`
                          : `Línea ${escapeHtml(leg.line)}`
                      } · ${escapeHtml(leg.from_name)} &rarr; ${escapeHtml(leg.to_name)}</div>
                      <div class="leg-meta">Espera: ${escapeHtml(leg.eta_label)} · Trayecto: ${leg.duration_min} min (${leg.stops_count} paradas)${
                        leg.traffic_delay_min > 0 ? ` · +${leg.traffic_delay_min} min tráfico` : ""
                      }${leg.has_bus_lane ? " · Carril bus" : ""}</div>
                      ${leg.common_lines.length > 1 ? `<div class="leg-meta">${escapeHtml(etas)}</div>` : ""}
                    </div>
                  </div>`;
              })
              .join("")}
          </div>
          <div class="card-actions">
            <button class="btn-secondary btn-open-route-map" type="button">${ICONS.map} VER EN MAPA</button>
            <button class="btn-secondary btn-save-route-fav" type="button">${ICONS.star} GUARDAR FAVORITO</button>
          </div>`
        : "";

      return `
        <article class="route-card ${isSelected ? "selected" : ""}" data-idx="${idx}">
          <div class="card-header">
            <div>
              <span class="card-badge ${isPrimary ? "primary" : ""}">${escapeHtml(opt.badge)}</span>
              <div class="line-row">${linesHtml}</div>
            </div>
            <div class="card-time-block">
              <div class="card-minutes">${Math.round(opt.total_min)}<small> min</small></div>
              <div class="card-clock">${escapeHtml(opt.departure_time || "")} &rarr; ${escapeHtml(opt.arrival_time || "")}</div>
            </div>
          </div>
          <div class="card-summary">${escapeHtml(opt.summary)}</div>
          <div class="metrics-grid">
            <span class="metric-item">${ICONS.walk} ${opt.walk_min}m</span>
            <span class="metric-item ${usesSae ? "emph" : ""}">${ICONS.clock} ${opt.wait_min}m ${usesSae ? "SAE" : "GTFS"}</span>
            <span class="metric-item">${ICONS.bus} ${opt.bus_min}m</span>
            ${opt.traffic_delay_min > 0 ? `<span class="metric-item emph">${ICONS.traffic} +${opt.traffic_delay_min}m</span>` : ""}
            ${hasBusLane ? `<span class="metric-item">${ICONS.lane} BUS</span>` : ""}
          </div>
          ${alertsHtml}
          ${detailHtml}
        </article>`;
    })
    .join("");

  containerEl.querySelectorAll(".route-card").forEach((card) => {
    card.addEventListener("click", (e) => {
      if (e.target.closest("button")) return;
      const idx = Number(card.dataset.idx);
      onSelect(idx);
    });
  });

  const mapBtn = containerEl.querySelector(".btn-open-route-map");
  if (mapBtn) {
    mapBtn.addEventListener("click", () => {
      openRouteMapModal(options[selectedIdx], context.origin, context.dest);
    });
  }

  const saveBtn = containerEl.querySelector(".btn-save-route-fav");
  if (saveBtn) {
    saveBtn.addEventListener("click", async () => {
      const defName = `${context.origin.name.split(",")[0]} -> ${context.dest.name.split(",")[0]}`;
      const name = prompt("Nombre para este trayecto favorito:", defName);
      if (!name) return;
      try {
        const res = await apiFetch("/api/favorites/routes", {
          method: "POST",
          body: JSON.stringify({
            name: name.trim(),
            origin_name: context.origin.name,
            origin_lat: context.origin.lat,
            origin_lon: context.origin.lon,
            dest_name: context.dest.name,
            dest_lat: context.dest.lat,
            dest_lon: context.dest.lon,
            default_time: context.defaultTime || null,
          }),
        });
        state.favRoutes.unshift(res.route);
        saveFavsMirror();
        saveBtn.textContent = "GUARDADO";
        saveBtn.disabled = true;
      } catch (err) {
        alert(err.message);
      }
    });
  }
}

// ---------- Calculate Live Route (View 1) ----------

async function calculateLiveRoute() {
  const btn = $("btn-calc");
  const statusEl = $("status-bar");
  btn.disabled = true;
  btn.textContent = "...";
  statusEl.classList.remove("hidden");
  statusEl.textContent = "Consultando SAE en vivo y tráfico...";

  try {
    state.origin = await ensureResolved(state.origin, $("origin-input"), $("origin-portal"));
    state.dest = await ensureResolved(state.dest, $("dest-input"), $("dest-portal"));
    if (!state.origin || !state.dest) {
      statusEl.textContent = "Indica un origen y un destino válidos en València.";
      return;
    }

    const params = new URLSearchParams({
      origin_lat: state.origin.lat,
      origin_lon: state.origin.lon,
      dest_lat: state.dest.lat,
      dest_lon: state.dest.lon,
      transfer_penalty: $("transfer-pref").value,
    });
    const data = await apiFetch(`/api/route?${params}`);
    state.options = data.options || [];
    state.selectedIdx = 0;

    const m = data.meta || {};
    statusEl.innerHTML = `<span>${m.compute_ms || 0} ms · ${m.sae_stops_ok || 0}/${m.sae_stops_queried || 0} paradas SAE</span><span>A pie: ${m.direct_walk_min || "-"} min</span>`;

    const rerender = (idx) => {
      state.selectedIdx = idx;
      renderRouteCards($("results"), state.options, state.selectedIdx, rerender, {
        origin: state.origin,
        dest: state.dest,
      });
    };
    rerender(0);
  } catch (err) {
    statusEl.textContent = err.message || "Error al calcular la ruta.";
  } finally {
    btn.disabled = false;
    btn.textContent = "CALCULAR";
  }
}

$("btn-calc").addEventListener("click", calculateLiveRoute);
$("transfer-pref").addEventListener("change", () => {
  if (state.origin && state.dest && state.options.length) calculateLiveRoute();
});

// ---------- Plan Scheduled Route (View 2) ----------

function initPlanDefaults() {
  const now = new Date();
  now.setMinutes(now.getMinutes() + 45);
  const yyyy = now.getFullYear();
  const mm = String(now.getMonth() + 1).padStart(2, "0");
  const dd = String(now.getDate()).padStart(2, "0");
  const hh = String(now.getHours()).padStart(2, "0");
  const min = String(now.getMinutes()).padStart(2, "0");
  $("plan-date").value = `${yyyy}-${mm}-${dd}`;
  $("plan-time").value = `${hh}:${min}`;
}

$("btn-plan-use-current").addEventListener("click", () => {
  if (!state.origin) return;
  state.planOrigin = { ...state.origin };
  $("plan-origin-input").value = state.origin.name;
  $("plan-origin-portal").value = state.origin.portal || "";
});

async function calculatePlannedRoute() {
  const btn = $("btn-plan-calc");
  const statusEl = $("plan-status-bar");
  btn.disabled = true;
  btn.textContent = "ESTIMANDO...";
  statusEl.classList.remove("hidden");
  statusEl.textContent = "Calculando estimación para la hora elegida...";

  try {
    state.planOrigin = await ensureResolved(state.planOrigin, $("plan-origin-input"), $("plan-origin-portal"));
    state.planDest = await ensureResolved(state.planDest, $("plan-dest-input"), $("plan-dest-portal"));
    if (!state.planOrigin || !state.planDest) {
      statusEl.textContent = "Indica origen y destino válidos en València.";
      return;
    }

    const depTime = $("plan-time").value;
    const depDate = $("plan-date").value;
    const params = new URLSearchParams({
      origin_lat: state.planOrigin.lat,
      origin_lon: state.planOrigin.lon,
      dest_lat: state.planDest.lat,
      dest_lon: state.planDest.lon,
      transfer_penalty: "3.0",
    });
    if (depTime) params.set("departure_time", depTime);
    if (depDate) params.set("departure_date", depDate);

    const data = await apiFetch(`/api/route?${params}`);
    state.planOptions = data.options || [];
    state.planSelectedIdx = 0;

    const m = data.meta || {};
    const modeLbl = m.mode === "realtime" ? "SAE EN VIVO" : "HORARIO GTFS + TRÁFICO ACTUAL";
    statusEl.innerHTML = `<span>SALIDA ${escapeHtml(m.planned_time || depTime)} · ${modeLbl}</span><span>${m.compute_ms || 0} ms</span>`;

    const rerender = (idx) => {
      state.planSelectedIdx = idx;
      renderRouteCards($("plan-results"), state.planOptions, state.planSelectedIdx, rerender, {
        origin: state.planOrigin,
        dest: state.planDest,
        defaultTime: depTime,
      });
    };
    rerender(0);
  } catch (err) {
    statusEl.textContent = err.message || "Error al estimar la ruta.";
  } finally {
    btn.disabled = false;
    btn.textContent = "ESTIMAR MULTITRAYECTO";
  }
}

$("btn-plan-calc").addEventListener("click", calculatePlannedRoute);

// ---------- Favorites (View 3 + Quick Strip) ----------

async function loadFavorites() {
  const local = loadFavsMirror();
  try {
    const server = await apiFetch("/api/favorites");
    // Merge server favorites with local mirror (protects against Render free-tier sleep)
    const serverPlaces = server.places || [];
    const serverRoutes = server.routes || [];
    state.favPlaces = serverPlaces.length ? serverPlaces : local.places;
    state.favRoutes = serverRoutes.length ? serverRoutes : local.routes;
    saveFavsMirror();
  } catch {
    state.favPlaces = local.places;
    state.favRoutes = local.routes;
  }
  renderRoutePlacesStrip();
  renderFavorites();
}

function renderRoutePlacesStrip() {
  const strip = $("route-places-strip");
  if (!state.favPlaces.length) {
    strip.classList.add("hidden");
    return;
  }
  strip.classList.remove("hidden");
  strip.innerHTML = state.favPlaces
    .map(
      (p, idx) =>
        `<button class="place-chip" type="button" data-idx="${idx}" title="Fijar como destino">${escapeHtml(p.label)}</button>`
    )
    .join("");
  strip.querySelectorAll(".place-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = state.favPlaces[Number(btn.dataset.idx)];
      applyDest({ lat: p.lat, lon: p.lon, name: p.address, portal: "" });
    });
  });
}

function renderFavorites() {
  const routesEl = $("fav-routes-list");
  if (!state.favRoutes.length) {
    routesEl.innerHTML = `<div class="empty-box"><p class="empty-desc">Aún no tienes trayectos favoritos. Pulsa "+ AÑADIR" o guarda cualquier ruta tras calcularla.</p></div>`;
  } else {
    routesEl.innerHTML = state.favRoutes
      .map(
        (r, idx) => `
        <div class="fav-card" data-route-idx="${idx}">
          <div class="fav-top">
            <div>
              <div class="fav-title">${escapeHtml(r.name)}</div>
              <div class="fav-sub">${escapeHtml(r.origin_name)} &rarr; ${escapeHtml(r.dest_name)}${
                r.default_time ? ` · Habitual ${escapeHtml(r.default_time)}` : ""
              }</div>
            </div>
            <button class="btn-mini btn-del-fav-route" data-id="${r.id}" type="button" title="Eliminar">${ICONS.trash}</button>
          </div>
          <div class="fav-live-box hidden" id="fav-live-${idx}"></div>
          <div class="fav-actions">
            <button class="btn-primary btn-check-fav-now" data-idx="${idx}" type="button">ESTADO AHORA</button>
            <button class="btn-secondary btn-open-fav-route" data-idx="${idx}" type="button">ABRIR EN RUTA</button>
            <button class="btn-secondary btn-plan-fav-route" data-idx="${idx}" type="button">PLANIFICAR HORA</button>
          </div>
        </div>`
      )
      .join("");

    routesEl.querySelectorAll(".btn-check-fav-now").forEach((b) => {
      b.addEventListener("click", () => checkFavoriteNow(Number(b.dataset.idx)));
    });
    routesEl.querySelectorAll(".btn-open-fav-route").forEach((b) => {
      b.addEventListener("click", () => {
        const r = state.favRoutes[Number(b.dataset.idx)];
        applyOrigin({ lat: r.origin_lat, lon: r.origin_lon, name: r.origin_name, portal: "" });
        applyDest({ lat: r.dest_lat, lon: r.dest_lon, name: r.dest_name, portal: "" });
        switchView("route");
        calculateLiveRoute();
      });
    });
    routesEl.querySelectorAll(".btn-plan-fav-route").forEach((b) => {
      b.addEventListener("click", () => {
        const r = state.favRoutes[Number(b.dataset.idx)];
        state.planOrigin = { lat: r.origin_lat, lon: r.origin_lon, name: r.origin_name, portal: "" };
        state.planDest = { lat: r.dest_lat, lon: r.dest_lon, name: r.dest_name, portal: "" };
        $("plan-origin-input").value = r.origin_name;
        $("plan-dest-input").value = r.dest_name;
        if (r.default_time) $("plan-time").value = r.default_time;
        switchView("plan");
        calculatePlannedRoute();
      });
    });
    routesEl.querySelectorAll(".btn-del-fav-route").forEach((b) => {
      b.addEventListener("click", async () => {
        const id = Number(b.dataset.id);
        await apiFetch(`/api/favorites/routes/${id}`, { method: "DELETE" }).catch(() => {});
        state.favRoutes = state.favRoutes.filter((x) => x.id !== id);
        saveFavsMirror();
        renderFavorites();
      });
    });
  }

  const placesEl = $("fav-places-list");
  if (!state.favPlaces.length) {
    placesEl.innerHTML = `<div class="empty-box"><p class="empty-desc">Añade tus direcciones habituales (Casa, Trabajo...) con calle y portal para usarlas en un toque.</p></div>`;
  } else {
    placesEl.innerHTML = state.favPlaces
      .map(
        (p, idx) => `
        <div class="fav-card">
          <div class="fav-top">
            <div>
              <div class="fav-title">${escapeHtml(p.label)}</div>
              <div class="fav-sub">${escapeHtml(p.address)}</div>
            </div>
            <button class="btn-mini btn-del-fav-place" data-id="${p.id}" type="button" title="Eliminar">${ICONS.trash}</button>
          </div>
          <div class="fav-actions">
            <button class="btn-secondary btn-place-origin" data-idx="${idx}" type="button">COMO ORIGEN</button>
            <button class="btn-secondary btn-place-dest" data-idx="${idx}" type="button">COMO DESTINO</button>
          </div>
        </div>`
      )
      .join("");

    placesEl.querySelectorAll(".btn-place-origin").forEach((b) => {
      b.addEventListener("click", () => {
        const p = state.favPlaces[Number(b.dataset.idx)];
        applyOrigin({ lat: p.lat, lon: p.lon, name: p.address, portal: "" });
        switchView("route");
      });
    });
    placesEl.querySelectorAll(".btn-place-dest").forEach((b) => {
      b.addEventListener("click", () => {
        const p = state.favPlaces[Number(b.dataset.idx)];
        applyDest({ lat: p.lat, lon: p.lon, name: p.address, portal: "" });
        switchView("route");
      });
    });
    placesEl.querySelectorAll(".btn-del-fav-place").forEach((b) => {
      b.addEventListener("click", async () => {
        const id = Number(b.dataset.id);
        await apiFetch(`/api/favorites/places/${id}`, { method: "DELETE" }).catch(() => {});
        state.favPlaces = state.favPlaces.filter((x) => x.id !== id);
        saveFavsMirror();
        renderRoutePlacesStrip();
        renderFavorites();
      });
    });
  }
}

async function checkFavoriteNow(idx) {
  const r = state.favRoutes[idx];
  const box = $(`fav-live-${idx}`);
  if (!r || !box) return;
  box.classList.remove("hidden");
  box.textContent = "Consultando SAE y tráfico en vivo...";
  try {
    const params = new URLSearchParams({
      origin_lat: r.origin_lat,
      origin_lon: r.origin_lon,
      dest_lat: r.dest_lat,
      dest_lon: r.dest_lon,
    });
    const data = await apiFetch(`/api/route?${params}`);
    const best = (data.options || [])[0];
    if (!best) {
      box.textContent = "Sin rutas disponibles ahora.";
      return;
    }
    box.innerHTML = `<strong>MEJOR AHORA: ${Math.round(best.total_min)} min</strong> (${best.departure_time} &rarr; ${best.arrival_time})<br>${escapeHtml(best.summary)}${
      best.traffic_delay_min > 0 ? `<br>Retraso tráfico: +${best.traffic_delay_min} min` : ""
    }`;
  } catch (err) {
    box.textContent = err.message;
  }
}

$("btn-refresh-all-favs").addEventListener("click", () => {
  state.favRoutes.forEach((_, idx) => checkFavoriteNow(idx));
});

$("btn-toggle-add-route").addEventListener("click", () => {
  $("form-add-fav-route").classList.toggle("hidden");
});
$("btn-cancel-add-route").addEventListener("click", () => {
  $("form-add-fav-route").classList.add("hidden");
});

$("form-add-fav-route").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const orig = await ensureResolved(state.favFormOrigin, $("fav-route-origin"), $("fav-route-origin-portal"));
    const dest = await ensureResolved(state.favFormDest, $("fav-route-dest"), $("fav-route-dest-portal"));
    if (!orig || !dest) {
      alert("Selecciona origen y destino válidos en València.");
      return;
    }
    const res = await apiFetch("/api/favorites/routes", {
      method: "POST",
      body: JSON.stringify({
        name: $("fav-route-name").value.trim(),
        origin_name: orig.name,
        origin_lat: orig.lat,
        origin_lon: orig.lon,
        dest_name: dest.name,
        dest_lat: dest.lat,
        dest_lon: dest.lon,
        default_time: $("fav-route-time").value || null,
      }),
    });
    state.favRoutes.unshift(res.route);
    saveFavsMirror();
    e.target.reset();
    state.favFormOrigin = null;
    state.favFormDest = null;
    $("form-add-fav-route").classList.add("hidden");
    renderFavorites();
  } catch (err) {
    alert(err.message);
  }
});

$("btn-toggle-add-place").addEventListener("click", () => {
  $("form-add-fav-place").classList.toggle("hidden");
});
$("btn-cancel-add-place").addEventListener("click", () => {
  $("form-add-fav-place").classList.add("hidden");
});

$("form-add-fav-place").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const loc = await ensureResolved(state.favFormPlace, $("fav-place-addr"), $("fav-place-portal"));
    if (!loc) {
      alert("Introduce una dirección válida en València.");
      return;
    }
    const res = await apiFetch("/api/favorites/places", {
      method: "POST",
      body: JSON.stringify({
        label: $("fav-place-label").value.trim(),
        address: loc.name,
        lat: loc.lat,
        lon: loc.lon,
      }),
    });
    state.favPlaces.unshift(res.place);
    saveFavsMirror();
    e.target.reset();
    state.favFormPlace = null;
    $("form-add-fav-place").classList.add("hidden");
    renderRoutePlacesStrip();
    renderFavorites();
  } catch (err) {
    alert(err.message);
  }
});

// ---------- Optional Map Modal (No API Key, Clean OSM + Positron Monochrome) ----------

function ensureMapInitialized() {
  if (state.map) return true;
  if (typeof L === "undefined") {
    alert("No se pudo cargar la librería del mapa. Comprueba tu conexión.");
    return false;
  }
  state.map = L.map("map-container", { zoomControl: true }).setView(VALENCIA_CENTER, 14);

  // Standard OpenStreetMap tiles (zero API key required, styled monochrome via CSS) with Carto fallback
  const primaryTiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: "&copy; OpenStreetMap contributors",
    maxZoom: 19,
  });
  let switchedFallback = false;
  primaryTiles.on("tileerror", () => {
    if (!switchedFallback) {
      switchedFallback = true;
      L.tileLayer("https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png", {
        attribution: "&copy; OpenStreetMap &copy; CARTO",
        subdomains: "abcd",
        maxZoom: 19,
      }).addTo(state.map);
    }
  });
  primaryTiles.addTo(state.map);

  state.mapTrafficLayer = L.layerGroup();
  state.mapStopsLayer = L.layerGroup();
  state.mapRouteLayer = L.layerGroup().addTo(state.map);
  state.mapPickLayer = L.layerGroup().addTo(state.map);

  state.map.on("click", (e) => {
    if (!state.mapPickTarget) return;
    const { lat, lng } = e.latlng;
    state.mapPickedPoint = { lat, lon: lng };
    state.mapPickLayer.clearLayers();
    L.circleMarker([lat, lng], {
      radius: 8,
      fillColor: "#0a0a0a",
      color: "#ffffff",
      weight: 3,
      fillOpacity: 1,
    }).addTo(state.mapPickLayer);
    $("map-pick-coords").textContent = `${lat.toFixed(5)}, ${lng.toFixed(5)}`;
    $("btn-confirm-map-pick").disabled = false;
  });
  return true;
}

function openMapModalBase(title, pickTarget = null) {
  $("map-modal-title").textContent = title;
  state.mapPickTarget = pickTarget;
  state.mapPickedPoint = null;
  $("map-pick-footer").classList.toggle("hidden", !pickTarget);
  $("map-pick-coords").textContent = "Toca un punto en el mapa";
  $("btn-confirm-map-pick").disabled = true;

  $("map-modal").classList.remove("hidden");
  if (!ensureMapInitialized()) {
    $("map-modal").classList.add("hidden");
    return false;
  }
  state.mapRouteLayer.clearLayers();
  state.mapPickLayer.clearLayers();

  // Critical for Leaflet inside toggled modal on mobile Safari
  setTimeout(() => {
    state.map.invalidateSize();
  }, 80);
  return true;
}

function openPickMapModal(target) {
  if (!openMapModalBase(target === "origin" ? "ELEGIR ORIGEN" : "ELEGIR DESTINO", target)) return;
  const focus = target === "origin" ? state.origin : state.dest || state.origin;
  if (focus) {
    state.map.setView([focus.lat, focus.lon], 15);
  } else {
    state.map.setView(VALENCIA_CENTER, 14);
  }
}

function openRouteMapModal(option, origin, dest) {
  openMapModalBase("MAPA DE RUTA", null);
  const allCoords = [];

  if (origin) {
    L.circleMarker([origin.lat, origin.lon], {
      radius: 7,
      fillColor: "#ffffff",
      color: "#0a0a0a",
      weight: 3,
      fillOpacity: 1,
    })
      .bindPopup(`<b>ORIGEN</b><br>${escapeHtml(origin.name)}`)
      .addTo(state.mapRouteLayer);
  }
  if (dest) {
    L.circleMarker([dest.lat, dest.lon], {
      radius: 7,
      fillColor: "#0a0a0a",
      color: "#ffffff",
      weight: 3,
      fillOpacity: 1,
    })
      .bindPopup(`<b>DESTINO</b><br>${escapeHtml(dest.name)}`)
      .addTo(state.mapRouteLayer);
  }

  for (const leg of option.legs || []) {
    if (!leg.coords || leg.coords.length < 2) continue;
    allCoords.push(...leg.coords);
    if (leg.type === "walk") {
      L.polyline(leg.coords, {
        color: "#525252",
        weight: 3.5,
        dashArray: "5 7",
        opacity: 0.9,
      }).addTo(state.mapRouteLayer);
    } else if (leg.type === "bus") {
      L.polyline(leg.coords, { color: "#ffffff", weight: 7, opacity: 0.9 }).addTo(state.mapRouteLayer);
      L.polyline(leg.coords, { color: "#0a0a0a", weight: 4.5, opacity: 1 }).addTo(state.mapRouteLayer);

      L.circleMarker(leg.coords[0], {
        radius: 6,
        fillColor: "#ffffff",
        color: "#0a0a0a",
        weight: 2.5,
        fillOpacity: 1,
      })
        .bindPopup(`<b>Subir: ${escapeHtml(leg.from_name)}</b><br>Líneas: ${escapeHtml(leg.common_lines.join(", "))}`)
        .addTo(state.mapRouteLayer);

      L.circleMarker(leg.coords[leg.coords.length - 1], {
        radius: 6,
        fillColor: "#0a0a0a",
        color: "#ffffff",
        weight: 2.5,
        fillOpacity: 1,
      })
        .bindPopup(`<b>Bajar: ${escapeHtml(leg.to_name)}</b>`)
        .addTo(state.mapRouteLayer);
    }
  }

  setTimeout(() => {
    state.map.invalidateSize();
    if (allCoords.length >= 2) {
      state.map.fitBounds(L.latLngBounds(allCoords), { padding: [32, 32] });
    }
  }, 100);
}

$("btn-pick-origin-map").addEventListener("click", () => openPickMapModal("origin"));
$("btn-pick-dest-map").addEventListener("click", () => openPickMapModal("dest"));
$("btn-close-map").addEventListener("click", () => $("map-modal").classList.add("hidden"));

$("btn-confirm-map-pick").addEventListener("click", () => {
  if (!state.mapPickedPoint || !state.mapPickTarget) return;
  const loc = {
    lat: state.mapPickedPoint.lat,
    lon: state.mapPickedPoint.lon,
    name: `Punto mapa (${state.mapPickedPoint.lat.toFixed(4)}, ${state.mapPickedPoint.lon.toFixed(4)})`,
    portal: "",
  };
  if (state.mapPickTarget === "origin") applyOrigin(loc);
  else applyDest(loc);
  $("map-modal").classList.add("hidden");
});

$("btn-map-traffic").addEventListener("click", async () => {
  state.mapTrafficOn = !state.mapTrafficOn;
  $("btn-map-traffic").classList.toggle("active", state.mapTrafficOn);
  if (!state.map) return;
  if (state.mapTrafficOn) {
    try {
      const data = await apiFetch("/api/traffic");
      state.mapTrafficLayer.clearLayers();
      L.geoJSON(data.geojson, {
        style: (feat) => {
          const est = feat.properties?.estado;
          // Monochrome intensity + clear dashed cut indicator
          const color =
            est === 3 || est === 8
              ? "#0a0a0a"
              : est === 2 || est === 7
              ? "#262626"
              : est === 1 || est === 6
              ? "#737373"
              : "#a3a3a3";
          return {
            color,
            weight: est === 2 || est === 3 || est === 7 || est === 8 ? 4.5 : 2.5,
            dashArray: est === 3 || est === 8 ? "4 4" : null,
            opacity: est === null || est === 4 || est === 9 ? 0.2 : 0.85,
          };
        },
        onEachFeature: (feat, layer) => {
          const p = feat.properties || {};
          const labels = { 0: "Fluido", 1: "Denso", 2: "Congestionado", 3: "Cortado", 5: "Fluido", 6: "Denso", 7: "Congestionado", 8: "Cortado" };
          layer.bindPopup(`<b>${escapeHtml(p.denominacion || "Tramo")}</b><br>Estado: ${labels[p.estado] || "Sin datos"}`);
        },
      }).addTo(state.mapTrafficLayer);
      state.mapTrafficLayer.addTo(state.map);
    } catch {}
  } else {
    state.map.removeLayer(state.mapTrafficLayer);
  }
});

$("btn-map-stops").addEventListener("click", async () => {
  state.mapStopsOn = !state.mapStopsOn;
  $("btn-map-stops").classList.toggle("active", state.mapStopsOn);
  if (!state.map) return;
  if (state.mapStopsOn) {
    try {
      const c = state.map.getCenter();
      const data = await apiFetch(`/api/stops/nearby?lat=${c.lat}&lon=${c.lng}&radius_m=600&limit=18`);
      state.mapStopsLayer.clearLayers();
      for (const s of data.stops || []) {
        const mk = L.circleMarker([s.lat, s.lon], {
          radius: 5,
          fillColor: "#ffffff",
          color: "#0a0a0a",
          weight: 2,
          fillOpacity: 1,
        });
        mk.bindPopup(`<b>Parada ${s.stop_id}</b><br>${escapeHtml(s.name)}<br><small>Cargando SAE...</small>`);
        mk.on("click", async () => {
          try {
            const sae = await apiFetch(`/api/stops/${s.stop_id}/sae`);
            const rows = (sae.arrivals || [])
              .slice(0, 6)
              .map((a) => `<div><b>L${escapeHtml(a.line)}</b> ${escapeHtml(a.destination)} — <b>${escapeHtml(a.raw_text)}</b></div>`)
              .join("");
            mk.setPopupContent(
              `<b>Parada ${s.stop_id} · ${escapeHtml(s.name)}</b><br>${rows || "Sin estimaciones ahora"}`
            );
          } catch {}
        });
        mk.addTo(state.mapStopsLayer);
      }
      state.mapStopsLayer.addTo(state.map);
    } catch {}
  } else {
    state.map.removeLayer(state.mapStopsLayer);
  }
});

// ---------- Bootstrap ----------

async function initAfterLogin() {
  initPlanDefaults();
  await initSmartGps();
  await loadFavorites();
}

async function bootstrap() {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
  try {
    const me = await apiFetch("/api/auth/me");
    if (me.authenticated && me.user) {
      showAppShell(me.user);
      return;
    }
  } catch {}
  showAuthGate();
}

bootstrap();
