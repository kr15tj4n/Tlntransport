from __future__ import annotations

from pathlib import Path

import pytest

from tlntransport.api import (
    TallinnApiClient,
    calculate_delay_text,
    format_seconds_to_time,
)
from tlntransport.models import TransportType


def test_format_seconds_and_midnight_rollover():
    assert format_seconds_to_time(0) == "00:00"
    assert format_seconds_to_time(86400 + 900) == "00:15"
    assert calculate_delay_text(60 - 86340) == "+2 min"
    assert calculate_delay_text(86340 - 60) == "-2 min"
    assert calculate_delay_text(30) == "Graafikus"
    assert calculate_delay_text(-40) == "Graafikus"


def test_parse_siri_departures_text():
    client = TallinnApiClient()
    raw = (
        "Transport,RouteNum,ExpectedTimeInSeconds,ScheduleTimeInSeconds,Destination,Remaining,LowFloor\n"
        "stop,1579,1700000000\n"
        "bus,8,34272,34200,Väike-Õismäe,125,Z\n"
        "tram,3,34500,34500,Kadriorg,350,Z\n"
        "bad,line\n"
    )
    deps = client.parse_siri_departures_text(raw)
    assert len(deps) == 2
    assert deps[0].route_num == "8"
    assert deps[0].transport_type == TransportType.BUS
    assert deps[0].delay_text == "+1 min"
    assert deps[0].low_floor is True
    assert deps[1].route_num == "T3"
    assert deps[1].transport_type == TransportType.TRAM
    assert deps[1].delay_text == "Graafikus"


def test_parse_gps_vehicles_filters_invalid_coords_and_bearing_speed():
    client = TallinnApiClient()
    raw = (
        "2,8,24753500,59437000,35,90,1234,Z,trip1,Väike-Õismäe\n"
        "3,4,24760000,59438000,-5,999.0,510,Z,trip2,Lennujaam\n"
        "2,10,0,0,0,0,9999,Z,trip3,Vigane\n"
    )
    vehicles = client.parse_gps_vehicles_text(raw)
    assert len(vehicles) == 2
    assert vehicles[0].route_num == "8"
    assert vehicles[0].bearing_deg == 90
    assert vehicles[0].speed_kmh == 35
    assert vehicles[1].route_num == "T4"
    assert vehicles[1].transport_type == TransportType.TRAM
    assert vehicles[1].bearing_deg is None
    assert vehicles[1].speed_kmh is None


def test_parse_inads_prioritizes_tallinn_over_other_counties():
    payload = {
        "addresses": [
            {
                "ipikkaadress": "Keskuse tn, Hulja alevik, Kadrina vald, Lääne-Viru maakond",
                "aadresstekst": "Keskuse tn",
                "omavalitsus": "Kadrina vald",
                "maakond": "Lääne-Viru maakond",
                "asustusyksus": "Hulja alevik",
                "viitepunkt_b": "59.36000",
                "viitepunkt_l": "26.20000",
            },
            {
                "ipikkaadress": "Telliskivi tn 60a, Põhja-Tallinna linnaosa, Tallinn, Harju maakond",
                "aadresstekst": "Telliskivi tn 60a",
                "omavalitsus": "Tallinn",
                "maakond": "Harju maakond",
                "asustusyksus": "Põhja-Tallinna linnaosa",
                "viitepunkt_b": "59.438579",
                "viitepunkt_l": "24.727791",
            },
        ]
    }
    res = TallinnApiClient.parse_inads_response(payload, prefer_tallinn=True, limit=5)
    assert len(res) == 2
    assert res[0].municipality == "Tallinn"
    assert res[0].short_address == "Telliskivi tn 60a"


