import asyncio
import base64
import hashlib
from pathlib import Path

import pytest

from cadmcp.adjustable_plate import AdjustablePlate, design_adjustable_plate
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.adjustable_plate import export_plate
from cadmcp.learn.socket_head import socket_head
from cadmcp.plate_fasteners import PlateFasteners, axial
from cadmcp.plate_installation import PlateInstallation
from cadmcp.policy import Policy
from test_adjustable_plate import design
from test_plate_installation import sample  # noqa: F401
from test_socket_profile import PARAMS, _step


def thread(part, length, pitch=1):
    return dict(part_no=part, basis="test only", diameter_mm=6, pitch_mm=pitch, hand="right",
                starts=1, full_form_mm=[.5, length])


@pytest.fixture
def joint(tmp_path, sample):
    _, _, setup = sample
    raw = design()
    raw["vertices_mm"] = [[.2, .15], [-.2, -.15]]
    raw["methods"][0]["widths_mm"] = {"X": 7., "Y": 7.}
    req = AdjustablePlate.model_validate(raw)
    data = export_plate(req, design_adjustable_plate(req))
    plate = base64.b64decode(data["step_base64"])
    Path(setup["plate"]["file"]).write_bytes(plate)
    setup["plate"]["sha256"] = hashlib.sha256(plate).hexdigest()
    setup["members"][1]["pose"] = translate(10, 1, 22)[:3]
    for guide in setup["guides"].values():
        guide.update(straight_depth_mm=10)
    src = tmp_path/"screw.step"
    src.write_bytes(_step(socket_head(**dict(PARAMS, diameter=6, head_diameter=10, head_height=6, length=20))))
    sample_ref = dict(file=str(src), sha256=hashlib.sha256(src.read_bytes()).hexdigest())
    driver = dict(start_mm=0, bands=[dict(end_mm=15, radius_mm=7)], withdrawal_mm=8)
    access = dict(basis="fixture", heads={k: dict(radius_mm=5, height_mm=6) for k in "XY"},
                  kits=[dict(code="tool", basis="trial", drivers=dict(X=driver, Y=driver))])

    def screw(n):
        return dict(thread=thread(str(n), n-1), length=dict(nominal_mm=n, error_mm=.1),
                    head_diameter_max_mm=10, head_height_max_mm=6, bearing_outer_min_mm=9.8,
                    bearing_inner_max_mm=6.5, socket_step=sample_ref, shorter_trial=n < 20)

    taps = {k: dict(thread=thread("Seat", 9.5), end="through" if k == "X" else "blind", depth_loss_mm=.1,
                    max_tail_mm=4 if k == "X" else 0, stop_reserve_mm=.2, required_overlap_mm=6,
                    min_side_area_mm2=.2, screws=[screw(n) for n in (15, 16, 20)]) for k in "XY"}
    spec = dict(taps=taps, basis="trial", thickness_error_mm=.05, edge_break_mm=.05, head_gap_mm=.2)
    return dict(request=raw, installation=setup, access=access, fasteners=spec, export_step=True)


def call(tmp_path, args):
    api = init(CadService(Policy(tmp_path/"ws", tmp_path/"hold", read_allow=[tmp_path]), []))
    return asyncio.run(api.call_tool("cad_plan_plate_fasteners", args)).structured_content


def test_full_form_and_separate_backstop(tmp_path, joint):
    out = call(tmp_path, joint)
    assert out["ok"] and out["selected_trial"] == "Plate"
    check = out["trials"][0]["fasteners"]
    assert check["trial"] == dict(X="16", Y="16")
    assert not check["selection_review"]["preferred"]
    x, y = check["groups"].values()
    assert x["options"]["15"]["axial"]["fit"]["minimum_axial_overlap_mm"] == pytest.approx(5.85)
    assert "insufficient_overlap" in x["options"]["15"]["holds"]
    assert x["options"]["20"]["rear_obstructions"][0]["member"] == "Wall"
    assert "past_stop" in y["options"]["20"]["holds"]
    assert y["options"]["16"]["axial"]["stop_mm"] == 9.5
    assert y["options"]["16"]["side_area_lower_mm2"] > .2
    step = out["fastened_step"]
    assert len(step["solids"]) == 4 and len(step["screws"]) == 2
    for entry in step["screws"].values():
        assert 0 < entry["nominal_contact_mm2"] < entry["nominal_head_land_mm2"]
        assert entry["nominal_head_land_mm2"] == pytest.approx(16*3.14159265)
    assert all(row["unmodeled_thread_overlap_mm3"] > 0 for row in step["screws"].values())
    assert hashlib.sha256(base64.b64decode(step["step_base64"])).hexdigest() == step["sha256"]
    assert not (out["production_release"] or out["thread_verified"] or out["purchase_authorized"])


def test_sample_substitution_and_missing_threads_not_accepted(tmp_path, joint):
    screws = joint["fasteners"]["taps"]["X"]["screws"]
    screws[0]["shorter_trial"] = False
    screws[1]["thread"].pop("full_form_mm")
    screws[2]["bearing_outer_min_mm"] = 7
    out = call(tmp_path, joint)
    assert out["ok"] and not out["trial_steps"] and "fastened_step" not in out
    options = out["trials"][0]["fasteners"]["groups"]["X"]["options"]
    assert "sample_length" in options["15"]["holds"]
    assert "external_full_form" in options["16"]["holds"]
    assert "side_support" in options["20"]["holds"]


def test_pilot_depth_alone_is_not_a_through_bore(tmp_path, joint):
    joint["installation"]["guides"]["X"]["straight_depth_mm"] = 9.9
    out = call(tmp_path, joint)
    assert not out["ok"] and "through-seat exit" in str(out)


def test_axial_margin_accounts_for_both_length_and_grip(joint):
    spec = PlateFasteners(**joint["fasteners"])
    seat = spec.taps["Y"]
    guide = PlateInstallation(**joint["installation"]).guides["Y"]
    row = axial(seat, seat.screws[1], guide, 8., spec)
    assert row["nominal_length_window_mm"] == pytest.approx([15.15, 17.15])
    assert row["projection_mm"] == pytest.approx([7.85, 8.15])
    assert row["fit"]["minimum_axial_overlap_mm"] == pytest.approx(6.85)
