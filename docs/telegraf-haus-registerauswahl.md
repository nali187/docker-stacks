# telegraf-haus – Registerauswahl (freigegeben 2026-12-03)

Stand: 2026-12-03 · Grundlage: alte `telegraf/telegraf.conf`, `telegraf3/telegraf.d/*` (jetzt `telegraf-haus/`),
Dashboard „thermische Energie aktuell“, InfluxDB2-Tasks 1.1–3.1, `pymodbus_nibe`.

## Legende

| Code | Bedeutung |
|---|---|
| **D** | im Dashboard verwendet |
| **T** | in einem Calc-Task verwendet (muss für Stufe A „1:1-Nachbau“ bleiben) |
| **R** | vom Nibe-Regler gelesen/geschrieben |
| **P** | neu/zusätzlich: Plausibilisierung bzw. COP v2 (Stufe B) |
| **S** | statischer Wert / Konfiguration → streichen |
| **X** | Duplikat, ungenutzt oder nicht vorhandene Hardware → streichen |
| **?** | Bedeutung/Wertebereich am echten Datenbestand prüfen, bevor endgültig entschieden wird |

## Nachtrag 2026-12-03 (nach erstem verify.sh)

- `exclude_register_type_tag = true` in allen Modbus-Plugins: sonst schreibt Telegraf Input- und
  Holding-Register desselben Slaves als **getrennte Zeilen** (wp hatte 2 Zeilen je Zeitpunkt, je 50 % NULL).
- Entfernt, da laut Daten leer/konstant: 398 BE6 (=0, kein Zähler), 1482 BT29 (=0), 413 Sollwert EEV (=0),
  2408 Stromaufnahme Komponenten (=0,01 konstant), 2727 Istleistung (=0).
- Noch 1 Woche beobachten: 555 BT84 (läuft ~0,3–0,4 K unter BT16), 1806 `leistung_ep14` (8–9, Einheit unklar).
- Bestätigt: 1903 `verdichterstrom` 4,8–5,2 A bei ~3 kW → plausibel, bleibt.
- Smartmeter-Vorzeichen geklärt: `wirkleistung` > 0 = Netzbezug (Import-Zähler steigt, Export konstant).

## Neue Measurement-Struktur (= spätere Tabellen in TimescaleDB)

| Measurement | Inhalt | Warum so |
|---|---|---|
| `wp` | **alle** SMO-S40/EB101-Register (Input + Holding) außer Heizkreise | BF1, BT12, BT3, Prio, Verdichterfrequenz, Enteisung landen in **derselben Zeile** → Wärmeleistung pro 10-s-Zeile rechenbar |
| `heizkreis` | Klimatisierungssystem 2 + 3, Tag `kreis = 2/3` | eine Tabelle, gleiche Spalten, einfach filterbar |
| `gen24` / `gen24_smartmeter` / `symo` | Fronius | wie bisher |
| `shelly_heizraum` | Shelly Pro 3EM | Name sagt, was gemessen wird (Heizraum gesamt, nicht WP) |
| `uvr1611` | TA CMI | wie bisher, Feldnamen snake_case |

Intervalle: Modbus 10 s, CMI 30 s (solange alter Telegraf parallel läuft).

---

## 1. Wärmepumpe – Measurement `wp` (SMO S40, slave 1)

### Input-Register

