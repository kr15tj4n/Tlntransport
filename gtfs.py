from __future__ import annotations

import asyncio
import csv
import io
import logging
import os
import sqlite3
import tempfile
import time
import zipfile
from collections import OrderedDict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo

from api import TallinnApiClient
from models import ScheduledDeparture, TransportType

logger = logging.getLogger(__name__)

TALLINN_TZ = ZoneInfo("Europe/Tallinn")
GTFS_TTL = 86400.0  # 24 tundi
GTFS_SCHEMA_VERSION = "1"
MAX_SEGMENT_CACHE_ENTRIES = 2048

# Välista rongid (Elron / rail route_types GTFS spetsifikatsioonis)
EXCLUDED_RAIL_ROUTE_TYPES = {"2"} | {str(i) for i in range(100, 118)}

_WEEKDAY_COLS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]


def parse_gtfs_time_to_seconds(time_str: str) -> Optional[int]:
    """Teisendab GTFS kellaaja 'HH:MM' või 'HH:MM:SS' (sh >=24:00 kuni 48:00) sekunditeks."""
    raw = (time_str or "").strip()
    if not raw:
        return None
    parts = raw.split(":")
    if not (2 <= len(parts) <= 3):
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2]) if len(parts) == 3 else 0
        if not (0 <= hours <= 48) or not (0 <= minutes < 60) or not (0 <= seconds < 60):
            return None
        return hours * 3600 + minutes * 60 + seconds
    except ValueError:
        return None


def format_gtfs_seconds(total_seconds: int) -> str:
    """Teisendab sekundid formaati HH:MM (säilitades 24:xx ööliinide puhul)."""
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    return f"{hours:02d}:{minutes:02d}"


def gtfs_route_type_to_transport(route_type: str, route_short_name: str) -> TransportType:
    rt = (route_type or "").strip()
    if rt == "900" or rt == "0":
        return TransportType.TRAM
    if rt == "800" or rt == "11":
        return TransportType.TROLLEY
    if route_short_name.upper().startswith("T") and route_short_name[1:].isdigit():
        return TransportType.TRAM
    return TransportType.BUS


def _normalize_gtfs_transport_type(transport_type: str) -> str:
    """Kaardistab laiendatud transpordiliigid (night_bus, regional_bus) GTFS põhiliigile (bus)."""
    t = (transport_type or "").strip().lower()
    if t in ("night_bus", "regional_bus", "bus"):
        return "bus"
    return t


def parse_target_date(date_str: Optional[str]) -> Tuple[date, bool]:
    """
    Parsib kuupäeva sisendi ('today', 'tomorrow', 'täna', 'homme', 'YYYY-MM-DD').
    Tagastab: (target_date, is_today).
    """
    now_tallinn = datetime.now(TALLINN_TZ)
    today = now_tallinn.date()
    if not date_str:
        return today, True
    raw = date_str.strip().lower()
    if raw in ("today", "täna", "tana"):
        return today, True
    if raw in ("tomorrow", "homme"):
        return today + timedelta(days=1), False
    if raw in ("overmorrow", "ülehomme", "ulehomme"):
        return today + timedelta(days=2), False
    parsed = date.fromisoformat(raw)
    return parsed, (parsed == today)


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)


