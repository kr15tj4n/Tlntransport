from __future__ import annotations

from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field


class TransportType(str, Enum):
    BUS = "bus"
    TRAM = "tram"
    TROLLEY = "trolley"
    NIGHT_BUS = "night_bus"
    UNKNOWN = "unknown"

    @classmethod
    def from_code(cls, code: str | int | "TransportType") -> "TransportType":
        if isinstance(code, cls):
            return code
        code_str = str(code).strip()
        mapping = {
            "1": cls.TROLLEY,
            "2": cls.BUS,
            "3": cls.TRAM,
            "7": cls.NIGHT_BUS,
            "trol": cls.TROLLEY,
            "bus": cls.BUS,
            "tram": cls.TRAM,
            "trolley": cls.TROLLEY,
            "night_bus": cls.NIGHT_BUS,
        }
        return mapping.get(code_str.lower(), cls.UNKNOWN)


class Stop(BaseModel):
    id: str = Field(..., description="Peatuse unikaalne kood, nt '19001-1'")
    siri_id: Optional[int] = Field(None, description="SIRI reaalajas päringu ID, nt 1579")
    name: str = Field(..., description="Peatuse nimi, nt 'Oblika tee'")
    lat: float = Field(..., description="Laiuskraad (WGS84)")
    lng: float = Field(..., description="Pikkuskraad (WGS84)")
    street: Optional[str] = Field(None, description="Tänav, mille ääres peatus asub")
    area: Optional[str] = Field(None, description="Linnaosa või asula")
    city: Optional[str] = Field(None, description="Linn või omavalitsus")
    neighbour_stops: List[str] = Field(default_factory=list, description="Naaberplatvormide ID-d")
    routes: List[str] = Field(default_factory=list, description="Peatust läbivate liinide numbrid")
    distance_m: Optional[int] = Field(None, description="Kaugus meetrites (kui päritud koordinaatide suhtes)")
    map_url: str = Field("", description="Google Maps link peatuse asukohale")


class Departure(BaseModel):
    transport_type: TransportType
    route_num: str = Field(..., description="Liini number, nt '8', '8A', '48'")
    destination: str = Field(..., description="Bussi sihtkoht, nt 'Väike-Õismäe'")
    expected_time: str = Field(..., description="Oodatav saabumise kellaaeg 'HH:MM'")
    schedule_time: str = Field(..., description="Plaaniline saabumise kellaaeg 'HH:MM'")
    remaining_minutes: int = Field(..., description="Minutid saabumiseni (0 = 'Nüüd')")
    remaining_seconds: int = Field(..., description="Sekundid saabumiseni")
    delay_seconds: int = Field(..., description="Hälve sekundites: positiivne = hilineb, negatiivne = ettejõudnud")
    delay_text: str = Field(..., description="Inimloetav hälve, nt 'Graafikus', '+2 min', '-1 min'")
    low_floor: bool = Field(False, description="Madalapõhjaline sõiduk / ratastooliga ligipääsetav")
    stop_name: Optional[str] = Field(None, description="Peatuse nimi, kus väljumine toimub")
    stop_id: Optional[str] = Field(None, description="Peatuse kood, nt '19001-1'")
    siri_id: Optional[int] = Field(None, description="Peatuse SIRI ID, nt 1579")
    lat: Optional[float] = Field(None, description="Peatuse laiuskraad")
    lng: Optional[float] = Field(None, description="Peatuse pikkuskraad")
    stop_map_url: Optional[str] = Field(None, description="Google Maps link peatusele")
    vehicle_number: Optional[str] = Field(None, description="Läheneva sõiduki garaažinumber")
    vehicle_distance_m: Optional[int] = Field(None, description="Läheneva sõiduki kaugus peatusest meetrites")
    vehicle_lat: Optional[float] = Field(None, description="Läheneva sõiduki hetke laiuskraad")
    vehicle_lng: Optional[float] = Field(None, description="Läheneva sõiduki hetke pikkuskraad")
    map_url: Optional[str] = Field(None, description="Google Maps link bussi/sõiduki reaalajas asukohale")
    vehicle_status: Optional[str] = Field(None, description="Sõiduki hetkestaatus: 'läheneb', 'teel', 'peatuses', 'lõpp-peatuses ootel', 'tuvastamata'")
    vehicle_match_confidence: Optional[str] = Field(None, description="Sobituse usaldusväärsus: 'high', 'medium', 'low', 'none'")



class VehicleLocation(BaseModel):
    transport_type: TransportType
    route_num: str = Field(..., description="Liini number, nt '8', 'T6', '48'")
    lat: float = Field(..., description="Laiuskraad")
    lng: float = Field(..., description="Pikkuskraad")
    speed_kmh: Optional[int] = Field(None, description="Sõiduki hetkekiirus km/h")
    bearing_deg: Optional[int] = Field(None, description="Sõidusuund kraadides (0-360)")
    vehicle_number: str = Field(..., description="Sõiduki garaažinumber")
    low_floor: bool = Field(False, description="Madalapõhjalisus")
    destination: str = Field(..., description="Sõiduki sihtkoht")
    trip_id: Optional[str] = Field(None, description="Reisi ID")
    distance_m: Optional[int] = Field(None, description="Kaugus otsingupunktist meetrites")
    map_url: str = Field("", description="Otsene kaardilink bussi asukohale (Google Maps)")



class RouteDirection(BaseModel):
    direction_id: str = Field(..., description="Suuna kood, nt 'a-b' või 'b-a'")
    name: str = Field(..., description="Suuna nimetus, nt 'Äigrumäe - Balti jaam - Väike-Õismäe'")
    stops: List[str] = Field(default_factory=list, description="Peatuste ID-de järjestus")


class Route(BaseModel):
    route_num: str = Field(..., description="Liini number, nt '8', 'T6'")
    transport_type: TransportType
    authority: Optional[str] = None
    operator: Optional[str] = None
    directions: List[RouteDirection] = Field(default_factory=list)
