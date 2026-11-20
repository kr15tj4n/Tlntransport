from __future__ import annotations

import asyncio
import logging
from typing import List, Optional
import httpx

from tlntransport.models import Departure, TransportType, VehicleLocation

logger = logging.getLogger(__name__)

BASE_URL = "https://transport.tallinn.ee"
STOPS_URL = f"{BASE_URL}/data/stops.txt"
ROUTES_URL = f"{BASE_URL}/data/routes.txt"
SIRI_URL = f"{BASE_URL}/siri-stop-departures.php"
GPS_PRIMARY_URL = f"{BASE_URL}/readfile.php?name=gps.txt"
GPS_FALLBACK_URL = f"{BASE_URL}/gps.txt"

DEFAULT_TIMEOUT = 10.0


def format_seconds_to_time(total_seconds: int) -> str:
    """Teisendab sekundid südaööst formaati HH:MM."""
    normalized = total_seconds % 86400
    hours = normalized // 3600
    minutes = (normalized % 3600) // 60
    return f"{hours:02d}:{minutes:02d}"


def calculate_delay_text(delay_seconds: int) -> str:
    """Arvutab inimloetava graafikuhälbe teksti."""
    # Sümmeetriline südaöö normaliseerimine
    if delay_seconds < -43200:
        delay_seconds += 86400
    elif delay_seconds > 43200:
        delay_seconds -= 86400

    if abs(delay_seconds) <= 45:
        return "Graafikus"
    
    mins = round(abs(delay_seconds) / 60)
    if mins == 0:
        return "Graafikus"
    
    if delay_seconds > 0:
        return f"+{mins} min"
    else:
        return f"-{mins} min"


class TallinnApiClient:
    def __init__(self, timeout: float = DEFAULT_TIMEOUT):
        self.timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        self._lock = asyncio.Lock()

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is not None and not self._client.is_closed:
            return self._client
        async with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.AsyncClient(
                    timeout=httpx.Timeout(self.timeout),
                    headers={
                        "User-Agent": "tlntransport-mcp/1.0 (+https://github.com/tallinn-transport-mcp)",
                        "Accept": "*/*",
                    },
                    follow_redirects=True,
                )
            return self._client

    async def close(self) -> None:
        async with self._lock:
            if self._client and not self._client.is_closed:
                await self._client.aclose()
                self._client = None

    async def fetch_stops_csv(self) -> str:
        """Pärib stops.txt toorandmed."""
        client = await self.get_client()
        resp = await client.get(STOPS_URL)
        resp.raise_for_status()
        return resp.text

    async def fetch_routes_csv(self) -> str:
        """Pärib routes.txt toorandmed."""
        client = await self.get_client()
        resp = await client.get(ROUTES_URL)
        resp.raise_for_status()
        return resp.text

    async def fetch_gps_raw(self) -> str:
        """Pärib gps.txt toorandmed koos varuserveri toega."""
        client = await self.get_client()
        try:
            resp = await client.get(GPS_PRIMARY_URL)
            if resp.status_code == 200 and len(resp.text.strip()) > 0:
                return resp.text
        except Exception as e:
            logger.warning("Viga GPS põhiaadressi päringul: %s, proovime tagavara.", e)

        resp = await client.get(GPS_FALLBACK_URL)
        resp.raise_for_status()
        return resp.text

    async def fetch_departures(self, siri_id: int) -> List[Departure]:
        """Pärib ja parsib SIRI API reaalajas väljumised antud peatusele."""
        client = await self.get_client()
        resp = await client.get(f"{SIRI_URL}?stopid={siri_id}")
        resp.raise_for_status()
        lines = [line.strip() for line in resp.text.splitlines() if line.strip()]

        departures: List[Departure] = []
        if len(lines) <= 2:
            return departures

        # Päise rida: Transport,RouteNum,ExpectedTimeInSeconds,ScheduleTimeInSeconds,serverTime,version...
        # Andmeread: bus,8,34272,34200,Väike-Õismäe,62,Z
        for line in lines[2:]:
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 6:
                continue

            try:
                transport_type = TransportType.from_code(parts[0])
                route_num = parts[1]
                if transport_type == TransportType.TRAM and not route_num.startswith("T"):
                    route_num = f"T{route_num}"
                expected_sec = int(parts[2])
                schedule_sec = int(parts[3])
                destination = parts[4]
                remaining_sec = max(0, int(parts[5]))
                low_floor = len(parts) > 6 and parts[6].upper() == "Z"

                delay_sec = expected_sec - schedule_sec
                # Normaliseeri südaöö
                if delay_sec < -43200:
                    delay_sec += 86400
                elif delay_sec > 43200:
                    delay_sec -= 86400

                remaining_min = round(remaining_sec / 60)

                departures.append(
                    Departure(
                        transport_type=transport_type,
                        route_num=route_num,
                        destination=destination,
                        expected_time=format_seconds_to_time(expected_sec),
                        schedule_time=format_seconds_to_time(schedule_sec),
                        remaining_minutes=remaining_min,
                        remaining_seconds=remaining_sec,
                        delay_seconds=delay_sec,
                        delay_text=calculate_delay_text(delay_sec),
                        low_floor=low_floor,
                    )
                )
            except (ValueError, IndexError) as err:
                logger.debug("Rea parsimise tõrge SIRI väljundis (%s): %s", line, err)
                continue

        return departures

    async def fetch_vehicles(self) -> List[VehicleLocation]:
        """Pärib ja parsib Tallinna transpordiameti reaalajas GPS sõidukid."""
        raw = await self.fetch_gps_raw()
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        vehicles: List[VehicleLocation] = []

        # CSV väljad: 0:type, 1:route, 2:lng*10^6, 3:lat*10^6, 4:speed, 5:bearing, 6:garage, 7:lowfloor, 8:trip, 9:dest
        for line in lines:
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 8:
                continue

            try:
                transport_type = TransportType.from_code(parts[0])
                route_num = parts[1]
                if transport_type == TransportType.TRAM and not route_num.startswith("T"):
                    route_num = f"T{route_num}"
                lng = float(parts[2]) / 1_000_000.0
                lat = float(parts[3]) / 1_000_000.0

                # Sanitaarkontroll vigaste transponderite koordinaatide (0.0 jms) vastu
                if lat == 0.0 or lng == 0.0 or not (57.0 <= lat <= 61.0 and 21.0 <= lng <= 29.0):
                    continue

                speed = int(float(parts[4])) if parts[4] else None
                bearing = int(float(parts[5])) if parts[5] and parts[5] != "999" else None
                vehicle_num = parts[6]
                low_floor = parts[7].upper() == "Z"
                trip_id = parts[8] if len(parts) > 8 and parts[8] else None
                destination = parts[9] if len(parts) > 9 else ""

                vehicles.append(
                    VehicleLocation(
                        transport_type=transport_type,
                        route_num=route_num,
                        lat=lat,
                        lng=lng,
                        speed_kmh=speed,
                        bearing_deg=bearing,
                        vehicle_number=vehicle_num,
                        low_floor=low_floor,
                        destination=destination,
                        trip_id=trip_id,
                        map_url=f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}",
                    )
                )
            except (ValueError, IndexError) as err:
                logger.debug("Rea parsimise tõrge GPS väljundis (%s): %s", line, err)
                continue

        return vehicles
