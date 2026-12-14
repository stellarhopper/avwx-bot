# Icing fixtures

Captured together at 2026-12-14 04:53:55Z (`ICING_TIME` in the tests), when
moderate icing G-AIRMETs covered Missouri/Illinois (moving onto KSTL by the
12 h forecast) and Pennsylvania (over KIPT throughout), with icing PIREPs
near both.

- `gairmet_zulu_f{0,3,6,9,12}.json`: `/api/data/gairmet?type=zulu&fore=N`
- `pirep_kstl.json`, `pirep_kipt.json`: `/api/data/pirep?id=…&distance=100&age=3`
- `metar.json`, `stationinfo.json`: KSTL and KIPT
- `taf.json`: the KSTL and KIPT TAFs in force then (issued 03:06–03:10Z),
  from `/api/data/taf?ids=KSTL,KIPT&date=2026-12-14T04:53:55Z`
- `pirep_clouds_kcmh.json`: `/api/data/pirep?id=KCMH&distance=200&age=6` at
  05:41Z, a separate capture for PIREP cloud tops (none of the others report any)
- `airsigmet.json`: `/api/data/airsigmet` (no icing SIGMET was in force)
- `openmeteo_fzlvl_*.json`: `api.open-meteo.com/v1/gfs?hourly=freezing_level_height&forecast_days=2`

The 24 Oct fixtures one level up predate this; AWC keeps only 30 days of
G-AIRMETs, so they have forecast hour 3 alone. `../openmeteo_fzlvl.json` is
KBJC's GFS freezing level for 24–25 Oct from Open-Meteo's historical
forecast API, to go with them.
