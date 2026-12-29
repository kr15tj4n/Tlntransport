from __future__ import annotations

import asyncio
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from starlette.testclient import TestClient

import server
from api import TallinnApiClient
from gtfs import GtfsScheduleStore
from models import Departure, Route, RouteDirection, Stop, TransportType, VehicleLocation
from store import TransportStore, normalize_text


def _make_store_with_sample_data() -> TransportStore:
    s = TransportStore(api_client=TallinnApiClient())
    stops = [
        Stop(id="10001-1", siri_id=101, lat=59.4369, lng=24.7535, name="Viru", routes=["8", "T4"]),
        Stop(id="10002-1", siri_id=102, lat=59.4100, lng=24.6400, name="Õismäe", routes=["4"]),
        Stop(id="20001-1", siri_id=201, lat=59.4300, lng=24.7400, name="Ring A", routes=["99"]),
        Stop(id="20002-1", siri_id=202, lat=59.4350, lng=24.7450, name="Ring B", routes=["99"]),
        Stop(id="20003-1", siri_id=203, lat=59.4320, lng=24.7500, name="Ring C", routes=["99"]),
    ]
    s.stops_list = stops
    s.stops_by_id = {st.id: st for st in stops}
    s.stops_by_siri_id = {st.siri_id: st for st in stops if st.siri_id is not None}
    s._stop_search_index = s._build_stop_search_index(stops)

    loop_route = Route(
        route_num="99",
        transport_type=TransportType.BUS,
        directions=[
            RouteDirection(
                direction_id="a-b",
                name="Ring A - Ring A",
                stops=["20001-1", "20002-1", "20003-1", "20001-1"],
            )
        ],
    )
    s.routes_list = [loop_route]
    s.routes_by_key = {(TransportType.BUS, "99"): loop_route}
    s.routes_by_num = {"99": loop_route}
    s._initialized = True
    return s


class TestStopSearchAndNormalization(unittest.TestCase):
    def test_punctuation_only_query_returns_empty(self) -> None:
        st = _make_store_with_sample_data()
        self.assertEqual(st.search_stops("---"), [])
        self.assertEqual(st.search_stops("..."), [])
        self.assertEqual(st.search_stops(" / , - "), [])

    def test_diacritic_insensitive_search(self) -> None:
        st = _make_store_with_sample_data()
        res = st.search_stops("Oismae")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].name, "Õismäe")
        self.assertEqual(normalize_text("Õismäe tee"), "oismae tee")

    def test_store_is_ready_property(self) -> None:
        st = TransportStore()
        self.assertFalse(st.is_ready)
        st._initialized = True
        self.assertTrue(st.is_ready)


class TestApiParsingAndSingleflight(unittest.IsolatedAsyncioTestCase):
    def test_siri_destination_with_comma(self) -> None:
        client = TallinnApiClient()
        raw = (
            "Transport,RouteNum,ExpectedTimeInSeconds,ScheduleTimeInSeconds,Destination,Remaining\n"
            "stop,101,1000\n"
            "2,8,36060,36000,Kesklinn, Viru,120,Z\n"
            "2,8,36120,36000,Kesklinn, Hobujaama,180\n"
        )
        deps = client.parse_siri_departures_text(raw)
        self.assertEqual(len(deps), 2)
        self.assertEqual(deps[0].destination, "Kesklinn, Viru")
        self.assertEqual(deps[0].remaining_seconds, 120)
        self.assertTrue(deps[0].low_floor)
        self.assertEqual(deps[1].destination, "Kesklinn, Hobujaama")
        self.assertEqual(deps[1].remaining_seconds, 180)
        self.assertFalse(deps[1].low_floor)

    def test_gps_destination_with_comma(self) -> None:
        client = TallinnApiClient()
        raw = "2,8,24753500,59436900,30,180,1234,Z,trip1,Kesklinn, Viru\n"
        vehicles = client.parse_gps_vehicles_text(raw)
        self.assertEqual(len(vehicles), 1)
        self.assertEqual(vehicles[0].destination, "Kesklinn, Viru")
        self.assertEqual(vehicles[0].bearing_deg, 180)

    async def test_siri_singleflight_deduplicates_concurrent_misses(self) -> None:
        client = TallinnApiClient(siri_cache_ttl=10.0)
        call_count = 0

        async def fake_get(url: str):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.05)
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            resp.text = "h1\nh2\n2,8,36060,36000,Viru,120,Z\n"
            return resp

        fake_http = MagicMock()
        fake_http.get = fake_get
        client.get_client = AsyncMock(return_value=fake_http)

        results = await asyncio.gather(*(client.fetch_departures(101) for _ in range(5)))
        self.assertEqual(call_count, 1)
        self.assertTrue(all(len(r) == 1 and r[0].route_num == "8" for r in results))


