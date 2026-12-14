"""The atmosphere along a planned flight, as a vertical slice.

The nav log says where the aircraft will be and when. This takes a column at
the departure, one every hour or less along the way, and one at each landing,
and in each puts the atmosphere at that place at that time: the model sounding
(temperature, cloud cover and wind on pressure levels), interpolated between
the model hours either side. Over that goes the official G-AIRMET icing
forecast for that time and place, and under it the terrain along the line.

The sources differ in kind, and each is named wherever it's shown:

- **The HRRR/GFS models via Open-Meteo** (HRRR for about two days, then
  GFS; see sources/openmeteo.py) are model data, not an official forecast.
  Cloud cover on a pressure level is the GFS's own, but Open-Meteo estimates
  the HRRR's from the level's humidity. The levels are 1,000-2,500 ft apart,
  so a thin layer can fall between them.
  Heights are the levels' real (geopotential) heights, so they sit right
  against the terrain.
- **G-AIRMET Zulu** is the official icing forecast, in snapshots every 3 hours
  out to 12. Later columns have only the model.
- **Terrain** is Open-Meteo's elevation API (90 m DEM) at up to
  TERRAIN_POINTS points on the line. Peaks between samples, or off to the
  side, aren't in it: it shows the shape of the ground, not obstacle
  clearance.

Open-Meteo's free use is 600 calls a minute and 10,000 a day, and a sounding
costs about seven calls a column and terrain one a point. So there are about
TARGET_COLUMNS columns, not one every few miles, and a long route costs about
300 calls.

`attention()` picks out in code what a pilot should notice, so the chat
repeats it rather than working it out from numbers.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import icing as icing_mod
from . import route as route_mod
from .sources.awc import Awc, IcingArea
from .sources.http import SourceError
from .sources.openmeteo import MODEL, SHORT, ModelLevel, OpenMeteo, Sounding, pressure_altitude_ft
from .wx import geo
from .wx.navlog import NavLog

# Column spacing: the shortest of these that gives about TARGET_COLUMNS, and
# never more than an hour apart.
STEPS_MIN = (10, 15, 20, 30, 60)
TARGET_COLUMNS = 12
# Past this many, hourly columns would make the chart unreadably narrow (and
# cost a lot of model calls), so they're spaced further.
MAX_COLUMNS = 24
TERRAIN_POINTS = 200
TERRAIN_MIN_SPACING_NM = 1.0
# A column within this of a route point is that point.
AT_POINT_NM = 3
PLACE_NM = 40  # naming a column by the airport it's near
# A level at least this cloudy counts as in cloud.
CLOUD_PCT = 50
# Cloud between these temperatures is where airframe icing is found.
ICING_WARM_C, ICING_COLD_C = 0, -20
TERRAIN_CLEARANCE_FT = 2000
# The chart's ceiling is this far above the cruise altitude or the terrain.
HEADROOM_FT = 6000
MIN_TOP_FT, MAX_TOP_FT = 12000, 30000
# The time a column's sounding may be from the nearest model hour when only
# one side is available.
MODEL_REACH = timedelta(minutes=90)


@dataclass(frozen=True, slots=True)
class Segment:
    """A stretch of the flight flown straight at one ground speed."""

    start: datetime
    end: datetime
    from_nm: float  # distance along the route at each end
    to_nm: float
    a: tuple[float, float]
    b: tuple[float, float]


@dataclass(frozen=True, slots=True)
class Mark:
    """A route point, where it falls on the chart."""

    ident: str
    distance_nm: float
    eta: datetime
    kind: str  # airport | fix | navaid | pass | coordinates
    lands: bool


@dataclass(frozen=True, slots=True)
class IcingLayer:
    """A G-AIRMET icing area over a column at its time."""

    area: IcingArea
    base_ft: float
    top_ft: float


@dataclass
class Column:
    time: datetime
    position: tuple[float, float]
    distance_nm: float
    place: str  # KCOS, or the airport it's near
    near_nm: float  # how far that airport is; 0 at a route point
    town: str = ""  # the airport's town, "Daggett, CA"
    sounding: Sounding | None = None
    icing: list[IcingLayer] = field(default_factory=list)
    icing_known: bool = False  # a G-AIRMET snapshot covers this time

    def label(self) -> str:
        if self.near_nm < AT_POINT_NM:
            return self.place
        if not self.place:
            return f"{abs(self.position[0]):.1f}{'N' if self.position[0] >= 0 else 'S'} " \
                   f"{abs(self.position[1]):.1f}{'W' if self.position[1] < 0 else 'E'}"
        return f"near {self.place}"

    def at(self, alt_ft: float) -> Sample | None:
        return sample(self.sounding, alt_ft) if self.sounding else None

    def freezing_ft(self) -> float | None:
        return freezing_level(self.sounding) if self.sounding else None


@dataclass(frozen=True, slots=True)
class Sample:
    """The sounding at one altitude."""

    temp_c: float | None
    cloud_pct: float | None
    wind_dir: float | None  # None below the lowest model level
    wind_kt: float | None


@dataclass
class RouteProfile:
    route: str  # "KLAX → KDEN"
    departure: datetime
    arrival: datetime
    cruise_alt_ft: float
    columns: list[Column]
    marks: list[Mark]
    terrain: list[tuple[float, float]]  # (distance nm, ft)
    terrain_spacing_nm: float
    total_nm: float
    top_ft: int
    generated: datetime
    icing_until: datetime | None  # the last G-AIRMET snapshot's reach
    step_minutes: int
    problems: list[str] = field(default_factory=list)
    model: str = MODEL

    def highest_terrain(self) -> tuple[float, float] | None:
        """(distance, ft) of the highest terrain sample."""
        return max(self.terrain, key=lambda t: t[1], default=None)

    def place_at(self, distance_nm: float) -> str:
        """A name for a spot on the route: the nearest column's."""
        col = min(self.columns, key=lambda c: abs(c.distance_nm - distance_nm))
        return col.label()

    def attention(self, tz) -> list[str]:
        """What to notice, most pressing first. Never empty: the model
        disclaimer is always last."""
        out: list[str] = []
        cruise = self.cruise_alt_ft
        cruise_text = f"{cruise:,.0f} ft"

        # Official icing forecast at the cruise altitude, then elsewhere.
        at_cruise = [c for c in self.columns if any(i.base_ft <= cruise <= i.top_ft for i in c.icing)]
        if at_cruise:
            layers = "; ".join(sorted({icing_mod.layer(i.area) for c in at_cruise for i in c.icing}))
            out.append(f"Moderate icing forecast at the {cruise_text} cruise {_span(at_cruise, tz)} (G-AIRMET: {layers}).")
        else:
            other = [c for c in self.columns if c.icing]
            if other:
                layers = "; ".join(sorted({icing_mod.layer(i.area) for c in other for i in c.icing}))
                out.append(f"Moderate icing forecast along the route but not at the cruise altitude, "
                           f"{_span(other, tz)} (G-AIRMET: {layers}).")

        # In cloud at cruise, by stretches of consecutive columns.
        for run in _runs(self.columns, lambda c: _cloudy(c.at(cruise))):
            temps = [s.temp_c for c in run if (s := c.at(cruise)) and s.temp_c is not None]
            line = f"In cloud at the {cruise_text} cruise {_span(run, tz)}"
            if temps:
                lo, hi = round(min(temps)), round(max(temps))
                line += f", {lo}°C" if lo == hi else f", {lo} to {hi}°C"
                if any(ICING_COLD_C <= t <= ICING_WARM_C for t in temps):
                    line += ": cloud below 0°C, where icing is found"
            out.append(line + f" ({SHORT}).")

        # Freezing level.
        levels = [(c.freezing_ft(), c) for c in self.columns if c.sounding]
        levels = [(ft, c) for ft, c in levels if ft is not None]
        surface = [c for ft, c in levels if ft <= c.sounding.ground_ft + 100]
        aloft = [(ft, c) for ft, c in levels if ft > c.sounding.ground_ft + 100]
        if surface:
            where = "all along the route" if len(surface) == len(self.columns) else \
                "; ".join(_span(run, tz) for run in _runs(self.columns, lambda c: c in surface))
            out.append(f"Below freezing down to the surface {where} ({SHORT}).")
        if aloft and min(ft for ft, _ in aloft) <= cruise:
            low, at = min(aloft, key=lambda lv: lv[0])
            high = max(ft for ft, _ in aloft)
            spread = f"{_feet(low)}" if high - low < 1000 else f"{_feet(low)} to {_feet(high)}"
            out.append(f"Freezing level {spread} where it's above the ground, lowest {_at(at, tz)}; "
                       f"the {cruise_text} cruise is above it ({SHORT}).")

        # A warm layer over freezing air: what freezing rain falls from.
        for c in self.columns:
            warm = warm_layer(c.sounding) if c.sounding else None
            if warm:
                out.append(f"Above-freezing layer from {_feet(warm[0])} to {_feet(warm[1])} over freezing air "
                           f"below, {_at(c, tz)}: precipitation there could fall as freezing rain ({SHORT}).")
                break

        # Terrain.
        high = self.highest_terrain()
        if high is not None:
            d, ft = high
            where = self.place_at(d)
            if ft >= cruise:
                out.append(f"Terrain on the direct line reaches {_feet(ft)} {where}, above the {cruise_text} cruise.")
            elif cruise - ft < TERRAIN_CLEARANCE_FT:
                out.append(f"The {cruise_text} cruise clears the highest terrain on the direct line "
                           f"({_feet(ft)} {where}) by {_feet(cruise - ft)}.")

        if self.icing_until is not None and self.columns and self.columns[-1].time > self.icing_until:
            out.append(f"The G-AIRMET icing forecast reaches only to {_local(self.icing_until, tz)}; "
                       "after that the profile has the model alone.")
        out.append(f"Clouds, temperatures and winds on the profile are from the {self.model}, not an official "
                   "forecast.")
        return out


