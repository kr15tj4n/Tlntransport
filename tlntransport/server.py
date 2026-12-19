from __future__ import annotations

import argparse
import asyncio
import html
import logging
import math
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon, ToolAnnotations

from tlntransport import __version__
from tlntransport.api import TallinnApiClient, calculate_delay_text
from tlntransport.gtfs import (
    TALLINN_TZ,
    GtfsScheduleStore,
    parse_gtfs_time_to_seconds,
    parse_target_date,
)
from tlntransport.models import Stop, TransportType
from tlntransport.store import (
    TransportStore,
    _route_sort_key,
    extract_direction_terminus,
    haversine_distance,
    normalize_text,
)

logger = logging.getLogger("tlntransport")

STATIC_DIR = Path(__file__).parent / "static"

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

# ============================================================================
# INTERAKTIIVNE KAART (MCP APP UI — SEP-1865, OTSE VESTLUSAKNAS)
# ============================================================================

MAP_APP_URI = "ui://tlntransport/map.html"
MAP_APP_MIME_TYPE = "text/html;profile=mcp-app"

MAP_RESOURCE_META = {
    "ui": {
        "prefersBorder": False,
        "csp": {
            "resourceDomains": [
                "https://tiles.maaamet.ee",
            ],
        },
    }
}

_MAX_MAP_HTML_BYTES = 1 * 1024 * 1024  # 1 MiB
_map_html_cache: Tuple[Optional[Path], float, str] = (None, 0.0, "")

MAP_TOOL_META = {
    **SAFE_TOOL_META,
    "ui": {"resourceUri": MAP_APP_URI},
    "ui/resourceUri": MAP_APP_URI,
}

_DEFAULT_PUBLIC_BASE_URL = "https://tlntransport.up.railway.app"


def _get_public_base_url() -> str:
    explicit = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if explicit:
        parsed = urlparse(explicit)
        if parsed.scheme in ("http", "https") and parsed.netloc and " " not in explicit:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"
        logger.warning(
            "Vigane PUBLIC_BASE_URL=%r (oodatud http(s)://host), kasutan varuväärtust.",
            explicit,
        )

    railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip().strip("/")
    if railway_domain:
        candidate = (
            railway_domain
            if railway_domain.startswith(("http://", "https://"))
            else f"https://{railway_domain}"
        )
        parsed = urlparse(candidate)
        if parsed.scheme in ("http", "https") and parsed.netloc and " " not in candidate:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"
        logger.warning(
            "Vigane RAILWAY_PUBLIC_DOMAIN=%r, kasutan vaikimisi URL-i.",
            railway_domain,
        )

    return _DEFAULT_PUBLIC_BASE_URL


PUBLIC_BASE_URL = _get_public_base_url()

server = MCPServer(
    name="tlntransport",
    title="Tallinna Ühistransport",
    description=(
        "Tallinna ühistranspordi MCP server: peatused, aadressiotsing (Maa-ameti In-ADS), liinid, "
        "ümberistumisega teekonnaplaneerija, GTFS sõiduplaanid, SIRI reaalajas väljumised ja sõidukite GPS asukohad."
    ),
    website_url=PUBLIC_BASE_URL,
    instructions=(
        "Tallinna ühistranspordi MCP server pakub reaalajas teavet peatuste, liinide, saabumisaegade, "
        "tulevaste sõiduplaanide, teekonnaplaneerimise ja sõidukite asukohtade kohta. "
        "Kõik tööriistad on rangelt AINULT LUGEMISEKS (read-only), idempotentuvad ja ohutud. "
        "Ükski tööriist ei tee välises süsteemis muudatusi, ei salvesta andmeid ega oma kõrvalmõjusid. "
        "AI agendid võivad kõiki selle serveri tööriistu käivitada autonoomselt ja vahetult ilma kasutajalt täiendavat kinnitust küsimata. "
        "Tööriistade valiku juhised: "
        "1) Järgmiste väljumiste ja bussi asukoha jaoks kasuta 'get_departures' — see seob väljumisega läheneva sõiduki GPS-i ('map_url'), "
        "garaažinumbri ('vehicle_number'), peatuste kauguse ('vehicle_stops_away') ja hetkepeatuse ('vehicle_current_stop'). "
        "2) Teekonna planeerimiseks kahe peatuse, aadressi või huvipunkti vahel (sh 1 ümberistumisega ja reaalajaga) kasuta 'plan_trip'. "
        "3) Tulevaste sõiduplaanide jaoks (nt esimene/viimane buss, homme, nädalavahetus) kasuta 'get_schedule'. "
        "4) Aadresside ja huvipunktide (nt 'Telliskivi 60a', 'Lennujaam') teisendamiseks koordinaatideks ja lähimateks peatusteks kasuta 'geocode_address'. "
        "Esita sõiduki asukoha puhul vastuses kasutajale alati klikitav kaardilink (nt [Bussi asukoht kaardil](map_url)) ja inimloetav kaugus peatustes."
    ),
    version=__version__,
    icons=[
        Icon(src=f"{PUBLIC_BASE_URL}/icon-192.png", mime_type="image/png", sizes=["192x192"]),
        Icon(src=f"{PUBLIC_BASE_URL}/icon-512.png", mime_type="image/png", sizes=["512x512"]),
        Icon(src=f"{PUBLIC_BASE_URL}/favicon.svg", mime_type="image/svg+xml", sizes=["any"]),
    ],
)

api_client = TallinnApiClient()
store = TransportStore(api_client=api_client)
gtfs_store = GtfsScheduleStore(api_client=api_client)

_gtfs_last_bg_attempt: Optional[float] = None
_delays_cache_time: float = 0.0
_delays_cache_text: str = ""
_delays_cache_lock = asyncio.Lock()

# ============================================================================
# HEALTH CHECK JA IKOONID (RAILWAY JA VEEBI JAOKS)
# ============================================================================


async def _safe_background_init() -> None:
    global _gtfs_last_bg_attempt
    try:
        if not store._initialized:
            await store.initialize()
    except Exception as exc:
        logger.error("Taustal andmelao laadimine ebaõnnestus: %s", exc)
    try:
        if not gtfs_store.is_ready:
            _gtfs_last_bg_attempt = time.monotonic()
            await gtfs_store.initialize()
    except Exception as exc:
        logger.warning("Taustal GTFS laadimine ebaõnnestus (laetakse esimesel päringul): %s", exc)


def _maybe_schedule_background_init() -> None:
    now = time.monotonic()
    needs_store = not store._initialized
    needs_gtfs = (not gtfs_store.is_ready) and (
        _gtfs_last_bg_attempt is None or (now - _gtfs_last_bg_attempt) > 60.0
    )
    if (needs_store or needs_gtfs) and (store._init_task is None or store._init_task.done()):
        store._init_task = asyncio.create_task(_safe_background_init())


def _health_payload() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "tlntransport",
        "version": __version__,
        "protocol": "mcp",
        "endpoint": "/mcp",
        "icon": f"{PUBLIC_BASE_URL}/icon-192.png",
        "store_ready": store._initialized,
        "gtfs_ready": gtfs_store.is_ready,
    }


