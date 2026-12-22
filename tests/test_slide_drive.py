import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.rail_translation import RailTranslation
from cadmcp.slide_drive import SlideDrive, plan_slide_drive
from test_joint_loads import member


def state(case="free", **changes):
    return dict(case=case, acceleration_x_m_s2=0, drag_x_N=0, external=[], couple_Nmm=[0, 0, 0]) | changes


def request(**changes):
    leaf = member()
    frame = leaf.pop("frame")
    leaf["assembly_from_part_mm"][2][3] = 3
    moving = dict(basis="test", moving_instances=["Plate"], occurrences=[leaf], frames=[frame],
                  moving_from_assembly_mm=[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
    return dict(basis="synthetic", moving=moving, gravity_m_s2=[-10, 0, 0],
                states=[state(), state("press", external=[dict(at_mm=[0, 5, 10], force_N=[10, 0, 0])])],
                difference_from="free", y_mm=[-10, 10], z_mm=[-10, 10], offset_error_mm=0,
                compare_yz_mm=[[0, 0]]) | changes


def solve(**kw):
    return plan_slide_drive(SlideDrive(**request(**kw)))


def test_mcp_absolute_and_increment_have_different_minima(svc):
    api = init(svc)

    async def run():
        return (await api.call_tool("cad_plan_slide_drive", {"request": request()})).structured_content

    r = anyio.run(run)
    assert r["status"] == "trial_only" and not r["production_release"] and not r["load_verified"]
    absolute, delta = r["absolute"], r["increment"]
    a, b = absolute["comparisons"][0]["cases"]
    assert a["drive_x_N"] == 20 and b["drive_x_N"] == 10
    assert a["on_rail_Nmm"] == [0, -60, 0] and b["on_rail_Nmm"] == [0, 40, -50]
    assert absolute["minimum"]["yz_mm"] == pytest.approx([-5/3, 2/3])
    assert absolute["minimum"]["peak_abs_Nmm"] == pytest.approx([0, 140/3, 100/3])
    assert delta["minimum"]["yz_mm"] == [5, 10] and delta["minimum"]["peak_abs_Nmm"] == [0, 0, 0]
    assert delta["minimum"]["cases"][0]["drive_x_N"] == -10


def test_missing_mass_permits_only_increment_and_no_fake_totals():
    raw = request()
    raw["moving"]["frames"] = []
    r = plan_slide_drive(SlideDrive(**raw))
    assert r["status"] == "hold" and r["absolute"] is None and "mass_review" in r["pending"]
    assert r["increment"] == solve()["increment"]
    raw["difference_from"] = None
    assert plan_slide_drive(SlideDrive(**raw))["increment"] is None


def test_cross_check_forward_balance_with_inertia_friction_and_transverse_load():
    s = state(acceleration_x_m_s2=2, drag_x_N=-3, couple_Nmm=[2, 5, 9],
              external=[dict(at_mm=[-3, 25, 7], force_N=[5, 11, -8])])
    gravity = [-10, 0, -1]
    r = solve(states=[s], gravity_m_s2=gravity, difference_from=None, compare_yz_mm=[[4, -7]], offset_error_mm=.5)
    case, = r["absolute"]["comparisons"][0]["cases"]
    assert case["drive_x_N"] == 22 and case["on_rail_N"] == [3, 11, -10]
    forward = RailTranslation(**r["moving"]["translation_inputs"], basis="check", gravity_m_s2=gravity,
                              position_error_mm=0, drive_at_mm=[0, 4, -7],
                              states=[{k: v for k, v in s.items() if k != "drag_x_N"} |
                                      dict(drive_x_N=22, design_factor=1)])
    action, = forward.resolve()[0].actions
    assert case["on_rail_Nmm"] == list(action.couple_Nmm)
    mx, my, mz = map(abs, action.couple_Nmm)
    assert case["abs_bound_Nmm"] == [mx, my+11, mz+11]
    assert r["absolute"]["minimum"]["peak_abs_Nmm"][0] == mx


def test_exact_boundary_constant_moment_and_error_envelope():
    r = solve(offset_error_mm=.5, y_mm=[6, 8], z_mm=[10, 10])
    best = r["increment"]["minimum"]
    assert best["yz_mm"] == [6, 10] and best["peak_abs_Nmm"] == [0, 5, 15]
    zero = solve(gravity_m_s2=[0, 0, 0], states=[state(couple_Nmm=[1, -2, 3])], difference_from=None)
    assert zero["absolute"]["about_y"] == dict(interval_mm=[-10, 10], min_peak_Nmm=2)
    assert zero["absolute"]["minimum"]["peak_abs_Nmm"] == [1, 2, 3]


@pytest.mark.parametrize("changes", [
    dict(states=[state(), state("FREE")]), dict(difference_from="absent"),
    dict(states=[state(), state("accelerating", acceleration_x_m_s2=1)]),
    dict(offset_error_mm=-.5), dict(y_mm=[2, 1]), dict(z_mm=[0, float("nan")]),
])
def test_invalid_ranges_or_inconsistent_comparison(changes):
    with pytest.raises(ValueError):
        solve(**changes)


def test_drive_face_uses_mounted_yz_and_checks_edge_and_backing():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.slide_contact import assess_contact
    from cadmcp.slide_drive import DriveContact

    study = SlideDrive(**request(offset_error_mm=.5, compare_yz_mm=[[0, 3], [39.5, 3]]))
    result = plan_slide_drive(study)
    source = dict(native="Plate.SLDPRT", configuration="A", native_sha256="a"*64,
                  step="Plate.step", sha256="b"*64)
    box = BRepPrimAPI_MakeBox(gp_Pnt(-50, -50, -50), 100, 100, 100).Shape()

    def probe(depth=20, instance="Plate"):
        contact = DriveContact(instance=instance, export=source, diameter_mm=20, backing_mm=depth)
        return assess_contact(study, contact, result, box)

    report = probe()
    assert report["face_x_mm"] == 150 and not report["installation_verified"]
    good, bad = report["increment"]["comparisons"]
    assert good["backed"] and good["edge_margin_mm"] == pytest.approx(40-2**-.5)
    assert not bad["backed"] and bad["edge_margin_mm"] < 0
    assert not probe(101)["absolute"]["comparisons"][0]["backed"]
    with pytest.raises(ValueError, match="moving occurrence"):
        probe(instance="Missing")
    study.moving.frames[0].volume_mm3 += 50
    with pytest.raises(ValueError, match="measured solid"):
        probe()
