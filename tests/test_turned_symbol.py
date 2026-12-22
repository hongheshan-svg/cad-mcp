from types import SimpleNamespace

import pytest

from cadmcp.axial_callouts import AxialCallout, compare_callouts, locate_callouts, symbol_notes
from cadmcp.learn.turned_symbol import trace_symbol

ROWS = [("外圆", "X", 0, 0, 17, 16, 16), ("B1", "X", 0, 0, 6, 9.06, 9.06),
        ("B1", "X", 0, 6, 17, 10.3, 10.3), ("内圆角", "X", "R0.3", 5.7, 6, 9.06, 9.66)]
THREAD = SimpleNamespace(diameter_mm=16)
TOTAL = dict(line_mm=[10, 78, 100], pdf_mm=17)
LINES = [((a, 60+s*r), (b, 60+s*r)) for a, b, r in
         [(10, 78, 32), (10, 54, 20.6), (55.2, 78, 18.12), (42, 78, 28)]
         for s in (-1, 1)] + [((42, 28), (42, 92))]


@pytest.mark.parametrize("mirror", [False, True])
@pytest.mark.parametrize("high", [False, True])
def test_symbol_direction(mirror, high):
    lines = LINES
    rows = ROWS
    if high:
        rows = [ROWS[0], ("B1", "X", 0, 0, 11, 10.3, 10.3), ("B1", "X", 0, 11, 17, 9.06, 9.06)]
        lines = [[(54 if x == 55.2 else x, y) for x, y in seg] for seg in lines]
    if mirror:
        lines = [[(88-x, y) for x, y in seg] for seg in lines]
    record = dict(feature="thread_from_high" if high else "thread_from_low",
                  pdf_mm=9, line_mm=[10, 46, 95] if mirror else [42, 78, 95])
    trace = trace_symbol(record, TOTAL, lines, rows, THREAD, 4)
    assert trace["shoulder_projection_mm"] == trace["step_depth_mm"] == 6
    assert not trace["effective_thread_length_verified"]


@pytest.mark.parametrize("lines", [LINES[:i]+LINES[i+1:] for i in range(len(LINES))] + [LINES+LINES[:1]])
def test_incomplete_or_duplicate(lines):
    record = dict(feature="thread_from_low", pdf_mm=9, line_mm=[42, 78, 95])
    assert trace_symbol(record, TOTAL, lines, ROWS, THREAD, 4) is None


def test_binding(monkeypatch):
    segments = LINES + [((10, 100), (78, 100)), ((42, 95), (78, 95)),
                        ((10, 90), (10, 101)), ((42, 90), (42, 96)), ((78, 90), (78, 101))]
    monkeypatch.setattr("cadmcp.axial_callouts._paths", lambda page: segments)

    def locate(feature, thread=THREAD):
        marks = [AxialCallout(feature=f, scale=4, basis="test", line_midpoint_mm=mid)
                 for f, mid in [(feature, (60, 95)), ("overall", (44, 100))]]
        values = iter(["9", "17"])
        text = SimpleNamespace(get_text_bounded=lambda *args: next(values))
        return compare_callouts(locate_callouts(marks, None, text, ["4:1"], ROWS, thread), ROWS)

    accepted, _ = locate("thread_from_low")
    assert accepted["status"] == "symbol_span_only"
    rejected, _ = locate("step_from_low")
    assert rejected["status"] == "binding_rejected"
    assert rejected["delta_mm"] is rejected["step_mm"] is None
    assert "驳回" in next(symbol_notes([rejected]))
    with pytest.raises(ValueError, match="thread_symbol_not_verified"):
        locate("thread_from_low", SimpleNamespace(diameter_mm=10))
    with pytest.raises(ValueError, match="thread_symbol_not_verified"):
        locate("thread_from_high")
