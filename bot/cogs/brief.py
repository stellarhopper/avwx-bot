"""/brief, /winds, /icing, /pirep, and the scheduled daily briefs.

A server lists the local times it wants a brief at. Each day's briefs share a
thread, which the day's first brief opens. A brief from 18:00 on is for the
next day: an outlook, posted in (normally opening) the next day's thread, so
the evening outlook and the morning briefs for a day read as one thread.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .. import briefing, clock, context, guildcfg, hazards, icing, mountain, posting, regions, route
from ..render import brief as brief_render
from ..render import icing as icing_render
from ..render import winds as winds_render
from ..sources import nws
from ..sources.openmeteo import OpenMeteo
from ..sources.http import SourceError
from ..wx import fmt
from .chat import split_message
from .wx import png_file, raw_block

log = logging.getLogger(__name__)

MAX_BRIEF_AIRPORTS = 8
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# A brief more than this late (the bot was down at 06:30) is skipped rather
# than posted mid-afternoon as if it were news.
LATE_LIMIT = timedelta(minutes=60)
MAX_ATTEMPTS = 3
# An outlook's forecasts (TAF strips, winds aloft) start at this local hour of
# the day it's for.
OUTLOOK_FROM = time(6, 0)


@dataclass(frozen=True, slots=True)
class Slot:
    """One brief: the local day it's for (its thread) and its configured time."""

    day: date
    time: str  # "HH:MM"
    outlook: bool  # posted the evening before `day`


def day_for(local_date: date, hhmm: str) -> date:
    """The day a brief at this local date and time is for."""
    return local_date + timedelta(days=1) if hhmm >= guildcfg.NEXT_DAY_FROM else local_date


def due_slots(now: datetime, cfg: dict) -> list[Slot]:
    """The briefs due at `now`: brief on, a configured time has passed by no
    more than LATE_LIMIT, and the day it's for is a configured day."""
    brief = cfg["brief"]
    if not brief.get("enabled") or not brief.get("channel_id"):
        return []
    tz = fmt.zone(cfg.get("timezone"))
    local = now.astimezone(tz)
    days = brief.get("days", WEEKDAYS)
    out = []
    for hhmm in sorted(brief.get("times") or []):
        hh, mm = (int(x) for x in hhmm.split(":"))
        # Today's, or yesterday's when the late window crosses midnight.
        for back in (0, 1):
            on = local.date() - timedelta(days=back)
            scheduled = datetime.combine(on, time(hh, mm), tz)
            if scheduled <= local < scheduled + LATE_LIMIT:
                day = day_for(on, hhmm)
                if WEEKDAYS[day.weekday()] in days:
                    out.append(Slot(day, hhmm, outlook=day > on))
                break
    return out


def thread_title(day: date) -> str:
    return f"Brief — {day:%a %-d %b}"


def brief_airports(cfg: dict) -> list[str]:
    return list(cfg["brief"].get("airports") or cfg.get("home_airports") or [])[:MAX_BRIEF_AIRPORTS]


