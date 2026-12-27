"""The pictures. Whether they look good is for a person to judge; here: they
come out, have the right size, and no data can break them."""
import io
import json
import subprocess
import sys
import time

import pytest
from PIL import Image

from dwellerd import charts
from dwellerd.charts import HostChart, Panel, Problem, render_errors, render_host

END = time.mktime((2026, 12, 27, 21, 0, 0, 0, 0, -1))
START = END - 86400
LINE = [(START + i * 300, 50 + i % 7) for i in range(289)]


def image(png):
    im = Image.open(io.BytesIO(png))
    im.load()
    assert im.format == "PNG" and im.width == 1280 and im.width + im.height < 10000
    return im


def has(im, color, tolerance=12):
    return any(all(abs(a - b) <= tolerance for a, b in zip(px, color))
               for _, px in im.getcolors(im.width * im.height))


def host(panels=None, problems=(), **kw):
    panels = [Panel("CPU", LINE, 90)] if panels is None else panels
    return image(render_host(HostChart("box", "sub", START, END, panels, list(problems), **kw)))


def test_red_is_only_there_when_something_is_wrong():
    calm = host()
    assert has(calm, charts._DATA) and has(calm, charts._GOOD) and not has(calm, charts._ALARM)
    assert has(host(problems=[Problem("x", START + 100, START + 200, "2m")]), charts._ALARM)
    hot = [(t, 97.0) for t, _ in LINE]
    assert has(host([Panel("CPU", hot, 90)]), charts._ALARM)


def test_every_panel_and_problem_gets_room():
    one, three = host(), host([Panel("CPU", LINE, 90)] * 3)
    assert three.height - one.height == 2 * (charts._CARD + charts._GAP)
    many = [Problem("x", START + i, START + i) for i in range(50)]
    assert host(problems=many).height == host(problems=many[:4]).height > one.height


@pytest.mark.parametrize("points", [
    [], [(END, 0.0)], [(END, 100.0)], [(START, 1.0), (END, 1.0)], [(START, -5.0), (END, 900.0)],
    [(t, v) for t, v in LINE if not 50 < (t - START) / 300 < 90],
], ids=["none", "one", "full", "two", "out-of-range", "hole"])
@pytest.mark.parametrize("top", [100.0, None])
def test_any_readings_can_be_drawn(points, top):
    host([Panel("Load", points, 4, "", top)], lang="ru")


@pytest.mark.parametrize("name", ["", "две\nстроки\tи таб", "x" * 5000, "日本 🚀 \u202e", "<b>&"])
def test_any_text_can_be_drawn(name):
    host([Panel(name, LINE, 90)], [Problem(name, START - 99999, END + 5, name[:20])])
    render_errors(name, name, [(START, 1), (START + 3600, 2)], 3600)


def test_a_gap_in_the_readings_is_a_gap_in_the_line():
    assert len(charts._runs(LINE)) == 1
    assert [len(r) for r in charts._runs(LINE[:100] + LINE[140:])] == [100, 149]
    assert charts._runs([]) == [] and charts._runs(LINE[:1]) == [LINE[:1]]


@pytest.mark.parametrize("value, top", [
    (0, 4), (4, 4), (5, 5), (7, 8), (9.5, 10), (10, 10), (11, 20), (99, 100), (154, 200), (12345, 20000)])
def test_axis_tops_are_round_and_never_too_low(value, top):
    assert charts._nice_top(value) == top


@pytest.mark.parametrize("hours", [1, 2, 6, 24, 48, 168, 744])
def test_time_labels_are_few_round_and_inside(hours):
    ticks = charts._ticks(END - hours * 3600 + 700, END + 700)
    assert 1 <= len(ticks) <= 10
    assert all(END - hours * 3600 <= t <= END + 700 for t, _ in ticks)
    assert all(time.localtime(t).tm_min == 0 for t, _ in ticks)


def test_time_labels_name_the_day_when_there_are_several():
    day = [label for _, label in charts._ticks(START, END)]
    assert "00:00" in day and all(":" in label for label in day)
    three = [label for _, label in charts._ticks(END - 3 * 86400, END)]
    assert "00:00" not in three and "26.12" in three and "12:00" in three


def test_error_columns():
    im = image(render_errors("a", "b", [(START + i * 3600, i % 5 * 40) for i in range(24)], 3600))
    assert has(im, charts._DATA) and has(im, charts._QUIET)
    image(render_errors("a", "b", [(START + i, 0) for i in range(5)], 1))


def run(spec):
    return subprocess.run([sys.executable, "-m", "dwellerd.charts"], input=spec,
                          capture_output=True, timeout=60)


def test_the_process_draws_from_json_and_fails_loudly():
    spec = {"kind": "host", "title": "Хост", "subtitle": "s", "start": START, "end": END,
            "lang": "ru", "problems": [{"name": "n", "start": START, "end": END, "duration": "1д"}],
            "panels": [{"title": "Load", "points": LINE, "limit": 4, "unit": "", "top": None}]}
    done = run(json.dumps(spec).encode())
    assert done.returncode == 0, done.stderr
    image(done.stdout)
    image(run(json.dumps({"kind": "errors", "title": "t", "subtitle": "s",
                          "counts": [[START, 3], [START + 60, 0]], "step": 60}).encode()).stdout)
    for bad in (b"", b"{", b'{"kind": "host"}'):
        broken = run(bad)
        assert broken.returncode != 0 and broken.stdout == b""


def test_the_daemon_does_not_load_the_drawing_library():
    code = "import sys, dwellerd.daemon; sys.exit('PIL' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0