# ------------------------------------------------------------------ track


def track(points: list[tuple[float, float]], log: NavLog) -> list[Segment]:
    """The flight as straight segments with times, from the nav log. The
    aircraft sits at a stop between landing and the next departure."""
    out: list[Segment] = []
    i, dist = 0, 0.0
    for f in log.flights:
        start = f.departs
        for _ in f.legs:
            a, b = points[i], points[i + 1]
            d = geo.distance_nm(a, b)
            end = log.etas[i + 1]
            out.append(Segment(start, end, dist, dist + d, a, b))
            start, dist, i = end, dist + d, i + 1
    return out


def where(segments: list[Segment], when: datetime) -> tuple[tuple[float, float], float]:
    """(position, distance along the route) at a time."""
    for s in segments:
        if when <= s.end:
            span = (s.end - s.start).total_seconds()
            f = 0.0 if span <= 0 else max(0.0, min(1.0, (when - s.start).total_seconds() / span))
            return geo.intermediate(s.a, s.b, f), s.from_nm + f * (s.to_nm - s.from_nm)
    last = segments[-1]
    return last.b, last.to_nm


def along(segments: list[Segment], distance_nm: float) -> tuple[float, float]:
    """The position a distance along the route."""
    for s in segments:
        if distance_nm <= s.to_nm:
            length = s.to_nm - s.from_nm
            f = 0.0 if length <= 0 else (distance_nm - s.from_nm) / length
            return geo.intermediate(s.a, s.b, max(0.0, min(1.0, f)))
    return segments[-1].b


