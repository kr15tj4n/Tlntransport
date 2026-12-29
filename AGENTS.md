# AGENTS.md — tlntransport Arhitektuur & Tehniline Spetsifikatsioon

> **Märkus AI agentidele**: See dokument on keskne tõeallikas projekti tehnilise arhitektuuri, andmemudelite, tööriistade ja koodibaasi taastamise kohta. Järgi süsteemi täiendamisel või taastamisel siin kirjeldatud reegleid.
> - **Git piirang**: Ära KUNAGI tee ise git commiti ega pushi! Muudatused jäetakse töökataloogi kasutajale ülevaatamiseks ja committimiseks.

---

## 1. Projekti Eesmärk ja Arhitektuuripõhimõtted

- **Põhieesmärk**: Pakkuda tehisintellekti mudelitele reaalajas Model Context Protocol (MCP) liidest Tallinna ja Harjumaa ühistranspordisüsteemile (peatused, aadressiotsing, marsruudid, ümberistumisega teekonnaplaneerija, GTFS sõiduplaanid, SIRI reaalajas väljumisajad, graafikuhälbed, sõidukite GPS-laevastik ja kaardilingid).
- **Arhitektuuripõhimõtted**:
  - **Mitteblokeeriv asünkroonsus ja vastupidavus**: Kõik võrgupäringud tehakse `httpx.AsyncClient` abil koos ajalõppude, `ETag` / `If-Modified-Since` toe, kettavahemälu fallbacki, lühiajalise SIRI vahemälu (8s per `siri_id`) ja `asyncio.Semaphore(8)` piiranguga. Serveri sulgumisel vabastatakse ressursid puhtalt.
  - **Mälupõhine indekseerimine + SQLite GTFS**: Staatilised `stops.txt` ja `routes.txt` laaditakse mällu ning värskendatakse 24h järel aatomilise olekuasendusega. Tallinna `gtfs.zip` indekseeritakse taustalõimes mälusäästlikku SQLite andmebaasi (`TLNTRANSPORT_CACHE_DIR`, vaikimisi `/tmp/tlntransport_cache/gtfs_tallinn.sqlite`). Eraldatud lukud (`_static_lock`, `_gps_lock`, GTFS lukk) välistavad blokeerimise.
  - **Täpitähtedest sõltumatu peatuste otsing**: `normalize_text` eemaldab eesti täpitähed (`õ/ö->o`, `ä->a`, `ü->u`, `š->s`, `ž->z`), otsib üle `name`, `street`, `area`, `city`, `id`, `siri_id` ja eelistab aktiivsete liinidega platvorme tühjade/ajutiste platvormide ees.
  - **Intelligentne sõidukite sidumine (Matching V2.1)**: Kuna SIRI ei edasta sõiduki garaažinumbrit, seob `find_matching_vehicle` väljumisega reaalselt läheneva sõiduki, kontrollides:
    1. *Marsruudi peatuste järjestust* (`stop_idx` vs `v_stop_idx`) — peatusest juba möödasõitnud busse ei seota kunagi.
    2. *Teekonnapikkust piki peatuste ahelat* (`_compute_route_chain_distance`) — käänulistel liinidel täpsem kui sirgjooneline Haversine.
    3. *Liikumissuunda ja vektorit* (`calculate_bearing`) — tuvastab peatusest eemalduva bussi (nurk > 105°).
    4. *Füüsikalist aja/vahemaa suhet* ja transpordiliigipõhist baaskiirust (tramm vs buss).
    5. *Lõpp-peatuse pööramist (Turnaround)* — tuvastab algpeatuses eelmist ringi lõpetava või uut reisi alustava bussi (`vehicle_status = 'lõpp-peatuses ootel'`).
    6. *Inimloetavat peatusekonteksti* — tagastab `vehicle_stops_away`, `vehicle_current_stop`, `vehicle_next_stop` ja `vehicle_route_distance_m`.
    7. *Läbipaistvust (Fallback)* — kui usaldusväärset lähenevat bussi ei leita, tagastatakse `map_url = None` ja `vehicle_match_confidence = 'none'`.
  - **Kollisioonikaitse**: Liinid indekseeritakse võtmega `(TransportType, route_num)` (`routes_by_key`), kaitstes trammide (`T`-prefiks), busside, trollide ja maakonnaliinide eraldatust. Vigased sõiduplaaniread (`routes.txt` komadega eriread) filtreeritakse välja.
  - **Standardne MCP 2.x protokoll**: Kasutusel on ametlik `mcp.server.mcpserver.MCPServer` Streamable HTTP režiimis (`/mcp`).

