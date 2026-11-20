# AGENTS.md — tlntransport Arhitektuur & Tehniline Spetsifikatsioon

> **Märkus AI agentidele**: See dokument on keskne tõeallikas projekti tehnilise arhitektuuri, andmemudelite, tööriistade ja koodibaasi taastamise kohta. Järgi süsteemi täiendamisel või taastamisel siin kirjeldatud reegleid.
> - **Git piirang**: Ära KUNAGI tee ise git commiti ega pushi! Muudatused jäetakse töökataloogi kasutajale ülevaatamiseks ja committimiseks.

---

## 1. Projekti Eesmärk ja Arhitektuuripõhimõtted

- **Põhieesmärk**: Pakkuda tehisintellekti mudelitele reaalajas Model Context Protocol (MCP) liidest Tallinna ja Harjumaa ühistranspordisüsteemile (peatused, marsruudid, SIRI reaalajas väljumisajad, graafikuhälbed, sõidukite GPS-laevastik ja kaardilingid).
- **Arhitektuuripõhimõtted**:
  - **Mitteblokeeriv asünkroonsus**: Kõik võrgupäringud tehakse `httpx.AsyncClient` abil koos ajalõppude ja veakäsitlusega. Serveri sulgumisel vabastatakse ressursid puhtalt (`shutdown` sündmus).
  - **Mälupõhine indekseerimine ja vahemälu**: Staatilised andmed (`stops.txt` ja `routes.txt`) laaditakse mällu ning värskendatakse 24h järel. Eraldatud lukud (`_static_lock` ja `_gps_lock`) tagavad, et staatiliste andmete uuendamine ei blokeeri GPS-i päringuid. Uuendamisel rakendatakse aatomilist olekuasendust.
  - **Intelligentne sõidukite sidumine (Matching V2)**: Kuna SIRI ei edasta sõiduki garaažinumbrit, seob `find_matching_vehicle` väljumisega reaalselt läheneva bussi, kontrollides:
    1. *Marsruudi peatuste järjestust* (`stop_idx` vs `v_stop_idx`) — peatusest juba möödasõitnud busse ei seota kunagi.
    2. *Liikumissuunda ja vektorit* (`calculate_bearing`) — tuvastab peatusest eemalduva bussi (nurk > 105°).
    3. *Füüsikalist aja/vahemaa suhet* — välistab võimatud kiirushüpped.
    4. *Lõpp-peatuse pööramist (Turnaround)* — tuvastab algpeatuses eelmist ringi lõpetava või uut reisi alustava bussi (`vehicle_status = 'lõpp-peatuses ootel'`).
    5. *Läbipaistvust (Fallback)* — kui usaldusväärset lähenevat bussi ei leita, tagastatakse `map_url = None` ja `vehicle_match_confidence = 'none'`, mitte ei kleebita suvalist vale suuna bussi.
  - **Trammiliinide kollisioonikaitse**: Trammiliinid prefiksitakse sisemiselt sümboliga `T` (nt `T1`, `T3`), vältides kokkupõrkeid samanimeliste bussiliinidega ja toetades loomulikke päringuid (nt `tramm 3` või `3`).
  - **Paralleelsus ja kiirus**: Mitme platvormiga peatuste SIRI väljumised ja GPS-seisund päritakse paralleelselt (`asyncio.gather`).
  - **Tüübikindlus ja optimeeritud seerialiseerimine**: Domeenimudelid valideeritakse Pydanticuga; kollektsioonid tagastatakse ühe struktureeritud sõnastikuna (`Dict[str, Any]`), tagades veebiklientide ühilduvuse.
  - **Standardne MCP 2.x protokoll**: Kasutusel on ametlik `mcp.server.mcpserver.MCPServer` Streamable HTTP režiimis (ainult veebiteenus, sobib otse pilve).

---

## 2. Tehnoloogiapinu

