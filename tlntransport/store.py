from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Dict, List, Optional, Set, Tuple

from tlntransport.api import TallinnApiClient
from tlntransport.models import (
    Route,
    RouteDirection,
    Stop,
    TransportType,
    VehicleLocation,
)

logger = logging.getLogger(__name__)

EARTH_RADIUS_METERS = 6371000.0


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
    # Kaitse ujukomavea (a > 1.0) vastu, mis võib tekitada ValueError: math domain error
    a = max(0.0, min(1.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_METERS * c



STATIC_DATA_TTL = 86400.0  # 24 tundi


class TransportStore:
    def __init__(self, api_client: Optional[TallinnApiClient] = None):
        self.api = api_client or TallinnApiClient()
        self.stops_by_id: Dict[str, Stop] = {}
        self.stops_by_siri_id: Dict[int, Stop] = {}
        self.stops_list: List[Stop] = []

        self.routes_by_num: Dict[str, Route] = {}
        self.routes_list: List[Route] = []

        self.stop_to_routes: Dict[str, Set[str]] = {}

        self._gps_cache_time: float = 0.0
        self._gps_cache_data: List[VehicleLocation] = []
        self._gps_cache_ttl: float = 4.0  # 4 sekundit TTL, et mitte koormata serverit
        self._last_init_time: float = 0.0
        self._static_lock = asyncio.Lock()
        self._gps_lock = asyncio.Lock()
        self._init_task: Optional[asyncio.Task] = None
        self._initialized = False

    async def initialize(self, force: bool = False) -> None:
        """Laadib peatused ja marsruudid mällu (aegub 24h järel)."""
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

                new_stops_by_id, new_stops_by_siri_id, new_stops_list = self._parse_stops(stops_raw)
                new_routes_by_num, new_routes_list, new_stop_to_routes = self._parse_routes(routes_raw)
                self._link_stops_and_routes(new_stops_by_id, new_stop_to_routes)

                # Aatomiline asendamine (väldib tühja olekut uuenduse ajal)
                self.stops_by_id = new_stops_by_id
                self.stops_by_siri_id = new_stops_by_siri_id
                self.stops_list = new_stops_list
                self.routes_by_num = new_routes_by_num
                self.routes_list = new_routes_list
                self.stop_to_routes = new_stop_to_routes

                self._initialized = True
                self._last_init_time = now
                logger.info(
                    "Laaditud %d peatust ja %d liini.",
                    len(self.stops_by_id),
                    len(self.routes_by_num),
                )
            except Exception as exc:
                if self._initialized:
                    logger.warning("Staatiliste andmete uuendamine ebaõnnestus (%s); jätkame vahemäluga.", exc)
                    # Lükka järgmine katse 5 minutit edasi, vältides iga päringu blokeerimist
                    self._last_init_time = now - STATIC_DATA_TTL + 300.0
                    return
                raise


    def _parse_stops(self, csv_text: str) -> Tuple[Dict[str, Stop], Dict[int, Stop], List[Stop]]:
        """Parsib stops.txt, arvestades eelmiselt realt päritavaid andmevälju."""
        new_stops_by_id: Dict[str, Stop] = {}
        new_stops_by_siri_id: Dict[int, Stop] = {}
        new_stops_list: List[Stop] = []

        lines = [line.strip() for line in csv_text.splitlines() if line.strip()]
        if not lines:
            return new_stops_by_id, new_stops_by_siri_id, new_stops_list

        # Päis: ID;SiriID;Lat;Lng;Stops;Name;Info;Street;Area;City...
        header = [col.upper() for col in lines[0].split(";")]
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
                # Uue peatuse puhul ei tohi eelmise peatuse tänav/piirkond üle kanduda!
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
                # Sama peatuse teine platvorm/suund: pärandame puuduvad väljad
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

    def _parse_routes(self, csv_text: str) -> Tuple[Dict[str, Route], List[Route], Dict[str, Set[str]]]:
        """Parsib routes.txt, arvestades liinide ja suundade struktuuri."""
        new_routes_by_num: Dict[str, Route] = {}
        new_routes_list: List[Route] = []
        new_stop_to_routes: Dict[str, Set[str]] = {}

        lines = [line.strip() for line in csv_text.splitlines() if line.strip()]
        if not lines:
            return new_routes_by_num, new_routes_list, new_stop_to_routes

        header = [col.upper() for col in lines[0].split(";")]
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

            # Kontrolli kas transpordiliik muutus
            if len(parts) > transport_idx and parts[transport_idx].strip():
                curr_transport = TransportType.from_code(parts[transport_idx].strip())

            if len(parts) > operator_idx and parts[operator_idx].strip():
                curr_operator = parts[operator_idx].strip()

            if len(parts) > auth_idx and parts[auth_idx].strip():
                curr_authority = parts[auth_idx].strip()

            # Kontrolli liini numbrit (ainult kui ei ole eririda)
            if parts[routenum_idx].strip():
                potential_num = parts[routenum_idx].strip()
                if not potential_num.startswith("+") and not potential_num.startswith("-"):
                    # Tagame, et trammiliinid omavad prefiksit T (nt 'T1', 'T3'), vältides kollisiooni samanimeliste bussiliinidega
                    if curr_transport == TransportType.TRAM and not potential_num.startswith("T"):
                        curr_route_num = f"T{potential_num}"
                    else:
                        curr_route_num = potential_num

            if curr_route_num.startswith("T") and curr_route_num[1:].isdigit():
                curr_transport = TransportType.TRAM

            if not curr_route_num:
                continue

            # Suuna info (Tallinna andmevoos on 'a-b' või 'b-a' peamiselt veerus 8 ROUTETYPE või 7 ROUTETAG)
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

            # Lisa liin kogumikku
            if curr_route_num not in new_routes_by_num:
                route = Route(
                    route_num=curr_route_num,
                    transport_type=curr_transport,
                    authority=curr_authority or None,
                    operator=curr_operator or None,
                    directions=[],
                )
                new_routes_by_num[curr_route_num] = route
                new_routes_list.append(route)
            else:
                route = new_routes_by_num[curr_route_num]

            route.directions.append(
                RouteDirection(
                    direction_id=direction_tag,
                    name=direction_name,
                    stops=stop_ids,
                )
            )

            # Kaardista peatus -> liin
            for sid in stop_ids:
                if sid not in new_stop_to_routes:
                    new_stop_to_routes[sid] = set()
                new_stop_to_routes[sid].add(curr_route_num)

        return new_routes_by_num, new_routes_list, new_stop_to_routes

    def _link_stops_and_routes(self, stops_by_id: Dict[str, Stop], stop_to_routes: Dict[str, Set[str]]) -> None:
        """Seob iga peatuse juurde selle läbivad liinid sorteeritult."""
        for stop_id, stop in stops_by_id.items():
            routes = stop_to_routes.get(stop_id, set())
            # Sorteeri liinid loogiliselt: esmalt trammid, siis numbriliselt bussid
            stop.routes = sorted(
                list(routes),
                key=lambda x: (
                    0 if x.startswith("T") else 1,
                    int(x) if x.isdigit() else 999,
                    x,
                ),
            )

    async def get_active_vehicles(self, force_refresh: bool = False) -> List[VehicleLocation]:
        """Tagastab reaalajas sõidukid, kasutades lühiajalist vahemälu ja võidujooksukaitset."""
        now = time.monotonic()
        if not force_refresh and (now - self._gps_cache_time) < self._gps_cache_ttl and self._gps_cache_data:
            return self._gps_cache_data

        async with self._gps_lock:
            # Topeltkontroll luku sees (Double-checked locking)
            now = time.monotonic()
            if not force_refresh and (now - self._gps_cache_time) < self._gps_cache_ttl and self._gps_cache_data:
                return self._gps_cache_data

            try:
                vehicles = await self.api.fetch_vehicles()
                if vehicles:
                    self._gps_cache_data = vehicles
                    self._gps_cache_time = now
                    return vehicles
                elif self._gps_cache_data:
                    return self._gps_cache_data
                return []
            except Exception as err:
                logger.warning("Viga GPS andmevoo laadimisel (%s), kasutame viimast vahemälu.", err)
                if self._gps_cache_data:
                    return self._gps_cache_data
                raise


    def search_stops(self, query: str, limit: int = 10) -> List[Stop]:
        """Otsib peatusi nime, ID või tänava järgi."""
        q = query.strip().lower()
        if not q:
            return self.stops_list[:limit]

        exact_matches: List[Stop] = []
        prefix_matches: List[Stop] = []
        contains_matches: List[Stop] = []

        for stop in self.stops_list:
            name_lower = stop.name.lower()
            street_lower = (stop.street or "").lower()
            id_lower = stop.id.lower()
            siri_str = str(stop.siri_id) if stop.siri_id else ""

            if q == name_lower or q == id_lower or q == siri_str:
                exact_matches.append(stop)
            elif name_lower.startswith(q) or id_lower.startswith(q):
                prefix_matches.append(stop)
            elif q in name_lower or q in street_lower:
                contains_matches.append(stop)

        results = exact_matches + prefix_matches + contains_matches
        return results[:limit]

    def get_nearby_stops(
        self, lat: float, lng: float, radius_meters: int = 500, limit: int = 10
    ) -> List[Stop]:
        """Leiab asukoha ümber olevad peatused kauguse järjekorras."""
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

    def find_direct_routes(
        self,
        from_stop_query: str,
        to_stop_query: str,
        search_limit: int = 25,
        limit: int = 15,
    ) -> List[Dict]:
        """Leiab otseliinid kahe peatuse vahel."""
        from_stops = self.search_stops(from_stop_query, limit=search_limit)
        to_stops = self.search_stops(to_stop_query, limit=search_limit)

        from_ids = {s.id: s for s in from_stops}
        to_ids = {s.id: s for s in to_stops}

        matches = []

        for route in self.routes_list:
            for direction in route.directions:
                stops_seq = direction.stops
                # Kontrolli kas alg- ja lõpp-peatus esinevad samal suunal õiges järjekorras
                first_indices = [
                    (i, sid) for i, sid in enumerate(stops_seq) if sid in from_ids
                ]
                last_indices = [
                    (i, sid) for i, sid in enumerate(stops_seq) if sid in to_ids
                ]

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
                                    "to_stop": f"{t_stop.name} (ID: {t_stop.id})",
                                    "stops_between": stops_count,
                                }
                            )

        # Eemalda duplikaadid ja järjesta lühima peatuste vahe järgi
        unique_matches = []
        seen = set()
        for m in matches:
            key = (m["route_num"], m["direction_name"], m["from_stop"], m["to_stop"])
            if key not in seen:
                seen.add(key)
                unique_matches.append(m)

        unique_matches.sort(key=lambda x: (x["stops_between"], x["route_num"]))
        return unique_matches[:limit]