---

## 2. Tehnoloogiapinu

| Komponent | Tehnoloogia | Versioon / Nõue | Märkused |
| :--- | :--- | :--- | :--- |
| **Keel** | Python | `>= 3.11` (testitud 3.14) | Süsteemne Python, sh `sqlite3` ja `zoneinfo` |
| **MCP Server** | `mcp` (MCPServer) | `>= 2.3.0` | Ametlik Anthropic/MCP Python SDK |
| **Veebiraamistik** | `starlette` | `>= 0.40.0` | ASGI veebiraamistik ja CORS tugi |
| **ASGI Server** | `uvicorn` | `>= 0.30.0` | Tootmisserver konteineris |
| **HTTP Klient** | `httpx` | `>= 0.28.0` | Asünkroonne HTTP klient koos ETag ja ümbersuunamistega |
| **Valideerimine** | `pydantic` | `>= 2.10.0` | Domeenimudelid ja skeemid |
| **Konteiner / Build** | Railpack | `railway.toml` | Railway natiivne Railpack mootor (`requirements.txt`) |

---

## 3. Kataloogistruktuur ja Moodulite Rollid

```text
/home/kristjan/Projects/tlntransport/
├── .venv/                   # Python virtuaalkeskkond
├── requirements.txt         # Püsivad sõltuvused (mcp, httpx, pydantic, starlette, uvicorn)
├── README.md                # Inimesele suunatud kiirjuhend
├── AGENTS.md                # See tehniline spetsifikatsioon ja agentide juhend
├── railway.toml             # Railway seadistusfail (Railpack builder, healthcheck /health)
└── tlntransport/
    ├── __init__.py          # Paketi versiooniinfo (0.2.0)
    ├── models.py            # Pydantic andmemudelid (Stop, Route, Departure, VehicleLocation, GeocodedAddress, ScheduledDeparture)
    ├── api.py               # Asünkroonne klient: transport.tallinn.ee (ETag + SIRI cache) ja Maa-ameti In-ADS geokodeerija
    ├── gtfs.py              # Tallinna GTFS SQLite sõiduplaanide andmeladu (pühad, ööliinid, lõigu sõiduajad; rongid välistatud)
    ├── store.py             # Mälupõhine andmeladu, täpitähtedeta otsing, 0-1 ümberistumisega planeerija ja Matching V2.1
    ├── server.py            # MCPServer: 11 tööriista, 5 ressurssi (sh MCP App UI kaart), 2 prompti, /health ja ikoonid
    ├── ui/                  # Interaktiivse MCP App kaardi lähtemall ja ehitusskript
    │   ├── map_app.template.html
    │   └── build_map_app.py
    └── static/              # Staatilised ikoonid ja kompileeritud iseseisev MCP App kaart
        ├── favicon.ico
        ├── favicon.svg
        ├── icon-192.png
        ├── icon-512.png
        └── map_app.html     # Single-file MCP App UI (Leaflet 1.9.4 + @modelcontextprotocol/ext-apps 2.0.4)
```

---

## 4. HTTP Otspunktid (Veebiteenus)

