from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional, Set, Tuple

from api import TallinnApiClient
from models import (
    Route,
    RouteDirection,
    Stop,
    TransportType,
    VehicleLocation,
)

logger = logging.getLogger(__name__)

EARTH_RADIUS_METERS = 6371000.0
STATIC_DATA_TTL = 86400.0  # 24 tundi
GPS_STALE_MAX_AGE = 60.0   # Ära serveeri vanu kummitusbusse kauem kui 60s

_ESTONIAN_TRANSLATION = str.maketrans(
    {
        "õ": "o",
        "ä": "a",
        "ö": "o",
        "ü": "u",
        "š": "s",
        "ž": "z",
        "Õ": "o",
        "Ä": "a",
        "Ö": "o",
        "Ü": "u",
        "Š": "s",
        "Ž": "z",
    }
)


def normalize_text(text: str) -> str:
    """Normaliseerib teksti otsinguks: eemaldab täpitähed (õ/ä/ö/ü/š/ž), teisendab väiketähtedeks ja ühtlustab tühikud."""
    if not text:
        return ""
    translated = text.translate(_ESTONIAN_TRANSLATION)
    decomposed = unicodedata.normalize("NFKD", translated)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[-–—/.,]+", " ", stripped.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_direction_terminus(direction_name: str) -> str:
    """Eraldab suunanimest ('Algus - Vahepunkt - Lõpp') lõpp-peatuse, lõhkumata sidekriipsuga nimesid (nt 'Väike-Õismäe')."""
    if not direction_name:
        return ""
    parts = [p.strip() for p in re.split(r"\s+[–—-]\s+", direction_name) if p.strip()]
    return normalize_text(parts[-1]) if parts else normalize_text(direction_name)