@pytest.mark.asyncio
async def test_siri_cache_prevents_duplicate_http_calls(monkeypatch):
    client = TallinnApiClient(siri_cache_ttl=10.0)
    calls = 0

    class DummyResp:
        text = "header\nmeta\nbus,8,34200,34200,Viru,120,Z\n"

        def raise_for_status(self):
            pass

    class DummyHttp:
        async def get(self, url, **kwargs):
            nonlocal calls
            calls += 1
            return DummyResp()

    async def fake_get_client():
        return DummyHttp()

    monkeypatch.setattr(client, "get_client", fake_get_client)

    d1 = await client.fetch_departures(1579)
    d2 = await client.fetch_departures(1579)
    assert calls == 1
    assert len(d1) == 1 and len(d2) == 1
    await client.fetch_departures(1579, force_refresh=True)
    assert calls == 2


@pytest.mark.asyncio
async def test_disk_cache_etag_304_and_network_fallback(tmp_path: Path, monkeypatch):
    client = TallinnApiClient(cache_dir=tmp_path)
    mode = "ok"

    class DummyResp:
        def __init__(self, status_code: int, content: bytes, headers: dict):
            self.status_code = status_code
            self.content = content
            self.headers = headers

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError("HTTP error")

    class DummyHttp:
        async def get(self, url, headers=None, timeout=None):
            if mode == "ok":
                return DummyResp(200, b"payload-v1", {"etag": '"v1"'})
            if mode == "304":
                assert headers and headers.get("If-None-Match") == '"v1"'
                return DummyResp(304, b"", {})
            raise RuntimeError("Network down")

    async def fake_get_client():
        return DummyHttp()

    monkeypatch.setattr(client, "get_client", fake_get_client)

    data1, changed1 = await client._fetch_cached_bytes("https://example.test/data", "test.bin")
    assert data1 == b"payload-v1" and changed1 is True

    mode = "304"
    data2, changed2 = await client._fetch_cached_bytes("https://example.test/data", "test.bin")
    assert data2 == b"payload-v1" and changed2 is False

    mode = "fail"
    data3, changed3 = await client._fetch_cached_bytes("https://example.test/data", "test.bin")
    assert data3 == b"payload-v1" and changed3 is False


@pytest.mark.asyncio
async def test_inads_raekoja_plats_appends_tallinn_and_does_not_cache_errors(monkeypatch):
    client = TallinnApiClient()
    queried_addrs = []
    fail_mode = True

    class DummyResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class DummyHttp:
        async def get(self, url, params=None, **kwargs):
            queried_addrs.append(params["address"])
            if fail_mode:
                return DummyResp(503, {})
            return DummyResp(
                200,
                {
                    "addresses": [
                        {
                            "ipikkaadress": "Raekoja plats, Tallinn",
                            "aadresstekst": "Raekoja plats",
                            "omavalitsus": "Tallinn",
                            "maakond": "Harju maakond",
                            "viitepunkt_b": "59.4372",
                            "viitepunkt_l": "24.7453",
                        }
                    ]
                },
            )

    async def fake_get_client():
        return DummyHttp()

    monkeypatch.setattr(client, "get_client", fake_get_client)

    # Ajutine 503 viga ei tohi 1 tunniks tühja tulemust puhverdada
    r_fail = await client.geocode_address("Raekoja plats")
    assert r_fail == []
    assert queried_addrs[0] == "Raekoja plats, Tallinn"  # "rae" ei tohi sobituda sõnaga "Raekoja"!

    fail_mode = False
    r_ok = await client.geocode_address("Raekoja plats")
    assert len(r_ok) == 1
    assert r_ok[0].short_address == "Raekoja plats"


@pytest.mark.asyncio
async def test_gps_primary_html_error_triggers_fallback(monkeypatch):
    client = TallinnApiClient()

    class DummyResp:
        def __init__(self, text: str):
            self.status_code = 200
            self.text = text

        def raise_for_status(self):
            pass

    class DummyHttp:
        async def get(self, url, **kwargs):
            if "readfile.php" in url:
                return DummyResp("<html>502 Bad Gateway</html>")
            return DummyResp("2,8,24753500,59437000,30,90,1234,Z,t1,Viru")

    async def fake_get_client():
        return DummyHttp()

    monkeypatch.setattr(client, "get_client", fake_get_client)
    raw = await client.fetch_gps_raw()
    assert raw.startswith("2,8,")
