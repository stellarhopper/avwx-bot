"""The icing card, and the icing section of the brief.

Both are built around one chart: altitude against time at the airport, above
sea level throughout (METAR and TAF cloud bases, given above the ground, are
moved up by the field elevation). The G-AIRMET icing layer is drawn for each
3-hour snapshot, solid where the area covers the airport and outlined where
it's only within the radius; where its base is the freezing level, the band
the freezing level spans is shaded darker, since the icing starts somewhere
in it. Over that go the cloud bases from the METAR (up to now) and TAF
(after), shaded by cover, with TEMPO/PROB groups outlined; then the model's
freezing level, and the icing PIREPs and pilot-reported cloud tops, at the
time and height they were reported.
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
FIELD = (196, 160, 112)  # the field-elevation line and its label
FREEZING = ACCENT
PIREP_COLORS = {1: TEXT, 2: TEXT, 3: WARN, 4: DANGER}
PAST_HOURS = 3  # the chart shows this much before now, for the PIREPs
AXIS_W = 52
# Cloud bases: a band this tall from the base up. Tops aren't reported, so it
# marks where cloud starts, not how thick it is.
CLOUD_BAND = 7
CLOUD_COLORS = {"FEW": (108, 115, 128), "SCT": (140, 147, 160), "BKN": (182, 188, 200), "OVC": (222, 226, 234),
                "VV": (222, 226, 234)}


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
    # The right margin holds the freezing level's 0°C label, clear of the clouds.
    px, pw = x + AXIS_W, w - AXIS_W - 34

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
    # The ground, at the airport's elevation. Its line and label are drawn
    # last, over everything, so a field near sea level is still marked.
    if report.elevation_ft > 0:
        c.rect(px, fy(report.elevation_ft), pw, y + h - fy(report.elevation_ft), fill=GROUND)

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

    _clouds(c, report, tx, fy, t0, t1)

    # Now.
    if t0 < report.generated < t1:
        nx = tx(report.generated)
        c.line([(nx, y), (nx, y + h)], fill=MUTED)
        c.text(nx + 3, y + 2, "now", size=8.5, fill=MUTED)

    # The model's freezing level.
    points = [(tx(t), fy(max(ft, report.elevation_ft))) for t, ft in (report.freezing.hours if report.freezing else [])
              if t0 <= t <= t1]
    if len(points) >= 2:
        c.line(points, fill=FREEZING, width=2)
        c.text(px + pw + 4, points[-1][1], "0°C", style="semibold", size=9, fill=FREEZING, anchor="lm")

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

    # Cloud tops pilots reported: a bracket closing the layer from above.
    for p in report.cloud_pireps:
        if p.observed is None or not (t0 <= p.observed <= t1):
            continue
        cx = tx(p.observed)
        for _cover, top in p.cloud_tops():
            ty = fy(top)
            c.line([(cx - 6, ty + 4), (cx - 6, ty), (cx + 6, ty), (cx + 6, ty + 4)], fill=CLOUD_COLORS["OVC"], width=2)

    c.rect(px, y, pw, h, outline=BORDER)
    field_y = min(fy(report.elevation_ft), y + h - 1)
    c.line([(px, field_y), (px + pw, field_y)], fill=FIELD, width=2)
    c.text(px + 6, field_y - 3, f"Field {report.elevation_ft:,} ft", style="semibold", size=8.5, fill=FIELD, anchor="ld")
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


def _clouds(c: Canvas, report: IcingReport, tx, fy, t0, t1) -> None:
    """Cloud bases as bands, labelled like the report (BKN015) where there's room."""
    ceiling = _top_ft(report)
    for span in report.cloud_spans():
        left, right = tx(max(span.start, t0)), tx(min(span.end, t1))
        if span.source == "METAR":
            left = min(left, right - 14)  # an observation is a moment; give it a visible stub
        if right - left < 2:
            continue
        for cover, base in span.layers:
            if base + report.elevation_ft + 1000 > ceiling:
                continue  # above the chart; the Clouds list still has it
            by = fy(base + report.elevation_ft)
            color = CLOUD_COLORS.get(cover, CLOUD_COLORS["OVC"])
            if span.conditional or cover == "FEW":
                c.rect(left, by - CLOUD_BAND, right - left, CLOUD_BAND, outline=color)
            else:
                c.rect(left, by - CLOUD_BAND, right - left, CLOUD_BAND, fill=color)
            label = f"{cover}{base // 100:03d}"
            if span.conditional:
                label = f"{span.source} {label}"
            if right - left >= c.text_width(label, style="semibold", size=8) + 6:
                # TEMPO/PROB labels go under their band: they're usually
                # the lower layer, and the prevailing one's label is above at
                # the left. Too near the field line for that, above at the right.
                field_y = fy(report.elevation_ft)
                if span.conditional and by + 14 <= field_y:
                    c.text(left + 3, by + 2, label, style="semibold", size=8, fill=color, anchor="la")
                elif span.conditional:
                    # It may land on another layer's band: back it so it reads.
                    tw = c.text_width(label, style="semibold", size=8)
                    c.rect(right - tw - 6, by - CLOUD_BAND - 13, tw + 6, 12, fill=BG, radius=2)
                    c.text(right - 3, by - CLOUD_BAND - 2, label, style="semibold", size=8, fill=color, anchor="rd")
                else:
                    c.text(left + 3, by - CLOUD_BAND - 2, label, style="semibold", size=8, fill=color, anchor="ld")


