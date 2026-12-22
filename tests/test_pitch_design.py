"""Inverse pitch sizing and continuous plane checks, independent of workshop files."""
from hashlib import sha256
import math
from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway import pitch_design as gateway
from cadmcp.ir.assembly_resolve import identity
from cadmcp.pitch_design import PitchDesign, plane_proof, size_rod
from cadmcp.pitch_link import engaged, pose
from cadmcp.policy import Policy


def design(**patch):
    options = dict(basis="trial", link=dict(file="link.json", sha256="0"*64), travel_deg=(-10, 10),
                   rows_y_mm=[20, -10], increment_mm=1, extension_limit_mm=10, axial_reserve_mm=.5,
                   sleeve_envelope_mm=27, seat_gap_mm=.3, gauge_number="TEST-CHECK", gauge_material="SUS304",
                   bolt=dict(basis="trial", shank_mm=8, head_diameter_mm=13, head_height_mm=8,
                             tool_diameter_mm=10, approach_mm=75))
    return PitchDesign(**(options | patch))


def screw():
    return SimpleNamespace(moving_yz_mm=(-55, 90), fixed_yz_mm=(16, 90), rod_band_mm=(20, 115),
                           engagement_mm=16, end_loss_mm=1, male_nominal_mm=16,
                           link_rod=SimpleNamespace(pose=identity()))


def test_minimum_change_with_both_thread_losses_and_reserve():
    report = size_rod(design(), screw(), (0, 0), (20, 94), (11, 35))
    assert report["required_extension_mm"] == pytest.approx(5.5235435057)
    assert report["extension_mm"] == 6 and not report["issues"]
    assert report["rod_band_mm"] == (20, 121)
    span = report["revised"]["span_range_mm"][1]
    assert 16.5 <= engaged(span, report["revised"]) < 17.5
    assert not report["original"]["covers_engagement"]
    assert report["revised"]["covers_engagement"]
    assert size_rod(design(), screw(), (0, 0), (-10, 94), (11, 35))["extension_mm"] == 0


def test_dead_centre_or_limit_is_not_repaired_by_rounding():
    blocked = size_rod(design(travel_deg=(-45, 45)), screw(), (0, 0), (20, 94), (11, 35))
    assert set(blocked["issues"]) >= {"extension_limit", "dead_centre"}
    assert size_rod(design(extension_limit_mm=5.9), screw(), (0, 0), (20, 94), (11, 35))[
        "issues"] == ["extension_limit"]


@pytest.mark.parametrize("fields", [dict(rows_y_mm=[1, 1]), dict(travel_deg=[10, -10]), dict(increment_mm=0)])
def test_invalid_plan(fields):
    with pytest.raises(ValueError):
        design(**fields)


def test_continuous_plane_bound_encloses_fine_grid():
    origin, pin, anchor = (0, 0), (-55, 90), (20, 94)
    covers = {"sleeve": (True, -36, 14, 13.5), "rod": (False, -123, 8, 8),
              "swivel": (True, -12, 12, 15)}
    args = (origin, pin, anchor, (-10, 10), 58., 116, covers, .3)
    proof = plane_proof(*args)
    assert proof["proven"] and proof["calls"] > 1
    assert plane_proof(*args, budget=1)["reason"] == "budget"
    for i in range(-1000, 1001):
        p = pose(origin, pin, anchor, i/100)
        t = math.radians(p["rod_deg"])
        for moving, left, right, h in covers.values():
            z = p["pin_yz_mm"][1] if moving else anchor[1]
            clearance = 116-z-max(left*math.sin(t), right*math.sin(t))-abs(math.cos(t))*h
            assert clearance >= proof["lower_bound_mm"] > .3


def test_end_clearance_does_not_exclude_interior_clash():
    # Pin reaches its apex at zero, both ends lower.
    result = plane_proof((0, 0), (0, 10), (30, 10), (-45, 45), 20, 10.5,
                         {"eye": (True, -1, 1, 1)}, .1)
    assert not result["proven"] and result["angle_deg"] == 0


