import types
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
import pytest

from bot import briefing, guildcfg
from bot.cogs import brief as brief_cog
from bot.cogs.wx import raw_block
from bot.sources.awc import Pirep
from bot.store import Store
from conftest import fixture_json
from fakeapi import clients
from fakes import FakeChannel, FakeGuild, FakeInteraction

NOW = datetime(2026, 10, 24, 6, 40, tzinfo=timezone.utc)


def cfg(**brief):
    return guildcfg.effective({"schema_version": 1, "home_airports": ["KBJC", "KAPA"], "brief": brief})


# ---------------------------------------------------------------- schedule


def at(local: str, day: int = 24) -> datetime:
    """A UTC instant from a Denver wall-clock time in late Oct 2026 (MDT, UTC-6).
    The 24th is a Saturday."""
    hh, mm = map(int, local.split(":"))
    return datetime(2026, 10, day, 0, mm, tzinfo=timezone.utc) + timedelta(hours=hh + 6)


ON = {"enabled": True, "channel_id": "123456789012345678"}


def slots(now, **brief):
    return [(s.day.isoformat(), s.time, s.outlook) for s in brief_cog.due_slots(now, cfg(**ON, **brief))]


def test_due_at_and_shortly_after_each_time():
    times = ["06:30", "12:00"]
    assert slots(at("06:29"), times=times) == []
    assert slots(at("06:30"), times=times) == [("2026-10-24", "06:30", False)]
    assert slots(at("07:29"), times=times) == [("2026-10-24", "06:30", False)]
    assert slots(at("07:31"), times=times) == []  # too late to be news
    assert slots(at("12:10"), times=times) == [("2026-10-24", "12:00", False)]


def test_from_18_00_a_brief_is_the_outlook_for_the_next_day():
    assert slots(at("17:59"), times=["17:59"]) == [("2026-10-24", "17:59", False)]
    assert slots(at("18:00"), times=["18:00"]) == [("2026-10-25", "18:00", True)]
    assert slots(at("23:45"), times=["23:45"]) == [("2026-10-25", "23:45", True)]
    # Still due a little after midnight: the late window crosses it.
    assert slots(at("00:15", day=25), times=["23:45"]) == [("2026-10-25", "23:45", True)]
    assert slots(at("00:15", day=25), times=["00:00"]) == [("2026-10-25", "00:00", False)]


def test_days_are_the_days_briefs_are_for():
    weekdays = ["mon", "tue", "wed", "thu", "fri"]
    # Friday evening's outlook is for Saturday: off. Sunday evening's is for Monday: on.
    assert slots(at("18:35", day=23), days=weekdays) == []
    assert slots(at("18:35", day=25), days=weekdays) == [("2026-10-26", "18:30", True)]
    assert slots(at("06:45", day=26), days=weekdays) == [("2026-10-26", "06:30", False)]
    assert slots(at("06:45"), days=weekdays) == []  # the 24th is a Saturday


def test_not_due_when_off_or_no_channel():
    assert brief_cog.due_slots(at("06:45"), cfg(enabled=False, channel_id="123456789012345678")) == []
    assert brief_cog.due_slots(at("06:45"), cfg(enabled=True)) == []


def test_due_uses_the_servers_time_zone():
    c = guildcfg.effective({"schema_version": 1, "timezone": "Europe/London",
                            "brief": {**ON, "times": ["07:00"]}})
    # 07:10 BST is 06:10Z.
    [slot] = brief_cog.due_slots(datetime(2026, 10, 24, 6, 10, tzinfo=timezone.utc), c)
    assert slot.day.isoformat() == "2026-10-24"


def test_an_old_single_time_also_gets_the_evening_outlook():
    c = guildcfg.effective({"schema_version": 1, "brief": {**ON, "time": "04:30"}})
    assert [s.time for s in brief_cog.due_slots(at("04:35"), c)] == ["04:30"]
    assert [s.time for s in brief_cog.due_slots(at("18:35"), c)] == ["18:30"]


# ---------------------------------------------------------------- gathering