def legend(c: Canvas, x: float, y: float, report: IcingReport) -> float:
    """A key to what's on this chart, and only that."""
    t0, t1 = _span(report)
    over = [a for a in report.areas if a.over]
    items = [(lambda cx, cy: c.line([(cx, cy), (cx + 14, cy)], fill=FIELD, width=2),
              f"Field elevation {report.elevation_ft:,} ft (ground shaded below)")]
    if over:
        items.append((lambda cx, cy: c.rect(cx, cy - 5, 14, 10, fill=ICE_FILL, outline=ICE),
                      "Icing over the airport (G-AIRMET)"))
    if any(not a.over for a in report.areas):
        items.append((lambda cx, cy: c.rect(cx, cy - 5, 14, 10, outline=ICE), f"Icing within {report.radius_nm:g} nm"))
    if any(a.area.base == "FZL" for a in over):
        items.append((lambda cx, cy: c.rect(cx, cy - 5, 14, 10, fill=ICE_VARIES), "base varies with the freezing level"))
    if report.freezing is not None:
        items.append((lambda cx, cy: c.line([(cx, cy), (cx + 14, cy)], fill=FREEZING, width=2),
                      "Freezing level (HRRR/GFS model)"))
    spans = report.cloud_spans()
    if any(span.layers for span in spans):
        def clouds(cx, cy):
            for i, cover in enumerate(("FEW", "SCT", "BKN", "OVC")):
                color = CLOUD_COLORS[cover]
                if cover == "FEW":
                    c.rect(cx + i * 12, cy - 3, 9, 6, outline=color)
                else:
                    c.rect(cx + i * 12, cy - 3, 9, 6, fill=color)

        items.append((clouds, "Cloud base, METAR then TAF: FEW, SCT, BKN, OVC (tops not reported)", 45))
    if any(span.conditional and span.layers for span in spans):
        items.append((lambda cx, cy: c.rect(cx, cy - 3, 14, 6, outline=CLOUD_COLORS["OVC"]), "TAF TEMPO / PROB layer"))
    if any(p.observed and t0 <= p.observed <= t1 for p in report.cloud_pireps):
        items.append((lambda cx, cy: c.line([(cx + 1, cy + 4), (cx + 1, cy), (cx + 13, cy), (cx + 13, cy + 4)],
                                            fill=CLOUD_COLORS["OVC"], width=2), "Cloud top reported by a pilot"))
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

    y = _section(c, y, "Clouds", "METAR and TAF, heights above the ground")
    lines = report.cloud_lines(tz)
    if lines:
        rows = [row for line in lines for row in c.wrap(line, WIDTH - 2 * PAD - 24, size=11)]
        h = 10 + 18 * len(rows)
        c.rect(PAD, y, WIDTH - 2 * PAD, h, fill=PANEL, radius=8)
        for i, row in enumerate(rows):
            c.text(PAD + 12, y + 5 + 18 * i, row, size=11, fill=TEXT)
        y += h
    else:
        y = _empty(c, y, "No METAR or TAF for this airport.")
    y += 14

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
    c.text(PAD, y + 12, "aviationweather.gov · open-meteo.com (HRRR/GFS freezing level, model data) — for awareness, "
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
    y = _section(c, y, f"Icing — {report.station}", f"G-AIRMET within {report.radius_nm:g} nm · freezing level HRRR/GFS model")
    notes = [line for line in report.attention(tz) if "not an official forecast" not in line]
    y = attention_block(c, PAD, y, WIDTH - 2 * PAD, notes[:4], size=10.5) + 10
    y = chart(c, PAD, y, WIDTH - 2 * PAD, 140, report, tz)
    return legend(c, PAD + AXIS_W, y, report)


def alt_text(report: IcingReport, tz) -> str:
    return f"Icing near {report.station}. " + " ".join(report.attention(tz))