def haversine_distance(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Arvutab kahe WGS84 koordinaadi vahelise kauguse meetrites (Haversine valem)."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lng2 - lng1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    a = max(0.0, min(1.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_METERS * c


def calculate_bearing(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Arvutab asimuudi/suunanurga punktist 1 punkti 2 kraadides (0..360)."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_lambda = math.radians(lng2 - lng1)
    y = math.sin(delta_lambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(delta_lambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _route_sort_key(route_num: str) -> Tuple[int, int, str]:
    is_tram = route_num.startswith("T") and route_num[1:].isdigit()
    if is_tram:
        return (0, int(route_num[1:]), route_num)
    m = re.match(r"^(\d+)", route_num)
    if m:
        return (1, int(m.group(1)), route_num)
    return (2, 9999, route_num)


class TransportStore:
    def __init__(self, api_client: Optional[TallinnApiClient] = None):
        self.api = api_client or TallinnApiClient()
        self.stops_by_id: Dict[str, Stop] = {}
        self.stops_by_siri_id: Dict[int, Stop] = {}
        self.stops_list: List[Stop] = []

        self.routes_by_key: Dict[Tuple[TransportType, str], Route] = {}
        self.routes_by_num: Dict[str, Route] = {}
        self.routes_list: List[Route] = []

        self.stop_to_routes: Dict[str, Set[str]] = {}
        self._stop_search_index: List[Tuple[Stop, str, str, str, str, str, str]] = []

        self._gps_cache_time: float = 0.0
        self._gps_cache_data: List[VehicleLocation] = []
        self._gps_cache_ttl: float = 4.0
        self._last_init_time: float = 0.0
        self._static_lock = asyncio.Lock()
        self._gps_lock = asyncio.Lock()
        self._initialized = False

    @property
    def is_ready(self) -> bool:
        """Kas staatilised peatused ja liinid on mällu laaditud."""
        return self._initialized

    def _build_all_static_structures(
        self, stops_raw: str, routes_raw: str
    ) -> Tuple[
        Dict[str, Stop],
        Dict[int, Stop],
        List[Stop],
        Dict[Tuple[TransportType, str], Route],
        Dict[str, Route],
        List[Route],
        Dict[str, Set[str]],
        List[Tuple[Stop, str, str, str, str, str, str]],
    ]:
        new_stops_by_id, new_stops_by_siri_id, new_stops_list = self._parse_stops(stops_raw)
        (
            new_routes_by_key,
            new_routes_by_num,
            new_routes_list,
            new_stop_to_routes,
        ) = self._parse_routes(routes_raw)
        self._link_stops_and_routes(new_stops_by_id, new_stop_to_routes)
        new_search_index = self._build_stop_search_index(new_stops_list)
        return (
            new_stops_by_id,
            new_stops_by_siri_id,
            new_stops_list,
            new_routes_by_key,
            new_routes_by_num,
            new_routes_list,
            new_stop_to_routes,
            new_search_index,
        )

    async def initialize(self, force: bool = False) -> None:
        """Laadib peatused ja marsruudid mällu (taustalõimes parsimisega, aegub 24h järel)."""
        now = time.monotonic()
        if self._initialized and not force and (now - self._last_init_time) < STATIC_DATA_TTL:
            return

        async with self._static_lock:
            now = time.monotonic()
            if self._initialized and not force and (now - self._last_init_time) < STATIC_DATA_TTL:
                return

            logger.info("Laadime Tallinna transpordiameti peatused ja liinid...")
            try:
                stops_raw, routes_raw = await asyncio.gather(
                    self.api.fetch_stops_csv(),
                    self.api.fetch_routes_csv(),
                )

                (
                    new_stops_by_id,
                    new_stops_by_siri_id,
                    new_stops_list,
                    new_routes_by_key,
                    new_routes_by_num,
                    new_routes_list,
                    new_stop_to_routes,
                    new_search_index,
                ) = await asyncio.to_thread(self._build_all_static_structures, stops_raw, routes_raw)

                # Aatomiline asendamine
                self.stops_by_id = new_stops_by_id
                self.stops_by_siri_id = new_stops_by_siri_id
                self.stops_list = new_stops_list
                self.routes_by_key = new_routes_by_key
                self.routes_by_num = new_routes_by_num
                self.routes_list = new_routes_list
                self.stop_to_routes = new_stop_to_routes
                self._stop_search_index = new_search_index

                self._initialized = True
                self._last_init_time = time.monotonic()
                logger.info(
                    "Laaditud %d peatust ja %d liini.",
                    len(self.stops_by_id),
                    len(self.routes_list),
                )
            except Exception as exc:
                if self._initialized:
                    logger.warning("Staatiliste andmete uuendamine ebaõnnestus (%s); jätkame vahemäluga.", exc)
                    self._last_init_time = time.monotonic() - STATIC_DATA_TTL + 300.0
                    return
                raise

    @staticmethod
    def _build_stop_search_index(
        stops: List[Stop],
    ) -> List[Tuple[Stop, str, str, str, str, str, str]]:
        index = []
        for s in stops:
            index.append(
                (
                    s,
                    normalize_text(s.name),
                    normalize_text(s.street or ""),
                    normalize_text(s.area or ""),
                    normalize_text(s.city or ""),
                    s.id.lower(),
                    str(s.siri_id) if s.siri_id is not None else "",
                )
            )
        return index

    def _parse_stops(self, csv_text: str) -> Tuple[Dict[str, Stop], Dict[int, Stop], List[Stop]]:
        """Parsib stops.txt, arvestades eelmiselt realt päritavaid andmevälju ja koordinaatide sanitaarkontrolli."""
        new_stops_by_id: Dict[str, Stop] = {}
        new_stops_by_siri_id: Dict[int, Stop] = {}
        new_stops_list: List[Stop] = []

        lines = [line.strip() for line in csv_text.splitlines() if line.strip()]
        if not lines:
            return new_stops_by_id, new_stops_by_siri_id, new_stops_list

        header = [col.lstrip("\ufeff").upper() for col in lines[0].split(";")]
        col_idx = {name: i for i, name in enumerate(header)}

        id_idx = col_idx.get("ID", 0)
        siri_idx = col_idx.get("SIRIID", 1)
        lat_idx = col_idx.get("LAT", 2)
        lng_idx = col_idx.get("LNG", 3)
        stops_idx = col_idx.get("STOPS", 4)
        name_idx = col_idx.get("NAME", 5)
        street_idx = col_idx.get("STREET", 7)
        area_idx = col_idx.get("AREA", 8)
        city_idx = col_idx.get("CITY", 9)

        curr_name = ""
        curr_street = ""
        curr_area = ""
        curr_city = ""

        for line in lines[1:]:
            parts = line.split(";")
            if len(parts) <= max(lat_idx, lng_idx):
                continue

            stop_id = parts[id_idx].strip()
            if not stop_id:
                continue

            raw_name = parts[name_idx].strip() if len(parts) > name_idx else ""
            has_new_name = raw_name not in ("", "0")

            if has_new_name:
                curr_name = raw_name
                curr_street = (
                    parts[street_idx].strip()
                    if len(parts) > street_idx and parts[street_idx].strip() not in ("", "0")
                    else ""
                )
                curr_area = (
                    parts[area_idx].strip()
                    if len(parts) > area_idx and parts[area_idx].strip() not in ("", "0")
                    else ""
                )
                curr_city = (
                    parts[city_idx].strip()
                    if len(parts) > city_idx and parts[city_idx].strip() not in ("", "0")
                    else ""
                )
            else:
                if len(parts) > street_idx and parts[street_idx].strip() not in ("", "0"):
                    curr_street = parts[street_idx].strip()
                if len(parts) > area_idx and parts[area_idx].strip() not in ("", "0"):
                    curr_area = parts[area_idx].strip()
                if len(parts) > city_idx and parts[city_idx].strip() not in ("", "0"):
                    curr_city = parts[city_idx].strip()

            try:
                lat = float(parts[lat_idx]) / 100_000.0
                lng = float(parts[lng_idx]) / 100_000.0
            except ValueError:
                continue

            # Sanitaarkontroll vigaste (0,0 jms) koordinaatide vastu
            if not (57.0 <= lat <= 61.0 and 21.0 <= lng <= 29.0):
                continue

            siri_id = None
            if len(parts) > siri_idx and parts[siri_idx].strip().isdigit():
                siri_id = int(parts[siri_idx].strip())

            neighbours: List[str] = []
            if len(parts) > stops_idx and parts[stops_idx].strip():
                neighbours = [s.strip() for s in parts[stops_idx].split(",") if s.strip()]

            stop = Stop(
                id=stop_id,
                siri_id=siri_id,
                name=curr_name or stop_id,
                lat=lat,
                lng=lng,
                street=curr_street or None,
                area=curr_area or None,
                city=curr_city or None,
                neighbour_stops=neighbours,
                routes=[],
                map_url=f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}",
            )

            new_stops_by_id[stop_id] = stop
            if siri_id is not None:
                new_stops_by_siri_id[siri_id] = stop
            new_stops_list.append(stop)

        return new_stops_by_id, new_stops_by_siri_id, new_stops_list

    def _parse_routes(
        self, csv_text: str
    ) -> Tuple[
        Dict[Tuple[TransportType, str], Route],
        Dict[str, Route],
        List[Route],
        Dict[str, Set[str]],
    ]:
        """Parsib routes.txt, kaitstes liine transpordiliikide kollisioonide ja sõiduplaani eriridade eest."""
        new_routes_by_key: Dict[Tuple[TransportType, str], Route] = {}
        new_routes_by_num: Dict[str, Route] = {}
        new_routes_list: List[Route] = []
        new_stop_to_routes: Dict[str, Set[str]] = {}

        lines = [line.strip() for line in csv_text.splitlines() if line.strip()]
        if not lines:
            return new_routes_by_key, new_routes_by_num, new_routes_list, new_stop_to_routes

        header = [col.lstrip("\ufeff").upper() for col in lines[0].split(";")]
        col_idx = {name: i for i, name in enumerate(header)}

        routenum_idx = col_idx.get("ROUTENUM", 0)
        auth_idx = col_idx.get("AUTHORITY", 1)
        transport_idx = col_idx.get("TRANSPORT", 3)
        operator_idx = col_idx.get("OPERATOR", 4)
        routetype_idx = col_idx.get("ROUTETYPE", 8)
        routetag_idx = col_idx.get("ROUTETAG", 7)
        name_idx = col_idx.get("ROUTENAME", 10)
        stops_idx = col_idx.get("ROUTESTOPS", 13)

        curr_transport = TransportType.BUS
        curr_route_num = ""
        curr_operator = ""
        curr_authority = ""

        for line in lines[1:]:
            if line.startswith("#"):
                continue

            parts = line.split(";")
            if len(parts) <= max(routenum_idx, routetag_idx):
                continue

            # Kontrolli vigaseid/sõiduplaani eriridu ENNE oleku (curr_transport jms) muutmist
            potential_num = parts[routenum_idx].strip()
            if potential_num and (
                potential_num.startswith(("+", "-"))
                or "," in potential_num
                or len(potential_num) > 12
            ):
                continue

            if len(parts) > transport_idx and parts[transport_idx].strip():
                curr_transport = TransportType.from_code(parts[transport_idx].strip())

            if len(parts) > operator_idx and parts[operator_idx].strip():
                curr_operator = parts[operator_idx].strip()

            if len(parts) > auth_idx and parts[auth_idx].strip():
                curr_authority = parts[auth_idx].strip()

            if potential_num:
                if curr_transport == TransportType.TRAM and not potential_num.startswith("T"):
                    curr_route_num = f"T{potential_num}"
                else:
                    curr_route_num = potential_num

            if curr_route_num.startswith("T") and curr_route_num[1:].isdigit():
                curr_transport = TransportType.TRAM

            if not curr_route_num:
                continue

            direction_tag = ""
            for idx in (routetype_idx, routetag_idx, 8, 7):
                if len(parts) > idx and parts[idx].strip() in ("a-b", "b-a"):
                    direction_tag = parts[idx].strip()
                    break

            direction_name = parts[name_idx].strip() if len(parts) > name_idx else ""
            stops_str = parts[stops_idx].strip() if len(parts) > stops_idx else ""

            if not direction_tag or not stops_str:
                continue

            stop_ids = [s.strip() for s in stops_str.split(",") if s.strip()]

            route_key = (curr_transport, curr_route_num)
            if route_key not in new_routes_by_key:
                route = Route(
                    route_num=curr_route_num,
                    transport_type=curr_transport,
                    authority=curr_authority or None,
                    operator=curr_operator or None,
                    directions=[],
                )
                new_routes_by_key[route_key] = route
                new_routes_list.append(route)
                if curr_route_num not in new_routes_by_num or (
                    new_routes_by_num[curr_route_num].transport_type == TransportType.REGIONAL_BUS
                    and curr_transport != TransportType.REGIONAL_BUS
                ):
                    new_routes_by_num[curr_route_num] = route
            else:
                route = new_routes_by_key[route_key]

            route.directions.append(
                RouteDirection(
                    direction_id=direction_tag,
                    name=direction_name,
                    stops=stop_ids,
                )
            )

            for sid in stop_ids:
                if sid not in new_stop_to_routes:
                    new_stop_to_routes[sid] = set()
                new_stop_to_routes[sid].add(curr_route_num)

        return new_routes_by_key, new_routes_by_num, new_routes_list, new_stop_to_routes

    def get_route(
        self,
        route_num: str,
        transport_type: Optional[TransportType] = None,
    ) -> Optional[Route]:
        """Leiab liini numbri ja valikulise transpordiliigi järgi (kollisioonikindlalt)."""
        raw = route_num.strip().upper()
        if not raw:
            return None

        if transport_type is not None:
            key_num = f"T{raw.lstrip('T')}" if transport_type == TransportType.TRAM else raw
            found = self.routes_by_key.get((transport_type, key_num))
            if found:
                return found
            for (t_type, r_num), r_obj in self.routes_by_key.items():
                if t_type == transport_type and r_num.upper() == key_num:
                    return r_obj
            return None

        if raw in self.routes_by_num:
            return self.routes_by_num[raw]
        if not raw.startswith("T") and f"T{raw}" in self.routes_by_num:
            return self.routes_by_num[f"T{raw}"]
        for k, v in self.routes_by_num.items():
            if k.upper() == raw:
                return v
        return None

    def _link_stops_and_routes(
        self, stops_by_id: Dict[str, Stop], stop_to_routes: Dict[str, Set[str]]
    ) -> None:
        """Seob iga peatuse juurde selle läbivad liinid sorteeritult."""
        for stop_id, stop in stops_by_id.items():
            routes = stop_to_routes.get(stop_id, set())
            stop.routes = sorted(list(routes), key=_route_sort_key)

    async def get_active_vehicles(self, force_refresh: bool = False) -> List[VehicleLocation]:
        """Tagastab reaalajas sõidukid, kasutades lühiajalist vahemälu ja võidujooksukaitset."""
        now = time.monotonic()
        if not force_refresh and self._gps_cache_time > 0 and (now - self._gps_cache_time) < self._gps_cache_ttl:
            return self._gps_cache_data

        async with self._gps_lock:
            now = time.monotonic()
            if not force_refresh and self._gps_cache_time > 0 and (now - self._gps_cache_time) < self._gps_cache_ttl:
                return self._gps_cache_data

            try:
                vehicles = await self.api.fetch_vehicles()
                self._gps_cache_data = vehicles
                self._gps_cache_time = time.monotonic()
                return vehicles
            except Exception as err:
                logger.warning("Viga GPS andmevoo laadimisel (%s), kontrollime vahemälu.", err)
                if self._gps_cache_time > 0 and (time.monotonic() - self._gps_cache_time) <= GPS_STALE_MAX_AGE:
                    return self._gps_cache_data
                raise

    def search_stops(self, query: str, limit: int = 10) -> List[Stop]:
        """Otsib peatusi nime, ID, SIRI ID, tänava, linnaosa või linna järgi (täpitähtedest sõltumatult)."""
        limit = max(1, min(limit, 100))
        raw_q = query.strip()
        if not raw_q:
            return self.stops_list[:limit]

        q_raw_lower = raw_q.lower()
        q_norm = normalize_text(raw_q)
        if not q_norm:
            if not self._stop_search_index and self.stops_list:
                self._stop_search_index = self._build_stop_search_index(self.stops_list)
            exact_id = [
                stop
                for stop, _, _, _, _, id_l, siri_s in self._stop_search_index
                if q_raw_lower == id_l or q_raw_lower == siri_s
            ]
            return exact_id[:limit]
        q_tokens = q_norm.split()

        if not self._stop_search_index and self.stops_list:
            self._stop_search_index = self._build_stop_search_index(self.stops_list)

        exact_matches: List[Stop] = []
        prefix_matches: List[Stop] = []
        contains_name_matches: List[Stop] = []
        token_or_context_matches: List[Stop] = []

        for stop, name_n, street_n, area_n, city_n, id_l, siri_s in self._stop_search_index:
            if q_norm == name_n or q_raw_lower == id_l or q_raw_lower == siri_s:
                exact_matches.append(stop)
            elif name_n.startswith(q_norm) or id_l.startswith(q_raw_lower):
                prefix_matches.append(stop)
            elif q_norm in name_n:
                contains_name_matches.append(stop)
            elif q_norm in street_n or q_norm in area_n or q_norm in city_n:
                token_or_context_matches.append(stop)
            elif len(q_tokens) > 1:
                combined = f"{name_n} {street_n} {area_n} {city_n}"
                if all(tok in combined for tok in q_tokens):
                    token_or_context_matches.append(stop)

        def _active_priority(s: Stop) -> Tuple[int, int]:
            return (0 if s.routes else 1, 0 if s.siri_id is not None else 1)

        exact_matches.sort(key=_active_priority)
        prefix_matches.sort(key=_active_priority)
        contains_name_matches.sort(key=_active_priority)
        token_or_context_matches.sort(key=_active_priority)

        results = exact_matches + prefix_matches + contains_name_matches + token_or_context_matches
        return results[:limit]

    def get_nearby_stops(
        self, lat: float, lng: float, radius_meters: int = 500, limit: int = 10
    ) -> List[Stop]:
        """Leiab asukoha ümber olevad peatused kauguse järjekorras."""
        limit = max(1, min(limit, 100))
        radius_meters = max(10, min(radius_meters, 20000))
        lat_margin = radius_meters / 111_000.0
        lng_margin = radius_meters / 56_000.0

        nearby: List[Tuple[float, Stop]] = []
        for stop in self.stops_list:
            if abs(stop.lat - lat) > lat_margin or abs(stop.lng - lng) > lng_margin:
                continue
            dist = haversine_distance(lat, lng, stop.lat, stop.lng)
            if dist <= radius_meters:
                nearby.append((dist, stop))

        nearby.sort(key=lambda x: x[0])
        results: List[Stop] = []
        for dist, stop in nearby[:limit]:
            stop_with_dist = stop.model_copy()
            stop_with_dist.distance_m = int(round(dist))
            results.append(stop_with_dist)
        return results

    def _compute_route_chain_distance(
        self,
        direction: RouteDirection,
        v_lat: float,
        v_lng: float,
        v_stop_idx: int,
        target_stop_idx: int,
    ) -> Optional[float]:
        """Arvutab ligikaudse kauguse sõiduki asukohast sihtpeatuseni mööda marsruudi peatuste ahelat."""
        if v_stop_idx < 0 or target_stop_idx < 0 or v_stop_idx > target_stop_idx:
            return None
        if v_stop_idx == target_stop_idx:
            target = self.stops_by_id.get(direction.stops[target_stop_idx])
            if not target:
                return None
            return haversine_distance(v_lat, v_lng, target.lat, target.lng)

        next_stop_obj = self.stops_by_id.get(direction.stops[v_stop_idx + 1])
        curr_stop_obj = self.stops_by_id.get(direction.stops[v_stop_idx])
        if not next_stop_obj or not curr_stop_obj:
            return None

        d_to_curr = haversine_distance(v_lat, v_lng, curr_stop_obj.lat, curr_stop_obj.lng)
        d_to_next = haversine_distance(v_lat, v_lng, next_stop_obj.lat, next_stop_obj.lng)
        d_seg = haversine_distance(
            curr_stop_obj.lat, curr_stop_obj.lng, next_stop_obj.lat, next_stop_obj.lng
        )

        if d_to_next < d_seg and d_to_curr < d_seg:
            total = d_to_next
            start_i = v_stop_idx + 1
        else:
            total = d_to_curr
            start_i = v_stop_idx

        prev_obj = self.stops_by_id.get(direction.stops[start_i])
        for idx in range(start_i + 1, target_stop_idx + 1):
            curr_obj = self.stops_by_id.get(direction.stops[idx])
            if curr_obj is None:
                continue
            if prev_obj is not None:
                total += haversine_distance(prev_obj.lat, prev_obj.lng, curr_obj.lat, curr_obj.lng)
            prev_obj = curr_obj

        return total

    def _find_vehicle_direction(
        self, v: VehicleLocation
    ) -> Tuple[Optional[int], Optional[RouteDirection], int, float]:
        """Tuvastab sõiduki kõige tõenäolisema liinisuuna indeksi, suuna ja lähima peatuse indeksi marsruudil."""
        route = self.get_route(v.route_num, v.transport_type)
        if not route:
            route = self.get_route(v.route_num)
        if not route or not route.directions:
            return None, None, -1, float("inf")

        v_dest = normalize_text(v.destination or "")

        best_dir_idx: Optional[int] = None
        best_dir: Optional[RouteDirection] = None
        best_idx = -1
        best_score = float("inf")
        best_dist = float("inf")

        for dir_i, direction in enumerate(route.directions):
            if not direction.stops:
                continue
            term_name = extract_direction_terminus(direction.name)
            last_stop = self.stops_by_id.get(direction.stops[-1])
            last_name = normalize_text(last_stop.name) if last_stop else ""

            dest_matches = bool(
                v_dest
                and (
                    (last_name and (v_dest in last_name or last_name in v_dest))
                    or (term_name and (v_dest in term_name or term_name in v_dest))
                )
            )

            min_d = float("inf")
            min_i = -1
            for i, sid in enumerate(direction.stops):
                s_obj = self.stops_by_id.get(sid)
                if not s_obj:
                    continue
                d = haversine_distance(v.lat, v.lng, s_obj.lat, s_obj.lng)
                if d < min_d:
                    min_d = d
                    min_i = i

            if min_i < 0:
                continue

            bearing_penalty = 0.0
            if v.bearing_deg is not None and min_i + 1 < len(direction.stops):
                nxt = self.stops_by_id.get(direction.stops[min_i + 1])
                if nxt:
                    b_next = calculate_bearing(v.lat, v.lng, nxt.lat, nxt.lng)
                    ang = abs((v.bearing_deg - b_next + 180.0) % 360.0 - 180.0)
                    if ang > 110.0:
                        bearing_penalty = 400.0
                    elif ang < 65.0:
                        bearing_penalty = -150.0

            score = min_d + bearing_penalty + (-500.0 if dest_matches else 300.0)
            if score < best_score:
                best_score = score
                best_dir_idx = dir_i
                best_dir = direction
                best_idx = min_i
                best_dist = min_d

        if best_dist > 1500.0:
            return None, None, -1, best_dist

        return best_dir_idx, best_dir, best_idx, best_dist

    def locate_vehicle_on_route(
        self, v: VehicleLocation
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[int]]:
        """
        Tagastab sõiduki inimloetava asukoha marsruudil:
        (direction_id, current_stop_name, next_stop_name, stop_idx)
        """
        _, direction, v_idx, _ = self._find_vehicle_direction(v)
        if not direction or v_idx < 0:
            return None, None, None, None

        curr_stop = self.stops_by_id.get(direction.stops[v_idx])
        next_stop = (
            self.stops_by_id.get(direction.stops[v_idx + 1])
            if v_idx + 1 < len(direction.stops)
            else None
        )
        return (
            direction.direction_id,
            curr_stop.name if curr_stop else None,
            next_stop.name if next_stop else None,
            v_idx,
        )

    def locate_vehicle_on_route_indexed(
        self, v: VehicleLocation
    ) -> Tuple[Optional[int], Optional[str], Optional[str], Optional[str], Optional[int]]:
        """Tagastab (direction_idx, direction_id, current_stop_name, next_stop_name, stop_idx)."""
        dir_i, direction, v_idx, _ = self._find_vehicle_direction(v)
        if dir_i is None or not direction or v_idx < 0:
            return None, None, None, None, None
        curr_stop = self.stops_by_id.get(direction.stops[v_idx])
        next_stop = (
            self.stops_by_id.get(direction.stops[v_idx + 1])
            if v_idx + 1 < len(direction.stops)
            else None
        )
        return (
            dir_i,
            direction.direction_id,
            curr_stop.name if curr_stop else None,
            next_stop.name if next_stop else None,
            v_idx,
        )

    def find_direct_routes(
        self,
        from_stop_query: str,
        to_stop_query: str,
        search_limit: int = 25,
        limit: int = 15,
    ) -> List[Dict[str, Any]]:
        """Leiab otseliinid kahe peatuse vahel."""
        limit = max(1, min(limit, 100))
        if not from_stop_query.strip() or not to_stop_query.strip():
            return []

        from_stops = self.search_stops(from_stop_query, limit=search_limit)
        to_stops = self.search_stops(to_stop_query, limit=search_limit)

        from_ids = {s.id: s for s in from_stops}
        to_ids = {s.id: s for s in to_stops}

        matches = []

        for route in self.routes_list:
            for direction in route.directions:
                stops_seq = direction.stops
                first_indices = [(i, sid) for i, sid in enumerate(stops_seq) if sid in from_ids]
                last_indices = [(i, sid) for i, sid in enumerate(stops_seq) if sid in to_ids]

                for f_idx, f_id in first_indices:
                    for t_idx, t_id in last_indices:
                        if f_idx < t_idx:
                            f_stop = from_ids[f_id]
                            t_stop = to_ids[t_id]
                            stops_count = t_idx - f_idx
                            matches.append(
                                {
                                    "route_num": route.route_num,
                                    "transport_type": route.transport_type.value,
                                    "direction_name": direction.name,
                                    "from_stop": f"{f_stop.name} (ID: {f_stop.id})",
                                    "from_stop_id": f_stop.id,
                                    "from_siri_id": f_stop.siri_id,
                                    "to_stop": f"{t_stop.name} (ID: {t_stop.id})",
                                    "to_stop_id": t_stop.id,
                                    "stops_between": stops_count,
                                }
                            )

        unique_matches = []
        seen = set()
        for m in matches:
            key = (m["route_num"], m["transport_type"], m["direction_name"], m["from_stop_id"], m["to_stop_id"])
            if key not in seen:
                seen.add(key)
                unique_matches.append(m)

        unique_matches.sort(key=lambda x: (x["stops_between"], _route_sort_key(x["route_num"])))
        return unique_matches[:limit]

    def plan_trip_candidates(
        self,
        from_stops: List[Stop],
        to_stops: List[Stop],
        max_transfers: int = 1,
        max_walk_transfer_m: int = 280,
        limit: int = 8,
    ) -> List[Dict[str, Any]]:
        """
        Leiab parimad 0 ja 1 ümberistumisega ühistranspordi marsruudid lähte- ja sihtpeatuste vahel.
        Optimeerib ka peale- ja mahaminekupeatuste valikut jalutuskauguse järgi.
        """
        limit = max(1, min(limit, 50))
        max_walk_transfer_m = max(0, min(max_walk_transfer_m, 1000))
        if not from_stops or not to_stops:
            return []

        from_ids = {s.id: s for s in from_stops}
        to_ids = {s.id: s for s in to_stops}

        direct_options: List[Dict[str, Any]] = []
        leg1_by_stop: Dict[str, List[Tuple[Route, RouteDirection, Stop, Stop, int, int, int]]] = {}
        leg2_by_stop: Dict[str, List[Tuple[Route, RouteDirection, Stop, Stop, int, int, int]]] = {}

        for route in self.routes_list:
            for direction in route.directions:
                stops_seq = direction.stops
                if len(stops_seq) < 2:
                    continue

                f_positions = [(i, from_ids[sid]) for i, sid in enumerate(stops_seq) if sid in from_ids]
                t_positions = [(i, to_ids[sid]) for i, sid in enumerate(stops_seq) if sid in to_ids]

                # 0 ümberistumist (optimeeri peatuste arvu + jalutuskäigu koguskoor)
                if f_positions and t_positions:
                    best_direct: Optional[Tuple[float, int, int, int, Stop, Stop]] = None
                    for fi, f_stop in f_positions:
                        for ti, t_stop in t_positions:
                            if fi < ti:
                                sc = ti - fi
                                w = (f_stop.distance_m or 0) + (t_stop.distance_m or 0)
                                d_score = sc * 2.0 + w / 70.0
                                if best_direct is None or d_score < best_direct[0]:
                                    best_direct = (d_score, sc, fi, ti, f_stop, t_stop)
                    if best_direct is not None:
                        d_score, sc, best_fi, best_ti, f_stop, t_stop = best_direct
                        walk_start = f_stop.distance_m or 0
                        walk_end = t_stop.distance_m or 0
                        direct_options.append(
                            {
                                "transfers": 0,
                                "total_stops": sc,
                                "walk_meters": walk_start + walk_end,
                                "score": d_score,
                                "legs": [
                                    {
                                        "route_num": route.route_num,
                                        "transport_type": route.transport_type.value,
                                        "direction_name": direction.name,
                                        "from_stop_id": f_stop.id,
                                        "from_stop_name": f_stop.name,
                                        "from_siri_id": f_stop.siri_id,
                                        "from_walk_m": walk_start,
                                        "to_stop_id": t_stop.id,
                                        "to_stop_name": t_stop.name,
                                        "to_walk_m": walk_end,
                                        "stops_between": sc,
                                        "_stop_ids": stops_seq[best_fi : best_ti + 1],
                                    }
                                ],
                            }
                        )

                if max_transfers >= 1:
                    # 1. etapp: vali igale mahaminekupeatusele parim pealeminekupeatus (arvestades jalutuskaugust!)
                    if f_positions:
                        min_fi = f_positions[0][0]
                        for mid_i in range(min_fi + 1, len(stops_seq)):
                            mid_id = stops_seq[mid_i]
                            if mid_id in from_ids:
                                continue
                            mid_stop = self.stops_by_id.get(mid_id)
                            if not mid_stop:
                                continue
                            best_f: Optional[Tuple[float, int, Stop, int]] = None
                            for fi, f_stop in f_positions:
                                if fi < mid_i:
                                    sc1 = mid_i - fi
                                    cost1 = sc1 * 2.0 + (f_stop.distance_m or 0) / 70.0
                                    if best_f is None or cost1 < best_f[0]:
                                        best_f = (cost1, fi, f_stop, sc1)
                            if best_f is not None:
                                leg1_by_stop.setdefault(mid_id, []).append(
                                    (route, direction, best_f[2], mid_stop, best_f[3], best_f[1], mid_i)
                                )

                    # 2. etapp: vali igale pealeminekupeatusele parim mahaminekupeatus (arvestades jalutuskaugust!)
                    if t_positions:
                        max_ti = t_positions[-1][0]
                        for b_i in range(0, max_ti):
                            b_id = stops_seq[b_i]
                            if b_id in to_ids:
                                continue
                            b_stop = self.stops_by_id.get(b_id)
                            if not b_stop:
                                continue
                            best_t: Optional[Tuple[float, int, Stop, int]] = None
                            for ti, t_stop in t_positions:
                                if b_i < ti:
                                    sc2 = ti - b_i
                                    cost2 = sc2 * 2.0 + (t_stop.distance_m or 0) / 70.0
                                    if best_t is None or cost2 < best_t[0]:
                                        best_t = (cost2, ti, t_stop, sc2)
                            if best_t is not None:
                                leg2_by_stop.setdefault(b_id, []).append(
                                    (route, direction, b_stop, best_t[2], best_t[3], b_i, best_t[1])
                                )

        transfer_options: List[Dict[str, Any]] = []
        if max_transfers >= 1 and leg1_by_stop and leg2_by_stop:
            leg2_stops_by_name: Dict[str, List[Stop]] = {}
            leg2_grid: Dict[Tuple[int, int], List[Stop]] = {}
            cell_lat = max(max_walk_transfer_m, 100) / 111_000.0
            cell_lng = max(max_walk_transfer_m, 100) / 56_000.0
            for b_id in leg2_by_stop:
                bs = self.stops_by_id.get(b_id)
                if bs:
                    leg2_stops_by_name.setdefault(normalize_text(bs.name), []).append(bs)
                    gx, gy = int(bs.lat / cell_lat), int(bs.lng / cell_lng)
                    leg2_grid.setdefault((gx, gy), []).append(bs)

            best_by_route_pair: Dict[Tuple[str, str], Dict[str, Any]] = {}

            for mid_id, leg1_list in leg1_by_stop.items():
                mid_stop = self.stops_by_id.get(mid_id)
                if not mid_stop:
                    continue

                candidate_board_ids: Dict[str, int] = {}
                if mid_id in leg2_by_stop:
                    candidate_board_ids[mid_id] = 0
                for n_id in mid_stop.neighbour_stops:
                    if n_id in leg2_by_stop and n_id not in candidate_board_ids:
                        ns = self.stops_by_id.get(n_id)
                        if ns:
                            d = int(round(haversine_distance(mid_stop.lat, mid_stop.lng, ns.lat, ns.lng)))
                            if d <= max_walk_transfer_m:
                                candidate_board_ids[n_id] = d
                for same_name_stop in leg2_stops_by_name.get(normalize_text(mid_stop.name), []):
                    if same_name_stop.id not in candidate_board_ids:
                        d = int(
                            round(
                                haversine_distance(
                                    mid_stop.lat, mid_stop.lng, same_name_stop.lat, same_name_stop.lng
                                )
                            )
                        )
                        if d <= max_walk_transfer_m:
                            candidate_board_ids[same_name_stop.id] = d

                if max_walk_transfer_m > 0:
                    gx, gy = int(mid_stop.lat / cell_lat), int(mid_stop.lng / cell_lng)
                    for dx in (-1, 0, 1):
                        for dy in (-1, 0, 1):
                            for near_s in leg2_grid.get((gx + dx, gy + dy), ()):
                                if near_s.id not in candidate_board_ids:
                                    d = int(
                                        round(
                                            haversine_distance(mid_stop.lat, mid_stop.lng, near_s.lat, near_s.lng)
                                        )
                                    )
                                    if d <= max_walk_transfer_m:
                                        candidate_board_ids[near_s.id] = d

                if not candidate_board_ids:
                    continue

                for r1, d1, f_stop, m_stop, sc1, fi1, mid_i1 in leg1_list:
                    for b_id, transfer_walk_m in candidate_board_ids.items():
                        for r2, d2, b_stop, t_stop, sc2, bi2, ti2 in leg2_by_stop[b_id]:
                            if r1.route_num == r2.route_num and r1.transport_type == r2.transport_type:
                                continue

                            walk_start = f_stop.distance_m or 0
                            walk_end = t_stop.distance_m or 0
                            total_walk = walk_start + transfer_walk_m + walk_end
                            total_stops = sc1 + sc2
                            score = total_stops * 2.0 + 12.0 + total_walk / 70.0

                            pair_key = (
                                f"{r1.transport_type.value}:{r1.route_num}",
                                f"{r2.transport_type.value}:{r2.route_num}",
                            )
                            existing = best_by_route_pair.get(pair_key)
                            if existing is not None and existing["score"] <= score:
                                continue

                            transfer_label = (
                                m_stop.name
                                if m_stop.name == b_stop.name
                                else f"{m_stop.name} -> {b_stop.name}"
                            )
                            best_by_route_pair[pair_key] = {
                                "transfers": 1,
                                "total_stops": total_stops,
                                "walk_meters": total_walk,
                                "transfer_walk_meters": transfer_walk_m,
                                "transfer_stop_name": transfer_label,
                                "score": score,
                                "legs": [
                                    {
                                        "route_num": r1.route_num,
                                        "transport_type": r1.transport_type.value,
                                        "direction_name": d1.name,
                                        "from_stop_id": f_stop.id,
                                        "from_stop_name": f_stop.name,
                                        "from_siri_id": f_stop.siri_id,
                                        "from_walk_m": walk_start,
                                        "to_stop_id": m_stop.id,
                                        "to_stop_name": m_stop.name,
                                        "stops_between": sc1,
                                        "_stop_ids": d1.stops[fi1 : mid_i1 + 1],
                                    },
                                    {
                                        "route_num": r2.route_num,
                                        "transport_type": r2.transport_type.value,
                                        "direction_name": d2.name,
                                        "from_stop_id": b_stop.id,
                                        "from_stop_name": b_stop.name,
                                        "from_siri_id": b_stop.siri_id,
                                        "transfer_walk_m": transfer_walk_m,
                                        "to_stop_id": t_stop.id,
                                        "to_stop_name": t_stop.name,
                                        "to_walk_m": walk_end,
                                        "stops_between": sc2,
                                        "_stop_ids": d2.stops[bi2 : ti2 + 1],
                                    },
                                ],
                            }

            transfer_options = list(best_by_route_pair.values())

        best_direct_by_route: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for opt in direct_options:
            leg = opt["legs"][0]
            rk = (leg["transport_type"], leg["route_num"])
            if rk not in best_direct_by_route or opt["score"] < best_direct_by_route[rk]["score"]:
                best_direct_by_route[rk] = opt

        combined = list(best_direct_by_route.values()) + transfer_options
        combined.sort(key=lambda x: (x["score"], x["transfers"], x["total_stops"]))
        selected = combined[:limit]

        # Teisenda valitud etappide peatused kompaktseks koordinaatide teekonnaks (MCP App kaardi jaoks)
        for opt in selected:
            for leg in opt["legs"]:
                stop_ids = leg.pop("_stop_ids", [])
                path: List[List[float]] = []
                for sid in stop_ids:
                    s_obj = self.stops_by_id.get(sid)
                    if s_obj:
                        path.append([round(s_obj.lat, 5), round(s_obj.lng, 5)])
                leg["path"] = path

        return selected

    def find_matching_vehicle(
        self,
        dep: Dict[str, Any],
        active_vehicles: List[VehicleLocation],
        used_vehicles: Set[str],
    ) -> Tuple[Optional[VehicleLocation], Optional[str], Optional[str], Optional[int], Dict[str, Any]]:
        """
        Seob väljumisega reaalselt läheneva sõiduki (Matching V2.1).
        Välistab möödasõitnud ja ebasobivad sõidukid marsruudi peatuste järjestuse,
        liikumissuuna (bearing), peatuste ahela teekonnapikkuse ja aja/vahemaa kooskõla alusel.
        """
        empty_extra: Dict[str, Any] = {
            "stops_away": None,
            "current_stop": None,
            "next_stop": None,
            "route_distance_m": None,
        }

        dep_s_lat = dep.get("lat")
        dep_s_lng = dep.get("lng")
        dep_r_num = dep.get("route_num", "")
        dep_t_type_raw = dep.get("transport_type")
        dep_t_type = (
            TransportType.from_code(dep_t_type_raw)
            if dep_t_type_raw is not None
            else TransportType.UNKNOWN
        )
        dep_dest = normalize_text(dep.get("destination") or "")
        dep_s_id = dep.get("stop_id")
        rem_sec = max(0, dep.get("remaining_seconds") or 0)

        if dep_s_lat is None or dep_s_lng is None or not active_vehicles:
            return None, "tuvastamata", "none", None, empty_extra

        norm_r_num = dep_r_num.upper()
        is_dep_tram = dep_t_type == TransportType.TRAM or (
            norm_r_num.startswith("T") and norm_r_num[1:].isdigit()
        )

        if is_dep_tram:
            route = self.get_route(norm_r_num, TransportType.TRAM) or self.get_route(norm_r_num)
        elif dep_t_type != TransportType.UNKNOWN:
            route = self.get_route(norm_r_num, dep_t_type) or self.get_route(norm_r_num)
        else:
            route = self.get_route(norm_r_num)

        matched_direction: Optional[RouteDirection] = None
        stop_indices: List[int] = []

        if route and dep_s_id:
            for direction in route.directions:
                if dep_s_id in direction.stops:
                    term_name = extract_direction_terminus(direction.name)
                    last_stop = self.stops_by_id.get(direction.stops[-1])
                    last_name = normalize_text(last_stop.name) if last_stop else ""

                    is_dest_match = bool(
                        dep_dest
                        and (
                            (last_name and (dep_dest in last_name or last_name in dep_dest))
                            or (term_name and (dep_dest in term_name or term_name in dep_dest))
                        )
                    )

                    if is_dest_match:
                        matched_direction = direction
                        stop_indices = [i for i, sid in enumerate(direction.stops) if sid == dep_s_id]
                        break

            if not matched_direction:
                for direction in route.directions:
                    if dep_s_id in direction.stops:
                        matched_direction = direction
                        stop_indices = [i for i, sid in enumerate(direction.stops) if sid == dep_s_id]
                        break

        bus_types = (TransportType.BUS, TransportType.NIGHT_BUS, TransportType.REGIONAL_BUS)

        candidates = []
        for v in active_vehicles:
            if v.vehicle_number and v.vehicle_number in used_vehicles:
                continue

            v_num = v.route_num.upper()
            # Range trammide, trollide ja busside kollisioonikaitse
            if is_dep_tram:
                r_match = (
                    v.transport_type == TransportType.TRAM
                    and v_num.lstrip("T") == norm_r_num.lstrip("T")
                )
            elif dep_t_type == TransportType.TROLLEY:
                r_match = v.transport_type == TransportType.TROLLEY and v_num == norm_r_num
            elif dep_t_type in bus_types:
                r_match = v.transport_type in bus_types and v_num == norm_r_num
            else:
                r_match = v.transport_type != TransportType.TRAM and v_num == norm_r_num

            if not r_match:
                continue

            direct_dist = haversine_distance(v.lat, v.lng, dep_s_lat, dep_s_lng)
            v_dest = normalize_text(v.destination or "")
            dest_contradicts = bool(v_dest and dep_dest and v_dest not in dep_dest and dep_dest not in v_dest)
            dest_match = not dest_contradicts

            if v.bearing_deg is not None:
                b_to_stop = calculate_bearing(v.lat, v.lng, dep_s_lat, dep_s_lng)
                angle_diff = abs((v.bearing_deg - b_to_stop + 180.0) % 360.0 - 180.0)
                is_moving_away = angle_diff > 105.0
                is_moving_towards = angle_diff < 75.0
            else:
                is_moving_away = False
                is_moving_towards = False

            v_stop_idx = -1
            min_s_dist = float("inf")
            if matched_direction:
                for s_i, s_id in enumerate(matched_direction.stops):
                    s_obj = self.stops_by_id.get(s_id)
                    if s_obj:
                        s_d = haversine_distance(v.lat, v.lng, s_obj.lat, s_obj.lng)
                        if s_d < min_s_dist:
                            min_s_dist = s_d
                            v_stop_idx = s_i

            # Ringliinidel võib peatus esineda mitmes positsioonis (nt alguses ja lõpus);
            # vali lähim lähenev indeks (v_stop_idx <= idx), muidu esimene esinemine.
            if stop_indices:
                if v_stop_idx >= 0:
                    ahead_indices = [idx for idx in stop_indices if idx >= v_stop_idx]
                    cand_stop_idx = ahead_indices[0] if ahead_indices else stop_indices[0]
                else:
                    cand_stop_idx = stop_indices[0]
            else:
                cand_stop_idx = -1

            # Möödasõidu filter
            is_passed = False
            if matched_direction and cand_stop_idx >= 0 and v_stop_idx >= 0:
                if v_stop_idx > cand_stop_idx and direct_dist > 150:
                    is_passed = True
                elif v_stop_idx == cand_stop_idx and direct_dist > 120 and is_moving_away:
                    is_passed = True
            elif direct_dist < 400 and is_moving_away and rem_sec > 180:
                is_passed = True

            # Algpeatuses pööramine (Turnaround): lubatud ainult tegelikus algpeatuses, mitte möödasõitnud bussile peatuses 1-2
            is_turnaround = (
                cand_stop_idx == 0
                and direct_dist < 650
                and rem_sec <= 360
                and (v_stop_idx < 0 or v_stop_idx <= 1)
            )
            if is_passed and not is_turnaround:
                continue

            route_dist: Optional[float] = None
            if matched_direction and cand_stop_idx >= 0 and v_stop_idx >= 0 and v_stop_idx <= cand_stop_idx and min_s_dist < 1000:
                route_dist = self._compute_route_chain_distance(
                    matched_direction, v.lat, v.lng, v_stop_idx, cand_stop_idx
                )

            effective_dist = route_dist if route_dist is not None else direct_dist

            req_speed = effective_dist / max(rem_sec, 30)
            if req_speed > 27.0 and direct_dist > 400:
                continue

            base_speed = 5.2 if is_dep_tram else 6.5
            expected_dist = base_speed * rem_sec
            score = abs(effective_dist - expected_dist)
            if dest_match:
                score -= 350.0
            else:
                score += 650.0
            if is_moving_towards:
                score -= 250.0
            elif is_moving_away and not is_turnaround:
                score += 400.0
            if is_turnaround:
                score -= 600.0

            candidates.append(
                (
                    score,
                    effective_dist,
                    direct_dist,
                    route_dist,
                    v,
                    v_stop_idx,
                    cand_stop_idx,
                    is_moving_towards,
                    is_turnaround,
                    dest_contradicts,
                )
            )

        if not candidates:
            return None, "tuvastamata", "none", None, empty_extra

        candidates.sort(key=lambda x: (x[0], x[1]))
        (
            best_score,
            best_eff_dist,
            best_direct_dist,
            best_route_dist,
            best_v,
            best_v_stop_idx,
            best_stop_idx,
            towards,
            turnaround,
            dest_contradicts,
        ) = candidates[0]

        if best_direct_dist > 12000 or (best_direct_dist > 4000 and rem_sec < 120):
            return None, "tuvastamata", "none", None, empty_extra

        int_dist = int(round(best_eff_dist))
        if best_direct_dist < 120 and rem_sec <= 45:
            status = "peatuses"
            confidence = "high"
        elif turnaround:
            status = "lõpp-peatuses ootel"
            confidence = "high" if best_score < 800 else "medium"
        elif towards:
            status = "läheneb"
            confidence = "high" if best_score < 1000 else "medium"
        else:
            status = "teel"
            confidence = "medium" if best_score < 1200 else "low"

        if dest_contradicts and not turnaround:
            confidence = "low"

        stops_away: Optional[int] = None
        curr_stop_name: Optional[str] = None
        next_stop_name: Optional[str] = None
        if matched_direction and best_v_stop_idx >= 0:
            curr_obj = self.stops_by_id.get(matched_direction.stops[best_v_stop_idx])
            curr_stop_name = curr_obj.name if curr_obj else None
            if best_v_stop_idx + 1 < len(matched_direction.stops):
                next_obj = self.stops_by_id.get(matched_direction.stops[best_v_stop_idx + 1])
                next_stop_name = next_obj.name if next_obj else None
            if best_stop_idx >= 0 and best_v_stop_idx <= best_stop_idx:
                stops_away = best_stop_idx - best_v_stop_idx

        extra_info = {
            "stops_away": stops_away,
            "current_stop": curr_stop_name,
            "next_stop": next_stop_name,
            "route_distance_m": int(round(best_route_dist)) if best_route_dist is not None else None,
        }

        return best_v, status, confidence, int_dist, extra_info
