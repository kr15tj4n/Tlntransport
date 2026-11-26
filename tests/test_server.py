from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_gtfs import _make_sample_gtfs_zip
from tests.test_store import SAMPLE_ROUTES_CSV, SAMPLE_STOPS_CSV
from tlntransport import server as srv
from tlntransport.models import Departure, GeocodedAddress, TransportType, VehicleLocation


@pytest.fixture
def patched_server(tmp_path: Path, monkeypatch):
    # Salvesta globaalne olek ja taasta pärast testi
    store = srv.store
    orig_store_state = (
        store.stops_by_id,
        store.stops_by_siri_id,
        store.stops_list,
        store.routes_by_key,
        store.routes_by_num,
        store.routes_list,
        store.stop_to_routes,
        store._stop_search_index,
        store._initialized,
        store._last_init_time,
    )
    orig_gtfs_state = (
        srv.gtfs_store.db_path,
        srv.gtfs_store._initialized,
        srv.gtfs_store._last_init_time,
    )
    orig_delays_state = (srv._delays_cache_time, srv._delays_cache_text)

    store.stops_by_id, store.stops_by_siri_id, store.stops_list = store._parse_stops(SAMPLE_STOPS_CSV)
    (
        store.routes_by_key,
        store.routes_by_num,
        store.routes_list,
        store.stop_to_routes,
    ) = store._parse_routes(SAMPLE_ROUTES_CSV)
    store._link_stops_and_routes(store.stops_by_id, store.stop_to_routes)
    store._stop_search_index = store._build_stop_search_index(store.stops_list)
    store._initialized = True
    store._last_init_time = 10**12

    db_path = tmp_path / "gtfs_test.sqlite"
    srv.gtfs_store.db_path = db_path
    srv.gtfs_store._segment_cache.clear()
    srv.gtfs_store.build_from_zip_bytes(_make_sample_gtfs_zip())
    srv.gtfs_store._initialized = True
    srv.gtfs_store._last_init_time = 10**12

    async def fake_fetch_departures(siri_id: int, force_refresh: bool = False):
        if siri_id == 101:  # Viru
            return [
                Departure(
                    transport_type=TransportType.BUS,
                    route_num="8",
                    destination="Uus-Sadama",
                    expected_time="12:05",
                    schedule_time="12:03",
                    remaining_minutes=5,
                    remaining_seconds=300,
                    delay_seconds=120,
                    delay_text="+2 min",
                    low_floor=True,
                )
            ]
        if siri_id == 102:  # Viru platvorm 2
            return [
                Departure(
                    transport_type=TransportType.BUS,
                    route_num="3",
                    destination="Väike-Õismäe",
                    expected_time="12:18",
                    schedule_time="12:18",
                    remaining_minutes=18,
                    remaining_seconds=1080,
                    delay_seconds=0,
                    delay_text="Graafikus",
                    low_floor=True,
                )
            ]
        if siri_id == 103:  # Hobujaama
            return [
                Departure(
                    transport_type=TransportType.BUS,
                    route_num="8",
                    destination="Uus-Sadama",
                    expected_time="12:07",
                    schedule_time="12:05",
                    remaining_minutes=7,
                    remaining_seconds=420,
                    delay_seconds=120,
                    delay_text="+2 min",
                    low_floor=True,
                )
            ]
        if siri_id == 105:  # Uus-Sadama
            return [
                Departure(
                    transport_type=TransportType.BUS,
                    route_num="8",
                    destination="Viru",
                    expected_time="12:04",
                    schedule_time="12:04",
                    remaining_minutes=4,
                    remaining_seconds=240,
                    delay_seconds=0,
                    delay_text="Graafikus",
                    low_floor=True,
                )
            ]
        return []

    async def fake_active_vehicles(force_refresh: bool = False):
        return [
            VehicleLocation(
                transport_type=TransportType.BUS,
                route_num="8",
                lat=59.4370,
                lng=24.7535,
                speed_kmh=25,
                bearing_deg=70,
                vehicle_number="1088",
                destination="Uus-Sadama",
                map_url="https://www.google.com/maps?q=59.437000,24.753500",
            ),
            # Teine sõiduk lõpp-peatuses ja tühja sihtkohaga (testib destination filtrit ja terminal bunchingut!)
            VehicleLocation(
                transport_type=TransportType.BUS,
                route_num="8",
                lat=59.43705,
                lng=24.75355,
                speed_kmh=0,
                bearing_deg=70,
                vehicle_number="1099",
                destination="",
                map_url="https://www.google.com/maps?q=59.437050,24.753550",
            ),
        ]

    async def fake_geocode(query: str, limit: int = 5, prefer_tallinn: bool = True):
        if "telliskivi" in query.lower():
            return [
                GeocodedAddress(
                    address="Telliskivi tn 60a, Tallinn",
                    short_address="Telliskivi tn 60a",
                    lat=59.4371,
                    lng=24.7536,
                    municipality="Tallinn",
                    district="Põhja-Tallinna linnaosa",
                    county="Harju maakond",
                    map_url="https://www.google.com/maps?q=59.437100,24.753600",
                )
            ]
        return []

    monkeypatch.setattr(srv.api_client, "fetch_departures", fake_fetch_departures)
    monkeypatch.setattr(srv.store, "get_active_vehicles", fake_active_vehicles)
    monkeypatch.setattr(srv.api_client, "geocode_address", fake_geocode)

    yield srv

    (
        store.stops_by_id,
        store.stops_by_siri_id,
        store.stops_list,
        store.routes_by_key,
        store.routes_by_num,
        store.routes_list,
        store.stop_to_routes,
        store._stop_search_index,
        store._initialized,
        store._last_init_time,
    ) = orig_store_state
    (
        srv.gtfs_store.db_path,
        srv.gtfs_store._initialized,
        srv.gtfs_store._last_init_time,
    ) = orig_gtfs_state
    srv.gtfs_store._segment_cache.clear()
    srv._delays_cache_time, srv._delays_cache_text = orig_delays_state


