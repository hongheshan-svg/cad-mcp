import pytest

from cadmcp.gateway import server
from cadmcp.ir.assembly_resolve import translate
from test_adjuster_relief import invoke


@pytest.fixture
def pair(tmp_path, svc, monkeypatch):
    pytest.importorskip("OCP")
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.socket_head import socket_head
    from cadmcp.learn.step_access import _cylinder
    from test_module_board import _write
    from test_recessed_slots import _make, _cut

    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    sites = [(20, 18), (56, 42)]
    screw = socket_head(3, 14, 6, 3, head_chamfer=.2, tip_chamfer=.25, key_width=2.5,
                        key_depth=1.4, key_point=.5)
    backing = _box(0, 80, 0, 65, 0, 12)
    for x, y in sites:
        backing = _cut(backing, _cylinder((x, y, 0), (0, 0, 1), 1.25, -1., 13.))
    return dict(plate=dict(part=_write(tmp_path/"slots.step", _make()), pose=translate(0, 0, 0)),
                receiver=dict(part=_write(tmp_path/"support.step", backing), pose=translate(0, 0, -12)),
                screw=_write(tmp_path/"screw.step", screw), basis="synthetic mounting", thread="M3",
                sites=[dict(slot_mm=p, screw_axis_mm=p) for p in sites], direction_xy=(1, 0),
                target_mm=(-5, 5), rod_max_mm=3., head_max_mm=6., head_height_max_mm=3.,
                width_loss_mm=0., pitch_loss_mm=0., depth_loss_mm=0., position_error_mm=(0., 0.),
                radial_clearance_mm=0., face_reserve_mm=0.)


def check(q):
    return invoke("cad_check_recessed_slot_travel", request=q)


def test_two_layers_and_receiver_match(pair, svc):
    r = check(pair)
    assert r["ok"] and not r["issues"], r
    assert r["travel"]["interval_mm"] == [-5.5, 5.5]
    assert r["screw_direction_z"] == -1 and r["receiver"]["pilot_count"] == 2
    assert r["receiver"]["nominal_contact_mm2"] > 0
    assert all(p["nominal_reach_mm"] == 7 and p["straight_reach_mm"] == 6.75 for p in r["placements"])
    assert not r["motion_authorized"] and not r["production_release"] and not svc.sessions


def test_head_controls_before_shank_when_clearance_consumed(pair):
    r = check(dict(pair, head_max_mm=7.8, target_mm=(-5.2, 5.2)))
    assert r["travel"]["interval_mm"] == [-5.1, 5.1]
    assert r["travel"]["upper_slots"] == ["head1", "head2"]
    assert r["issues"] == ["insufficient_travel"]


def test_drawing_claims_and_missing_receiver_are_not_verified(pair):
    r = check(dict(pair, receiver=None, plate_depth_notes_mm={"tap": 16, "drill": 20, "recess": 5},
                   head_height_max_mm=4.9, depth_loss_mm=.2))
    assert set(r["issues"]) == {"unverified_receiver", "drawing_depth_exceeds_stock", "insufficient_head_depth"}
    assert r["depth_conflicts_mm"] == {"tap": 16, "drill": 20} and not r["effective_thread_verified"]


@pytest.mark.parametrize("fault", ["moved", "absent", "size", "incomplete", "tolerance", "digest"])
def test_disallow_registration_gaps(pair, fault):
    if fault == "moved":
        pair["receiver"]["pose"] = translate(.01, 0, -12)
    if fault == "absent":
        pair["receiver"]["pose"] = translate(0, 0, -13)
    if fault == "size":
        pair["thread"] = "M4"
    if fault == "incomplete":
        pair["sites"].pop()
    if fault == "tolerance":
        pair["rod_max_mm"] = 2.99
    if fault == "digest":
        pair["plate"]["part"]["sha256"] = "0"*64
    code = "CHECKS_NOT_PASSED" if fault == "digest" else "SPEC_INVALID"
    assert check(pair)["error"]["code"] == code


@pytest.mark.parametrize("activity,tool", [("slot-inset", "cad_trial_slot_inset"),
                                           ("recessed-travel", "cad_check_recessed_slot_travel")])
def test_routes_for_new_studies(svc, monkeypatch, activity, tool):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=[activity])
    assert tool in plan["activities"]["suggested_tools"]
    assert tool in str(invoke("cad_get_workflow", topics=plan["topics"]))