async def test_gather_builds_every_section_from_fixtures():
    api = clients()
    data = await briefing.gather(
        api.awc, api.nws, title="T", airports=["KBJC", "KAPA", "KDEN"], config=cfg(),
        include=cfg()["brief"]["include"], now=NOW,
    )
    assert [a.station for a in data.airports] == ["KBJC", "KAPA", "KDEN"]
    assert data.airports[1].taf is not None
    assert data.winds.site == "DEN"
    assert data.afd.office == "BOU" and data.afd.aviation.startswith("Current radar")
    assert data.pireps and data.hazards is not None and data.alerts is not None
    assert data.problems == []
    # Icing at the first airport, for the brief's window. The 24 Oct capture
    # has no icing G-AIRMET near Colorado; the GFS freezing level falls with
    # the cold front.
    assert data.icing.station == "KBJC" and data.icing.problems == []
    assert data.icing.areas == [] and data.icing.freezing_hours()
    assert any("Freezing level" in line for line in data.icing.attention(data.tz))


async def test_gather_survives_a_failing_source():
    api = clients(pirep=(503, "down"), gairmet=(500, "oops"))
    data = await briefing.gather(
        api.awc, api.nws, title="T", airports=["KBJC"], config=cfg(), include=cfg()["brief"]["include"], now=NOW,
    )
    assert data.pireps is None and data.hazards is None
    assert any("PIREPs" in p for p in data.problems) and any("AIRMETs" in p for p in data.problems)
    assert data.airports[0].metar is not None


async def test_gather_skips_us_only_sections_abroad():
    api = clients()
    data = await briefing.gather(
        api.awc, api.nws, title="T", airports=["EGLL"], config=cfg(), include=cfg()["brief"]["include"], now=NOW,
    )
    assert data.alerts is None and data.afd is None
    assert not any("/points/" in url for url, _ in api.http.requests)


def test_notable_pireps_rank_moderate_and_wave_first():
    reps = [Pirep.from_api(d) for d in fixture_json("pirep.json")]
    notable = briefing.notable_pireps(reps)
    assert notable and all("MOD" in p.turbulence or p.mentions_wave or p.icing for p in notable)
    assert not any(p.turbulence == "NEG" and not p.mentions_wave for p in notable)


# ---------------------------------------------------------------- posting


def make_bot():
    api = clients()
    return types.SimpleNamespace(store=Store(":memory:"), awc=api.awc, nws=api.nws, http_client=api.http, guilds=[])


def slot(day="2026-10-24", hhmm="06:30", outlook=False):
    return brief_cog.Slot(date.fromisoformat(day), hhmm, outlook)


async def test_text_channel_briefs_share_a_thread_on_the_first():
    bot = make_bot()
    channel = FakeChannel("weather")
    guild = FakeGuild([channel])
    cog = brief_cog.Briefs(bot)
    c = cfg(enabled=True, channel_id=str(channel.id))
    first = await cog.post_brief(guild, c, slot("2026-10-24", "18:00", outlook=True))
    [msg] = channel.sent
    [thread] = channel.threads
    assert first.thread_id == thread.id and thread.name == "Brief — Sat 24 Oct"
    assert msg.content.startswith("**Outlook for Sat 24 Oct**")
    assert "```" not in msg.content and "METAR KBJC" not in msg.content
    assert msg.file.filename == "brief.png" and "KBJC" in msg.file.description
    assert "/discussion" in thread.sent[-1].content
    assert bot.store.get_post_context(guild.id, thread.id).airports == ["KBJC", "KAPA"]

    # The morning brief for the same day goes in that thread.
    second = await cog.post_brief(guild, c, slot("2026-10-24", "06:30"))
    assert len(channel.sent) == 1 and second.thread_id == thread.id
    assert thread.sent[-1].content.startswith("**Brief — Sat 24 Oct**")
    assert bot.store.brief_sent(guild.id, "2026-10-24", "18:00")
    assert bot.store.brief_sent(guild.id, "2026-10-24", "06:30")

    # The next day's outlook starts the next day's thread.
    await cog.post_brief(guild, c, slot("2026-10-25", "18:00", outlook=True))
    assert len(channel.sent) == 2 and [t.name for t in channel.threads][-1] == "Brief — Sun 25 Oct"


