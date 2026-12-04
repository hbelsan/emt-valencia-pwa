"""Bilingual (Castellano / Valencià) & House-Number Geocoder for València.

Solves:
- Street-type equivalence: Calle / C/ <-> Carrer, Avenida / Av. <-> Avinguda,
  Plaza / Pl. <-> Plaça, Paseo <-> Passeig, Camino <-> Camí.
- Exact house/portal number resolution (e.g. "Calle Escolano 19" or separate
  `portal` field) using Nominatim (`addressdetails=1`, bounded to València)
  combined with Photon for POIs/tram stops and instant local EMT stop matching.
"""

import asyncio
import json
import math
import re
import unicodedata
from typing import Dict, List, Optional, Tuple

import httpx

from backend.config import VALENCIA_BBOX

# Bilingual street prefix rules (pattern -> (castellano, valenciano))
PREFIX_RULES = [
    (r"^(?:calle|c\/|c\.|carrer)\s+(?:de\s+la\s+|de\s+l'|del\s+|d'|de\s+|dels\s+|de\s+les\s+)?", "Calle", "Carrer"),
    (r"^(?:avenida|avda\.?|av\.?|avinguda)\s+(?:de\s+la\s+|de\s+l'|del\s+|d'|de\s+|dels\s+|de\s+les\s+)?", "Avenida", "Avinguda"),
    (r"^(?:plaza|pl\.?|pla[cç]a)\s+(?:de\s+la\s+|de\s+l'|del\s+|d'|de\s+|dels\s+|de\s+les\s+)?", "Plaza", "Plaça"),
    (r"^(?:paseo|passeig)\s+(?:de\s+la\s+|de\s+l'|del\s+|d'|de\s+)?", "Paseo", "Passeig"),
    (r"^(?:camino|cam[ií])\s+(?:de\s+la\s+|del\s+|d'|de\s+)?", "Camino", "Camí"),
]


def _strip_accents(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn"
    )


def parse_query_and_portal(raw_query: str, explicit_portal: Optional[str] = None) -> Tuple[str, str, Optional[str], Optional[str]]:
    """Parse user query into (clean_query, core_street_name, portal_number, detected_kind).

    Examples:
      "Calle Escolano 19" -> ("Calle Escolano 19", "Escolano", "19", "Carrer")
      "Carrer de Colón, nº 42" -> ("Carrer de Colón 42", "Colón", "42", "Carrer")
      "La Cadena" -> ("La Cadena", "La Cadena", None, None)
    """
    q = " ".join(raw_query.strip().split())
    portal = (explicit_portal or "").strip() or None

    # Extract trailing portal number like "19", ", 19", "nº 19", "num 19", "19B"
    if not portal:
        m = re.search(r"(?:,|\s)+(?:n[º°o\.]*|num\.?)?\s*(\d{1,4}[a-zA-Z]?)\s*$", q, re.IGNORECASE)
        if m:
            # Make sure it's not a postal code (5 digits) or standalone stop ID
            candidate = m.group(1)
            prefix_part = q[: m.start()].strip(" ,")
            if len(prefix_part) >= 2:
                portal = candidate
                q_without_num = prefix_part
            else:
                q_without_num = q
        else:
            q_without_num = q
    else:
        # Remove duplicate trailing portal if already typed in q
        q_without_num = re.sub(
            rf"(?:,|\s)+(?:n[º°o\.]*|num\.?)?\s*{re.escape(portal)}\s*$",
            "",
            q,
            flags=re.IGNORECASE,
        ).strip(" ,")

    core = q_without_num
    val_prefix = None
    for pat, _es, val in PREFIX_RULES:
        m = re.match(pat, q_without_num, flags=re.IGNORECASE)
        if m:
            core = q_without_num[m.end() :].strip()
            val_prefix = val
            break

    return q, core, portal, val_prefix


