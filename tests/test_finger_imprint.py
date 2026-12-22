import base64
import hashlib
import math
from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError
from cadmcp.finger_imprint import FingerImprint, _contacts, _planes, _side_thrust
from cadmcp.gateway.station_input import translation_cycle
from cadmcp.ir.assembly_resolve import rotate_xyz
from cadmcp.learn.step_pair import _mounted, _read, _volume
from cadmcp.translation_cycle import TranslationCycle
from test_gripper_pose import example_pose
from test_jaw_fit import drive


def request(tmp_path, drive):
    q, _ = example_pose(tmp_path, drive, long_tip=True)
    q["gripper_trial"]["pose_at"] = "start"
    return TranslationCycle(**q)


def compare(q, **changes):
    settings = dict(basis="trial", closures_mm=[.05], export_mm=.05, tip_keepout_mm=2.5, max_angle_deg=6)
    return translation_cycle(SimpleNamespace(check_read=lambda p: None), q, imprint=FingerImprint(**(settings | changes)))


def test_cut_reopened_in_both_finger_frames_and_absolute_opening_is_preserved(tmp_path, drive):
    q = request(tmp_path, drive)
    result = compare(q, closures_mm=[.05, .006, .08])
    assert result["status"] == "review_required" and not result["motion_authorized"]
    assert not result["production_release"] and not result["purchase_authorized"]
    assert all(r["contact"]["projected_mm2"] == 0 for r in result["baseline"])
    empty, trial, excess = result["trials"]
    assert empty["issues"] == ["no_measurable_cut"] and "step_base64" not in empty
    assert excess["issues"] == ["outside_verified_probe_range"]
    assert not trial["issues"] and trial["mounting"]["seated"]
    assert len(trial["pairs"]) == 15 and all(p["overlap_mm3"] == 0 for p in trial["pairs"])
    assert trial["minimum_projected_mm2"] == pytest.approx(24.)
    for row in trial["fingers"]:
        assert row["removed_mm3"] == pytest.approx(.04*24)
        assert row["tip_margin_mm"] == pytest.approx(5.)
        assert row["ends"]["move"]["distance_mm"] == pytest.approx(1.01)
        assert abs(row["ends"]["move"]["finger_from_imprint_mm"][1]) == pytest.approx(1.05)
        data = base64.b64decode(trial["step_base64"][row["path"]], validate=True)
        assert hashlib.sha256(data).hexdigest() == row["step_sha256"]
        assert _volume(_read(data)) == pytest.approx(31*4*8-2*math.pi*1.7**2*4-.96)


def test_no_files_for_protected_cut_or_insufficient_contact(tmp_path, drive):
    q = request(tmp_path, drive)
    for kw, error in [(dict(tip_keepout_mm=5.5), "cut_enters_protected_zone"),
                      (dict(minimum_projected_mm2=25), "projected_area_shortfall")]:
        trial, = compare(q, **kw)["trials"]
        assert error in trial["issues"] and "step_base64" not in trial
    q.gripper_trial.pose_at = "end"
    with pytest.raises(CadError, match="first stage start"):
        compare(q)


def test_transverse_face_and_rotated_contact_cannot_be_confused():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    def box(x, y, w, h):
        return _mounted(BRepPrimAPI_MakeBox(gp_Pnt(x, y, 0), w, h, 3).Shape(), rotate_xyz(0, 0, 30)[:3])

    planes = list(_planes(box(0, 0, 2, 4)))
    normal = [-.5, math.sqrt(.75), 0]
    end = _contacts(box(2, 0, 1, 4), planes, normal, 5)
    assert end["projected_mm2"] == 0 and end["transverse_mm2"] == pytest.approx(12.)
    pad = _contacts(box(0, 4, 2, 1), planes, [0, 1, 0], 31)
    assert pad["projected_mm2"] == pytest.approx(6*normal[1])
    assert pad["patches"][0]["angle_deg"] == pytest.approx(30)
    assert _contacts(box(0, 4, 2, 1), planes, [0, 1, 0], 29)["other_mm2"] == pytest.approx(6.)
    assert not _contacts(box(2, 4, 2, 1), planes, normal, 5)["patches"]


@pytest.mark.parametrize("degrees,direction", [(2, "away_from_stop"), (-2, "toward_stop"), (0, "neutral")])
def test_opposed_normals_add_lateral_components_and_do_not_prove_retention(degrees, direction):
    angle = math.radians(degrees)
    rows = []
    for sign in [-1, 1]:
        patches = [dict(role="transverse", product_normal=[1, 0, 0]),
                   dict(role="grip", product_normal=[math.sin(angle), 0, sign*math.cos(angle)])]
        rows.append(dict(modified_curved_faces=0, contact=dict(other_mm2=0, patches=patches)))
    report = _side_thrust(rows, [0, 0, 1])
    assert report["direction"] == direction and not report["retention_verified"]
    assert report["toward_stop_per_unit"] == pytest.approx(-2*math.tan(angle))
    assert report["product_force_per_unit"][2] == pytest.approx(0)
    rows[0]["modified_curved_faces"] = 1
    assert _side_thrust(rows, [0, 0, 1])["direction"] == "undetermined"
    rows[0]["modified_curved_faces"] = 0
    rows[1]["contact"]["patches"][0]["product_normal"] = [-1, 0, 0]
    assert _side_thrust(rows, [0, 0, 1])["direction"] == "undetermined"