| Adr. | Feld neu | Entsch. | Grund |
|---|---|---|---|
| 1 | `aussentemp_bt1` | ✅ | T (AT 1m) |
| 9 | `ww_bt6` | ✅ | D |
| 37 | mittlere Außentemp BT1 | ❌ | X – aus BT1 rechenbar |
| 39 | `ext_vorlauf_bt25` | ✅ | D, R |
| 40 | `volumenstrom_bf1` | ✅ | T (Wärmeleistung) |
| 72 | `zusatzheizung_bt63` | ✅ | P – Zusatzheizung erkennen |
| 398 | `energiezaehler_be6` | ? | nur sinnvoll, wenn ein Zähler an BE6 hängt – sonst konstant 0 → prüfen |
| 1017 | `ber_vorlauf_ks1` | ✅ | D |
| 1025 | `zh_betriebszeit` | ✅ | P – ZH-Laufzeit (JAZ) |
| 1028 | `prio` | ✅ | T, R (10 Aus / 20 WW / 30 Heizen) |
| 1475 | `ruecklauf_bt3` | ✅ | T |
| 1478 | `vorlauf_bt12` | ✅ | T, R |
| 400 | `alarm_aussenluftwp` | ✅ | Diagnose, billig |
| 401 | Ventilatordrehzahl | ❌ | X – 557 (U/min) behalten |
| 402 / 403 | max/min Ventilatordrehzahl | ❌ | S |
| 404 / 405 | `max_/min_verdichterdrehzahl` | ✅ | R – dynamische Grenzen vs. Hz-Cap des Reglers |
| 406 | `waermeleistung_nibe` | ✅ | P – Nibe-eigene Wärmeleistung als Gegencheck zu BF1×ΔT |
| 407 | `zeit_bis_enteisung` | ✅ | D |
| 408 | `enteisung_index` | ✅ | D |
| 409 | `ueberhitzung_ref_eev` | ✅ | Kältekreis/Tuning |
| 410 | `ueberhitzung_eev` | ✅ | Kältekreis/Tuning – direkter Superheat-Wert der Nibe |
| 411, 412, 414, 415 | EEV-Fehler-/PV-Terme | ❌ | X – Regelinterna |
| 413 | `sollwert_eev` | ✅ | Kältekreis/Tuning |
| 416 | `oeffnung_eev` | ✅ | Kältekreis/Tuning |
| 417–424 | EVI-Block | ❌ | X – in telegraf3 schon entfernt, nicht ausgewertet |
| 550 | `niederdruck_bp8_dew` | ✅ | D (Superheat-Panel) |
| 551 | `hochdruck_bp9_dew` | ✅ | P – Kondensationstemp. (Carnot-Gütegrad) |
| 552–554 | Einspritzung / EVI-Druck | ❌ | X – EVI, nicht ausgewertet |
| 555 | Verdampfer BT84 | ? | Duplikat zu BT16 (1622)? – 1 Woche beide vergleichen, dann einen streichen |
| 556 | Ventilatorstatus | ❌ | X |
| 557 | `ventilator_upm` | ✅ | Abtau-/Effizienzanalyse |
| 698, 707 | „zulassen“-Flags | ❌ | S |
| 922 | Überhitzung Ref EEV 2 | ❌ | X |
| 1008, 1009, 1451–1453 | Phase, Index, Version, Typ, Größe | ❌ | S |
| 1479 | `heissgas_bt14` | ✅ | D |
| 1480 | `fluessigkeit_bt15` | ✅ | D |
| 1481 | `sauggas_bt17` | ✅ | D |
| 1482 | `verdichterfuehler_bt29` | ✅ | Diagnose |
| 1484 | `verdichterstatus` | ✅ | P – „Verdichter läuft“ für Wärmezuordnung |
| 1485, 1486 | Zeit bis Start, Relaisstatus | ❌ | X |
| 1489 | `verdichter_starts` | ✅ | D |
| 1491 | `verdichter_betriebszeit` | ✅ | D |
| 1493 | `verdichter_betriebszeit_ww` | ✅ | Aufteilung Heizen/WW |
| 1575 | `waerme_ww_inkl_zh` (Zähler) | ✅ | P – Nibe-Wärmezähler (Gegencheck Tagesenergie) |
| 1583 | `waerme_ww_verdichter` (Zähler) | ✅ | P |
| 1585 | `waerme_heizen_verdichter` (Zähler) | ✅ | P |
| 1621 | `aussenluft_bt28` | ✅ | P – Lufttemp. **an der Außeneinheit**, physikalisch relevanter für COP als BT1 |
| 1622 | `verdampfer_bt16` | ✅ | D |
| 1636 | `ladepumpe_gp12` | ✅ | D |
| 1793, 1795, 1797–1799 | EP15-Block | ❌ | X – zweites Verdichtermodul nicht vorhanden (?) |
| 1800 | BP4 unbearbeitet | ❌ | X |
| 1802 | `niederdruck_bp8` (bar) | ✅ | D |
| 1803 | `verdichterfrequenz` | ✅ | D, R, P (Verdichter läuft) |
| 1804 | `schutzmodus` | ✅ | Diagnose |
| 1805 | `enteisung` | ✅ | D, R, P (Abtauung sauber erkennen) |
| 1806 | `leistung_ep14` | ? | Einheit unklar – prüfen, ggf. Gegencheck Stromaufnahme |
| 1853 | angef. Frequenz EP15 | ❌ | X |
| 1854 | `verdichterfrequenz_soll` | ✅ | R – Soll vs. Ist |
| 1902 | Niederdrucksensor roh | ❌ | X |
| 1903 | `verdichterstrom` | ? | vermutlich Strom (A) → Gegencheck zu 2305 |
| 1967 | `temp_inverter` | ✅ | Diagnose |
| 1968 | Ventilatordrehzahl EP14 | ❌ | X – 557 |
| 1975 | `alarmnummer` | ✅ | Diagnose |
| 2147 | Version Inverter | ❌ | S |
| 2176 | Istleistung_1 | ❌ | X (?) – Duplikat 2727 |
| 2178 | Ø Gesamtleistung EME20 | ❌ | X – EME20 vermutlich nicht verbaut |
| 2180 | Gesamtenergie (INT16!) | ❌ | X – läuft bei 3276,7 über |
| 2195 | `alarm_klasse_1` | ✅ | Diagnose |
| 2283 | `energielog_waerme_heizen_h` | ✅ | P – Nibe-Stundenwerte als Gegencheck COP/h |
| 2285 | `energielog_waerme_ww_h` | ✅ | P |
| 2291 | `energielog_strom_heizen_h` | ✅ | P |
| 2293 | `energielog_strom_ww_h` | ✅ | P |
| 2299 | `energielog_strom_zh_heizen_h` | ✅ | P – Heizstab in JAZ |
| 2301 | `energielog_strom_zh_ww_h` | ✅ | P |
| 2305 | `stromaufnahme` | ✅ | **T – Stromquelle des COP** |
| 2408 | `stromaufnahme_komponenten` | ✅ | P – Gegencheck zu Shelly (Pumpen) |
| 2413, 2421 | EEV Mode/State | ❌ | X |
| 2727 | `istleistung` | ? | gegen 2305 vergleichen; wenn identisch → streichen |