def _format_nominatim_item(item: dict, requested_portal: Optional[str]) -> Optional[dict]:
    try:
        lat = float(item["lat"])
        lon = float(item["lon"])
    except (KeyError, ValueError, TypeError):
        return None

    if not (
        VALENCIA_BBOX["min_lat"] <= lat <= VALENCIA_BBOX["max_lat"]
        and VALENCIA_BBOX["min_lon"] <= lon <= VALENCIA_BBOX["max_lon"]
    ):
        return None

    addr = item.get("address") or {}
    road = addr.get("road") or addr.get("pedestrian") or addr.get("footway") or addr.get("square") or ""
    house = addr.get("house_number") or ""
    name = item.get("name") or ""
    suburb = addr.get("suburb") or addr.get("city_district") or addr.get("neighbourhood") or addr.get("quarter") or ""
    city = addr.get("city") or addr.get("town") or addr.get("municipality") or "València"

    if road and house:
        label = f"{road}, {house}"
    elif road:
        label = road
    elif name:
        label = name
    else:
        label = (item.get("display_name") or "").split(",")[0].strip()

    if not label:
        return None

    sub_parts = [p for p in (name if (name and name != road and name not in label) else "", suburb, city) if p]
    has_exact_portal = bool(house) and (not requested_portal or house.lower() == requested_portal.lower())

    return {
        "label": label,
        "sublabel": ", ".join(dict.fromkeys(sub_parts)) or "València",
        "street": road or name or label,
        "portal": house or None,
        "exact_portal": has_exact_portal,
        "lat": lat,
        "lon": lon,
        "kind": "address" if road else "place",
        "score": 100 if has_exact_portal else (75 if road else 60),
    }


def _format_photon_item(feat: dict, requested_portal: Optional[str]) -> Optional[dict]:
    coords = (feat.get("geometry") or {}).get("coordinates")
    props = feat.get("properties") or {}
    if not coords or len(coords) < 2:
        return None
    lon, lat = float(coords[0]), float(coords[1])
    if not (
        VALENCIA_BBOX["min_lat"] <= lat <= VALENCIA_BBOX["max_lat"]
        and VALENCIA_BBOX["min_lon"] <= lon <= VALENCIA_BBOX["max_lon"]
    ):
        return None

    name = (props.get("name") or "").strip()
    street = (props.get("street") or "").strip()
    house = (props.get("housenumber") or "").strip()
    district = (props.get("district") or props.get("locality") or props.get("city") or "València").strip()

    if street and house:
        label = f"{street}, {house}"
    elif name and house:
        label = f"{name}, {house}"
    elif name:
        label = name
    elif street:
        label = street
    else:
        return None

    sub_parts = [p for p in (street if (street and street not in label) else "", district) if p]
    has_exact_portal = bool(house) and (not requested_portal or house.lower() == requested_portal.lower())

    return {
        "label": label,
        "sublabel": ", ".join(dict.fromkeys(sub_parts)) or "València",
        "street": street or name or label,
        "portal": house or None,
        "exact_portal": has_exact_portal,
        "lat": lat,
        "lon": lon,
        "kind": "address" if street else "place",
        "score": 95 if has_exact_portal else (65 if street else 55),
    }


