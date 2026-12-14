"""Model forecasts from Open-Meteo: winds aloft, the freezing level, and
soundings and terrain for route profiles.

NOAA retired the FB winds-aloft forecast with the NAM model in November 2026,
so winds aloft come from here for good. The model is Open-Meteo's NCEP blend
(MODELS): the HRRR, 3 km and run every hour, for about the first two days
over the US, then the GFS out to 16 days, and the GFS alone elsewhere. The
blend is pinned so a change to Open-Meteo's default can't change the source
unnoticed. NOAA plans to replace the HRRR with the RRFS; when it does, the
blend moves to RRFS and MODEL should say so. (Open-Meteo has the RRFS on its
own too, but it ingests only its 6-hourly runs, so for the first two days the
HRRR is fresher.)

Winds come on pressure levels. Each is placed at its standard-atmosphere
pressure altitude, and the FB's altitudes are interpolated between them, as a
vector, by `windsaloft.interpolate`. As in the FB, levels within 1,500 ft of
the ground are left out (the model reports winds underground too).

Free use is 600 calls a minute and 10,000 a day, weighted: each location
costs a call per ten variables. A winds table is 36 variables, so about four
calls a site, and only the sites or points asked for are fetched (the FB's
163 sites in one request would be the whole minute's allowance). A sounding
for the route profile is about seven calls a location, and a terrain point
one. Forecasts are cached for three hours; terrain never changes and is
cached for a week.

The freezing level at a point, hour by hour, is for the icing card: no
official product gives it that finely (G-AIRMET freezing levels are contours
4,000 ft apart).
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .. import clock

from ..hazards import fb_sites
from .http import Http, SourceError
from .windsaloft import Forecast, Wind, interpolate

FT_PER_M = 3.28084

URL = "https://api.open-meteo.com/v1/gfs"
TTL_MODEL_WINDS = 3 * 3600
MODELS = "ncep_gfs_seamless"
MODEL = "HRRR/GFS models (Open-Meteo)"
SHORT = "HRRR/GFS model"  # for "(... model)" after a figure
PRESSURE_LEVELS_HPA = (900, 850, 800, 750, 700, 650, 500, 400, 300, 250, 200, 150)
FB_LEVELS_FT = (3000, 6000, 9000, 12000, 18000, 24000, 30000, 34000, 39000)
# The FB leaves out levels within 1,500 ft of the station.
GROUND_CLEARANCE_FT = 1500
# Below 5 kt the FB said light and variable (9900); so does the table.
LIGHT_KT = 5
MAX_FORECAST_DAYS = 16

# Soundings: every model level from near sea level to about FL300. Between 1000
# and 500 hPa they're 1,000-2,500 ft apart.
SOUNDING_LEVELS_HPA = (1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300)
SOUNDING_VARIABLES = ("temperature", "cloud_cover", "wind_speed", "wind_direction", "geopotential_height")
ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
ELEVATION_BATCH = 100  # the API's limit per request
TTL_TERRAIN = 7 * 24 * 3600


@dataclass(frozen=True, slots=True)
class FreezingLevels:
    """The model's 0°C level above sea level, hourly. A level at or below the
    model's ground means it's freezing at the surface."""

    hours: list[tuple[datetime, int]]
    ground_ft: int  # the model's terrain height there, not the airport's
    model: str = MODEL

    def at(self, when: datetime) -> int | None:
        """The level at the hour nearest `when`, if within the hour."""
        best = min(self.hours, key=lambda h: abs(h[0] - when), default=None)
        if best is None or abs(best[0] - when) > timedelta(minutes=60):
            return None
        return best[1]


@dataclass(frozen=True, slots=True)
class ModelLevel:
    """One model pressure level over a point."""

    hpa: int
    height_ft: float  # geopotential height above sea level: where the level really is
    temp_c: float | None
    cloud_pct: float | None  # Open-Meteo's estimate from the level's humidity
    wind_dir: float | None
    wind_kt: float | None


@dataclass(frozen=True, slots=True)
class Sounding:
    """The model atmosphere over one point at one time, lowest level first.
    Levels below the ground are left out: the model reports them, but
    they're extrapolated, not air anyone flies in."""

    time: datetime
    ground_ft: float  # the terrain height Open-Meteo uses at the point
    surface_temp_c: float | None  # 2 m above the ground
    levels: tuple[ModelLevel, ...]


def pressure_altitude_ft(hpa: float) -> float:
    return 145366.45 * (1 - (hpa / 1013.25) ** 0.190284)


