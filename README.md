# tlntransport

Tallinna ühistranspordi Model Context Protocol (MCP) server, mis pakub tehisintellekti mudelitele reaalajas ligipääsu peatustele, liinidele, SIRI väljumisaegadele, sõidukite GPS asukohtadele ja kaardilinkidele.

---

## Omadused

- **Peatuste ja liinide otsing**: Otsi peatusi nime, tänava või koodi järgi ning vaata läbivaid liine.
- **Reaalajas väljumised (SIRI)**: Järgmised väljumised, graafikuhälbed (+/- min) ja madalapõhjalised sõidukid.
- **Sõidukite reaalajas GPS**: Kogu Tallinna ühistranspordi laevastiku (~500 sõidukit) koordinaadid, kiirus ja suund.
- **Kaardilingid vastustes**: Iga sõidukiga tulevad kaasa klikitavad Google Maps ja OpenStreetMap lingid.
- **Sisseehitatud veebikaart (`/map`)**: Interaktiivne reaalajas kaardivaade bussi asukoha kuvamiseks brauseris.
- **Otseliinide planeerija**: Kahe peatuse vaheliste otseliinide ja peatuste arvu tuvastamine ilma ümberistumiseta.
- **Pilvevalmidus (Railway)**: Streamable HTTP protokoll, automaatne tervisekontroll (`/health`) ja Dockerfile.

---

## Kiirkäivitus ja Pilve Paigaldus (Railway)

### 1. Kohalik käivitamine

```bash
# Virtuaalkeskkonna loomine ja paigaldus
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

# Käivitamine lokaalse HTTP serverina (kuulab http://0.0.0.0:8000/mcp)
python3 -m tlntransport.server
```

### 2. Paigaldus Railway pilve

Projekt on 100% kohandatud Railway pilveteenusele:
- **Protokoll**: Streamable HTTP (`/mcp` otspunkt).
- **Tervisekontroll**: `/health` või `/` (tagastab automaatselt HTTP 200 OK).
- **Interaktiivne kaart**: `/map` (kuvab valitud bussi reaalajas asukoha Leaflet kaardil).
- **Konfiguratsioon**: Failid [Dockerfile](Dockerfile) ja [railway.json](railway.json).
- **Keskkonnamuutujad**: Loeb automaatselt Railway määratud `PORT` muutujat.

#### Sammud:
1. Ühenda oma GitHubi repo Railwayga (**Deploy from GitHub repo**).
2. Railway tuvastab automaatselt [Dockerfile](Dockerfile) faili, ehitab pildi ja käivitab teenuse.
3. Teenuse seadetest lisa avalik domeen (**Generate Domain**).

### Kaugserveri ühendamine AI kliendiga

Kui server on Railways üleval (nt `https://tlntransport.up.railway.app`), lisa oma MCP kliendi konfiguratsiooni (`~/.gemini/config/mcp_config.json`):

```json
{
  "mcpServers": {
    "tlntransport": {
      "url": "https://tlntransport.up.railway.app/mcp",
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

> **Automaatne käivitusõigus veebiagentidele (Web Agents Trust)**: Kõik serveri tööriistad on varustatud MCP standardi annotatsioonidega (`read_only_hint=True`, `destructive_hint=False`, `idempotent_hint=True`) ja metaandmetega (`x-openai-isConsequential: false`). See annab veebiagentidele (ChatGPT, Claude Web, LibreChat, OpenWebUI) teada, et tegemist on ohutute päringutega, mistõttu ei küsita kasutajalt iga päringu peale kinnitust.
>
> Lokaalses Antigravity keskkonnas saab lisaks määrata reegli `"mcp(tlntransport/*)"` failis `config.json` (`globalPermissionGrants`).

---

## Tehniline ja Agentide Dokumentatsioon

Süsteemi tehnilise arhitektuuri, andmemudelite ja koodibaasi taastamise juhendi leiab failist:

**[AGENTS.md](AGENTS.md)**