class TestLoopRouteMatching(unittest.TestCase):
    def test_loop_route_matches_approaching_vehicle_at_end_of_loop(self) -> None:
        st = _make_store_with_sample_data()
        # Sõiduk on Ring C (idx 2) juures ja läheneb Ring A-le (idx 3, mis on ka idx 0)
        vehicle = VehicleLocation(
            transport_type=TransportType.BUS,
            route_num="99",
            lat=59.4318,
            lng=24.7495,
            speed_kmh=25,
            bearing_deg=250,
            vehicle_number="5555",
            low_floor=True,
            destination="Ring A",
            map_url="https://www.google.com/maps?q=59.431800,24.749500",
        )
        dep = {
            "transport_type": "bus",
            "route_num": "99",
            "destination": "Ring A",
            "remaining_seconds": 90,
            "stop_id": "20001-1",
            "lat": 59.4300,
            "lng": 24.7400,
        }
        best_v, status, conf, _, extra = st.find_matching_vehicle(dep, [vehicle], set())
        self.assertIsNotNone(best_v)
        self.assertEqual(best_v.vehicle_number, "5555")
        self.assertEqual(extra["stops_away"], 1)
        self.assertNotEqual(conf, "none")


class TestGtfsInvalidUtf8(unittest.TestCase):
    def test_gtfs_build_tolerates_invalid_utf8_bytes(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("routes.txt", b"route_id,route_short_name,route_long_name,route_type\n1,8,Viru - \xffTest,3\n")
            zf.writestr("stops.txt", b"stop_id,stop_code,stop_name,thoreb_id\n10001-1,10001-1,Viru,101\n")
            zf.writestr("calendar.txt", b"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nS1,1,1,1,1,1,1,1,20260101,20261231\n")
            zf.writestr("trips.txt", b"route_id,service_id,trip_id,trip_headsign,direction_id,wheelchair_accessible\n1,S1,T1,Viru,0,1\n")
            zf.writestr("stop_times.txt", b"trip_id,arrival_time,departure_time,stop_id,stop_sequence\nT1,08:00:00,08:00:00,10001-1,1\n")

        with tempfile.TemporaryDirectory() as tmp:
            api_client = TallinnApiClient(cache_dir=Path(tmp))
            gtfs = GtfsScheduleStore(api_client=api_client)
            gtfs.build_from_zip_bytes(buf.getvalue())
            self.assertTrue(gtfs.db_path.is_file())


class TestServerToolsAndRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_get_vehicle_locations_bus_prefix_matches_night_bus(self) -> None:
        night_bus = VehicleLocation(
            transport_type=TransportType.NIGHT_BUS,
            route_num="91",
            lat=59.4369,
            lng=24.7535,
            speed_kmh=30,
            bearing_deg=90,
            vehicle_number="9101",
            low_floor=True,
            destination="Mustamäe",
            map_url="https://www.google.com/maps?q=59.436900,24.753500",
        )
        st = _make_store_with_sample_data()
        with patch.object(server, "store", st), patch.object(
            server, "_ensure_store", new=AsyncMock()
        ), patch.object(
            st, "get_active_vehicles", new=AsyncMock(return_value=[night_bus])
        ):
            res = await server.get_vehicle_locations(route_num="buss 91")
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["vehicles"][0]["route_num"], "91")

    async def test_get_departures_slices_before_matching(self) -> None:
        st = _make_store_with_sample_data()
        deps = [
            Departure(
                transport_type=TransportType.BUS,
                route_num="8",
                destination="Viru",
                expected_time="12:00",
                schedule_time="12:00",
                remaining_minutes=i,
                remaining_seconds=i * 60,
                delay_seconds=0,
                delay_text="graafikus",
                low_floor=True,
            )
            for i in range(1, 21)
        ]
        match_mock = MagicMock(
            return_value=(None, "tuvastamata", "none", None, {
                "stops_away": None, "current_stop": None, "next_stop": None, "route_distance_m": None
            })
        )
        with patch.object(server, "store", st), patch.object(
            server, "_ensure_store", new=AsyncMock()
        ), patch.object(
            server.api_client, "fetch_departures", new=AsyncMock(return_value=deps)
        ), patch.object(
            st, "get_active_vehicles", new=AsyncMock(return_value=[])
        ), patch.object(
            st, "find_matching_vehicle", match_mock
        ):
            res = await server.get_departures(stop="Viru", limit=5)
            self.assertEqual(res["departures_count"], 5)
            self.assertEqual(match_mock.call_count, 5)

    def test_http_icon_and_root_endpoints(self) -> None:
        client = TestClient(server.server.streamable_http_app())
        for path in ["/", "/favicon.ico", "/icon-192.png", "/icon.png", "/apple-touch-icon.png"]:
            r = client.get(path)
            self.assertEqual(r.status_code, 200, path)
        self.assertEqual(client.get("/favicon.svg").status_code, 404)
        self.assertEqual(client.get("/icon-512.png").status_code, 404)


if __name__ == "__main__":
    unittest.main()