def test_analytic_rod_extension_step_and_bore_preservation():
    pytest.importorskip("OCP")
    from cadmcp.learn.pitch_design import rod_trial
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_solids
    from cadmcp.learn.step_pair import _common

    def shaft(a, b):
        return _cylinder((0, 0, 90), (0, 1, 0), 8, a, b)

    bore = _cylinder((0, 16, 90), (1, 0, 0), 3, -12, 12)
    rod, = _cut_solids(shaft(-102, 24), bore)
    saved, data, check = rod_trial(screw(), rod, 6)
    assert _common(saved, bore) == 0
    assert check["sha256"] == sha256(data).hexdigest()
    assert check["readback"] and check["length_mm"] == pytest.approx(132)
    assert check["volume_delta_mm3"] == pytest.approx(384*math.pi)
    tube, = _cut_solids(shaft(-102, 24), _cylinder((0, 0, 90), (0, 1, 0), 1, -104, 25))
    with pytest.raises(ValueError, match="non-solid"):
        rod_trial(screw(), tube, 6)


def test_overlay_retry_requires_two_independent_positive_volumes(monkeypatch):
    from cadmcp.learn import pitch_link

    shapes = dict(link_rod=object(), sleeve=object())
    monkeypatch.setattr(pitch_link, "_mounted", lambda *args, **kwargs: object())
    for pair in ((0., 0.), (1., 2.), (1., 1.)):
        values = iter(pair)
        monkeypatch.setattr(pitch_link, "_common", lambda *args: next(values))
        if pair == (1., 1.):
            assert pitch_link._recover_overlay(screw(), shapes, shapes, 50)["local_mm3"] == 1.
        else:
            with pytest.raises(ValueError):
                pitch_link._recover_overlay(screw(), shapes, shapes, 50)


def test_coupon_compares_two_local_material_patches(svc):
    pytest.importorskip("OCP")
    from cadmcp.ir import PartSpec
    from cadmcp.ir.resolve import resolve_part
    from cadmcp.learn.counterbore_plate import _build
    from cadmcp.learn.pitch_design import coupon_check
    from cadmcp.learn.step_pair import _write_step

    holes = [dict(anchor_xy_mm=[x, 20], grip_mm=5.5, head_bore_mm=14,
                  recess_mm=8.5, clearance_bore_mm=8.4) for x in (-25, 25)]
    data = dict(rows=[dict(file="trial.step", mount=dict(shift_mm=[0, 4, 4], rows=holes))],
                anchor_bounds_mm=[[-35, 6, -43], [35, 26, -13]])
    queue = gateway._gauge(svc, design(), data, "0"*64)
    spec = PartSpec.model_validate(queue["steps"][0]["spec"])
    part = resolve_part(spec)
    original = _write_step(_build(part))
    q = SimpleNamespace(anchor=SimpleNamespace(pose=[[1,0,0,0], [0,-1,0,16], [0,0,-1,-13], [0,0,0,1]]))
    files = {}
    report = coupon_check(q, original, part, 3., files.__setitem__)
    assert len(report["patches"]) == 2 and not report["full_part_equivalence"]
    assert sha256(files["gauge.step"]).hexdigest() == report["sha256"]
    spec.parameters["SeatDepth"] = 7.
    with pytest.raises(ValueError, match="shoulders"):
        coupon_check(q, original, resolve_part(spec), 3., files.__setitem__)
    holes[0]["grip_mm"] = 5.
    with pytest.raises(CadError, match="asymmetric"):
        gateway._gauge(svc, design(), data, "0"*64)


def test_incomplete_review_never_builds_coupon():
    assert gateway._gauge(None, design(), {"rows": [{"issues": ["extension_limit"]}]}, "0"*64) is None


def test_duplicate_input_or_modified_step_cannot_publish(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    policy = Policy(tmp_path/"workspace", tmp_path/"hold", read_allow=[tmp_path])
    service = SimpleNamespace(policy=policy)
    raw = b'{"x":1,"x":2}'
    file = tmp_path/"request.json"
    file.write_bytes(raw)
    digest = sha256(raw).hexdigest()
    with pytest.raises(CadError, match="duplicate"):
        gateway.plan(service, str(file), digest)

    def changed(service, file, digest, emit):
        emit("trial.step", b"initial")
        next(policy.workspace_root.glob(".pitch-*/trial.step")).write_bytes(b"replaced")
        return dict(rows=[]), None

    monkeypatch.setattr(gateway, "_run", changed)
    monkeypatch.setattr(gateway, "_inputs", lambda *args: None)
    with pytest.raises(CadError, match="changed"):
        gateway.plan(service, str(file), digest)
    assert not list(policy.workspace_root.iterdir())
