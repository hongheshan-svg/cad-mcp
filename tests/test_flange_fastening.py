import asyncio
from hashlib import sha256
import math

import pytest
from pydantic import ValidationError

from cadmcp.flange_fastening import FlangeFastening, KeyGauge, screen_fastening
from cadmcp.learn.flange_fastening import read_sample, socket_check
from test_captive_joint import bodies
from test_design_flange import request


def sample(length=20, ledge=0.):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.key_export import _extrude, _hex, _one

    def at(z):
        return gp_Ax2(gp_Pnt(0, 0, z), gp_Dir(0, 0, 1))
    cap = BRepPrimAPI_MakeCone(at(0), 7.6, 8, .4).Shape()
    for add in (BRepPrimAPI_MakeCylinder(at(.4), 8, 9.6),
                BRepPrimAPI_MakeCylinder(at(10), 5, length-.5),
                BRepPrimAPI_MakeCone(at(10+length-.5), 5, 4.5, .5)):
        cap = BRepAlgoAPI_Fuse(cap, add.Shape()).Shape()
    direction = (0, 0, 1)
    radius = 4.56
    tool = _extrude(_hex((0, 0, -1), direction, (1, 0, 0), radius), direction, 6)
    mouth = BRepPrimAPI_MakeCone(at(-1), radius+math.sqrt(3), 0, 1+radius/math.sqrt(3)).Shape()
    bottom = BRepPrimAPI_MakeCone(at(5), radius+ledge, 0, (radius+ledge)/math.sqrt(3)).Shape()
    for cut in (tool, mouth, bottom):
        cap = BRepAlgoAPI_Cut(cap, cut).Shape()
    return _roundtrip({"Bolt": _one(cap)})[1]


def driver(**changes):
    d = dict(flats_mm=7.8, insertion_mm=4, minimum_straight_mm=3, radial_loss_mm=.02,
             max_side_gap_mm=.1, exposed_mm=9, holder_diameter_mm=24, holder_length_mm=34)
    return KeyGauge(**dict(d, **changes))


def study(plate, insert, samples, **changes):
    q = dict(design=request(plate, insert, export_step=True), basis="synthetic assumptions",
             candidates=[dict(code=code, source=dict(file=code+".step", sha256=sha256(raw).hexdigest()),
                              length_error_mm=.2, full_start_mm=3, tip_loss_mm=1, root_limit_mm=10.4)
                         for code, raw in samples.items()],
             key=driver(), tap_depth_error_mm=.1, tap_entry_loss_mm=1, tap_end_loss_mm=1,
             radial_allowance_mm=.1, recess_allowance_mm=.15, min_tip_reserve_mm=1,
             min_head_cover_mm=.3, min_overlap_mm=8, inspect_code="A")
    return FlangeFastening(**dict(q, **changes))


def test_measure_ledges_and_gauge():
    cap, m = read_sample(sample())
    assert m["floor_ledges"] and m["length_mm"] == 20
    assert m["socket_flats_mm"] == pytest.approx(4.56*math.sqrt(3), abs=1e-5)
    assert not socket_check(driver(), cap, m)["issues"]
    large = socket_check(driver(flats_mm=8), cap, m)
    assert large["overlap_mm3"] > 0 and "key_solid_interference" in large["issues"]
    assert "key_loose" in socket_check(driver(flats_mm=7.5), cap, m)["issues"]
    assert "key_depth" in socket_check(driver(insertion_mm=5.1), cap, m)["issues"]
    with pytest.raises(ValueError, match="ledges"):
        read_sample(sample(ledge=.2))


def test_duplicate_samples_and_allowance():
    with pytest.raises(ValidationError, match="circumscribed"):
        driver(holder_diameter_mm=8)
    with pytest.raises(ValidationError, match="inspected screw"):
        study(b"", b"", {"A": b"a"}, inspect_code=None, holder_study=limits())
    with pytest.raises(ValidationError, match="duplicate screw"):
        study(b"", b"", {"A": b"same", "B": b"same"})
    with pytest.raises(ValidationError, match="recess tolerance"):
        study(b"", b"", {"A": b"a"}, recess_allowance_mm=.01)


def limits(**changes):
    return dict(dict(minimum_diameter_mm=20, maximum_exposed_mm=40, diameter_step_mm=.5,
                     exposure_step_mm=1, extra_gap_mm=.2), **changes)


