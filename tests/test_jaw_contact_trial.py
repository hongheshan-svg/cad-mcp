"""Reopen a six-body campaign snapshot and review both first-touch patches."""
from hashlib import sha256
import json

import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.ir.assembly_resolve import invert_rigid, matmul, rotate_xyz, translate
from cadmcp.jaw_campaign import _remount
from cadmcp.jaw_fit import design_jaws
from cadmcp.learn import jaw_contact_trial
from cadmcp.learn.jaw_contact_trial import export_contact
from cadmcp.learn.jaw_trial import export_jaw
from cadmcp.learn.step_pair import _mounted, _read
from test_jaw_fit import drive
from test_jaw_land import ribbed, setup
from test_jaw_pickup import box, study


def _args(drive, land=False):
    req = setup() if land else study()
    products = ribbed() if land else {"case": box()}
    frame = matmul(translate(-41, 0, 2), rotate_xyz(0, 0, -90))
    req.pickup.products["case"].drive_from_product_mm = tuple(map(tuple, frame))
    products["case"] = _mounted(products["case"], invert_rigid(frame)[:3])
    result = design_jaws(req, drive, products=products)
    spec = dict(request=req.model_dump(mode="json"), trial=result["trial"])
    saved = _read(export_jaw(spec["trial"])[0])
    return spec, saved, drive, products, "case", _remount(spec, saved, drive, products)


@pytest.mark.parametrize("land,area,y", [(False, 24., 12.), (True, 15.2, 11.)])
def test_rotated_product_with_reordered_sliders_and_local_contact_plane(drive, land, area, y):
    args = _args(drive[::-1], land)
    raw, proof = export_contact(*args)
    assert proof["passed"] and proof["solid_count"] == 6 and proof["fit"]["seated"]
    assert proof["sha256"] == sha256(raw).hexdigest() and 0 < len(raw) <= 8 << 20
    assert proof["product_center_mm"] == pytest.approx([-37, 0, 0], abs=1e-7)
    assert proof["product_volume_mm3"] == pytest.approx(728 if land else 576)
    assert proof["contact_at_mm"] == pytest.approx(.5)
    assert not any(proof[k] for k in ("native_verified", "motion_authorized", "production_release"))
    json.dumps(proof, allow_nan=False)
    for sign, name, row in zip((-1, 1), ("Minus", "Plus"), proof["patches"], strict=True):
        assert row["side"] == name and row["area_mm2"] == pytest.approx(area)
        assert row["center_mm"][1] == pytest.approx(sign*y)
        assert row["outer_radius_mm"] > 0 and row["x_range_mm"][0] < row["x_range_mm"][1]
        assert row["overlap_mm3"] == 0


def test_asymmetric_and_stale_remount_cannot_issue_a_contact_snapshot(drive):
    args = _args(drive)
    proof = args[-1]
    plus = proof["pickup"]["products"]["case"]["sides"][1]
    plus["contact_at_mm"] += .01
    with pytest.raises(ValueError, match="simultaneous"):
        export_contact(*args)
    plus["contact_at_mm"] -= .01
    proof["drive_from_finger_mm"]["Plus"][0][3] += .1
    with pytest.raises(ValueError, match="placement"):
        export_contact(*args)


def test_changed_contact_or_wrong_readback_are_rejected(drive, monkeypatch):
    args = _args(drive)
    args[-1]["pickup"]["products"]["case"]["sides"][0]["area_mm2"] += .1
    with pytest.raises(ValueError, match="contact patch"):
        export_contact(*args)
    roundtrip = jaw_contact_trial._roundtrip

    def swapped(models, *, max_bytes):
        assert max_bytes == 8 << 20
        actual, raw = roundtrip(models)
        actual["Minus"], actual["Plus"] = actual["Plus"], actual["Minus"]
        return actual, raw

    monkeypatch.setattr(jaw_contact_trial, "_roundtrip", swapped)
    with pytest.raises(ValueError, match="placed geometry"):
        export_contact(*args)
