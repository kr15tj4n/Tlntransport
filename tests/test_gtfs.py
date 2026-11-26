from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import pytest

from tlntransport.gtfs import (
    GtfsScheduleStore,
    format_gtfs_seconds,
    parse_gtfs_time_to_seconds,
)


def _make_sample_gtfs_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "routes.txt",
            (
                "route_id,route_short_name,route_long_name,route_type\n"
                "r_bus_8,8,Viru - Äigrumäe,3\n"
                "r_tram_4,T4,Tondi - Lennujaam,900\n"
                "r_rail_1,R1,Tallinn - Keila,2\n"
            ),
        )
        zf.writestr(
            "stops.txt",
            (
                "stop_id,stop_code,stop_name,thoreb_id\n"
                "s1,10001-1,Viru,101\n"
                "s2,10002-1,Hobujaama,103\n"
                "s3,10003-1,Pronksi,104\n"
            ),
        )
        zf.writestr(
            "calendar.txt",
            (
                "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                "wk,1,1,1,1,1,0,0,20260101,20261231\n"
                "sun,0,0,0,0,0,0,1,20260101,20261231\n"
            ),
        )
        zf.writestr(
            "calendar_dates.txt",
            (
                "service_id,date,exception_type\n"
                "wk,20260224,2\n"
                "sun,20260224,1\n"
            ),
        )
        zf.writestr(
            "trips.txt",
            (
                "route_id,service_id,trip_id,trip_headsign,direction_id,wheelchair_accessible\n"
                "r_bus_8,wk,t1,Äigrumäe,0,1\n"
                "r_bus_8,wk,t2,Äigrumäe,0,1\n"
                "r_bus_8,sun,t3,Äigrumäe,0,1\n"
                "r_tram_4,wk,t4,Lennujaam,0,1\n"
                "r_rail_1,wk,t_rail,Keila,0,1\n"
            ),
        )
        zf.writestr(
            "stop_times.txt",
            (
                "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                "t1,05:30:00,05:30:00,s1,1\n"
                "t1,05:33:00,05:33:00,s2,2\n"
                "t1,05:38:00,05:38:00,s3,3\n"
                "t2,24:15:00,24:15:00,s1,1\n"
                "t3,08:00:00,08:00:00,s1,1\n"
                "t4,06:10:00,06:10:00,s1,1\n"
                "t_rail,07:00:00,07:00:00,s1,1\n"
            ),
        )
    return buf.getvalue()


def test_gtfs_time_parsing_strict_bounds():
    assert parse_gtfs_time_to_seconds("05:30:00") == 19800
    assert parse_gtfs_time_to_seconds("24:15:00") == 87300
    assert format_gtfs_seconds(87300) == "24:15"
    assert parse_gtfs_time_to_seconds("invalid") is None
    assert parse_gtfs_time_to_seconds("12") is None
    assert parse_gtfs_time_to_seconds("12:00:00:00") is None
    assert parse_gtfs_time_to_seconds("99:00") is None


def test_gtfs_build_excludes_rail_and_handles_holidays(tmp_path: Path):
    db_file = tmp_path / "test_gtfs.sqlite"
    gs = GtfsScheduleStore(db_path=db_file)
    gs.build_from_zip_bytes(_make_sample_gtfs_zip())
    gs._initialized = True

    mon = gs.query_schedule_sync(
        stop_codes=["10001-1"],
        target_date=date(2026, 2, 23),
        from_seconds=0,
        limit=20,
    )
    route_nums = [d["route_num"] for d in mon["departures"]]
    assert "R1" not in route_nums
    assert route_nums == ["8", "T4", "8"]
    assert mon["first_departure"]["departure_time"] == "05:30"
    assert mon["last_departure"]["departure_time"] == "24:15"

    # Riigipüha teisipäev (2026-02-24): kehtib pühapäevagraafik (08:00) + esmaspäeva öine 24:15 (= 00:15)!
    hol = gs.query_schedule_sync(
        stop_codes=["10001-1"],
        target_date=date(2026, 2, 24),
        from_seconds=0,
        limit=20,
    )
    assert hol["total_day_departures"] == 1
    assert [d["departure_time"] for d in hol["departures"]] == ["00:15", "08:00"]


@pytest.mark.asyncio
async def test_gtfs_batch_segment_lookup_maps_regional_bus(tmp_path: Path):
    db_file = tmp_path / "test_gtfs_batch.sqlite"
    gs = GtfsScheduleStore(db_path=db_file)
    gs.build_from_zip_bytes(_make_sample_gtfs_zip())
    gs._initialized = True

    keys = [
        ("8", "bus", "10001-1", "10003-1"),
        ("8", "regional_bus", "10001-1", "10003-1"),
    ]
    res = await gs.get_segment_travel_minutes_batch(keys)
    assert res[keys[0]] == 8
    assert res[keys[1]] == 8