class Briefs(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        self.attempts: dict[tuple[int, str], int] = {}

    async def cog_load(self) -> None:
        self.scheduler.start()

    async def cog_unload(self) -> None:
        self.scheduler.cancel()

    # ------------------------------------------------------------- building

    async def build(self, cfg: dict, airports: list[str], *, title: str, include: dict | None = None,
                    target: datetime | None = None):
        include = include if include is not None else cfg["brief"]["include"]
        board = None
        region = regions.get(cfg["mountain"].get("region"))
        if include.get("mountain") and cfg["mountain"].get("enabled") and region:
            board = mountain.build(self.bot.awc, self.bot.nws, region, cfg)
        data = await briefing.gather(
            self.bot.awc,
            self.bot.nws,
            title=title,
            airports=airports,
            config=cfg,
            include=include,
            mountain=board,
            target=target,
        )
        radius = cfg["alerts"]["area"].get("radius_nm", briefing.HAZARD_RADIUS_NM)
        image = await asyncio.to_thread(brief_render.render, data, radius=radius)
        return data, image

    async def post_brief(self, guild: discord.Guild, cfg: dict, slot: Slot | None = None) -> posting.Posted:
        """Post a brief in its day's thread, opening the thread if this is the
        day's first. A scheduled brief passes its slot, which is recorded so
        it isn't repeated; a manual post (no slot) is for whichever day a
        brief at this time would be, and uses nothing up."""
        airports = brief_airports(cfg)
        if not airports:
            raise posting.PostError("no airports configured for the brief")
        tz = fmt.zone(cfg.get("timezone"))
        local = clock.now().astimezone(tz)
        scheduled = slot is not None
        if slot is None:
            hhmm = local.strftime("%H:%M")
            day = day_for(local.date(), hhmm)
            slot = Slot(day, hhmm, outlook=day > local.date())
        if slot.outlook:
            title = f"Outlook for {slot.day:%a %-d %b}"
            target = datetime.combine(slot.day, OUTLOOK_FROM, tz)
        else:
            title = f"Brief — {slot.day:%a %-d %b}"
            target = None
        data, image = await self.build(cfg, airports, title=title, target=target)
        # No raw METAR or TAF text: the image and its alt text carry the
        # reports, and /metar or /taf in the thread gives the raw text to
        # anyone who wants it.
        content = f"**{title}**\n{brief_render.summary_line(data)}"[:2000]
        file = png_file(image, "brief.png", brief_render.alt_text(data))
        channel_id = int(cfg["brief"]["channel_id"])
        day = slot.day.isoformat()

        thread = await self.day_thread(guild, channel_id, day)
        posted = None
        if thread is not None:
            try:
                message_id = await posting.send_in_thread(thread, content, file=file)
                posted = posting.Posted(channel_id, message_id, thread.id)
            except posting.PostError as exc:
                # Locked, or no longer ours to post in: start a new one.
                log.warning("guild %s: couldn't post in the %s brief thread (%s); opening another", guild.id, day, exc)
                file = png_file(image, "brief.png", brief_render.alt_text(data))
        if posted is None:
            posted = await self.open_day(guild, cfg, channel_id, slot.day, content, file, airports)
        if scheduled:
            self.bot.store.record_brief(guild.id, day, slot.time, channel_id=posted.channel_id,
                                        message_id=posted.message_id, thread_id=posted.thread_id)
        return posted

    async def day_thread(self, guild: discord.Guild, channel_id: int, day: str):
        """The day's thread, if it was opened in this channel and still exists."""
        known = self.bot.store.brief_thread(guild.id, day)
        if known is None or known[0] != channel_id:
            return None
        return await posting.get_thread(guild, known[1])

    async def open_day(self, guild: discord.Guild, cfg: dict, channel_id: int, day: date, content: str,
                       file, airports: list[str]) -> posting.Posted:
        """Post the day's first brief and open its thread: the forum post
        itself, or a thread on the message in a text channel."""
        tag = cfg["brief"].get("forum_tag_id")
        posted = await posting.post(
            self.bot.store,
            guild,
            channel_id,
            title=thread_title(day),
            content=content,
            file=file,
            tag_id=int(tag) if tag else None,
            kind="brief",
            airports=airports,
        )
        thread_id = posted.thread_id or await posting.open_thread(
            self.bot.store, guild, posted, name=thread_title(day), kind="brief", airports=airports
        )
        if thread_id is None:
            return posted
        self.bot.store.set_brief_thread(guild.id, day.isoformat(), channel_id=channel_id, thread_id=thread_id)
        await self.thread_details(guild, thread_id)
        return posting.Posted(posted.channel_id, posted.message_id, thread_id)

    async def thread_details(self, guild: discord.Guild, thread_id: int) -> None:
        """A hint in a new day's thread. The forecast discussion isn't repeated
        as text: the image has it, and /discussion gives all of it."""
        await posting.reply_in_thread(
            guild,
            thread_id,
            "-# The day's briefs all post here. Run `/metar`, `/taf`, `/pirep` or `/winds` here with no airport "
            "to get the briefs' airports, or `/discussion` for the full forecast discussion.",
        )

    # ------------------------------------------------------------ scheduler

    @tasks.loop(minutes=1)
    async def scheduler(self) -> None:
        now = clock.now()
        for guild in list(self.bot.guilds):
            cfg = guildcfg.effective(self.bot.store.get_config(guild.id))
            for slot in due_slots(now, cfg):
                day = slot.day.isoformat()
                if self.bot.store.brief_sent(guild.id, day, slot.time):
                    continue
                key = (guild.id, day, slot.time)
                if self.attempts.get(key, 0) >= MAX_ATTEMPTS:
                    continue
                self.attempts[key] = self.attempts.get(key, 0) + 1
                try:
                    await self.post_brief(guild, cfg, slot)
                    log.info("guild %s: posted the %s brief for %s", guild.id, slot.time, day)
                except (posting.PostError, SourceError) as exc:
                    log.warning("guild %s: %s brief for %s failed (attempt %d): %s",
                                guild.id, slot.time, day, self.attempts[key], exc)
                except Exception:  # noqa: BLE001 - one guild's failure mustn't stop the loop
                    log.exception("guild %s: %s brief for %s failed", guild.id, slot.time, day)
        # Forget attempts at briefs for days already over.
        yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        for key in [k for k in self.attempts if k[1] < yesterday]:
            del self.attempts[key]
        self.bot.http_client.purge()

    @scheduler.before_loop
    async def before_scheduler(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------- commands

    @app_commands.command(name="brief", description="A dashboard of current weather, forecasts and hazards")
    @app_commands.describe(airports="Up to 8, e.g. KBJC KAPA. Leave empty for this server's or thread's airports.")
    async def brief(self, interaction: discord.Interaction, airports: str | None = None) -> None:
        ctx = context.guild_context(self.bot.store, interaction.guild_id)
        try:
            ids = context.resolve_stations(
                self.bot.store,
                interaction,
                airports,
                limit=MAX_BRIEF_AIRPORTS,
                fallback=brief_airports(ctx.config),
            )
        except context.StationInputError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        data, image = await self.build(ctx.config, ids, title="Weather brief")
        # The same as the scheduled briefs: the image and the summary line. No
        # raw reports or discussion text; /metar, /taf and /discussion give those.
        await interaction.followup.send(
            brief_render.summary_line(data)[:2000], file=png_file(image, "brief.png", brief_render.alt_text(data))
        )

    @app_commands.command(name="winds", description="Winds and temperatures aloft")
    @app_commands.describe(where="An airport (nearest forecast site is used) or a winds-aloft site such as DEN")
    async def winds(self, interaction: discord.Interaction, where: str | None = None) -> None:
        ctx = context.guild_context(self.bot.store, interaction.guild_id)
        await interaction.response.defer(thinking=True)
        typed = (where or "").strip().upper()
        if len(typed) == 3 and typed in hazards.fb_sites():
            site = typed
        else:
            try:
                ids = context.resolve_stations(
                    self.bot.store, interaction, typed or None, limit=1, fallback=ctx.home_airports
                )
            except context.StationInputError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            stations = await self.bot.awc.stations(ids)
            if ids[0] not in stations:
                await interaction.followup.send(f"I don't know where {ids[0]} is.", ephemeral=True)
                return
            site = hazards.nearest_fb_site(stations[ids[0]].position)
        forecast = await OpenMeteo(self.bot.awc.http).winds_aloft([site], clock.now()) if site else None
        levels = forecast.site(site) if forecast else {}
        if not levels:
            await interaction.followup.send("No winds aloft for there (the sites cover the US only).", ephemeral=True)
            return
        image = await asyncio.to_thread(
            lambda: winds_render.winds_card(site, forecast.valid, levels, units=ctx.units, model=forecast.model,
                                            tz=ctx.tz)
        )
        await interaction.followup.send(
            f"Winds aloft for **{site}**, {forecast.valid.astimezone(ctx.tz):%a %H:%M %Z} "
            f"({forecast.valid_text}), from the {forecast.model}.",
            file=png_file(image, "winds.png", winds_render.winds_alt(site, levels, forecast.model)),
        )

    @app_commands.command(name="icing", description="Icing forecast, freezing level and icing reports near an airport")
    @app_commands.describe(airport="Leave empty for this server's or thread's airport")
    async def icing(self, interaction: discord.Interaction, airport: str | None = None) -> None:
        ctx = context.guild_context(self.bot.store, interaction.guild_id)
        try:
            ids = context.resolve_stations(self.bot.store, interaction, airport, limit=1, fallback=ctx.home_airports)
        except context.StationInputError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        stations = await self.bot.awc.stations(ids)
        if ids[0] not in stations:
            await interaction.followup.send(f"I don't know where {ids[0]} is.", ephemeral=True)
            return
        radius = ctx.config["alerts"]["area"].get("radius_nm", icing.RADIUS_NM)
        report = await icing.build(self.bot.awc, stations[ids[0]], now=clock.now(), radius_nm=radius)
        image = await asyncio.to_thread(icing_render.card, report, ctx.tz)
        # The card has the detail; the text carries the headline for
        # notifications and screen readers.
        first = report.attention(ctx.tz)[0]
        await interaction.followup.send(
            f"**Icing — {report.station}**\n{first}"[:2000],
            file=png_file(image, "icing.png", icing_render.alt_text(report, ctx.tz)),
        )

    @app_commands.command(name="pirep", description="Recent pilot reports near an airport")
    @app_commands.describe(airport="Center of the search", radius="Nautical miles (default 100)", hours="How far back (default 3)")
    async def pirep(
        self,
        interaction: discord.Interaction,
        airport: str | None = None,
        radius: app_commands.Range[int, 10, 300] = 100,
        hours: app_commands.Range[int, 1, 12] = 3,
    ) -> None:
        ctx = context.guild_context(self.bot.store, interaction.guild_id)
        try:
            ids = context.resolve_stations(self.bot.store, interaction, airport, limit=1, fallback=ctx.home_airports)
        except context.StationInputError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        reps = await self.bot.awc.pireps(ids[0], radius, hours)
        await interaction.followup.send(pirep_message(ids[0], radius, hours, reps, ctx.tz))

    @app_commands.command(name="discussion", description="The latest NWS forecast discussion")
    @app_commands.describe(
        where="An airport, town or pass. Leave empty for this server's or thread's airports.",
        section="Just the aviation section (default), or the whole discussion",
    )
    @app_commands.choices(section=[
        app_commands.Choice(name="Aviation", value="aviation"),
        app_commands.Choice(name="All sections", value="all"),
    ])
    async def discussion(
        self, interaction: discord.Interaction, where: str | None = None,
        section: app_commands.Choice[str] | None = None,
    ) -> None:
        ctx = context.guild_context(self.bot.store, interaction.guild_id)
        typed = (where or "").strip()
        if not typed:
            try:
                typed = context.resolve_stations(
                    self.bot.store, interaction, None, limit=1, fallback=ctx.home_airports
                )[0]
            except context.StationInputError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
        await interaction.response.defer(thinking=True)
        # Discussions come from the NWS office covering a place, so any place
        # the route resolver understands will do: "Granby" finds GJT's.
        home = ctx.home_airports[0] if ctx.home_airports else None
        resolved = await route.resolve_near(self.bot.awc, typed, home)
        if resolved.status != "resolved":
            options = ", ".join(f"{c.point.ident} ({c.point.note or c.point.name})" for c in resolved.candidates)
            text = f"I'm not sure where `{typed[:40]}` is." + (f" Did you mean {options}?" if options else "")
            await interaction.followup.send(text, ephemeral=True)
            return
        point = resolved.point
        office = await self.bot.nws.office_for(point.lat, point.lon)
        if not office:
            await interaction.followup.send(
                f"No NWS forecast office covers {point.label()}; forecast discussions are US only.", ephemeral=True
            )
            return
        found = await self.bot.nws.discussion(office)
        if found is None:
            await interaction.followup.send(f"NWS {office} has no current forecast discussion.", ephemeral=True)
            return
        parts = nws.sections(found.text)
        everything = section is not None and section.value == "all"
        if not everything:
            parts = [(t, b) for t, b in parts if t.upper().startswith("AVIATION")]
            if not parts:
                await interaction.followup.send(
                    f"NWS {office}'s latest discussion has no aviation section. Try `section: All sections`."
                )
                return
        name = nws.office_name(found.text) or office
        messages = discussion_messages(
            "all sections" if everything else "aviation", name, found.issued, ctx.tz, parts
        )
        for text in messages:
            await interaction.followup.send(text)


def discussion_messages(heading: str, office: str, issued, tz, parts: list[tuple[str, str]]) -> list[str]:
    """Forecast discussion text as Discord messages: one heading, then the
    text reflowed so it wraps to the screen rather than at NWS's 66 columns,
    and split across messages rather than cut off. With more than one part,
    each gets its section title."""
    if not parts:
        return []
    when = f", issued {fmt.local(issued, tz, '%a %H:%M')}" if issued else ""
    head = f"**Forecast discussion — {heading}** (NWS {office}{when})"
    if len(parts) == 1:
        text = nws.reflow(parts[0][1])
    else:
        text = "\n\n".join(f"**{title}**\n{nws.reflow(body)}" for title, body in parts)
    chunks = split_message(text, limit=1900 - len(head))
    return [(head + "\n" if i == 0 else "") + ">>> " + chunk for i, chunk in enumerate(chunks)]


def pirep_message(center: str, radius: int, hours: int, reps, tz) -> str:
    head = f"**PIREPs within {radius} nm of {center}, last {hours} h** — {len(reps)} report{'s' if len(reps) != 1 else ''}"
    if not reps:
        return head + "\nNone."
    notable = briefing.notable_pireps(reps)
    rest = [p for p in sorted(reps, key=lambda p: p.observed.timestamp() if p.observed else 0, reverse=True) if p not in notable]
    lines = []
    for p in [*notable, *rest]:
        when = p.observed.astimezone(tz).strftime("%H:%M") if p.observed else "--:--"
        flag = "‼ " if p.urgent else ("! " if p in notable else "  ")
        lines.append(f"{flag}{when} {p.raw}")
    if notable:
        head += f", {len(notable)} worth a look (marked !)"
    return head + "\n" + raw_block(lines, limit=2000 - len(head) - 1)


async def setup(bot) -> None:
    await bot.add_cog(Briefs(bot))
