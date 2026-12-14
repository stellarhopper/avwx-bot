"""Icing near an airport: where it's forecast, where the freezing level is, and
what pilots are reporting.

Each source is named wherever it's shown, because they differ in kind:

- G-AIRMET Zulu (AWC) is the official icing forecast: moderate icing areas
  with a base and top, as snapshots every 3 hours out to 12. A base of FZL
  means the freezing level, which varies across the area (`fzl_base` to
  `fzl_top`).
- The freezing level at the airport, hourly, comes from the GFS model via
  Open-Meteo, since no official product gives it at a point (see
  sources/openmeteo.py). It's labelled as model data.
- PIREPs (100 nm, 3 h) and SIGMETs say what's been found and where icing is
  severe; the METAR says if freezing precipitation is falling.

None of this judges whether a flight is safe in icing. It says where and when
icing is forecast or reported and where the freezing level is; `attention()`
picks out what a pilot should notice, in code, so the chat repeats it rather
than working it out.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import hazards
from .sources.awc import Awc, Hazard, IcingArea, Metar, Pirep, Station
from .sources.http import SourceError
from .sources.openmeteo import FreezingLevels, OpenMeteo
from .wx import geo

RADIUS_NM = 30  # icing areas this close count, as for the brief's hazards
PIREP_RADIUS_NM = 100
PIREP_HOURS = 3
WINDOW_HOURS = 12
# A G-AIRMET snapshot stands for the 3 hours around its time.
SNAPSHOT_HALF = timedelta(minutes=90)
FREEZING_PRECIP = ("FZRA", "FZDZ", "PL", "FZFG")
_RANK = {"TRC": 1, "LGT": 2, "MOD": 3, "SEV": 4, "HVY": 4}


@dataclass(frozen=True, slots=True)
class AreaNear:
    """An icing area at one snapshot, and how far it is from the airport."""

    area: IcingArea
    distance_nm: float  # 0 when the airport is inside it

    @property
    def over(self) -> bool:
        return self.distance_nm == 0


@dataclass
class IcingReport:
    station: str
    name: str
    position: tuple[float, float]
    elevation_ft: int
    generated: datetime
    start: datetime  # the window's start: now, or the morning an outlook is for
    hours: int
    radius_nm: float
    areas: list[AreaNear] = field(default_factory=list)
    freezing: FreezingLevels | None = None
    sigmets: list[Hazard] = field(default_factory=list)
    pireps: list[Pirep] = field(default_factory=list)  # icing reported, newest first
    metar: Metar | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def end(self) -> datetime:
        return self.start + timedelta(hours=self.hours)

    def freezing_hours(self) -> list[tuple[datetime, int]]:
        if self.freezing is None:
            return []
        return [(t, ft) for t, ft in self.freezing.hours if self.start <= t <= self.end]

    def at_surface(self, level_ft: int) -> bool:
        return level_ft <= self.elevation_ft

    def over_airport(self) -> list[AreaNear]:
        return [a for a in self.areas if a.over]

    def freezing_precip(self) -> list[str]:
        words = (self.metar.weather if self.metar else "").split()
        return [w for w in words if any(code in w for code in FREEZING_PRECIP)]

    def attention(self, tz) -> list[str]:
        """What to notice, most pressing first. Never empty."""
        out = []
        if precip := self.freezing_precip():
            out.append(f"{self.station} is reporting freezing precipitation ({' '.join(precip)}).")
        for s in self.sigmets:
            until = f" until {_local(s.valid_to, tz)}" if s.valid_to else ""
            out.append(f"Icing SIGMET (severe icing) within {self.radius_nm:g} nm{until}.")
        over = self.over_airport()
        if over:
            first, last = over[0].area.valid, over[-1].area.valid
            when = f"at {_local(first, tz)}" if first == last else f"from {_local(first, tz)} to {_local(last, tz)}"
            layers = "; ".join(merged_layers([a.area for a in over]))
            out.append(f"Moderate icing forecast over {self.station} {when} (G-AIRMET), {layers}.")
        elif self.areas:
            nearest = min(self.areas, key=lambda a: a.distance_nm)
            out.append(
                f"Moderate icing forecast {nearest.distance_nm:.0f} nm from {self.station} at "
                f"{_local(nearest.area.valid, tz)} (G-AIRMET), {layer(nearest.area)}."
            )
        if line := self.freezing_line(tz):
            out.append(line)
        if self.pireps:
            worst = max(self.pireps, key=lambda p: (icing_rank(p.icing), p.observed or self.generated))
            n = len(self.pireps)
            out.append(
                f"{n} icing PIREP{'s' if n != 1 else ''} within {PIREP_RADIUS_NM} nm in the last {PIREP_HOURS} h; "
                f"strongest {pirep_summary(worst, tz)}."
            )
        if not (self.freezing_precip() or self.sigmets or self.areas or self.pireps):
            out.insert(0,f"No icing forecast within {self.radius_nm:g} nm or reported within {PIREP_RADIUS_NM} nm.")
        if self.freezing is not None:
            out.append(f"Freezing level from the {self.freezing.model}, not an official forecast.")
        return out

    def freezing_line(self, tz) -> str | None:
        hours = self.freezing_hours()
        if not hours:
            return None
        first_t, first = hours[0]
        low_t, low = min(hours, key=lambda h: h[1])
        high_t, high = max(hours, key=lambda h: h[1])
        start = "now" if abs(first_t - self.generated) <= timedelta(hours=1) else f"at {_local(first_t, tz)}"
        if self.at_surface(first):
            rises = next(((t, ft) for t, ft in hours if not self.at_surface(ft)), None)
            tail = f", rising to {feet(rises[1])} by {_local(rises[0], tz)}" if rises else f" through {_local(hours[-1][0], tz)}"
            return f"Freezing level at the surface {start}{tail}."
        if self.at_surface(low):
            return f"Freezing level {feet(first)} {start}, down to the surface by {_local(low_t, tz)}."
        if first - low >= 1000:
            return f"Freezing level {feet(first)} {start}, falling to {feet(low)} by {_local(low_t, tz)}."
        if high - first >= 1000:
            return f"Freezing level {feet(first)} {start}, rising to {feet(high)} by {_local(high_t, tz)}."
        return f"Freezing level about {feet(first)} {start}, steady through {_local(hours[-1][0], tz)}."


def icing_rank(intensity: str) -> int:
    """TRC < LGT < MOD < SEV. A range (LGT-MOD) counts as its upper end."""
    words = intensity.upper().replace("-", " ").split()
    return max((_RANK.get(w, 0) for w in words), default=0)


def feet(ft: int) -> str:
    return f"{round(ft, -2):,} ft"


def level(value: str | None) -> str:
    if value == "SFC":
        return "surface"
    if value and value.isdigit():
        n = int(value)
        return f"FL{n:03d}" if n >= 180 else f"{n * 100:,} ft"
    return value or "?"


def layer(area: IcingArea) -> str:
    """The area's icing layer in words: "freezing level (surface–5,000 ft) to FL180"."""
    return _layer(area.base, area.top, area.fzl_base, area.fzl_top)


