"""Winds aloft from the HRRR/GFS models via Open-Meteo, now the only source
(NOAA retired the FB in November 2026)."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from bot import briefing, guildcfg, mountain, regions
from bot.chat import tools
from bot.fleet import FleetCache
from bot.render import brief as brief_render
from bot.render import mountain as mountain_render
from bot.render import winds as winds_render
from bot.sources import openmeteo
from bot.sources.http import SourceError
from bot.wx import fmt
from conftest import FIXTURE_TIME, FIXTURES
from fakeapi import clients

REGION = regions.get("co_front_range")


def model_requests(c):
    return [p for url, p in c.http.requests if "open-meteo" in url]


def test_pressure_levels_sit_at_their_standard_altitudes():
    # ICAO standard atmosphere tables: 700 hPa 3,012 m, 500 hPa 5,574 m, 250 hPa 10,363 m.
    for hpa, metres in ((700, 3012), (500, 5574), (250, 10363)):
        assert abs(openmeteo.pressure_altitude_ft(hpa) - metres * 3.28084) < 25


async def test_winds_at_named_sites_for_the_nearest_hour():
    c = clients()
    om = openmeteo.OpenMeteo(c.http)
    forecast = await om.winds_aloft(["DEN", "gjt"], FIXTURE_TIME)  # 06:40Z
    assert forecast.valid == datetime(2026, 10, 24, 7, tzinfo=timezone.utc) and forecast.valid_text == "240700Z"
    assert forecast.model == openmeteo.MODEL and set(forecast.sites) == {"DEN", "GJT"}
    den = forecast.site("KDEN")
    # Denver's model ground is 5,400 ft, so 3k and 6k are left out, as the FB did.
    assert 3000 not in den and 6000 not in den and {9000, 12000, 18000, 39000} <= set(den)
    # 18,000 ft is within 300 ft of 500 hPa, so it is nearly that level's value.
    captured = json.loads((FIXTURES / "openmeteo_gfs.json").read_text())[0]["hourly"]
    i = captured["time"].index("2026-10-24T07:00")
    assert abs(den[18000].speed_kt - captured["wind_speed_500hPa"][i]) <= 1
    assert abs(den[18000].direction - captured["wind_direction_500hPa"][i]) <= 3

    # Only the sites asked for, from the pinned model blend, and a later hour
    # the same day comes from the same (cached) request.
    [params] = model_requests(c)
    assert len(params["latitude"].split(",")) == 2 and params["models"] == openmeteo.MODELS
    later = await om.winds_aloft(["DEN", "GJT"], FIXTURE_TIME + timedelta(hours=8))
    assert later.valid.hour == 15 and len(model_requests(c)) == 1


async def test_winds_refuse_unknown_sites_and_times_out_of_reach():
    om = openmeteo.OpenMeteo(clients().http)
    with pytest.raises(SourceError, match="no winds-aloft site"):
        await om.winds_aloft(["XYZ"], FIXTURE_TIME)
    with pytest.raises(SourceError, match="don't reach"):
        await om.winds_aloft(["DEN"], FIXTURE_TIME + timedelta(days=5))  # past the capture
    with pytest.raises(SourceError, match="that far ahead"):
        await om.winds_aloft(["DEN"], FIXTURE_TIME + timedelta(days=20))


async def test_winds_at_points_for_flight_legs():
    om = openmeteo.OpenMeteo(clients().http)
    near_den, near_pub = (39.8, -104.7), (38.3, -104.5)
    tables = await om.winds_at([near_den, near_pub, near_den],
                               [FIXTURE_TIME, FIXTURE_TIME + timedelta(hours=2), FIXTURE_TIME + timedelta(days=5)])
    assert tables[0][12000] != tables[1][12000]
    assert tables[2] == {}  # beyond the model: empty, not an error


async def test_the_board_brief_and_card_name_the_model():
    c = clients()
    board = await mountain.build(c.awc, c.nws, REGION, guildcfg.effective(None), FIXTURE_TIME)
    assert set(board.ridge_winds) == {"DEN", "GJT", "PUB", "ALS"} and board.winds_model == openmeteo.MODEL
    assert not any(p.startswith("Winds aloft") for p in board.problems)
    assert "HRRR/GFS models (Open-Meteo): model output" in mountain_render.board_alt(board)
    mountain_render.render(board, tz=None, units=fmt.Units())

    data = await briefing.gather(c.awc, c.nws, title="t", airports=["KBJC"], config=guildcfg.effective(None),
                                 include={"winds_aloft": True}, now=FIXTURE_TIME)
    assert data.winds.site == "DEN" and data.winds.model == openmeteo.MODEL
    data.mountain = board
    brief_render.render(data)

    w = data.winds
    winds_render.winds_card(w.site, w.valid, w.levels, units=fmt.Units(), model=w.model)
    assert "HRRR/GFS" in winds_render.winds_alt(w.site, w.levels, w.model)


async def test_chat_names_the_source_without_flagging_it():
    # Model winds are the normal source now, so they aren't an attention item.
    from test_chat_tools import CLUB

    c = clients()
    cfg = guildcfg.effective({"schema_version": 1, "timezone": "America/Denver"})
    ctx = tools.ToolContext(c.awc, c.nws, FleetCache(CLUB), cfg, lambda: FIXTURE_TIME)

    content, err = await tools.run(ctx, "mountain_passes", {"passes": None})
    out = json.loads(content)
    assert not err and out["winds_source"] == openmeteo.MODEL
    assert not any("model" in a.lower() for a in out["attention"])

    content, err = await tools.run(ctx, "flight_plan", {
        "route": ["KBJC", "KGNB"], "tail": "N9999X", "departure_local": "2026-10-24 01:00",
        "cruise_altitude_ft": 13500, "stops": None, "profile": False,
    })
    out = json.loads(content)
    assert not err and out["winds_aloft_source"] == openmeteo.MODEL
    assert not any("HRRR" in a for a in out["attention"])
    assert all(w["wind"] for w in out["winds_aloft"]) and out["winds_aloft"][0]["for"].startswith("Sat 01:")