| Otspunkt | Meetod | Kirjeldus |
| :--- | :--- | :--- |
| `/mcp` | `POST` | Ametlik MCP Streamable HTTP protokoll AI klientidele |
| `/` | `GET` | Kerge HTML infoleht (`<link rel="icon">` + valikuline `GOOGLE_SITE_VERIFICATION`) vaikimisi (sh `Accept: */*`); JSON ainult explicit `Accept: application/json` korral |
| `/health` | `GET` | Tervisekontrolli JSON otspunkt (käivitab taustal andmelao ja GTFS soojendamise, raporteerib `store_ready` ja `gtfs_ready`) |
| `/robots.txt` | `GET` | Lubab otsingurobotitele ligipääsu avalehele ja ikoonidele ning viitab `/sitemap.xml` failile (`Cache-Control: public, max-age=86400`) |
| `/sitemap.xml` | `GET` | Minimaalne XML sisukaart avalehe URL-iga Google Search Console'i jaoks (`Cache-Control: public, max-age=86400`) |
| `/favicon.ico` | `GET` | Bussiajad mitmesuuruseline ICO favikon (16/32/48px, `Cache-Control: public, max-age=86400`) |
| `/favicon.svg` | `GET` | Bussiajad SVG ikoon (`Cache-Control: public, max-age=86400`) |
| `/icon-192.png`, `/icon.png` & `/apple-touch-icon.png` | `GET` | Bussiajad 192x192 PNG ikoon (`Cache-Control: public, max-age=86400`) |
| `/icon-512.png` | `GET` | Bussiajad 512x512 PNG ikoon (`Cache-Control: public, max-age=86400`) |

> **Märkus ikoonide kohta**: `serverInfo.icons` ja `website_url` kasutavad absoluutseid `https://` URL-e (määratakse valideeritud keskkonnamuutujast `PUBLIC_BASE_URL` või `RAILWAY_PUBLIC_DOMAIN`, vaikimisi `https://tlntransport.up.railway.app`). PNG ikoon (`icon-192.png`) on nimekirjas esimesena, et tagada maksimaalne ühilduvus MCP klientidega (nt Gemini Custom Apps).

---

## 5. Andmeallikad

1. **`https://transport.tallinn.ee/data/stops.txt`** (`ETag` + kettavahemälu): Semikooloniga eraldatud peatused, koordinaadid ($\div 10^5$) ja `neighbour_stops`.
2. **`https://transport.tallinn.ee/data/routes.txt`** (`ETag` + kettavahemälu): Liinid, transpordiliigid (`bus`, `tram`, `trol`), suunad (`a-b`, `b-a`) ja peatuste ahelad.
3. **`https://transport.tallinn.ee/data/gtfs.zip`** (`ETag` + SQLite indeks): Tallinna busside, trammide ja trollide täielik sõiduplaan (`calendar.txt`, `calendar_dates.txt` riigipühadega, `trips.txt`, `stop_times.txt`; rongid välistatud).
4. **`https://transport.tallinn.ee/siri-stop-departures.php?stopid={siriId}`** (8s vahemälu + semafoor): Reaalajas väljumised ja graafikuhälbed.
5. **`https://transport.tallinn.ee/readfile.php?name=gps.txt`** (tagavara `gps.txt`, 4s vahemälu): Aktiivse laevastiku reaalajas GPS.
6. **`https://inaadress.maaamet.ee/inaadress/gazetteer`** (1h vahemälu): Maa-ameti ametlik tasuta In-ADS aadresside ja huvipunktide geokodeerija (Tallinna ja Harjumaa eelistusega).

---

## 6. MCP Tööriistade, Ressursside ja Promptide Spetsifikatsioon

Kõik tööriistad on varustatud MCP annotatsioonidega (`read_only_hint=True`, `destructive_hint=False`, `idempotent_hint=True`) ja metaandmetega (`x-openai-isConsequential: false`, `readOnly: true`).

