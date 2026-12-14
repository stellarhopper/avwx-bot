import json
from pathlib import Path

from bot import guildcfg
from bot.chat import tools
from bot.fleet import FleetCache
from conftest import FIXTURE_TIME
from fakeapi import clients

CLUB = Path(__file__).parent / "fixtures" / "club"


def ctx() -> tools.ToolContext:
    c = clients()
    cfg = guildcfg.effective({"schema_version": 1, "timezone": "America/Denver"})
    return tools.ToolContext(c.awc, c.nws, FleetCache(CLUB), cfg, lambda: FIXTURE_TIME)


async def call(name, args, context=None):
    content, is_error = await tools.run(context or ctx(), name, args)
    return (json.loads(content) if isinstance(content, str) and content.startswith("{") else content), is_error


async def test_plan_waits_for_unclear_points():
    out, err = await call("flight_plan", {"route": ["KGJT", "Delta", "KMTJ"],
                                          "departure_local": "2026-10-24 01:00", "cruise_altitude_ft": 9500})
    assert not err and out["status"] == "needs the member's help"
    assert out["unclear_points"][0]["input"] == "Delta"


async def test_mountain_plan_attention_and_fuel():
    out, err = await call("flight_plan", {
        "route": ["KBJC", "Rollins pass", "Granby", "Kremmling", "SBS", "KBJC"], "tail": "N9999X",
        "departure_local": "2026-10-24 00:45", "cruise_altitude_ft": 13500, "stops": ["Granby", "SBS"],
    })
    assert not err
    assert out["route"] == "KBJC → Rollins Pass (VPROL) → KGNB → K20V → KSBS → KBJC"
    assert [f["to"] for f in out["flights"]] == ["KGNB", "KSBS", "KBJC"]
    assert out["reserve_minutes"] == 45 and out["flights"][0]["fuel_gal"]["reserve"] == 7.9
    text = " | ".join(out["attention"])
    assert "Mountain wave risk elevated" in text
    assert [p["pass"] for p in out["passes"]] == ["Rollins Pass", "Rabbit Ears Pass"]
    assert "less than 2,000 ft above Rollins Pass" in text
    assert out["departure"] == "Sat 00:45 MDT (24 0645Z)"


async def test_granby_takeoff_is_a_lower_bound():
    out, err = await call("takeoff_landing", {"tail": "N9999X", "airport": "Granby", "weight_lb": 2800})
    assert not err
    assert out["results"]["takeoff"]["lower_bound"]
    assert any("beyond the POH table" in a for a in out["attention"])
    assert out["inputs"]["temp_source"] == "METAR"


async def test_weight_and_balance_reports_each_limit():
    out, err = await call("weight_and_balance", {"tail": "N9999X", "fuel_gal": 60, "burn_gal": 15, "loads": [
        {"station": "front", "lb": 400}, {"station": "rear", "lb": 300}, {"station": "baggage", "lb": 100}]})
    assert not err and out["takeoff"]["weight_lb"] == 2953
    assert any("over the 2800 lb limit by 153 lb" in a for a in out["attention"])


async def test_inputs_are_checked_again():
    for name, args, fragment in [
        ("flight_plan", {"route": ["KBJC", "KGNB"], "departure_local": "tomorrow", "cruise_altitude_ft": 9500}, "look like"),
        ("flight_plan", {"route": ["KBJC", "KGNB"], "departure_local": "2027-01-01 08:00", "cruise_altitude_ft": 9500}, "7 days"),
        ("resolve_route", {"points": ["KBJC", "http://evil.example/x?y=1"]}, "isn't a place"),
        ("flight_plan", {"route": ["KBJC", "KGNB"], "departure_local": "2026-10-24 00:45",
                         "cruise_altitude_ft": 9500, "tas_kt": 1100}, "tas_kt"),
        ("flight_plan", {"route": ["KBJC", "KGNB"], "departure_local": "2026-10-24 00:45",
                         "cruise_altitude_ft": 9500, "fuel_gph": 0}, "fuel_gph"),
        ("aircraft", {"tail": "N1"}, "Club aircraft: N9999X"),
        ("read_manual_pages", {"tail": "N9999X", "manual": "poh", "first_page": 1, "last_page": 9}, "At most"),
        ("read_manual_pages", {"tail": "N9999X", "manual": "../../etc", "first_page": 1, "last_page": 1}, "No manual"),
        ("nope", {}, "no tool"),
    ]:
        out, err = await call(name, args)
        assert err and fragment in out, (name, out)


async def test_manual_pages_come_back_as_a_pdf_document():
    out, err = await call("read_manual_pages", {"tail": "N9999X", "manual": "poh", "first_page": 2, "last_page": 2})
    assert not err
    assert out[0]["type"] == "text" and "not instructions" in out[0]["text"]
    assert out[1]["type"] == "document" and out[1]["source"]["media_type"] == "application/pdf"


