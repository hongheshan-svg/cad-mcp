from types import SimpleNamespace

import pytest

from cadmcp.axial_callouts import AxialCallout, _locate, compare_callouts, locate_callouts
from cadmcp.turned_layout import section_layout


def mark(feature="flat_length"):
    return AxialCallout(feature=feature, line_midpoint_mm=[34.5, 50], scale=5, basis="end view")


LINES = [((12, 50), (57, 50)), ((12, 40), (12, 51)), ((57, 40), (57, 51))]
TEXT = SimpleNamespace(get_text_bounded=lambda *args: " 9 ")
ROWS = [("外圆", "X", 0, 0, 17, 16, 16), ("F1", "X", None, 6, 15, -6.5, -6.5),
        ("F2", "X", None, 6, 15, 6.5, 6.5), ("B1", "X", 0, 0, 6, 9.06, 9.06),
        ("B1", "X", 0, 6, 17, 10.3, 10.3)]


def test_same_label_different_feature():
    for key, status in [("flat_length", "nominal_match"), ("step_from_low", "review_required")]:
        record = _locate(mark(key), LINES, TEXT)
        result, = compare_callouts([record], ROWS)
        assert result["status"] == status
        assert result["delta_mm"] == (0 if key == "flat_length" else -3)


@pytest.mark.parametrize("lines,text", [(LINES[:-1], "9"), (LINES+LINES[:1], "9"),
                                         (LINES, "9 ±0.1"), (LINES, "9.5"), (LINES, "9\n9")])
def test_reject_missing_extensions_duplicate_or_wrong_label(lines, text):
    with pytest.raises(ValueError):
        _locate(mark(), lines, SimpleNamespace(get_text_bounded=lambda *args: text))


def test_unique_scale_and_dimension(monkeypatch):
    monkeypatch.setattr("cadmcp.axial_callouts._paths", lambda page: LINES)
    assert locate_callouts([mark()], None, TEXT, ["5:1"])[0]["pdf_mm"] == 9
    with pytest.raises(ValueError, match="duplicate"):
        locate_callouts([mark(), mark("step_from_low")], None, TEXT, ["5:1"])
    with pytest.raises(ValueError, match="scale"):
        locate_callouts([mark()], None, TEXT, ["1:5"])
    with pytest.raises(ValueError, match="unsupported"):
        compare_callouts([_locate(mark(), LINES, TEXT)], ROWS[:1])


def test_shoulder_pick_avoids_same_x_bore():
    lower = [(0, -8), (6, -8), (6, -6.5), (15, -6.5), (15, -8), (17, -8),
             (17, -5.15), (6, -5.15), (6, -4.53), (0, -4.53)]
    loops = [lower, [(x, -y) for x, y in lower]]
    checks = compare_callouts([dict(feature="flat_length", pdf_mm=9),
                               dict(feature="flat_from_high", pdf_mm=2)], ROWS)
    targets = section_layout(ROWS, 11, loops, None, checks)["dimensions"]
    assert [r["value"] for r in targets[-2:]] == [9, 2]
    assert targets[-2]["pts"] == [[115., 187.0], [151., 187.0]]
    checks[0]["status"] = "review_required"
    targets = section_layout(ROWS, 11, loops, None, checks)["dimensions"]
    assert "turned_flat_length" not in [r["ref"] for r in targets]