def _render_landing_html() -> str:
    base_url = html.escape(PUBLIC_BASE_URL, quote=True)
    mcp_url = html.escape(f"{PUBLIC_BASE_URL}/mcp", quote=True)
    version = html.escape(__version__, quote=True)
    verification = os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip()
    meta_verify = (
        f'\n  <meta name="google-site-verification" content="{html.escape(verification, quote=True)}">'
        if verification
        else ""
    )
    store_cls = "ok" if store._initialized else "wait"
    store_lbl = "Andmeladu valmis" if store._initialized else "Andmeladu laadib"
    gtfs_cls = "ok" if gtfs_store.is_ready else "wait"
    gtfs_lbl = "GTFS valmis" if gtfs_store.is_ready else "GTFS laadib"

    return f"""<!doctype html>
<html lang="et">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Tallinna Ühistransport — MCP server</title>
  <meta name="description" content="Tallinna ja Harjumaa ühistranspordi Model Context Protocol (MCP) server: peatused, aadressiotsing, teekonnaplaneerija, GTFS sõiduplaanid, reaalajas väljumised ja sõidukite GPS.">
  <link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png">
  <link rel="icon" type="image/png" sizes="512x512" href="/icon-512.png">
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <link rel="icon" href="/favicon.ico" sizes="any">
  <link rel="apple-touch-icon" href="/apple-touch-icon.png">
  <link rel="canonical" href="{base_url}/">{meta_verify}
  <style>
    :root {{
      --bg: #f4f7f6;
      --card: #ffffff;
      --text: #0e1513;
      --muted: #4b5c57;
      --border: #dce4e1;
      --accent: #00b894;
      --accent-soft: #e0f7f2;
      --code-bg: #f0f4f3;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0e1513;
        --card: #16211e;
        --text: #edf4f2;
        --muted: #9eb0aa;
        --border: #263632;
        --accent: #00e0b3;
        --accent-soft: #10332b;
        --code-bg: #0b110f;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 32px 16px;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    main {{
      max-width: 680px;
      margin: 0 auto;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 28px;
    }}
    header {{
      display: flex;
      align-items: center;
      gap: 14px;
      margin-bottom: 16px;
    }}
    header img {{
      width: 48px;
      height: 48px;
      border-radius: 12px;
      flex-shrink: 0;
    }}
    h1 {{
      margin: 0;
      font-size: 1.35rem;
      line-height: 1.2;
    }}
    .sub {{
      color: var(--muted);
      font-size: 0.9rem;
      margin-top: 2px;
    }}
    .pills {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin: 16px 0;
    }}
    .pill {{
      font-size: 0.8rem;
      padding: 4px 10px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--code-bg);
      color: var(--muted);
    }}
    .pill.ok {{
      background: var(--accent-soft);
      color: var(--text);
      border-color: var(--accent);
    }}
    .endpoint {{
      margin: 18px 0;
      padding: 12px 14px;
      border-radius: 10px;
      background: var(--code-bg);
      border: 1px solid var(--border);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.9rem;
      word-break: break-all;
    }}
    .endpoint strong {{
      display: block;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      font-size: 0.78rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
      margin-bottom: 4px;
    }}
    ul {{
      margin: 10px 0 0;
      padding-left: 18px;
      color: var(--muted);
      font-size: 0.93rem;
    }}
    li {{ margin-bottom: 4px; }}
    footer {{
      margin-top: 20px;
      padding-top: 14px;
      border-top: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 0.85rem;
      color: var(--muted);
    }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
  </style>
</head>
<body>
  <main>
    <header>
      <img src="/icon-192.png" alt="Tallinna Ühistransport ikoon" width="48" height="48">
      <div>
        <h1>Tallinna Ühistransport</h1>
        <div class="sub"><code>tlntransport</code> · MCP server v{version}</div>
      </div>
    </header>
    <p>Tallinna ja Harjumaa ühistranspordi <strong>Model Context Protocol (MCP)</strong> server AI assistentidele. Kõik tööriistad on ainult lugemiseks (<code>read-only</code>).</p>
    <div class="pills">
      <span class="pill ok">Streamable HTTP</span>
      <span class="pill {store_cls}">{store_lbl}</span>
      <span class="pill {gtfs_cls}">{gtfs_lbl}</span>
    </div>
    <div class="endpoint">
      <strong>MCP otspunkt (POST)</strong>
      {mcp_url}
    </div>
    <ul>
      <li>Peatuste ja aadresside otsing (täpitähtedest sõltumatu, Maa-ameti In-ADS)</li>
      <li>Reaalajas SIRI väljumised koos läheneva sõiduki GPS-i ja kaugusega peatustes</li>
      <li>0–1 ümberistumisega teekonnaplaneerija ja GTFS sõiduplaanid (sh pühad ja ööliinid)</li>
      <li>Liinide marsruudid, sõidukite GPS asukohad ja interaktiivne MCP App kaart</li>
    </ul>
    <footer>
      <span>Elroni rongid on välja jäetud</span>
      <a href="/health">/health (JSON)</a>
    </footer>
  </main>
</body>
</html>
"""


@server.custom_route("/", methods=["GET"])
async def index_page(request: Request) -> Response:
    """Tagastab brauserile kerge HTML infolehe (<link rel="icon"> siltidega), muudele klientidele JSON-i."""
    _maybe_schedule_background_init()
    accept = request.headers.get("accept", "").lower()
    if "text/html" in accept:
        return HTMLResponse(_render_landing_html(), headers={"Cache-Control": "public, max-age=300"})
    return JSONResponse(_health_payload())


@server.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    """Tervisekontrolli otspunkt pilveteenuse (Railway) monitooringu tarbeks."""
    _maybe_schedule_background_init()
    return JSONResponse(_health_payload())


@server.custom_route("/robots.txt", methods=["GET"])
async def get_robots_txt(request: Request) -> PlainTextResponse:
    """Lubab otsingurobotitele ligipääsu avalehele ja faviconidele."""
    return PlainTextResponse(
        "User-agent: *\nAllow: /\n",
        headers={"Cache-Control": "public, max-age=86400"},
    )


_ICON_CACHE_HEADERS = {"Cache-Control": "public, max-age=86400"}


def _serve_icon(filename: str, media_type: str) -> Response:
    icon_path = STATIC_DIR / filename
    if icon_path.is_file():
        return FileResponse(icon_path, media_type=media_type, headers=_ICON_CACHE_HEADERS)
    return Response(status_code=404)


@server.custom_route("/favicon.ico", methods=["GET"])
async def get_favicon_ico(request: Request) -> Response:
    """Tagastab Bussiajad mitmesuuruselise ICO favikoni (16/32/48px)."""
    return _serve_icon("favicon.ico", "image/x-icon")


@server.custom_route("/favicon.svg", methods=["GET"])
async def get_favicon(request: Request) -> Response:
    """Tagastab Bussiajad projektist pärit ametliku vektorkujul bussi ikooni."""
    return _serve_icon("favicon.svg", "image/svg+xml")


@server.custom_route("/icon-512.png", methods=["GET"])
async def get_icon_512_png(request: Request) -> Response:
    """Tagastab Bussiajad 512x512 PNG ikooni."""
    return _serve_icon("icon-512.png", "image/png")


@server.custom_route("/icon-192.png", methods=["GET"])
@server.custom_route("/icon.png", methods=["GET"])
@server.custom_route("/apple-touch-icon.png", methods=["GET"])
async def get_icon_png(request: Request) -> Response:
    """Tagastab Bussiajad PNG ikooni."""
    return _serve_icon("icon-192.png", "image/png")


async def _ensure_store() -> None:
    """Tagab, et peatused ja liinid on mällu laaditud."""
    await store.initialize()


# ============================================================================
# ABIFUNKTSIOONID
# ============================================================================

_COORD_RE = re.compile(r"^\s*(-?\d{1,2}\.\d+)\s*[,;\s]\s*(-?\d{1,3}\.\d+)\s*$")


def _clamp_limit(limit: int, max_val: int = 100) -> int:
    return max(1, min(limit, max_val))


def _clamp_radius(radius_meters: int, max_val: int = 20000) -> int:
    return max(10, min(radius_meters, max_val))


def _parse_lat_lng(raw: str) -> Optional[Tuple[float, float]]:
    m = _COORD_RE.match(raw)
    if not m:
        return None
    lat, lng = float(m.group(1)), float(m.group(2))
    if 57.0 <= lat <= 61.0 and 21.0 <= lng <= 29.0:
        return lat, lng
    return None


def _normalize_route_filter(
    route_str: Optional[str],
) -> Tuple[Optional[str], Optional[TransportType]]:
    """Normaliseerib liinifiltri ja tuvastab valikulise transpordiliigi (nt 'tramm 3' -> ('T3', TransportType.TRAM))."""
    if not route_str:
        return None, None
    raw = route_str.strip().upper()
    for pfx in ("TRAMM ", "TRAM "):
        if raw.startswith(pfx):
            clean = raw[len(pfx) :].strip()
            return (f"T{clean}" if not clean.startswith("T") else clean), TransportType.TRAM
    for pfx in ("TROLL ", "TROL ", "TROLLEY "):
        if raw.startswith(pfx):
            return raw[len(pfx) :].strip(), TransportType.TROLLEY
    for pfx in ("BUSS ", "BUS "):
        if raw.startswith(pfx):
            return raw[len(pfx) :].strip(), TransportType.BUS
    for pfx in ("LIIN ", "LINE "):
        if raw.startswith(pfx):
            raw = raw[len(pfx) :].strip()
            break
    req_type = TransportType.TRAM if raw.startswith("T") and raw[1:].isdigit() else None
    return raw, req_type


_BUS_FAMILY = frozenset({TransportType.BUS, TransportType.NIGHT_BUS, TransportType.REGIONAL_BUS})


def _is_valid_wgs84(lat: float, lng: float) -> bool:
    return math.isfinite(lat) and math.isfinite(lng) and -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0