def test_float_catches_collision_missed_at_midpoint_and_rechecks(bodies):
    plate, pin = bodies[:2]
    raw = sample()
    q = study(plate, pin, dict(A=raw), key=driver(holder_diameter_mm=49.5), holder_study=limits())
    r = screen_fastening(q, plate, pin, lambda ref: raw)
    assert not r["preliminary_codes"]
    for site in r["diagnostic"]["sites"]:
        assert not site["holder_hits_mm3"]
        center, *shifted = site["nominal_samples"]
        assert not center["holder_sweep_mm3"]
        assert all(s["holder_sweep_mm3"] > 0 for s in shifted)
        x, y = site["position_mm"][:2]
        assert shifted[0]["offset_mm"][:2] == pytest.approx([v*.5/math.hypot(x, y) for v in (x, y)])
        assert site["floating"]["issues"] == ["holder_stem"]
    diameter, reach = r["holder_study"]["trials"]
    assert diameter["value_mm"] == 47.5
    assert reach["value_mm"] == 26
    for trial in (diameter, reach):
        assert not trial["issues"] and len(trial["sites"]) == 4
        assert trial["minimum_holder_gap_mm"] >= .2
        assert all(not s["holder_sweep_mm3"] for row in trial["sites"] for s in row["nominal_samples"])
    assert not r["purchase_authorized"] and not r["production_release"]


def test_allowances_are_not_solid_contact_and_limits_are_respected(bodies):
    plate, pin = bodies[:2]
    raw = sample()
    q = study(plate, pin, dict(A=raw), key=driver(holder_diameter_mm=49),
              holder_study=limits(minimum_diameter_mm=48, maximum_exposed_mm=25))
    r = screen_fastening(q, plate, pin, lambda ref: raw)
    assert not r["preliminary_codes"]
    assert all(not s["holder_sweep_mm3"] for row in r["diagnostic"]["sites"] for s in row["nominal_samples"])
    assert all(t["issues"] == ["outside_tool_limits"] and not t["evaluated"]
               for t in r["holder_study"]["trials"])


def test_joint_length_and_holder(bodies):
    plate, pin = bodies[:2]
    samples = dict(A=sample(), B=sample(30))
    q = study(plate, pin, samples, key=driver(holder_diameter_mm=60))
    r = screen_fastening(q, plate, pin, lambda ref: samples[ref.file[0]])
    ok, long = r["candidates"]
    assert "exit_reserve" in long["failures"] and not long["approach_checked"]
    assert ok["stack_clear"] and ok["approach_checked"]
    assert not r["preliminary_codes"]
    assert r["diagnostic"]["solids"] == 7
    for site in r["diagnostic"]["sites"]:
        assert site["holder_hits_mm3"]["Insert"] > 0 and site["smooth_pilot_overlap_mm3"] > 0
        assert not site["unintended_mm3"]


def test_gateway_and_no_purchase(tmp_path, svc, bodies):
    from cadmcp.gateway.server import init

    api = init(svc)
    plate, pin = bodies[:2]
    raw = sample()
    q = study(plate, pin, dict(A=raw), key=driver(flats_mm=8, holder_diameter_mm=49.5),
              holder_study=limits())
    ws = tmp_path/"ws"
    ws.mkdir(exist_ok=True)
    for ref, data in zip((q.design.joint.plate, q.design.joint.insert, q.candidates[0].source), (plate, pin, raw)):
        ref.file = str(ws/ref.file)
        (ws/ref.file).write_bytes(data)

    async def run():
        tool = "cad_screen_flange_fasteners"
        plan = await api.call_tool("cad_plan_workflow", dict(specs=[], activities=["flange-fasteners"]))
        assert tool in plan.structured_content["activities"]["suggested_tools"]
        docs = await api.call_tool("cad_get_workflow", dict(topics=plan.structured_content["topics"]))
        assert tool in str(docs.structured_content)
        args = dict(request=q.model_dump(mode="json"))
        report = (await api.call_tool(tool, args)).structured_content
        assert report["issues"] == ["no_clear_candidate"]
        assert not report["purchase_authorized"] and not report["production_release"]
        assert "key_flats" in report["diagnostic"]["socket_issues"]
        assert len(report["holder_study"]["trials"]) == 2
        for t in report["holder_study"]["trials"]:
            assert "key_solid_interference" in t["issues"] and t["evaluated"]
        (ws/"A.step").write_bytes(b"changed")
        assert "error" in (await api.call_tool(tool, args)).structured_content

    asyncio.run(run())