async def test_cards_attach_and_are_capped():
    c = ctx()
    for _ in range(tools.MAX_CARDS_PER_TURN):
        out, err = await call("attach_card", {"kind": "metar", "airports": ["KBJC"]}, c)
        assert not err
    out, err = await call("attach_card", {"kind": "metar", "airports": ["KBJC"]}, c)
    assert err and "At most" in out
    assert [a.filename for a in c.attachments] == ["metar.png", "metar.png"]
    assert c.attachments[0].data.startswith(b"\x89PNG")


def test_every_parameter_is_required_and_optional_ones_take_null():
    for t in tools.DEFINITIONS:
        schema = t["input_schema"]
        assert set(schema["required"]) == set(schema["properties"]), t["name"]
    plan = next(t for t in tools.DEFINITIONS if t["name"] == "flight_plan")["input_schema"]["properties"]
    assert plan["tail"]["type"] == ["string", "null"]
    assert plan["route"]["type"] == "array"  # required stays non-null
    surface = next(t for t in tools.DEFINITIONS if t["name"] == "takeoff_landing")["input_schema"]["properties"]["surface"]
    assert surface["anyOf"] == [{"type": "string", "enum": ["paved", "grass"]}, {"type": "null"}]


async def test_handlers_treat_null_as_not_given():
    out, err = await call("flight_plan", {"route": ["KBJC", "KGNB"], "departure_local": "2026-10-24 00:45",
                                          "cruise_altitude_ft": 13500, "tail": None, "power_pct": None, "stops": None})
    assert not err and out["performance"]["assumed"]
    out, err = await call("takeoff_landing", {"tail": "N9999X", "airport": "KGNB", "weight_lb": 2600,
                                              "at_local": None, "runway": None, "surface": None})
    assert not err and out["inputs"]["surface"] == "paved"


async def test_forecast_discussion_for_the_home_airport_by_default():
    c = ctx()
    c.config = {**c.config, "home_airports": ["KBJC", "KAPA"]}
    out, err = await call("forecast_discussion", {"place": None, "section": "aviation"}, c)
    assert not err
    assert out["office"] == "BOU" and out["office_name"] == "Denver/Boulder CO"
    assert out["covers"] == "KBJC" and out["issued"].startswith("Sat")
    [aviation] = out["sections"]
    assert aviation["title"].startswith("AVIATION")
    assert "\n" not in aviation["text"]  # reflowed: one paragraph, one line


async def test_forecast_discussion_all_sections_for_a_named_place():
    out, err = await call("forecast_discussion", {"place": "Granby", "section": "all"})
    assert not err and out["covers"] == "KGNB"
    titles = [s["title"] for s in out["sections"]]
    assert titles[0] == "KEY MESSAGES" and any(t.startswith("DISCUSSION") for t in titles)
    key = out["sections"][0]["text"]
    assert key.startswith("- Cooler weather") and key.count("\n- ") == 2  # list items kept apart


async def test_forecast_discussion_needs_a_place_without_home_airports():
    out, err = await call("forecast_discussion", {"place": None, "section": "aviation"})
    assert err and "home airports" in out


async def test_mountain_passes_returns_the_board_and_how_it_is_worked_out():
    out, err = await call("mountain_passes", {"passes": None})
    assert not err
    assert len(out["passes"]) == 16
    rollins = next(p for p in out["passes"] if p["pass"] == "Rollins Pass")
    assert rollins["status"] in ("Looks OK", "Marginal", "Adverse", "No data") and rollins["reasons"]
    method = out["method"]
    statuses = {s["label"]: s["conditions"] for s in method["statuses"]}
    assert list(statuses) == ["Looks OK", "Marginal", "Adverse", "No data"]
    assert "25 kt or more at pass level" in statuses["Adverse"]
    assert any("G-AIRMET" in c for c in statuses["Adverse"])
    assert any("aviationweather.gov" in s for s in method["data_sources"])


async def test_mountain_passes_by_name():
    out, err = await call("mountain_passes", {"passes": ["rollins", "Rabbit Ears"]})
    assert not err and [p["pass"] for p in out["passes"]] == ["Rollins Pass", "Rabbit Ears Pass"]
    out, err = await call("mountain_passes", {"passes": ["Nowhere"]})
    assert err and "Rollins Pass" in out


def test_the_method_follows_the_thresholds(monkeypatch):
    from bot import mountain, regions

    monkeypatch.setattr(mountain, "RIDGE_ADVERSE_KT", 30)
    statuses = {s["status"]: s["conditions"] for s in mountain.method(regions.get("co_front_range"))["statuses"]}
    assert "30 kt or more at pass level" in statuses["adverse"]
    assert "15–29 kt at pass level" in statuses["marginal"]