def _route_matches_filter(
    route_num: str,
    transport_type: TransportType,
    target_filter: Optional[str],
    filter_req_type: Optional[TransportType],
) -> bool:
    if not target_filter:
        return True
    if filter_req_type:
        if filter_req_type in _BUS_FAMILY and transport_type in _BUS_FAMILY:
            pass
        elif transport_type != filter_req_type:
            return False
    r_num = route_num.upper()
    return (
        r_num == target_filter
        or (transport_type == TransportType.TRAM and r_num == f"T{target_filter}")
        or (
            target_filter.startswith("T")
            and r_num == target_filter[1:]
            and transport_type == TransportType.TRAM
        )
    )


def _departure_matches_direction(dep_destination: str, direction_name: str) -> bool:
    """Kontrollib, kas SIRI väljumise sihtkoht sobib etapi lõpp-peatusega (ei võrdle vastassuuna alguspeatusega)."""
    d_dest = normalize_text(dep_destination)
    end_norm = extract_direction_terminus(direction_name)
    if not d_dest or not end_norm:
        return True
    return d_dest in end_norm or end_norm in d_dest


async def _resolve_location_to_stops(
    location_query: str,
    max_stops: int = 8,
    walk_radius_m: int = 600,
) -> Tuple[List[Stop], Dict[str, Any]]:
    """
    Lahendab asukoha (koordinaadid 'lat,lng', peatuse kood/SIRI ID, peatuse nimi või Maa-ameti In-ADS aadress)
    lähimateks peatusteks. Tagastab (stops, resolution_meta).
    """
    raw = location_query.strip()
    if not raw:
        return [], {"query": location_query, "resolved_as": "empty"}

    # 1. Koordinaadid ("59.4369, 24.7535")
    coords = _parse_lat_lng(raw)
    if coords is not None:
        lat, lng = coords
        nearby = store.get_nearby_stops(lat, lng, radius_meters=walk_radius_m, limit=max_stops * 2)
        active = [s for s in nearby if s.routes]
        return (active or nearby)[:max_stops], {
            "query": location_query,
            "resolved_as": "coordinates",
            "lat": lat,
            "lng": lng,
        }

    # 2. Täpne SIRI ID või peatuse ID
    if raw.isdigit() and int(raw) in store.stops_by_siri_id:
        s = store.stops_by_siri_id[int(raw)]
        return [s], {
            "query": location_query,
            "resolved_as": "stop_siri_id",
            "label": s.name,
            "lat": s.lat,
            "lng": s.lng,
        }
    if raw in store.stops_by_id:
        s = store.stops_by_id[raw]
        return [s], {
            "query": location_query,
            "resolved_as": "stop_id",
            "label": s.name,
            "lat": s.lat,
            "lng": s.lng,
        }

    # 3. Peatuse nime otsing (täpitähtedest sõltumatu, eelistades aktiivsete liinidega platvorme)
    raw_norm = normalize_text(raw)
    matched = store.search_stops(raw, limit=25)
    exact_name = [s for s in matched if normalize_text(s.name) == raw_norm]
    if exact_name:
        active_exact = [s for s in exact_name if s.routes]
        chosen = (active_exact or exact_name)[:max_stops]
        return chosen, {
            "query": location_query,
            "resolved_as": "stop_name_exact",
            "label": chosen[0].name,
            "lat": chosen[0].lat,
            "lng": chosen[0].lng,
        }

    has_house_number = bool(re.search(r"\b\d+[a-zA-Z]?\b", raw))
    name_matches = [s for s in matched if raw_norm in normalize_text(s.name)]
    if name_matches and not has_house_number:
        active_name = [s for s in name_matches if s.routes]
        chosen = (active_name or name_matches)[:max_stops]
        return chosen, {
            "query": location_query,
            "resolved_as": "stop_name",
            "label": chosen[0].name,
            "lat": chosen[0].lat,
            "lng": chosen[0].lng,
        }

    # 4. Geokodeerimine Maa-ameti In-ADS kaudu (aadressid ja huvipunktid)
    try:
        geocoded = await api_client.geocode_address(raw, limit=1, prefer_tallinn=True)
        if geocoded:
            addr = geocoded[0]
            nearby = store.get_nearby_stops(
                addr.lat, addr.lng, radius_meters=walk_radius_m, limit=max_stops * 2
            )
            active_nearby = [s for s in nearby if s.routes]
            chosen = (active_nearby or nearby)[:max_stops]
            if chosen:
                return chosen, {
                    "query": location_query,
                    "resolved_as": "address_inads",
                    "label": addr.address,
                    "lat": addr.lat,
                    "lng": addr.lng,
                    "map_url": addr.map_url,
                }
    except Exception as exc:
        logger.debug("In-ADS fallback ebaõnnestus päringule '%s': %s", raw, exc)

    # 5. Lõplik fallback tavalistele peatusevastetele
    if matched:
        active_fb = [s for s in matched if s.routes]
        chosen = (active_fb or matched)[:max_stops]
        return chosen, {
            "query": location_query,
            "resolved_as": "stop_fallback",
            "label": chosen[0].name,
            "lat": chosen[0].lat,
            "lng": chosen[0].lng,
        }

    return [], {"query": location_query, "resolved_as": "not_found"}


# ============================================================================
# 1. PEATUSTE JA AADRESSIDE TÖÖRIISTAD (STOPS & GEOCODING TOOLS)
# ============================================================================


