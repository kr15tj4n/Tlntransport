# tlntransport

Tallinna ühistranspordi Model Context Protocol (MCP) server, mis pakub tehisintellekti mudelitele reaalajas ligipääsu peatustele, liinidele, SIRI väljumisaegadele, sõidukite GPS asukohtadele ja kaardilinkidele.

---

## Omadused

- **Peatuste ja liinide otsing**: Otsi peatusi nime, tänava või koodi järgi ning vaata läbivaid liine.
- **Reaalajas väljumised (SIRI)**: Järgmised väljumised, graafikuhälbed (+/- min) ja madalapõhjalised sõidukid.
- **Intelligentne sõidukite sidumine**: Seob väljumisega reaalselt läheneva bussi GPS-i, välistades juba möödasõitnud bussid.
- **Sõidukite reaalajas GPS ja kaardilingid**: Kogu laevastiku reaalajas koordinaadid koos otseste Google Maps linkidega.
- **Otseliinide planeerija**: Kahe peatuse vaheliste otseliinide ja peatuste arvu tuvastamine ilma ümberistumiseta.
- **Pilvevalmidus (Railway)**: Streamable HTTP protokoll, automaatne tervisekontroll (`/health`) ja natiivne Railpack mootor.

---

## Kiirkäivitus ja Pilve Paigaldus

### 1. Kohalik käivitamine

```bash
# Virtuaalkeskkonna seadistamine ja sõltuvuste paigaldus
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Serveri käivitamine (kuulab http://0.0.0.0:8000/mcp)
python3 -m tlntransport.server
```

### 2. Paigaldus Railway pilve

Projekt on optimeeritud Railway pilvele:
- **Build engine**: Railpack ([railway.toml](railway.toml)).
- **Protokoll**: Streamable HTTP (`/mcp` otspunkt).
- **Tervisekontroll**: `/health` (HTTP 200 OK).

#### Sammud:
1. Ühenda GitHubi repositoorium Railwayga (**Deploy from GitHub repo**).
2. Railway tuvastab automaatselt [railway.toml](railway.toml) faili, paigaldab `requirements.txt` ja käivitab teenuse.
3. Teenuse seadetest genereeri avalik domeen (**Networking -> Generate Domain**).

### AI Kliendi Konfiguratsioon (`~/.gemini/config/mcp_config.json`)

```json
{
  "mcpServers": {
    "tlntransport": {
      "url": "https://<sinu-app>.up.railway.app/mcp"
    }
  }
}
```

---

## Tehniline ja Agentide Dokumentatsioon

Põhjaliku tehnilise arhitektuuri, andmemudelid, nutika sobitusalgoritmi detailid ja agentide juhendi leiab failist:

**[AGENTS.md](AGENTS.md)**