@pytest.mark.asyncio
async def test_geocode_address_returns_nearby_stops(patched_server):
    res = await patched_server.geocode_address("Telliskivi 60a")
    assert res["count"] == 1
    assert res["addresses"][0]["short_address"] == "Telliskivi tn 60a"
    assert len(res["nearby_stops"]) > 0
    assert res["nearby_stops"][0]["name"] == "Viru"


@pytest.mark.asyncio
async def test_plan_trip_with_transfer_and_realtime(patched_server):
    res = await patched_server.plan_trip(
        origin="Uus-Sadama",
        destination="Vaike-Oismae",
        max_transfers=1,
        include_realtime=True,
    )
    assert res["count"] >= 1
    opt = res["options"][0]
    assert opt["transfers"] == 1
    assert opt["legs"][0]["route_num"] == "8"
    assert opt["legs"][1]["route_num"] == "3"
    assert len(opt["legs"][0]["next_departures"]) == 1
    assert len(opt["legs"][1]["next_departures"]) == 1
    assert "transfer_wait_minutes" in opt


@pytest.mark.asyncio
async def test_get_schedule_and_cross_midnight_window(patched_server):
    res = await patched_server.get_schedule(
        stop="Viru",
        route_filter="8",
        date="2026-02-23",
        from_time="23:00",
        to_time="01:00",
    )
    assert res["total_day_departures"] == 2
    assert res["first_departure"]["departure_time"] == "05:30"
    assert res["last_departure"]["departure_time"] == "24:15"
    # Üle kesköö aken 23:00..01:00 peab leidma 24:15 väljumise!
    assert len(res["departures"]) == 1
    assert res["departures"][0]["departure_time"] == "24:15"


