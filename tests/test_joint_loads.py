import json
import math
from types import SimpleNamespace

import anyio
import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService, Target
from cadmcp.joint_loads import JointLoadPlan, plan_joint_loads
from cadmcp.part_comparison import MassFrame
import retired_entries as retired


def frame(**changes):
    return dict(dict(sha256="a"*64, configuration="A", configurations=["A"], material="Test", database="test",
                     mass_kg=2., volume_mm3=1000000., bodies=[dict(volume_mm3=1000000., area_mm2=60000.)],
                     override_mass=False, center_mm=[0., 0., 0.], solid_center_mm=[0., 0., 0.],
                     inertia_diagonal_kg_m2=[.008, .006, .004]), **changes)


def member():
    return dict(instance="Plate", frame=frame(), referenced_sha256="a"*64, configuration="A",
                assembly_from_part_mm=[[1,0,0,100],[0,1,0,0],[0,0,1,0],[0,0,0,1]])


def data(points=None, **state):
    if points is None:
        points = [(-10,-10,0), (10,-10,0), (10,10,0), (-10,10,0)]
    sites = [dict(plate="Plate", tap="Bed", entry_mm=pt, inward=[0,0,-1], drill_diameter_mm=5,
                  drill_depth_mm=15, clearance_diameter_mm=6.6, web_mm=9.4,
                  seat_depth_mm=8.6, seat_diameter_mm=11) for pt in points]
    joint = dict(basis="trial", prefix="Test", gauge_material="S45C", gauge_density_kg_m3=7850,
                 sites=sites, tap_type="through", thread_depth_mm=15, thread_depth_error_mm=.1,
                 pilot_depth_error_mm=.1, grip_error_mm=.1, tap_entry_loss_mm=1, tap_end_loss_mm=1,
                 major_mm=6, pitch_mm=1, head_diameter_mm=10, head_height_mm=6, radial_allowance_mm=.1,
                 recess_allowance_mm=.1, min_tip_reserve_mm=.5, min_overlap_mm=6,
                 options=[dict(code="M6", length_mm=20, length_error_mm=.2, full_start_mm=1, tip_loss_mm=1)])
    return dict(template=dict(joint=joint, evidence="documented", basis="test"), parts=[],
                states=[dict(dict(case="test", gravity_m_s2=[0,0,0], design_factor=1), **state)])


def run(raw):
    return plan_joint_loads(JointLoadPlan.model_validate(raw))


def test_eccentric_in_plane_shear_and_torsion():
    result = run(data(forces=[dict(at_mm=[10,0,0], force_N=[0,40,0])]))
    row, = result["cases"]
    assert row["moment_Nmm"] == (0,0,400)
    assert row["sites"][1]["force_N"] == pytest.approx((5,15,0))
    assert row["sites"][0]["force_N"] == pytest.approx((5,5,0))
    assert row["envelope"]["transverse_N"] == pytest.approx(math.hypot(5,15))
    assert result["preload"]["evidence"] == "trial" and not result["production_release"]


def test_asymmetric_triangle_and_reversed_opening_direction():
    raw = data([(0,0,0),(40,0,0),(10,20,0)], forces=[dict(at_mm=[10,20,0], force_N=[0,0,30])])
    row, = run(raw)["cases"]
    assert [s["axial_N"] for s in row["sites"]] == pytest.approx([0,0,30])
    assert row["opening_site"] == 2
    for s in raw["template"]["joint"]["sites"]:
        s["inward"] = [0,0,1]
    raw["states"][0]["forces"][0]["at_mm"] = [15,5,0]
    report = run(raw)
    assert report["not_screened"] == ["test"] and "loads" in report["preload"]["missing"]


