import json
import math
from pathlib import Path

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.ir.profile_clearance import plate_clearances
from cadmcp.rules import check_part


def spec(profile, center, diameter=4, *, slot=None, fillet=None):
    hole = dict(feature="hole", name="H", face="top", type="simple", size=diameter, positions=[center])
    if slot:
        hole.update(type="slot", slot_length=slot[0], slot_angle=slot[1])
    features = [hole]
    if fillet:
        x, y, r = fillet
        features.append(dict(feature="fillet", name="R", size=r, edges="points", points=[[x, y, 3]]))
    return PartSpec.model_validate(dict(name="Cover", title="防护盖", part_no="G17", material="POM",
                                        base=dict(type="extrude", profile=profile, thickness=6), features=features))


NOTCH = [(0, 0), (640, 0), (640, 360), (180, 360), (180, 265), (0, 265)]


@pytest.mark.parametrize("points", [NOTCH, NOTCH[::-1]])
def test_reentrant_fillet_closest_to_hole_is_on_arc_not_chord_or_infinite_circle(points):
    plate = dict(shape="polygon", points=points)
    part = resolve_part(spec(plate, (200, 242), 9, fillet=(180, 265, 12)))
    row, = plate_clearances(part)
    assert row["edge"] == "arc" and row["wall_mm"] == pytest.approx(math.hypot(32, 35) - 12 - 4.5)
    assert part.volume_mm3 == pytest.approx(6 * (640 * 360 - 180 * 95 + (1 - math.pi/4) * 144 - math.pi * 4.5**2))
    part = resolve_part(spec(plate, (210, 300), 9, fillet=(180, 265, 12)))
    row, = plate_clearances(part)
    assert row["edge"] == "line" and row["wall_mm"] == pytest.approx(25.5)


@pytest.mark.parametrize("center,expected", [((48, 28), "R003"), ((45, 25), "R002"), ((42, 22), None)])
def test_rounded_rectangle_and_tangency(center, expected):
    profile = dict(shape="rect", width=100, height=60, corner_radius=10)
    part = resolve_part(spec(profile, center))
    wall, = plate_clearances(part)
    assert wall["wall_mm"] == pytest.approx(8 - math.dist(center, (40, 20)))
    issues = [x["rule"] for x in check_part(part) if x["rule"] in {"R002", "R003"}]
    assert issues == ([expected] if expected else [])


def test_vertical_corner_removes_material_and_horizontal_edge_is_not_a_planar_round():
    plate = dict(shape="rect", width=100, height=60)
    sharp = resolve_part(spec(plate, (0, 0)))
    rounded = resolve_part(spec(plate, (0, 0), fillet=(50, 30, 10)))
    assert sharp.volume_mm3 - rounded.volume_mm3 == pytest.approx(600 * (1 - math.pi / 4))
    horizontal = resolve_part(spec(plate, (0, 0), fillet=(50, 0, 1)))
    assert not plate_clearances(horizontal)


def test_slot_crosses_notch_despite_two_interior_endpoints():
    profile = dict(shape="polygon", points=[(0, 0), (100, 0), (100, 60), (60, 60), (60, 35),
                                             (40, 35), (40, 60), (0, 60)])
    part = resolve_part(spec(profile, (50, 50), slot=(60, 0)))
    assert any(row["rule"] == "R003" for row in check_part(part))
    near = resolve_part(spec(profile, (50, 32), slot=(60, 0)))
    assert plate_clearances(near)[0]["wall_mm"] == pytest.approx(1)
    assert any(row["rule"] == "R002" for row in check_part(near))


@pytest.mark.parametrize("offset,wall", [(11, -2), (14, 0), (15, 1), (17, 3)])
def test_slot_interior_nearest_rounded_notch(offset, wall):
    delta = offset / math.sqrt(2)
    part = resolve_part(spec(dict(shape="polygon", points=NOTCH), (168 + delta, 277 - delta),
                             slot=(16, 45), fillet=(180, 265, 12)))
    row, = plate_clearances(part)
    assert row["edge"] == "arc" and row["wall_mm"] == pytest.approx(wall)
    assert any(item["rule"] == "R003" for item in check_part(part)) == (wall <= 0)


@pytest.mark.parametrize("profile,center,expected", [
    (dict(shape="circle", diameter=100), (30, 24), 48 - math.hypot(30, 24)),
    (dict(shape="slot", length=100, width=40, angle=90), (6, 38), 8),
])
def test_round_stock_and_obround_ends_have_exact_boundaries(profile, center, expected):
    row, = plate_clearances(resolve_part(spec(profile, center)))
    assert row["wall_mm"] == pytest.approx(expected)


def test_review_reports_only_current_spec_geometry(svc):
    svc.change_begin("TestCover")
    svc.build(spec(dict(shape="rect", width=100, height=60), (40, 0)))
    packet = svc.prepare_review()
    model, = json.loads(Path(packet["evidence"]).read_text(encoding="utf8"))["models"]
    assert model["profile_clearances"][0]["wall_mm"] == 8
    assert "最小名义净距 8.000 mm" in Path(packet["report"]).read_text(encoding="utf8")
    svc._models()["Cover"].edited_outside_spec = True
    model, = json.loads(Path(svc.prepare_review()["evidence"]).read_text(encoding="utf8"))["models"]
    assert "profile_clearances" not in model
