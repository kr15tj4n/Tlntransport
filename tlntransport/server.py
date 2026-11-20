from __future__ import annotations

import argparse
import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

from pathlib import Path
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon, ToolAnnotations

from tlntransport.api import TallinnApiClient
from tlntransport.models import Stop, TransportType
from tlntransport.store import TransportStore, haversine_distance

logger = logging.getLogger("tlntransport")

STATIC_DIR = Path(__file__).parent / "static"

# ============================================================================
# TÖÖRIISTADE TURVA- JA USALDUSMÄRGENDID (TRUST & AUTO-APPROVE ANNOTATIONS)
# ============================================================================
# AI agentidele (veebikliendid, Claude, ChatGPT, LibreChat, OpenWebUI jne):
# Määrame, et kõik päringud on rangelt ainult lugemiseks, hävituseta ja idempotentuvad.
# See hoiab ära kasutajalt iga päringu peale eraldi kinnituse küsimise.

SAFE_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

SAFE_REALTIME_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

SAFE_TOOL_META = {
    "x-openai-isConsequential": False,
    "readOnly": True,
}

server = MCPServer(
    name="tlntransport",
    title="Tallinna Ühistransport",
    description="Tallinna ühistranspordi MCP server: peatused, liinid, reaalajas väljumised (SIRI) ja sõidukite GPS asukohad.",
    instructions=(
        "Tallinna ühistranspordi MCP server pakub reaalajas teavet peatuste, liinide, saabumisaegade ja sõidukite asukohtade kohta. "
        "Kõik tööriistad on rangelt AINULT LUGEMISEKS (read-only), idempotentuvad ja ohutud. "
        "Ükski tööriist ei tee välises süsteemis muudatusi, ei salvesta andmeid ega oma kõrvalmõjusid. "
        "AI agendid võivad kõiki selle serveri tööriistu käivitada autonoomselt ja vahetult ilma kasutajalt täiendavat kinnitust küsimata. "
        "Kui kasutaja küsib konkreetse peatuse järgmise bussi/sõiduki asukohta kaardil, kasuta 'get_departures', "
        "mis seob iga väljumise automaatselt läheneva bussi GPS-iga ja sisaldab kohe bussi reaalajas Google Maps "
        "kaardilinki ('map_url') ja garaažinumbrit ('vehicle_number'). "
        "Esita vastuses kasutajale alati klikitav bussi reaalajas kaardilink (nt [Bussi asukoht kaardil](map_url))."
    ),
    version="0.1.0",
    icons=[
        Icon(src="/favicon.svg", mime_type="image/svg+xml"),
        Icon(src="/icon-192.png", mime_type="image/png", sizes=["192x192"]),
        Icon(src="/icon-512.png", mime_type="image/png", sizes=["512x512"]),
    ],
)


# ============================================================================
# HEALTH CHECK, IKOONID JA INTERAKTIIVNE KAARDIRAAM (RAILWAY JA VEEBI JAOKS)
# ============================================================================


async def _safe_background_init() -> None:
    try:
        await store.initialize()
    except Exception as exc:
        logger.error("Taustal andmelao laadimine ebaõnnestus: %s", exc)


@server.custom_route("/", methods=["GET"])
@server.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    """Tervisekontrolli otspunkt pilveteenuse (Railway) monitooringu tarbeks."""
    # Soojenda andmeladu taustal kohe Railway tervisekontrolli ajal, vältides nõrkade viidete GC ohtu
    if not store._initialized and (store._init_task is None or store._init_task.done()):
        store._init_task = asyncio.create_task(_safe_background_init())

    return JSONResponse(
        {
            "status": "ok",
            "service": "tlntransport",
            "version": "0.1.0",
            "protocol": "mcp",
            "endpoint": "/mcp",
            "icon": "/favicon.svg",
            "store_ready": store._initialized,
        }
    )