async def test_text_channel_without_thread_permission_still_gets_the_briefs():
    bot = make_bot()
    channel = FakeChannel("weather")
    guild = FakeGuild([channel])
    cog = brief_cog.Briefs(bot)

    async def refuse(**kwargs):
        raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "no threads")

    real_send = channel.send

    async def send(*args, **kwargs):
        msg = await real_send(*args, **kwargs)
        msg.create_thread = refuse
        return msg

    channel.send = send
    c = cfg(enabled=True, channel_id=str(channel.id))
    assert (await cog.post_brief(guild, c, slot(hhmm="05:00"))).thread_id is None
    assert (await cog.post_brief(guild, c, slot(hhmm="06:30"))).thread_id is None
    assert len(channel.sent) == 2 and channel.threads == []


async def test_forum_gets_one_tagged_post_per_day():
    bot = make_bot()
    forum = FakeChannel("briefs", kind=discord.ChannelType.forum, tags=("Brief",))
    guild = FakeGuild([forum])
    cog = brief_cog.Briefs(bot)
    c = cfg(enabled=True, channel_id=str(forum.id), forum_tag_id=str(forum.available_tags[0].id))
    posted = await cog.post_brief(guild, c, slot("2026-10-24", "18:00", outlook=True))
    [thread] = forum.threads
    assert posted.thread_id == thread.id and thread.name == "Brief — Sat 24 Oct"
    assert [t.name for t in thread.applied_tags] == ["Brief"]
    texts = [m.content for m in thread.sent]
    assert texts[0].startswith("**Outlook for Sat 24 Oct**")
    # No raw reports and no discussion text: the image has the discussion,
    # and /discussion gives all of it.
    assert not any("METAR" in t or "```" in t or "Forecast discussion" in t for t in texts)
    assert "/discussion" in texts[-1]
    assert bot.store.get_post_context(guild.id, thread.id).airports == ["KBJC", "KAPA"]

    # Archived overnight: reopened, and the morning brief goes in it.
    thread.archived = True
    await cog.post_brief(guild, c, slot("2026-10-24", "06:30"))
    assert len(forum.threads) == 1 and not thread.archived
    assert thread.sent[-1].content.startswith("**Brief — Sat 24 Oct**")


async def test_a_deleted_or_locked_day_thread_is_replaced():
    bot = make_bot()
    forum = FakeChannel("briefs", kind=discord.ChannelType.forum)
    guild = FakeGuild([forum])
    cog = brief_cog.Briefs(bot)
    c = cfg(enabled=True, channel_id=str(forum.id))
    await cog.post_brief(guild, c, slot(hhmm="05:00"))
    forum.threads.clear()  # deleted by a moderator
    await cog.post_brief(guild, c, slot(hhmm="06:30"))
    [thread] = forum.threads

    async def locked(*args, **kwargs):
        raise discord.Forbidden(types.SimpleNamespace(status=403, reason="Forbidden"), "locked")

    thread.send = locked
    await cog.post_brief(guild, c, slot(hhmm="12:00"))
    assert len(forum.threads) == 2
    assert bot.store.brief_thread(guild.id, "2026-10-24")[1] == forum.threads[-1].id


async def test_a_manual_post_goes_in_the_days_thread_and_uses_nothing_up():
    bot = make_bot()
    forum = FakeChannel("briefs", kind=discord.ChannelType.forum)
    guild = FakeGuild([forum])
    cog = brief_cog.Briefs(bot)
    c = cfg(enabled=True, channel_id=str(forum.id))
    # The clock is frozen at 00:40 MDT on the 24th: that day's thread.
    posted = await cog.post_brief(guild, c)
    assert forum.threads[0].name == "Brief — Sat 24 Oct" and posted.thread_id == forum.threads[0].id
    assert bot.store.brief_thread(guild.id, "2026-10-24")[1] == posted.thread_id
    assert not bot.store.brief_sent(guild.id, "2026-10-24", "00:40")


async def test_moving_the_brief_channel_starts_a_new_thread_there():
    bot = make_bot()
    old, new = FakeChannel("old", kind=discord.ChannelType.forum), FakeChannel("new", kind=discord.ChannelType.forum)
    guild = FakeGuild([old, new])
    cog = brief_cog.Briefs(bot)
    await cog.post_brief(guild, cfg(enabled=True, channel_id=str(old.id)), slot(hhmm="05:00"))
    await cog.post_brief(guild, cfg(enabled=True, channel_id=str(new.id)), slot(hhmm="06:30"))
    assert len(old.threads) == 1 and len(new.threads) == 1


