"""The route profile card: a vertical slice of the atmosphere along a flight.

Distance along the route runs left to right, so the terrain is to scale and
each column sits over the place the aircraft will be; each is labelled with
the time it'll be there. In the slice:

- cloud cover on each model level, shaded from clear to white, and hatched
  where the cloud is between 0 and -20°C, the range icing is found in;
- G-AIRMET icing, outlined, over the columns and heights it covers;
- the 0°C line, and dashed -10 and -20°C lines;
- the terrain along the line, and the cruise altitude;
- a wind barb and the temperature at round altitudes.

Under it, a table gives each column at the cruise altitude, since that's the
row a pilot reads first.
"""

from __future__ import annotations

import math
from datetime import timezone

from .. import icing as icing_mod
from ..profile import (
    AT_POINT_NM, ICING_COLD_C, Column, RouteProfile, Sample, crossings, freezing_level, icing_conditions,
)
from . import theme
from .icing import FIELD, GROUND, ICE, attention_block
from .theme import ACCENT, BG, BORDER, FAINT, MUTED, PANEL, PANEL_HI, TEXT, WARN, Canvas

WIDTH = 900
PAD = 16
AXIS_W = 50
RIGHT_W = 44  # room for the isotherm labels
# The first and last columns sit this far in from the chart's edges, so
# their barbs and temperatures stay inside it.
INSET = 22
CHART_H = 340
MIN_COLUMN_W = 46
CLOUD = (226, 230, 238)
CLOUD_MIN_PCT = 10  # below this a level is drawn clear
WARM = (244, 166, 120)
COLD = (140, 186, 255)
CRUISE = WARN
ISOTHERMS = ((-10, (120, 150, 200)), (-20, (100, 120, 170)))
BARB = 15  # staff length


def _width(profile: RouteProfile) -> float:
    return max(WIDTH, AXIS_W + RIGHT_W + 2 * PAD + MIN_COLUMN_W * len(profile.columns))


def card(profile: RouteProfile, tz) -> bytes:
    width = _width(profile)
    return theme.compose(width, lambda c: _card(c, profile, tz, width))


def _card(c: Canvas, p: RouteProfile, tz, width: float) -> float:
    dep = p.departure.astimezone(tz)
    c.text(PAD, PAD, f"Route profile — {p.route}", style="bold", size=22)
    c.text(PAD, PAD + 30,
           f"Departs {dep:%a %-d %b %H:%M %Z} · arrives {p.arrival.astimezone(tz):%H:%M %Z} · "
           f"cruise {p.cruise_alt_ft:,.0f} ft · {p.total_nm:,.0f} nm",
           size=12, fill=MUTED)
    c.text(width - PAD, PAD + 4, p.generated.strftime("%d %H%MZ"), style="mono-bold", size=12, fill=MUTED, anchor="ra")
    y = PAD + 58
    notes = [line for line in p.attention(tz) if "not an official forecast" not in line]
    if notes:
        y = attention_block(c, PAD, y, width - 2 * PAD, notes) + 14
    y = chart(c, PAD, y, width - 2 * PAD, CHART_H, p, tz)
    y = legend(c, PAD + AXIS_W, y + 4, p, width) + 16
    y = table(c, y, p, tz, width) + 14
    for problem in p.problems:
        c.text(PAD, y, f"⚠ {problem}", size=10.5, fill=WARN)
        y += 16
    c.line([(PAD, y + 4), (width - PAD, y + 4)], fill=BORDER)
    c.text(PAD, y + 12, f"open-meteo.com (HRRR/GFS model; terrain sampled every "
           f"{p.terrain_spacing_nm:.0f} nm on the line) · aviationweather.gov (G-AIRMET icing) — for awareness, "
           "not an official briefing", size=10, fill=FAINT)
    return y + 34


# ------------------------------------------------------------------ chart


