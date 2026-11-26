from __future__ import annotations

import pytest

from tlntransport.models import TransportType, VehicleLocation
from tlntransport.store import (
    TransportStore,
    calculate_bearing,
    haversine_distance,
    normalize_text,
)

SAMPLE_STOPS_CSV = """ID;SiriID;Lat;Lng;Stops;Name;Info;Street;Area;City
10001-1;101;5943700;2475350;10001-2;Viru;;Pärnu mnt;Kesklinn;Tallinn
10001-2;102;5943720;2475390;10001-1;;;;;
10002-1;103;5943950;2475950;;Hobujaama;;Narva mnt;Kesklinn;Tallinn
10003-1;104;5944200;2476800;;Pronksi;;Narva mnt;Kesklinn;Tallinn
10004-1;105;5944500;2477800;;Uus-Sadama;;Narva mnt;Kesklinn;Tallinn
10005-1;106;5941200;2465500;;Väike-Õismäe;;Õismäe tee;Haabersti;Tallinn
10006-1;107;5942100;2479500;;Ülemiste jaam;;Suur-Sõjamäe;Lasnamäe;Tallinn
10007-1;108;5943370;2474450;;Vabaduse väljak;;Estonia pst;Kesklinn;Tallinn
"""

SAMPLE_ROUTES_CSV = """RouteNum;Authority;City;Transport;Operator;ValidityPeriods;SpecialDates;RouteTag;RouteType;Commercial;RouteName;Weekdays;Streets;RouteStops
8;Tallinna TA;Tallinn;bus;TLT;;;a-b;a-b;;Viru - Uus-Sadama;;;10001-1,10002-1,10003-1,10004-1
;;;bus;TLT;;;b-a;b-a;;Uus-Sadama - Viru;;;10004-1,10003-1,10002-1,10001-1
320,+25,+25,24;;Tallinn;trol;TLT;;;;;;;;;
3;Tallinna TA;Tallinn;bus;TLT;;;a-b;a-b;;Viru - Väike-Õismäe;;;10001-2,10007-1,10005-1
3;Tallinna TA;Tallinn;tram;TLT;;;a-b;a-b;;Viru - Ülemiste jaam;;;10001-1,10002-1,10006-1
3;Tallinna TA;Tallinn;trol;TLT;;;a-b;a-b;;Hobujaama - Vabaduse väljak;;;10002-1,10007-1
"""


def _build_store() -> TransportStore:
    s = TransportStore()
    s.stops_by_id, s.stops_by_siri_id, s.stops_list = s._parse_stops(SAMPLE_STOPS_CSV)
    (
        s.routes_by_key,
        s.routes_by_num,
        s.routes_list,
        s.stop_to_routes,
    ) = s._parse_routes(SAMPLE_ROUTES_CSV)
    s._link_stops_and_routes(s.stops_by_id, s.stop_to_routes)
    s._stop_search_index = s._build_stop_search_index(s.stops_list)
    s._initialized = True
    return s


def test_normalize_text_estonian_diacritics():
    assert normalize_text("Väike-Õismäe") == "vaike oismae"
    assert normalize_text("Ülemiste jaam") == "ulemiste jaam"
    assert normalize_text("Vabaduse väljak") == "vabaduse valjak"
    assert normalize_text("Šnelli / Žürii") == "snelli zurii"


def test_parse_stops_inheritance_reset_and_coord_sanity():
    csv_with_bad = SAMPLE_STOPS_CSV + "BAD-1;999;0;0;;Vigane;;Tänav;Linnaosa;Tallinn\n"
    s = TransportStore()
    by_id, _, _ = s._parse_stops(csv_with_bad)
    assert "BAD-1" not in by_id
    assert by_id["10001-1"].name == "Viru"
    assert by_id["10001-2"].name == "Viru"
    assert by_id["10001-2"].street == "Pärnu mnt"
    assert by_id["10002-1"].street == "Narva mnt"


def test_search_stops_without_diacritics_and_by_area():
    s = _build_store()
    assert [x.name for x in s.search_stops("Oismae")] == ["Väike-Õismäe"]
    assert [x.name for x in s.search_stops("Ulemiste")] == ["Ülemiste jaam"]
    assert [x.name for x in s.search_stops("vabaduse valjak")] == ["Vabaduse väljak"]
    assert any(x.name == "Väike-Õismäe" for x in s.search_stops("Haabersti"))
    # Negatiivne limit piiratakse turvaliselt 1-ni (ei tohi tagastada [:-1])
    assert len(s.search_stops("", limit=-1)) == 1