@pytest.mark.asyncio
async def test_get_route_details_no_false_terminal_bunching(patched_server):
    res = await patched_server.get_route_details("8", include_live_vehicles=True)
    assert res["route_num"] == "8"
    assert res["total_active_vehicles"] == 2
    ab = [d for d in res["directions"] if d["direction_id"] == "a-b"][0]
    assert ab["active_vehicles_count"] == 2
    # Mõlemad bussid on algpeatuses (stop_index=0) -> ei tohi olla märgitud bunching=True!
    assert all(v["bunching"] is False for v in ab["active_vehicles"])


@pytest.mark.asyncio
async def test_delays_summary_resource(patched_server):
    patched_server._delays_cache_time = 0.0
    patched_server._delays_cache_text = ""
    summary = await patched_server.get_delays_summary()
    assert "graafikuseis" in summary
    assert "100%" in summary


@pytest.mark.asyncio
async def test_get_vehicle_locations_radius_empty_dest_and_unresolved_stop(patched_server):
    # 1) Raadiusfilter
    within = await patched_server.get_vehicle_locations(
        near_lat=59.4372, near_lng=24.7538, radius_meters=500
    )
    assert within["count"] == 2
    assert within["vehicles"][0]["current_stop_name"] == "Viru"

    # 2) Tühja sihtkohaga sõiduk 1099 EI TOHI läbida destination="Uus-Sadama" filtrit!
    dest_filtered = await patched_server.get_vehicle_locations(destination="Uus-Sadama")
    assert [v["vehicle_number"] for v in dest_filtered["vehicles"]] == ["1088"]

    # 3) Leidmata near_stop peab tagastama vea, mitte kogu linna sõidukid
    missing = await patched_server.get_vehicle_locations(near_stop="OlematuPeatusXYZ", radius_meters=500)
    assert "error" in missing and missing["count"] == 0

    # 4) Kauge punkt 500m raadiusega tagastab 0 sõidukit
    outside = await patched_server.get_vehicle_locations(near_stop="Vaike-Oismae", radius_meters=500)
    assert outside["count"] == 0


@pytest.mark.asyncio
async def test_empty_inputs_and_per_stop_vehicle_matching(patched_server):
    # Tühjad sisendid tagastavad selge vea
    assert "error" in await patched_server.get_departures("   ")
    assert "error" in await patched_server.find_direct_routes(" ", "Viru")
    assert "error" in await patched_server.list_routes(transport_type="spaceship")

    # Sama buss 1088 peab saama sobituda kahele järjestikusele peatusele (Viru + Hobujaama)
    res = await patched_server.get_departures("Telliskivi 60a", route_filter="8")
    matched_stops = {d["stop_name"]: d["vehicle_number"] for d in res["departures"]}
    assert matched_stops.get("Viru") is not None
    assert matched_stops.get("Hobujaama") is not None


