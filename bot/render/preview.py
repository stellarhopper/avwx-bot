"""Render every card from the test fixtures, to check layouts by eye.

    python -m bot.render.preview [out_dir]

No network and no Discord: the inputs are the saved API responses in
tests/fixtures/, with "now" pinned to just after they were captured.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from ..config import ROOT
import asyncio

from .. import alerting, briefing, guildcfg, hazards, icing, mountain, profile, regions, route
from ..sources import awc, nws, openmeteo
from ..sources.http import Http
from ..sources.awc import Metar, Taf
from ..wx import fmt, navlog, runways
from . import alert, brief, cards, theme, winds
from . import icing as icing_render
from . import mountain as mountain_render
from . import profile as profile_render

FIXTURES = ROOT / "tests" / "fixtures"
NOW = datetime(2026, 10, 24, 6, 40, tzinfo=timezone.utc)
TZ = fmt.zone("America/Denver")


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def render_all(out: Path) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    written = []

    def save(name: str, data: bytes) -> None:
        path = out / name
        path.write_bytes(data)
        written.append(path)

    metars = [Metar.from_api(d) for d in load("metar.json")]
    ends = {a["icaoId"]: runways.runway_ends(a["runways"], a["magdec"]) for a in load("airport.json")}
    save("metar.png", theme.stack([
        cards.metar_card(m, units=fmt.Units(), tz=TZ, now=NOW, runways=ends.get(m.station)) for m in metars
    ]))
    tafs = [Taf.from_api(d) for d in load("taf.json")]
    save("taf.png", theme.stack([cards.taf_card(t, tz=TZ, now=NOW) for t in tafs]))

    board = sample_board()
    save("mountain.png", mountain_render.render(board, tz=TZ, units=fmt.Units()))
    data = sample_brief()
    data.mountain = board
    data.icing = sample_icing(
        "KBJC", NOW, gairmets=[load("gairmet.json")], pireps="pirep.json", freezing="openmeteo_fzlvl.json",
        metars=load("metar.json"), tafs=load("taf.json"), stations=[{"icaoId": "KBJC", "site": "Broomfield/Jeffco", "lat": 39.909,
                                              "lon": -105.117, "elev": 1729}],
    )
    save("brief.png", brief.render(data))
    # An evening outlook: forecasts from 06:00 local the next morning.
    data.title, data.target = "Outlook for Sat 24 Oct", datetime(2026, 10, 24, 6, 0, tzinfo=TZ)
    save("brief_outlook.png", brief.render(data))
    # A night of icing at St. Louis, from the icing fixtures.
    stl = sample_icing(
        "KSTL", ICING_NOW, gairmets=[load(f"icing/gairmet_zulu_f{h}.json") for h in (0, 3, 6, 9, 12)],
        pireps="icing/pirep_kstl.json", freezing="icing/openmeteo_fzlvl_kstl.json",
        metars=load("icing/metar.json"), tafs=load("icing/taf.json"), stations=load("icing/stationinfo.json"),
    )
    save("icing.png", icing_render.card(stl, fmt.zone("America/Chicago")))
    # Route profiles from fixtures/profile: KLAX to KDEN overnight, through
    # an icing G-AIRMET, and a short morning hop with 10-minute columns.
    save("profile.png", profile_render.card(
        sample_profile(["KLAX", "KDEN"], datetime(2026, 12, 14, 8, tzinfo=timezone.utc), 11500, tas=140), TZ))
    save("profile_short.png", profile_render.card(
        sample_profile(["KDEN", "KCOS"], datetime(2026, 12, 14, 15, tzinfo=timezone.utc), 9500), TZ))
    w = sample_brief().winds
    save("winds.png", winds.winds_card(w.site, w.valid, w.levels, units=fmt.Units(), model=w.model, tz=TZ))
    floods = [nws.Alert.from_feature(f) for f in load("nws_alerts_co.json")["features"]]
    [flood, *_] = alerting.nws_candidates(floods, ["Flood Warning"], NOW)
    metar = Metar.from_api({**load("metar.json")[3], "wxString": "+TSRA", "wgst": 44})
    gust = alerting.metar_candidates([metar], thunderstorm=True, gust_kt=35, funnel=True, now=metar.observed)
    save("alert.png", theme.stack([alert.alert_card(c, tz=TZ, now=NOW) for c in [flood, *gust]]))
    return written


class FixtureHttp(Http):
    """Serves the few products the mountain board needs from tests/fixtures."""

    def __init__(self) -> None:
        super().__init__("preview")

    async def _fetch(self, url, params, accept):
        product = url.rsplit("/", 1)[-1]
        if product == "metar":
            ids = set((params or {}).get("ids", "").split(","))
            reports = {d["icaoId"]: d for d in load("metar_mountain.json") + load("metar.json")}
            return 200, json.dumps([d for k, d in reports.items() if k in ids])
        if product == "gairmet" and "fore" in (params or {}):
            return 200, (FIXTURES / "profile" / f"gairmet_ice_f{params['fore']}.json").read_text()
        if product in ("gairmet", "pirep"):
            return 200, (FIXTURES / f"{product}.json").read_text()
        if "open-meteo" in url:
            # Nearest captured point to each asked for.
            lats = [float(v) for v in params["latitude"].split(",")]
            lons = [float(v) for v in params["longitude"].split(",")]
            if url.endswith("/elevation"):
                rows = load("profile/elevation.json")
                return 200, json.dumps({"elevation": [
                    min(rows, key=lambda r: (r[0] - a) ** 2 + (r[1] - b) ** 2)[2] for a, b in zip(lats, lons)]})
            # Soundings for the route profiles; otherwise the winds-aloft
            # capture for the 24 Oct fixtures.
            hourly = params.get("hourly", "")
            entries = load("profile/openmeteo_levels.json" if "cloud_cover_" in hourly else "openmeteo_gfs.json")
            return 200, json.dumps([
                min(entries, key=lambda e: (e["latitude"] - a) ** 2 + (e["longitude"] - b) ** 2)
                for a, b in zip(lats, lons)])
        if "/products/types/AFD" in url:
            return 200, json.dumps({"@graph": [{"id": "afd"}]})
        if "/products/" in url:
            return 200, (FIXTURES / "afd_bou.json").read_text()
        return 404, ""


def sample_board() -> mountain.MountainBoard:
    http = FixtureHttp()
    region = regions.get("co_front_range")
    cfg = guildcfg.effective({"schema_version": 1})
    return asyncio.run(mountain.build(awc.Awc(http), nws.Nws(http), region, cfg, now=NOW))


ICING_NOW = datetime(2026, 12, 14, 4, 53, 55, tzinfo=timezone.utc)
PROFILE_NOW = datetime(2026, 12, 14, 6, 7, tzinfo=timezone.utc)


def sample_profile(idents, departure, cruise, *, tas=110) -> profile.RouteProfile:
    points = [route.airport_by_ident(i) for i in idents]
    log = navlog.build([navlog.Waypoint(p.ident, p.lat, p.lon, p.elevation_ft) for p in points],
                       departure=departure, tas_kt=tas, burn_gph=12, cruise_alt_ft=cruise,
                       winds=[None] * (len(points) - 1))
    return asyncio.run(profile.build(awc.Awc(FixtureHttp()), points, log, cruise_alt_ft=cruise, now=PROFILE_NOW))


def sample_icing(ident, now, *, gairmets, pireps, freezing, metars, stations, tafs=()) -> icing.IcingReport:
    """An icing report from fixtures, the way icing.build would make it."""
    info = next(d for d in stations if d["icaoId"] == ident)
    station = awc.Station(ident, info["site"], info["lat"], info["lon"], info["elev"] * 3.28084, "", "US")
    areas = [a for data in gairmets for d in data if d["hazard"] == "ICE" and (a := awc._icing_area(d))]
    report = icing.IcingReport(
        station=ident, name=station.name, position=station.position, elevation_ft=round(station.elevation_ft),
        generated=now, start=now, hours=icing.WINDOW_HOURS, radius_nm=icing.RADIUS_NM,
    )
    report.areas = icing.areas_near(areas, station.position, icing.RADIUS_NM, now, report.end)
    report.freezing = openmeteo.parse_freezing_levels(load(freezing))
    reps = [awc.Pirep.from_api(d) for d in load(pireps)]
    report.pireps = sorted((p for p in reps if p.reports_icing), key=lambda p: p.observed or now, reverse=True)
    report.cloud_pireps = sorted((p for p in reps if p.cloud_tops()), key=lambda p: p.observed or now, reverse=True)
    report.taf = next((Taf.from_api(d) for d in tafs if d["icaoId"] == ident), None)
    report.metar = next((Metar.from_api(d) for d in metars if d["icaoId"] == ident), None)
    return report


def sample_brief() -> briefing.BriefData:
    """A brief assembled from the fixtures, the way briefing.gather would."""
    metars = {m.station: m for m in (Metar.from_api(d) for d in load("metar.json"))}
    tafs = {t.station: t for t in (Taf.from_api(d) for d in load("taf.json"))}
    airports = ["KBJC", "KAPA", "KDEN", "KLXV"]
    stations = {
        s: awc.Station(s, s, metars[s].lat, metars[s].lon, metars[s].elevation_ft, "CO", "US") for s in airports
    }
    points = [st.position for st in stations.values()]
    area = [awc._sigmet(d) for d in load("airsigmet.json")] + [
        awc._gairmet(d) for d in load("gairmet.json") if d["geometryType"] == "AREA"
    ]
    den = next(e for e in load("openmeteo_gfs.json") if abs(e["latitude"] - 39.8) < 0.2)
    valid = datetime(2026, 10, 24, 9, tzinfo=timezone.utc)
    alerts = [nws.Alert.from_feature(f) for f in load("nws_alerts_co.json")["features"]]
    afd = nws.Discussion("BOU", datetime(2026, 10, 24, 5, 30, tzinfo=timezone.utc), load("afd_bou.json")["productText"])
    return briefing.BriefData(
        title="Brief — Sat 24 Oct",
        generated=NOW,
        tz=TZ,
        units=fmt.Units(),
        airports=[briefing.AirportBrief(a, metars.get(a), tafs.get(a)) for a in airports],
        stations=stations,
        hazards=hazards.near(area, points, 150, NOW, hours=6),
        alerts=[a for a in alerts if hazards.alert_near(a, points, 150)][:3],
        pireps=[awc.Pirep.from_api(d) for d in load("pirep.json")],
        winds=briefing.WindsAloft("DEN", valid, openmeteo._site(den, f"{valid:%Y-%m-%dT%H:00}"), openmeteo.MODEL),
        afd=briefing.Afd("BOU", afd.issued, afd.aviation),
    )


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "preview"
    for path in render_all(target):
        print(path)