### Holding-Register

| Adr. | Feld neu | Entsch. | Grund |
|---|---|---|---|
| 11 | `gradminuten` | ✅ | D |
| 5298 | `hz_cap_regler` (Sperrbereich 1 unten) | ✅ | D, **R – Schreibregister des Reglers** |
| 5300 | `sperrbereich_1_oben` | ✅ | D |
| 5297, 5299 | Sperrbereich 2 | ❌ | X |
| 3028 | Elektropatrone Reserve | ❌ | S |

## 2. Heizkreise – Measurement `heizkreis` (Tag `kreis`)

| Adr. KS2 / KS3 | Feld | Entsch. | Grund |
|---|---|---|---|
| 4 / 3 | `vorlauf` | ✅ | D |
| 77 / 76 | `ruecklauf` | ✅ | D (alte Config nannte das fälschlich „BT2“, ist BT3) |
| 1016 / 1015 | `ber_vorlauf` | ✅ | D |
| 2401 / 2402 | `mischer_signal` | ✅ | D |
| 1032 / 1031 | `mischer_modus` | ✅ | Diagnose |
| 1825 / 1824 | `status` | ✅ | Diagnose |
| 1056 / 1055 | externe Justierung | ❌ | S |

## 3. Fronius

Im Dashboard aktuell **nicht** verwendet; Tasks 1.6–1.8 schreiben in `Berechnung`, das nichts anzeigt.
Behalten wird ein schlanker Satz für spätere Eigenverbrauchs-/„WP aus PV“-Auswertungen.

**Gen24 (slave 1):** ✅ AC-Leistung, AC-Energie (Zähler), Gehäusetemp, Betriebsstatus, Ereignis-Bitmaske,
String 1/2 (V, W, Wh), Batterie laden/entladen (W, Wh), SoC, Batteriestatus + zugehörige SF.
❌ Netzfrequenz (X), DC-Spannung SF nur falls Spannungen bleiben.

