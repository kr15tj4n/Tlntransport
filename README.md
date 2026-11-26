# tlntransport

Tallinna ja Harjumaa ühistranspordi **Model Context Protocol (MCP)** server, mis annab AI assistentidele reaalajas ligipääsu peatustele, aadressiotsingule, liinidele, ümberistumisega teekonnaplaneerimisele, GTFS sõiduplaanidele, SIRI väljumisaegadele, graafikuhälvetele ja sõidukite GPS asukohtadele. *(Elroni rongid on teadlikult välja jäetud.)*

---

## Peamised omadused

- **Täpitähtedest sõltumatu otsing**: leiab peatused ka ilma täpitähtedeta (`Oismae`, `Ulemiste`, `Vabaduse valjak`), eelistades aktiivsete liinidega platvorme.
- **Aadresside ja huvipunktide tugi (Maa-ameti In-ADS)**: teisendab Eesti aadressid ja huvipunktid koordinaatideks ja lähimateks peatusteks.
- **0–1 ümberistumisega teekonnaplaneerija**: arvestab jalutuskäiku naaberplatvormide vahel, GTFS sõiduaegu ja reaalajas SIRI väljumisi.
- **Täielikud GTFS sõiduplaanid**: tuleviku väljumised mis tahes kuupäevaks (sh riigipühad, nädalavahetused ja ööliinid) koos päeva esimese ja viimase väljumisega.
- **Intelligentne sõidukite sidumine (Matching V2.1)**: seob reaalajas väljumisega läheneva sõiduki GPS-i, arvutades selle Google Mapsi kaardilingi, kauguse peatustes, hetkepeatuse ja järgmise peatuse.
- **Interaktiivne kaart otse vestlusaknas (MCP App UI)**: kuvab väljumised, lähenevad sõidukid, liinimarsruudid, planeeritud teekonnad ja lähimad peatused Maa-ameti reaalajas uueneval aluskaardil (koos **Foto/Kaart** ortofotolüliti, heleda/tumeda teema ja 10-sekundilise automaatvärskendusega) otse AI kliendi vestluses ilma eraldi brauserisakki avamata.

---

## MCP tööriistad ja näited

Kõik 11 tööriista on rangelt ainult lugemiseks (`read-only`).

### 1. `search_stops`
Otsib Tallinna ja Harjumaa ühistranspordipeatusi nime, tänava, linnaosa, linna, koodi või SIRI ID järgi (täpitähtedest sõltumatult).

- **Parameetrid**: `query: str`, `limit: int = 10`
- **Näide**: *„Leia Õismäe peatused“*
  ```json
  { "query": "Oismae", "limit": 5 }
  ```

---

### 2. `get_stop_info`
Tagastab ühe konkreetse peatuse täieliku info: koordinaadid, Google Maps lingi, tänava, linnaosa, `siri_id`, naaberplatvormid ja kõik läbivad liinid.

- **Parameetrid**: `stop_id_or_siri_id: str`
- **Näide**: *„Millised liinid peatuvad Oblika tee peatuses?“*
  ```json
  { "stop_id_or_siri_id": "Oblika tee" }
  ```

---

### 3. `get_nearby_stops`
Leiab antud WGS84 koordinaatide ümbrusest lähimad peatused koos kaugusega meetrites.

- **Parameetrid**: `lat: float`, `lng: float`, `radius_meters: int = 500`, `limit: int = 10`
- **Näide**: *„Millised peatused on 400m raadiuses Viru väljakust?“*
  ```json
  { "lat": 59.4369, "lng": 24.7535, "radius_meters": 400, "limit": 5 }
  ```

---

### 4. `geocode_address`
Otsib aadresse ja huvipunkte Maa-ameti ametlikust In-ADS registrist (Tallinna ja Harjumaa eelistusega) ning tagastab koordinaadid, täisaadressi, kaardilingi ja kohe ka lähimad ühistranspordipeatused.

- **Parameetrid**: `query: str`, `limit: int = 3`, `nearby_stops_radius_m: int = 500`
- **Näide**: *„Kus asub Telliskivi 60a ja millised peatused on selle juures?“*
  ```json
  { "query": "Telliskivi 60a", "limit": 3, "nearby_stops_radius_m": 500 }
  ```

---

### 5. `get_departures`
Pärib SIRI reaalajas väljumised koos graafikuhälbe (`delay_text`), madalapõhjalisuse ja Matching V2.1 sõidukisobitusega (`map_url`, `vehicle_number`, `vehicle_stops_away`, `vehicle_current_stop`, `vehicle_next_stop`, `vehicle_status`). Kui sisestatakse aadress, leitakse lähimad peatused automaatselt.

- **Parameetrid**: `stop: str`, `route_filter: str | None = None`, `limit: int = 10`
- **Näide**: *„Millal läheb järgmine buss nr 8 Oblika teelt ja kus see praegu on?“*
  ```json
  { "stop": "Oblika tee", "route_filter": "8", "limit": 5 }
  ```

---

### 6. `get_schedule`
Pärib Tallinna ametlikust GTFS sõiduplaanist väljumised kindlaks kuupäevaks (`today`, `tomorrow`, `täna`, `homme` või `YYYY-MM-DD`) ja kellaajavahemikuks. Tagastab alati ka kogu päeva esimese (`first_departure`) ja viimase (`last_departure`) väljumise.