class OpenMeteo:
    def __init__(self, http: Http) -> None:
        self.http = http

    async def winds_aloft(self, sites: Iterable[str], when: datetime) -> Forecast:
        """The winds table at the named sites (FB idents, like DEN) for the
        hour nearest `when`."""
        known = fb_sites()
        idents = sorted({s.upper() for s in sites if s and s.upper() in known})
        if not idents:
            raise SourceError("There's no winds-aloft site by that name.")
        hour = _hour(when)
        entries = await self._wind_levels([known[s] for s in idents], hour, hour)
        forecast = Forecast(valid=hour, model=MODEL)
        for ident, entry in zip(idents, entries):
            levels = _site(entry, _stamp(hour))
            if levels:
                forecast.sites[ident] = levels
        if not forecast.sites:
            raise SourceError("The model winds don't reach that time yet.")
        return forecast

    async def winds_at(self, points: list[tuple[float, float]], times: list[datetime]) -> list[dict[int, Wind]]:
        """The winds table at each point for the hour nearest its time, as
        for a flight's legs. A point the model doesn't reach comes back empty."""
        hours = [_hour(t) for t in times]
        entries = await self._wind_levels(points, min(hours), max(hours))
        return [_site(entry, _stamp(h)) for entry, h in zip(entries, hours)]

    async def _wind_levels(self, points: list[tuple[float, float]], first: datetime, last: datetime) -> list[dict]:
        # Whole days from today, rather than the exact hours, so that requests
        # through the day share a cache entry.
        today = clock.now().astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        days = max(2, (last - today).days + 1)
        if days > MAX_FORECAST_DAYS:
            raise SourceError("The model winds don't reach that far ahead.")
        variables = [
            f"{v}_{p}hPa" for p in PRESSURE_LEVELS_HPA
            for v in ("wind_speed", "wind_direction", "temperature")
        ]
        params = {
            "latitude": ",".join(f"{lat:.3f}" for lat, _ in points),
            "longitude": ",".join(f"{lon:.3f}" for _, lon in points),
            "hourly": ",".join(variables),
            "models": MODELS,
            "wind_speed_unit": "kn",
            "timezone": "GMT",
            "forecast_days": days,
        }
        if first < today:
            params["past_days"] = 1
        data = await self.http.get_json(URL, params, ttl=TTL_MODEL_WINDS)
        if isinstance(data, dict):  # one location comes back bare, not in a list
            data = [data]
        if not isinstance(data, list) or len(data) != len(points):
            raise SourceError("The model winds came back incomplete.")
        return data

    async def freezing_levels(self, lat: float, lon: float) -> FreezingLevels:
        # Two decimals (about half a mile) so repeat lookups for one airport
        # share a cache entry; the model's grid is far coarser.
        data = await self.http.get_json(
            URL,
            {
                "latitude": f"{lat:.2f}",
                "longitude": f"{lon:.2f}",
                "hourly": "freezing_level_height",
                "models": MODELS,
                "timezone": "GMT",
                "forecast_days": 2,
            },
            ttl=TTL_MODEL_WINDS,
        )
        return parse_freezing_levels(data)


    async def soundings(
        self, points: list[tuple[float, float]], start: datetime, end: datetime, *, top_hpa: int = 300,
    ) -> list[list[Sounding]]:
        """Hourly soundings from `start` to `end` (UTC, widened to whole
        hours) at each point, up to the `top_hpa` level. One request for all
        the points."""
        levels = [p for p in SOUNDING_LEVELS_HPA if p >= top_hpa]
        variables = ["temperature_2m"] + [f"{v}_{p}hPa" for p in levels for v in SOUNDING_VARIABLES]
        first = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        last = end.astimezone(timezone.utc)
        if last.replace(minute=0, second=0, microsecond=0) != last:
            last = last.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        data = await self.http.get_json(
            URL,
            {
                # Two decimals, as for the freezing level: the grid is coarser.
                "latitude": ",".join(f"{lat:.2f}" for lat, _ in points),
                "longitude": ",".join(f"{lon:.2f}" for _, lon in points),
                "hourly": ",".join(variables),
                "models": MODELS,
                "wind_speed_unit": "kn",
                "timezone": "GMT",
                "start_hour": f"{first:%Y-%m-%dT%H:00}",
                "end_hour": f"{last:%Y-%m-%dT%H:00}",
            },
            ttl=TTL_MODEL_WINDS,
        )
        if isinstance(data, dict):  # one location comes back bare, not in a list
            data = [data]
        if not isinstance(data, list) or len(data) != len(points):
            raise SourceError("The model soundings came back incomplete.")
        return [parse_soundings(entry, levels) for entry in data]

    async def elevations(self, points: list[tuple[float, float]]) -> list[float | None]:
        """Terrain height in feet at each point (Copernicus 90 m DEM)."""
        batches = [points[i:i + ELEVATION_BATCH] for i in range(0, len(points), ELEVATION_BATCH)]
        replies = await asyncio.gather(*(
            self.http.get_json(
                ELEVATION_URL,
                {"latitude": ",".join(f"{lat:.4f}" for lat, _ in batch),
                 "longitude": ",".join(f"{lon:.4f}" for _, lon in batch)},
                ttl=TTL_TERRAIN,
            )
            for batch in batches
        ))
        out: list[float | None] = []
        for batch, reply in zip(batches, replies):
            values = reply.get("elevation") if isinstance(reply, dict) else None
            if not isinstance(values, list) or len(values) != len(batch):
                raise SourceError("The terrain heights came back incomplete.")
            out += [v * FT_PER_M if _number(v) else None for v in values]
        return out