def column_times(log: NavLog) -> tuple[list[datetime], int]:
    """Times for the columns, and their spacing in minutes: each departure,
    every step after it, and each landing. A departure after a stop is left
    out, since the landing before it is at the same place."""
    flying = sum(f.minutes for f in log.flights)
    n = len(log.flights)
    step = next((s for s in STEPS_MIN if flying / s + n <= TARGET_COLUMNS), STEPS_MIN[-1])
    while True:
        out = []
        for k, f in enumerate(log.flights):
            times, t = [], f.departs
            # A step closer than a third of a step to the landing is crowded out by it.
            while t < f.arrives - timedelta(minutes=step / 3):
                times.append(t)
                t += timedelta(minutes=step)
            times.append(f.arrives)
            out += times if k == 0 else times[1:]
        if len(out) <= MAX_COLUMNS:
            return out, step
        step *= 2


def top_for(cruise_ft: float, terrain_ft: float) -> int:
    """The chart's ceiling, a round 2,000 ft."""
    want = max(cruise_ft, terrain_ft) + HEADROOM_FT
    return int(max(MIN_TOP_FT, min(MAX_TOP_FT, math.ceil(want / 2000) * 2000)))


def top_level(top_ft: float) -> int:
    """The lowest pressure level needed to reach the chart's ceiling: the
    first one above it, for the cells that straddle the top."""
    from .sources.openmeteo import SOUNDING_LEVELS_HPA

    for p in SOUNDING_LEVELS_HPA:
        if pressure_altitude_ft(p) > top_ft + 1000:
            return p
    return SOUNDING_LEVELS_HPA[-1]


# --------------------------------------------------------------- soundings