async def test_an_outlook_shows_the_next_mornings_forecasts():
    from bot.render import brief as brief_render

    api = clients()
    # In UTC the outlook's winds are for 09Z, inside the fixture FB's 02-09Z.
    utc = guildcfg.effective({"schema_version": 1, "timezone": "Etc/UTC"})
    target = datetime(2026, 10, 24, 6, 0, tzinfo=timezone.utc)
    data = await briefing.gather(
        api.awc, api.nws, title="Outlook", airports=["KBJC", "KDEN"], config=utc,
        include=utc["brief"]["include"], now=NOW, target=target,
    )
    assert data.target == target and data.winds is not None and data.problems == []
    assert brief_render._strip_label(data) == "TAF from 6am"
    brief_render.render(data)

    # In Denver they're for 15Z, which that FB doesn't reach: the outlook says
    # so rather than showing tonight's winds as tomorrow's.
    data = await briefing.gather(
        api.awc, api.nws, title="Outlook", airports=["KBJC"], config=cfg(), include=cfg()["brief"]["include"],
        now=NOW, target=datetime(2026, 10, 24, 6, 0, tzinfo=ZoneInfo("America/Denver")),
    )
    assert data.winds is None and any("far ahead" in p for p in data.problems)
    brief_render.render(data)


def test_the_fb_for_a_time_is_the_one_whose_use_period_covers_it():
    from bot.sources.windsaloft import Forecast, pick

    fbs = {
        "06": Forecast(valid="240600Z", use_from="0200", use_to="0900"),
        "12": Forecast(valid="241200Z", use_from="0900", use_to="1800"),
        "24": Forecast(valid="250000Z", use_from="1800", use_to="0600"),
    }
    three = timedelta(hours=3)
    assert pick(fbs, datetime(2026, 10, 24, 15, tzinfo=timezone.utc), three)[0] == "12"
    assert pick(fbs, datetime(2026, 10, 25, 3, tzinfo=timezone.utc), three)[0] == "24"
    key, _, covers = pick(fbs, datetime(2026, 10, 25, 8, tzinfo=timezone.utc), three)
    assert key == "24" and not covers  # two hours past its period: nearest, flagged
    assert pick(fbs, datetime(2026, 10, 25, 12, tzinfo=timezone.utc), three) is None


async def test_scheduler_posts_each_slot_once_and_retries_failures_a_few_times(monkeypatch):
    bot = make_bot()
    channel = FakeChannel("weather")
    guild = FakeGuild([channel])
    bot.guilds = [guild]
    bot.store.set_config(guild.id, {"schema_version": 1, "home_airports": ["KBJC"],
                                    "brief": {"enabled": True, "channel_id": str(channel.id)}}, actor_id=None)
    cog = brief_cog.Briefs(bot)
    due = [slot("2026-10-24", "06:30")]
    monkeypatch.setattr(brief_cog, "due_slots", lambda now, c: due)
    await cog.scheduler.coro(cog)
    await cog.scheduler.coro(cog)
    assert len(channel.sent) == 1
    due = [slot("2026-10-24", "06:30"), slot("2026-10-24", "07:00")]
    await cog.scheduler.coro(cog)
    # The first brief is the channel message; the thread has the hint and the second.
    assert len(channel.sent) == 1 and len(channel.threads[0].sent) == 2

    broken = FakeGuild([])  # channel gone
    broken.id += 1
    bot.guilds = [broken]
    bot.store.set_config(broken.id, {"schema_version": 1, "home_airports": ["KBJC"],
                                     "brief": {"enabled": True, "channel_id": "123456789012345678"}}, actor_id=None)
    for _ in range(5):
        await cog.scheduler.coro(cog)
    assert cog.attempts[(broken.id, "2026-10-24", "06:30")] == brief_cog.MAX_ATTEMPTS


async def test_brief_command_uses_home_airports(monkeypatch):
    bot = make_bot()
    guild = FakeGuild([])
    bot.store.set_config(guild.id, {"schema_version": 1, "home_airports": ["KDEN"]}, actor_id=None)
    cog = brief_cog.Briefs(bot)
    i = FakeInteraction(guild)
    await cog.brief.callback(cog, i)
    (first, first_kw), *rest = [(content, kw) for kind, content, kw in i.record if kind == "followup"]
    # Like the morning brief: image and summary, no raw reports and no
    # discussion text.
    assert "KDEN VFR" in first and "```" not in first and "METAR" not in first
    assert first_kw["file"].filename == "brief.png"
    assert rest == []


