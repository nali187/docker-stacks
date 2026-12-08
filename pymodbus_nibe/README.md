# nibe-frequenz-regler

Externer Regler für die NIBE SMO S40: begrenzt die Verdichterfrequenz nach oben,
indem er den Sperrbereich 1 unten (Holding 5298) als Hz-Deckel schreibt.
PID auf BT12 (1478) gegen den berechneten Vorlauf (1017), Takt 30 s.

| Datei | Inhalt |
|---|---|
| `regler_pid.py` | Regler |
| `config.json` | Kappe je Außentemperatur-Band (min/max Hz, WW) |
| `Dockerfile` | Image mit pymodbus 3.5.2 (kein `pip install` beim Start mehr) |
| `docker-compose.yml` | Stack, alle Parameter als Umgebungsvariablen |

Bis 2026-12-08 lag der Code nur auf dem Pi unter `/srv/docker/nibe-frequenz-regler`.
Seither kommt er aus dem Repo. Der alte Ordner bleibt als Rückfallebene liegen,
`log/` darin wird weiter genutzt.

## Fail-safe

- `docker stop` / Redeploy / Absturz: Der Regler schreibt beim Beenden 85 Hz, die NIBE regelt dann selbst.
- 10 Fehlzyklen in Folge (≈ 5 min ohne Modbus): Er versucht, 85 Hz zu schreiben, danach alle 5 min erneut.
- Fällt der ganze Pi aus, hilft das nicht. Dafür gibt es den optionalen Ping (`HC_PING_URL`, z. B. healthchecks.io):
  Bleibt er aus, kommt eine Mail.

## Code ändern

Nach jeder Änderung an `regler_pid.py` oder `config.json` den Image-Tag in
`docker-compose.yml` hochzählen (`…:2026-12-08a` → `…b`). Sonst nimmt docker compose das alte Image.
Dann in Portainer „Pull and redeploy“ **ohne** „Re-pull image“: Der Schalter sucht das Image auf
Docker Hub, wo es nicht existiert („pull access denied“), weil es lokal gebaut wird.

## Prüfen nach Deploy

```
docker logs nibe-frequenz-regler 2>&1 | grep -E 'Failsafe:|<-|WARN|ERROR' | tail -20
```
Erwartet: eine Zeile `Failsafe: enable=True …`, danach `5298 <- … Hz`, keine `OUTDOOR read`-Fehler.

Test Fail-safe: `docker stop nibe-frequenz-regler`, danach `docker logs nibe-frequenz-regler 2>&1 | tail -3` zeigt
`FAILSAFE (Programmende): 5298 <- 85 Hz`. Dann `docker start nibe-frequenz-regler`.
