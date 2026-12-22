"""A single coaxial feature, with all depths measured from the stock face."""
import math

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.errors import CadError
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.ir.side_drills import counterbore_crossings
from cadmcp.learn.step_counterbores import extract_counterbores
from cadmcp.section import hole_profile
from test_step_shoulders import sample


def _probe(features):
    return PartSpec(name="Stack", part_no="Stack", title="Probe", material="AL6061",
                    base=dict(type="extrude", thickness=17.3, profile=dict(shape="rect", width=55, height=34)),
                    features=features)


def _report(tmp_path, data=None):
    path = tmp_path/"stack.step"
    path.write_bytes(data or sample(plate=True, stepped_tip=True))
    return extract_counterbores(path)


def test_stack_to_single_pilot_and_progressive_recesses(tmp_path):
    report = _report(tmp_path)
    assert len(report["chains"]) == 1 and not report["conflicts"]
    assert not report["production_release"] and report["status"] == "hold"
    feature, = report["features"]
    assert {(s["feature"], s["index"]) for s in report["sites"]} == {(feature["name"], 0)}
    assert feature["counterbore"]["intermediate"] == [dict(diameter=10, depth=8)]
    spec = _probe([feature])
    part = resolve_part(spec)
    hole, = part.holes
    assert hole_profile(hole) == [(0, 7), (2.3, 7), (2.3, 5), (8, 5), (8, 2.75),
                                  (12.3, 2.75), (15.05, 0)]
    assert "⌴Φ14↧2.3 ⌴Φ10↧8" in hole.callout
    removed = math.pi*(7**2*2.3+5**2*5.7+2.75**2*(4.3+2.75/3))
    assert part.volume_mm3 == pytest.approx(55*34*17.3-removed)
    ops = compile_part(spec, part)
    assert [o.args["diameter"] for o in ops if o.op == "sketch_circles"] == [5.5, 10, 14]
    assert [o.args["depth"] for o in ops if o.op == "extrude_cut"] == [12.3, 8, 2.3]
    assert sum(o.op == "drill_points" for o in ops) == 1
    rays = [o.args for o in ops if o.op == "sketch_on_face"]
    assert all(r["verify_entry"] and r["plane_coord"] == 0 for r in rays[1:])
    assert [r["ray_from"][0] for r in rays] == [0, 3.875, 6]


def test_no_partial_hole_on_bad_tip(tmp_path):
    data = sample(plate=True, stepped_tip=True).replace(b"7.05", b"7.40")
    report = _report(tmp_path, data)
    assert not report["features"] and not report["chains"]


@pytest.mark.parametrize("d,h", [(5.5, 8), (14, 8), (11, 2.3), (11, 12.3)])
def test_invalid_intermediate_geometry(tmp_path, d, h):
    feature, = _report(tmp_path)["features"]
    feature["counterbore"]["intermediate"] = [dict(diameter=d, depth=h)]
    with pytest.raises(CadError, match="intermediate"):
        resolve_part(_probe([feature]))


def test_side_drill_hits_intermediate_level_only(tmp_path):
    feature, = _report(tmp_path)["features"]
    side = dict(feature="hole", name="Side", face="front", positions=[(4, 6)],
                size=1, type="simple", depth=17)
    part = resolve_part(_probe([feature, side]))
    hit, = counterbore_crossings(part)
    assert hit["drill_intersects"] and hit["seat_depth_mm"] == 6