| Tööriist | Sisendparameetrid | Kirjeldus |
| :--- | :--- | :--- |
| `search_stops` | `query: str`, `limit: int = 10` | Täpitähtedest sõltumatu peatuste otsing (nimi, tänav, linnaosa, linn, kood), eelistades aktiivseid platvorme |
| `get_stop_info` | `stop_id_or_siri_id: str` | Konkreetse peatuse täielik info, koordinaadid ja läbivad liinid |
| `get_nearby_stops` | `lat: float`, `lng: float`, `radius_meters: int = 500`, `limit: int = 10` | Lähimad peatused koos Haversine kaugusega meetrites |
| `geocode_address` | `query: str`, `limit: int = 3`, `nearby_stops_radius_m: int = 500` | Maa-ameti In-ADS aadressi/huvipunkti otsing koos koordinaatide ja lähimate peatustega |
| `get_departures` | `stop: str`, `route_filter: str = None`, `limit: int = 10` | SIRI reaalajas väljumised koos Matching V2.1 sõidukisobitusega (`map_url`, `vehicle_number`, `vehicle_stops_away`, `vehicle_current_stop`, `vehicle_next_stop`, `vehicle_route_distance_m`). Toetab ka aadressi sisestamist. |
| `get_schedule` | `stop: str`, `route_filter: str = None`, `date: str = None`, `from_time: str = None`, `to_time: str = None`, `limit: int = 20` | GTFS ametlik sõiduplaan suvalisele kuupäevale (`today`, `tomorrow`, `YYYY-MM-DD`) koos päeva esimese ja viimase väljumisega |
| `list_routes` | `transport_type: str = None` | Kõik Tallinna liinid (filtreeritav: `bus`, `tram`, `trolley`) |
| `get_route_details` | `route_num: str`, `include_live_vehicles: bool = True` | Liini mõlema suuna peatuste nimekiri + reaalajas sõidukite paigutus suundade kaupa koos hetkepeatuse ja *bunching* tuvastusega |
| `find_direct_routes` | `from_stop: str`, `to_stop: str`, `limit: int = 15` | Otseliinid kahe peatuse vahel koos peatuste arvu ja GTFS sõiduajaga minutites |
| `plan_trip` | `origin: str`, `destination: str`, `max_transfers: int = 1`, `include_realtime: bool = True`, `limit: int = 5` | 0–1 ümberistumisega teekonnaplaneerija (peatused, aadressid/huvipunktid või `lat,lng`), jalutuskäigud naaberplatvormide vahel, GTFS sõiduajad ja reaalajas SIRI väljumised |
| `get_vehicle_locations` | `route_num`, `transport_type`, `destination`, `vehicle_number`, `near_stop`, `near_lat`, `near_lng`, `radius_meters`, `limit = 100` | Reaalajas sõidukite GPS koos `map_url`, `current_stop_name`, `next_stop_name` ja valikulise raadiusfiltri (`radius_meters`) toega |

### MCP Ressursid, MCP App UI ja Promptid
- **MCP App UI ressurss**: `ui://tlntransport/map.html` (`text/html;profile=mcp-app`, iseseisev single-file HTML Leaflet 1.9.4 + `@modelcontextprotocol/ext-apps` 2.0.4 paketiga, Maa-ameti tasuta `tiles.maaamet.ee` aluskaart ja ortofoto/hübriid, CSP lubab ainult `https://tiles.maaamet.ee`). Seotud inline-kaardina tööriistadega `get_departures`, `get_vehicle_locations`, `get_route_details`, `plan_trip`, `get_nearby_stops` ja `geocode_address` (`_meta.ui.resourceUri` + `structured_output=True`). Eraldi `/map` veebivaadet ei ole.
- **Andmeressursid**: `tallinn://stops/summary`, `tallinn://routes/summary`, `tallinn://fleet/status`, `tallinn://delays/summary` (reaalajas sõlmpeatuste graafikuseis ja suurimad hilinejad, 30s vahemäluga).
- **Promptid**: `commute_assistant(origin, destination)`, `catch_next_bus(stop_or_address, route_num)`.

---

## 7. Käivitamine ja Verifitseerimine

```bash
# 1. Serveri käivitamine (Streamable HTTP)
cd /home/kristjan/Projects/tlntransport
.venv/bin/python -m tlntransport.server

# 2. Verifitseerimine CLI kaudu
.venv/bin/python -m tlntransport.server --help

# 3. MCP App kaardifaili (static/map_app.html) uuesti ehitamine pärast malli muutmist
.venv/bin/python -m tlntransport.ui.build_map_app
```
