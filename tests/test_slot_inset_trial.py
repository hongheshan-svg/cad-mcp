import base64
import hashlib

import pytest

from cadmcp.gateway import server
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.assembly_resolve import translate
from cadmcp.ir.resolve import resolve_part
from test_adjuster_relief import invoke


def _pin(path, data):
    path.write_bytes(data)
    return dict(file=str(path), sha256=hashlib.sha256(data).hexdigest())


@pytest.fixture
def setup(tmp_path, svc, monkeypatch):
    pytest.importorskip("OCP")
    from cadmcp.learn.stepped_plate import export_stepped_plate
    from cadmcp.learn.step_access import _cylinder
    from test_module_board import _write

    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    points = [(-50, -50), (-25, -50), (-25, 0), (25, 0), (25, -50), (50, -50), (50, 50), (-50, 50)]
    centers = [(-41, -30), (41, -30)]
    spec = PartSpec(name="Plate", part_no="TEST-03", title="Fork", material="Q235",
                    base=dict(type="extrude", thickness=12, profile=dict(shape="polygon", points=points)),
                    features=[dict(feature="pocket", name="Step", face="bottom", depth=2,
                                   profile=dict(shape="rect", width=102, height=41, center=[0, -30.5])),
                              dict(feature="hole", type="slot", name="Slot", size=6, slot_length=8,
                                   positions=centers),
                              dict(feature="hole", type="simple", name="Bore", size=6.4, positions=[[0, 20]])])
    sheet = DrawingSpec(model="Plate", sheet="A2", title_block={"designer": "AI"})
    base = dict(part=spec.model_dump(mode="json"), drawing=sheet.planning_payload(), quantity=1, source="A")
    data = base64.b64decode(export_stepped_plate(resolve_part(spec))["step_base64"])
    rod = _write(tmp_path/"pin.step", _cylinder((0, 0, 0), (0, 0, 1), 2.8, -1, 14))
    return dict(project="Fork", part_no="TEST-04", basis="fixture", baseline=base,
                original=_pin(tmp_path/"stock.step", data), target_mm=[-2.5, 2.5], web_loss_mm=.1,
                boundaries={}, other_openings_mm=[[0, 20]],
                rods=[dict(opening_mm=pt, hardware=dict(part=rod, pose=translate(*pt, 0)),
                           diameter_max_mm=5.6, width_min_mm=6., pitch_min_mm=8.,
                           position_error_mm=(0., 0.), clearance_mm=.1) for pt in centers])


def _trial(q, **params):
    return invoke("cad_trial_slot_inset", request=q, **params)


def test_pattern_must_meet_both_limits_and_reopen(setup, tmp_path, svc):
    r = _trial(setup)
    assert r["ok"] and r["jobs"], str(r)[:400]
    assert r["search"]["accepted_mm"] == [1.1, 1.2, 1.3, 1.4, 1.5, 1.6]
    assert r["travel"]["interval_mm"] == [-2.8, 2.8]
    assert r["search"]["chosen"]["min_reserve_mm"] == pytest.approx(.2)
    web = _trial(dict(setup, criterion="web"))
    assert web["search"]["chosen"]["inset_mm"] == 1.6
    assert web["travel"]["interval_mm"] == [-2.5, 2.5]
    assert r["change"]["passed"] and not r["production_release"] and not r["motion_authorized"]
    spec = r["jobs"][0]["part"]
    assert spec["part_no"] == "TEST-04" and spec["parameters"]["SlotInset"] == 1.3
    assert r["jobs"][0]["drawing"]["title_block"]["designer"] == "AI"
    copy = _pin(tmp_path/"saved.step", base64.b64decode(r["trial"]["step_base64"]))
    assert _trial(setup, revised=copy)["revised"]["matches_trial"]
    stale = _trial(setup, revised=setup["original"])
    assert not stale["jobs"] and not stale["uses"] and "step_base64" not in stale["trial"]
    assert not svc.sessions


@pytest.mark.parametrize("limit", ["travel", "transverse", "boundary", "round_pin"])
def test_constraints_cannot_be_screened_in_isolation(setup, limit):
    if limit == "travel":
        setup["target_mm"] = (-3.01, 3.01)
    if limit == "transverse":
        setup["rods"][0]["position_error_mm"] = (0., .11)
    if limit == "boundary":
        setup["boundaries"]["Stop"] = dict(opening_xy=[1, 0], gap_mm=2.5, reserve_mm=.1)
    if limit == "round_pin":
        setup["other_openings_mm"] = []
        pin = setup["rods"][0]
        setup["rods"].append(dict(pin, opening_mm=[0, 20], pitch_min_mm=0.,
                                  hardware=dict(pin["hardware"], pose=translate(0, 20, 0))))
    r = _trial(setup)
    assert r["issues"] == ["no_common_travel_and_web"] and not r["jobs"] and "trial" not in r


@pytest.mark.parametrize("fault", ["omit", "wrong_axis", "duplicate", "oversize", "short", "hash", "denied"])
def test_bad_registration_does_not_produce_a_trial(setup, fault, svc):
    rod = setup["rods"][0]
    if fault == "omit":
        setup["other_openings_mm"] = []
    if fault == "wrong_axis":
        rod["opening_mm"] = (-41, -30.001)
    if fault == "duplicate":
        rod["hardware"] = setup["rods"][1]["hardware"]
    if fault == "oversize":
        rod["diameter_max_mm"] = 5.59
    if fault == "short":
        rod["hardware"]["pose"] = translate(-41, -30, -3)
    if fault == "hash":
        rod["hardware"]["part"]["sha256"] = "0"*64
    if fault == "denied":
        svc.policy.read_allow.clear()
    assert _trial(setup)["error"]["code"] == {"hash": "CHECKS_NOT_PASSED",
                                             "denied": "POLICY_DENIED"}.get(fault, "SPEC_INVALID")