**Smartmeter (slave 200):** ✅ Wirkleistung gesamt + L1–3, Import-/Export-Zähler + SF. ❌ Netzfrequenz (X).

**Symo:** ✅ AC-Leistung, AC-Energie, Status, String 1/2 (V, W, Wh) + SF. ❌ Netzfrequenz, Gehäusetemp (X).

Hinweis: Symo schläft nachts → Modbus-Timeouts sind normal und erzeugen dann bewusst keine Zeilen.

## 4. Shelly Pro 3EM – `shelly_heizraum` + `shelly_heizraum_energie` (HTTP statt Modbus)

Firmware 1.0.7 beantwortet Modbus-Funktion 4 mit „illegal function“ (Modbus laut
`Modbus.GetConfig` aktiv, unabhängig vom Lesemuster). Daher komplett über HTTP-RPC:

| Quelle | Feld | Spalte | Takt |
|---|---|---|---|
| `EM.GetStatus` | `total_act_power` | `wirkleistung` (W) | 10 s |
| `EM.GetStatus` | `a/b/c_voltage` | `l1/l2/l3_spannung` (V) | 10 s |
| `EM.GetStatus` | `a/b/c_act_power` | `l1/l2/l3_wirkleistung` (W) | 10 s |
| `EMData.GetStatus` | `total_act` | `energie_bezug` (Wh, perpetual) | 60 s |
| `EMData.GetStatus` | `total_act_ret` | `energie_rueck` (Wh, ≈ 0) | 60 s |

Nebenbefund: Im alten Pfad (InfluxDB2, Bucket Shelly) kommen seit ~2 Monaten keine Daten an;
der alte telegraf meldet dazu keine Fehler → vermutlich fragt dessen Pi-Config den Shelly nicht mehr ab.

## 5. TA UVR1611 / CMI – Measurement `uvr1611` (60 s, vorerst deaktiviert)

CMI erlaubt laut TA-Doku nur 1 Abfrage/Minute. Aktivierung erst nach Abschalten des alten telegraf
(`telegraf-haus/telegraf.d/10_uvr1611.conf.aus` → `.conf`).

Ein einziger HTTP-Request – jedes Feld kostet praktisch nichts. **Alle bisherigen Kanäle bleiben**
(16 Eingänge, Ausgänge 0/1/5/6 analog+digital, Umschaltventile 7/8), Namen snake_case:

`kollektor_1`, `kollektor_1_vl_nach_wt`, `kollektor_1_vl_vor_wt`, `puffer_oben/mitte/unten`,
`kollektor_2`, `puffer_flexmaster_vl/rl/volumenstrom`, `flexmaster_oben/mitte/unten`,
`kollektor_2_vl/rl/volumenstrom`, `pumpe_solar_1/2_analog/digital`,
`ladepumpe_flexmaster_analog/digital`, `ladepumpe_speicher_analog/digital`,
`ventil_flexmaster_mitte`, `ventil_flexmaster_oben`.

Offener Punkt K1: Laut Paul steht bei den Umschaltventilen immer eines auf 1. Wird in Stufe A per
Abfrage geprüft (Minuten mit Volumenstrom > 0 und beiden Ventilen = 0 müssen ≈ 0 sein) – sonst geht
Solarwärme in der Statistik verloren.

## 6. Zuordnung alt → neu (für Ziel 4)

Wird beim Umsetzen als eigene Tabelle `docs/feldmapping-influx2.csv` mitgeschrieben
(alter Bucket / Measurement / Origin / Feldname → neue Tabelle / Spalte / Skalierung).

## Bilanz

| Gerät | bisher (v1) | neu |
|---|---|---|
| Wärmepumpe/SMO | 109 | 61 (davon 5 „?“) |
| Heizkreise | 14 | 12 |
| Fronius gesamt | 306 (inkl. Nameplate/Settings/Controls) | ~40 |
| Shelly | 18 | 9 |
| UVR1611 | 26 | 26 |
