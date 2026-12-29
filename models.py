from __future__ import annotations

from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field

__version__ = "0.2.0"


class TransportType(str, Enum):
    BUS = "bus"
    TRAM = "tram"
    TROLLEY = "trolley"
    NIGHT_BUS = "night_bus"
    REGIONAL_BUS = "regional_bus"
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
            "regionalbus": cls.REGIONAL_BUS,
            "regional_bus": cls.REGIONAL_BUS,
            "commercialbus": cls.REGIONAL_BUS,
            "800": cls.TROLLEY,
            "900": cls.TRAM,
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
    vehicle_distance_m: Optional[int] = Field(None, description="Läheneva sõiduki kaugus peatusest meetrites (mööda marsruuti või linnulennult)")
    vehicle_route_distance_m: Optional[int] = Field(None, description="Kaugus peatuseni mööda peatuste ahelat meetrites")
    vehicle_stops_away: Optional[int] = Field(None, description="Mitme peatuse kaugusel sõiduk hetkel on")
    vehicle_current_stop: Optional[str] = Field(None, description="Peatus, mille juures sõiduk hetkel asub")
    vehicle_next_stop: Optional[str] = Field(None, description="Järgmine peatus sõiduki marsruudil")
    vehicle_lat: Optional[float] = Field(None, description="Läheneva sõiduki hetke laiuskraad")
    vehicle_lng: Optional[float] = Field(None, description="Läheneva sõiduki hetke pikkuskraad")
    vehicle_bearing_deg: Optional[int] = Field(None, description="Läheneva sõiduki sõidusuund kraadides (0-360)")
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
    current_stop_name: Optional[str] = Field(None, description="Lähim peatus marsruudil, mille juures sõiduk hetkel on")
    next_stop_name: Optional[str] = Field(None, description="Järgmine peatus marsruudil")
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


class GeocodedAddress(BaseModel):
    address: str = Field(..., description="Inimloetav täisaadress")
    short_address: str = Field(..., description="Lühike aadress või objekti nimi")
    lat: float = Field(..., description="Laiuskraad (WGS84)")
    lng: float = Field(..., description="Pikkuskraad (WGS84)")
    municipality: Optional[str] = Field(None, description="Omavalitsus, nt Tallinn")
    district: Optional[str] = Field(None, description="Linnaosa või asula")
    county: Optional[str] = Field(None, description="Maakond")
    map_url: str = Field("", description="Google Maps link asukohale")


class ScheduledDeparture(BaseModel):
    route_num: str = Field(..., description="Liini number")
    transport_type: TransportType
    destination: str = Field(..., description="Sihtkoht (headsign)")
    departure_time: str = Field(..., description="Väljumise kellaaeg HH:MM (üle kesköö võib olla nt 24:15)")
    departure_seconds: int = Field(..., description="Väljumise aeg sekundites päeva algusest")
    stop_id: str = Field(..., description="Peatuse kood, nt '19001-1'")
    stop_name: str = Field(..., description="Peatuse nimi")
    wheelchair_accessible: bool = Field(False, description="Madalapõhjaline / ligipääsetav")