def parse_soundings(entry, levels=SOUNDING_LEVELS_HPA) -> list[Sounding]:
    if not isinstance(entry, dict):
        raise SourceError("The model soundings came back in an unexpected shape.")
    hourly = entry.get("hourly") or {}
    ground_ft = (entry.get("elevation") or 0) * FT_PER_M
    out = []
    for i, stamp in enumerate(hourly.get("time") or []):
        try:
            when = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        found = []
        for p in levels:
            height = _at(hourly, f"geopotential_height_{p}hPa", i)
            if not _number(height) or height * FT_PER_M < ground_ft:
                continue
            found.append(ModelLevel(
                p, height * FT_PER_M,
                *(v if _number(v) else None for v in (
                    _at(hourly, f"temperature_{p}hPa", i), _at(hourly, f"cloud_cover_{p}hPa", i),
                    _at(hourly, f"wind_direction_{p}hPa", i), _at(hourly, f"wind_speed_{p}hPa", i),
                )),
            ))
        surface = _at(hourly, "temperature_2m", i)
        if found:
            out.append(Sounding(when, ground_ft, surface if _number(surface) else None,
                                tuple(sorted(found, key=lambda lv: lv.height_ft))))
    if not out:
        raise SourceError("The model gave no soundings there.")
    return out


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parse_freezing_levels(data) -> FreezingLevels:
    if not isinstance(data, dict):
        raise SourceError("The model freezing level came back in an unexpected shape.")
    hourly = data.get("hourly") or {}
    hours = []
    for stamp, metres in zip(hourly.get("time") or [], hourly.get("freezing_level_height") or []):
        if metres is None:
            continue
        try:
            when = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        hours.append((when, round(metres * FT_PER_M)))
    if not hours:
        raise SourceError("The model gave no freezing level there.")
    return FreezingLevels(hours, round((data.get("elevation") or 0) * FT_PER_M))


def _hour(when: datetime) -> datetime:
    """The model hour nearest a time, in UTC."""
    t = when.astimezone(timezone.utc)
    return t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1 if t.minute >= 30 else 0)


def _stamp(hour: datetime) -> str:
    return f"{hour:%Y-%m-%dT%H:00}"


def _site(entry: dict, stamp: str) -> dict[int, Wind]:
    hourly = entry.get("hourly") or {}
    try:
        i = hourly["time"].index(stamp)
    except (KeyError, ValueError):
        return {}
    ground_ft = (entry.get("elevation") or 0) * FT_PER_M
    by_pressure: dict[int, Wind] = {}
    for p in PRESSURE_LEVELS_HPA:
        alt = round(pressure_altitude_ft(p))
        speed = _at(hourly, f"wind_speed_{p}hPa", i)
        direction = _at(hourly, f"wind_direction_{p}hPa", i)
        temp = _at(hourly, f"temperature_{p}hPa", i)
        if speed is None or direction is None or alt < ground_ft:
            continue
        by_pressure[alt] = Wind(alt, round(direction) % 360 or 360, round(speed),
                                round(temp) if temp is not None else None)
    out: dict[int, Wind] = {}
    for level in FB_LEVELS_FT:
        if level < ground_ft + GROUND_CLEARANCE_FT:
            continue
        w = interpolate(by_pressure, level)
        if w is None:
            continue
        if w.light_variable or w.speed_kt < LIGHT_KT:
            w = Wind(level, None, 0, w.temp_c)
        out[level] = Wind(level, w.direction, w.speed_kt, w.temp_c)
    return out


def _at(hourly: dict, key: str, i: int) -> float | None:
    values = hourly.get(key)
    if not values or i >= len(values):
        return None
    return values[i]
