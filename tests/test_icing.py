"""Icing: the G-AIRMET forecast, the GFS freezing level, PIREPs, and where
they're shown. The fixtures in fixtures/icing were captured together at
ICING_TIME, with moderate icing over St. Louis (see their README)."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from bot import clock, guildcfg, icing
from bot.chat import tools
from bot.fleet import FleetCache
from bot.render import icing as icing_render
from bot.sources.awc import Metar, Pirep, Station
from bot.sources.openmeteo import FreezingLevels
from conftest import fixture_json, fixture_text
from test_chat_tools import CLUB
from fakeapi import clients
from fakes import FakeGuild, FakeInteraction

ICING_TIME = datetime(2026, 12, 14, 4, 53, 55, tzinfo=timezone.utc)
CENTRAL = ZoneInfo("America/Chicago")


@pytest.fixture(autouse=True)
def icing_clock(monkeypatch):
    monkeypatch.setattr(clock, "now", lambda: ICING_TIME)


def api(ident="kstl", **overrides):
    return clients(**{
        "gairmet": lambda p: (200, fixture_text(f"icing/gairmet_zulu_f{p['fore']}.json")),
        "airsigmet": (200, fixture_text("icing/airsigmet.json")),
        "pirep": (200, fixture_text(f"icing/pirep_{ident}.json")),
        "metar": (200, fixture_text("icing/metar.json")),
        "taf": (200, fixture_text("icing/taf.json")),
        "stationinfo": (200, fixture_text("icing/stationinfo.json")),
        "openmeteo": (200, fixture_text(f"icing/openmeteo_fzlvl_{ident}.json")),
        **overrides,
    })


def station(ident="KSTL") -> Station:
    d = next(d for d in fixture_json("icing/stationinfo.json") if d["icaoId"] == ident)
    return Station(ident, d["site"], d["lat"], d["lon"], d["elev"] * 3.28084, d["state"], d["country"])


async def stl(**kw) -> icing.IcingReport:
    return await icing.build(api().awc, station(), now=ICING_TIME, **kw)


async def test_the_forecast_is_every_g_airmet_hour_of_icing_alone():
    c = api()
    areas = await c.awc.icing_forecast()
    asked = [p for url, p in c.http.requests if url.endswith("/gairmet")]
    assert sorted(int(p["fore"]) for p in asked) == [0, 3, 6, 9, 12]
    assert all(p["type"] == "zulu" and p["hazard"] == "ice" for p in asked)
    assert {a.forecast_hour for a in areas} == {0, 3, 6, 9, 12}
    fzl = next(a for a in areas if a.base == "FZL" and a.fzl_base == "SFC")
    # A base of FZL starts at the lowest freezing level in the area.
    assert fzl.base_ft() == 0 and fzl.top_ft() == int(fzl.top) * 100


async def test_one_missing_forecast_hour_is_left_out_but_all_missing_fails():
    def flaky(p):
        return (500, "oops") if p["fore"] == 6 else (200, fixture_text(f"icing/gairmet_zulu_f{p['fore']}.json"))

    areas = await api(gairmet=flaky).awc.icing_forecast()
    assert {a.forecast_hour for a in areas} == {0, 3, 9, 12}
    report = await icing.build(api(gairmet=(503, "down")).awc, station(), now=ICING_TIME)
    assert report.areas == [] and any(p.startswith("Icing G-AIRMETs") for p in report.problems)
    assert report.freezing is not None  # the rest still comes back


async def test_st_louis_night_of_icing():
    r = await stl()
    assert r.problems == []
    # Snapshots from 06Z to 15Z all cover the airport; 03Z ended before now.
    assert [a.area.valid.hour for a in r.areas if a.over] == [6, 9, 12, 15]
    assert all(icing.layer(a.area).startswith("freezing level (surface–") for a in r.areas)
    # Newest first, and only reports of icing.
    assert len(r.pireps) == 3 and all(p.reports_icing for p in r.pireps)
    assert r.pireps == sorted(r.pireps, key=lambda p: p.observed, reverse=True)

    lines = r.attention(CENTRAL)
    assert lines[0] == ("Moderate icing forecast over KSTL from 00:00 to 09:00 (G-AIRMET), "
                        "freezing level (surface–6,000 ft) to FL180.")
    assert lines[1] == "Freezing level 4,400 ft now, falling to 900 ft by 09:00."
    assert lines[2].startswith("Cloud above the freezing level")
    assert lines[3].startswith("3 icing PIREPs within 100 nm in the last 3 h; strongest LGT RIME")
    assert "GFS model" in lines[-1]


async def test_pennsylvania_steady_freezing_level_and_merged_layers():
    r = await icing.build(api("kipt").awc, station("KIPT"), now=ICING_TIME)
    lines = r.attention(ZoneInfo("America/New_York"))
    assert lines[0].endswith("(G-AIRMET), freezing level (4,000–9,000 ft) to FL190.")
    assert lines[1].startswith("Freezing level about 8,200 ft now, steady through")


async def test_an_outlook_looks_at_the_morning_it_is_for():
    start = ICING_TIME + timedelta(hours=9)
    r = await stl(start=start)
    # Only the snapshots overlapping 14:00Z onwards: 15Z (12:00 to 16:30).
    assert [a.area.valid.hour for a in r.areas] == [15]
    assert r.freezing_hours()[0][0] >= start
    assert "at 08:00" in r.freezing_line(CENTRAL)  # not "now"
    icing_render.card(r, CENTRAL)


def test_freezing_level_at_and_reaching_the_surface():
    def report(levels):
        r = icing.IcingReport("KXXX", "X", (40.0, -100.0), 1000, ICING_TIME, ICING_TIME, 12, 25)
        r.freezing = FreezingLevels([(ICING_TIME + timedelta(hours=i), ft) for i, ft in enumerate(levels)], 900)
        return r

    tz = timezone.utc
    assert report([800, 900, 2500]).freezing_line(tz) == "Freezing level at the surface now, rising to 2,500 ft by 06:53."
    assert report([800, 900]).freezing_line(tz) == "Freezing level at the surface now through 05:53."
    assert report([3000, 2000, 900]).freezing_line(tz) == "Freezing level 3,000 ft now, down to the surface by 06:53."
    assert report([3000, 3600]).freezing_line(tz) == "Freezing level about 3,000 ft now, steady through 05:53."


async def test_freezing_precipitation_and_quiet_conditions():
    metar = Metar.from_api({**fixture_json("icing/metar.json")[0], "wxString": "-FZRA BR"})
    r = await stl(metar=metar, fetch_reports=False)
    assert r.attention(CENTRAL)[0] == "KSTL is reporting freezing precipitation (-FZRA)."

    quiet = icing.IcingReport("KSTL", "St Louis", station().position, 535, ICING_TIME, ICING_TIME, 12, 25)
    assert quiet.attention(CENTRAL) == ["No icing forecast within 25 nm or reported within 100 nm."]


def test_icing_intensity_order():
    assert [icing.icing_rank(x) for x in ("NEG", "TRC", "LGT", "LGT-MOD", "MOD", "MOD-SEV", "SEV")] == [
        0, 1, 2, 3, 3, 4, 4]


async def test_the_icing_command_posts_the_card():
    import types

    from bot.cogs import brief as brief_cog
    from bot.store import Store

    c = api()
    bot = types.SimpleNamespace(store=Store(":memory:"), awc=c.awc, nws=c.nws, http_client=c.http, guilds=[])
    guild = FakeGuild([])
    bot.store.set_config(guild.id, {"schema_version": 1, "home_airports": ["KSTL"],
                                    "timezone": "America/Chicago"}, actor_id=None)
    cog = brief_cog.Briefs(bot)
    i = FakeInteraction(guild)
    await cog.icing.callback(cog, i)
    [(kind, content, kw)] = [r for r in i.record if r[0] == "followup"]
    assert content.startswith("**Icing — KSTL**\nModerate icing forecast over KSTL")
    assert kw["file"].filename == "icing.png" and "Freezing level" in kw["file"].description


def test_the_command_can_be_switched_off():
    from bot.tree import command_disabled

    assert command_disabled({"schema_version": 1, "commands": {"icing": False}}, "icing")
    assert not command_disabled({"schema_version": 1}, "icing")


async def test_chat_gets_the_attention_list_and_the_card():
    c = api()
    cfg = guildcfg.effective({"schema_version": 1, "timezone": "America/Chicago", "home_airports": ["KSTL"]})
    ctx = tools.ToolContext(c.awc, c.nws, FleetCache(CLUB), cfg, lambda: ICING_TIME)
    content, err = await tools.run(ctx, "icing", {"airport": None})
    out = json.loads(content)
    assert not err and out["airport"] == "KSTL"
    assert out["attention"][0].startswith("Moderate icing forecast over KSTL")
    assert [f["valid"][-6:-1] for f in out["icing_forecast_g_airmet"]] == ["0600Z", "0900Z", "1200Z", "1500Z"]
    assert out["freezing_level_gfs_model"][0]["level"] == "4,400 ft"
    assert len(out["icing_pireps"]) == 3 and out["missing"] == []

    content, err = await tools.run(ctx, "attach_card", {"kind": "icing", "airports": ["KSTL"]})
    assert not err and ctx.attachments[0].filename == "icing.png"
    assert "Moderate icing" in json.loads(content)["attention"][0]


# ---------------------------------------------------------------- clouds


async def test_metar_and_taf_cloud_layers_over_the_window():
    r = await stl()
    assert r.cloud_lines(CENTRAL) == [
        "Now (METAR 21:51): BKN 8,500 ft, OVC 25,000 ft above the ground",
        "22:53–04:00 (TAF): OVC 5,000 ft above the ground",
        "04:00–10:53 (TAF): BKN 1,500 ft above the ground, -SN",
        "07:00–10:53 (TEMPO): OVC 700 ft above the ground, -SN",
    ]
    # Bases above the GFS freezing level, the METAR's included. OVC 25,000 is
    # above the icing forecast's FL180 top, so it isn't worth saying.
    assert r.cloud_above_freezing(CENTRAL) == (
        "Cloud above the freezing level, so below 0°C in cloud (bases above the ground): "
        "BKN 8,500 ft now (METAR); OVC 5,000 ft from 22:53 (TAF); BKN 1,500 ft from 05:00 (TAF).")
    assert r.cloud_above_freezing(CENTRAL) in r.attention(CENTRAL)


async def test_an_outlook_has_no_metar_clouds():
    r = await stl(start=ICING_TIME + timedelta(hours=9))
    # BKN015 -SN, then OVC015 from 18Z and OVC050 from 23Z; no METAR, since
    # it says nothing about tomorrow.
    assert [span.source for span in r.cloud_spans()] == ["TAF", "TAF", "TAF", "TEMPO"]


def test_a_ceiling_without_a_layer_is_an_obscured_sky():
    assert icing.cloud_layers([], 300) == (("VV", 300),)
    assert icing.cloud_layers([{"cover": "OVC", "base": 300}], 300) == (("OVC", 300),)
    assert icing.cloud_layers([{"cover": "CLR"}]) == ()


def test_pilots_reported_cloud_tops():
    # Real PIREPs from around Columbus, OH, captured at 05:41Z on 14 Dec.
    reps = [Pirep.from_api(d) for d in fixture_json("icing/pirep_clouds_kcmh.json")]
    tops = [(p, t) for p in reps for t in p.cloud_tops()]
    assert tops and all(cover in ("FEW", "SCT", "BKN", "OVC") and top > 0 for _, (cover, top) in tops)
    # "OVC044" is a top of 4,400 ft; a layer with no top given doesn't count.
    fwa = next(p for p in reps if "/SK OVC044" in p.raw)
    assert fwa.cloud_tops() == [("OVC", 4400)]
    assert not next(p for p in reps if "/SK 015OVC" in p.raw).cloud_tops()

    r = icing.IcingReport("KCMH", "Columbus", (39.99, -82.89), 815, ICING_TIME, ICING_TIME, 12, 25)
    r.cloud_pireps = sorted((p for p in reps if p.cloud_tops()), key=lambda p: p.observed, reverse=True)
    line = r.tops_line(ZoneInfo("America/New_York"))
    assert line.startswith("Cloud tops reported by pilots within 100 nm: ") and line.endswith("(above sea level).")
    icing_render.card(r, ZoneInfo("America/New_York"))


async def test_chat_gets_the_clouds_too():
    c = api()
    cfg = guildcfg.effective({"schema_version": 1, "timezone": "America/Chicago", "home_airports": ["KSTL"]})
    ctx = tools.ToolContext(c.awc, c.nws, FleetCache(CLUB), cfg, lambda: ICING_TIME)
    out = json.loads((await tools.run(ctx, "icing", {"airport": None}))[0])
    assert out["clouds_metar_taf"][1] == "22:53–04:00 (TAF): OVC 5,000 ft above the ground"
    assert any(a.startswith("Cloud above the freezing level") for a in out["attention"])
