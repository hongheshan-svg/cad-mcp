"""Plate print audit uses independently specified hole axes, never fitted origins."""
import math
from pathlib import Path
from runpy import run_path

import pytest


skill = run_path(str(Path(__file__).parents[1] / "skills/mechanical-drawing/scripts/check_plate_print.py"))
check = skill["check"]
SPEC = dict(size_mm=[120, 60], scale=.5, holes_mm=[[16, 8, 6], [80, 48, 6]], mirror_x=True)
EDGES = [((20, 50), (80, 50)), ((80, 80), (80, 50))]


def ring(x, y, r=1.5):
    points = [(x + r * math.cos(i * math.tau / 20), y + r * math.sin(i * math.tau / 20)) for i in range(20)]
    return list(zip(points, points[1:] + points[:1]))


def test_mirrored_plate_repeated_strokes_and_unrelated_view():
    lines = EDGES + ring(72, 54) * 2 + ring(40, 74) + ring(90, 90)
    result = check(lines, **SPEC)
    assert result["status"] == "matched"
    assert [m["strokes"] for m in result["matches"]] == [2, 1]
    assert check(lines, **{**SPEC, "mirror_x": False})["status"] == "review"


def test_profile_check_does_not_accept_a_plate_registered_only_by_two_edges():
    lines = EDGES + ring(72, 54) + ring(40, 74)
    assert check(lines, **SPEC, verify_rectangle=True)["status"] == "review"
    lines.extend([((80, 80), (20, 80)), ((20, 80), (20, 50))])
    assert check(lines, **SPEC, verify_rectangle=True)["status"] == "matched"
    with pytest.raises(ValueError):
        check(lines, **SPEC, verify_rectangle=True, top_left_notch_mm=[20, 20, 5])


@pytest.mark.parametrize("mirrored", [False, True])
def test_notch_needs_all_six_edges_and_a_connected_quarter_round(mirrored):
    # A 30 x 20 mm cut in the upper left, radius 4 mm at the inside corner.
    points = [(33 + 2 * math.cos(i * math.pi / 16), 72 + 2 * math.sin(i * math.pi / 16))
              for i in range(-8, 1)]
    arc = list(zip(points, points[1:]))
    lines = EDGES + [((80, 80), (35, 80)), ((35, 80), (35, 72)),
                     ((33, 70), (20, 70)), ((20, 70), (20, 50))]

    def audit(edges, curve):
        strokes = edges + curve + ring(28, 54) + ring(60, 74)
        if mirrored:
            strokes = [((100 - x, y), (100 - u, v)) for (x, y), (u, v) in strokes]
        return check(strokes, **{**SPEC, "mirror_x": mirrored}, top_left_notch_mm=[30, 20, 4])

    assert audit(lines, arc)["status"] == "matched"
    assert audit(lines, arc * 2)["profile"]["quarter_round"]
    assert audit(lines[:-1], arc)["status"] == "review"
    for broken in (arc[:3] + arc[4:], [(points[0], points[-1])], [], arc[:-1]):
        assert audit(lines, broken)["status"] == "review"


@pytest.mark.parametrize("second", [[], ring(40, 73), ring(40, 74, 1.7), ring(40, 74) + ring(61, 63),
                                    ring(40, 74)[:-1], ring(40, 74)[:15] + [((40, 72.5), (41.5, 74))]])
def test_missing_shifted_wrong_diameter_extra_or_incomplete(second):
    assert check(EDGES + ring(72, 54) + second, **SPEC)["status"] == "review"


def test_ambiguous_plate_does_not_choose_a_view_by_its_holes():
    second = [((x, y + 40), (u, v + 40)) for (x, y), (u, v) in EDGES]
    with pytest.raises(ValueError, match="found 2"):
        check(EDGES + second + ring(72, 54) + ring(40, 74), **SPEC)


class Text:
    def __init__(self, value):
        self.value = value

    def count_chars(self):
        return len(self.value)

    def get_text_range(self, start, count):
        return self.value[start:start + count]

    def get_charbox(self, index):
        x = 3 if self.value[index] == "×" else 9
        return [v / skill["MM_PER_POINT"] for v in (x, 4, x + 1, 7)]


def test_through_note_count_diameter_and_rendered_symbol():
    inspect = skill["_through_note"]
    holes = SPEC["holes_mm"]
    raw = Text(" 2× 6.00 通 \r\n")
    circle = ring(6.5, 5.5, 1.2)
    slash = [((5.8, 3.9), (7.2, 7.1))]
    assert inspect(raw, circle + slash, holes)["symbol"] == "vector"
    for strokes in (circle, slash, circle[:-1] + slash, circle + [((5, 4), (8, 4))],
                    circle + [((5.8, 4.2), (7.2, 7.4))], circle + slash * 2):
        assert inspect(raw, strokes, holes)["status"] == "unverified_symbol"
    assert inspect(Text("2×Ø6 贯穿"), [], holes)["symbol"] == "text"
    for s in ("3×Ø6 通", "2×Ø6.6 通"):
        assert inspect(Text(s), [], holes)["status"] == "mismatch"
    for s in ("2×Ø6 深8", "2×Ø6 通\n2×Ø6 通", "2×Ø6 通 +0.1", ""):
        assert inspect(Text(s), [], holes)["status"] == "unmeasured"
    assert inspect(raw, circle + slash, [holes[0], [1, 2, 8]])["status"] == "unmeasured"