def _layer(base: str, top: str, fzl_base: str | None, fzl_top: str | None) -> str:
    if base == "FZL":
        if fzl_base and fzl_top and fzl_base != fzl_top:
            span = f"{level(fzl_base)}–{level(fzl_top)}"
            if fzl_base.isdigit() and span.count(" ft") == 2:
                span = span.replace(" ft–", "–", 1)  # 4,000–9,000 ft
            low = f"freezing level ({span})"
        else:
            low = f"freezing level ({level(fzl_base or fzl_top)})"
    else:
        low = level(base)
    return f"{low} to {level(top)}"


def merged_layers(areas: list[IcingArea]) -> list[str]:
    """One description per base and top, the freezing-level ranges of
    successive snapshots joined (SFC–050 and SFC–060 give SFC–060)."""
    groups: dict[tuple[str, str], list[IcingArea]] = {}
    for a in areas:
        groups.setdefault((a.base, a.top), []).append(a)
    out = []
    for (base, top), group in groups.items():
        lows = [_hundreds_key(a.fzl_base) for a in group if a.fzl_base]
        highs = [_hundreds_key(a.fzl_top) for a in group if a.fzl_top]
        fzl_base = min(lows, key=lambda k: k[0])[1] if lows else None
        fzl_top = max(highs, key=lambda k: k[0])[1] if highs else None
        out.append(_layer(base, top, fzl_base, fzl_top))
    return out