def test_route_collision_protection_bus_tram_trolley():
    s = _build_store()
    bus3 = s.get_route("3", TransportType.BUS)
    tram3 = s.get_route("3", TransportType.TRAM)
    trol3 = s.get_route("3", TransportType.TROLLEY)
    assert bus3 is not None and bus3.transport_type == TransportType.BUS
    assert tram3 is not None and tram3.route_num == "T3" and tram3.transport_type == TransportType.TRAM
    assert trol3 is not None and trol3.transport_type == TransportType.TROLLEY
    assert all("," not in r.route_num for r in s.routes_list)


def test_matching_v21_bus_never_matches_trolley_and_rejects_passed_at_stop_2():
    s = _build_store()
    # 1) Troll 3 ei tohi sobituda buss nr 3 väljumisele!
    stop_vabaduse = s.stops_by_id["10007-1"]
    trol_v = VehicleLocation(
        transport_type=TransportType.TROLLEY,
        route_num="3",
        lat=s.stops_by_id["10002-1"].lat,
        lng=s.stops_by_id["10002-1"].lng,
        speed_kmh=25,
        bearing_deg=230,
        vehicle_number="T300",
        destination="Vabaduse väljak",
    )
    dep_bus3 = {
        "lat": stop_vabaduse.lat,
        "lng": stop_vabaduse.lng,
        "route_num": "3",
        "transport_type": TransportType.BUS,
        "destination": "Väike-Õismäe",
        "stop_id": stop_vabaduse.id,
        "remaining_seconds": 120,
    }
    best_v, _, conf, _, _ = s.find_matching_vehicle(dep_bus3, [trol_v], set())
    assert best_v is None and conf == "none"

    # 2) Peatuses 2 (Pronksi, stop_idx=2) möödasõitnud buss (Uus-Sadama, stop_idx=3) ei tohi turnaroundiga läbi pääseda!
    target_stop = s.stops_by_id["10003-1"]
    passed_stop = s.stops_by_id["10004-1"]
    v_passed_close = VehicleLocation(
        transport_type=TransportType.BUS,
        route_num="8",
        lat=passed_stop.lat,
        lng=passed_stop.lng,
        speed_kmh=30,
        bearing_deg=60,
        vehicle_number="8888",
        destination="Uus-Sadama",
    )
    dep_pronksi = {
        "lat": target_stop.lat,
        "lng": target_stop.lng,
        "route_num": "8",
        "transport_type": TransportType.BUS,
        "destination": "Uus-Sadama",
        "stop_id": target_stop.id,
        "remaining_seconds": 180,
    }
    best_v2, _, conf2, _, _ = s.find_matching_vehicle(dep_pronksi, [v_passed_close], set())
    assert best_v2 is None and conf2 == "none"


def test_matching_v21_approaching_vs_passed_and_stops_away():
    s = _build_store()
    target_stop = s.stops_by_id["10003-1"]
    prev_stop = s.stops_by_id["10001-1"]
    passed_stop = s.stops_by_id["10004-1"]

    bearing_towards = int(calculate_bearing(prev_stop.lat, prev_stop.lng, target_stop.lat, target_stop.lng))
    bearing_away = (bearing_towards + 180) % 360

    v_approaching = VehicleLocation(
        transport_type=TransportType.BUS,
        route_num="8",
        lat=prev_stop.lat,
        lng=prev_stop.lng,
        speed_kmh=30,
        bearing_deg=bearing_towards,
        vehicle_number="1111",
        destination="Uus-Sadama",
    )
    v_passed = VehicleLocation(
        transport_type=TransportType.BUS,
        route_num="8",
        lat=passed_stop.lat,
        lng=passed_stop.lng,
        speed_kmh=30,
        bearing_deg=bearing_away,
        vehicle_number="2222",
        destination="Uus-Sadama",
    )

    dep = {
        "lat": target_stop.lat,
        "lng": target_stop.lng,
        "route_num": "8",
        "transport_type": TransportType.BUS,
        "destination": "Uus-Sadama",
        "stop_id": target_stop.id,
        "remaining_seconds": 180,
    }

    best_v, status, conf, dist, extra = s.find_matching_vehicle(
        dep=dep,
        active_vehicles=[v_passed, v_approaching],
        used_vehicles=set(),
    )
    assert best_v is not None
    assert best_v.vehicle_number == "1111"
    assert status == "läheneb"
    assert conf in ("high", "medium")
    assert extra["stops_away"] == 2
    assert extra["current_stop"] == "Viru"
    assert extra["next_stop"] == "Hobujaama"
    assert extra["route_distance_m"] is not None and extra["route_distance_m"] > 0


