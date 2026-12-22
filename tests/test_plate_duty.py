import asyncio
import base64
from copy import deepcopy
import hashlib

import pytest

from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService
from cadmcp.plate_duty import PlateDuty, RowDuty, resolve_pair
from cadmcp.policy import Policy
from test_plate_fasteners import joint  # noqa: F401
from test_plate_installation import sample  # noqa: F401


@pytest.mark.parametrize("outward", [-1, 1])
def test_pair_pressure_at_eccentricity_and_translation(outward):
    load = RowDuty(case="opening", factor=2, pressure=dict(
        differential_MPa=.5, projected_area_mm2=100, center_mm=(2., 0.), application="plate",
        outward=True, basis="synthetic"))
    row = resolve_pair(load, [(-5., 0.), (5., 0.)], outward, [(-2., 0.), (1., 0.)])
    assert row["applied_pressure_force_N"] == 50
    assert row["unresolved_roll_Nmm"] == 0
    assert [site["opening_N"] for site in row["sites"]] == pytest.approx([50., 80.])
    assert row["sites"][1]["opening_N_at_mm"] == (1., 0.)
    # A load nominally centered on the row acquires an unsupported moment
    # when the plate moves transversely. A fixed action does not move with it.
    row = resolve_pair(load, [(-5., 0.), (5., 0.)], outward, [(0., 1.)])
    assert row["unresolved_roll_Nmm"] == pytest.approx(100.)
    load.pressure.application = "station"
    fixed = resolve_pair(load, [(-5., 0.), (5., 0.)], outward, [(0., 1.)])
    assert fixed["unresolved_roll_Nmm"] == 0 and fixed["opening_N"] == 70.


def test_in_plane_force_and_torsion_conserve_wrench():
    f = RowDuty(case="torsion", factor=1, actions=[
        dict(application="station", at_mm=(0, 0, 0), force_N=(6, 8, 0))], couple_Nmm=(0, 0, 40))
    row = resolve_pair(f, [(-5, 0), (5, 0)], 1, [])
    assert [s["transverse_N"] for s in row["sites"]] == pytest.approx([3., 73**.5])
    assert row["opening_N"] == 0


def process(code):
    return dict(name="test", screw_code=code, basis="fixture", installed_min_N=100, installed_max_N=120,
                loss_max_N=10, gain_max_N=5, friction_min=.2, screw_allowable_N=400, thread_allowable_N=350,
                required_overlap_mm=6., seat_allowable_N=300, allowable_average_MPa=100,
                retention_status="supported", retention_basis="fixture")


def plan(code, price, risk=1):
    return dict(code=code, kit="tool", basis="fixture", safety="pass", residual_risk=risk,
                total_cost_minor=price, manufacturing_difficulty=2, installation_difficulty=1,
                processes={k: process("16") for k in ("X", "Y")})


def duty():
    return dict(basis="synthetic", evidence="trial", plate_name="Plate",
                groups={k: dict(seat="Seat", basis="fixture", residual_min_N=10,
                                critical=[dict(case="factored", opening_N=20, transverse_N=10)]) for k in "XY"},
                plans=[plan("cheap", 50, 3), plan("safer", 100)])


def call(tmp_path, args):
    api = init(CadService(Policy(tmp_path/"ws", tmp_path/"hold", read_allow=[tmp_path]), []))
    out = asyncio.run(api.call_tool("cad_review_plate_duty", args)).structured_content
    assert out["ok"]
    return out, out["trials"][0]["duty"]