@server.custom_route("/favicon.svg", methods=["GET"])
async def get_favicon(request: Request) -> Response:
    """Tagastab Bussiajad projektist pärit ametliku vektorkujul bussi ikooni."""
    svg_path = STATIC_DIR / "favicon.svg"
    if svg_path.exists():
        return FileResponse(svg_path, media_type="image/svg+xml")
    return Response(status_code=404)


@server.custom_route("/icon-512.png", methods=["GET"])
async def get_icon_512_png(request: Request) -> Response:
    """Tagastab Bussiajad 512x512 PNG ikooni."""
    png_path = STATIC_DIR / "icon-512.png"
    if png_path.exists():
        return FileResponse(png_path, media_type="image/png")
    return Response(status_code=404)


@server.custom_route("/icon-192.png", methods=["GET"])
@server.custom_route("/icon.png", methods=["GET"])
async def get_icon_png(request: Request) -> Response:
    """Tagastab Bussiajad PNG ikooni."""
    png_path = STATIC_DIR / "icon-192.png"
    if png_path.exists():
        return FileResponse(png_path, media_type="image/png")
    return Response(status_code=404)


api_client = TallinnApiClient()
store = TransportStore(api_client=api_client)


async def _ensure_store() -> None:
    """Tagab, et peatused ja liinid on mällu laaditud."""
    await store.initialize()


# ============================================================================
# 1. PEATUSTE TÖÖRIISTAD (STOPS TOOLS)
# ============================================================================