def _bottom(p: RouteProfile) -> int:
    """The chart's floor: sea level, or a round 2,000 ft under the lowest
    terrain when it's all high (no use drawing 5,000 ft of rock at Denver)."""
    lows = [ft for _, ft in p.terrain] + [c.sounding.ground_ft for c in p.columns if c.sounding]
    low = min(lows, default=0)
    return max(0, int((low - 1000) // 2000) * 2000)


def _rows(bottom: int, top: int) -> list[int]:
    """Altitudes for the barbs: every 2,000 ft on a short span, 3,000 or
    4,000 on a tall one, at the round numbers the FB uses."""
    span = top - bottom
    step = 2000 if span <= 12000 else 3000 if span <= 21000 else 4000
    first = (bottom // step + 1) * step
    return list(range(first, top, step))


def terrain_at(p: RouteProfile, d: float) -> float | None:
    pts = p.terrain
    if not pts:
        return None
    for (d1, h1), (d2, h2) in zip(pts, pts[1:]):
        if d1 <= d <= d2:
            return h1 if d2 == d1 else h1 + (h2 - h1) * (d - d1) / (d2 - d1)
    return pts[-1][1] if d > pts[-1][0] else pts[0][1]


def chart(c: Canvas, x: float, y: float, w: float, h: float, p: RouteProfile, tz) -> float:
    """Draw the slice in the box; returns the y below its labels."""
    px, pw = x + AXIS_W, w - AXIS_W - RIGHT_W
    top, bottom = p.top_ft, _bottom(p)
    total = max(p.total_nm, 1e-6)

    def dx(d: float) -> float:
        return px + INSET + (pw - 2 * INSET) * d / total

    def fy(ft: float) -> float:
        return y + h - h * (max(bottom, min(ft, top)) - bottom) / (top - bottom)

    c.rect(px, y, pw, h, fill=PANEL)
    # The grid is the rows the barbs are drawn on.
    for ft in _rows(bottom, top):
        c.line([(px, fy(ft)), (px + pw, fy(ft))], fill=PANEL_HI)
        if abs(fy(ft) - fy(p.cruise_alt_ft)) >= 11:  # the cruise label wins
            label = f"FL{ft // 100}" if ft >= 18000 else f"{ft // 1000}k"
            c.text(px - 6, fy(ft), label, size=9, fill=FAINT, anchor="rm")

    xs = [dx(col.distance_nm) for col in p.columns]
    edges = [px] + [(a + b) / 2 for a, b in zip(xs, xs[1:])] + [px + pw]

    # Cloud on each level, and hatching where it's cold enough to ice.
    for i, col in enumerate(p.columns):
        s = col.sounding
        if s is None or not s.levels:
            continue
        left, right = edges[i], edges[i + 1]
        heights = [lv.height_ft for lv in s.levels]
        for j, lv in enumerate(s.levels):
            lo = bottom if j == 0 else (heights[j - 1] + heights[j]) / 2
            hi = top if j == len(heights) - 1 else (heights[j] + heights[j + 1]) / 2
            if fy(hi) >= fy(lo) - 0.5:
                continue
            pct = lv.cloud_pct or 0
            if pct >= CLOUD_MIN_PCT:
                c.rect(left, fy(hi), right - left, fy(lo) - fy(hi), fill=_blend(PANEL, CLOUD, 0.15 + 0.7 * pct / 100))
            if icing_conditions(Sample(lv.temp_c, lv.cloud_pct, None, None)):
                _hatch(c, left, fy(hi), right - left, fy(lo) - fy(hi), ICE)

    # G-AIRMET icing.
    for i, col in enumerate(p.columns):
        for layer in col.icing:
            left, right = edges[i], edges[i + 1]
            c.rect(left + 1, fy(layer.top_ft), right - left - 2, fy(layer.base_ft) - fy(layer.top_ft),
                   outline=ICE, width=2)

    # Isotherms.
    for temp, color in ISOTHERMS:
        pts = []
        for xc, col in zip(xs, p.columns):
            found = crossings(col.sounding, temp) if col.sounding else []
            # Off the chart is left out, not drawn along its edge.
            pts.append((xc, fy(found[0])) if found and bottom <= found[0] <= top else None)
        _polyline(c, pts, color, width=1, dash=True)
        last = next((pt for pt in reversed(pts) if pt), None)
        if last and bottom < _ft(last[1], y, h, top, bottom) < top:
            c.text(px + pw + 4, last[1], f"{temp}°C", size=8.5, fill=color, anchor="lm")
    # Where it's freezing at the surface, the 0°C line runs into the terrain
    # (drawn next, over it): the model's ground is smoother than the DEM's,
    # and a line hovering over the real ground would say otherwise.
    zero = []
    for xc, col in zip(xs, p.columns):
        fz = freezing_level(col.sounding) if col.sounding else None
        if fz is not None and _surface(col, fz):
            fz = terrain_at(p, col.distance_nm) or fz
        zero.append((xc, fy(fz)) if fz is not None else None)
    _polyline(c, zero, ACCENT, width=2)
    last_col = p.columns[-1]
    last = zero[-1]
    if last:
        c.text(px + pw + 4, last[1], "0°C", style="semibold", size=9, fill=ACCENT, anchor="lm")
        if _surface(last_col, freezing_level(last_col.sounding)):
            c.text(px + pw + 4, last[1] + 12, "at sfc", size=8, fill=ACCENT, anchor="lm")

    # Terrain.
    if p.terrain:
        outline = [(dx(d), fy(ft)) for d, ft in p.terrain]
        # Level out to the chart's edges beyond the departure and destination.
        outline = [(px, outline[0][1])] + outline + [(px + pw, outline[-1][1])]
        c.polygon(outline + [(px + pw, y + h), (px, y + h)], fill=GROUND)
        c.line(outline, fill=FIELD, width=1.5)
    # Route points: a line down the chart, the ident above it.
    taken: list[tuple[float, float]] = []
    for m in p.marks:
        mx = dx(m.distance_nm)
        c.line([(mx, y), (mx, y + h)], fill=BORDER)
        label = m.ident
        tw = c.text_width(label, style="bold" if m.lands else "semibold", size=9)
        lx = min(max(mx, px + tw / 2), px + pw - tw / 2)
        if any(abs(lx - ox) < (tw + ow) / 2 + 4 for ox, ow in taken):
            continue
        taken.append((lx, tw))
        c.text(lx, y - 4, label, style="bold" if m.lands else "semibold", size=9,
               fill=TEXT if m.lands else MUTED, anchor="md")

    # Cruise.
    cy = fy(p.cruise_alt_ft)
    _dashed(c, px, px + pw, cy, CRUISE, width=1.5)
    c.text(px - 6, cy, f"{p.cruise_alt_ft / 1000:g}k", style="bold", size=9, fill=CRUISE, anchor="rm")

    # The highest terrain sample, labelled over the cruise line.
    if p.terrain:
        high = p.highest_terrain()
        if high is not None:
            hx, hy = dx(high[0]), fy(high[1])
            c.polygon([(hx, hy - 1), (hx - 4, hy - 7), (hx + 4, hy - 7)], fill=FIELD)
            label = f"{round(high[1], -2):,.0f}"
            tw = c.text_width(label, style="semibold", size=8.5)
            lx = min(max(hx, px + tw / 2 + 3), px + pw - tw / 2 - 3)
            c.rect(lx - tw / 2 - 3, hy - 21, tw + 6, 12, fill=BG, radius=2)
            c.text(lx, hy - 9, label, style="semibold", size=8.5, fill=FIELD, anchor="md")


    # Barbs and temperatures.
    for xc, col in zip(xs, p.columns):
        ground = max(col.sounding.ground_ft if col.sounding else 0, terrain_at(p, col.distance_nm) or 0)
        for ft in _rows(bottom, top):
            if ft < ground + 500:
                continue
            sample = col.at(ft)
            if sample is None:
                continue
            ry = fy(ft)
            if sample.wind_dir is not None and sample.wind_kt is not None:
                barb(c, xc, ry, sample.wind_dir, sample.wind_kt)
                staff_right = math.sin(math.radians(sample.wind_dir)) > 0.3
            else:
                staff_right = False
            if sample.temp_c is not None:
                t = round(sample.temp_c)
                text = f"{t}".replace("-", "−")
                color = WARM if t > 0 else COLD
                if staff_right:
                    c.text(xc - 4, ry + 1, text, style="semibold", size=8, fill=color, anchor="rm")
                else:
                    c.text(xc + 4, ry + 1, text, style="semibold", size=8, fill=color, anchor="lm")

    c.rect(px, y, pw, h, outline=BORDER)

    # Column labels: local time, Zulu, and where. A place the column before
    # was also near isn't repeated.
    room = min((b - a for a, b in zip(xs, xs[1:])), default=pw)
    previous = None
    for xc, col in zip(xs, p.columns):
        c.line([(xc, y + h), (xc, y + h + 3)], fill=BORDER)
        c.text(xc, y + h + 5, col.time.astimezone(tz).strftime("%H:%M"), style="semibold", size=9, fill=TEXT,
               anchor="ma")
        c.text(xc, y + h + 17, col.time.astimezone(timezone.utc).strftime("%H%MZ"), size=8, fill=FAINT, anchor="ma")
        at_point = col.near_nm < AT_POINT_NM
        place = col.place if at_point else f"nr {col.place}" if col.place else col.label()
        if at_point or col.place != previous:
            c.text(xc, y + h + 28, _fit(c, place, room - 4, size=8), size=8, fill=TEXT if at_point else MUTED,
                   anchor="ma")
        previous = None if at_point else col.place
    return y + h + 42


def _surface(col: Column, fz: float | None) -> bool:
    return fz is not None and col.sounding is not None and fz <= col.sounding.ground_ft + 100


def _ft(py: float, y: float, h: float, top: int, bottom: int) -> float:
    return bottom + (y + h - py) / h * (top - bottom)


def _fit(c: Canvas, text: str, width: float, *, size: float) -> str:
    while text and c.text_width(text, size=size) > width:
        text = text[:-1]
    return text


def _blend(a, b, f: float):
    f = max(0.0, min(1.0, f))
    return tuple(round(x + (y - x) * f) for x, y in zip(a, b))


def _hatch(c: Canvas, x: float, y: float, w: float, h: float, color, spacing: float = 5) -> None:
    """Diagonal lines across a box, clipped to it."""
    k = -h
    while k < w:
        t0, t1 = max(0.0, -k), min(h, w - k)
        if t1 > t0:
            c.line([(x + k + t0, y + h - t0), (x + k + t1, y + h - t1)], fill=color, width=0.8)
        k += spacing


def _polyline(c: Canvas, pts, color, *, width: float = 1, dash: bool = False) -> None:
    run = []
    for pt in pts + [None]:
        if pt is None:
            if len(run) >= 2:
                if dash:
                    for a, b in zip(run, run[1:]):
                        _dash_segment(c, a, b, color, width)
                else:
                    c.line(run, fill=color, width=width)
            run = []
        else:
            run.append(pt)


def _dash_segment(c: Canvas, a, b, color, width: float, on: float = 5, off: float = 4) -> None:
    length = math.hypot(b[0] - a[0], b[1] - a[1])
    if length == 0:
        return
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    pos = 0.0
    while pos < length:
        end = min(length, pos + on)
        c.line([(a[0] + ux * pos, a[1] + uy * pos), (a[0] + ux * end, a[1] + uy * end)], fill=color, width=width)
        pos = end + off


def _dashed(c: Canvas, x0: float, x1: float, y: float, color, *, width: float = 1) -> None:
    _dash_segment(c, (x0, y), (x1, y), color, width, on=8, off=5)


def barb(c: Canvas, x: float, y: float, direction: float, speed: float, *, color=TEXT, length: float = BARB) -> None:
    """A standard wind barb with north up: the staff points to where the wind
    comes from; on its end, a pennant is 50 kt, a barb 10 and a half barb 5,
    on the clockwise side as in the northern hemisphere. Calm is a circle."""
    knots = round(speed / 5) * 5
    if knots < 5:
        c.circle(x, y, 3, outline=color, width=1)
        return
    rad = math.radians(direction)
    ux, uy = math.sin(rad), -math.cos(rad)  # along the staff, outward
    sx, sy = math.cos(rad), math.sin(rad)  # the feathered side
    tip = (x + ux * length, y + uy * length)
    c.line([(x, y), tip], fill=color, width=1.3)
    c.circle(x, y, 1.6, fill=color)
    feather, lean, gap = 7.0, 2.5, 3.0
    pos = 0.0

    def at(d: float) -> tuple[float, float]:
        return (tip[0] - ux * d, tip[1] - uy * d)

    while knots >= 50:
        p0, p1 = at(pos), at(pos + 4)
        apex = (p0[0] + sx * feather + ux * lean, p0[1] + sy * feather + uy * lean)
        c.polygon([p0, apex, p1], fill=color, outline=color)
        pos += 5.5
        knots -= 50
    while knots >= 10:
        p = at(pos)
        c.line([p, (p[0] + sx * feather + ux * lean, p[1] + sy * feather + uy * lean)], fill=color, width=1.3)
        pos += gap
        knots -= 10
    if knots >= 5:
        if pos == 0:
            pos = gap  # a lone half barb sits in from the end, so it isn't read as a full one
        p = at(pos)
        c.line([p, (p[0] + sx * feather / 2 + ux * lean / 2, p[1] + sy * feather / 2 + uy * lean / 2)],
               fill=color, width=1.3)


# ----------------------------------------------------------------- legend


def legend(c: Canvas, x: float, y: float, p: RouteProfile, width: float) -> float:
    """A key to what's on this chart, and only that."""
    def clouds(cx, cy):
        for i, pct in enumerate((25, 50, 75, 100)):
            c.rect(cx + i * 11, cy - 4, 9, 8, fill=_blend(PANEL, CLOUD, 0.15 + 0.7 * pct / 100))

    items = [(clouds, "Cloud cover on each model level: 25, 50, 75, 100%", 42)]
    if any(icing_conditions(col.at(lv.height_ft)) for col in p.columns if col.sounding for lv in col.sounding.levels):
        def hatch(cx, cy):
            c.rect(cx, cy - 5, 14, 10, fill=_blend(PANEL, CLOUD, 0.5))
            _hatch(c, cx, cy - 5, 14, 10, ICE, spacing=4)

        items.append((hatch, f"Cloud at 0 to {ICING_COLD_C}°C, where icing is found (model)"))
    if any(col.icing for col in p.columns):
        items.append((lambda cx, cy: c.rect(cx, cy - 5, 14, 10, outline=ICE, width=2), "Moderate icing (G-AIRMET)"))
    items.append((lambda cx, cy: c.line([(cx, cy), (cx + 14, cy)], fill=ACCENT, width=2), "0°C"))
    items.append((lambda cx, cy: _dash_segment(c, (cx, cy), (cx + 14, cy), ISOTHERMS[0][1], 1, on=4, off=3),
                  "−10 and −20°C"))
    items.append((lambda cx, cy: _dash_segment(c, (cx, cy), (cx + 14, cy), CRUISE, 1.5, on=5, off=3), "Cruise"))
    if p.terrain:
        items.append((lambda cx, cy: c.rect(cx, cy - 5, 14, 10, fill=GROUND, outline=FIELD),
                      "Terrain on the direct line"))

    def barbs(cx, cy):
        barb(c, cx + 1, cy + 3, 90, 25, length=16)

    items.append((barbs, "Wind, north up: barb 10 kt, half 5, pennant 50", 18))
    items.append((lambda cx, cy: (c.text(cx, cy, "−5", style="semibold", size=8, fill=COLD, anchor="lm"),
                                  c.text(cx + 12, cy, "3", style="semibold", size=8, fill=WARM, anchor="lm")),
                   "Temperature °C", 18))
    cx, cy = x, y + 6
    for item in items:
        draw, label, swatch = (*item, 14)[:3]
        w = swatch + 6 + c.text_width(label, size=9.5) + 16
        if cx + w > width - PAD:
            cx, cy = x, cy + 17
        draw(cx, cy)
        c.text(cx + swatch + 6, cy, label, size=9.5, fill=MUTED, anchor="lm")
        cx += w
    return cy + 12


# ------------------------------------------------------------------ table


def table(c: Canvas, y: float, p: RouteProfile, tz, width: float) -> float:
    cruise = p.cruise_alt_ft
    c.text(PAD, y, f"AT THE {cruise:,.0f} FT CRUISE", style="bold", size=11, fill=MUTED)
    c.text(width - PAD, y, "HRRR/GFS model · icing from G-AIRMETs", size=10.5, fill=FAINT, anchor="ra")
    y += 20
    cols = [("Time", 0), ("Where", 56), ("Wind", 290), ("Temp", 370), ("Cloud", 428), ("0°C level", 484),
            ("Icing (G-AIRMET)", 570)]
    row_h = 18
    h = 26 + row_h * len(p.columns)
    c.rect(PAD, y, width - 2 * PAD, h, fill=PANEL, radius=8)
    x0 = PAD + 12
    for name, off in cols:
        c.text(x0 + off, y + 8, name, style="semibold", size=9.5, fill=FAINT)
    for i, col in enumerate(p.columns):
        ry = y + 26 + row_h * i + row_h / 2
        cells = _row(col, cruise, tz, p)
        for (name, off), (text, color) in zip(cols, cells):
            avail = (width - 2 * PAD - 24 - off) if name.startswith("Icing") else 226 if name == "Where" else 76
            c.text(x0 + off, ry, _fit(c, text, avail, size=10.5), size=10.5, fill=color, anchor="lm")
    return y + h


def _row(col: Column, cruise: float, tz, p: RouteProfile) -> list[tuple[str, tuple]]:
    s = col.at(cruise)
    wind = temp = cloud = ("—", FAINT)
    if s is not None:
        if s.wind_dir is not None and s.wind_kt is not None:
            wind = (f"{round(s.wind_dir) % 360 or 360:03d}° {round(s.wind_kt)} kt", TEXT)
        if s.temp_c is not None:
            t = round(s.temp_c)
            temp = (f"{t}°C".replace("-", "−"), WARM if t > 0 else COLD)
        if s.cloud_pct is not None:
            cloud = (f"{round(s.cloud_pct)}%", TEXT if s.cloud_pct >= 50 else MUTED)
    elif col.sounding is not None and cruise < col.sounding.ground_ft:
        wind = ("below ground", WARN)
    fz = col.freezing_ft()
    if fz is None:
        freezing = ("—", FAINT)
    elif _surface(col, fz):
        freezing = ("surface", COLD)
    else:
        freezing = (f"{round(fz, -2):,.0f} ft", COLD if fz <= cruise else TEXT)
    if col.icing:
        hit = any(i.base_ft <= cruise <= i.top_ft for i in col.icing)
        layers = "; ".join(sorted({icing_mod.layer(i.area) for i in col.icing}))
        icing = (("At cruise: " if hit else "") + layers, ICE if hit else MUTED)
    elif not col.icing_known:
        icing = ("beyond the forecast", FAINT)
    else:
        icing = ("none", FAINT)
    if col.near_nm < AT_POINT_NM or not col.place:
        where = col.label()
    else:
        where = f"{col.near_nm:.0f} nm from {col.place}" + (f" ({col.town})" if col.town else "")
    return [(col.time.astimezone(tz).strftime("%H:%M"), TEXT), (where, MUTED), wind, temp, cloud, freezing, icing]


def alt_text(p: RouteProfile, tz) -> str:
    return f"Route profile {p.route}. " + " ".join(p.attention(tz))