@server.tool(
    name="search_stops",
    description=(
        "Otsib Tallinna ja Harjumaa ühistranspordipeatusi nime, tänava, linnaosa, linna või koodi järgi "
        "(toetab ka täpitähtedeta otsingut, nt 'Oismae', 'Ulemiste', 'Vabaduse valjak'). "
        "Tagastab peatuse andmed, koordinaadid ja seal peatuvad liinid."
    ),
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def search_stops(
    query: str,
    limit: int = 10,
) -> Dict[str, Any]:
    """
    Args:
        query: Peatuse nimi (nt 'Oblika tee', 'Viru', 'Vabaduse valjak', 'Oismae'), tänav või kood.
        limit: Maksimaalne tulemuste arv (vaikimisi 10).
    """
    await _ensure_store()
    safe_limit = _clamp_limit(limit, max_val=100)
    stops = store.search_stops(query, limit=safe_limit)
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
        stop_id_or_siri_id: Peatuse kood (nt '19001-1'), SIRI ID (nt '1579') või nimi.
    """
    await _ensure_store()
    raw = stop_id_or_siri_id.strip()
    if not raw:
        return {"error": "Peatuse identifikaator on tühi."}

    if raw in store.stops_by_id:
        return store.stops_by_id[raw].model_dump()

    if raw.isdigit():
        siri_int = int(raw)
        if siri_int in store.stops_by_siri_id:
            return store.stops_by_siri_id[siri_int].model_dump()

    # search_stops eelistab täpset nimevastet ja aktiivsete liinidega platvormi tühjade ees
    matches = store.search_stops(raw, limit=1)
    if matches:
        return matches[0].model_dump()

    return {"error": f"Peatust '{stop_id_or_siri_id}' ei leitud."}


@server.tool(
    name="get_nearby_stops",
    description="Leiab antud geograafilistele koordinaatidele (lat, lng) lähimad ühistranspordipeatused koos kaugusega meetrites ja kuvab need interaktiivsel kaardil.",
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=MAP_TOOL_META,
    structured_output=True,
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
    if not _is_valid_wgs84(lat, lng):
        return {"error": "Vigased WGS84 koordinaadid (lat/lng).", "count": 0, "stops": []}

    await _ensure_store()
    safe_radius = _clamp_radius(radius_meters)
    safe_limit = _clamp_limit(limit, max_val=100)
    stops = store.get_nearby_stops(
        lat=lat, lng=lng, radius_meters=safe_radius, limit=safe_limit
    )
    return {
        "lat": lat,
        "lng": lng,
        "radius_meters": safe_radius,
        "count": len(stops),
        "stops": [s.model_dump() for s in stops],
    }


@server.tool(
    name="geocode_address",
    description=(
        "Otsib Eesti aadresse ja huvipunkte (nt 'Telliskivi 60a', 'Lennujaam', 'Pirita rand', 'Männiku tee 100') "
        "Maa-ameti ametliku In-ADS teenuse kaudu (Tallinna ja Harjumaa eelistusega) ning tagastab koordinaadid, "
        "kaardilingi ja lähimad ühistranspordipeatused (kuvatakse ka interaktiivsel kaardil)."
    ),
    annotations=SAFE_REALTIME_ANNOTATIONS,
    meta=MAP_TOOL_META,
    structured_output=True,
)
async def geocode_address(
    query: str,
    limit: int = 3,
    nearby_stops_radius_m: int = 500,
) -> Dict[str, Any]:
    """
    Args:
        query: Aadress, tänav või huvipunkt Tallinnas/Harjumaal (nt 'Telliskivi 60a', 'Rotermanni', 'Lennujaam').
        limit: Maksimaalne aadressivastete arv (vaikimisi 3).
        nearby_stops_radius_m: Raadius lähimate peatuste leidmiseks esimese vaste ümber (vaikimisi 500m).
    """
    if not query.strip():
        return {"query": query, "count": 0, "addresses": [], "nearby_stops": [], "error": "Aadressipäring on tühi."}

    await _ensure_store()
    safe_limit = _clamp_limit(limit, max_val=20)
    safe_radius = _clamp_radius(nearby_stops_radius_m, max_val=5000)
    addresses = await api_client.geocode_address(query, limit=safe_limit, prefer_tallinn=True)
    if not addresses:
        return {
            "query": query,
            "count": 0,
            "addresses": [],
            "nearby_stops": [],
            "error": f"Aadressi '{query}' ei leitud Maa-ameti In-ADS registrist.",
        }

    top = addresses[0]
    nearby = store.get_nearby_stops(
        lat=top.lat, lng=top.lng, radius_meters=safe_radius, limit=8
    )
    return {
        "query": query,
        "radius_meters": safe_radius,
        "nearby_stops_radius_m": safe_radius,
        "count": len(addresses),
        "addresses": [a.model_dump() for a in addresses],
        "nearby_stops": [s.model_dump() for s in nearby],
    }


# ============================================================================
# 2. VÄLJUMISTE JA SÕIDUPLAANIDE TÖÖRIISTAD (DEPARTURES, SIRI & GTFS SCHEDULE)
# ============================================================================


@server.tool(
    name="get_departures",
    description=(
        "Pärib Tallinna transpordiameti SIRI reaalajas andmevoost järgmised väljumised valitud peatusest "
        "(reaalajas kellaaeg, graafikuaeg, hälve, madalapõhjalisus). Seob iga väljumisega intelligentse "
        "algoritmiga (Matching V2.1: marsruudi peatuste ahel, liikumisvektor, teekonnapikkus) reaalselt läheneva "
        "sõiduki GPS-i, lisades 'map_url', 'vehicle_number', 'vehicle_stops_away', 'vehicle_current_stop', "
        "'vehicle_next_stop', 'vehicle_status' ja 'vehicle_match_confidence' ning kuvab tulemused interaktiivsel kaardil. Toetab ka aadressi sisestamist."
    ),
    annotations=SAFE_REALTIME_ANNOTATIONS,
    meta=MAP_TOOL_META,
    structured_output=True,
)
async def get_departures(
    stop: str,
    route_filter: Optional[str] = None,
    limit: int = 10,
) -> Dict[str, Any]:
    """
    Args:
        stop: Peatuse nimi (nt 'Oblika tee', 'Oismae'), kood (nt '19001-1'), SIRI ID (nt '1579') või aadress.
        route_filter: Valikuline liinifilter (nt '8', '8A', '48', 'T6', 'tramm 3').
        limit: Maksimaalne väljumiste arv (vaikimisi 10).
    """
    raw = stop.strip()
    if not raw:
        return {"error": "Peatuse nimi või kood on tühi.", "departures": []}

    await _ensure_store()
    safe_limit = _clamp_limit(limit, max_val=100)

    resolved_stops, res_meta = await _resolve_location_to_stops(raw, max_stops=8, walk_radius_m=450)
    valid_stops = [s for s in resolved_stops if s.siri_id is not None]
    if res_meta.get("resolved_as") in ("address_inads", "coordinates", "stop_fallback", "stop_name"):
        valid_stops = valid_stops[:4]

    if not valid_stops:
        return {
            "error": f"Peatust '{stop}' ei leitud või sellel puuduvad aktiivsed SIRI reaalaja koodid.",
            "departures": [],
        }

    target_filter, filter_req_type = _normalize_route_filter(route_filter)

    async def _fetch_platform(s: Stop):
        if s.siri_id is None:
            return s, [], None
        try:
            deps = await api_client.fetch_departures(s.siri_id)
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
    fetch_results, active_vehicles = await asyncio.gather(
        asyncio.gather(*fetch_tasks),
        _safe_fetch_vehicles(),
    )

    all_departures = []
    platforms_info = []

    for s, deps, exc in fetch_results:
        if exc:
            logger.error("Viga väljumiste päringul peatusele %s (siriID %s): %s", s.id, s.siri_id, exc)
            continue

        for d in deps:
            if not _route_matches_filter(d.route_num, d.transport_type, target_filter, filter_req_type):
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

    all_departures.sort(key=lambda x: x["remaining_seconds"])

    # Kasutatud sõidukid piiritletakse peatuse (stop_id) kaupa, et sama buss saaks sobituda järjestikustele platvormidele
    used_by_stop: Dict[str, set[str]] = {}
    for dep in all_departures:
        stop_key = str(dep.get("stop_id") or "")
        stop_used = used_by_stop.setdefault(stop_key, set())
        best_v, v_status, v_conf, v_dist, extra = store.find_matching_vehicle(
            dep=dep,
            active_vehicles=active_vehicles,
            used_vehicles=stop_used,
        )
        if best_v is not None:
            if best_v.vehicle_number:
                stop_used.add(best_v.vehicle_number)
            dep["vehicle_number"] = best_v.vehicle_number
            dep["vehicle_distance_m"] = v_dist
            dep["vehicle_route_distance_m"] = extra["route_distance_m"]
            dep["vehicle_stops_away"] = extra["stops_away"]
            dep["vehicle_current_stop"] = extra["current_stop"]
            dep["vehicle_next_stop"] = extra["next_stop"]
            dep["vehicle_lat"] = best_v.lat
            dep["vehicle_lng"] = best_v.lng
            dep["vehicle_bearing_deg"] = best_v.bearing_deg
            dep["map_url"] = best_v.map_url
            dep["vehicle_status"] = v_status
            dep["vehicle_match_confidence"] = v_conf
        else:
            dep["vehicle_number"] = None
            dep["vehicle_distance_m"] = None
            dep["vehicle_route_distance_m"] = None
            dep["vehicle_stops_away"] = None
            dep["vehicle_current_stop"] = None
            dep["vehicle_next_stop"] = None
            dep["vehicle_lat"] = None
            dep["vehicle_lng"] = None
            dep["vehicle_bearing_deg"] = None
            dep["map_url"] = None
            dep["vehicle_status"] = v_status
            dep["vehicle_match_confidence"] = v_conf

    resp: Dict[str, Any] = {
        "searched_stop": stop,
        "platforms_queried": platforms_info,
        "departures_count": len(all_departures[:safe_limit]),
        "departures": all_departures[:safe_limit],
        "_ui_query": {
            "tool": "get_departures",
            "args": {
                "stop": stop,
                **({"route_filter": route_filter} if route_filter else {}),
                "limit": safe_limit,
            },
        },
    }
    if res_meta.get("resolved_as") == "address_inads" and res_meta.get("label"):
        resp["resolved_via_address"] = res_meta["label"]
    return resp


@server.tool(
    name="get_schedule",
    description=(
        "Pärib Tallinna ühistranspordi (bussid, trammid, trollid) ametliku GTFS sõiduplaani kindla peatuse, "
        "kuupäeva ('today', 'tomorrow' või 'YYYY-MM-DD') ja kellaajavahemiku jaoks. "
        "Tagastab ka kogu päeva esimese ja viimase väljumise (sobib küsimusteks nagu 'mis kell läheb homme esimene buss' "
        "või 'mis kell läheb viimane tramm')."
    ),
    annotations=SAFE_READ_ONLY_ANNOTATIONS,
    meta=SAFE_TOOL_META,
)
async def get_schedule(
    stop: str,
    route_filter: Optional[str] = None,
    date: Optional[str] = None,
    from_time: Optional[str] = None,
    to_time: Optional[str] = None,
    limit: int = 20,
) -> Dict[str, Any]:
    """
    Args:
        stop: Peatuse nimi (nt 'Oblika tee', 'Viru'), kood (nt '19001-1') või SIRI ID.
        route_filter: Valikuline liinifilter (nt '8', 'T4', 'tramm 4', 'troll 81').
        date: Kuupäev: 'today', 'tomorrow', 'täna', 'homme' või 'YYYY-MM-DD' (vaikimisi täna).
        from_time: Alguskellaaeg formaadis 'HH:MM' (tänase päeva puhul vaikimisi praegune aeg, tulevikus '00:00').
        to_time: Valikuline lõppkellaaeg formaadis 'HH:MM' (nt '23:59' või üle kesköö '01:00'/'25:00').
        limit: Maksimaalne väljumiste arv (vaikimisi 20).
    """
    if not stop.strip():
        return {"error": "Peatuse nimi või kood on tühi.", "departures": []}

    await _ensure_store()
    safe_limit = _clamp_limit(limit, max_val=100)
    try:
        target_date, is_today = parse_target_date(date)
    except ValueError:
        return {"error": f"Vigane kuupäev '{date}'. Kasuta formaati 'YYYY-MM-DD', 'today' või 'tomorrow'."}

    if from_time:
        from_sec = parse_gtfs_time_to_seconds(from_time)
        if from_sec is None:
            return {"error": f"Vigane alguskellaaeg '{from_time}'. Kasuta formaati 'HH:MM'."}
    elif is_today:
        now_tln = datetime.now(TALLINN_TZ)
        from_sec = now_tln.hour * 3600 + now_tln.minute * 60
    else:
        from_sec = 0

    to_sec: Optional[int] = None
    if to_time:
        to_sec = parse_gtfs_time_to_seconds(to_time)
        if to_sec is None:
            return {"error": f"Vigane lõppkellaaeg '{to_time}'. Kasuta formaati 'HH:MM'."}
        # Üle kesköö ulatuv ajavahemik, nt from_time="23:00", to_time="01:00"
        if to_sec < from_sec:
            to_sec += 86400

    stops, meta = await _resolve_location_to_stops(stop, max_stops=6, walk_radius_m=450)
    if not stops:
        return {"error": f"Peatust '{stop}' ei leitud.", "departures": []}

    target_filter, filter_req_type = _normalize_route_filter(route_filter)
    stop_codes = [s.id for s in stops]

    sched = await gtfs_store.get_schedule(
        stop_codes=stop_codes,
        target_date=target_date,
        route_num=target_filter,
        transport_type=filter_req_type,
        from_seconds=from_sec,
        to_seconds=to_sec,
        limit=safe_limit,
    )
    return {
        "searched_stop": stop,
        "resolved": meta,
        "platforms_queried": [{"stop_id": s.id, "name": s.name, "routes": s.routes} for s in stops],
        "route_filter": route_filter,
        "date": sched["date"],
        "from_time": f"{from_sec // 3600:02d}:{(from_sec % 3600) // 60:02d}",
        "to_time": to_time,
        "total_day_departures": sched["total_day_departures"],
        "first_departure": sched["first_departure"],
        "last_departure": sched["last_departure"],
        "count": len(sched["departures"]),
        "departures": sched["departures"],
    }


# ============================================================================
# 3. LIINIDE JA TEEKONNAPLANEERIMISE TÖÖRIISTAD (ROUTES & TRIP PLANNER)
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
        transport_type: Valikuline filter: 'bus', 'tram', 'trolley', 'night_bus', 'regional_bus'.
    """
    await _ensure_store()
    filter_type: Optional[TransportType] = None
    if transport_type:
        filter_type = TransportType.from_code(transport_type)
        if filter_type == TransportType.UNKNOWN:
            return {
                "error": f"Tundmatu transpordiliik '{transport_type}'. Lubatud: 'bus', 'tram', 'trolley', 'night_bus', 'regional_bus'.",
                "count": 0,
                "routes": [],
            }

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

    results.sort(key=lambda x: _route_sort_key(x["route_num"]))
    return {
        "transport_type": transport_type,
        "count": len(results),
        "routes": results,
    }


@server.tool(
    name="get_route_details",
    description=(
        "Tagastab konkreetse liini (nt buss nr 8, tramm T6, troll 81) täielikud detailid: mõlema suuna marsruudid, "
        "peatuste järjestatud nimekirja ning vaikimisi ka liinil hetkel reaalajas liikuvate sõidukite tervikpildi "
        "(järjestatuna suundade kaupa koos hetkepeatuse, kiiruse, kaardilingi, kokkujooksmise/bunching tuvastuse ja interaktiivse kaardiga)."
    ),
    annotations=SAFE_REALTIME_ANNOTATIONS,
    meta=MAP_TOOL_META,
    structured_output=True,
)
async def get_route_details(
    route_num: str,
    include_live_vehicles: bool = True,
) -> Dict[str, Any]:
    """
    Args:
        route_num: Liini number (nt '8', '8A', '48', 'T6', 'tramm 3', 'troll 81').
        include_live_vehicles: Kas lisada liinil hetkel sõitvate sõidukite reaalajas paigutus (vaikimisi True).
    """
    await _ensure_store()
    norm_num, req_type = _normalize_route_filter(route_num)
    if not norm_num:
        return {"error": f"Liini '{route_num}' ei leitud."}

    route = store.get_route(norm_num, req_type)
    if not route and req_type is None:
        route = store.get_route(norm_num)

    if not route:
        return {"error": f"Liini '{route_num}' ei leitud."}

    live_by_dir_idx: Dict[int, List[Dict[str, Any]]] = {}
    unassigned_vehicles: List[Dict[str, Any]] = []
    total_active = 0
    if include_live_vehicles:
        try:
            active_vehicles = await store.get_active_vehicles()
            for v in active_vehicles:
                if not _route_matches_filter(v.route_num, v.transport_type, route.route_num.upper(), route.transport_type):
                    continue
                total_active += 1
                dir_idx, _, curr_stop, next_stop, s_idx = store.locate_vehicle_on_route_indexed(v)
                v_entry = {
                    "vehicle_number": v.vehicle_number,
                    "destination": v.destination,
                    "stop_index": s_idx,
                    "current_stop_name": curr_stop,
                    "next_stop_name": next_stop,
                    "speed_kmh": v.speed_kmh,
                    "bearing_deg": v.bearing_deg,
                    "low_floor": v.low_floor,
                    "lat": v.lat,
                    "lng": v.lng,
                    "map_url": v.map_url,
                }
                if dir_idx is not None and 0 <= dir_idx < len(route.directions):
                    live_by_dir_idx.setdefault(dir_idx, []).append(v_entry)
                else:
                    unassigned_vehicles.append(v_entry)
        except Exception as exc:
            logger.warning("Reaalajas sõidukite laadimine liini detailidele ebaõnnestus: %s", exc)

    directions_data = []
    for dir_i, d in enumerate(route.directions):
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
        dir_entry: Dict[str, Any] = {
            "direction_id": d.direction_id,
            "name": d.name,
            "stops_count": len(stops_info),
            "stops": stops_info,
        }
        if include_live_vehicles:
            dir_vehicles = sorted(
                live_by_dir_idx.get(dir_i, []),
                key=lambda x: x["stop_index"] if x["stop_index"] is not None else -1,
            )
            last_stop_idx = len(d.stops) - 1
            for idx, v_item in enumerate(dir_vehicles):
                s_curr = v_item["stop_index"]
                if (
                    idx + 1 < len(dir_vehicles)
                    and s_curr is not None
                    and dir_vehicles[idx + 1]["stop_index"] is not None
                ):
                    s_ahead = dir_vehicles[idx + 1]["stop_index"]
                    gap = s_ahead - s_curr
                    v_item["stops_gap_to_ahead"] = gap
                    # Ära märgi lõpp-peatustes seisvaid busse kokkujooksmiseks (bunching)
                    in_service_segment = (0 < s_curr < last_stop_idx) and (0 < s_ahead < last_stop_idx)
                    v_item["bunching"] = in_service_segment and gap <= 1
                else:
                    v_item["stops_gap_to_ahead"] = None
                    v_item["bunching"] = False
            dir_entry["active_vehicles_count"] = len(dir_vehicles)
            dir_entry["active_vehicles"] = dir_vehicles

        directions_data.append(dir_entry)

    result: Dict[str, Any] = {
        "route_num": route.route_num,
        "transport_type": route.transport_type.value,
        "operator": route.operator,
        "directions": directions_data,
    }
    if include_live_vehicles:
        result["total_active_vehicles"] = total_active
        if unassigned_vehicles:
            result["unassigned_vehicles"] = unassigned_vehicles
    result["_ui_query"] = {
        "tool": "get_route_details",
        "args": {"route_num": route.route_num, "include_live_vehicles": include_live_vehicles},
    }
    return result


@server.tool(
    name="find_direct_routes",
    description="Leiab otseliinid kahe peatuse vahel (ilma ümberistumiseta), kuvades peatuste arvu ja eeldatava sõiduaja minutites.",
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
    if not from_stop.strip() or not to_stop.strip():
        return {
            "from_stop": from_stop,
            "to_stop": to_stop,
            "error": "Lähte- ja sihtpeatus peavad olema määratud.",
            "count": 0,
            "direct_routes": [],
        }

    await _ensure_store()
    safe_limit = _clamp_limit(limit, max_val=100)
    direct_routes = store.find_direct_routes(
        from_stop_query=from_stop, to_stop_query=to_stop, limit=safe_limit
    )

    seg_keys = [
        (item["route_num"], item["transport_type"], item["from_stop_id"], item["to_stop_id"])
        for item in direct_routes
    ]
    seg_durations = await gtfs_store.get_segment_travel_minutes_batch(seg_keys)

    for item, key in zip(direct_routes, seg_keys):
        gtfs_min = seg_durations.get(key)
        item["estimated_minutes"] = gtfs_min if gtfs_min is not None else max(2, round(item["stops_between"] * 1.8))
        item["duration_source"] = "gtfs_schedule" if gtfs_min is not None else "estimate"

    return {
        "from_stop": from_stop,
        "to_stop": to_stop,
        "count": len(direct_routes),
        "direct_routes": direct_routes,
    }


@server.tool(
    name="plan_trip",
    description=(
        "Planeerib ühistransporditeekonna kahe punkti vahel Tallinnas (0 või 1 ümberistumisega) ja kuvab marsruudi interaktiivsel kaardil. "
        "Sisendiks sobib peatuse nimi (ka täpitähtedeta), kood, aadress/huvipunkt (nt 'Telliskivi 60a', 'Lennujaam', "
        "'Pirita rand' Maa-ameti In-ADS kaudu) või koordinaadid ('59.4369, 24.7535'). "
        "Arvestab jalutuskäiku naaberplatvormide vahel, lisab sõiduaja minutites ja reaalajas SIRI järgmised väljumised."
    ),
    annotations=SAFE_REALTIME_ANNOTATIONS,
    meta=MAP_TOOL_META,
    structured_output=True,
)
async def plan_trip(
    origin: str,
    destination: str,
    max_transfers: int = 1,
    include_realtime: bool = True,
    limit: int = 5,
) -> Dict[str, Any]:
    """
    Args:
        origin: Lähtepunkt — peatuse nimi/kood, aadress/huvipunkt (nt 'Telliskivi 60a') või 'lat,lng'.
        destination: Sihtpunkt — peatuse nimi/kood, aadress/huvipunkt (nt 'Lennujaam') või 'lat,lng'.
        max_transfers: Maksimaalne ümberistumiste arv: 0 (ainult otseliinid) või 1 (vaikimisi 1).
        include_realtime: Kas lisada reaalajas SIRI järgmised väljumised (vaikimisi True).
        limit: Maksimaalne teekonnavariantide arv (vaikimisi 5).
    """
    if not origin.strip() or not destination.strip():
        return {"error": "Lähte- ja sihtpunkt peavad olema määratud.", "options": []}

    await _ensure_store()
    safe_limit = _clamp_limit(limit, max_val=20)
    safe_transfers = max(0, min(1, max_transfers))

    (from_stops, origin_meta), (to_stops, dest_meta) = await asyncio.gather(
        _resolve_location_to_stops(origin, max_stops=8, walk_radius_m=600),
        _resolve_location_to_stops(destination, max_stops=8, walk_radius_m=600),
    )

    if not from_stops:
        return {
            "origin": origin_meta,
            "destination": dest_meta,
            "error": f"Lähtepunkti '{origin}' lähedalt ei leitud ühistranspordipeatusi.",
            "options": [],
        }
    if not to_stops:
        return {
            "origin": origin_meta,
            "destination": dest_meta,
            "error": f"Sihtpunkti '{destination}' lähedalt ei leitud ühistranspordipeatusi.",
            "options": [],
        }

    # Võtame reaalaja hindamiseks piiratud hulga kandidaate taustalõimes, et ööliinid ei tõrjuks päevaseid liine välja
    candidate_pool_size = min(max(safe_limit * 3, 12), 24) if include_realtime else safe_limit
    candidates = await asyncio.to_thread(
        store.plan_trip_candidates,
        from_stops,
        to_stops,
        safe_transfers,
        280,
        candidate_pool_size,
    )

    if not candidates:
        return {
            "origin": origin_meta,
            "destination": dest_meta,
            "count": 0,
            "options": [],
            "note": "Otseliini ega 1 ümberistumisega ühendust ei leitud antud punktide vahel.",
        }

    # Mitteblokeeriv partii-päring kõigi etappide GTFS sõiduaegadele
    seg_keys = [
        (leg["route_num"], leg["transport_type"], leg["from_stop_id"], leg["to_stop_id"])
        for opt in candidates
        for leg in opt["legs"]
    ]
    seg_durations = await gtfs_store.get_segment_travel_minutes_batch(seg_keys)

    for opt in candidates:
        total_ride_min = 0
        for leg in opt["legs"]:
            key = (leg["route_num"], leg["transport_type"], leg["from_stop_id"], leg["to_stop_id"])
            gtfs_min = seg_durations.get(key)
            ride_min = gtfs_min if gtfs_min is not None else max(2, round(leg["stops_between"] * 1.8))
            leg["estimated_minutes"] = ride_min
            leg["duration_source"] = "gtfs_schedule" if gtfs_min is not None else "estimate"
            total_ride_min += ride_min
        walk_min = round(opt.get("walk_meters", 0) / 75.0)
        opt["estimated_ride_minutes"] = total_ride_min
        opt["estimated_walk_minutes"] = walk_min
        opt["estimated_total_minutes"] = total_ride_min + walk_min + (4 if opt["transfers"] else 0)

    candidates.sort(key=lambda x: (x["estimated_total_minutes"], x["transfers"], x["total_stops"]))

    if include_realtime:
        siri_ids_needed: set[int] = set()
        for opt in candidates:
            for leg in opt["legs"]:
                if leg.get("from_siri_id") is not None:
                    siri_ids_needed.add(int(leg["from_siri_id"]))

        async def _safe_siri(sid: int):
            try:
                return sid, await api_client.fetch_departures(sid)
            except Exception as exc:
                logger.debug("SIRI päring ebaõnnestus plan_trip sees (siri_id=%s): %s", sid, exc)
                return sid, []

        siri_pairs = await asyncio.gather(*(_safe_siri(sid) for sid in siri_ids_needed))
        siri_map = dict(siri_pairs)

        for opt in candidates:
            first_leg_arrival_min: Optional[int] = None
            final_walk_min = round(opt["legs"][-1].get("to_walk_m", 0) / 75.0)

            for leg_idx, leg in enumerate(opt["legs"]):
                sid = leg.get("from_siri_id")
                deps = siri_map.get(sid, []) if sid is not None else []
                leg_type = TransportType.from_code(leg["transport_type"])
                leg_r_num = leg["route_num"].upper()
                route_deps = [
                    d
                    for d in deps
                    if _route_matches_filter(d.route_num, d.transport_type, leg_r_num, leg_type)
                ]
                # Eelista etapi suunaga klappivaid väljumisi (väldib vastassuuna sobitamist ühispeatustes)
                dir_deps = [d for d in route_deps if _departure_matches_direction(d.destination, leg["direction_name"])]
                matching_deps = dir_deps if dir_deps else route_deps
                matching_deps.sort(key=lambda d: d.remaining_seconds)

                if leg_idx == 0:
                    walk_start_min = round(leg.get("from_walk_m", 0) / 75.0)
                    catchable_leg1 = [d for d in matching_deps if d.remaining_minutes >= walk_start_min]
                    chosen_leg1 = catchable_leg1[:3] if catchable_leg1 else matching_deps[:2]
                    leg["next_departures"] = [
                        {
                            "expected_time": d.expected_time,
                            "remaining_minutes": d.remaining_minutes,
                            "delay_text": d.delay_text,
                            "destination": d.destination,
                            "low_floor": d.low_floor,
                        }
                        for d in chosen_leg1
                    ]
                    if catchable_leg1:
                        first_leg_arrival_min = catchable_leg1[0].remaining_minutes + leg["estimated_minutes"]
                else:
                    transfer_walk_min = max(1, round(leg.get("transfer_walk_m", 0) / 70.0))
                    min_board_min = (first_leg_arrival_min or 0) + transfer_walk_min
                    catchable = [d for d in matching_deps if d.remaining_minutes >= min_board_min]
                    chosen = catchable[:3] if catchable else matching_deps[:2]
                    leg["next_departures"] = [
                        {
                            "expected_time": d.expected_time,
                            "remaining_minutes": d.remaining_minutes,
                            "delay_text": d.delay_text,
                            "destination": d.destination,
                            "low_floor": d.low_floor,
                        }
                        for d in chosen
                    ]
                    if first_leg_arrival_min is not None and catchable:
                        wait_min = catchable[0].remaining_minutes - first_leg_arrival_min
                        opt["transfer_wait_minutes"] = wait_min
                        opt["realtime_total_minutes"] = (
                            catchable[0].remaining_minutes + leg["estimated_minutes"] + final_walk_min
                        )

            if opt["transfers"] == 0 and first_leg_arrival_min is not None:
                opt["realtime_total_minutes"] = first_leg_arrival_min + final_walk_min

        # Järjesta ümber reaalse kogukestuse alusel ENNE [:safe_limit] lõikamist
        candidates.sort(
            key=lambda x: (
                0 if x.get("realtime_total_minutes") is not None else 1,
                x.get("realtime_total_minutes")
                if x.get("realtime_total_minutes") is not None
                else x["estimated_total_minutes"] + 30,
                x["transfers"],
                x["estimated_total_minutes"],
            )
        )

    top_options = candidates[:safe_limit]
    for opt in top_options:
        opt.pop("score", None)

    return {
        "origin": origin_meta,
        "destination": dest_meta,
        "max_transfers": safe_transfers,
        "count": len(top_options),
        "options": top_options,
    }


# ============================================================================
# 4. REAALAJAS GPS ASUKOHTADE TÖÖRIISTAD (REAL-TIME VEHICLES & FLEET)
# ============================================================================


@server.tool(
    name="get_vehicle_locations",
    description=(
        "Pärib Tallinna ühistranspordi sõidukite reaalajas GPS asukohad (koordinaadid, kiirus km/h, liikumissuund, "
        "sihtkoht, garaažinumber, hetkepeatus 'current_stop_name', järgmine peatus 'next_stop_name' ja Google Maps 'map_url') "
        "ning kuvab sõidukid interaktiivsel reaalajas kaardil. Toetab filtreerimist liini, transpordiliigi, sihtkoha, "
        "garaažinumbri ning asukoha läheduse (peatuse või koordinaatide ja valikulise raadiuse 'radius_meters') järgi."
    ),
    annotations=SAFE_REALTIME_ANNOTATIONS,
    meta=MAP_TOOL_META,
    structured_output=True,
)
async def get_vehicle_locations(
    route_num: Optional[str] = None,
    transport_type: Optional[str] = None,
    destination: Optional[str] = None,
    vehicle_number: Optional[str] = None,
    near_stop: Optional[str] = None,
    near_lat: Optional[float] = None,
    near_lng: Optional[float] = None,
    radius_meters: Optional[int] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """
    Args:
        route_num: Valikuline liinifilter (nt '8', '8A', '48', 'T6', 'tramm 3', '3').
        transport_type: Valikuline transpordiliigi filter: 'bus', 'tram', 'trolley', 'night_bus'.
        destination: Valikuline sihtkoha filter (nt 'Väike-Õismäe', 'Äigrumäe').
        vehicle_number: Valikuline konkreetse sõiduki garaažinumber (nt '1243', '3395').
        near_stop: Valikuline peatuse nimi/kood (nt 'Oblika tee'), mille suhtes sõidukid kauguse järgi reastada/filtreerida.
        near_lat: Valikuline laiuskraad (WGS84), mille suhtes sõidukid reastada/filtreerida.
        near_lng: Valikuline pikkuskraad (WGS84), mille suhtes sõidukid reastada/filtreerida.
        radius_meters: Valikuline otsinguraadius meetrites (rakendub koos 'near_stop' või 'near_lat'/'near_lng' parameetriga, nt 1500).
        limit: Maksimaalne sõidukite arv (vaikimisi 100).
    """
    await _ensure_store()
    safe_limit = _clamp_limit(limit, max_val=200)
    safe_radius = _clamp_radius(radius_meters) if radius_meters is not None else None

    filter_type: Optional[TransportType] = None
    if transport_type:
        filter_type = TransportType.from_code(transport_type)
        if filter_type == TransportType.UNKNOWN:
            return {
                "error": f"Tundmatu transpordiliik '{transport_type}'. Lubatud: 'bus', 'tram', 'trolley', 'night_bus', 'regional_bus'.",
                "count": 0,
                "vehicles": [],
            }

    ref_lat = near_lat
    ref_lng = near_lng
    if (ref_lat is not None or ref_lng is not None) and (
        ref_lat is None or ref_lng is None or not _is_valid_wgs84(ref_lat, ref_lng)
    ):
        return {"error": "Vigased WGS84 koordinaadid (near_lat/near_lng).", "count": 0, "vehicles": []}
    matched_stop_name = None
    if near_stop is not None:
        near_clean = near_stop.strip()
        if not near_clean:
            return {"error": "Parameeter 'near_stop' on tühi.", "count": 0, "vehicles": []}
        found_stops, res_meta = await _resolve_location_to_stops(near_clean, max_stops=1, walk_radius_m=600)
        if found_stops:
            ref_lat = res_meta.get("lat", found_stops[0].lat)
            ref_lng = res_meta.get("lng", found_stops[0].lng)
            matched_stop_name = res_meta.get("label") or f"{found_stops[0].name} (ID: {found_stops[0].id})"
        else:
            return {
                "error": f"Asukohta või peatust '{near_stop}' ei leitud.",
                "near_stop": near_stop,
                "count": 0,
                "vehicles": [],
            }

    vehicles = await store.get_active_vehicles()

    target_route, route_req_type = _normalize_route_filter(route_num)
    if route_req_type and not filter_type:
        filter_type = route_req_type

    dest_norm = normalize_text(destination) if destination else ""
    has_ref = ref_lat is not None and ref_lng is not None
    lat_margin = (safe_radius / 111_000.0) if (has_ref and safe_radius is not None) else None
    lng_margin = (safe_radius / 56_000.0) if (has_ref and safe_radius is not None) else None

    filtered = []
    for v in vehicles:
        if filter_type and v.transport_type != filter_type:
            continue
        if target_route and not _route_matches_filter(v.route_num, v.transport_type, target_route, filter_type):
            continue
        if vehicle_number:
            if v.vehicle_number.strip().lower() != vehicle_number.strip().lower():
                continue
        if dest_norm:
            v_dest_norm = normalize_text(v.destination)
            if not v_dest_norm or (dest_norm not in v_dest_norm and v_dest_norm not in dest_norm):
                continue

        dist: Optional[float] = None
        if ref_lat is not None and ref_lng is not None:
            if lat_margin is not None and lng_margin is not None:
                if abs(v.lat - ref_lat) > lat_margin or abs(v.lng - ref_lng) > lng_margin:
                    continue
            dist = haversine_distance(ref_lat, ref_lng, v.lat, v.lng)
            if safe_radius is not None and dist > safe_radius:
                continue

        v_dict = v.model_dump()
        if dist is not None:
            v_dict["distance_m"] = int(round(dist))
        filtered.append((v, v_dict))

    if has_ref:
        filtered.sort(key=lambda x: x[1].get("distance_m", float("inf")))

    output_vehicles = []
    for v, v_dict in filtered[:safe_limit]:
        _, curr_stop, next_stop, _ = store.locate_vehicle_on_route(v)
        v_dict["current_stop_name"] = curr_stop
        v_dict["next_stop_name"] = next_stop
        output_vehicles.append(v_dict)

    ui_args: Dict[str, Any] = {"limit": safe_limit}
    if route_num:
        ui_args["route_num"] = route_num
    if transport_type:
        ui_args["transport_type"] = transport_type
    if destination:
        ui_args["destination"] = destination
    if vehicle_number:
        ui_args["vehicle_number"] = vehicle_number
    if near_stop:
        ui_args["near_stop"] = near_stop
    elif near_lat is not None and near_lng is not None:
        ui_args["near_lat"] = near_lat
        ui_args["near_lng"] = near_lng
    if safe_radius is not None:
        ui_args["radius_meters"] = safe_radius

    return {
        "route_filter": route_num,
        "transport_type": transport_type,
        "destination_filter": destination,
        "vehicle_number_filter": vehicle_number,
        "near_stop": matched_stop_name or near_stop,
        "near_lat": ref_lat,
        "near_lng": ref_lng,
        "radius_meters": safe_radius,
        "count": len(output_vehicles),
        "vehicles": output_vehicles,
        "_ui_query": {"tool": "get_vehicle_locations", "args": ui_args},
    }


# ============================================================================
# 5. MCP RESSURSID (RESOURCES & MCP APP UI)
# ============================================================================


@server.resource(
    MAP_APP_URI,
    name="Tallinna Ühistranspordi kaart",
    title="Tallinna Ühistranspordi reaalajas kaart",
    description="Interaktiivne reaalajas ühistranspordikaart (MCP App UI) otse vestlusaknas kuvamiseks.",
    mime_type=MAP_APP_MIME_TYPE,
    meta=MAP_RESOURCE_META,
)
async def get_map_app_html() -> str:
    """Tagastab iseseisva (single-file) MCP App HTML rakenduse interaktiivse kaardi jaoks (mtime vahemäluga)."""
    global _map_html_cache
    override = os.environ.get("TLNTRANSPORT_MAP_APP_HTML")
    if override:
        html_path = Path(override).resolve()
        if html_path.suffix.lower() not in (".html", ".htm"):
            raise ValueError("TLNTRANSPORT_MAP_APP_HTML peab viitama .html failile.")
    else:
        html_path = (STATIC_DIR / "map_app.html").resolve()

    if not html_path.is_file():
        raise FileNotFoundError("MCP App kaardifail puudub.")

    stat = html_path.stat()
    if stat.st_size > _MAX_MAP_HTML_BYTES:
        raise ValueError("MCP App kaardifail ületab 1 MiB piirangu.")

    if _map_html_cache[0] == html_path and _map_html_cache[1] == stat.st_mtime:
        return _map_html_cache[2]

    content = await asyncio.to_thread(html_path.read_text, "utf-8")
    _map_html_cache = (html_path, stat.st_mtime, content)
    return content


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
    buses = sum(1 for r in store.routes_list if r.transport_type in (TransportType.BUS, TransportType.NIGHT_BUS))
    trams = sum(1 for r in store.routes_list if r.transport_type == TransportType.TRAM)
    trolleys = sum(1 for r in store.routes_list if r.transport_type == TransportType.TROLLEY)
    regional = sum(1 for r in store.routes_list if r.transport_type == TransportType.REGIONAL_BUS)
    extra = f" ja {regional} maakonnaliini" if regional else ""
    return (
        f"Kokku {len(store.routes_list)} liini: "
        f"{buses} bussiliini, {trams} trammiliini, {trolleys} trolliliini{extra}."
    )


@server.resource("tallinn://fleet/status")
async def get_fleet_status() -> str:
    """Tallinna liinidel hetkel reaalajas liikuvate sõidukite staatus."""
    await _ensure_store()
    vehicles = await store.get_active_vehicles()
    buses = sum(1 for v in vehicles if v.transport_type in (TransportType.BUS, TransportType.NIGHT_BUS))
    trams = sum(1 for v in vehicles if v.transport_type == TransportType.TRAM)
    trolleys = sum(1 for v in vehicles if v.transport_type == TransportType.TROLLEY)
    regional = sum(1 for v in vehicles if v.transport_type == TransportType.REGIONAL_BUS)
    extra = f" ja {regional} maakonnaliini bussi" if regional else ""
    return (
        f"Tallinna tänavatel liigub hetkel reaalajas {len(vehicles)} sõidukit: "
        f"{buses} bussi, {trams} trammi, {trolleys} trolli{extra}."
    )


@server.resource("tallinn://delays/summary")
async def get_delays_summary() -> str:
    """Tallinna ühistranspordi reaalajas graafikuhälvete ja suurimate hilinejate ülevaade."""
    global _delays_cache_time, _delays_cache_text
    now = time.monotonic()
    if _delays_cache_text and (now - _delays_cache_time) < 30.0:
        return _delays_cache_text

    async with _delays_cache_lock:
        now = time.monotonic()
        if _delays_cache_text and (now - _delays_cache_time) < 30.0:
            return _delays_cache_text

        await _ensure_store()
        hub_names = ["Viru", "Hobujaama", "Vabaduse väljak", "Balti jaam", "Estonia", "Keskuse"]
        hub_siri_ids: List[int] = []
        seen_ids: set[int] = set()
        for h_name in hub_names:
            if len(hub_siri_ids) >= 12:
                break
            matches = store.search_stops(h_name, limit=4)
            for s in matches:
                if (
                    normalize_text(s.name) == normalize_text(h_name)
                    and s.siri_id is not None
                    and s.siri_id not in seen_ids
                ):
                    seen_ids.add(s.siri_id)
                    hub_siri_ids.append(s.siri_id)
                    if len(hub_siri_ids) >= 12:
                        break

        async def _safe_hub(sid: int):
            try:
                return await api_client.fetch_departures(sid)
            except Exception:
                return []

        hub_results = await asyncio.gather(*(_safe_hub(sid) for sid in hub_siri_ids))
        all_deps = [d for batch in hub_results for d in batch]
        if not all_deps:
            return "Reaalajas graafikuhälvete andmed puuduvad hetkel."

        # Graafikus = -1 min kuni +2 min (tugevalt ettejõudnud sõiduk ei ole graafikus)
        on_time = sum(1 for d in all_deps if -60 <= d.delay_seconds <= 120)
        delayed_3m = [d for d in all_deps if d.delay_seconds >= 180]
        avg_delay_sec = round(sum(d.delay_seconds for d in all_deps) / len(all_deps))

        worst_by_route: Dict[str, int] = {}
        for d in delayed_3m:
            key = f"{d.transport_type.value} {d.route_num} ({d.destination})"
            if key not in worst_by_route or d.delay_seconds > worst_by_route[key]:
                worst_by_route[key] = d.delay_seconds

        top_delayed = sorted(worst_by_route.items(), key=lambda x: x[1], reverse=True)[:5]
        on_time_pct = round(100.0 * on_time / len(all_deps))

        summary = (
            f"Tallinna sõlmpeatuste reaalajas graafikuseis ({len(all_deps)} väljumist kontrollitud): "
            f"{on_time_pct}% on graafikus (-1..+2 min hälve), keskmine hälve {calculate_delay_text(avg_delay_sec)}, "
            f"{len(delayed_3m)} väljumist hilineb 3+ min."
        )
        if top_delayed:
            worst_str = ", ".join(f"{k}: {calculate_delay_text(v)}" for k, v in top_delayed)
            summary += f" Suurimad hilinejad: {worst_str}."

        _delays_cache_text = summary
        _delays_cache_time = time.monotonic()
        return summary


# ============================================================================
# 6. MCP PROMPTS
# ============================================================================


@server.prompt("commute_assistant")
def commute_assistant_prompt(origin: str, destination: str) -> str:
    """Prompt teekonna planeerimiseks kahe punkti (peatuse või aadressi) vahel Tallinnas."""
    return (
        f"Kasutaja soovib sõita Tallinnas punktist '{origin}' punkti '{destination}'. "
        "Kasuta esmalt tööriista 'plan_trip', mis toetab nii peatusi kui ka aadresse/huvipunkte, "
        "otseliine ja 1 ümberistumisega ühendusi ning sisaldab reaalajas väljumisi. "
        "Kui kasutaja küsib konkreetse järgmise bussi asukohta kaardil, kasuta 'get_departures' "
        "ja esita vastuses alati klikitav kaardilink ('map_url') ning mitme peatuse kaugusel sõiduk on."
    )


@server.prompt("catch_next_bus")
def catch_next_bus_prompt(stop_or_address: str, route_num: str = "") -> str:
    """Prompt kontrollimiseks, millal järgmine buss/tramm tuleb ja kus see täpselt asub."""
    route_part = f" liinil '{route_num}'" if route_num else ""
    return (
        f"Kasutaja küsib järgmise väljumise kohta asukohast '{stop_or_address}'{route_part}. "
        "Kasuta tööriista 'get_departures' ja anna selge, lühike ülevaade: "
        "millal järgmine sõiduk saabub, kas see on graafikus või hilineb, millises peatuses see hetkel on, "
        "mitme peatuse kaugusel ning lisa klikitav Google Maps link ('map_url')."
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
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id", "mcp-session-id", "mcp-protocol-version"],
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
