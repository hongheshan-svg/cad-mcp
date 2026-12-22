"""A clipped plate in the drawing frame versus a separately machined STEP."""
import base64
import hashlib
import math

import pytest

from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.trial_plate import export_plate

pytest.importorskip("OCP")

POSE = [[-1, 0, 0, 0], [0, 1, 0, 35], [0, 0, -1, 15], [0, 0, 0, 1]]


def _plate(*, depth=2, shift=0, slot_x=0, angle=90, slot_y=30.75, width=12):
    features = [dict(feature="hole", name="Mount", type="simple", size=6.8, face="top",
                     positions=[(-20+shift, 28), (18, 27)])]
    if depth:
        features.append(dict(feature="pocket", name="Access", face="top", depth=depth,
                             profile=dict(shape="slot", angle=angle, center=(slot_x, slot_y),
                                          length=width+10.5, width=width)))
    return resolve_part(PartSpec(name="Trial", part_no="Trial", title="Trial", material="Q235",
                                 base=dict(type="extrude", thickness=15,
                                           profile=dict(shape="rect", width=64, height=46, center=(2, 12))),
                                 features=features))


@pytest.fixture(scope="module")
def reference():
    # Two separate bottom cutters. The generated top recess uses a single arc-and-lines wire.
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.channel_export import _solid

    shape = BRepPrimAPI_MakeBox(gp_Pnt(-34, -46, 0), 64, 46, 15).Shape()
    for x, y, r, h in [(20, -7, 3.4, 17), (-18, -8, 3.4, 17), (0, -9.5, 6, 3)]:
        axis = gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1))
        shape = BRepAlgoAPI_Cut(shape, BRepPrimAPI_MakeCylinder(axis, r, h).Shape()).Shape()
    box = BRepPrimAPI_MakeBox(gp_Pnt(-6, -9.5, -1), 12, 11, 3).Shape()
    return _roundtrip({"Cut": _solid(BRepAlgoAPI_Cut(shape, box).Shape())})[1]


def test_flipped_source_fits_off_center_plate_and_slot(reference):
    result = export_plate(_plate(), reference, source_to_part=POSE)
    assert result["passed"] and result["source_checked"] and result["difference"]["same_solid"]
    assert result["source_sha256"] == hashlib.sha256(reference).hexdigest()
    assert result["sha256"] == hashlib.sha256(base64.b64decode(result["step_base64"])).hexdigest()
    assert not result["native_verified"] and not result["production_release"]
    assert result["bounds_mm"][0] == pytest.approx((-30, -11, 0))
    assert result["bounds_mm"][1] == pytest.approx((34, 35, 15))
    assert result["holes"] == [dict(center_mm=pt, diameter_mm=6.8, span_mm=(0, 15))
                               for pt in [(-20, 28), (18, 27)]]
    area = 12*9.5+18*math.pi
    assert result["volume_mm3"] == pytest.approx((64*46-2*math.pi*3.4**2)*15-2*area, abs=1e-6)
    slot = result["slot"]
    assert slot["root_center_mm"] == pytest.approx((0, 25.5))
    assert slot["opening"] == "+Y" and slot["opening_y_mm"] == pytest.approx(35)
    assert slot["floor_area_mm2"] == pytest.approx(area)
    dims = [slot[k] for k in ("radius_mm", "width_mm", "depth_mm", "floor_thickness_mm")]
    assert dims == pytest.approx([6, 12, 2, 13])


@pytest.mark.parametrize("change", [dict(shift=.3), dict(slot_x=.25)])
def test_equal_volume_does_not_mask_wrong_hole_or_slot(reference, change):
    result = export_plate(_plate(**change), reference, source_to_part=POSE)
    delta = result["difference"]
    assert not result["passed"] and not delta["same_solid"]
    assert delta["volume_delta_mm3"] == pytest.approx(0, abs=1e-6)
    assert min(delta[k]["volume_mm3"] for k in ("added", "removed")) > 0


def test_no_slot_and_missing_source_have_distinct_evidence(reference):
    p = _plate(depth=None)
    blank = export_plate(p)
    assert blank["passed"] and not blank["source_checked"] and blank["difference"] is None
    assert blank["slot"] is None and len(blank["holes"]) == 2
    delta = export_plate(p, reference, source_to_part=POSE)["difference"]
    assert delta["removed"]["count"] == 0 and not delta["same_solid"]
    assert delta["added"]["volume_mm3"] == pytest.approx(2*(12*9.5+18*math.pi))


def test_changed_depth_rejects_exactly_the_extra_chip(reference):
    result = export_plate(_plate(depth=2.25), reference, source_to_part=POSE)
    delta = result["difference"]
    assert not result["passed"] and delta["added"]["count"] == 0
    assert delta["removed"]["volume_mm3"] == pytest.approx(.25*(12*9.5+18*math.pi))


def test_equal_volume_export_substitution_is_detected(monkeypatch):
    from cadmcp.learn import trial_plate

    export = trial_plate._roundtrip
    shifted, _, _ = trial_plate._build(_plate(slot_x=.25))
    monkeypatch.setattr(trial_plate, "_roundtrip", lambda objects: export({"Plate": shifted}))
    with pytest.raises(ValueError, match="roundtrip"):
        export_plate(_plate())


@pytest.mark.parametrize("change", [dict(depth="through"), dict(angle=0), dict(slot_y=10), dict(slot_x=18)])
def test_reject_unsupported_opening_or_bore_contact(change):
    with pytest.raises(ValueError, match="slot|opening"):
        export_plate(_plate(**change))


def test_require_proper_registration_and_unmodified_volume(reference):
    with pytest.raises(ValueError, match="rigid"):
        export_plate(_plate(), reference, source_to_part=[[1, 0, 0, 0], *POSE[1:]])
    with pytest.raises(ValueError, match="reference"):
        export_plate(_plate(), source_to_part=POSE)
    p = _plate()
    p.volume_mm3 -= 1
    with pytest.raises(ValueError, match="volume"):
        export_plate(p)
