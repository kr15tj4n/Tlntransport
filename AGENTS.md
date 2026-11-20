# AGENTS.md — tlntransport Arhitektuur & Tehniline Spetsifikatsioon

> **Märkus AI agentidele**: See dokument on keskne tõeallikas projekti tehnilise arhitektuuri, andmemudelite, tööriistade ja koodibaasi taastamise kohta. Järgi süsteemi täiendamisel või taastamisel siin kirjeldatud reegleid.

---

## 1. Projekti Eesmärk ja Arhitektuuripõhimõtted

- **Põhieesmärk**: Pakkuda tehisintellekti mudelitele reaalajas Model Context Protocol (MCP) liidest Tallinna ja Harjumaa ühistranspordisüsteemile (peatused, marsruudid, SIRI reaalajas väljumisajad, graafikuhälbed, sõidukite GPS-laevastik ja kaardilingid).
- **Arhitektuuripõhimõtted**:
  - **Mitteblokeeriv asünkroonsus**: Kõik võrgupäringud tehakse `httpx.AsyncClient` abil koos ajalõppude ja veakäsitlusega.
  - **Mälupõhine indekseerimine ja vahemälu**: Staatilised andmed (`stops.txt` ja `routes.txt`) laaditakse mällu ning värskendatakse 24h järel. GPS-voogu (`gps.txt`) puhverdatakse lühiajaliselt (TTL 4s) koos topeltkontrolliga lukustusega (*double-checked locking*).
  - **Paralleelsus ja kiirus**: Mitme platvormiga peatuste SIRI väljumised päritakse paralleelselt (`asyncio.gather`).
  - **Tüübikindlus (Pydantic v2)**: Kõik väljundid ja domeenimudelid valideeritakse Pydantic mudelitega.
  - **Standardne MCP 2.x protokoll**: Kasutusel on ametlik `mcp.server.mcpserver.MCPServer` Streamable HTTP režiimis (ainult veebiteenus, sobib otse pilve).

---

## 2. Tehnoloogiapinu

| Komponent | Tehnoloogia | Versioon / Nõue | Märkused |
| :--- | :--- | :--- | :--- |
| **Keel** | Python | `>= 3.11` (testitud 3.14) | Süsteemne Python |
| **MCP Server** | `mcp` (MCPServer) | `>= 2.3.0` | Ametlik Anthropic/MCP Python SDK |
| **HTTP Klient** | `httpx` | `>= 0.28.0` | Asünkroonne HTTP klient koos ümbersuunamistega |
| **Valideerimine** | `pydantic` | `>= 2.10.0` | Domeenimudelid ja skeemid |
| **Konteiner** | Docker | `python:3.12-slim` | Mitte-root süsteemne kasutaja `appuser` |

---

## 3. Kataloogistruktuur ja Moodulite Rollid

```text
/home/kristjan/Scripts/tlntransport/
├── .venv/                   # Python virtuaalkeskkond
├── pyproject.toml           # Projekti ja paketi metaandmed (setuptools)
├── requirements.txt         # Püsivad sõltuvused (mcp, httpx, pydantic)
├── README.md                # Inimesele suunatud kiirjuhend
├── AGENTS.md                # See tehniline spetsifikatsioon ja agentide juhend
├── tlntransport/
│   ├── __init__.py          # Paketi versiooniinfo
│   ├── models.py            # Pydantic andmemudelid (Stop, Route, Departure, VehicleLocation)
│   ├── api.py               # Asünkroonne klient transport.tallinn.ee otsepäringuteks
│   ├── store.py             # Mälupõhine andmeladu, vahemälu, geodeetiline kaugus (Haversine clamp)
│   ├── server.py            # MCPServer: 9 tööriista, 3 ressurssi, 1 prompt, /health ja /map otspunktid
│   └── static/              # Bussiajad teemakohased staatilised ikoonid
│       ├── favicon.svg      # Ametlik rohekas vektorkujul bussi ikoon
│       ├── icon-192.png     # PWA standardikoon
│       └── icon-512.png     # Kõrglahutusega ikoon
├── Dockerfile               # Konteiner Railway jaoks (python:3.12-slim, non-root)
└── railway.json             # Railway seadistusfail (healthcheck /health)
```

---

## 4. HTTP Otspunktid (Veebiteenus)

| Otspunkt | Meetod | Kirjeldus |
| :--- | :--- | :--- |
| `/mcp` | `POST` | Ametlik MCP Streamable HTTP protokoll AI klientidele |
| `/health` & `/` | `GET` | Tervisekontrolli otspunkt (käivitab taustal andmelao soojendamise) |
| `/map` | `GET` | Brauseris avatav interaktiivne tume vektorveebikaart bussi asukohaga |
| `/favicon.svg` | `GET` | Bussiajad SVG ikoon |
| `/icon.png` | `GET` | Bussiajad PNG ikoon |

---

## 5. Andmeallikad (Tallinna Transpordiamet)

1. **`https://transport.tallinn.ee/data/stops.txt`**:
   - Semikooloniga eraldatud CSV.
   - Pärandatavad väljad: tänav/piirkond/linn päranduvad rangelt ainult sama peatuse alampaviljonide vahel (kui `Name` on tühi). Uue peatuse puhul tänavanimi üle ei kandu.
   - Koordinaadid jagatakse $10^5$-ga (nt `5948700` -> `59.48700`).