class GtfsScheduleStore:
    """Tallinna GTFS sõiduplaanide SQLite-põhine mälusäästlik andmeladu (ilma rongideta)."""

    def __init__(
        self,
        api_client: Optional[TallinnApiClient] = None,
        db_path: Optional[Path] = None,
    ):
        self.api = api_client or TallinnApiClient()
        self.db_path: Path = db_path or (self.api.cache_dir / "gtfs_tallinn.sqlite")
        self._lock = asyncio.Lock()
        self._last_init_time: float = 0.0
        self._initialized: bool = False
        self._segment_cache: OrderedDict[Tuple[str, str, str, str], Optional[int]] = OrderedDict()

    @property
    def is_ready(self) -> bool:
        return self._initialized and self.db_path.exists()

    async def initialize(self, force: bool = False) -> None:
        """Laadib Tallinna gtfs.zip ja indekseerib SQLite andmebaasi (taustalõimes, aegub 24h järel)."""
        now = time.monotonic()
        if self._initialized and not force and (now - self._last_init_time) < GTFS_TTL:
            return

        async with self._lock:
            now = time.monotonic()
            if self._initialized and not force and (now - self._last_init_time) < GTFS_TTL:
                return

            try:
                zip_bytes, changed = await self.api.fetch_gtfs_zip()
                db_valid = await asyncio.to_thread(self._db_is_valid)
                needs_rebuild = force or changed or not db_valid
                if needs_rebuild:
                    logger.info("Indekseerime Tallinna GTFS sõiduplaanid SQLite andmebaasi...")
                    t0 = time.monotonic()
                    await asyncio.to_thread(self.build_from_zip_bytes, zip_bytes)
                    logger.info(
                        "GTFS SQLite indeks valmis %.2fs jooksul (%s).",
                        time.monotonic() - t0,
                        self.db_path,
                    )
                    self._segment_cache.clear()
                self._initialized = True
                self._last_init_time = time.monotonic()
            except Exception as exc:
                if await asyncio.to_thread(self._db_is_valid):
                    logger.warning("GTFS uuendamine ebaõnnestus (%s); jätkame olemasoleva SQLite indeksiga.", exc)
                    self._initialized = True
                    self._last_init_time = time.monotonic() - GTFS_TTL + 300.0
                    return
                raise

    def _db_is_valid(self) -> bool:
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return False
        try:
            conn = _open_readonly_sqlite(self.db_path)
            try:
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                return row is not None and row[0] == GTFS_SCHEMA_VERSION
            finally:
                conn.close()
        except Exception:
            return False

    def build_from_zip_bytes(self, zip_bytes: bytes) -> None:
        """Ehitab GTFS zip failist aatomiliselt uue SQLite andmebaasi."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.db_path.parent),
            prefix=f".{self.db_path.name}.",
            suffix=".tmp",
        )
        os.close(fd)
        tmp_db = Path(tmp_name)

        conn = sqlite3.connect(str(tmp_db))
        try:
            conn.execute("PRAGMA synchronous = OFF")
            conn.execute("PRAGMA journal_mode = MEMORY")
            conn.execute("PRAGMA temp_store = MEMORY")

            conn.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE routes (
                    route_id TEXT PRIMARY KEY,
                    route_num TEXT NOT NULL,
                    transport_type TEXT NOT NULL,
                    long_name TEXT
                );
                CREATE TABLE stops (
                    stop_id TEXT PRIMARY KEY,
                    stop_code TEXT NOT NULL,
                    stop_name TEXT NOT NULL,
                    siri_id INTEGER
                );
                CREATE TABLE calendar (
                    service_id TEXT PRIMARY KEY,
                    monday INTEGER,
                    tuesday INTEGER,
                    wednesday INTEGER,
                    thursday INTEGER,
                    friday INTEGER,
                    saturday INTEGER,
                    sunday INTEGER,
                    start_date TEXT,
                    end_date TEXT
                );
                CREATE TABLE calendar_dates (
                    service_id TEXT NOT NULL,
                    date TEXT NOT NULL,
                    exception_type INTEGER NOT NULL
                );
                CREATE TABLE trips (
                    trip_id TEXT PRIMARY KEY,
                    route_id TEXT NOT NULL,
                    service_id TEXT NOT NULL,
                    headsign TEXT,
                    direction_id INTEGER,
                    wheelchair_accessible INTEGER
                );
                CREATE TABLE stop_times (
                    trip_id TEXT NOT NULL,
                    stop_id TEXT NOT NULL,
                    stop_sequence INTEGER NOT NULL,
                    arrival_sec INTEGER NOT NULL,
                    departure_sec INTEGER NOT NULL
                );
                """
            )

            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                names = set(zf.namelist())

                # 1. routes.txt (välistame rongid)
                valid_route_ids: Set[str] = set()
                if "routes.txt" in names:
                    with zf.open("routes.txt") as f:
                        reader = csv.DictReader(io.TextIOWrapper(f, "utf-8-sig", errors="replace"))
                        route_rows = []
                        for row in reader:
                            r_type = (row.get("route_type") or "").strip()
                            if r_type in EXCLUDED_RAIL_ROUTE_TYPES:
                                continue
                            r_id = (row.get("route_id") or "").strip()
                            short_name = (row.get("route_short_name") or "").strip()
                            if not r_id or not short_name:
                                continue
                            t_type = gtfs_route_type_to_transport(r_type, short_name)
                            if t_type == TransportType.TRAM and not short_name.upper().startswith("T"):
                                short_name = f"T{short_name}"
                            valid_route_ids.add(r_id)
                            route_rows.append(
                                (r_id, short_name, t_type.value, (row.get("route_long_name") or "").strip())
                            )
                        conn.executemany(
                            "INSERT OR REPLACE INTO routes VALUES (?, ?, ?, ?)", route_rows
                        )

                # 2. stops.txt
                if "stops.txt" in names:
                    with zf.open("stops.txt") as f:
                        reader = csv.DictReader(io.TextIOWrapper(f, "utf-8-sig", errors="replace"))
                        stop_rows = []
                        for row in reader:
                            sid = (row.get("stop_id") or "").strip()
                            code = (row.get("stop_code") or sid).strip()
                            name = (row.get("stop_name") or code).strip()
                            thoreb = (row.get("thoreb_id") or "").strip()
                            siri_val = int(thoreb) if thoreb.isdigit() else None
                            if sid:
                                stop_rows.append((sid, code, name, siri_val))
                        conn.executemany(
                            "INSERT OR REPLACE INTO stops VALUES (?, ?, ?, ?)", stop_rows
                        )

                # 3. calendar.txt
                if "calendar.txt" in names:
                    with zf.open("calendar.txt") as f:
                        reader = csv.DictReader(io.TextIOWrapper(f, "utf-8-sig", errors="replace"))
                        cal_rows = []
                        for row in reader:
                            s_id = (row.get("service_id") or "").strip()
                            if not s_id:
                                continue
                            try:
                                cal_rows.append(
                                    (
                                        s_id,
                                        int((row.get("monday") or "0").strip() or 0),
                                        int((row.get("tuesday") or "0").strip() or 0),
                                        int((row.get("wednesday") or "0").strip() or 0),
                                        int((row.get("thursday") or "0").strip() or 0),
                                        int((row.get("friday") or "0").strip() or 0),
                                        int((row.get("saturday") or "0").strip() or 0),
                                        int((row.get("sunday") or "0").strip() or 0),
                                        (row.get("start_date") or "").strip(),
                                        (row.get("end_date") or "").strip(),
                                    )
                                )
                            except ValueError:
                                continue
                        conn.executemany(
                            "INSERT OR REPLACE INTO calendar VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            cal_rows,
                        )

                # 4. calendar_dates.txt
                if "calendar_dates.txt" in names:
                    with zf.open("calendar_dates.txt") as f:
                        reader = csv.DictReader(io.TextIOWrapper(f, "utf-8-sig", errors="replace"))
                        cd_rows = []
                        for row in reader:
                            s_id = (row.get("service_id") or "").strip()
                            dt = (row.get("date") or "").strip()
                            if not s_id or not dt:
                                continue
                            try:
                                exc_val = int((row.get("exception_type") or "0").strip() or 0)
                            except ValueError:
                                continue
                            cd_rows.append((s_id, dt, exc_val))
                        conn.executemany(
                            "INSERT INTO calendar_dates VALUES (?, ?, ?)", cd_rows
                        )

                # 5. trips.txt
                valid_trip_ids: Set[str] = set()
                if "trips.txt" in names:
                    with zf.open("trips.txt") as f:
                        reader = csv.DictReader(io.TextIOWrapper(f, "utf-8-sig", errors="replace"))
                        trip_rows = []
                        for row in reader:
                            r_id = (row.get("route_id") or "").strip()
                            if r_id not in valid_route_ids:
                                continue
                            t_id = (row.get("trip_id") or "").strip()
                            s_id = (row.get("service_id") or "").strip()
                            if not t_id or not s_id:
                                continue
                            valid_trip_ids.add(t_id)
                            dir_raw = (row.get("direction_id") or "").strip()
                            wc_raw = (row.get("wheelchair_accessible") or "").strip()
                            trip_rows.append(
                                (
                                    t_id,
                                    r_id,
                                    s_id,
                                    (row.get("trip_headsign") or "").strip(),
                                    int(dir_raw) if dir_raw.isdigit() else 0,
                                    1 if wc_raw == "1" else 0,
                                )
                            )
                        conn.executemany(
                            "INSERT OR REPLACE INTO trips VALUES (?, ?, ?, ?, ?, ?)", trip_rows
                        )

                # 6. stop_times.txt
                if "stop_times.txt" in names:
                    with zf.open("stop_times.txt") as f:
                        reader = csv.DictReader(io.TextIOWrapper(f, "utf-8-sig", errors="replace"))
                        batch = []
                        for row in reader:
                            t_id = (row.get("trip_id") or "").strip()
                            if t_id not in valid_trip_ids:
                                continue
                            arr = parse_gtfs_time_to_seconds(row.get("arrival_time") or "")
                            dep = parse_gtfs_time_to_seconds(row.get("departure_time") or "")
                            if dep is None:
                                dep = arr
                            if arr is None:
                                arr = dep
                            if dep is None or arr is None:
                                continue
                            seq_raw = (row.get("stop_sequence") or "0").strip()
                            batch.append(
                                (
                                    t_id,
                                    (row.get("stop_id") or "").strip(),
                                    int(seq_raw) if seq_raw.isdigit() else 0,
                                    arr,
                                    dep,
                                )
                            )
                            if len(batch) >= 25000:
                                conn.executemany(
                                    "INSERT INTO stop_times VALUES (?, ?, ?, ?, ?)", batch
                                )
                                batch.clear()
                        if batch:
                            conn.executemany(
                                "INSERT INTO stop_times VALUES (?, ?, ?, ?, ?)", batch
                            )

            conn.executescript(
                """
                CREATE INDEX idx_stops_code ON stops(stop_code);
                CREATE INDEX idx_calendar_dates_date ON calendar_dates(date);
                CREATE INDEX idx_trips_route_service ON trips(route_id, service_id);
                CREATE INDEX idx_stop_times_stop_dep ON stop_times(stop_id, departure_sec);
                CREATE INDEX idx_stop_times_trip_stop ON stop_times(trip_id, stop_id);
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)",
                (GTFS_SCHEMA_VERSION,),
            )
            conn.commit()
        except Exception:
            conn.close()
            tmp_db.unlink(missing_ok=True)
            raise
        else:
            conn.close()
            os.replace(tmp_db, self.db_path)

    def _query_service_day_departures(
        self,
        conn: sqlite3.Connection,
        gtfs_stop_ids: Sequence[str],
        service_date: date,
        route_num: Optional[str],
        transport_type: Optional[TransportType],
        min_dep_sec: Optional[int] = None,
    ) -> List[ScheduledDeparture]:
        date_str = service_date.strftime("%Y%m%d")
        weekday_col = _WEEKDAY_COLS[service_date.weekday()]
        stop_placeholders = ",".join("?" for _ in gtfs_stop_ids)

        where_clauses = [f"st.stop_id IN ({stop_placeholders})"]
        params: List[Any] = [date_str, date_str, date_str, date_str, *gtfs_stop_ids]

        if min_dep_sec is not None:
            where_clauses.append("st.departure_sec >= ?")
            params.append(min_dep_sec)

        if transport_type is not None:
            where_clauses.append("r.transport_type = ?")
            params.append(_normalize_gtfs_transport_type(transport_type.value))

        if route_num:
            norm_r = route_num.strip().upper()
            if norm_r.startswith("T") and norm_r[1:].isdigit():
                where_clauses.append(
                    "(UPPER(r.route_num) = ? OR (r.transport_type = 'tram' AND UPPER(r.route_num) = ?))"
                )
                params.extend([norm_r, norm_r[1:]])
            else:
                where_clauses.append(
                    "(UPPER(r.route_num) = ? OR (r.transport_type = 'tram' AND UPPER(r.route_num) = ?))"
                )
                params.extend([norm_r, f"T{norm_r}"])

        sql = f"""
            WITH active_services AS (
                SELECT service_id FROM calendar
                WHERE {weekday_col} = 1 AND start_date <= ? AND end_date >= ?
                UNION
                SELECT service_id FROM calendar_dates
                WHERE date = ? AND exception_type = 1
                EXCEPT
                SELECT service_id FROM calendar_dates
                WHERE date = ? AND exception_type = 2
            )
            SELECT
                r.route_num,
                r.transport_type,
                t.headsign,
                st.departure_sec,
                s.stop_code,
                s.stop_name,
                t.wheelchair_accessible
            FROM stop_times st
            JOIN trips t ON st.trip_id = t.trip_id
            JOIN active_services act ON t.service_id = act.service_id
            JOIN routes r ON t.route_id = r.route_id
            JOIN stops s ON st.stop_id = s.stop_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY st.departure_sec ASC, r.route_num ASC
        """
        rows = conn.execute(sql, params).fetchall()

        results: List[ScheduledDeparture] = []
        for r_num, t_type, headsign, dep_sec, s_code, s_name, wc in rows:
            results.append(
                ScheduledDeparture(
                    route_num=r_num,
                    transport_type=TransportType.from_code(t_type),
                    destination=headsign or "",
                    departure_time=format_gtfs_seconds(dep_sec),
                    departure_seconds=dep_sec,
                    stop_id=s_code,
                    stop_name=s_name,
                    wheelchair_accessible=bool(wc),
                )
            )
        return results

    def query_schedule_sync(
        self,
        stop_codes: List[str],
        target_date: date,
        route_num: Optional[str] = None,
        transport_type: Optional[TransportType] = None,
        from_seconds: int = 0,
        to_seconds: Optional[int] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Pärib SQLite-st peatuse plaanilised väljumised (sh eelmise päeva ööliinid 00:00–03:59)."""
        limit = max(1, min(limit, 100))
        if not stop_codes or not self.db_path.exists():
            return {
                "date": target_date.isoformat(),
                "total_day_departures": 0,
                "first_departure": None,
                "last_departure": None,
                "departures": [],
            }

        conn = _open_readonly_sqlite(self.db_path)
        try:
            code_placeholders = ",".join("?" for _ in stop_codes)
            stop_rows = conn.execute(
                f"SELECT stop_id FROM stops WHERE stop_code IN ({code_placeholders})",
                stop_codes,
            ).fetchall()
            if not stop_rows:
                return {
                    "date": target_date.isoformat(),
                    "total_day_departures": 0,
                    "first_departure": None,
                    "last_departure": None,
                    "departures": [],
                }

            gtfs_stop_ids = [r[0] for r in stop_rows]
            all_day = self._query_service_day_departures(
                conn, gtfs_stop_ids, target_date, route_num, transport_type
            )

            # Kui päring algab varahommikul (00:00–03:59), lisa ka eelmise teeninduspäeva üle kesköö jätkuvad väljumised (>=24:00)
            carryover: List[ScheduledDeparture] = []
            if from_seconds < 4 * 3600:
                prev_date = target_date - timedelta(days=1)
                prev_late = self._query_service_day_departures(
                    conn,
                    gtfs_stop_ids,
                    prev_date,
                    route_num,
                    transport_type,
                    min_dep_sec=86400 + from_seconds,
                )
                for d in prev_late:
                    norm_sec = d.departure_seconds - 86400
                    carryover.append(
                        d.model_copy(
                            update={
                                "departure_seconds": norm_sec,
                                "departure_time": format_gtfs_seconds(norm_sec),
                            }
                        )
                    )

            combined = sorted(
                carryover + all_day,
                key=lambda x: (x.departure_seconds, x.route_num),
            )
            windowed = [
                d
                for d in combined
                if d.departure_seconds >= from_seconds
                and (to_seconds is None or d.departure_seconds <= to_seconds)
            ]

            day_pool = combined if (not all_day and carryover) else all_day
            return {
                "date": target_date.isoformat(),
                "total_day_departures": len(day_pool),
                "first_departure": day_pool[0].model_dump() if day_pool else None,
                "last_departure": day_pool[-1].model_dump() if day_pool else None,
                "departures": [d.model_dump() for d in windowed[:limit]],
            }
        finally:
            conn.close()

    async def get_schedule(
        self,
        stop_codes: List[str],
        target_date: date,
        route_num: Optional[str] = None,
        transport_type: Optional[TransportType] = None,
        from_seconds: int = 0,
        to_seconds: Optional[int] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        await self.initialize()
        return await asyncio.to_thread(
            self.query_schedule_sync,
            stop_codes,
            target_date,
            route_num,
            transport_type,
            from_seconds,
            to_seconds,
            limit,
        )

    def _query_segments_batch_sync(
        self,
        missing_keys: List[Tuple[str, str, str, str]],
    ) -> Dict[Tuple[str, str, str, str], Optional[int]]:
        if not missing_keys or not self.is_ready:
            return {}
        results: Dict[Tuple[str, str, str, str], Optional[int]] = {}
        conn = _open_readonly_sqlite(self.db_path)
        try:
            for key in missing_keys:
                r_num, t_type, from_code, to_code = key
                gtfs_type = _normalize_gtfs_transport_type(t_type)
                try:
                    rows = conn.execute(
                        """
                        SELECT (st2.arrival_sec - st1.departure_sec) AS dur_sec
                        FROM stop_times st1
                        JOIN stops s1 ON st1.stop_id = s1.stop_id
                        JOIN stop_times st2 ON st1.trip_id = st2.trip_id
                        JOIN stops s2 ON st2.stop_id = s2.stop_id
                        JOIN trips t ON st1.trip_id = t.trip_id
                        JOIN routes r ON t.route_id = r.route_id
                        WHERE s1.stop_code = ?
                          AND s2.stop_code = ?
                          AND st1.stop_sequence < st2.stop_sequence
                          AND UPPER(r.route_num) = ?
                          AND r.transport_type = ?
                        LIMIT 15
                        """,
                        (from_code, to_code, r_num, gtfs_type),
                    ).fetchall()
                    durations = sorted(d[0] for d in rows if d[0] is not None and d[0] > 0)
                    results[key] = max(1, round(durations[len(durations) // 2] / 60.0)) if durations else None
                except Exception as exc:
                    logger.debug("GTFS sõiduaja päring ebaõnnestus (%s): %s", key, exc)
                    results[key] = None
        finally:
            conn.close()
        return results

    def get_segment_travel_minutes_sync(
        self,
        route_num: str,
        transport_type: str,
        from_stop_code: str,
        to_stop_code: str,
    ) -> Optional[int]:
        """Sünkroonne ühe lõigu sõiduaja päring (kasutamiseks testides ja taustalõimes)."""
        key = (route_num.upper(), _normalize_gtfs_transport_type(transport_type), from_stop_code, to_stop_code)
        if key in self._segment_cache:
            self._segment_cache.move_to_end(key)
            return self._segment_cache[key]
        if not self.is_ready:
            return None
        fetched = self._query_segments_batch_sync([key])
        val = fetched.get(key)
        self._segment_cache[key] = val
        self._segment_cache.move_to_end(key)
        while len(self._segment_cache) > MAX_SEGMENT_CACHE_ENTRIES:
            self._segment_cache.popitem(last=False)
        return val

    async def get_segment_travel_minutes_batch(
        self,
        segments: Sequence[Tuple[str, str, str, str]],
    ) -> Dict[Tuple[str, str, str, str], Optional[int]]:
        """
        Mitteblokeeriv partii-päring mitme lõigu mediaanse GTFS sõiduaja leidmiseks ühe SQLite ühendusega.
        Sisend: [(route_num, transport_type, from_stop_code, to_stop_code), ...]
        """
        out: Dict[Tuple[str, str, str, str], Optional[int]] = {}
        if not segments or not self.is_ready:
            return out

        missing: List[Tuple[str, str, str, str]] = []
        seen_missing: Set[Tuple[str, str, str, str]] = set()
        for r_num, t_type, f_code, t_code in segments:
            norm_key = (r_num.upper(), _normalize_gtfs_transport_type(t_type), f_code, t_code)
            if norm_key in self._segment_cache:
                self._segment_cache.move_to_end(norm_key)
                out[(r_num, t_type, f_code, t_code)] = self._segment_cache[norm_key]
            elif norm_key not in seen_missing:
                seen_missing.add(norm_key)
                missing.append(norm_key)

        if missing:
            fetched = await asyncio.to_thread(self._query_segments_batch_sync, missing)
            for k, v in fetched.items():
                self._segment_cache[k] = v
                self._segment_cache.move_to_end(k)
            while len(self._segment_cache) > MAX_SEGMENT_CACHE_ENTRIES:
                self._segment_cache.popitem(last=False)

        for r_num, t_type, f_code, t_code in segments:
            norm_key = (r_num.upper(), _normalize_gtfs_transport_type(t_type), f_code, t_code)
            out[(r_num, t_type, f_code, t_code)] = self._segment_cache.get(norm_key)

        return out
