"""Multi-face fitting sweeps and independent local passage checks."""
import asyncio

import pytest

from cadmcp.ir.assembly_resolve import rotate_xyz, translate
from cadmcp.port_order import PortOrder, _gap
from test_guide_travel import box
from test_module_board import _write
from test_port_seat import pair

pytest.importorskip("OCP")


def _run(q):
    from cadmcp.gateway import server
    return asyncio.run(server.mcp.call_tool("cad_plan_port_order", {"request": q})).structured_content


def test_cross_axis_registration_and_intersecting_drills(tmp_path, monkeypatch, svc):
    part, _ = pair(tmp_path, monkeypatch, svc)
    pose = rotate_xyz(0, 90, 0)
    pose[0][3] = 10.
    ports = dict(top=part, right=dict(part, outward="+X", center_mm=[10, 0, 0], host_pose=pose, fitting_pose=pose))
    check = dict(host_port="top", first=dict(anchor="top", low_mm=[-2.2, -2.2, -7], high_mm=[2.2, 2.2, -1]),
                 second=dict(anchor="right", low_mm=[3, -1, -7], high_mm=[5, 1, -1]),
                 required_web_mm=1., error_mm=.1)
    q = dict(ports=ports, basis="two local cavities", clearance_mm=.25, relative_error_mm=.1,
             passages=dict(web=check), offsets_mm=dict(shift=dict(top=[0, 0, 0], right=[-1.5, 0, 0])))
    report = _run(q)
    assert report["ok"], report
    current = report["current"]
    assert current["fitting_status"] == "separated" and current["checked"] == 1
    assert current["passages"]["web"]["gap_mm"] == pytest.approx(1.25)
    assert current["passages"]["web"]["status"] == "separated"
    changed = report["trials"]["shift"]
    assert changed["passages"]["web"]["overlap_mm3"] > 0
    assert "passage_review" in changed["issues"] and changed["status"] == "hold"
    assert not report["production_release"] and not report["motion_authorized"]
    with pytest.raises(ValueError):
        PortOrder(**dict(q, offsets_mm=dict(bad=dict(top=[0, 0, 0]))))
    with pytest.raises(ValueError):
        PortOrder(**dict(q, passages=dict(web=dict(check, host_port="missing"))))
    check["first"]["low_mm"][2] = -20
    assert not _run(q)["ok"]


def test_fixed_pair_overlap_survives_good_fitting_order(tmp_path, monkeypatch, svc):
    port, _ = pair(tmp_path, monkeypatch, svc)
    f = _write(tmp_path/"fixed.step", box(-1., -1., 0., 2., 2., 2.))
    fixed = dict(base=dict(part=f, pose=translate(20, 0, 10)), screw=dict(part=f, pose=translate(21, 0, 10)))
    q = dict(ports=dict(tip=port), fixed=fixed, basis="cross checks", clearance_mm=.1, relative_error_mm=0.,
             offsets_mm=dict(blocked=dict(tip=[0, 0, 0], base=[0, 0, 0], screw=[-21, 0, 0])))
    r = _run(q)
    assert r["ok"], r
    row = r["current"]
    assert row["order"] == ["tip"] and row["checked"] == 2
    assert row["issues"] == ["fixed_contacts_or_overlap"]
    assert row["fixed_pairs"][0]["overlap_mm3"] == pytest.approx(4.)
    assert r["trials"]["blocked"]["unresolved_fixed"] == [["tip", "screw"]]
    assert not r["trials"]["blocked"]["order"]
    fixed["base"]["part"] = dict(f, sha256="0"*64)
    assert not _run(q)["ok"]


def test_order_cycle_and_strict_guard(tmp_path, monkeypatch, svc):
    port, _ = pair(tmp_path, monkeypatch, svc)
    other = dict(port, center_mm=[8.5, 0, 0], host_pose=translate(8.5, 0, 0), fitting_pose=translate(8.5, 0, 0))
    r = _run(dict(ports=dict(a=port, b=other), basis="edge", relative_error_mm=.25, clearance_mm=.25,
                  offsets_mm=dict(wide=dict(a=[0, 0, 0], b=[1, 0, 0]))))
    assert r["current"]["cycle"] and r["current"]["fitting_status"] == "unresolved"
    assert r["trials"]["wide"]["fitting_status"] == "separated"


def test_inserted_tip_not_treated_as_the_full_elbow():
    p = dict(axis=0, sign=-1, steps=[(-5, 2), (1, 10)])
    fixed = dict(faces=[([1., 4., 0.], [3., 5., 1.])])
    assert _gap(p, (0, 0, 0), fixed, (0, 0, 0)) == pytest.approx(2)
    assert _gap(p, (0, 0, 0), fixed, (-2, 0, 0)) == 0.