| Komponent | Tehnoloogia | Versioon / Nõue | Märkused |
| :--- | :--- | :--- | :--- |
| **Keel** | Python | `>= 3.11` (testitud 3.14) | Süsteemne Python |
| **MCP Server** | `mcp` (MCPServer) | `>= 2.3.0` | Ametlik Anthropic/MCP Python SDK |
| **Veebiraamistik** | `starlette` | `>= 0.40.0` | ASGI veebiraamistik ja CORS tugi |
| **ASGI Server** | `uvicorn` | `>= 0.30.0` | Tootmisserver konteineris |
| **HTTP Klient** | `httpx` | `>= 0.28.0` | Asünkroonne HTTP klient koos ümbersuunamistega |
| **Valideerimine** | `pydantic` | `>= 2.10.0` | Domeenimudelid ja skeemid |
| **Konteiner / Build** | Railpack | `railway.toml` | Railway natiivne Railpack mootor (`requirements.txt`) |

---

## 3. Kataloogistruktuur ja Moodulite Rollid

```text
/home/kristjan/Scripts/tlntransport/
├── .venv/                   # Python virtuaalkeskkond
├── requirements.txt         # Püsivad sõltuvused (mcp, httpx, pydantic, starlette, uvicorn)
├── README.md                # Inimesele suunatud kiirjuhend
├── AGENTS.md                # See tehniline spetsifikatsioon ja agentide juhend
├── tlntransport/
│   ├── __init__.py          # Paketi versiooniinfo
│   ├── models.py            # Pydantic andmemudelid (Stop, Route, Departure, VehicleLocation)
│   ├── api.py               # Asünkroonne klient transport.tallinn.ee otsepäringuteks
│   ├── store.py             # Mälupõhine andmeladu, vahemälu, geomeetria ja intelligentne sobitusalgoritm
│   ├── server.py            # MCPServer: 9 tööriista, 3 ressurssi, 1 prompt, /health ja ikoonide otspunktid
│   └── static/              # Bussiajad teemakohased staatilised ikoonid
│       ├── favicon.svg      # Ametlik rohekas vektorkujul bussi ikoon
│       ├── icon-192.png     # PWA standardikoon
│       └── icon-512.png     # Kõrglahutusega ikoon
└── railway.toml             # Railway seadistusfail (Railpack builder, healthcheck /health)
```

---

## 4. HTTP Otspunktid (Veebiteenus)

| Otspunkt | Meetod | Kirjeldus |
| :--- | :--- | :--- |
| `/mcp` | `POST` | Ametlik MCP Streamable HTTP protokoll AI klientidele |
| `/health` & `/` | `GET` | Tervisekontrolli otspunkt (käivitab taustal andmelao soojendamise) |
| `/favicon.svg` | `GET` | Bussiajad SVG ikoon |
| `/icon-192.png` & `/icon.png` | `GET` | Bussiajad 192x192 PNG ikoon |
| `/icon-512.png` | `GET` | Bussiajad 512x512 PNG ikoon |

---

## 5. Andmeallikad (Tallinna Transpordiamet)

1. **`https://transport.tallinn.ee/data/stops.txt`**:
   - Semikooloniga eraldatud CSV.
   - Pärandatavad väljad: tänav/piirkond/linn päranduvad rangelt ainult sama peatuse alampaviljonide vahel (kui `Name` on tühi).
   - Koordinaadid jagatakse $10^5$-ga (nt `5948700` -> `59.48700`).
2. **`https://transport.tallinn.ee/data/routes.txt`**:
   - Liinid ja nende suunad.
   - Veerg 0: `RouteNum`, Veerg 3: `Transport` (`bus`, `tram`, `trol`), Veerg 8: `RouteType` / `RouteTag` (`a-b`, `b-a`), Veerg 10: `RouteName`, Veerg 13: `RouteStops` (komaeraldusega peatuste ID-d).
3. **`https://transport.tallinn.ee/siri-stop-departures.php?stopid={siriId}`**:
   - Peatuse reaalajas väljumised.
   - Read: `transpordiliik,liin,eeldatavad_sekundid,graafiku_sekundid,sihtkoht,järelejäänud_sek,madalapõhjaline`.
4. **`https://transport.tallinn.ee/readfile.php?name=gps.txt`** (tagavara `gps.txt`):
   - Kogu aktiivne laevastik (~500 sõidukit).
   - Veerg 0: transpordiliik (`1`=troll, `2`=buss, `3`=tramm, `7`=ööbuss), 1: liini number, 2: pikkuskraad ($\times 10^6$), 3: laiuskraad ($\times 10^6$), 4: kiirus km/h, 5: suund kraadides, 6: garaažinumber, 7: madalapõhjaline (`Z`), 8: reisi kood, 9: sihtkoht.