async def test_winds_command_by_airport_and_by_site():
    bot = make_bot()
    guild = FakeGuild([])
    cog = brief_cog.Briefs(bot)
    i = FakeInteraction(guild)
    await cog.winds.callback(cog, i, "KBJC")
    assert "**DEN**" in i.reply
    i = FakeInteraction(guild)
    await cog.winds.callback(cog, i, "gjt")
    assert "**GJT**" in i.reply


def test_pirep_message_fits_and_marks_notable():
    reps = [Pirep.from_api(d) for d in fixture_json("pirep.json")] * 20
    text = brief_cog.pirep_message("KDEN", 100, 3, reps, ZoneInfo("UTC"))
    assert len(text) <= 2000 and text.rstrip().endswith("```")
    assert "marked !" in text


@pytest.mark.parametrize("limit", [200, 2000])
def test_raw_block_never_breaks_its_fences(limit):
    block = raw_block(["METAR " + "X" * 70] * 100, limit=limit)
    assert len(block) <= limit and block.startswith("```\n") and block.endswith("\n```")


def test_a_long_discussion_is_split_not_cut_off():
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    paragraphs = [f"Paragraph {n}: " + "gusty northwest winds through the afternoon " * 12 for n in range(8)]
    text = "\n\n".join("\n".join(p[i:i + 66] for i in range(0, len(p), 66)) for p in paragraphs)
    parts = brief_cog.discussion_messages(
        "aviation", "BOU", datetime(2026, 10, 24, 6, 32, tzinfo=timezone.utc), ZoneInfo("America/Denver"),
        [("Aviation", text)],
    )
    assert len(parts) > 1 and all(len(t) <= 2000 for t in parts)
    assert parts[0].startswith("**Forecast discussion — aviation** (NWS BOU, issued Sat 00:32)")
    assert all("Paragraph %d:" % n in "".join(parts) for n in range(8))
    # Reflowed: one paragraph is one line, not NWS's 66-column wrapping.
    assert "gusty northwest winds through the afternoon gusty" in "".join(parts)


async def test_discussion_command_defaults_to_the_home_airport_and_aviation():
    bot = make_bot()
    guild = FakeGuild([])
    bot.store.set_config(guild.id, {"schema_version": 1, "home_airports": ["KBJC"]}, actor_id=None)
    cog = brief_cog.Briefs(bot)
    i = FakeInteraction(guild)
    await cog.discussion.callback(cog, i)
    texts = [content for kind, content, _ in i.record if kind == "followup"]
    assert texts[0].startswith("**Forecast discussion — aviation** (NWS Denver/Boulder CO, issued")
    body = texts[0].split(">>> ", 1)[1]
    assert "\n" not in body and "pushing across the TAF sites" in body


async def test_discussion_command_all_sections_for_a_named_place():
    import types as t

    bot = make_bot()
    cog = brief_cog.Briefs(bot)
    i = FakeInteraction(FakeGuild([]))
    await cog.discussion.callback(cog, i, "Granby", t.SimpleNamespace(value="all"))
    text = "".join(content for kind, content, _ in i.record if kind == "followup")
    assert "**Forecast discussion — all sections**" in text
    assert "**KEY MESSAGES**" in text and "**AVIATION" in text
    assert all(len(content) <= 2000 for kind, content, _ in i.record if kind == "followup")


async def test_discussion_command_asks_about_places_it_cannot_place():
    bot = make_bot()
    cog = brief_cog.Briefs(bot)
    i = FakeInteraction(FakeGuild([]))
    await cog.discussion.callback(cog, i, "xyzzy plugh")
    assert "not sure where" in i.reply and i.last.get("ephemeral")


async def test_discussion_command_can_be_switched_off():
    from bot.tree import command_disabled

    assert command_disabled({"schema_version": 1, "commands": {"discussion": False}}, "discussion")
    assert not command_disabled({"schema_version": 1}, "discussion")


def test_discussion_messages_without_an_aviation_part_say_nothing():
    assert brief_cog.discussion_messages("aviation", "BOU", None, None, []) == []