def _hundreds_key(value: str) -> tuple[int, str]:
    return (0 if value == "SFC" else int(value) if value.isdigit() else -1, value)


def pirep_summary(p: Pirep, tz) -> str:
    kind = " ".join(filter(None, [p.icing, p.icing_type]))
    if p.icing_base and p.icing_top:
        where = f"{feet(p.icing_base * 100)}–{feet(p.icing_top * 100)}"
    elif p.flight_level:
        where = f"at {feet(p.flight_level * 100)}"
    else:
        where = ""
    who = ", ".join(filter(None, [p.aircraft, _local(p.observed, tz) if p.observed else ""]))
    return " ".join(filter(None, [kind, where, f"({who})" if who else ""]))


def _local(when: datetime | None, tz) -> str:
    return when.astimezone(tz).strftime("%H:%M") if when else "?"


async def build(
    awc: Awc,
    station: Station,
    *,
    now: datetime,
    radius_nm: float = RADIUS_NM,
    start: datetime | None = None,
    hours: int = WINDOW_HOURS,
    metar: Metar | None = None,
    fetch_metar: bool = True,
) -> IcingReport:
    """The icing picture at `station` for `hours` from `start` (default now).
    A source that fails is listed in `problems`; the rest still come back.
    Pass the airport's `metar` with fetch_metar=False when it's already to hand."""
    start = start or now
    report = IcingReport(
        station=station.icao, name=station.name, position=station.position,
        elevation_ft=round(station.elevation_ft), generated=now, start=start, hours=hours,
        radius_nm=radius_nm, metar=metar,
    )
    tasks = {
        "areas": awc.icing_forecast(),
        "freezing": OpenMeteo(awc.http).freezing_levels(*station.position),
        "sigmets": awc.sigmets(),
        "pireps": awc.pireps(station.icao, PIREP_RADIUS_NM, PIREP_HOURS),
    }
    if fetch_metar:
        tasks["metar"] = awc.metars([station.icao])
    names = {"areas": "Icing G-AIRMETs", "freezing": "Freezing level", "sigmets": "SIGMETs",
             "pireps": "PIREPs", "metar": "METAR"}
    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    for key, value in zip(tasks, results):
        if isinstance(value, SourceError):
            report.problems.append(f"{names[key]}: {value}")
            continue
        if isinstance(value, BaseException):
            raise value
        if key == "areas":
            report.areas = areas_near(value, station.position, radius_nm, start, report.end)
        elif key == "freezing":
            report.freezing = value
        elif key == "sigmets":
            report.sigmets = [s for s in hazards.near(value, [station.position], radius_nm, now, hours=hours)
                              if s.hazard == "ICE"]
        elif key == "pireps":
            reps = [p for p in value if p.reports_icing]
            report.pireps = sorted(reps, key=lambda p: p.observed or now, reverse=True)
        elif key == "metar":
            report.metar = value.get(station.icao)
    return report


def areas_near(
    areas: list[IcingArea], point: tuple[float, float], radius_nm: float, start: datetime, end: datetime,
) -> list[AreaNear]:
    """Areas within the radius at snapshots that overlap the window, by time
    then distance."""
    out = []
    for a in areas:
        if a.valid + SNAPSHOT_HALF < start or a.valid - SNAPSHOT_HALF > end:
            continue
        d = geo.distance_to_polygon_nm(point, a.polygon)
        if d <= radius_nm:
            out.append(AreaNear(a, round(d, 1)))
    return sorted(out, key=lambda a: (a.area.valid, a.distance_nm))