def interpolate(hours: list[Sounding], when: datetime) -> Sounding | None:
    """The sounding at a time between two model hours, linearly; wind as a
    vector, so 350° and 010° average to north rather than south."""
    before = [s for s in hours if s.time <= when]
    after = [s for s in hours if s.time >= when]
    a = before[-1] if before else None
    b = after[0] if after else None
    if a is None or b is None:
        near = a or b
        return near if near is not None and abs(near.time - when) <= MODEL_REACH else None
    if a.time == b.time:
        return a
    f = (when - a.time) / (b.time - a.time)
    by_hpa = {lv.hpa: lv for lv in b.levels}
    levels = []
    for la in a.levels:
        lb = by_hpa.get(la.hpa)
        if lb is None:
            continue
        direction, speed = _mix_wind(la, lb, f)
        levels.append(ModelLevel(
            la.hpa, _mix(la.height_ft, lb.height_ft, f), _mix(la.temp_c, lb.temp_c, f),
            _mix(la.cloud_pct, lb.cloud_pct, f), direction, speed,
        ))
    return Sounding(when, a.ground_ft, _mix(a.surface_temp_c, b.surface_temp_c, f), tuple(levels))


def _mix(x: float | None, y: float | None, f: float) -> float | None:
    if x is None or y is None:
        return x if f < 0.5 else y
    return x + (y - x) * f


def _uv(direction: float, speed: float) -> tuple[float, float]:
    rad = math.radians(direction)
    return -speed * math.sin(rad), -speed * math.cos(rad)


def _from_uv(u: float, v: float) -> tuple[float, float]:
    speed = math.hypot(u, v)
    return (math.degrees(math.atan2(-u, -v)) % 360, speed)


def _mix_wind(a: ModelLevel, b: ModelLevel, f: float) -> tuple[float | None, float | None]:
    if None in (a.wind_dir, a.wind_kt, b.wind_dir, b.wind_kt):
        return (a.wind_dir, a.wind_kt) if f < 0.5 else (b.wind_dir, b.wind_kt)
    ua, va = _uv(a.wind_dir, a.wind_kt)
    ub, vb = _uv(b.wind_dir, b.wind_kt)
    return _from_uv(ua + (ub - ua) * f, va + (vb - va) * f)


def sample(s: Sounding, alt_ft: float) -> Sample | None:
    """The sounding at an altitude, interpolated between the levels around
    it. Below the lowest level, temperature comes from the 2 m reading and
    cloud from the lowest level; there's no wind there. None underground or
    above the top level."""
    if alt_ft < s.ground_ft or not s.levels or alt_ft > s.levels[-1].height_ft:
        return None
    low = s.levels[0]
    if alt_ft <= low.height_ft:
        temp = low.temp_c
        if s.surface_temp_c is not None and low.temp_c is not None and low.height_ft > s.ground_ft:
            f = (alt_ft - s.ground_ft) / (low.height_ft - s.ground_ft)
            temp = s.surface_temp_c + (low.temp_c - s.surface_temp_c) * f
        exact = abs(alt_ft - low.height_ft) < 1
        return Sample(temp, low.cloud_pct, low.wind_dir if exact else None, low.wind_kt if exact else None)
    for a, b in zip(s.levels, s.levels[1:]):
        if a.height_ft <= alt_ft <= b.height_ft:
            f = (alt_ft - a.height_ft) / (b.height_ft - a.height_ft)
            direction, speed = _mix_wind(a, b, f)
            return Sample(_mix(a.temp_c, b.temp_c, f), _mix(a.cloud_pct, b.cloud_pct, f), direction, speed)
    return None


def _temps(s: Sounding) -> list[tuple[float, float]]:
    """(height, temperature) from the surface up."""
    out = [(s.ground_ft, s.surface_temp_c)] if s.surface_temp_c is not None else []
    out += [(lv.height_ft, lv.temp_c) for lv in s.levels if lv.temp_c is not None]
    return out


def crossings(s: Sounding, temp_c: float) -> list[float]:
    """Heights where the temperature passes through `temp_c`, lowest first."""
    profile = _temps(s)
    out = []
    for (h1, t1), (h2, t2) in zip(profile, profile[1:]):
        if (t1 - temp_c) * (t2 - temp_c) < 0 or (t2 == temp_c and t1 != temp_c):
            out.append(h1 + (temp_c - t1) / (t2 - t1) * (h2 - h1))
    return out