async def search_valencia_places(
    client: httpx.AsyncClient,
    stops: Dict[str, dict],
    query: str,
    portal: Optional[str] = None,
) -> List[dict]:
    """Search EMT stops, València bilingual street addresses + portal numbers, and POIs."""
    clean_q, core, num, val_prefix = parse_query_and_portal(query, portal)
    q_norm = _strip_accents(clean_q).lower()
    core_norm = _strip_accents(core).lower()

    results: List[dict] = []

    # 1. Local EMT & Metrovalencia (FGV) stop/station matches (instant, accent-insensitive)
    if not num:
        fgv_hits = 0
        emt_hits = 0
        for sid, s in stops.items():
            sname_norm = _strip_accents(s["name"]).lower()
            is_fgv = s.get("agency") == "FGV"
            if q_norm == sid.lower() or q_norm == s.get("code", "").lower() or (len(core_norm) >= 2 and core_norm in sname_norm):
                if is_fgv and fgv_hits < 3:
                    mode_lbl = "Tranvía" if s.get("mode") == "tram" else ("Metro / Tranvía" if s.get("mode") == "metro_tram" else "Metro")
                    results.append(
                        {
                            "label": f"{mode_lbl} · {s['name']}",
                            "sublabel": f"Metrovalencia · Líneas {', '.join(s.get('lines', [])[:6])}",
                            "street": s["name"],
                            "portal": None,
                            "exact_portal": False,
                            "lat": s["lat"],
                            "lon": s["lon"],
                            "kind": "metro",
                            "score": 110 if core_norm == sname_norm else 85,
                        }
                    )
                    fgv_hits += 1
                elif not is_fgv and emt_hits < 2:
                    results.append(
                        {
                            "label": f"Parada {sid} · {s['name']}",
                            "sublabel": f"EMT Bus · Líneas {', '.join(s.get('lines', [])[:6])}",
                            "street": s["name"],
                            "portal": None,
                            "exact_portal": False,
                            "lat": s["lat"],
                            "lon": s["lon"],
                            "kind": "stop",
                            "score": 95 if q_norm == sid else 68,
                        }
                    )
                    emt_hits += 1
                if fgv_hits >= 3 and emt_hits >= 2:
                    break

    # Build bilingual Nominatim queries so "Calle Escolano 19" and "Carrer d'Escolano 19" return identical results
    viewbox = f"{VALENCIA_BBOX['min_lon']},{VALENCIA_BBOX['max_lat']},{VALENCIA_BBOX['max_lon']},{VALENCIA_BBOX['min_lat']}"
    nom_headers = {
        "User-Agent": "EMTValenciaPrivateRouter/2.0 (valencia-transit-app)",
        "Accept-Language": "es,ca;q=0.9",
    }

    nom_queries = []
    if num:
        # Free-form Nominatim queries handle Spanish/Valencian articles ("de", "d'", "del")
        # and exact house numbers much more reliably than strict `street=` matching.
        nom_queries.append({"q": f"{core} {num}, València, Spain"})
        if val_prefix:
            nom_queries.append({"q": f"{val_prefix} {core} {num}, València, Spain"})
    else:
        nom_queries.append({"q": f"{core}, València, Spain"})
        if val_prefix:
            nom_queries.append({"q": f"{val_prefix} {core}, València, Spain"})

    async def _fetch_nominatim(params_extra: dict) -> List[dict]:
        params = {
            "format": "jsonv2",
            "addressdetails": 1,
            "bounded": 1,
            "viewbox": viewbox,
            "limit": 6,
            **params_extra,
        }
        try:
            resp = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params=params,
                headers=nom_headers,
            )
            if resp.status_code == 200:
                out = []
                for item in resp.json():
                    fmt = _format_nominatim_item(item, num)
                    if fmt:
                        out.append(fmt)
                return out
        except Exception:
            pass
        return []

    async def _fetch_photon(q_str: str) -> List[dict]:
        try:
            resp = await client.get(
                "https://photon.komoot.io/api/",
                params={
                    "q": q_str,
                    "lat": 39.4699,
                    "lon": -0.3763,
                    "bbox": f"{VALENCIA_BBOX['min_lon']},{VALENCIA_BBOX['min_lat']},{VALENCIA_BBOX['max_lon']},{VALENCIA_BBOX['max_lat']}",
                    "limit": 6,
                },
            )
            if resp.status_code == 200:
                out = []
                for f in resp.json().get("features", []):
                    fmt = _format_photon_item(f, num)
                    if fmt:
                        out.append(fmt)
                return out
        except Exception:
            pass
        return []

    async def _fetch_cartociudad(q_str: str) -> List[dict]:
        """Official Spanish IGN CartoCiudad geocoder (exact Catastro portal coordinates)."""
        try:
            resp = await client.get(
                "https://www.cartociudad.es/geocoder/api/geocoder/findJsonp",
                params={"q": f"{q_str}, Valencia"},
            )
            if resp.status_code != 200:
                return []
            txt = resp.text.strip()
            if txt.startswith("callback(") and txt.endswith(")"):
                txt = txt[len("callback(") : -1]
            obj = json.loads(txt)
            lat = obj.get("lat")
            lon = obj.get("lng")
            if lat is None or lon is None:
                return []
            lat, lon = float(lat), float(lon)
            if not (
                VALENCIA_BBOX["min_lat"] <= lat <= VALENCIA_BBOX["max_lat"]
                and VALENCIA_BBOX["min_lon"] <= lon <= VALENCIA_BBOX["max_lon"]
            ):
                return []
            tip = (obj.get("tip_via") or "").title()
            addr = (obj.get("address") or "").title()
            pnum = obj.get("portalNumber")
            pnum_str = str(pnum) if (pnum is not None and not obj.get("noNumber")) else None
            muni = obj.get("muni") or obj.get("poblacion") or "València"
            cp = obj.get("postalCode") or ""
            street_full = f"{tip} {addr}".strip() if tip else addr
            if not street_full:
                return []
            label = f"{street_full}, {pnum_str}" if pnum_str else street_full
            sub = f"{cp} {muni}".strip()
            is_exact_portal = bool(pnum_str) and obj.get("type") == "portal"
            return [
                {
                    "label": label,
                    "sublabel": sub,
                    "street": street_full,
                    "portal": pnum_str,
                    "exact_portal": is_exact_portal,
                    "lat": lat,
                    "lon": lon,
                    "kind": "address",
                    "score": 130 if is_exact_portal else 85,
                }
            ]
        except Exception:
            return []

    photon_q = f"{val_prefix} {core} {num}".strip() if (val_prefix and num) else (f"{core} {num}".strip() if num else clean_q)
    tasks = [_fetch_nominatim(nq) for nq in nom_queries[:2]]
    tasks.append(_fetch_photon(photon_q))
    if num or val_prefix:
        cc_q = f"{core} {num}".strip() if num else core
        tasks.append(_fetch_cartociudad(cc_q))

    batches = await asyncio.gather(*tasks, return_exceptions=True)
    for b in batches:
        if isinstance(b, list):
            results.extend(b)

    # Score relevance: strongly reward matching street tokens & València city proper
    core_tokens = [t for t in re.split(r"[^a-z0-9]+", core_norm) if len(t) >= 2]
    for r in results:
        lbl_norm = _strip_accents(r["label"]).lower()
        sub_norm = _strip_accents(r["sublabel"]).lower()
        if core_norm and core_norm in lbl_norm:
            r["score"] += 45
        elif core_tokens:
            matched = sum(1 for t in core_tokens if t in lbl_norm)
            if matched == len(core_tokens):
                r["score"] += 35
            elif matched > 0:
                r["score"] += 15 * (matched / len(core_tokens))
            else:
                r["score"] -= 50  # Penalize fuzzy mismatches (e.g. Escalante vs Escolano)
        if "valencia" in sub_norm:
            r["score"] += 15

    # Sort by score desc and deduplicate close coordinates / identical labels
    results.sort(key=lambda x: x["score"], reverse=True)
    deduped: List[dict] = []
    for r in results:
        r_lbl = _strip_accents(r["label"]).lower()
        duplicate = False
        for existing in deduped:
            e_lbl = _strip_accents(existing["label"]).lower()
            close_geo = abs(r["lat"] - existing["lat"]) < 0.00025 and abs(r["lon"] - existing["lon"]) < 0.00025
            if r_lbl == e_lbl or (close_geo and r["portal"] == existing["portal"]):
                duplicate = True
                break
        if not duplicate:
            deduped.append({k: v for k, v in r.items() if k != "score"})
        if len(deduped) >= 8:
            break

    return deduped