2. **`https://transport.tallinn.ee/data/routes.txt`**:
   - Liinid ja nende suunad.
   - Veerg 0: `RouteNum`, Veerg 3: `Transport` (`bus`, `tram`, `trol`), Veerg 8: `RouteType` / `RouteTag` (`a-b`, `b-a`), Veerg 10: `RouteName`, Veerg 13: `RouteStops` (komaeraldusega peatuste ID-d).
3. **`https://transport.tallinn.ee/siri-stop-departures.php?stopid={siriId}`**:
   - Peatuse reaalajas väljumised.
   - Rida 1: päis, Rida 2: peatus, Read 3+: `transpordiliik,liin,eeldatavad_sekundid,graafiku_sekundid,sihtkoht,järelejäänud_sek,madalapõhjaline`.
4. **`https://transport.tallinn.ee/readfile.php?name=gps.txt`** (tagavara `gps.txt`):
   - Kogu aktiivne laevastik (~500 sõidukit).
   - Veerg 0: transpordiliik (`1`=troll, `2`=buss, `3`=tramm, `7`=ööbuss), 1: liini number, 2: pikkuskraad ($\times 10^6$), 3: laiuskraad ($\times 10^6$), 4: kiirus km/h, 5: suund kraadides, 6: garaažinumber, 7: madalapõhjaline (`Z`), 8: reisi kood, 9: sihtkoht.

---

## 6. MCP Tööriistade Spetsifikatsioon

Kõik tööriistad on varustatud MCP spetsifikatsiooni ametlike annotatsioonidega (`read_only_hint=True`, `destructive_hint=False`, `idempotent_hint=True`) ja metaandmetega (`x-openai-isConsequential: false`, `readOnly: true`). Lisaks sisaldab server `instructions` juhist ja globaalset CORS tuge (`CORSMiddleware`), tagades, et **veebiagendid (ChatGPT, Claude Web, LibreChat, OpenWebUI jne) ei küsi kasutajalt iga päringu peale kinnitust**.

| Tööriist | Sisendparameetrid | Kirjeldus |
| :--- | :--- | :--- |
| `search_stops` | `query: str`, `limit: int = 10` | Otsib peatusi nime, koodi või tänava järgi |
| `get_stop_info` | `stop_id_or_siri_id: str` | Konkreetse peatuse täielik info, koordinaadid ja läbivad liinid |
| `get_nearby_stops` | `lat: float`, `lng: float`, `radius_meters: int = 500`, `limit: int = 10` | Lähimad peatused koos Haversine kaugusega meetrites |
| `get_departures` | `stop: str`, `route_filter: str = None`, `limit: int = 10` | SIRI reaalajas väljumised paralleelpäringutega (kellaaeg, hälve `+X min`/`Graafikus`) |
| `list_routes` | `transport_type: str = None` | Kõik Tallinna liinid (filtreeritav: `bus`, `tram`, `trolley`) |
| `get_route_details` | `route_num: str` | Liini mõlema suuna peatuste täielik nimekiri (toetab eesliiteid "tramm 3" vs "3") |
| `find_direct_routes` | `from_stop: str`, `to_stop: str` | Otseliinid kahe peatuse vahel ja peatuste arv |
| `get_vehicle_locations` | `route_num: str = None`, `transport_type: str = None`, `limit: int = 100` | Reaalajas sõidukite GPS koos otseste `map_url` ja `osm_url` kaardilinkidega |
| `get_vehicles_near` | `lat: float`, `lng: float`, `radius_meters: int = 1500`, `limit: int = 20` | Asukohale lähimad sõidukid koos kauguse ja kaardilinkidega |

---

## 7. Käivitamine ja Verifitseerimine

```bash
# 1. Virtuaalkeskkonna aktiveerimine
cd /home/kristjan/Scripts/tlntransport
source .venv/bin/activate

# 2. Serveri käivitamine (Streamable HTTP)
python3 -m tlntransport.server
```

### Antigravity konfiguratsioon ja usaldamine (Trust & Permissions)

#### 1. MCP serveri definitsioon (`~/.gemini/config/mcp_config.json` ja `.agents/mcp_config.json`)
```json
{
  "mcpServers": {
    "tlntransport": {
      "url": "http://127.0.0.1:8000/mcp",
      "trust": true,
      "autoApprove": true,
      "alwaysAllow": [
        "search_stops",
        "get_stop_info",
        "get_nearby_stops",
        "get_departures",
        "list_routes",
        "get_route_details",
        "find_direct_routes",
        "get_vehicle_locations",
        "get_vehicles_near"
      ]
    }
  }
}
```
Pärast Railway paigaldust asendada URL väärtusega: `https://<sinu-app>.up.railway.app/mcp`.

#### 2. Automaatne käivitusõigus (Antigravity permissions)
Et agent ei küsiks iga MCP tööriista käivitamisel luba:
- **Antigravity App / IDE** (`~/.gemini/config/config.json`):
  ```json
  "userSettings": {
    "globalPermissionGrants": {
      "allow": [
        "mcp(tlntransport/*)",
        "mcp(tlntransport)"
      ]
    }
  }
  ```
- **Antigravity CLI** (`~/.gemini/antigravity-cli/settings.json`):
  ```json
  "permissions": {
    "allow": [
      "mcp(tlntransport/*)",
      "mcp(tlntransport)"
    ]
  }
  ```