def freezing_level(s: Sounding) -> float | None:
    """The lowest height at which it's 0°C, or the ground when it's freezing
    there. None if the whole sounding is above freezing."""
    profile = _temps(s)
    if not profile:
        return None
    if profile[0][1] <= 0:
        return s.ground_ft
    found = crossings(s, 0)
    return found[0] if found else None


def warm_layer(s: Sounding) -> tuple[float, float] | None:
    """(bottom, top) of an above-freezing layer with freezing air under it."""
    profile = _temps(s)
    if not profile or profile[0][1] > 0:
        return None
    found = crossings(s, 0)
    if len(found) >= 2:
        return found[0], found[1]
    return None


def _cloudy(x: Sample | None) -> bool:
    return x is not None and x.cloud_pct is not None and x.cloud_pct >= CLOUD_PCT


def icing_conditions(x: Sample | None) -> bool:
    """Cloud at a temperature where icing is found (model)."""
    return _cloudy(x) and x.temp_c is not None and ICING_COLD_C <= x.temp_c <= ICING_WARM_C


# ------------------------------------------------------------------ build


async def build(
    awc: Awc,
    points: list[route_mod.Point],
    log: NavLog,
    *,
    cruise_alt_ft: float,
    now: datetime,
) -> RouteProfile:
    """The profile for a planned flight. A source that fails is listed in
    `problems`, and the chart is drawn without it; only the soundings are
    essential, and without them this raises SourceError."""
    positions = [p.position for p in points]
    segments = track(positions, log)
    times, step = column_times(log)
    total = segments[-1].to_nm
    marks = _marks(points, log, segments)
    columns = []
    for t in times:
        pos, d = where(segments, t)
        columns.append(Column(t, pos, d, *_place(pos, d, marks)))

    spacing = max(TERRAIN_MIN_SPACING_NM, total / (TERRAIN_POINTS - 1))
    n = max(2, int(total // spacing) + 1)
    distances = [min(total, k * spacing) for k in range(n)]
    if distances[-1] < total:
        distances.append(total)

    om = OpenMeteo(awc.http)
    problems: list[str] = []
    # A first guess at the ceiling from the route points, refined once the
    # terrain is in; the soundings reach a level above the most it can be.
    known = max((p.elevation_ft or 0 for p in points), default=0)
    guess_top = top_for(cruise_alt_ft, known + 8000)
    results = await asyncio.gather(
        om.soundings([c.position for c in columns], times[0], times[-1], top_hpa=top_level(guess_top)),
        om.elevations([along(segments, d) for d in distances]),
        awc.icing_forecast(),
        return_exceptions=True,
    )
    for r in results:
        if isinstance(r, BaseException) and not isinstance(r, SourceError):
            raise r
    soundings, heights, areas = results
    if isinstance(soundings, SourceError):
        raise soundings
    for col, hours in zip(columns, soundings):
        col.sounding = interpolate(hours, col.time)
    if all(c.sounding is None for c in columns):
        raise SourceError("The model doesn't cover the flight's time.")
    if any(c.sounding is None for c in columns):
        problems.append("Model soundings: the model doesn't reach every column's time.")

    terrain: list[tuple[float, float]] = []
    if isinstance(heights, SourceError):
        problems.append(f"Terrain: {heights}")
    else:
        terrain = [(d, ft) for d, ft in zip(distances, heights) if ft is not None]

    icing_until = None
    if isinstance(areas, SourceError):
        problems.append(f"Icing G-AIRMETs: {areas}")
    else:
        icing_until = max((a.valid for a in areas), default=now + timedelta(hours=12)) + icing_mod.SNAPSHOT_HALF
        for col in columns:
            col.icing_known = col.time <= icing_until
            col.icing = _icing_over(col, areas)

    high = max((ft for _, ft in terrain), default=known)
    return RouteProfile(
        route=" → ".join(p.label() for p in points),
        departure=log.flights[0].departs,
        arrival=log.flights[-1].arrives,
        cruise_alt_ft=cruise_alt_ft,
        columns=columns,
        marks=marks,
        terrain=terrain,
        terrain_spacing_nm=spacing,
        total_nm=total,
        top_ft=min(top_for(cruise_alt_ft, high), guess_top),
        generated=now,
        icing_until=icing_until,
        step_minutes=step,
        problems=problems,
    )


def _marks(points: list[route_mod.Point], log: NavLog, segments: list[Segment]) -> list[Mark]:
    landings = {0, len(points) - 1}
    i = 0
    for f in log.flights:
        i += len(f.legs)
        landings.add(i)
    out = [Mark(points[0].label(), 0.0, log.flights[0].departs, points[0].kind, True)]
    for k, s in enumerate(segments, 1):
        out.append(Mark(points[k].label(), s.to_nm, log.etas[k], points[k].kind, k in landings))
    return out


def _place(pos: tuple[float, float], distance_nm: float, marks: list[Mark]) -> tuple[str, float, str]:
    at = min(marks, key=lambda m: abs(m.distance_nm - distance_nm))
    if abs(at.distance_nm - distance_nm) < AT_POINT_NM:
        return at.ident, 0.0, ""
    found = route_mod.nearby_airport(pos, PLACE_NM)
    if found is None:
        return "", PLACE_NM, ""
    point, d = found
    return point.ident, max(d, AT_POINT_NM), point.note


def _icing_over(col: Column, areas: list[IcingArea]) -> list[IcingLayer]:
    """G-AIRMET icing over the column at its time. A base at the freezing
    level is put at the model's freezing level there, kept inside the range
    the G-AIRMET gives for it."""
    out = []
    for a in areas:
        if abs(a.valid - col.time) > icing_mod.SNAPSHOT_HALF or not geo.point_in_polygon(col.position, a.polygon):
            continue
        top = a.top_ft()
        if top is None:
            continue
        ground = col.sounding.ground_ft if col.sounding else 0
        if a.base == "FZL":
            lo = _hundreds(a.fzl_base)
            hi = _hundreds(a.fzl_top)
            base = col.freezing_ft()
            if base is None:
                base = lo if lo is not None else ground
            if lo is not None:
                base = max(base, lo)
            if hi is not None:
                base = min(base, hi)
        else:
            base = a.base_ft() or 0
        base = max(base, ground)
        if base < top:
            out.append(IcingLayer(a, base, top))
    return out


def _hundreds(value: str | None) -> float | None:
    if value == "SFC":
        return 0
    return int(value) * 100 if value and value.isdigit() else None


# ---------------------------------------------------------------- wording


def _runs(columns: list[Column], test) -> list[list[Column]]:
    runs, current = [], []
    for c in columns:
        if test(c):
            current.append(c)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


def _local(when: datetime, tz) -> str:
    return when.astimezone(tz).strftime("%H:%M")


def _at(c: Column, tz, *, preposition: bool = True) -> str:
    """"at KDEN (14:47)", "near KAIB (13:00)"; "KDEN (14:47)" after "to"."""
    at = "at " if preposition and c.near_nm < AT_POINT_NM else ""
    return f"{at}{c.label()} ({_local(c.time, tz)})"


def _span(cols: list[Column], tz) -> str:
    if len(cols) == 1:
        return _at(cols[0], tz)
    return f"from {_at(cols[0], tz, preposition=False)} to {_at(cols[-1], tz, preposition=False)}"


def _feet(ft: float) -> str:
    return f"{round(ft, -2):,.0f} ft"


def summary(profile: RouteProfile, tz) -> dict:
    """The profile for the chat: each column at the cruise altitude. The
    chart has the rest."""
    cruise = profile.cruise_alt_ft
    cols = []
    for c in profile.columns:
        x = c.at(cruise)
        fz = c.freezing_ft()
        entry = {"time": _local(c.time, tz), "where": c.label()}
        if x is not None:
            entry["at_cruise"] = {
                "temp_c": round(x.temp_c) if x.temp_c is not None else None,
                "cloud_pct": round(x.cloud_pct) if x.cloud_pct is not None else None,
                "wind": f"{round(x.wind_dir) % 360 or 360:03d}/{round(x.wind_kt)}"
                if x.wind_dir is not None and x.wind_kt is not None else None,
            }
        if fz is not None:
            entry["freezing_level"] = "surface" if fz <= c.sounding.ground_ft + 100 else _feet(fz)
        if c.icing:
            entry["icing_g_airmet"] = sorted({icing_mod.layer(i.area) for i in c.icing})
        cols.append(entry)
    out = {"source": f"{profile.model}; icing from G-AIRMETs", "columns": cols}
    if (high := profile.highest_terrain()) is not None:
        out["highest_terrain_on_line"] = {
            "ft": round(high[1], -2), "where": profile.place_at(high[0]),
            "note": f"sampled every {profile.terrain_spacing_nm:.0f} nm on the direct line; not obstacle clearance",
        }
    return out