def test_rotated_part_and_arbitrary_joint_plane():
    raw = data([(0,-10,-10),(0,10,-10),(0,10,10),(0,-10,10)], gravity_m_s2=[5,0,0], design_factor=2)
    for s in raw["template"]["joint"]["sites"]:
        s["inward"] = [-1,0,0]
    p = member()
    p["frame"] = frame(center_mm=[5,0,0], solid_center_mm=[5,0,0])
    p["assembly_from_part_mm"] = [[0,-1,0,1],[1,0,0,0],[0,0,1,0],[0,0,0,1]]
    raw["parts"] = [p]
    report = run(raw)
    assert report["parts"][0]["center_mm"] == (1,5,0)
    case = report["cases"][0]
    assert case["moment_Nmm"] == pytest.approx([0,0,-100])
    assert case["envelope"]["opening_N"] == pytest.approx(7.5)


def test_rotation_with_base_motion_and_spin_bound():
    raw = data(rotation=dict(origin_mm=[0,0,0], axis=[0,0,1], speed_rad_s=3, acceleration_rad_s2=2),
               base_acceleration_m_s2=[.1,0,0], design_factor=2)
    raw["parts"] = [member()]
    report = run(raw)
    c = report["cases"][0]
    assert c["force_N"] == pytest.approx([3.2,-.8,0])
    assert c["moment_Nmm"] == pytest.approx([0,0,-80])
    assert c["spin_bound_Nmm"] == pytest.approx(198.)
    assert c["envelope"]["opening_N"] == pytest.approx(198*math.sqrt(200)/400)
    assert c["force_residual_N"] < 1e-9 and c["moment_residual_Nmm"] < 1e-9


def test_pattern_rejections():
    with pytest.raises(ValueError, match="collinear"):
        run(data([(10,0,0),(20,0,0),(30,0,0)]))
    with pytest.raises(ValueError, match="coplanar"):
        run(data([(0,0,0),(20,0,0),(30,20,0),(20,20,1)]))
    with pytest.raises(ValueError):
        run(data(gravity_m_s2=[0,0,-9.81]))
    raw = data()
    raw["template"]["loads"] = [dict(case="keep", opening_N=1, transverse_N=0)]
    with pytest.raises(ValueError):
        run(raw)


@pytest.mark.parametrize("key,value", [("configuration","other"), ("referenced_sha256","b"*64),
                                        ("instance","Bed"), ("assembly_from_part_mm",[[1,0,0,0],[0,1,0,0],
                                                                                     [0,0,-1,0],[0,0,0,1]])])
def test_reject_mixed_versions_and_transforms(key, value):
    raw = data()
    raw["parts"] = [dict(member(), **{key:value})]
    with pytest.raises(ValidationError):
        run(raw)


@pytest.mark.parametrize("changes", [dict(solid_center_mm=[0,0,.01]), dict(override_mass=True),
                                      dict(inertia_diagonal_kg_m2=[1.,1.,3.]), dict(material=""),
                                      dict(center_mm=[0,float("nan"),0])])
def test_invalid_mass_inputs(changes):
    with pytest.raises(ValidationError):
        MassFrame.model_validate(frame(**changes))


def test_workspace_boundary_and_identity(tmp_path):
    path = tmp_path / "part.SLDPRT"
    path.write_bytes(b"test")
    service = CadService.__new__(CadService)
    service._session = lambda: SimpleNamespace(target_id="sw", work=tmp_path)
    report = frame(sha256=_sha256(path), configurations=["A","B"])
    service.targets = {"sw": Target("sw", SimpleNamespace(measure_mass_frame=lambda *_: report))}
    assert service.measure_mass_frame(path.name,"A")["mass_frame"]["mass_kg"] == 2
    for config in (None, "B"):
        with pytest.raises(CadError):
            service.measure_mass_frame(path.name,config)
    path.write_bytes(b"different")
    with pytest.raises(CadError):
        service.measure_mass_frame(path.name,"A")
    with pytest.raises(CadError):
        service.measure_mass_frame("../outside.SLDPRT","A")


def test_mcp(svc):
    server = retired.init(svc)

    async def check():
        tools = {t.name:t for t in await server.list_tools()}
        assert all(tools[k].annotations.read_only_hint for k in ("cad_plan_joint_loads", "cad_measure_mass_frame"))
        raw = data(couple_Nmm=[0,0,250])
        result = await server.call_tool("cad_plan_joint_loads", {"request": raw})
        assert result.structured_content == json.loads(json.dumps(run(raw)))
    anyio.run(check)