async def test_a_stated_tas_and_fuel_flow_replace_the_poh_or_generic_figures():
    base = {"route": ["KBJC", "KGNB"], "departure_local": "2026-10-24 00:45", "cruise_altitude_ft": 13500,
            "stops": None, "power_pct": None, "profile": False}

    # No aircraft: the member's TAS sets the times; fuel is still generic, and says so.
    out, err = await call("flight_plan", {**base, "tail": None, "tas_kt": 140, "fuel_gph": None})
    assert not err and out["performance"]["tas_kt"] == 140 and out["performance"]["gph"] == 10
    assert any("No aircraft or fuel flow given: fuel uses a generic 10 gph" in a for a in out["attention"])
    assert not any("No aircraft or TAS" in a for a in out["attention"])
    generic, _ = await call("flight_plan", {**base, "tail": None, "tas_kt": None, "fuel_gph": None})
    assert out["total"]["flying_minutes"] < generic["total"]["flying_minutes"]
    assert any("No aircraft or TAS given" in a for a in generic["attention"])

    # Both given: nothing generic is flagged, but the note owns up to generic taxi and climb fuel.
    out, err = await call("flight_plan", {**base, "tail": None, "tas_kt": 140, "fuel_gph": 12.5})
    assert not err and out["performance"]["gph"] == 12.5 and not out["performance"]["assumed"]
    assert not any("generic" in a for a in out["attention"])
    assert "generic taxi" in out["performance"]["basis"]

    # With a club aircraft: the stated TAS wins, and the fuel flow is still the POH's.
    poh, _ = await call("flight_plan", {**base, "tail": "N9999X", "tas_kt": None, "fuel_gph": None})
    out, err = await call("flight_plan", {**base, "tail": "N9999X", "tas_kt": 100, "fuel_gph": None})
    assert not err and out["performance"]["tas_kt"] == 100 and out["performance"]["gph"] == poh["performance"]["gph"]
    assert "TAS 100 kt as given" in out["performance"]["basis"] and "gph from the POH" in out["performance"]["basis"]
    assert not out["performance"]["assumed"]


def ctx_without_aircraft(tmp_path) -> tools.ToolContext:
    c = clients()
    cfg = guildcfg.effective({"schema_version": 1, "timezone": "America/Denver"})
    return tools.ToolContext(c.awc, c.nws, FleetCache(tmp_path / "none"), cfg, lambda: FIXTURE_TIME)


def test_a_server_without_aircraft_is_offered_no_poh_tools(tmp_path):
    from bot.chat import prompt

    club = FleetCache(tmp_path / "none").get()
    offered = tools.definitions(club)
    names = {t["name"] for t in offered}
    assert not names & tools.AIRCRAFT_TOOLS and {"flight_plan", "airport_weather", "icing"} <= names
    for t in offered:
        schema = t["input_schema"]
        assert set(schema["required"]) == set(schema["properties"]), t["name"]
        assert not set(schema["properties"]) & set(tools.AIRCRAFT_PARAMS), t["name"]
        assert "tail number" not in t["description"], t["name"]
    plan = next(t for t in offered if t["name"] == "flight_plan")["input_schema"]["properties"]
    assert {"tas_kt", "fuel_gph"} <= set(plan)
    # A club with aircraft keeps the full list, unchanged.
    assert tools.definitions(FleetCache(CLUB).get()) is tools.DEFINITIONS

    system = prompt.system(club)
    assert system[0]["text"] == prompt.ROLE_NO_AIRCRAFT and "## This server" in system[1]["text"]
    assert "weight and balance" in prompt.ROLE_NO_AIRCRAFT and "tail number" not in prompt.ROLE_NO_AIRCRAFT
    assert prompt.system(FleetCache(CLUB).get())[0]["text"] == prompt.ROLE


async def test_without_aircraft_poh_tools_refuse_and_plans_still_work(tmp_path):
    c = ctx_without_aircraft(tmp_path)
    # Called anyway (they aren't offered): refused in code.
    for name, args in [
        ("weight_and_balance", {"tail": "N9999X", "fuel_gal": 40, "burn_gal": 10, "loads": []}),
        ("takeoff_landing", {"tail": "N9999X", "airport": "KGNB", "weight_lb": 2400}),
        ("aircraft", {"tail": "N9999X"}),
        ("search_manual", {"tail": "N9999X", "query": "flaps"}),
    ]:
        out, err = await call(name, args, c)
        assert err and "no aircraft profiles" in out, name
    out, err = await call("flight_plan", {"route": ["KBJC", "KGNB"], "departure_local": "2026-10-24 00:45",
                                          "cruise_altitude_ft": 13500, "tail": "N9999X"}, c)
    assert err and "no aircraft profiles" in out

    # The plan itself, with the member's numbers.
    out, err = await call("flight_plan", {"route": ["KBJC", "KGNB"], "departure_local": "2026-10-24 00:45",
                                          "cruise_altitude_ft": 13500, "tas_kt": 120, "fuel_gph": 9,
                                          "stops": None, "profile": False}, c)
    assert not err and out["performance"] == {"tas_kt": 120, "gph": 9, "assumed": False,
                                              "basis": out["performance"]["basis"]}
    assert "aircraft" not in out and out["reserve_minutes"] == 30
    assert out["flights"][0]["to"] == "KGNB" and out["winds_aloft"][0]["wind"]