- **Parameetrid**: `stop: str`, `route_filter: str | None = None`, `date: str | None = None`, `from_time: str | None = None`, `to_time: str | None = None`, `limit: int = 20`
- **Näide**: *„Mis kell läheb homme esimene ja viimane tramm nr 4 Viru peatusest?“*
  ```json
  { "stop": "Viru", "route_filter": "tramm 4", "date": "tomorrow", "from_time": "05:00", "limit": 10 }
  ```

---

### 7. `list_routes`
Tagastab kõigi Tallinna ühistranspordiliinide nimekirja koos transpordiliigi, vedaja ja mõlema suuna nimetustega.

- **Parameetrid**: `transport_type: str | None = None` (`"bus"`, `"tram"`, `"trolley"`, `"night_bus"`, `"regional_bus"`)
- **Näide**: *„Näita kõiki Tallinna trammiliine“*
  ```json
  { "transport_type": "tram" }
  ```

---

### 8. `get_route_details`
Tagastab konkreetse liini mõlema suuna täieliku peatuste järjestuse ning vaikimisi ka liinil hetkel liikuvate sõidukite reaalajas paigutuse suundade kaupa (hetkepeatus, järgmine peatus, kiirus, kaardilink ja kokkujooksmise/*bunching* tuvastus).

- **Parameetrid**: `route_num: str`, `include_live_vehicles: bool = True`
- **Näide**: *„Näita buss nr 8 marsruuti ja kus kõik selle liini bussid praegu asuvad“*
  ```json
  { "route_num": "8", "include_live_vehicles": true }
  ```

---

### 9. `find_direct_routes`
Leiab otseliinid (ilma ümberistumiseta) kahe peatuse vahel koos peatuste arvu ja GTFS-ist arvutatud sõiduajaga minutites.

- **Parameetrid**: `from_stop: str`, `to_stop: str`, `limit: int = 15`
- **Näide**: *„Millised otseliinid lähevad Virust Balti jaama?“*
  ```json
  { "from_stop": "Viru", "to_stop": "Balti jaam", "limit": 10 }
  ```

---

### 10. `plan_trip`
Planeerib teekonna kahe punkti vahel (0 või 1 ümberistumisega). Lähte- ja sihtpunktiks sobib peatuse nimi/kood, aadress või huvipunkt (Maa-ameti In-ADS) või koordinaadid (`"lat,lng"`). Arvestab jalutuskäiku ümberistumistel, lisab GTFS sõiduajad ning reaalajas SIRI väljumised ja ümberistumise ooteajad.

- **Parameetrid**: `origin: str`, `destination: str`, `max_transfers: int = 1`, `include_realtime: bool = True`, `limit: int = 5`
- **Näide**: *„Kuidas ma saan praegu Telliskivi 60a juurest Lennujaama?“*
  ```json
  { "origin": "Telliskivi 60a", "destination": "Lennujaam", "max_transfers": 1, "include_realtime": true, "limit": 3 }
  ```

---

### 11. `get_vehicle_locations`
Pärib kõigi hetkel liinidel sõitvate Tallinna ühistranspordisõidukite reaalajas GPS asukohad koos kiiruse, liikumissuuna, hetkepeatuse (`current_stop_name`), järgmise peatuse (`next_stop_name`) ja Google Maps lingiga (`map_url`). Toetab filtreerimist liini, transpordiliigi, sihtkoha, garaažinumbri ning peatuse või koordinaatide ja raadiuse järgi.

- **Parameetrid**: `route_num`, `transport_type`, `destination`, `vehicle_number`, `near_stop`, `near_lat`, `near_lng`, `radius_meters`, `limit = 100`
- **Näide 1**: *„Kus asuvad hetkel trammid 1,5 km raadiuses Viru väljakust?“*
  ```json
  { "transport_type": "tram", "near_lat": 59.4369, "near_lng": 24.7535, "radius_meters": 1500, "limit": 10 }
  ```
- **Näide 2**: *„Leia buss nr 8 lähimad sõidukid Oblika tee peatuse juures“*
  ```json
  { "route_num": "8", "near_stop": "Oblika tee", "radius_meters": 3000, "limit": 5 }
  ```

---

## MCP ressursid ja promptid

### Ressursid
- `ui://tlntransport/map.html` — interaktiivne reaalajas kaardi MCP App UI (kuvatakse automaatselt vestlusaknas tööriistade `get_departures`, `get_vehicle_locations`, `get_route_details`, `plan_trip`, `get_nearby_stops` ja `geocode_address` tulemuste juures).
- `tallinn://stops/summary` — registreeritud peatuste ja aktiivsete SIRI koodide statistika.
- `tallinn://routes/summary` — Tallinna bussi-, trammi- ja trolliliinide arvud.
- `tallinn://fleet/status` — hetkel tänavatel liikuvate sõidukite arv transpordiliikide kaupa.
- `tallinn://delays/summary` — reaalajas sõlmpeatuste graafikuseis (graafikus olevate sõidukite osakaal, keskmine hälve ja suurimad hilinejad).

### Promptid
- `commute_assistant(origin, destination)` — suunab AI assistendi teekonda planeerima (`plan_trip` + `get_departures` kaardilinkidega).
- `catch_next_bus(stop_or_address, route_num)` — suunab kontrollima järgmise sõiduki saabumisaega, graafikuhälvet, hetkepeatust ja asukohta kaardil.

---

## Tehniline dokumentatsioon

Põhjaliku arhitektuuri, andmemudelite ja sobitusalgoritmi kirjelduse leiab failist **[AGENTS.md](AGENTS.md)**.