def test_matching_v21_turnaround_at_start_stop():
    s = _build_store()
    start_stop = s.stops_by_id["10001-1"]
    v_waiting = VehicleLocation(
        transport_type=TransportType.BUS,
        route_num="8",
        lat=start_stop.lat + 0.001,
        lng=start_stop.lng,
        speed_kmh=0,
        bearing_deg=180,
        vehicle_number="3333",
        destination="Uus-Sadama",
    )
    dep = {
        "lat": start_stop.lat,
        "lng": start_stop.lng,
        "route_num": "8",
        "transport_type": TransportType.BUS,
        "destination": "Uus-Sadama",
        "stop_id": start_stop.id,
        "remaining_seconds": 240,
    }
    best_v, status, conf, _, _ = s.find_matching_vehicle(dep, [v_waiting], set())
    assert best_v is not None
    assert best_v.vehicle_number == "3333"
    assert status == "lõpp-peatuses ootel"
    assert conf in ("high", "medium")


def test_plan_trip_optimizes_walking_stop_and_one_transfer():
    s = _build_store()
    # Kui lähtepunktist on Hobujaama 50m kaugusel ja Viru 550m kaugusel, peab leg 1 valima Hobujaama, mitte f_positions[0] (Viru)!
    far_viru = s.stops_by_id["10001-1"].model_copy(update={"distance_m": 550})
    near_hobu = s.stops_by_id["10002-1"].model_copy(update={"distance_m": 50})
    opts = s.plan_trip_candidates(
        from_stops=[far_viru, near_hobu],
        to_stops=[s.stops_by_id["10004-1"]],
        max_transfers=0,
    )
    assert opts[0]["legs"][0]["from_stop_id"] == "10002-1"

    # 1 ümberistumine: Uus-Sadama (10004-1) -> Väike-Õismäe (10005-1)
    transfer = s.plan_trip_candidates(
        from_stops=[s.stops_by_id["10004-1"]],
        to_stops=[s.stops_by_id["10005-1"]],
        max_transfers=1,
    )
    assert transfer
    assert transfer[0]["transfers"] == 1
    assert transfer[0]["legs"][0]["route_num"] == "8"
    assert transfer[0]["legs"][1]["route_num"] == "3"
    assert transfer[0]["transfer_stop_name"] == "Viru"


def test_search_stops_prioritizes_active_stops_over_empty_platforms():
    csv_extra = SAMPLE_STOPS_CSV + "99999-1;;5942000;2479000;;Viru;;Pärnu mnt;Kesklinn;Tallinn\n"
    s = TransportStore()
    s.stops_by_id, s.stops_by_siri_id, s.stops_list = s._parse_stops(csv_extra)
    s.routes_by_key, s.routes_by_num, s.routes_list, s.stop_to_routes = s._parse_routes(SAMPLE_ROUTES_CSV)
    s._link_stops_and_routes(s.stops_by_id, s.stop_to_routes)
    s._stop_search_index = s._build_stop_search_index(s.stops_list)

    found = s.search_stops("Viru", limit=5)
    assert len(found) == 3
    assert found[-1].id == "99999-1"
    assert all(st.routes for st in found[:2])


def test_haversine_symmetry_and_zero():
    assert haversine_distance(59.437, 24.753, 59.437, 24.753) == pytest.approx(0.0, abs=1e-6)
    d1 = haversine_distance(59.437, 24.753, 59.442, 24.768)
    d2 = haversine_distance(59.442, 24.768, 59.437, 24.753)
    assert d1 == pytest.approx(d2, rel=1e-6)
