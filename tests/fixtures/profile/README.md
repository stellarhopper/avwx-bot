# Route-profile fixtures

Captured together at 2026-12-14 06:06–06:08Z (`PROFILE_TIME` in the tests),
along the great circles KLAX → KDEN and KDEN → KCOS. Moderate-icing
G-AIRMETs then covered Utah and western Colorado, under the KLAX → KDEN line.

- `openmeteo_levels.json`: `api.open-meteo.com/v1/gfs` for 26 points (every
  ~40 nm KLAX → KDEN, every ~10 nm KDEN → KCOS), hourly 06Z–23Z on 14 Dec:
  `temperature_2m` and, at each of 1000–300 hPa, `temperature`,
  `cloud_cover`, `wind_speed` (kn), `wind_direction` and
  `geopotential_height`. The tests serve each requested point the nearest
  of these, so the reply's shape is real and points near the line get their
  own data.
- `elevation.json`: `api.open-meteo.com/v1/elevation` every 2 nm along both
  lines, stored as `[lat, lon, metres]` rows (407); served the same way,
  nearest row per requested point.
- `gairmet_ice_f{0,3,6,9,12}.json`:
  `aviationweather.gov/api/data/gairmet?type=zulu&hazard=ice&fore=N`.
