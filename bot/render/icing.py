"""The icing card, and the icing section of the brief.

Both are built around one chart: altitude against time at the airport. The
G-AIRMET icing layer is drawn for each 3-hour snapshot, solid where the area
covers the airport and outlined where it's only within the radius; where its
base is the freezing level, the band the freezing level spans is shaded
darker, since the icing starts somewhere in it. Over that go the GFS freezing
level and the icing PIREPs, at the time and height they were reported.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .. import icing as icing_mod
from ..icing import IcingReport
from . import theme
from .theme import ACCENT, BG, BORDER, DANGER, FAINT, MUTED, PANEL, PANEL_HI, TEXT, WARN, Canvas

WIDTH = 720
PAD = 16
ICE = (167, 139, 250)
ICE_FILL = (78, 66, 128)
ICE_VARIES = (54, 47, 86)
GROUND = (52, 44, 38)
FREEZING = ACCENT
PIREP_COLORS = {1: TEXT, 2: TEXT, 3: WARN, 4: DANGER}
PAST_HOURS = 3  # the chart shows this much before now, for the PIREPs
AXIS_W = 52


def _top_ft(report: IcingReport) -> int:
    """The chart's ceiling: FL240, or higher if an icing layer goes above."""
    tops = [a.area.top_ft() or 0 for a in report.areas]
    return max(24000, -(-max(tops, default=0) // 5000) * 5000)


def _span(report: IcingReport) -> tuple[datetime, datetime]:
    live = abs(report.start - report.generated) <= timedelta(minutes=30)
    return (report.start - timedelta(hours=PAST_HOURS) if live else report.start), report.end


def chart(c: Canvas, x: float, y: float, w: float, h: float, report: IcingReport, tz) -> float:
    """Draw the chart in the box; returns the y below its time labels."""
    t0, t1 = _span(report)
    top_ft = _top_ft(report)
    px, pw = x + AXIS_W, w - AXIS_W - 8

    def tx(t: datetime) -> float:
        return px + pw * (t - t0) / (t1 - t0)

    def fy(ft: float) -> float:
        return y + h - h * max(0, min(ft, top_ft)) / top_ft

    c.rect(px, y, pw, h, fill=PANEL)
    # Grid every 5,000 ft.
    for ft in range(5000, top_ft + 1, 5000):
        c.line([(px, fy(ft)), (px + pw, fy(ft))], fill=PANEL_HI)
        label = f"FL{ft // 100}" if ft >= 18000 else f"{ft // 1000}k"
        c.text(px - 6, fy(ft), label, size=9, fill=FAINT, anchor="rm")
    # The ground, at the airport's elevation.
    if report.elevation_ft > 0:
        c.rect(px, fy(report.elevation_ft), pw, y + h - fy(report.elevation_ft), fill=GROUND)
    # Inside the ground band, so it can't collide with the 5k label.
    if y + h - fy(report.elevation_ft) >= 14:
        c.text(px + 6, fy(report.elevation_ft) + 3, f"field {report.elevation_ft:,} ft", size=8.5, fill=FAINT)

    # G-AIRMET icing: one block per snapshot, the 3 hours around its time.
    for near in sorted(report.areas, key=lambda a: -a.distance_nm):
        a = near.area
        left = tx(max(t0, a.valid - icing_mod.SNAPSHOT_HALF))
        right = tx(min(t1, a.valid + icing_mod.SNAPSHOT_HALF))
        if right - left < 2:
            continue
        base, top = a.base_ft(), a.top_ft()
        if base is None or top is None:
            continue
        base = max(base, report.elevation_ft)
        if near.over:
            c.rect(left + 1, fy(top), right - left - 2, fy(base) - fy(top), fill=ICE_FILL, outline=ICE)
            if a.base == "FZL" and a.fzl_top:
                varies_top = max(report.elevation_ft, min(top, (icing_mod._hundreds_key(a.fzl_top)[0] or 0) * 100))
                if varies_top > base:
                    c.rect(left + 2, fy(varies_top), right - left - 4, fy(base) - fy(varies_top) - 1, fill=ICE_VARIES)
        else:
            c.rect(left + 1, fy(top), right - left - 2, fy(base) - fy(top), outline=ICE)

    # Now.
    if t0 < report.generated < t1:
        nx = tx(report.generated)
        c.line([(nx, y), (nx, y + h)], fill=MUTED)
        c.text(nx + 3, y + 2, "now", size=8.5, fill=MUTED)

    # GFS freezing level.
    points = [(tx(t), fy(max(ft, report.elevation_ft))) for t, ft in (report.freezing.hours if report.freezing else [])
              if t0 <= t <= t1]
    if len(points) >= 2:
        c.line(points, fill=FREEZING, width=2)
        c.text(points[-1][0] - 2, points[-1][1] - 3, "0°C", style="semibold", size=9, fill=FREEZING, anchor="rd")

    # Icing PIREPs, a bar for a reported layer, a dot for a single level.
    for p in report.pireps:
        if p.observed is None or not (t0 <= p.observed <= t1):
            continue
        color = PIREP_COLORS.get(icing_mod.icing_rank(p.icing), TEXT)
        cx = tx(p.observed)
        if _layer_reported(p):
            c.rect(cx - 2, fy(p.icing_top * 100), 4, fy(p.icing_base * 100) - fy(p.icing_top * 100), fill=color)
        elif p.flight_level:
            c.circle(cx, fy(p.flight_level * 100), 3.5, fill=color, outline=BG)

    c.rect(px, y, pw, h, outline=BORDER)
    # Hours, local over Zulu, every 3.
    tick = t0.replace(minute=0, second=0, microsecond=0)
    while tick.hour % 3:
        tick += timedelta(hours=1)
    while tick <= t1:
        x0 = tx(tick)
        if x0 >= px:
            c.line([(x0, y + h), (x0, y + h + 3)], fill=BORDER)
            c.text(x0, y + h + 5, tick.astimezone(tz).strftime("%-I%p").lower(), style="semibold", size=9,
                   fill=TEXT, anchor="ma")
            c.text(x0, y + h + 17, tick.astimezone(timezone.utc).strftime("%HZ"), size=8, fill=FAINT, anchor="ma")
        tick += timedelta(hours=3)
    return y + h + 30


def legend(c: Canvas, x: float, y: float, report: IcingReport) -> float:
    """A key to what's on this chart, and only that."""
    t0, t1 = _span(report)
    over = [a for a in report.areas if a.over]
    items = []
    if over:
        items.append((lambda cx, cy: c.rect(cx, cy - 5, 14, 10, fill=ICE_FILL, outline=ICE),
                      "Icing over the airport (G-AIRMET)"))
    if any(not a.over for a in report.areas):
        items.append((lambda cx, cy: c.rect(cx, cy - 5, 14, 10, outline=ICE), f"Icing within {report.radius_nm:g} nm"))
    if any(a.area.base == "FZL" for a in over):
        items.append((lambda cx, cy: c.rect(cx, cy - 5, 14, 10, fill=ICE_VARIES), "base varies with the freezing level"))
    if report.freezing is not None:
        items.append((lambda cx, cy: c.line([(cx, cy), (cx + 14, cy)], fill=FREEZING, width=2),
                      "Freezing level (GFS model)"))
    shown = [p for p in report.pireps if p.observed and t0 <= p.observed <= t1]
    if any(_layer_reported(p) for p in shown):
        items.append((lambda cx, cy: c.rect(cx + 5, cy - 7, 4, 14, fill=TEXT),
                      "PIREP icing layer: the bar spans the reported base to top"))
    if any(not _layer_reported(p) and p.flight_level for p in shown):
        items.append((lambda cx, cy: c.circle(cx + 7, cy, 3.5, fill=TEXT), "PIREP at one altitude"))
    if shown:
        def colours(cx, cy):
            for i, color in enumerate((TEXT, WARN, DANGER)):
                c.rect(cx + i * 12, cy - 4, 8, 8, fill=color, radius=1)

        items.append((colours, "PIREP intensity: light, moderate, severe", 36))
    if not items:
        return y
    cx, cy = x, y + 6
    for item in items:
        draw, label, swatch = (*item, 14)[:3]
        width = swatch + 6 + c.text_width(label, size=9.5) + 16
        if cx + width > WIDTH - PAD:
            cx, cy = x, cy + 17
        draw(cx, cy)
        c.text(cx + swatch + 6, cy, label, size=9.5, fill=MUTED, anchor="lm")
        cx += width
    return cy + 12


def _layer_reported(p) -> bool:
    return bool(p.icing_base and p.icing_top and p.icing_top > p.icing_base)


def attention_block(c: Canvas, x: float, y: float, w: float, lines: list[str], *, size: float = 11) -> float:
    rows = [wrapped for line in lines for wrapped in _bullet(c, line, w - 28, size)]
    h = 12 + 16 * len(rows)
    c.rect(x, y, w, h, fill=PANEL, radius=8)
    for i, (bullet, text) in enumerate(rows):
        ry = y + 6 + 16 * i
        if bullet:
            c.text(x + 12, ry, "•", size=size, fill=MUTED)
        c.text(x + 24, ry, text, size=size, fill=TEXT)
    return y + h


def _bullet(c: Canvas, line: str, width: float, size: float):
    for i, part in enumerate(c.wrap(line, width, size=size)):
        yield (i == 0, part)


def card(report: IcingReport, tz) -> bytes:
    return theme.compose(WIDTH, lambda c: _card(c, report, tz))


def _card(c: Canvas, report: IcingReport, tz) -> float:
    local = report.generated.astimezone(tz)
    c.text(PAD, PAD, f"Icing — {report.station}", style="bold", size=22)
    c.text(PAD, PAD + 30, f"{report.name} · {local:%a %-d %b %H:%M %Z}", size=12, fill=MUTED)
    c.text(WIDTH - PAD, PAD + 4, report.generated.strftime("%d %H%MZ"), style="mono-bold", size=12, fill=MUTED,
           anchor="ra")
    y = PAD + 58
    notes = [line for line in report.attention(tz) if "not an official forecast" not in line]
    y = attention_block(c, PAD, y, WIDTH - 2 * PAD, notes) + 14
    y = chart(c, PAD, y, WIDTH - 2 * PAD, 220, report, tz)
    y = legend(c, PAD + AXIS_W, y, report) + 14

    y = _section(c, y, "G-AIRMET icing", f"within {report.radius_nm:g} nm, snapshots every 3 h")
    if report.areas:
        rows = report.areas[:8]
        h = 10 + 22 * len(rows)
        c.rect(PAD, y, WIDTH - 2 * PAD, h, fill=PANEL, radius=8)
        for i, near in enumerate(rows):
            ry = y + 5 + 22 * i + 11
            c.text(PAD + 12, ry, near.area.valid.astimezone(tz).strftime("%a %H:%M"), style="semibold", size=11,
                   anchor="lm")
            c.text(PAD + 92, ry, f"{near.area.severity}  {icing_mod.layer(near.area)}", size=11, anchor="lm")
            where = "over the airport" if near.over else f"{near.distance_nm:.0f} nm away"
            c.text(WIDTH - PAD - 12, ry, where, size=10.5, fill=MUTED, anchor="rm")
        y += h
    else:
        y = _empty(c, y, "None in the next 12 hours.")
    y += 14

    y = _section(c, y, "Icing PIREPs", f"within {icing_mod.PIREP_RADIUS_NM} nm, last {icing_mod.PIREP_HOURS} h")
    if report.pireps:
        rows = report.pireps[:6]
        h = 10 + 19 * len(rows)
        c.rect(PAD, y, WIDTH - 2 * PAD, h, fill=PANEL, radius=8)
        for i, p in enumerate(rows):
            line = c.wrap(p.raw, WIDTH - 2 * PAD - 24, style="mono", size=9.5)[0]
            color = PIREP_COLORS.get(icing_mod.icing_rank(p.icing), TEXT)
            c.text(PAD + 12, y + 6 + 19 * i, line, style="mono", size=9.5, fill=color if color != TEXT else MUTED)
        y += h
    else:
        y = _empty(c, y, "No icing reported.")
    y += 14

    for problem in report.problems:
        c.text(PAD, y, f"⚠ {problem}", size=10.5, fill=WARN)
        y += 16
    c.line([(PAD, y + 4), (WIDTH - PAD, y + 4)], fill=BORDER)
    c.text(PAD, y + 12, "aviationweather.gov · open-meteo.com (GFS freezing level, model data) — for awareness, "
           "not an official briefing", size=10, fill=FAINT)
    return y + 34


def _section(c: Canvas, y: float, title: str, note: str = "") -> float:
    c.text(PAD, y, title.upper(), style="bold", size=11, fill=MUTED)
    if note:
        c.text(WIDTH - PAD, y, note, size=10.5, fill=FAINT, anchor="ra")
    return y + 20


def _empty(c: Canvas, y: float, text: str) -> float:
    c.rect(PAD, y, WIDTH - 2 * PAD, 30, fill=PANEL, radius=8)
    c.text(PAD + 12, y + 15, text, size=11.5, fill=MUTED, anchor="lm")
    return y + 30


def section(c: Canvas, y: float, report: IcingReport, tz) -> float:
    """The brief's icing section: the chart and what to notice."""
    y = _section(c, y, f"Icing — {report.station}", f"G-AIRMET within {report.radius_nm:g} nm · freezing level GFS model")
    notes = [line for line in report.attention(tz) if "not an official forecast" not in line]
    y = attention_block(c, PAD, y, WIDTH - 2 * PAD, notes[:4], size=10.5) + 10
    y = chart(c, PAD, y, WIDTH - 2 * PAD, 140, report, tz)
    return legend(c, PAD + AXIS_W, y, report)


def alt_text(report: IcingReport, tz) -> str:
    return f"Icing near {report.station}. " + " ".join(report.attention(tz))