@pytest.mark.asyncio
async def test_mcp_app_map_resource_and_tool_metadata(patched_server, monkeypatch):
    # 1) Kontrolli, et ui://tlntransport/map.html on registreeritud korrektse MIME ja CSP-ga
    resources = await patched_server.server.list_resources()
    map_res = [r for r in resources if str(r.uri) == patched_server.MAP_APP_URI]
    assert len(map_res) == 1
    assert map_res[0].mime_type == "text/html;profile=mcp-app"
    assert map_res[0].meta == patched_server.MAP_RESOURCE_META
    csp_domains = map_res[0].meta["ui"]["csp"]["resourceDomains"]
    assert "https://tile.openstreetmap.org" in csp_domains

    # 2) Loe ressurss ja veendu: read_resource meta, <1 MiB, puuduvad välised skriptid/sourceMapid
    read_items = list(await patched_server.server.read_resource(patched_server.MAP_APP_URI))
    assert len(read_items) == 1
    assert read_items[0].meta == patched_server.MAP_RESOURCE_META
    html = read_items[0].content
    assert isinstance(html, str)
    assert len(html) > 50_000 and len(html.encode("utf-8")) < 1 * 1024 * 1024
    assert read_items[0].mime_type == "text/html;profile=mcp-app"
    assert "__LEAFLET_JS__" not in html
    assert "__EXT_APPS_JS__" not in html
    assert "sourceMappingURL" not in html
    assert "app.onteardown" in html
    assert "sanitizeExternalUrl" in html
    assert "<script src=" not in html.lower()
    assert "<link rel=\"stylesheet\" href=" not in html.lower()

    # 3) Kontrolli, et täpselt 6 kaarditööriista viitavad ui://tlntransport/map.html ressursile
    tools = await patched_server.server.list_tools()
    ui_tools = {
        t.name
        for t in tools
        if t.meta and isinstance(t.meta.get("ui"), dict) and t.meta["ui"].get("resourceUri") == patched_server.MAP_APP_URI
    }
    assert ui_tools == {
        "get_departures",
        "get_vehicle_locations",
        "get_route_details",
        "plan_trip",
        "get_nearby_stops",
        "geocode_address",
    }

    # 4) Kontrolli kõigi 6 kaarditööriista structured_content + uued väljad (lat/lng, radius_meters, bearing_deg)
    plan_res = await patched_server.server.call_tool(
        "plan_trip",
        {"origin": "Uus-Sadama", "destination": "Vaike-Oismae", "max_transfers": 1, "include_realtime": True},
    )
    assert plan_res.structured_content is not None
    plan_payload = plan_res.structured_content.get("result", plan_res.structured_content)
    assert len(plan_payload["options"][0]["legs"][0]["path"]) >= 2
    assert isinstance(plan_payload["origin"].get("lat"), float)
    assert isinstance(plan_payload["destination"].get("lat"), float)

    geo_res = await patched_server.server.call_tool(
        "geocode_address",
        {"query": "Telliskivi 60a", "nearby_stops_radius_m": 750},
    )
    geo_payload = geo_res.structured_content.get("result", geo_res.structured_content)
    assert geo_payload["radius_meters"] == 750
    assert geo_payload["nearby_stops_radius_m"] == 750

    dep_res = await patched_server.server.call_tool("get_departures", {"stop": "Viru", "route_filter": "8"})
    dep_payload = dep_res.structured_content.get("result", dep_res.structured_content)
    assert dep_payload["_ui_query"]["tool"] == "get_departures"
    assert "vehicle_bearing_deg" in dep_payload["departures"][0]

    veh_res = await patched_server.server.call_tool("get_vehicle_locations", {"route_num": "8"})
    veh_payload = veh_res.structured_content.get("result", veh_res.structured_content)
    assert veh_payload["_ui_query"]["tool"] == "get_vehicle_locations"

    route_res = await patched_server.server.call_tool("get_route_details", {"route_num": "8"})
    route_payload = route_res.structured_content.get("result", route_res.structured_content)
    assert route_payload["_ui_query"]["tool"] == "get_route_details"
    ab = [d for d in route_payload["directions"] if d["direction_id"] == "a-b"][0]
    assert "bearing_deg" in ab["active_vehicles"][0]

    near_res = await patched_server.server.call_tool("get_nearby_stops", {"lat": 59.437, "lng": 24.7535})
    assert near_res.structured_content is not None

    # 5) Kontrolli TLNTRANSPORT_MAP_APP_HTML valideerimist (mitte-.html fail keelatakse)
    monkeypatch.setenv("TLNTRANSPORT_MAP_APP_HTML", "/etc/passwd")
    with pytest.raises(ValueError, match="\\.html"):
        await patched_server.get_map_app_html()
    monkeypatch.delenv("TLNTRANSPORT_MAP_APP_HTML")

    # 6) Veendu, et ühtegi /map veebi-otspunkti EI OLE lisatud
    app = patched_server.server.streamable_http_app(streamable_http_path="/mcp")
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/map" not in paths

