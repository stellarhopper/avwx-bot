import json
from datetime import datetime, timedelta, timezone

import pytest

from bot import guildcfg, profile, route
from bot.chat import tools
from bot.fleet import FleetCache
from bot.render import profile as profile_render
from bot.sources.http import SourceError
from bot.sources.openmeteo import ModelLevel, Sounding
from bot.wx import fmt, geo, navlog
from conftest import fixture_text
from fakeapi import clients
from test_chat_tools import CLUB

# When the fixtures in fixtures/profile/ were captured.
PROFILE_TIME = datetime(2026, 12, 14, 6, 7, tzinfo=timezone.utc)
DENVER = fmt.zone("America/Denver")


def profile_clients(**overrides):
    # A plan's hazards ask for the G-AIRMETs in force (no forecast hour): the
    # hour-0 capture is those, for icing.
    overrides.setdefault(
        "gairmet", lambda params: (200, fixture_text(f"profile/gairmet_ice_f{params.get('fore', 0)}.json")))
    return clients(**overrides)


def log_for(points, departure, *, tas=110, stops=None, cruise=9500):
    wps = [navlog.Waypoint(p.ident, p.lat, p.lon, p.elevation_ft) for p in points]
    return navlog.build(wps, departure=departure, tas_kt=tas, burn_gph=12, cruise_alt_ft=cruise,
                        winds=[None] * (len(points) - 1), stops=stops)


def airports(*idents):
    return [route.airport_by_ident(i) for i in idents]


async def build(idents, departure, cruise, *, tas=110, c=None):
    c = c or profile_clients()
    points = airports(*idents)
    return await profile.build(c.awc, points, log_for(points, departure, tas=tas, cruise=cruise),
                               cruise_alt_ft=cruise, now=PROFILE_TIME)


def sounding(*levels, ground=5000, surface=None, when=PROFILE_TIME):
    """levels: (height ft, temp, cloud %, wind dir, wind kt), lowest first."""
    return Sounding(when, ground, surface,
                    tuple(ModelLevel(900 - 50 * i, *lv) for i, lv in enumerate(levels)))


def test_great_circle_points():
    lax, den = (33.9425, -118.408), (39.86, -104.6738)
    mid = geo.intermediate(lax, den, 0.5)
    assert geo.distance_nm(lax, mid) == pytest.approx(geo.distance_nm(mid, den), abs=0.01)
    assert geo.intermediate(lax, den, 0) == pytest.approx(lax)
    assert geo.intermediate(lax, den, 1) == pytest.approx(den)


def test_columns_every_hour_on_a_long_flight_and_more_often_on_a_short_one():
    dep = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
    long_log = log_for(airports("KLAX", "KDEN"), dep)  # 748 nm at 110 kt
    times, step = profile.column_times(long_log)
    assert step == 60
    assert times[0] == dep and times[-1] == long_log.etas[-1]
    assert all(b - a <= timedelta(hours=1) for a, b in zip(times, times[1:]))

    short_log = log_for(airports("KDEN", "KCOS"), dep)  # 34 minutes
    times, step = profile.column_times(short_log)
    assert step == 10 and len(times) == 5


def test_a_stop_has_its_landing_column_and_the_next_flight_carries_on_from_it():
    dep = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)
    log = log_for(airports("KBJC", "KGNB", "KSBS"), dep, stops={1})
    times, step = profile.column_times(log)
    first, second = log.flights
    assert first.arrives in times and second.departs not in times  # same place as the landing
    assert second.arrives == times[-1]
    segments = profile.track([p.position for p in airports("KBJC", "KGNB", "KSBS")], log)
    # On the ground at Granby between landing and departure.
    pos, d = profile.where(segments, first.arrives + timedelta(minutes=10))
    assert d == pytest.approx(segments[0].to_nm)
    assert geo.distance_nm(pos, airports("KGNB")[0].position) < 0.1


def test_time_interpolation_averages_wind_as_a_vector():
    a = sounding((8000, -2, 40, 350, 20), when=PROFILE_TIME)
    b = sounding((8200, -4, 80, 10, 20), when=PROFILE_TIME + timedelta(hours=1))
    mid = profile.interpolate([a, b], PROFILE_TIME + timedelta(minutes=30))
    [lv] = mid.levels
    assert (lv.height_ft, lv.temp_c, lv.cloud_pct) == pytest.approx((8100, -3, 60))
    assert lv.wind_dir % 360 == pytest.approx(0, abs=0.5) and lv.wind_kt == pytest.approx(19.7, abs=0.1)
    # Past the last model hour, only for a little while.
    assert profile.interpolate([a], PROFILE_TIME + timedelta(minutes=80)) is a
    assert profile.interpolate([a], PROFILE_TIME + timedelta(hours=2)) is None


def test_freezing_level_surface_and_a_warm_layer_aloft():
    plain = sounding((6000, 4, 0, 270, 10), (9000, -2, 0, 270, 20), ground=5000, surface=6)
    assert profile.freezing_level(plain) == pytest.approx(8000)
    x = profile.sample(plain, 7500)
    assert x.temp_c == pytest.approx(1) and x.wind_dir == pytest.approx(270)
    assert profile.sample(plain, 4000) is None  # underground
    # Freezing at the ground, warm above it: freezing rain's setup.
    nose = sounding((6000, 2, 90, 200, 20), (9000, -5, 90, 220, 30), ground=5000, surface=-3)
    assert profile.freezing_level(nose) == 5000
    lo, hi = profile.warm_layer(nose)
    assert lo == pytest.approx(5600) and hi == pytest.approx(6857, abs=1)
    assert profile.icing_conditions(profile.sample(nose, 8500))


