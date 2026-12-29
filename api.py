from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import httpx

from models import (
    __version__,
    Departure,
    GeocodedAddress,
    TransportType,
    VehicleLocation,
)

logger = logging.getLogger(__name__)

BASE_URL = "https://transport.tallinn.ee"
STOPS_URL = f"{BASE_URL}/data/stops.txt"
ROUTES_URL = f"{BASE_URL}/data/routes.txt"
GTFS_URL = f"{BASE_URL}/data/gtfs.zip"
SIRI_URL = f"{BASE_URL}/siri-stop-departures.php"
GPS_PRIMARY_URL = f"{BASE_URL}/readfile.php?name=gps.txt"
GPS_FALLBACK_URL = f"{BASE_URL}/gps.txt"
INADS_URL = "https://inaadress.maaamet.ee/inaadress/gazetteer"

DEFAULT_TIMEOUT = 10.0
SIRI_CACHE_TTL = 8.0
MAX_CONCURRENT_SIRI = 8
MAX_CACHE_ENTRIES = 512

_REGION_KEYWORD_RE = re.compile(
    r"\b(tallinn|harju|viimsi|saue|maardu|keila|tabasalu|laagri|rae|saku|harku)\b",
    re.IGNORECASE,
)


def format_seconds_to_time(total_seconds: int) -> str:
    """Teisendab sekundid südaööst formaati HH:MM."""
    normalized = total_seconds % 86400
    hours = normalized // 3600
    minutes = (normalized % 3600) // 60
    return f"{hours:02d}:{minutes:02d}"


def calculate_delay_text(delay_seconds: int) -> str:
    """Arvutab inimloetava graafikuhälbe teksti."""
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


