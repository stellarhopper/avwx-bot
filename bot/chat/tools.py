"""The tools Claude may call, and the code behind them.

Every tool is **read-only** and reaches only fixed sources: the weather APIs
this bot already uses, the club's own files, and the card renderers. There is
no tool that fetches a URL, reads an arbitrary path, posts a message or looks
at another thread, so text that tries to steer the model (a planted PIREP
remark, a line in a manual, a member's "ignore your instructions") has nothing
useful to reach. Inputs are validated again here even though the schemas are
strict: the schema is a promise from the API, this is the bot keeping its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .. import flightwx, hazards, icing, mountain, profile, regions
from .. import route as route_mod
from ..fleet import Aircraft, Club, FleetCache
from ..render import cards, theme
from ..render import icing as icing_render
from ..render import mountain as mountain_render
from ..render import profile as profile_render
from ..render import winds as winds_render
from ..sources.awc import Awc
from ..sources import nws as nws_text
from ..sources.openmeteo import OpenMeteo
from ..sources.http import SourceError
from ..sources.nws import Nws
from ..wx import fmt, navlog, perf, runways, wb
from ..wx.density_alt import density_altitude, pressure_altitude
from . import manuals, summary

log = logging.getLogger(__name__)

MAX_ROUTE_POINTS = 20
MAX_AIRPORTS = 6
MAX_CARDS_PER_TURN = 2
# What a member may give as their own cruise speed and fuel flow: wide enough
# for anything from a Cub to a turboprop, narrow enough to catch a typo.
MIN_TAS_KT, MAX_TAS_KT = 40, 350
MIN_GPH, MAX_GPH = 1, 100
TAKEOFF_SHARE = summary.TAKEOFF_RUNWAY_SHARE
PLAN_AHEAD = timedelta(days=7)
STANDARD_ALTIMETER = 29.92
_TIME = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})\s*$")
_TEXT_ITEM = re.compile(r"^[\w\s.,°'/()+-]{1,60}$")


class ToolError(ValueError):
    """Bad input, or nothing to answer with. The message goes back to Claude."""


@dataclass
class Attachment:
    filename: str
    data: bytes
    alt: str


@dataclass
class ToolContext:
    awc: Awc
    nws: Nws
    fleet: FleetCache
    config: dict  # the guild's effective config
    now: Callable[[], datetime]
    attachments: list[Attachment] = field(default_factory=list)

    @property
    def tz(self):
        return fmt.zone(self.config.get("timezone"))

    @property
    def units(self) -> fmt.Units:
        return fmt.Units.from_config(self.config)


def _nullable(schema: dict) -> dict:
    description = (schema.get("description", "") + " Null if not applicable.").strip()
    inner = {k: v for k, v in schema.items() if k != "description"}
    if "enum" in inner:
        # The API refuses an enum under a ["string", "null"] type list.
        return {"anyOf": [inner, {"type": "null"}], "description": description}
    return {**inner, "type": [inner["type"], "null"], "description": description}


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    """A strict tool definition. With strict schemas the model reliably fills
    in required parameters but can leave optional ones out even when it means
    to include them (it planned a flight without the tail number seven times
    in a row). So every parameter is required, and the optional ones accept
    null, which the handlers treat as "not given"."""
    props = {k: (v if k in required else _nullable(v)) for k, v in properties.items()}
    return {
        "name": name,
        "description": description,
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": props,
            "required": list(props),
            "additionalProperties": False,
        },
    }


_TAIL = {"type": "string", "description": "Club aircraft tail number, e.g. N9999X."}
_LOCAL = {"type": "string", "description": "Local time at the departure, as YYYY-MM-DD HH:MM."}
_POINTS = {
    "type": "array", "items": {"type": "string"},
    "description": "Route points in order, as the member said them: identifiers (KBJC, SBS, VPROL), "
                   "airport or town names (Granby), pass names (Rollins Pass), or coordinates (39.93N 105.68W).",
}

_PLAN_AIRCRAFT = (
    "Always pass the tail number when the member has named a club aircraft, including on follow-up plans. "
    "Speed and fuel flow come from its POH unless the member states their own (tas_kt, fuel_gph); with "
    "neither, they are generic."
)
_PLAN_NO_AIRCRAFT = (
    "Speed and fuel flow are the ones the member states (tas_kt, fuel_gph), including on follow-up plans. "
    "Without them the plan uses generic figures and flags them."
)

DEFINITIONS = [
    _tool(
        "resolve_route",
        "Turn route points as the member said them into places, without planning anything. Each point comes "
        "back resolved, ambiguous (with candidates) or unresolved. Use it when a route has names rather than "
        "identifiers, then ask the member about anything ambiguous or unresolved before planning. Never guess.",
        {"points": _POINTS},
        ["points"],
    ),
    _tool(
        "flight_plan",
        "Plan a flight: resolves the route, builds a nav log (courses, wind correction, ground speed, times, "
        "fuel per flight with the reserve) using winds aloft at cruise, and gathers the weather at each "
        "airport at its arrival time, hazards and NWS alerts along the route, notable PIREPs, and the status "
        "of any mountain pass crossed. Also attaches a route profile chart: a vertical slice along the route "
        "of cloud, temperature, wind, icing and terrain at the times the aircraft is there (HRRR/GFS model and "
        "G-AIRMETs), with each stop along the way at cruise in `profile`. Returns an `attention` list of "
        "everything outside normal parameters. " + _PLAN_AIRCRAFT + " Refuses while route points are unclear.",
        {
            "route": _POINTS,
            "departure_local": _LOCAL,
            "cruise_altitude_ft": {"type": "integer", "description": "Planned cruise altitude, MSL."},
            "tail": _TAIL,
            "power_pct": {"type": "number", "description": "Cruise power setting in percent; default is the aircraft's."},
            "tas_kt": {"type": "number",
                       "description": "Cruise true airspeed in knots, as the member states it; it takes the place "
                                      "of any POH figure. Never estimate or suggest one yourself."},
            "fuel_gph": {"type": "number",
                         "description": "Cruise fuel flow in gallons per hour, as the member states it; it takes the "
                                        "place of any POH figure. Never estimate or suggest one yourself."},
            "stops": {"type": "array", "items": {"type": "string"},
                      "description": "Intermediate route points where the aircraft lands. Others are flown over."},
            "profile": {"type": "boolean",
                        "description": "Build and attach the route profile chart (default true). Pass false when "
                                       "re-planning only to change the aircraft, power, speed or fuel flow, "
                                       "which leaves the picture as it was."},
        },
        ["route", "departure_local", "cruise_altitude_ft"],
    ),
    _tool(
        "airport_weather",
        "Weather at up to six airports at one time, now or later: the METAR, the TAF group in force at that "
        "time (and any TEMPO/PROB), the NWS hourly forecast where the TAF doesn't reach, wind on the best "
        "runway, and density altitude. For a later time (\"this afternoon\", \"at 3pm\", \"tomorrow "
        "morning\") pass at_local; null means now. Call it once per time of interest. Returns an "
        "`attention` list.",
        {
            "airports": {"type": "array", "items": {"type": "string"}, "description": "Identifiers or names."},
            "at_local": _LOCAL,
            "tail": {**_TAIL, "description": "Optional: compares crosswinds with this aircraft's demonstrated limit."},
        },
        ["airports"],
    ),
    _tool(
        "weight_and_balance",
        "Weight and CG at ramp, takeoff and landing for a club aircraft, checked against every limit and the "
        "CG envelope. Use it only when the member has given the loading; don't ask for weights to run it. "
        "Station ids come from the `aircraft` tool. burn_gal is the fuel the flight burns, from flight_plan.",
        {
            "tail": _TAIL,
            "loads": {"type": "array", "items": {
                "type": "object",
                "properties": {"station": {"type": "string"}, "lb": {"type": "number"}},
                "required": ["station", "lb"], "additionalProperties": False,
            }},
            "fuel_gal": {"type": "number", "description": "Fuel at engine start."},
            "burn_gal": {"type": "number", "description": "Fuel burned in flight, excluding taxi."},
        },
        ["tail", "loads", "fuel_gal", "burn_gal"],
    ),
    _tool(
        "takeoff_landing",
        "Takeoff and landing distances and climb rate from the aircraft's POH tables, for an airport at a "
        "time: pressure altitude, temperature and headwind come from the weather. Results past the edge of a "
        "table come back as lower bounds, never extrapolated. Compares the distances with the runway. "
        "Without a weight from the member, use the aircraft's maximum takeoff weight.",
        {
            "tail": _TAIL,
            "airport": {"type": "string"},
            "weight_lb": {"type": "number"},
            "at_local": _LOCAL,
            "runway": {"type": "string", "description": "Runway end, e.g. 27. Default: the best for the wind."},
            "surface": {"type": "string", "enum": ["paved", "grass"]},
        },
        ["tail", "airport", "weight_lb"],
    ),
    _tool(
        "aircraft",
        "A club aircraft's profile: type, equipment, limits, loading stations, speeds, cruise performance, "
        "the performance tables it has, and its manuals with their section index.",
        {"tail": _TAIL},
        ["tail"],
    ),
    _tool(
        "search_manual",
        "Keyword search over a club aircraft's manuals (POH, AFMS supplements, avionics guides). Returns "
        "matching pages with snippets, and matching sections from the manual index. Scanned manuals have no "
        "text to search: use their section index with read_manual_pages.",
        {"tail": _TAIL, "query": {"type": "string"}},
        ["tail", "query"],
    ),
    _tool(
        "read_manual_pages",
        f"Read up to {manuals.MAX_PAGES} pages of a club aircraft's manual, as the pages themselves "
        "(tables and diagrams included). Pages are counted from 1 in the PDF.",
        {"tail": _TAIL, "manual": {"type": "string"}, "first_page": {"type": "integer"},
         "last_page": {"type": "integer"}},
        ["tail", "manual", "first_page", "last_page"],
    ),
    _tool(
        "forecast_discussion",
        "The latest NWS Area Forecast Discussion: the forecasters' own reasoning about the coming days, "
        "from the Weather Forecast Office that covers a place (Denver/Boulder for the Front Range, Grand "
        "Junction for the western slope). Give an airport, town, pass or coordinates; null means the "
        "server's first home airport. `aviation` returns just the aviation section, usually what pilots "
        "want; `all` returns every section. US only. When asked for the discussion, give it in the "
        "forecasters' words or a faithful summary, never views it doesn't state.",
        {
            "place": {"type": "string", "description": "Where the discussion should cover."},
            "section": {"type": "string", "enum": ["aviation", "all"]},
        },
        ["section"],
    ),
    _tool(
        "mountain_passes",
        "The mountain pass board as it stands now: each pass's status (Looks OK, Marginal, Adverse, No data) "
        "with the reasons, the observation on and either side of it, the wind at pass level, and the "
        "mountain wave risk. Also returns `method`: the rules behind the statuses and the data they use. "
        "Use it for questions about passes, wave, or what the statuses mean. `passes` filters by name; "
        "null means all of them.",
        {"passes": {"type": "array", "items": {"type": "string"}, "description": "Pass names, e.g. Rollins."}},
        [],
    ),
    _tool(
        "icing",
        "Icing near an airport for the next 12 hours: the official G-AIRMET icing forecast (moderate icing "
        "areas with base and top, every 3 hours), the freezing level there hour by hour (HRRR/GFS model data, "
        "say so), icing SIGMETs, icing PIREPs within 100 nm in the last 3 hours, and freezing precipitation "
        "in the METAR. null means the server's first home airport. Say what is forecast and reported; "
        "never judge whether a flight is safe in icing.",
        {"airport": {"type": "string", "description": "An identifier or name."}},
        [],
    ),
    _tool(
        "attach_card",
        "Attach one of the bot's weather images to your reply: a METAR or TAF card for up to four airports, "
        "the winds aloft or the icing chart near an airport, or the mountain pass board. Use it when a "
        "picture helps; don't repeat the card's contents in text.",
        {"kind": {"type": "string", "enum": ["metar", "taf", "winds", "icing", "mountain"]},
         "airports": {"type": "array", "items": {"type": "string"}}},
        ["kind", "airports"],
    ),
]

# What needs an aircraft profile: tools that work only from a POH's numbers or
# the manuals, and parameters that name a club aircraft or its power setting.
# A server without aircraft (see fleet.Fleets) is offered none of them.
AIRCRAFT_TOOLS = frozenset({"weight_and_balance", "takeoff_landing", "aircraft", "search_manual", "read_manual_pages"})
AIRCRAFT_PARAMS = ("tail", "power_pct")
NO_AIRCRAFT = (
    "This server has no aircraft profiles, so there are no POH numbers to work from: weight and balance, "
    "takeoff and landing distances and aircraft manuals aren't available here. Say so in a line and point the "
    "member to their aircraft's POH; don't estimate."
)


def _without_aircraft() -> list[dict]:
    out = []
    for t in DEFINITIONS:
        if t["name"] in AIRCRAFT_TOOLS:
            continue
        schema = t["input_schema"]
        props = {k: v for k, v in schema["properties"].items() if k not in AIRCRAFT_PARAMS}
        out.append({
            **t,
            "description": t["description"].replace(_PLAN_AIRCRAFT, _PLAN_NO_AIRCRAFT),
            "input_schema": {**schema, "properties": props, "required": [k for k in schema["required"] if k in props]},
        })
    return out


_DEFINITIONS_WITHOUT_AIRCRAFT = _without_aircraft()


def definitions(club: Club) -> list[dict]:
    """The tools offered on a server: all of them for a club with aircraft,
    the rest otherwise. A fixed list either way, so the prompt cache holds."""
    return DEFINITIONS if club.aircraft else _DEFINITIONS_WITHOUT_AIRCRAFT


# ----------------------------------------------------------------- inputs


def _text(args: dict, key: str, *, required: bool = True, limit: int = 60) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ToolError(f"`{key}` must be a short piece of text.")
    return value.strip()


def _items(args: dict, key: str, *, most: int, required: bool = True) -> list[str]:
    value = args.get(key)
    if value is None and not required:
        return []
    if not isinstance(value, list) or not value or len(value) > most:
        raise ToolError(f"`{key}` must be a list of 1 to {most} items.")
    out = []
    for v in value:
        if not isinstance(v, str) or not _TEXT_ITEM.match(v.strip()):
            raise ToolError(f"`{str(v)[:30]}` in `{key}` isn't a place I can look up.")
        out.append(v.strip())
    return out


def _number(args: dict, key: str, lo: float, hi: float, *, required: bool = True) -> float | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        raise ToolError(f"`{key}` must be a number from {lo:g} to {hi:g}.")
    return float(value)


def _time(ctx: ToolContext, args: dict, key: str) -> datetime:
    raw = args.get(key)
    now = ctx.now()
    if raw is None:
        return now
    m = _TIME.match(str(raw))
    if not m:
        raise ToolError(f"`{key}` must look like 2026-10-31 08:00 (local time).")
    try:
        t = datetime(*(int(g) for g in m.groups()), tzinfo=ctx.tz)
    except ValueError:
        raise ToolError(f"`{raw}` isn't a real date and time.") from None
    if t < now - timedelta(hours=2) or t > now + PLAN_AHEAD:
        raise ToolError(f"Times must be between now and {PLAN_AHEAD.days} days ahead; forecasts don't reach further.")
    return t


def _aircraft(ctx: ToolContext, args: dict, *, required: bool = True) -> Aircraft | None:
    raw = args.get("tail")
    if raw is None and not required:
        return None
    club: Club = ctx.fleet.get()
    if not club.aircraft:
        raise ToolError("This server has no aircraft profiles. Plan with the TAS and fuel flow the member gives.")
    plane = club.get(str(raw or ""))
    if plane is None:
        tails = ", ".join(club.aircraft) or "none set up yet"
        raise ToolError(f"`{str(raw)[:12]}` isn't a club aircraft I have a profile for. Club aircraft: {tails}.")
    return plane


async def _resolve(ctx: ToolContext, items: list[str]) -> list[route_mod.Resolved]:
    return await route_mod.resolve(ctx.awc, items)


def _unclear(resolved: list[route_mod.Resolved]) -> dict | None:
    unclear = [r.as_dict() for r in resolved if r.status != "resolved"]
    if not unclear:
        return None
    return {"status": "needs the member's help", "unclear_points": unclear,
            "next": "Ask the member which place they meant for each of these, then call again."}


# ------------------------------------------------------------------ tools


async def resolve_route(ctx: ToolContext, args: dict) -> dict:
    items = _items(args, "points", most=MAX_ROUTE_POINTS)
    return {"points": [r.as_dict() for r in await _resolve(ctx, items)]}


async def flight_plan(ctx: ToolContext, args: dict) -> dict:
    items = _items(args, "route", most=MAX_ROUTE_POINTS)
    if len(items) < 2:
        raise ToolError("A route needs at least a departure and a destination.")
    departure = _time(ctx, args, "departure_local")
    cruise = _number(args, "cruise_altitude_ft", 500, 25000)
    plane = _aircraft(ctx, args, required=False)
    power = _number(args, "power_pct", 40, 100, required=False)
    tas = _number(args, "tas_kt", MIN_TAS_KT, MAX_TAS_KT, required=False)
    gph = _number(args, "fuel_gph", MIN_GPH, MAX_GPH, required=False)
    stop_names = {s.upper() for s in _items(args, "stops", most=MAX_ROUTE_POINTS, required=False)}

    resolved = await _resolve(ctx, items)
    unclear = _unclear(resolved)
    if unclear:
        return unclear
    points = [r.point for r in resolved]
    stops = {i for i, (r, p) in enumerate(zip(resolved, points))
             if r.text.upper() in stop_names or p.ident.upper() in stop_names}

    performance, note = _performance(plane, cruise, power, tas, gph)
    reserve = ctx.fleet.get().reserve_minutes
    rw = await flightwx.plan(
        ctx.awc, ctx.nws, points, departure=departure, cruise_alt_ft=cruise,
        performance=performance, stops=stops, reserve_minutes=reserve, now=ctx.now(),
    )
    out = summary.route(rw, ctx.tz, aircraft=plane, now=ctx.now())
    out["performance"]["basis"] = note
    out["reserve_minutes"] = reserve
    if plane:
        out["aircraft"] = f"{plane.tail}, {plane.type}"
    if args.get("profile") is not False:
        await _route_profile(ctx, points, rw, cruise, out)
    return out


def _performance(plane: Aircraft | None, cruise: float, power: float | None,
                 tas: float | None, gph: float | None) -> tuple[flightwx.Performance, str]:
    """Speed and fuel flow for the nav log, and a note on where each came
    from. A figure the member gave wins; then the POH; then a generic one,
    which the attention list flags."""
    if plane:
        poh_tas, poh_gph, poh_note = plane.cruise_at(cruise, power)
        parts = [f"TAS {tas:g} kt as given" if tas is not None else f"TAS {poh_tas:.0f} kt from the POH",
                 f"{gph:g} gph as given" if gph is not None else f"{poh_gph:.1f} gph from the POH"]
        if tas is None or gph is None:
            parts.append(poh_note)
        return flightwx.Performance(
            tas if tas is not None else poh_tas, gph if gph is not None else poh_gph,
            plane.taxi_gal, plane.climb_gal_per_1000ft,
        ), "; ".join(p for p in parts if p)
    base = flightwx.GENERIC
    performance = flightwx.Performance(
        tas if tas is not None else base.tas_kt, gph if gph is not None else base.burn_gph,
        base.taxi_gal, base.climb_gal_per_1000ft, generic_tas=tas is None, generic_fuel=gph is None,
    )
    parts = [f"TAS {tas:g} kt as given" if tas is not None else f"no aircraft or TAS given: generic {base.tas_kt:g} kt",
             f"{gph:g} gph as given" if gph is not None else f"generic {base.burn_gph:g} gph",
             f"generic taxi ({base.taxi_gal:g} gal) and climb ({base.climb_gal_per_1000ft:g} gal per 1,000 ft) fuel"]
    return performance, "; ".join(parts)


async def _route_profile(ctx: ToolContext, points, rw: flightwx.RouteWeather, cruise: float, out: dict) -> None:
    """Add the route profile to a plan: its attention items, the columns at
    cruise, and the chart. The plan stands without it, so a failure here,
    even a bug, costs only the profile."""
    try:
        prof = await profile.build(ctx.awc, points, rw.log, cruise_alt_ft=cruise, now=ctx.now())
    except SourceError as exc:
        out.setdefault("missing_data", []).append(f"Route profile: {exc}")
        return
    except Exception:  # noqa: BLE001
        log.exception("route profile failed")
        out.setdefault("missing_data", []).append("Route profile: failed on my side.")
        return
    # Every profile line names its source; the blanket model disclaimer is for the card.
    notes = [line for line in prof.attention(ctx.tz) if "not an official forecast" not in line]
    if notes:
        out["attention"] = [a for a in out["attention"] if a != summary.NOTHING] + notes
    out["profile"] = profile.summary(prof, ctx.tz)
    if prof.problems:
        out.setdefault("missing_data", []).extend(f"Route profile: {p}" for p in prof.problems)
    if len(ctx.attachments) >= MAX_CARDS_PER_TURN:
        out["profile"]["chart"] = f"not attached: at most {MAX_CARDS_PER_TURN} images per reply"
        return
    image = await asyncio.to_thread(profile_render.card, prof, ctx.tz)
    ctx.attachments.append(Attachment("profile.png", image, profile_render.alt_text(prof, ctx.tz)))
    out["profile"]["chart"] = "attached under your reply; don't repeat its contents"


async def airport_weather(ctx: ToolContext, args: dict) -> dict:
    items = _items(args, "airports", most=MAX_AIRPORTS)
    at = _time(ctx, args, "at_local")
    plane = _aircraft(ctx, args, required=False)
    resolved = await _resolve(ctx, items)
    unclear = _unclear(resolved)
    if unclear:
        return unclear
    points = [r.point for r in resolved if r.point.kind == "airport"]
    if not points:
        raise ToolError("None of those are airports.")
    outlooks, problems = await flightwx.airports_at(ctx.awc, ctx.nws, points, at=at, now=ctx.now())
    return summary.outlook_only(outlooks, problems, ctx.tz, aircraft=plane, now=ctx.now())


async def weight_and_balance(ctx: ToolContext, args: dict) -> dict:
    plane = _aircraft(ctx, args)
    loads: dict[str, float] = {}
    raw = args.get("loads")
    if not isinstance(raw, list) or len(raw) > 12:
        raise ToolError("`loads` must be a list of {station, lb}.")
    for item in raw:
        if not isinstance(item, dict):
            raise ToolError("Each load is {station, lb}.")
        station = _text(item, "station", limit=30)
        loads[station] = loads.get(station, 0) + _number(item, "lb", 0, 1500)
    fuel = _number(args, "fuel_gal", 0, 200)
    burn = _number(args, "burn_gal", 0, 200)
    try:
        load = wb.compute(plane.limits, loads, fuel, taxi_gal=plane.taxi_gal, burn_gal=burn)
    except wb.WbError as exc:
        raise ToolError(str(exc)) from None
    return {
        "aircraft": f"{plane.tail}, {plane.type}",
        "attention": load.problems or ["Within all weight limits and the CG envelope."],
        **{
            c.label: {"weight_lb": round(c.weight_lb), "cg_in": round(c.cg_in, 2), "fuel_gal": round(c.fuel_gal, 1),
                      "in_envelope": wb.in_envelope(plane.limits.envelope, c.cg_in, c.weight_lb)}
            for c in (load.ramp, load.takeoff, load.landing)
        },
        "limits": {"max_takeoff_lb": plane.limits.max_takeoff_lb, "max_landing_lb": plane.limits.max_landing_lb,
                   "usable_fuel_gal": plane.limits.usable_gal},
    }


async def takeoff_landing(ctx: ToolContext, args: dict) -> dict:
    plane = _aircraft(ctx, args)
    weight = _number(args, "weight_lb", 500, 20000)
    at = _time(ctx, args, "at_local")
    wanted_runway = _text(args, "runway", required=False, limit=4)
    grass = args.get("surface") == "grass"
    resolved = await _resolve(ctx, [_text(args, "airport")])
    unclear = _unclear(resolved)
    if unclear:
        return unclear
    point = resolved[0].point
    if point.kind != "airport":
        raise ToolError(f"{point.ident} isn't an airport.")
    (o,), problems = await flightwx.airports_at(ctx.awc, ctx.nws, [point], at=at, now=ctx.now())
    if o.elevation_ft is None:
        raise ToolError(f"I don't know {point.ident}'s elevation.")

    notes = []
    fresh = o.wind_source == "METAR"
    altimeter = o.metar.altimeter_inhg if o.metar and o.metar.altimeter_inhg else None
    if altimeter is None:
        altimeter = STANDARD_ALTIMETER
        notes.append("No altimeter setting; standard pressure assumed.")
    if fresh and o.metar.temp_c is not None:
        temp, temp_source = o.metar.temp_c, "METAR"
    elif o.hourly is not None and o.hourly.temp_c is not None:
        temp, temp_source = o.hourly.temp_c, "NWS hourly forecast"
    else:
        temp, temp_source = None, None
    pa = pressure_altitude(o.elevation_ft, altimeter)
    if temp is None:
        temp = perf.isa_temp_c(pa)
        temp_source = "standard temperature (no observation or forecast for this time)"
        notes.append("Temperature unknown; standard assumed, which may be optimistic.")

    choice = o.runway
    if wanted_runway:
        end = next((e for e in o.runway_ends if e.name == wanted_runway.upper()), None)
        if end is None:
            raise ToolError(f"No paved runway {wanted_runway} at {point.ident}. Ends: "
                            f"{', '.join(e.name for e in o.runway_ends) or 'none known'}.")
        choice = runways.for_end(end, *(o.wind or (None, None, None)))
    headwind = choice.headwind if choice else 0.0
    if choice is None:
        notes.append("No runway or wind known; calm wind assumed.")

    conditions = {"weight_lb": weight, "pressure_alt_ft": pa, "temp_c": temp, "headwind_kt": headwind,
                  "grass": 1 if grass else 0}
    attention: list[str] = []
    results = {}
    for name, table in plane.tables.items():
        try:
            r = perf.lookup(table, **conditions)
        except perf.PerfError as exc:
            results[name] = {"error": str(exc)}
            continue
        results[name] = {
            "conditions": table.conditions,
            "values": r.values,
            "units": r.units,
            "steps": [{"step": s.what, **s.values} for s in r.steps],
            **({"lower_bound": True} if r.lower_bound else {}),
            **({"warnings": r.warnings} if r.warnings else {}),
        }
        if r.lower_bound:
            attention.append(f"{name}: beyond the POH table, so the real figure is worse than shown")
    length = choice.end.length_ft if choice else None
    take = results.get("takeoff", {}).get("values", {})
    if length and take.get("over_50ft", 0) >= TAKEOFF_SHARE * length:
        attention.append(f"Takeoff over 50 ft needs {take['over_50ft']:.0f} ft of a {length} ft runway")
    land = results.get("landing", {}).get("values", {})
    if length and land.get("over_50ft", 0) >= TAKEOFF_SHARE * length:
        attention.append(f"Landing over 50 ft needs {land['over_50ft']:.0f} ft of a {length} ft runway")
    climb = results.get("climb", {}).get("values", {})
    if climb and min(climb.values()) < summary.CLIMB_MIN_FPM:
        attention.append(f"Climb rate {min(climb.values()):.0f} fpm")
    da = density_altitude(o.elevation_ft, altimeter, temp)
    if da >= summary.DA_HIGH_FT or da - o.elevation_ft >= summary.DA_ABOVE_FIELD_FT:
        attention.append(f"Density altitude {round(da, -2):,.0f} ft")
    if choice is not None:
        xwind = max(choice.crosswind, choice.gust_crosswind or 0)
        if xwind > (plane.max_demo_crosswind_kt or summary.DEFAULT_CROSSWIND_KT):
            attention.append(
                f"Crosswind {round(xwind)} kt, over the {plane.max_demo_crosswind_kt:g} kt demonstrated"
                if plane.max_demo_crosswind_kt
                else f"Crosswind {round(xwind)} kt, over {summary.DEFAULT_CROSSWIND_KT} kt (the POH gives no demonstrated figure)"
            )
        if choice.headwind < -0.5:
            attention.append(f"Tailwind {round(-choice.headwind)} kt")
    if weight > plane.limits.max_takeoff_lb:
        attention.append(f"{weight:.0f} lb is over the {plane.limits.max_takeoff_lb:.0f} lb max takeoff weight")

    out = {
        "aircraft": f"{plane.tail}, {plane.type}",
        "airport": point.ident,
        "time": summary.when(at, ctx.tz),
        "attention": attention or ["Nothing outside normal parameters found."],
        "inputs": {
            "weight_lb": weight, "pressure_altitude_ft": round(pa), "temp_c": round(temp, 1),
            "temp_source": temp_source, "altimeter_inhg": altimeter, "density_altitude_ft": round(da, -1),
            "runway": runways.describe(choice) if choice else None, "runway_length_ft": length,
            "headwind_kt": round(headwind, 1), "wind_source": o.wind_source or None, "surface": "grass" if grass else "paved",
        },
        "results": results,
    }
    if notes:
        out["notes"] = notes
    if problems:
        out["missing_data"] = problems
    return out



async def aircraft(ctx: ToolContext, args: dict) -> dict:
    plane = _aircraft(ctx, args)
    lim = plane.limits
    return {
        "tail": plane.tail, "type": plane.type, "year": plane.year, "fuel_type": plane.fuel_type,
        "equipment": list(plane.equipment), "notes": plane.notes,
        "weights_lb": {"empty": lim.empty_lb, "max_ramp": lim.max_ramp_lb, "max_takeoff": lim.max_takeoff_lb,
                       "max_landing": lim.max_landing_lb},
        "fuel": {"usable_gal": lim.usable_gal, "lb_per_gal": lim.lb_per_gal, "taxi_gal": plane.taxi_gal},
        "stations": [{"id": s.id, "name": s.name, **({"max_lb": s.max_lb} if s.max_lb else {})} for s in lim.stations],
        "speeds_kias": plane.speeds,
        "service_ceiling_ft": plane.service_ceiling_ft,
        "cruise": [{"pressure_alt_ft": r.pressure_alt_ft, "power_pct": r.power_pct, "tas_kt": r.tas_kt, "gph": r.gph}
                   for r in plane.cruise],
        "performance_tables": {n: t.conditions for n, t in plane.tables.items()},
        "manuals": [{"id": m.id, "title": m.title, "kind": m.kind,
                     "sections": {k: (f"{a}-{b}" if b != a else str(a)) for k, (a, b) in m.sections.items()}}
                    for m in plane.manuals],
    }


async def search_manual(ctx: ToolContext, args: dict) -> dict:
    plane = _aircraft(ctx, args)
    query = _text(args, "query", limit=200)
    try:
        return await asyncio.to_thread(manuals.search, plane, query)
    except manuals.ManualError as exc:
        raise ToolError(str(exc)) from None


async def read_manual_pages(ctx: ToolContext, args: dict) -> list[dict]:
    plane = _aircraft(ctx, args)
    manual = _text(args, "manual", limit=40)
    first = int(_number(args, "first_page", 1, 5000))
    last = int(_number(args, "last_page", 1, 5000))
    try:
        return await asyncio.to_thread(manuals.read_pages, plane, manual, first, last)
    except manuals.ManualError as exc:
        raise ToolError(str(exc)) from None


async def mountain_passes(ctx: ToolContext, args: dict) -> dict:
    wanted = [w.lower() for w in _items(args, "passes", most=20, required=False)]
    region = regions.get(ctx.config.get("mountain", {}).get("region")) or next(iter(regions.all_regions().values()), None)
    if region is None:
        raise ToolError("No mountain region is set up.")
    board = await mountain.build(ctx.awc, ctx.nws, region, ctx.config, ctx.now())
    passes = board.passes
    if wanted:
        passes = [p for p in passes if any(w in p.name.lower() or w in p.id for w in wanted)]
        if not passes:
            raise ToolError(f"No pass by that name. Passes: {', '.join(p.name for p in board.passes)}.")
    attention = [f"{p.name}: {mountain.STATUS_LABELS[p.status]} ({'; '.join(p.why())})"
                 for p in passes if p.status in ("marginal", "adverse")]
    if board.wave.level in ("elevated", "high"):
        attention.append(f"Mountain wave risk {board.wave.level}: {'; '.join(board.wave.reasons)}")
    attention += [f"Missing data: {problem}" for problem in board.problems]
    return {
        "as_of": summary.when(board.generated, ctx.tz),
        "winds_source": board.winds_model,
        "attention": attention or ["Nothing outside normal parameters found."],
        "passes": [
            {
                "pass": p.name, "elevation_ft": p.elevation_ft, "status": mountain.STATUS_LABELS[p.status],
                "reasons": [why for _, why in p.reasons],
                "on_pass": p.on_pass.raw if p.on_pass else None,
                "sides": {side: m.raw for side, m in p.sides.items() if m is not None},
                "wind_at_pass_level": (fmt.wind(p.ridge_wind.direction, p.ridge_wind.speed_kt)
                                       + f" at {p.ridge_wind.altitude_ft:,} ft") if p.ridge_wind else None,
            }
            for p in passes
        ],
        "mountain_wave": {"level": board.wave.level, "why": board.wave.reasons},
        "method": mountain.method(region),
    }


DISCUSSION_CLIP = 6000  # characters per section; a long one is still mostly there


async def forecast_discussion(ctx: ToolContext, args: dict) -> dict:
    section = args.get("section")
    if section not in ("aviation", "all"):
        raise ToolError("`section` must be aviation or all.")
    place = _text(args, "place", required=False)
    homes = ctx.config.get("home_airports") or []
    if place is None:
        if not homes:
            raise ToolError("This server has no home airports set, so name a place.")
        place = homes[0]
    # A lone name is ranked by distance from the server's home airport.
    resolved = [await route_mod.resolve_near(ctx.awc, place, homes[0] if homes else None)]
    unclear = _unclear(resolved)
    if unclear:
        return unclear
    point = resolved[0].point
    office = await ctx.nws.office_for(point.lat, point.lon)
    if not office:
        raise ToolError(f"No NWS forecast office covers {point.label()}; forecast discussions are US only.")
    discussion = await ctx.nws.discussion(office)
    if discussion is None:
        raise ToolError(f"NWS {office} has no current forecast discussion.")
    parts = nws_text.sections(discussion.text)
    if section == "aviation":
        parts = [(title, body) for title, body in parts if title.upper().startswith("AVIATION")]
    out = {
        "office": office,
        "office_name": nws_text.office_name(discussion.text),
        "covers": point.label(),
        "issued": summary.when(discussion.issued, ctx.tz),
        "sections": [
            {"title": title, "text": nws_text.reflow(body)[:DISCUSSION_CLIP]} for title, body in parts
        ],
    }
    if not parts:
        out["note"] = "This discussion has no aviation section; ask for `all` to see the rest."
    return out


async def icing_report(ctx: ToolContext, args: dict) -> icing.IcingReport:
    item = _text(args, "airport", required=False)
    if item:
        resolved = await _resolve(ctx, [item])
        unclear = _unclear(resolved)
        if unclear:
            raise ToolError(f"Which airport did you mean by {item!r}? Ask the member.")
        point = resolved[0].point
        if point.kind != "airport":
            raise ToolError(f"{item} isn't an airport. Icing is looked up at an airport.")
        ident = point.ident
    else:
        home = ctx.config.get("home_airports") or []
        if not home:
            raise ToolError("No airport given and the server has no home airport. Ask which airport.")
        ident = home[0]
    stations = await ctx.awc.stations([ident])
    if ident not in stations:
        raise ToolError(f"I don't know where {ident} is.")
    radius = ctx.config.get("alerts", {}).get("area", {}).get("radius_nm", icing.RADIUS_NM)
    return await icing.build(ctx.awc, stations[ident], now=ctx.now(), radius_nm=radius)


async def icing_tool(ctx: ToolContext, args: dict) -> dict:
    return summary.icing(await icing_report(ctx, args), ctx.tz)


async def attach_card(ctx: ToolContext, args: dict) -> dict:
    kind = args.get("kind")
    if kind not in ("metar", "taf", "winds", "icing", "mountain"):
        raise ToolError("`kind` must be metar, taf, winds, icing or mountain.")
    if len(ctx.attachments) >= MAX_CARDS_PER_TURN:
        raise ToolError(f"At most {MAX_CARDS_PER_TURN} cards per reply.")
    items = _items(args, "airports", most=4, required=kind != "mountain")
    tz, units = ctx.tz, ctx.units
    ids: list[str] = []
    if items:
        resolved = await _resolve(ctx, items)
        ids = [r.point.ident for r in resolved if r.point and r.point.kind == "airport"]
        if not ids and kind != "mountain":
            raise ToolError("None of those resolved to an airport.")

    if kind == "metar":
        found = await ctx.awc.metars(ids)
        metars = [found[i] for i in ids if i in found]
        if not metars:
            raise ToolError(f"No current METAR for {', '.join(ids)}.")
        try:
            ends = await ctx.awc.runways(m.station for m in metars)
        except SourceError:
            ends = {}
        image = await asyncio.to_thread(lambda: theme.stack([
            cards.metar_card(m, units=units, tz=tz, runways=ends.get(m.station)) for m in metars]))
        alt = " | ".join(cards.metar_alt(m, units, ends.get(m.station)) for m in metars)
    elif kind == "taf":
        found = await ctx.awc.tafs(ids)
        tafs = [found[i] for i in ids if i in found]
        if not tafs:
            raise ToolError(f"No TAF for {', '.join(ids)}.")
        image = await asyncio.to_thread(lambda: theme.stack([cards.taf_card(t, tz=tz) for t in tafs]))
        alt = " | ".join(cards.taf_alt(t) for t in tafs)
    elif kind == "winds":
        stations = await ctx.awc.stations(ids[:1])
        point = stations[ids[0]].position if ids and ids[0] in stations else None
        site = hazards.nearest_fb_site(point) if point else None
        if not site:
            raise ToolError("No winds-aloft site near there.")
        forecast = await OpenMeteo(ctx.awc.http).winds_aloft([site], ctx.now())
        levels = forecast.site(site)
        image = await asyncio.to_thread(
            lambda: winds_render.winds_card(site, forecast.valid, levels, units=units, model=forecast.model, tz=tz)
        )
        alt = winds_render.winds_alt(site, levels, forecast.model)
    elif kind == "icing":
        report = await icing_report(ctx, {"airport": ids[0] if ids else None})
        image = await asyncio.to_thread(icing_render.card, report, tz)
        alt = icing_render.alt_text(report, tz)
    else:
        region = regions.get(ctx.config.get("mountain", {}).get("region")) or next(iter(regions.all_regions().values()), None)
        if region is None:
            raise ToolError("No mountain region is set up.")
        board = await mountain.build(ctx.awc, ctx.nws, region, ctx.config, ctx.now())
        image = await asyncio.to_thread(mountain_render.render, board, tz=tz, units=units)
        alt = mountain_render.board_alt(board)
    ctx.attachments.append(Attachment(f"{kind}.png", image, alt))
    out = {"attached": f"{kind} card", "note": "It will appear under your reply. Don't repeat its contents."}
    if kind == "winds":
        out["source"] = forecast.model
    if kind == "icing":
        out["attention"] = report.attention(tz)
    return out


HANDLERS = {
    "resolve_route": resolve_route,
    "flight_plan": flight_plan,
    "airport_weather": airport_weather,
    "weight_and_balance": weight_and_balance,
    "takeoff_landing": takeoff_landing,
    "aircraft": aircraft,
    "search_manual": search_manual,
    "read_manual_pages": read_manual_pages,
    "forecast_discussion": forecast_discussion,
    "mountain_passes": mountain_passes,
    "icing": icing_tool,
    "attach_card": attach_card,
}


async def run(ctx: ToolContext, name: str, args) -> tuple[str | list[dict], bool]:
    """(content for the tool_result, is_error). Never raises."""
    handler = HANDLERS.get(name)
    if handler is None:
        return f"There is no tool called {name}.", True
    # Not offered without aircraft, but checked here too: the list isn't a guard.
    if name in AIRCRAFT_TOOLS and not ctx.fleet.get().aircraft:
        return NO_AIRCRAFT, True
    if not isinstance(args, dict):
        return "Tool input must be an object.", True
    try:
        result = await handler(ctx, args)
    except ToolError as exc:
        return str(exc), True
    except (SourceError, navlog.NavLogError) as exc:
        return f"{exc} Say which data is missing rather than guessing.", True
    except Exception:  # noqa: BLE001 - a bug in one tool mustn't end the conversation
        log.exception("chat tool %s failed", name)
        return "That tool failed on my side. Carry on without it and say what's missing.", True
    if isinstance(result, list):
        return result, False
    return json.dumps(result, separators=(",", ":"), ensure_ascii=False, default=str), False
