"""Charts for Telegram, drawn with Pillow. Pictures only: what goes on them is
decided by the callers.

One colour for data, and red for nothing but trouble: above the threshold, or
during a problem. Colour never carries it alone, the words are there too.

Shapes are drawn twice as large and scaled down, because Pillow does not
smooth them by itself. Runs as a process of its own: a JSON description on
stdin, a PNG on stdout (see `summary.draw`). The font comes with the package: servers rarely have
one with Cyrillic in it.
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

_FONTS = Path(__file__).parent / "fonts"
_SS = 2
_W = 1280                       # what Telegram shows without scaling
_M = 40                         # outer margin
_CARD, _GAP, _PAD = 204, 16, 32
_PLOT_X1, _PLOT_X2 = 366, _W - _M - _PAD

_INK, _INK2 = (240, 243, 248), (152, 161, 178)
_DATA, _QUIET = (86, 156, 240), (62, 96, 146)
_ALARM, _GOOD = (240, 82, 86), (70, 190, 130)
_HAIR = (190, 205, 235)

_TEXT = {
    "en": {"max": "peak {v} at {t}", "limit": "threshold {v}", "problems": "Problems",
           "count": "Problems: {n}", "calm": "No problems", "no_data": "no data yet",
           "last": "last {n} shown"},
    "ru": {"max": "пик {v} в {t}", "limit": "порог {v}", "problems": "Проблемы",
           "count": "Проблемы: {n}", "calm": "Проблем не было", "no_data": "данных пока нет",
           "last": "показаны последние {n}"},
}


@dataclass
class Panel:
    title: str
    points: list[tuple[float, float]]           # (timestamp, value), oldest first
    limit: float | None = None
    unit: str = "%"
    top: float | None = 100.0                   # None = fit the data


@dataclass
class Problem:
    name: str
    start: float
    end: float
    duration: str = ""                          # already formatted, e.g. "48м"


@dataclass
class HostChart:
    title: str
    subtitle: str
    start: float
    end: float
    panels: list[Panel]
    problems: list[Problem] = field(default_factory=list)
    lang: str = "en"


# ── drawing ──────────────────────────────────────────────────────────────


class _Canvas:
    """Coordinates are final pixels."""

    def __init__(self, height: int) -> None:
        self.h = height
        # Graphite, with one soft light behind the glass at the top right.
        w, h = _W // 8, max(1, height // 8)
        base = Image.new("RGB", (w, h), (13, 16, 22))
        r = int(w * 0.75)
        spot = ImageChops.invert(Image.radial_gradient("L").resize((2 * r, 2 * r)))
        spot = spot.point(lambda v: int(max(0, v - 76) / 179 * 150))
        mask = Image.new("L", (w, h))
        mask.paste(spot, (int(w * 0.85) - r, -r))
        base = Image.composite(Image.new("RGB", (w, h), (44, 66, 104)), base, mask)
        self.image = base.resize((_W, height), Image.BICUBIC).convert("RGBA")
        self._fonts: dict = {}

    def shapes(self, paint, clip=None) -> None:
        """Run `paint(draw, k)` on a transparent layer, k times enlarged, and
        lay it over the picture."""
        big = Image.new("RGBA", (_W * _SS, self.h * _SS))
        paint(ImageDraw.Draw(big), _SS)
        layer = big.resize((_W, self.h), Image.BOX)
        if clip is not None:
            layer.putalpha(ImageChops.multiply(layer.getchannel("A"), clip))
        self.image = Image.alpha_composite(self.image, layer)

    def glass(self, x1, y1, x2, y2) -> None:
        self.shapes(lambda d, k: d.rounded_rectangle(
            (x1 * k, y1 * k, x2 * k - 1, y2 * k - 1), radius=14 * k,
            fill=(*_HAIR, 13), outline=(*_HAIR, 34), width=k))

    def font(self, size: int, bold: bool):
        key = (size, bold)
        if key not in self._fonts:
            name = "Inter-SemiBold.ttf" if bold else "Inter-Regular.ttf"
            self._fonts[key] = ImageFont.truetype(str(_FONTS / name), size)
        return self._fonts[key]

    def width(self, text, size, bold=False) -> float:
        # One line only: Pillow refuses to anchor several.
        text = " ".join(str(text).split())
        return self.font(size, bold).getlength(text)

    def fit(self, text: str, room: float, size: int, bold=False) -> str:
        text = " ".join(str(text).split())[:300]
        if self.width(text, size, bold) <= room:
            return text
        while text and self.width(text + "…", size, bold) > room:
            text = text[:-1]
        return text + "…"

    def text(self, x, y, text, size=20, color=_INK2, bold=False, anchor="ls") -> None:
        ImageDraw.Draw(self.image).text(
            (x, y), text, font=self.font(size, bold), fill=(*color, 255), anchor=anchor)

    def grid(self, x1, x2, ys) -> None:
        """Hairlines; the first one is the baseline."""
        def paint(d, k):
            for i, y in enumerate(ys):
                d.rectangle((x1 * k, y * k - 1, x2 * k, y * k), fill=(*_HAIR, 26 if i else 70))
        self.shapes(paint)

    def png(self) -> bytes:
        out = io.BytesIO()
        self.image.convert("RGB").save(out, "PNG")
        return out.getvalue()


# ── scales ───────────────────────────────────────────────────────────────


def _ticks(start: float, end: float) -> list[tuple[float, str]]:
    """Round local times, at most eight or so."""
    span = end - start
    for hours in (1, 2, 3, 4, 6, 12, 24, 48, 120):
        if span / (hours * 3600) <= 8.5:
            break
    out = []
    t = time.localtime(start)
    for n in range(0, 2000, hours):
        # mktime normalises the hour, and keeps it round across a DST change.
        at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, n, 0, 0, 0, 0, -1))
        if at > end:
            break
        if at >= start:
            local = time.localtime(at)
            # Over several days "00:00" would not say which one begins.
            dated = hours >= 24 or (span > 86400 * 1.1 and local.tm_hour == 0)
            out.append((at, time.strftime("%d.%m" if dated else "%H:%M", local)))
    return out


def _nice_top(value: float) -> float:
    if value <= 4:
        return 4
    scale = 10 ** (len(str(int(value))) - 1)
    return next(m * scale for m in (1, 2, 4, 5, 6, 8, 10, 20) if m * scale >= value)


def _runs(points: list[tuple[float, float]]) -> list[list[tuple[float, float]]]:
    """Split where readings are missing, so an outage is a gap in the line
    and not a straight stroke across it."""
    if len(points) < 2:
        return [points] if points else []
    steps = sorted(b[0] - a[0] for a, b in zip(points, points[1:]))
    hole = steps[len(steps) // 2] * 3.5
    runs = [[points[0]]]
    for prev, point in zip(points, points[1:]):
        if point[0] - prev[0] > hole:
            runs.append([])
        runs[-1].append(point)
    return runs


def _number(value: float, unit: str) -> str:
    whole = unit == "%" or value >= 10 or value == int(value)
    return f"{value:.0f}{unit}" if whole else f"{value:.1f}{unit}"


class _Axis:
    def __init__(self, start: float, end: float, x1: float, x2: float) -> None:
        self.start, self.span, self.x1, self.x2 = start, max(1.0, end - start), x1, x2

    def x(self, at: float) -> float:
        share = min(1.0, max(0.0, (at - self.start) / self.span))
        return self.x1 + share * (self.x2 - self.x1)

    def clock(self, at: float) -> str:
        today = self.span <= 86400 * 1.1 and at >= self.start
        fmt = "%H:%M" if today else "%d.%m %H:%M"
        return time.strftime(fmt, time.localtime(at))

    def labels(self, c: _Canvas, y: float) -> None:
        for at, label in _ticks(self.start, self.start + self.span):
            c.text(self.x(at), y, label, 18, anchor="ms")


# ── the host ─────────────────────────────────────────────────────────────


def _header(c: _Canvas, title: str, subtitle: str, status: str = "", color=_GOOD) -> None:
    room = _W - 2 * _M
    if status:
        x = _W - _M - c.width(status, 22, True)
        c.text(x, 70, status, 22, _INK, True)
        c.shapes(lambda d, k: d.ellipse(
            ((x - 24) * k, 56 * k, (x - 12) * k, 68 * k), fill=(*color, 255)))
        room -= _W - _M - x + 60
    c.text(_M, 72, c.fit(title, room, 36, True), 36, _INK, True)
    c.text(_M, 106, c.fit(subtitle, _W - 2 * _M, 20), 20)


def _card(c: _Canvas, panel: Panel, top: float, axis: _Axis, spans, t: dict) -> None:
    c.glass(_M, top, _W - _M, top + _CARD)
    x1, x2, y1, y0 = axis.x1, axis.x2, top + 30, top + _CARD - 30
    high = panel.top or _nice_top(max((v for _, v in panel.points), default=1))

    def y(value: float) -> float:
        return y0 - min(1.0, max(0.0, value / high)) * (y0 - y1)

    c.text(_M + _PAD, top + 50, c.fit(panel.title, 215, 23), 23)
    c.grid(x1, x2, [y(high * share) for share in (0, 0.5, 1)])
    for share in (0, 0.5, 1):
        c.text(x1 - 12, y(high * share), _number(high * share, panel.unit if share else ""),
               16, anchor="rm")
    if spans:
        c.shapes(lambda d, k: [d.rectangle((a * k, y1 * k, b * k, y0 * k), fill=(*_ALARM, 44))
                               for a, b in spans])
    if not panel.points:
        c.text(_M + _PAD, top + 116, "—", 64, _INK2, True)
        c.text(_M + _PAD, top + 162, t["no_data"], 19)
        return

    runs = [[(axis.x(at), y(v)) for at, v in run] for run in _runs(panel.points)]
    # The fill fades out towards the baseline.
    fade = Image.new("L", c.image.size)
    ramp = Image.linear_gradient("L").rotate(180).resize((int(x2 - x1) + 2, int(y0 - y1)))
    fade.paste(ramp.point(lambda v: 10 + int(v * 0.26)), (int(x1), int(y1)))

    def area(d, k):
        for line in runs:
            d.polygon([(px * k, py * k) for px, py in [(line[0][0], y0), *line, (line[-1][0], y0)]],
                      fill=(*_DATA, 255))
    c.shapes(area, clip=fade)

    def line_in(color):
        def paint(d, k):
            for line in runs:
                pts = [(px * k, py * k) for px, py in line]
                if len(pts) > 1:
                    d.line(pts, fill=(*color, 255), width=round(2.5 * k), joint="curve")
        return paint
    c.shapes(line_in(_DATA))

    peak_at, peak = max(panel.points, key=lambda p: p[1])
    last_at, last = panel.points[-1]
    limit = panel.limit if panel.limit is not None and panel.limit <= high else None
    if limit is not None:
        ly = y(limit)

        def dashes(d, k):
            x = x1
            while x < x2:
                d.rectangle((x * k, ly * k - 1, min(x + 6, x2) * k, ly * k), fill=(*_INK2, 190))
                x += 10
        c.shapes(dashes)
        above = Image.new("L", c.image.size)        # over the threshold the line is red
        ImageDraw.Draw(above).rectangle((0, int(y1) - 4, _W, int(ly)), fill=255)
        c.shapes(line_in(_ALARM), clip=above)
        c.text(x1 + 8, ly + 20, t["limit"].format(v=_number(limit, panel.unit)), 16)

    def hot(value):
        return limit is not None and value >= limit

    def dot(d, k):
        px, py = axis.x(last_at), y(last)
        for r, fill in ((7, (18, 22, 31)), (5, _ALARM if hot(last) else _DATA)):
            d.ellipse(((px - r) * k, (py - r) * k, (px + r) * k, (py + r) * k), fill=(*fill, 255))
    c.shapes(dot)
    c.text(_M + _PAD, top + 122, _number(last, panel.unit), 64, _INK, True)
    note = t["max"].format(v=_number(peak, panel.unit), t=axis.clock(peak_at))
    x = _M + _PAD
    if hot(peak):
        c.shapes(lambda d, k: d.ellipse(
            (x * k, (top + 151) * k, (x + 10) * k, (top + 161) * k), fill=(*_ALARM, 255)))
        x += 18
    c.text(x, top + 163, note, 19, _INK if hot(peak) else _INK2)


def render_host(chart: HostChart) -> bytes:
    """One card per metric on a shared time axis. Problems run through all of
    them as red bands, so what coincided with what is visible at once."""
    t = _TEXT[chart.lang]
    count = len(chart.problems)
    shown = chart.problems[-4:]
    top = 138
    bottom = top + len(chart.panels) * (_CARD + _GAP)
    foot = max(104, 44 + len(shown) * 36) if shown else 0
    c = _Canvas(bottom + 18 + (22 + foot if shown else 0) + 34)
    axis = _Axis(chart.start, chart.end, _PLOT_X1, _PLOT_X2)
    _header(c, chart.title, chart.subtitle,
            t["count"].format(n=count) if count else t["calm"], _ALARM if count else _GOOD)

    spans = []
    for p in chart.problems:
        a, b = axis.x(p.start), axis.x(p.end)
        if b - a < 4:                   # a short one must still be visible
            a = min(a, _PLOT_X2 - 4)
            b = a + 4
        spans.append((a, b))
    for i, panel in enumerate(chart.panels):
        _card(c, panel, top + i * (_CARD + _GAP), axis, spans, t)
    axis.labels(c, bottom + 12)
    if not shown:
        return c.png()

    y = bottom + 40
    c.glass(_M, y, _W - _M, y + foot)
    c.text(_M + _PAD, y + 44, t["problems"], 23)
    if count > len(shown):
        c.text(_M + _PAD, y + 74, t["last"].format(n=len(shown)), 17)
    column = max(c.width(axis.clock(p.start), 20) for p in shown)
    # The latest ones, newest last, like the time axis above.
    for i, p in enumerate(shown):
        line = y + 44 + i * 36
        clock = axis.clock(p.start)
        c.shapes(lambda d, k, line=line: d.rectangle(
            (_PLOT_X1 * k, (line - 15) * k, (_PLOT_X1 + 3) * k, (line + 2) * k), fill=(*_ALARM, 255)))
        c.text(_PLOT_X1 + 18, line, clock, 20)
        x = _PLOT_X1 + 18 + column + 24
        room = _PLOT_X2 - x - c.width(p.duration, 20) - 24
        c.text(x, line, c.fit(p.name, room, 20), 20, _INK)
        c.text(_PLOT_X2, line, p.duration, 20, anchor="rs")
    return c.png()


# ── errors ───────────────────────────────────────────────────────────────


def render_errors(
    title: str, subtitle: str, counts: list[tuple[float, int]], step: float,
) -> bytes:
    """Columns: how many error lines per `step` seconds. The worst one stands
    out and carries its number."""
    c = _Canvas(510)
    _header(c, title, subtitle)
    c.glass(_M, 138, _W - _M, 474)
    start, end = counts[0][0], counts[-1][0] + step
    axis = _Axis(start, end, _M + 88, _PLOT_X2)
    y0, y1 = 422.0, 192.0
    high = _nice_top(max(n for _, n in counts))
    c.grid(axis.x1, axis.x2, [y0 - share * (y0 - y1) for share in (0, 0.5, 1)])
    for share in (0, 0.5, 1):
        c.text(axis.x1 - 12, y0 - share * (y0 - y1), f"{high * share:,.0f}", 16, anchor="rm")

    slot = axis.x(start + step) - axis.x(start)
    width = min(24.0, slot * 0.6)
    bars = [(axis.x(at) + (slot - width) / 2, y0 - max(3.0, n / high * (y0 - y1)), n)
            for at, n in counts if n]
    worst = max(bars, key=lambda b: b[2], default=None)

    def columns(d, k):
        for bar in bars:
            x, y, _ = bar
            d.rounded_rectangle(
                (x * k, y * k, (x + width) * k - 1, y0 * k - 1), radius=min(4.0, (y0 - y) / 2) * k,
                fill=(*(_DATA if bar == worst else _QUIET), 255), corners=(True, True, False, False))
    c.shapes(columns)
    if worst:
        x, y, n = worst
        c.text(x + width / 2, y - 12, f"{n:,}", 26, _INK, True, anchor="ms")
    axis.labels(c, y0 + 30)
    return c.png()


# ── the process ──────────────────────────────────────────────────────────


def render(spec: dict) -> bytes:
    """A chart from its JSON description."""
    spec = dict(spec)
    if spec.pop("kind") == "errors":
        return render_errors(**spec)
    spec["panels"] = [Panel(**p) for p in spec["panels"]]
    spec["problems"] = [Problem(**p) for p in spec["problems"]]
    return render_host(HostChart(**spec))


if __name__ == "__main__":
    os.nice(10)                         # never at the expense of the host
    sys.stdout.buffer.write(render(json.load(sys.stdin.buffer)))