---

## 6. MCP Tööriistade Spetsifikatsioon

Kõik tööriistad on varustatud MCP spetsifikatsiooni ametlike annotatsioonidega (`read_only_hint=True`, `destructive_hint=False`, `idempotent_hint=True`) ja metaandmetega (`x-openai-isConsequential: false`, `readOnly: true`). Lisaks sisaldab server `instructions` juhist ja globaalset CORS tuge (`CORSMiddleware`), tagades, et **veebiagendid ei küsi kasutajalt iga päringu peale kinnitust**.

| Tööriist | Sisendparameetrid | Kirjeldus |
| :--- | :--- | :--- |
| `search_stops` | `query: str`, `limit: int = 10` | Otsib peatusi nime, koodi või tänava järgi (`{query, count, stops}`) |
| `get_stop_info` | `stop_id_or_siri_id: str` | Konkreetse peatuse täielik info, koordinaadid ja läbivad liinid |
| `get_nearby_stops` | `lat: float`, `lng: float`, `radius_meters: int = 500`, `limit: int = 10` | Lähimad peatused koos Haversine kaugusega meetrites (`{lat, lng, radius_meters, count, stops}`) |
| `get_departures` | `stop: str`, `route_filter: str = None`, `limit: int = 10` | SIRI reaalajas väljumised paralleelpäringutega (kellaaeg, hälve `+X min`/`Graafikus`). Seob intelligentse sobitusalgoritmiga reaalselt läheneva bussi GPS-i (`map_url`), garaažinumbri (`vehicle_number`), staatuse (`vehicle_status`: 'läheneb', 'teel', 'peatuses', 'lõpp-peatuses ootel') ja usaldusväärsuse skoori (`vehicle_match_confidence`). Ei seo kunagi peatusest juba möödasõitnud sõidukeid. |
| `list_routes` | `transport_type: str = None` | Kõik Tallinna liinid (filtreeritav: `bus`, `tram`, `trolley`) (`{transport_type, count, routes}`) |
| `get_route_details` | `route_num: str` | Liini mõlema suuna peatuste täielik nimekiri (toetab eesliiteid "tramm 3" vs "3") |
| `find_direct_routes` | `from_stop: str`, `to_stop: str`, `limit: int = 15` | Otseliinid kahe peatuse vahel ja peatuste arv (lühima sõidu järjekorras) (`{from_stop, to_stop, count, direct_routes}`) |
| `get_vehicle_locations` | `route_num: str = None`, `transport_type: str = None`, `destination: str = None`, `vehicle_number: str = None`, `near_stop: str = None`, `near_lat: float = None`, `near_lng: float = None`, `limit: int = 100` | Reaalajas sõidukite GPS koos otsese `map_url` kaardilingiga. Toetab sihtkoha, garaažinumbri ja peatuse järgi filtreerimist ning reastamist kauguse järgi. |
| `get_vehicles_near` | `lat: float`, `lng: float`, `radius_meters: int = 1500`, `route_num: str = None`, `transport_type: str = None`, `destination: str = None`, `limit: int = 20` | Asukohale lähimad sõidukid koos kauguse ja kaardilingiga (`{lat, lng, radius_meters, route_filter, count, vehicles}`) |

---

## 7. Käivitamine ja Verifitseerimine

```bash
# 1. Virtuaalkeskkonna aktiveerimine
cd /home/kristjan/Scripts/tlntransport
source .venv/bin/activate

# 2. Serveri käivitamine (Streamable HTTP)
python3 -m tlntransport.server

# 3. Verifitseerimine CLI kaudu
python3 -m tlntransport.server --help
```

### Antigravity konfiguratsioon (`~/.gemini/config/mcp_config.json`)
```json
{
  "mcpServers": {
    "tlntransport": {
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```
Pärast Railway paigaldust asendada URL väärtusega: `https://<sinu-app>.up.railway.app/mcp`.
