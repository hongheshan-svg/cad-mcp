import asyncio
import base64
import hashlib

import pytest

from cadmcp.adjustable_plate import AdjustablePlate, design_adjustable_plate
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService
from cadmcp.ir.assembly_resolve import translate
from cadmcp.plate_installation import PlateInstallation
from cadmcp.policy import Policy
from test_adjustable_plate import design

pytest.importorskip("OCP")


def box(x, y, z, w, h, d):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), w, h, d).Shape()


def test_sweep_checks_interior_even_if_all_corners_clear():
    from cadmcp.learn.plate_installation import _hull, _sweep

    plate = box(-.2, -.2, -1, .4, .4, 1)
    rib = box(1.8, 1.8, -1, .4, .4, 1)
    square = _hull([(-6, 6), (6, 6), (6, -6), (-6, -6), (6, 6)])
    assert _sweep(plate, rib, square, .1, 5)["status"] == "unresolved"
    assert _sweep(plate, rib, square, .1, 128)["status"] == "blocked"
    assert _sweep(plate, rib, _hull([(4, 4)]), .1, 8)["overlap_mm3"] == pytest.approx(.16)
    assert _sweep(plate, rib, _hull([(0, 0)]), .1, 8)["status"] == "clear"


@pytest.fixture
def sample(tmp_path):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from cadmcp.learn.adjustable_plate import export_plate
    from cadmcp.learn.bench_export import _roundtrip

    def save(name, data):
        path = tmp_path / (name+".step")
        path.write_bytes(data)
        return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())

    req = AdjustablePlate.model_validate(design())
    spec = design_adjustable_plate(req)
    step = export_plate(req, spec)
    plate = save("plate", base64.b64decode(step["step_base64"]))
    seat = box(-60, -60, 0, 120, 120, 10)
    for x in (-20, 20):
        axis = gp_Ax2(gp_Pnt(x, 1, -1), gp_Dir(0, 0, 1))
        seat = BRepAlgoAPI_Cut(seat, BRepPrimAPI_MakeCylinder(axis, 2.5, 12).Shape()).Shape()
    fixture = save("fixture", _roundtrip({"Seat": seat})[1])
    wall = save("wall", _roundtrip({"Wall": box(-5, 0, -8, 10, 2, 8)})[1])
    pose = translate(30, 1, 3)[:3]
    setup = dict(basis="sample", plate=plate, face="top", frame=pose, min_gap_mm=.2, tool_gap_mm=.1,
                 members=[dict(name="Seat", source=fixture, pose=pose, minimum_support_mm2=100),
                          dict(name="Wall", source=wall, pose=translate(30, 31, 3)[:3])],
                 guides={k: dict(seat="Seat", bore_diameter_mm=5, straight_depth_mm=9,
                                 tool_radius_mm=6, tool_reach_mm=30) for k in ("X", "Y")},
                 trims=[dict(name="Shorter", width_mm=90, height_mm=52)])
    return req, spec, setup


def test_installed_step_resize_and_reopen(tmp_path, sample):
    req, _, setup = sample
    api = init(CadService(Policy(tmp_path/"ws", tmp_path/"hold", read_allow=[tmp_path]), []))

    def invoke():
        return asyncio.run(api.call_tool("cad_review_plate_installation", dict(
            request=req.model_dump(mode="json"), installation=setup, export_step=True))).structured_content

    out = invoke()
    assert out["ok"] and out["selected_trial"] == "Shorter"
    first, second = out["trials"]
    assert first["holds"] == ["travel_blocked"] and not second["holds"]
    assert second["trim_removed_mm3"] == pytest.approx(4320)
    assert second["plate_pose"][2][3] == -5
    assert second["contacts"]["Seat"]["lower_bound_mm2"] > 100
    assert second["travel"]["Wall"][0]["separation_lower_mm"] > .2
    assert out["assembly_step"]["solids"] == ["Plate", "Seat"]
    for key in ("trial_step", "assembly_step"):
        data = out[key]
        assert hashlib.sha256(base64.b64decode(data["step_base64"])).hexdigest() == data["sha256"]
    assert out["trial_steps"][1]["spec"]["title_block"]["designer"] == "AI"
    assert not any(out[k] for k in ("native_verified", "production_release", "purchase_authorized",
                                    "motion_authorized", "thread_verified"))
    setup["members"][0]["source"]["sha256"] = "f"*64
    assert not invoke()["ok"]


def test_missing_wall_insufficient_support_and_obstructed_access(sample):
    from pathlib import Path

    from cadmcp.learn.plate_installation import review_installation

    req, spec, setup = sample
    setup["members"][0]["minimum_support_mm2"] = 5100
    setup["guides"]["Y"]["straight_depth_mm"] = 12
    setup["members"][1]["pose"] = translate(10, 2, -9)[:3]
    setup["trims"] = []
    out = review_installation(req, spec, PlateInstallation(**setup), lambda ref: Path(ref.file).read_bytes(), True)
    assert not out["trial_steps"] and "assembly_step" not in out
    assert out["trials"][0]["holds"] == ["pilot_mismatch", "support", "tool_obstruction"]
    setup["frame"] = [[-1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]]
    with pytest.raises(ValueError, match="right-handed"):
        PlateInstallation(**setup)


def test_bottom_face_and_substitution(sample):
    from pathlib import Path

    from cadmcp.learn.plate_installation import review_installation

    req, spec, setup = sample

    def review():
        return review_installation(req, spec, PlateInstallation(**setup), lambda ref: Path(ref.file).read_bytes(), False)

    setup["face"] = "bottom"
    seat = setup["members"][0]
    seat["pose"] = translate(30, 1, -7)[:3]
    setup["members"] = [seat]
    out = review()
    assert out["selected_trial"] == "Plate"
    assert out["trials"][0]["plate_pose"][2][3] == 3
    setup["plate"] = seat["source"]
    with pytest.raises(ValueError, match="differs from the calculated trial"):
        review()