async def test_lax_to_denver_overnight():
    p = await build(["KLAX", "KDEN"], datetime(2026, 12, 14, 8, tzinfo=timezone.utc), 11500, tas=140)
    assert p.problems == []
    assert p.step_minutes == 30 and len(p.columns) == 12
    assert [c.label() for c in p.columns][:3] == ["KLAX", "near KAPV", "near K0O2"]
    assert p.columns[-1].label() == "KDEN"
    assert p.columns[6].town == "Bullfrog, UT"
    assert all(c.sounding is not None for c in p.columns)
    # The Rockies on the line, and the chart's ceiling above them.
    d, ft = p.highest_terrain()
    assert 12500 < ft < 13000 and p.top_ft == 20000
    attention = p.attention(DENVER)
    assert attention[0].startswith("Moderate icing forecast at the 11,500 ft cruise near KU07 (04:00)")
    assert "freezing level (surface–6,000 ft) to FL180" in attention[0]
    assert any(a.startswith("Terrain on the direct line reaches 12,700 ft") for a in attention)
    assert attention[-1].endswith("not an official forecast.")
    [iced] = [c for c in p.columns if c.icing]
    # The FZL base sits on the model's freezing level, inside the G-AIRMET's range.
    layer = iced.icing[0]
    assert layer.top_ft == 18000 and layer.base_ft <= 6000


async def test_denver_to_colorado_springs_in_the_morning():
    p = await build(["KDEN", "KCOS"], datetime(2026, 12, 14, 15, tzinfo=timezone.utc), 9500)
    assert len(p.columns) == 5 and p.terrain_spacing_nm == 1
    assert p.icing_until == datetime(2026, 12, 14, 16, 30, tzinfo=timezone.utc)
    attention = p.attention(DENVER)
    assert attention[0] == "Below freezing down to the surface all along the route (HRRR/GFS model)."
    assert "clears the highest terrain on the direct line (7,600 ft near KCOS) by 1,900 ft" in attention[1]
    rows = profile.summary(p, DENVER)["columns"]
    assert rows[0] == {"time": "08:00", "where": "KDEN",
                       "at_cruise": {"temp_c": -13, "cloud_pct": 0, "wind": "341/32"},
                       "freezing_level": "surface"}
    assert rows[0]["at_cruise"]["wind"] == "341/32"


async def test_a_missing_source_costs_only_its_layer():
    c = profile_clients(elevation=(503, ""), gairmet=(503, ""))
    p = await build(["KDEN", "KCOS"], datetime(2026, 12, 14, 15, tzinfo=timezone.utc), 9500, c=c)
    assert p.terrain == [] and p.icing_until is None
    assert [x.split(":")[0] for x in p.problems] == ["Terrain", "Icing G-AIRMETs"]
    assert profile_render.card(p, DENVER).startswith(b"\x89PNG")
    with pytest.raises(SourceError):
        await build(["KDEN", "KCOS"], datetime(2026, 12, 14, 15, tzinfo=timezone.utc), 9500,
                    c=profile_clients(openmeteo=(503, "")))


async def test_no_soundings_for_the_flight_time_is_an_error():
    with pytest.raises(SourceError, match="doesn't cover"):
        await build(["KDEN", "KCOS"], datetime(2026, 12, 18, 15, tzinfo=timezone.utc), 9500)


def test_cards_render():
    import asyncio

    p = asyncio.run(build(["KLAX", "KDEN"], datetime(2026, 12, 14, 8, tzinfo=timezone.utc), 11500, tas=140))
    png = profile_render.card(p, DENVER)
    assert png.startswith(b"\x89PNG")
    assert profile_render.alt_text(p, DENVER).startswith("Route profile KLAX → KDEN. Moderate icing")


def chat_ctx(c=None):
    c = c or profile_clients()
    cfg = guildcfg.effective({"schema_version": 1, "timezone": "America/Denver"})
    return tools.ToolContext(c.awc, c.nws, FleetCache(CLUB), cfg, lambda: PROFILE_TIME)


async def test_flight_plan_attaches_the_profile():
    ctx = chat_ctx()
    content, err = await tools.run(ctx, "flight_plan", {
        "route": ["KDEN", "KCOS"], "departure_local": "2026-12-14 08:00", "cruise_altitude_ft": 9500,
        "tail": None, "power_pct": None, "stops": None, "profile": None})
    out = json.loads(content)
    assert not err
    assert "Below freezing down to the surface all along the route (HRRR/GFS model)." in out["attention"]
    assert "Nothing outside normal parameters found." not in out["attention"]
    assert not any("not an official forecast" in a for a in out["attention"])
    assert [c["time"] for c in out["profile"]["columns"]] == ["08:00", "08:10", "08:20", "08:30", "08:34"]
    assert out["profile"]["chart"].startswith("attached")
    [image] = ctx.attachments
    assert image.filename == "profile.png" and image.alt.startswith("Route profile KDEN → KCOS.")


async def test_flight_plan_without_the_profile_or_when_it_fails():
    args = {"route": ["KDEN", "KCOS"], "departure_local": "2026-12-14 08:00", "cruise_altitude_ft": 9500}
    ctx = chat_ctx()
    content, err = await tools.run(ctx, "flight_plan", {**args, "profile": False})
    assert not err and "profile" not in json.loads(content) and ctx.attachments == []

    ctx = chat_ctx(profile_clients(openmeteo=(503, "")))
    content, err = await tools.run(ctx, "flight_plan", args)
    out = json.loads(content)
    assert not err and "profile" not in out and ctx.attachments == []
    assert any(m.startswith("Route profile:") for m in out["missing_data"])