def test_whole_plan_rejects_cheaper_unsafe_choices_and_rebuilds(tmp_path, joint):
    data = duty()
    for code, patch in [("short", dict(screw_code="15")), ("weak", dict(allowable_average_MPa=.01)),
                        ("slips", dict(installed_min_N=50)), ("loose", dict(retention_status="unknown")),
                        ("thread", dict(required_overlap_mm=8))]:
        trial = plan(code, 20)
        trial["processes"]["X"].update(patch)
        data["plans"].append(trial)
    data["plans"].append(dict(plan("unsafe", 1), safety="fail"))
    out, review = call(tmp_path, dict(joint, duty=data))
    assert review["trial_plan"] == "safer" and review["comparison"]["preferred"] == []
    assert review["comparison"]["comparisons"][0]["criterion"] == "residual_risk"
    assert review["plans"]["unsafe"]["holds"] == ["safety_fail"]
    for code, reason in [("short", "insufficient_overlap"), ("weak", "head_land"), ("slips", "slip"),
                         ("loose", "retention_unknown"), ("thread", "thread_rating_not_applicable")]:
        assert reason in review["plans"][code]["groups"]["X"]["holds"]
    assert review["plans"]["safer"]["groups"]["X"]["preload"]["required_min_N"] == 80
    assert review["screws"] == {"X": "16", "Y": "16"}
    option = out["trials"][0]["fasteners"]["groups"]["X"]["options"]["16"]
    assert option["total_area_lower_mm2"] > 2*option["side_area_lower_mm2"]
    assert option["total_area_lower_mm2"] <= out["fastened_step"]["screws"]["Screw1"]["nominal_contact_mm2"]
    step = out["fastened_step"]
    assert hashlib.sha256(base64.b64decode(step["step_base64"])).hexdigest() == step["sha256"]
    assert not (review["production_release"] or out["motion_authorized"] or out["purchase_authorized"])


@pytest.mark.parametrize("fault", ["missing", "roll", "price", "derived", "tie"])
def test_incomplete_or_ambiguous_plan_no_export(tmp_path, joint, fault):
    data = duty()
    if fault == "missing":
        data["groups"]["X"]["critical"] = []
    if fault == "roll":
        data["groups"]["X"]["critical"] = []
        data["groups"]["X"]["row"] = [dict(case="factored", factor=1, couple_Nmm=(1, 0, 0))]
        # The fixture has one screw per group. A pair cannot be assumed.
        with pytest.raises(ValueError, match="two axes"):
            from cadmcp.adjustable_plate import AdjustablePlate
            from cadmcp.plate_access import PlateAccess
            from cadmcp.plate_fasteners import PlateFasteners
            from cadmcp.plate_installation import PlateInstallation
            PlateDuty(**data).bind(AdjustablePlate(**joint["request"]), PlateInstallation(**joint["installation"]),
                                   PlateAccess(**joint["access"]), PlateFasteners(**joint["fasteners"]))
        return
    if fault == "price":
        data["plans"][1].pop("total_cost_minor")
    if fault == "derived":
        data["evidence"] = "documented"
    if fault == "tie":
        data["plans"][0] = dict(deepcopy(data["plans"][1]), code="second")
    out, review = call(tmp_path, dict(joint, duty=data))
    assert review["status"] == {"missing": "incomplete", "price": "incomplete_comparison",
                               "derived": "no_eligible_option", "tie": "tied"}[fault]
    assert not review["trial_plan"] and not out["trial_steps"] and "fastened_step" not in out


def test_area_bound_for_both_round_and_capsule_at_offset_extremes():
    import math
    from types import SimpleNamespace

    from cadmcp.plate_fasteners import bearing_area_lower

    # With a concentric round opening larger than the root the analytical
    # ring difference is attained. For an offset slot, moving the opening
    # farther than its radius from the axis loses all shared inner area.
    screw = SimpleNamespace(bearing_outer_min_mm=20., bearing_inner_max_mm=6.)
    limits = dict(opening_radius_max_mm=4., opening_pitch_max_mm=0., radial_offset_max_mm=0.)
    assert bearing_area_lower(limits, screw, 1.) == pytest.approx(math.pi*(100-16))
    limits.update(radial_offset_max_mm=5., opening_pitch_max_mm=1.)
    assert bearing_area_lower(limits, screw, 1.) == pytest.approx(math.pi*(100-9-16)-8)
    limits.update(opening_pitch_max_mm=70.)
    assert bearing_area_lower(limits, screw, 1.) == 2.