@server.tool(
    name="search_stops",
    description="Otsib Tallinna ja Harjumaa ühistranspordipeatusi nime, tänava või koodi järgi. Tagastab peatuse andmed, koordinaadid ja seal peatuvad liinid.",
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def search_stops(
    query: str,
    limit: int = 10,
) -> Dict[str, Any]:
    """
    Args:
        query: Peatuse nimi (nt 'Oblika tee', 'Viru', 'Vabaduse väljak') või kood.
        limit: Maksimaalne tulemuste arv (vaikimisi 10).
    """
    await _ensure_store()
    stops = store.search_stops(query, limit=limit)
    return {
        "query": query,
        "count": len(stops),
        "stops": [s.model_dump() for s in stops],
    }


@server.tool(
    name="get_stop_info",
    description="Tagastab detailse info konkreetse peatuse kohta (asukohakoordinaadid, läbivad liinid, siriID reaalaja päringuteks).",
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def get_stop_info(
    stop_id_or_siri_id: str,
) -> Dict[str, Any]:
    """
    Args:
        stop_id_or_siri_id: Peatuse kood (nt '19001-1'), SIRI ID (nt '1579') või täpne nimi.
    """
    await _ensure_store()
    raw = stop_id_or_siri_id.strip()
    if not raw:
        return {"error": "Peatuse identifikaator on tühi."}

    # Otsi ID järgi
    if raw in store.stops_by_id:
        return store.stops_by_id[raw].model_dump()

    # Otsi SIRI ID järgi
    if raw.isdigit():
        siri_int = int(raw)
        if siri_int in store.stops_by_siri_id:
            return store.stops_by_siri_id[siri_int].model_dump()

    # Otsi täpse nime järgi
    for stop in store.stops_list:
        if stop.name.lower() == raw.lower():
            return stop.model_dump()

    # Lõdvem otsing
    matches = store.search_stops(raw, limit=1)
    if matches:
        return matches[0].model_dump()

    return {"error": f"Peatust '{stop_id_or_siri_id}' ei leitud."}


@server.tool(
    name="get_nearby_stops",
    description="Leiab antud geograafilistele koordinaatidele (lat, lng) lähimad ühistranspordipeatused koos kaugusega meetrites.",
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def get_nearby_stops(
    lat: float,
    lng: float,
    radius_meters: int = 500,
    limit: int = 10,
) -> Dict[str, Any]:
    """
    Args:
        lat: Laiuskraad (WGS84), nt 59.4369
        lng: Pikkuskraad (WGS84), nt 24.7535
        radius_meters: Otsinguraadius meetrites (vaikimisi 500m).
        limit: Maksimaalne peatuste arv (vaikimisi 10).
    """
    await _ensure_store()
    stops = store.get_nearby_stops(
        lat=lat, lng=lng, radius_meters=radius_meters, limit=limit
    )
    return {
        "lat": lat,
        "lng": lng,
        "radius_meters": radius_meters,
        "count": len(stops),
        "stops": [s.model_dump() for s in stops],
    }


# ============================================================================
# 2. VÄLJUMISTE TÖÖRIISTAD (DEPARTURES & SIRI)
# ============================================================================


@server.tool(
    name="get_departures",
    description=(
        "Pärib Tallinna transpordiameti SIRI reaalajas andmevoost järgmised väljumised valitud peatusest "
        "(reaalajas kellaaeg, graafikuaeg, hälve, madalapõhjalisus). Seob iga väljumisega automaatselt läheneva "
        "bussi reaalajas GPS-i ja lisab väljale 'map_url' Google Maps kaardilingi bussi reaalajas asukohaga ning "
        "'vehicle_number' (garaažinumbri)."
    ),
    annotations=SAFE_REALTIME_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def get_departures(
    stop: str,
    route_filter: Optional[str] = None,
    limit: int = 10,
) -> Dict[str, Any]:
    """
    Args:
        stop: Peatuse nimi (nt 'Oblika tee'), kood (nt '19001-1') või SIRI ID (nt '1579').
        route_filter: Valikuline liinifilter (nt '8', '8A', '48', 'T6').
        limit: Maksimaalne väljumiste arv (vaikimisi 10).
    """
    await _ensure_store()
    raw = stop.strip()

    target_stops = []
    # 1. Kontrolli kas on SiriID
    if raw.isdigit() and int(raw) in store.stops_by_siri_id:
        target_stops.append(store.stops_by_siri_id[int(raw)])
    elif raw in store.stops_by_id:
        target_stops.append(store.stops_by_id[raw])
    else:
        # Otsi nime järgi peatused
        matched = store.search_stops(raw, limit=8)
        exact_matches = [
            s for s in matched if s.name.lower() == raw.lower() and s.siri_id is not None
        ]
        if exact_matches:
            target_stops.extend(exact_matches)
        else:
            for s in matched:
                if s.siri_id is not None:
                    target_stops.append(s)
                    if len(target_stops) >= 4:
                        break

    if not target_stops:
        return {
            "error": f"Peatust '{stop}' ei leitud või sellel puudub SIRI reaalaja kood.",
            "departures": [],
        }

    valid_stops = [s for s in target_stops if s.siri_id is not None]
    if not valid_stops:
        return {
            "error": f"Peatusel '{stop}' puuduvad aktiivsed SIRI reaalaja koodid.",
            "departures": [],
        }

    # Normaliseeri liinifilter (toetab nt 'tramm 3', 'T3', '3')
    target_filter = route_filter.strip().upper() if route_filter else None
    if target_filter:
        for pfx in ("BUSS ", "TRAMM ", "TROLL ", "BUS ", "TRAM ", "TROL ", "LIIN ", "LINE "):
            if target_filter.startswith(pfx):
                clean = target_filter[len(pfx) :].strip()
                target_filter = f"T{clean}" if "TRAM" in pfx and not clean.startswith("T") else clean

    # Päri kõigi platvormide väljumised ja aktiivsed GPS sõidukid paralleelselt
    async def _fetch_platform(s: Stop):
        try:
            deps = await api_client.fetch_departures(s.siri_id)  # type: ignore
            return s, deps, None
        except Exception as exc:
            return s, [], exc

    async def _safe_fetch_vehicles():
        try:
            return await store.get_active_vehicles()
        except Exception as exc:
            logger.warning("GPS andmete laadimine väljumiste sidumiseks ebaõnnestus: %s", exc)
            return []

    fetch_tasks = [_fetch_platform(s) for s in valid_stops]
    results = await asyncio.gather(
        asyncio.gather(*fetch_tasks),
        _safe_fetch_vehicles(),
    )
    fetch_results, active_vehicles = results

    all_departures = []
    platforms_info = []

    for s, deps, exc in fetch_results:
        if exc:
            logger.error("Viga väljumiste päringul peatusele %s (siriID %s): %s", s.id, s.siri_id, exc)
            continue

        for d in deps:
            if target_filter:
                d_num = d.route_num.upper()
                matches = (
                    d_num == target_filter
                    or (d.transport_type == TransportType.TRAM and d_num == f"T{target_filter}")
                    or (target_filter.startswith("T") and d_num == target_filter[1:])
                )
                if not matches:
                    continue
            dep_dict = d.model_dump()
            dep_dict["stop_name"] = s.name
            dep_dict["stop_id"] = s.id
            dep_dict["siri_id"] = s.siri_id
            dep_dict["lat"] = s.lat
            dep_dict["lng"] = s.lng
            dep_dict["stop_map_url"] = f"https://www.google.com/maps?q={s.lat:.6f},{s.lng:.6f}"
            all_departures.append(dep_dict)

        platforms_info.append(
            {
                "stop_name": s.name,
                "stop_id": s.id,
                "siri_id": s.siri_id,
                "lat": s.lat,
                "lng": s.lng,
                "map_url": f"https://www.google.com/maps?q={s.lat:.6f},{s.lng:.6f}",
                "street": s.street,
                "routes": s.routes,
            }
        )

    # Sorteeri väljumised järelejäänud aja järgi
    all_departures.sort(key=lambda x: x["remaining_seconds"])

    # Seome iga väljumisega läheneva sõiduki reaalajas GPS asukoha ja kaardilingi
    used_vehicles = set()
    for dep in all_departures:
        dep_s_lat = dep.get("lat")
        dep_s_lng = dep.get("lng")
        dep_r_num = dep.get("route_num", "")
        dep_t_type = dep.get("transport_type")
        dep_dest = (dep.get("destination") or "").strip().lower()

        cands = []
        if dep_s_lat is not None and dep_s_lng is not None and active_vehicles:
            for v in active_vehicles:
                if v.vehicle_number in used_vehicles:
                    continue
                # Liini kattuvus (sh trammide 'T' prefiks)
                v_num = v.route_num.upper()
                d_num = dep_r_num.upper()
                r_match = (
                    v_num == d_num
                    or (v.transport_type == TransportType.TRAM and v_num.lstrip("T") == d_num.lstrip("T"))
                    or (dep_t_type == TransportType.TRAM and v_num.lstrip("T") == d_num.lstrip("T"))
                )
                if not r_match:
                    continue

                # Sihtkoha kontroll
                v_dest = (v.destination or "").strip().lower()
                dest_match = (
                    not v_dest
                    or not dep_dest
                    or v_dest in dep_dest
                    or dep_dest in v_dest
                )
                if not dest_match:
                    continue

                dist = haversine_distance(dep_s_lat, dep_s_lng, v.lat, v.lng)
                cands.append((dist, v))

        cands.sort(key=lambda x: x[0])
        if cands:
            closest_dist, best_v = cands[0]
            used_vehicles.add(best_v.vehicle_number)
            dep["vehicle_number"] = best_v.vehicle_number
            dep["vehicle_distance_m"] = int(round(closest_dist))
            dep["vehicle_lat"] = best_v.lat
            dep["vehicle_lng"] = best_v.lng
            dep["map_url"] = best_v.map_url
        else:
            dep["vehicle_number"] = None
            dep["vehicle_distance_m"] = None
            dep["vehicle_lat"] = None
            dep["vehicle_lng"] = None
            dep["map_url"] = None

    return {
        "searched_stop": stop,
        "platforms_queried": platforms_info,
        "departures_count": len(all_departures[:limit]),
        "departures": all_departures[:limit],
    }



# ============================================================================
# 3. LIINIDE JA MARSRUUTIDE TÖÖRIISTAD (ROUTES TOOLS)
# ============================================================================


@server.tool(
    name="list_routes",
    description="Tagastab nimekirja kõigist Tallinna ühistranspordiliinidest (bussid, trammid, trollid) koos liini nimetuse ja suundadega.",
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def list_routes(
    transport_type: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Args:
        transport_type: Valikuline filter: 'bus', 'tram', 'trolley'.
    """
    await _ensure_store()
    filter_type = TransportType.from_code(transport_type) if transport_type else None

    results = []
    for route in store.routes_list:
        if filter_type and route.transport_type != filter_type:
            continue
        results.append(
            {
                "route_num": route.route_num,
                "transport_type": route.transport_type.value,
                "operator": route.operator,
                "directions": [
                    {"direction_id": d.direction_id, "name": d.name, "stops_count": len(d.stops)}
                    for d in route.directions
                ],
            }
        )

    # Sorteeri
    results.sort(
        key=lambda x: (
            0 if x["route_num"].startswith("T") else 1,
            int(x["route_num"]) if x["route_num"].isdigit() else 999,
            x["route_num"],
        )
    )
    return {
        "transport_type": transport_type,
        "count": len(results),
        "routes": results,
    }


@server.tool(
    name="get_route_details",
    description="Tagastab konkreetse liini (nt buss nr 8, tramm T6) täielikud detailid: mõlema suuna marsruudid ja peatuste järjestatud nimekirja koos peatuste nimedega.",
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def get_route_details(
    route_num: str,
) -> Dict[str, Any]:
    """
    Args:
        route_num: Liini number (nt '8', '8A', '48', 'T6', '3').
    """
    await _ensure_store()
    raw = route_num.strip().upper()

    is_tram = any(raw.startswith(p) for p in ("TRAMM ", "TRAM "))
    is_bus = any(raw.startswith(p) for p in ("BUSS ", "BUS "))
    is_trol = any(raw.startswith(p) for p in ("TROLL ", "TROL "))

    # Eemalda tavalised prefiksid
    for prefix in ("BUSS ", "TRAMM ", "TROLL ", "BUS ", "TRAM ", "TROL ", "LIIN ", "LINE "):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :].strip()

    num = raw
    route = None

    if is_tram:
        route = store.routes_by_num.get(f"T{num}") or store.routes_by_num.get(num)
    else:
        route = store.routes_by_num.get(num)
        if not route and not num.startswith("T"):
            route = store.routes_by_num.get(f"T{num}")

    if not route:
        # Proovi leida tõstutundetult
        for k, v in store.routes_by_num.items():
            if k.upper() == num:
                route = v
                break

    if not route:
        return {"error": f"Liini '{route_num}' ei leitud."}

    directions_data = []
    for d in route.directions:
        stops_info = []
        for sid in d.stops:
            s_obj = store.stops_by_id.get(sid)
            stops_info.append(
                {
                    "stop_id": sid,
                    "siri_id": s_obj.siri_id if s_obj else None,
                    "name": s_obj.name if s_obj else sid,
                    "lat": s_obj.lat if s_obj else None,
                    "lng": s_obj.lng if s_obj else None,
                }
            )
        directions_data.append(
            {
                "direction_id": d.direction_id,
                "name": d.name,
                "stops": stops_info,
            }
        )

    return {
        "route_num": route.route_num,
        "transport_type": route.transport_type.value,
        "operator": route.operator,
        "directions": directions_data,
    }


@server.tool(
    name="find_direct_routes",
    description="Leiab otseliinid kahe peatuse vahel (ilma ümberistumiseta) ja kuvab peatuste arvu nende vahel.",
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def find_direct_routes(
    from_stop: str,
    to_stop: str,
    limit: int = 15,
) -> Dict[str, Any]:
    """
    Args:
        from_stop: Lähtepeatuse nimi või kood (nt 'Oblika tee' või 'Viru keskus').
        to_stop: Sihtpeatuse nimi või kood (nt 'Balti jaam').
        limit: Maksimaalne tulemuste arv (vaikimisi 15, sorditud lühima sõidu järgi).
    """
    await _ensure_store()
    direct_routes = store.find_direct_routes(
        from_stop_query=from_stop, to_stop_query=to_stop, limit=limit
    )
    return {
        "from_stop": from_stop,
        "to_stop": to_stop,
        "count": len(direct_routes),
        "direct_routes": direct_routes,
    }


# ============================================================================
# 4. REAALAJAS GPS ASUKOHTADE TÖÖRIISTAD (REAL-TIME VEHICLES & FLEET)
# ============================================================================


@server.tool(
    name="get_vehicle_locations",
    description=(
        "Pärib Tallinna ühistranspordi sõidukite reaalajas GPS asukohad (koordinaadid, kiirus km/h, liikumissuund, "
        "sihtkoht, garaažinumber). Igal sõidukil on kaasas 'map_url' (Google Maps link), mida agent saab esitada "
        "klikitava kaardilingina. Toetab filtreerimist liini, transpordiliigi, sihtkoha, garaažinumbri ning "
        "peatuse või koordinaatide läheduse järgi (sorteerib automaatselt lähimad ette)."
    ),
    annotations=SAFE_REALTIME_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def get_vehicle_locations(
    route_num: Optional[str] = None,
    transport_type: Optional[str] = None,
    destination: Optional[str] = None,
    vehicle_number: Optional[str] = None,
    near_stop: Optional[str] = None,
    near_lat: Optional[float] = None,
    near_lng: Optional[float] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """
    Args:
        route_num: Valikuline liinifilter (nt '8', '8A', '48', 'T6', 'tramm 3', '3').
        transport_type: Valikuline transpordiliigi filter: 'bus', 'tram', 'trolley', 'night_bus'.
        destination: Valikuline sihtkoha filter (nt 'Väike-Õismäe', 'Äigrumäe').
        vehicle_number: Valikuline konkreetse sõiduki garaažinumber (nt '1243', '3395').
        near_stop: Valikuline peatuse nimi/kood (nt 'Oblika tee'), mille suhtes sõidukid kauguse järgi reastada.
        near_lat: Valikuline laiuskraad (WGS84), mille suhtes sõidukid reastada.
        near_lng: Valikuline pikkuskraad (WGS84), mille suhtes sõidukid reastada.
        limit: Maksimaalne sõidukite arv (vaikimisi 100).
    """
    await _ensure_store()
    vehicles = await store.get_active_vehicles()

    ref_lat = near_lat
    ref_lng = near_lng
    matched_stop_name = None
    if near_stop:
        found_stops = store.search_stops(near_stop, limit=1)
        if found_stops:
            ref_lat = found_stops[0].lat
            ref_lng = found_stops[0].lng
            matched_stop_name = f"{found_stops[0].name} (ID: {found_stops[0].id})"

    filter_type = TransportType.from_code(transport_type) if transport_type else None
    target_route = route_num.strip().upper() if route_num else None
    if target_route:
        for pfx in ("BUSS ", "TRAMM ", "TROLL ", "BUS ", "TRAM ", "TROL ", "LIIN ", "LINE "):
            if target_route.startswith(pfx):
                clean = target_route[len(pfx) :].strip()
                target_route = f"T{clean}" if "TRAM" in pfx and not clean.startswith("T") else clean

    filtered = []
    for v in vehicles:
        if filter_type and v.transport_type != filter_type:
            continue
        if target_route:
            v_num = v.route_num.upper()
            matches = (
                v_num == target_route
                or (v.transport_type == TransportType.TRAM and v_num == f"T{target_route}")
                or (target_route.startswith("T") and v_num == target_route[1:])
            )
            if not matches:
                continue
        if vehicle_number:
            if v.vehicle_number.strip().lower() != vehicle_number.strip().lower():
                continue
        if destination:
            dest_clean = destination.strip().lower()
            if dest_clean not in v.destination.lower() and v.destination.lower() not in dest_clean:
                continue

        v_dict = v.model_dump()
        if ref_lat is not None and ref_lng is not None:
            dist = haversine_distance(ref_lat, ref_lng, v.lat, v.lng)
            v_dict["distance_m"] = int(round(dist))
        filtered.append(v_dict)

    if ref_lat is not None and ref_lng is not None:
        filtered.sort(key=lambda x: x.get("distance_m", float("inf")))

    return {
        "route_filter": route_num,
        "transport_type": transport_type,
        "destination_filter": destination,
        "vehicle_number_filter": vehicle_number,
        "near_stop": matched_stop_name or near_stop,
        "count": len(filtered[:limit]),
        "vehicles": filtered[:limit],
    }


@server.tool(
    name="get_vehicles_near",
    description=(
        "Leiab geograafilistele koordinaatidele (lat, lng) lähimad hetkel liikuvad ühistranspordisõidukid "
        "(bussid, trammid, trollid) koos kaugusega meetrites ning otsese kaardilingiga ('map_url' Google Maps). "
        "Võimalik filtreerida ka konkreetse liini ja sihtkoha järgi."
    ),
    annotations=SAFE_REALTIME_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def get_vehicles_near(
    lat: float,
    lng: float,
    radius_meters: int = 1500,
    route_num: Optional[str] = None,
    transport_type: Optional[str] = None,
    destination: Optional[str] = None,
    limit: int = 20,
) -> Dict[str, Any]:
    """
    Args:
        lat: Laiuskraad (WGS84), nt 59.487067
        lng: Pikkuskraad (WGS84), nt 24.866433
        radius_meters: Otsinguraadius meetrites (vaikimisi 1500m).
        route_num: Valikuline liinifilter (nt '8', '8A', '48', 'T6').
        transport_type: Valikuline filter: 'bus', 'tram', 'trolley'.
        destination: Valikuline sihtkoha filter (nt 'Väike-Õismäe').
        limit: Maksimaalne tulemuste arv (vaikimisi 20).
    """
    await _ensure_store()
    vehicles = await store.get_active_vehicles()
    filter_type = TransportType.from_code(transport_type) if transport_type else None

    target_route = route_num.strip().upper() if route_num else None
    if target_route:
        for pfx in ("BUSS ", "TRAMM ", "TROLL ", "BUS ", "TRAM ", "TROL ", "LIIN ", "LINE "):
            if target_route.startswith(pfx):
                clean = target_route[len(pfx) :].strip()
                target_route = f"T{clean}" if "TRAM" in pfx and not clean.startswith("T") else clean

    lat_margin = radius_meters / 111_000.0
    lng_margin = radius_meters / 56_000.0

    nearby = []
    for v in vehicles:
        if filter_type and v.transport_type != filter_type:
            continue
        if target_route:
            v_num = v.route_num.upper()
            matches = (
                v_num == target_route
                or (v.transport_type == TransportType.TRAM and v_num == f"T{target_route}")
                or (target_route.startswith("T") and v_num == target_route[1:])
            )
            if not matches:
                continue
        if destination:
            dest_clean = destination.strip().lower()
            if dest_clean not in v.destination.lower() and v.destination.lower() not in dest_clean:
                continue
        if abs(v.lat - lat) > lat_margin or abs(v.lng - lng) > lng_margin:
            continue
        dist = haversine_distance(lat, lng, v.lat, v.lng)
        if dist <= radius_meters:
            nearby.append((dist, v))

    nearby.sort(key=lambda x: x[0])
    results = []
    for dist, v in nearby[:limit]:
        item = v.model_dump()
        item["distance_m"] = int(round(dist))
        results.append(item)
    return {
        "lat": lat,
        "lng": lng,
        "radius_meters": radius_meters,
        "route_filter": route_num,
        "destination_filter": destination,
        "count": len(results),
        "vehicles": results,
    }


# ============================================================================
# 5. MCP RESSURSID (RESOURCES)
# ============================================================================


@server.resource("tallinn://stops/summary")
async def get_stops_summary() -> str:
    """Tallinna peatuste koondinfo ja statistika."""
    await _ensure_store()
    return (
        f"Tallinna ühistranspordivõrgus on registreeritud {len(store.stops_by_id)} peatust/platvormi, "
        f"millest {len(store.stops_by_siri_id)} peatusel on aktiivne reaalajas SIRI ID."
    )


@server.resource("tallinn://routes/summary")
async def get_routes_summary() -> str:
    """Tallinna liinide koondinfo ja statistika."""
    await _ensure_store()
    buses = sum(1 for r in store.routes_list if r.transport_type == TransportType.BUS)
    trams = sum(1 for r in store.routes_list if r.transport_type == TransportType.TRAM)
    trolleys = sum(1 for r in store.routes_list if r.transport_type == TransportType.TROLLEY)
    return (
        f"Kokku {len(store.routes_list)} liini: "
        f"{buses} bussiliini, {trams} trammiliini ja {trolleys} trolliliini."
    )


@server.resource("tallinn://fleet/status")
async def get_fleet_status() -> str:
    """Tallinna liinidel hetkel reaalajas liikuvate sõidukite staatus."""
    await _ensure_store()
    vehicles = await store.get_active_vehicles()
    buses = sum(1 for v in vehicles if v.transport_type in (TransportType.BUS, TransportType.NIGHT_BUS))
    trams = sum(1 for v in vehicles if v.transport_type == TransportType.TRAM)
    trolleys = sum(1 for v in vehicles if v.transport_type == TransportType.TROLLEY)
    return (
        f"Tallinna tänavatel liigub hetkel reaalajas {len(vehicles)} sõidukit: "
        f"{buses} bussi, {trams} trammi ja {trolleys} trolli."
    )


# ============================================================================
# 6. MCP PROMPTS
# ============================================================================


@server.prompt("commute_assistant")
def commute_assistant_prompt(origin: str, destination: str) -> str:
    """Prompt teekonna planeerimiseks kahe punkti vahel Tallinnas."""
    return (
        f"Kasutaja soovib sõita Tallinnas punktist '{origin}' punkti '{destination}'. "
        "Kasuta tööriistu 'search_stops' ja 'find_direct_routes', et leida parimad ühistranspordiühendused. "
        "Seejärel kontrolli tööriistaga 'get_departures' järgmiste busside/trammide reaalajas saabumisaegu "
        "ning 'get_vehicle_locations', et näha sõidukite hetkeasukohta. "
        "Kui väljastad sõiduki asukoha, lisa vastusesse alati klikitav kaardilink (kasutades sõiduki 'map_url' välja)."
    )


# ============================================================================
# MAIN ENTRYPOINT (AINULT HTTP / STREAMABLE-HTTP PILVETEENUSTE JAOKS)
# ============================================================================


def main() -> None:
    default_host = os.environ.get("HOST", "0.0.0.0")
    default_port = int(os.environ.get("PORT", "8000"))

    parser = argparse.ArgumentParser(
        description="Tallinna ühistranspordi MCP HTTP server (Railway)"
    )
    parser.add_argument(
        "--host",
        default=default_host,
        help=f"Hosti aadress (vaikimisi: {default_host})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=f"Kuulatav port (vaikimisi: {default_port})",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    logger.info(
        "Käivitame tlntransport MCP serveri (http://%s:%s/mcp)...",
        args.host,
        args.port,
    )

    # Streamable HTTP rakendus koos CORS ja veebiklientide turvaseadistustega
    starlette_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        host=args.host,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )
    starlette_app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id", "mcp-session-id", "mcp-protocol-version", "*"],
    )

    import anyio
    import uvicorn

    config = uvicorn.Config(
        starlette_app,
        host=args.host,
        port=args.port,
        log_level=server.settings.log_level.lower(),
    )
    uvicorn_server = uvicorn.Server(config)

    async def run_server() -> None:
        try:
            await uvicorn_server.serve()
        finally:
            if store._init_task and not store._init_task.done():
                store._init_task.cancel()
                try:
                    await store._init_task
                except asyncio.CancelledError:
                    pass
            await api_client.close()

    anyio.run(run_server)


if __name__ == "__main__":
    main()