def _atomic_write_bytes(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class TallinnApiClient:
    def __init__(
        self,
        timeout: float = DEFAULT_TIMEOUT,
        cache_dir: Optional[Path] = None,
        siri_cache_ttl: float = SIRI_CACHE_TTL,
    ):
        self.timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        self._lock = asyncio.Lock()
        self._siri_semaphore = asyncio.Semaphore(MAX_CONCURRENT_SIRI)
        self._siri_cache: OrderedDict[int, Tuple[float, List[Departure]]] = OrderedDict()
        self._siri_inflight: Dict[int, asyncio.Task[List[Departure]]] = {}
        self._siri_cache_ttl = siri_cache_ttl
        self._geocode_cache: OrderedDict[str, Tuple[float, float, List[GeocodedAddress]]] = OrderedDict()
        self._geocode_cache_ttl = 3600.0
        self._geocode_empty_ttl = 60.0

        default_cache = Path(
            os.environ.get(
                "TLNTRANSPORT_CACHE_DIR",
                str(Path(tempfile.gettempdir()) / "tlntransport_cache"),
            )
        )
        self.cache_dir: Path = cache_dir or default_cache

    async def get_client(self) -> httpx.AsyncClient:
        if self._client is not None and not self._client.is_closed:
            return self._client
        async with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.AsyncClient(
                    timeout=httpx.Timeout(self.timeout),
                    headers={
                        "User-Agent": f"tlntransport-mcp/{__version__} (+https://github.com/tallinn-transport-mcp)",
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

    def _cache_paths(self, cache_key: str) -> Tuple[Path, Path]:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.cache_dir, 0o700)
        except OSError:
            pass
        return self.cache_dir / cache_key, self.cache_dir / f"{cache_key}.meta.json"

    def _read_disk_cache_sync(self, cache_key: str) -> Tuple[Optional[bytes], Dict[str, str]]:
        data_path, meta_path = self._cache_paths(cache_key)
        if not data_path.exists():
            return None, {}
        try:
            data = data_path.read_bytes()
            if not data:
                return None, {}
        except OSError:
            return None, {}

        meta: Dict[str, str] = {}
        if meta_path.exists():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except Exception:
                meta = {}
        return data, meta

    def _write_disk_cache_sync(
        self,
        cache_key: str,
        content: bytes,
        etag: Optional[str],
        last_modified: Optional[str],
    ) -> None:
        try:
            data_path, meta_path = self._cache_paths(cache_key)
            _atomic_write_bytes(data_path, content)
            meta: Dict[str, str] = {}
            if etag:
                meta["etag"] = etag
            if last_modified:
                meta["last_modified"] = last_modified
            _atomic_write_bytes(meta_path, json.dumps(meta).encode("utf-8"))
        except Exception as exc:
            logger.debug("Kettavahemälu kirjutamine ebaõnnestus (%s): %s", cache_key, exc)

    async def _fetch_cached_bytes(
        self,
        url: str,
        cache_key: str,
        timeout: Optional[float] = None,
    ) -> Tuple[bytes, bool]:
        """
        Pärib ressursi ETag / If-Modified-Since päistega ning kasutab mitteblokeerivat kettavahemälu fallbackina.
        Tagastab: (sisu_baitidena, kas_muutus_võrreldes_kettaga).
        """
        cached_bytes, meta = await asyncio.to_thread(self._read_disk_cache_sync, cache_key)
        headers: Dict[str, str] = {}
        if cached_bytes is not None:
            if meta.get("etag"):
                headers["If-None-Match"] = meta["etag"]
            if meta.get("last_modified"):
                headers["If-Modified-Since"] = meta["last_modified"]

        client = await self.get_client()
        req_timeout = timeout if timeout is not None else self.timeout
        try:
            resp = await client.get(
                url,
                headers=headers or None,
                timeout=req_timeout,
            )
            if resp.status_code == 304 and cached_bytes is not None:
                return cached_bytes, False
            resp.raise_for_status()
            content = resp.content
            if not content:
                raise ValueError(f"Tühi vastus URL-ilt {url}")
            await asyncio.to_thread(
                self._write_disk_cache_sync,
                cache_key,
                content,
                resp.headers.get("etag"),
                resp.headers.get("last-modified"),
            )
            return content, True
        except Exception as exc:
            if cached_bytes is not None:
                logger.warning(
                    "Võrgupäring (%s) ebaõnnestus (%s); kasutame kettavahemälu (%s).",
                    url,
                    exc,
                    cache_key,
                )
                return cached_bytes, False
            raise

    async def fetch_stops_csv(self) -> str:
        """Pärib stops.txt toorandmed (ETag ja kettavahemälu toega)."""
        raw, _ = await self._fetch_cached_bytes(STOPS_URL, "stops.txt")
        return raw.decode("utf-8-sig", errors="replace")

    async def fetch_routes_csv(self) -> str:
        """Pärib routes.txt toorandmed (ETag ja kettavahemälu toega)."""
        raw, _ = await self._fetch_cached_bytes(ROUTES_URL, "routes.txt")
        return raw.decode("utf-8-sig", errors="replace")

    async def fetch_gtfs_zip(self) -> Tuple[bytes, bool]:
        """Pärib Tallinna gtfs.zip faili (ETag ja kettavahemälu toega)."""
        return await self._fetch_cached_bytes(GTFS_URL, "gtfs.zip", timeout=30.0)

    async def fetch_gps_raw(self) -> str:
        """Pärib gps.txt toorandmed koos varuserveri toega."""
        client = await self.get_client()
        try:
            resp = await client.get(GPS_PRIMARY_URL)
            text = resp.text
            stripped = text.lstrip()
            if resp.status_code == 200 and stripped and not stripped.startswith("<"):
                return text
        except Exception as e:
            logger.warning("Viga GPS põhiaadressi päringul: %s, proovime tagavara.", e)

        resp = await client.get(GPS_FALLBACK_URL)
        resp.raise_for_status()
        fb_text = resp.text
        fb_stripped = fb_text.lstrip()
        if not fb_stripped or fb_stripped.startswith("<"):
            raise ValueError("Vigane GPS vastus varuserverist.")
        return fb_text

    def parse_siri_departures_text(self, raw_text: str) -> List[Departure]:
        """Parsib SIRI CSV vastuse Departure objektideks."""
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        departures: List[Departure] = []
        if len(lines) <= 2:
            return departures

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
                if len(parts) == 6:
                    destination = parts[4]
                    remaining_sec = max(0, int(parts[5]))
                    low_floor = False
                elif parts[-1].upper() == "Z" or parts[-1] == "":
                    low_floor = parts[-1].upper() == "Z"
                    remaining_sec = max(0, int(parts[-2]))
                    destination = ", ".join(parts[4:-2])
                else:
                    low_floor = False
                    remaining_sec = max(0, int(parts[-1]))
                    destination = ", ".join(parts[4:-1])

                delay_sec = expected_sec - schedule_sec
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

    async def _fetch_departures_uncached(self, siri_id: int) -> List[Departure]:
        async with self._siri_semaphore:
            client = await self.get_client()
            resp = await client.get(f"{SIRI_URL}?stopid={siri_id}")
            resp.raise_for_status()
            departures = self.parse_siri_departures_text(resp.text)

            if self._siri_cache_ttl > 0:
                self._siri_cache[siri_id] = (time.monotonic(), departures)
                self._siri_cache.move_to_end(siri_id)
                while len(self._siri_cache) > MAX_CACHE_ENTRIES:
                    self._siri_cache.popitem(last=False)

            return departures

    async def fetch_departures(
        self,
        siri_id: int,
        force_refresh: bool = False,
    ) -> List[Departure]:
        """Pärib ja parsib SIRI API reaalajas väljumised antud peatusele (LRU vahemälu, singleflight ja semafooriga)."""
        now = time.monotonic()
        if not force_refresh and self._siri_cache_ttl > 0:
            cached = self._siri_cache.get(siri_id)
            if cached and (now - cached[0]) < self._siri_cache_ttl:
                self._siri_cache.move_to_end(siri_id)
                return [d.model_copy() for d in cached[1]]

        if not force_refresh and siri_id in self._siri_inflight:
            departures = await asyncio.shield(self._siri_inflight[siri_id])
            return [d.model_copy() for d in departures]

        task = asyncio.create_task(self._fetch_departures_uncached(siri_id))
        if not force_refresh:
            self._siri_inflight[siri_id] = task
        try:
            departures = await asyncio.shield(task)
            return [d.model_copy() for d in departures]
        finally:
            if not force_refresh and self._siri_inflight.get(siri_id) is task:
                self._siri_inflight.pop(siri_id, None)

    def parse_gps_vehicles_text(self, raw_text: str) -> List[VehicleLocation]:
        """Parsib gps.txt CSV toorandmed VehicleLocation objektideks."""
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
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

                if lat == 0.0 or lng == 0.0 or not (57.0 <= lat <= 61.0 and 21.0 <= lng <= 29.0):
                    continue

                speed: Optional[int] = None
                if parts[4]:
                    spd_val = int(float(parts[4]))
                    if 0 <= spd_val <= 150:
                        speed = spd_val

                bearing: Optional[int] = None
                if parts[5]:
                    b_val = int(round(float(parts[5])))
                    if 0 <= b_val <= 360:
                        bearing = b_val % 360

                vehicle_num = parts[6]
                low_floor = parts[7].upper() == "Z"
                trip_id = parts[8] if len(parts) > 8 and parts[8] else None
                destination = ", ".join(parts[9:]) if len(parts) > 9 else ""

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

    async def fetch_vehicles(self) -> List[VehicleLocation]:
        """Pärib ja parsib Tallinna transpordiameti reaalajas GPS sõidukid."""
        raw = await self.fetch_gps_raw()
        return self.parse_gps_vehicles_text(raw)

    @staticmethod
    def parse_inads_response(
        data: dict,
        prefer_tallinn: bool = True,
        limit: int = 5,
    ) -> List[GeocodedAddress]:
        """Parsib Maa-ameti In-ADS JSON vastuse GeocodedAddress objektideks, eelistades Tallinnat ja Harjumaad."""
        limit = max(1, min(limit, 20))
        raw_items = data.get("addresses") or []
        parsed: List[Tuple[int, GeocodedAddress]] = []
        seen_coords: set[Tuple[float, float]] = set()

        for item in raw_items:
            try:
                lat = float(item["viitepunkt_b"])
                lng = float(item["viitepunkt_l"])
            except (KeyError, TypeError, ValueError):
                continue

            if not (57.0 <= lat <= 61.0 and 21.0 <= lng <= 29.0):
                continue

            coord_key = (round(lat, 5), round(lng, 5))
            if coord_key in seen_coords:
                continue
            seen_coords.add(coord_key)

            municipality = (item.get("omavalitsus") or "").strip() or None
            county = (item.get("maakond") or "").strip() or None
            district = (item.get("asustusyksus") or "").strip() or None
            full_addr = (
                item.get("ipikkaadress")
                or item.get("pikkaadress")
                or item.get("aadresstekst")
                or ""
            ).strip()
            short_addr = (item.get("aadresstekst") or full_addr).strip()

            priority = 2
            if prefer_tallinn:
                if municipality and municipality.lower() == "tallinn":
                    priority = 0
                elif county and "harju" in county.lower():
                    priority = 1

            parsed.append(
                (
                    priority,
                    GeocodedAddress(
                        address=full_addr,
                        short_address=short_addr,
                        lat=lat,
                        lng=lng,
                        municipality=municipality,
                        district=district,
                        county=county,
                        map_url=f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}",
                    ),
                )
            )

        parsed.sort(key=lambda x: x[0])
        return [addr for _, addr in parsed[:limit]]

    async def geocode_address(
        self,
        query: str,
        limit: int = 5,
        prefer_tallinn: bool = True,
    ) -> List[GeocodedAddress]:
        """Geokodeerib Eesti aadressi või huvipunkti Maa-ameti ametliku In-ADS API abil."""
        clean = query.strip()
        if not clean:
            return []
        limit = max(1, min(limit, 20))

        cache_key = f"{clean.lower()}|{limit}|{prefer_tallinn}"
        now = time.monotonic()
        cached = self._geocode_cache.get(cache_key)
        if cached and (now - cached[0]) < cached[1]:
            self._geocode_cache.move_to_end(cache_key)
            return [a.model_copy() for a in cached[2]]

        client = await self.get_client()

        has_region = bool(_REGION_KEYWORD_RE.search(clean))
        queries_to_try = [f"{clean}, Tallinn", clean] if (prefer_tallinn and not has_region) else [clean]

        results: List[GeocodedAddress] = []
        had_error = False
        for q_try in queries_to_try:
            try:
                resp = await client.get(
                    INADS_URL,
                    params={"address": q_try, "results": max(limit * 2, 8)},
                )
                if resp.status_code != 200:
                    had_error = True
                    continue
                data = resp.json()
                candidates = self.parse_inads_response(
                    data, prefer_tallinn=prefer_tallinn, limit=limit
                )
                if candidates:
                    results = candidates
                    had_error = False
                    break
            except Exception as exc:
                had_error = True
                logger.warning("In-ADS geokodeerimise viga päringule '%s': %s", q_try, exc)

        # Ära puhverda ajutisi võrguvigu; tühjad päringud puhverda lühidalt (60s)
        if results or not had_error:
            ttl = self._geocode_cache_ttl if results else self._geocode_empty_ttl
            self._geocode_cache[cache_key] = (time.monotonic(), ttl, results)
            self._geocode_cache.move_to_end(cache_key)
            while len(self._geocode_cache) > MAX_CACHE_ENTRIES:
                self._geocode_cache.popitem(last=False)

        return [a.model_copy() for a in results]
