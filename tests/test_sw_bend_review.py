import copy
import json
import math
from types import SimpleNamespace as Obj

import pytest

pytest.importorskip("OCP")

from cadmcp.adapters.solidworks.bend_review import prepare_bend_review, verify_bend_review
from cadmcp.adapters.solidworks.executor import OpFailed
from cadmcp.adapters.solidworks.review_run import compile_stages
from cadmcp.bend_guide import trial_bend_guide
from test_bend_guide import guide, scene


@pytest.fixture(scope="module")
def trial():
    q = guide()
    result = trial_bend_guide(q, scene()[0])
    plan = prepare_bend_review(q, result)
    return q, result, plan


def test_bound_stages_and_signed_entry(trial):
    q, r, plan = trial
    stages, names = compile_stages(json.loads(json.dumps(plan, allow_nan=False)))
    part, sheet = stages
    assert not plan["executed"] and not plan["production_release"]
    assert plan["difference"]["same_solid"] and plan["source"]["passed"] and plan["replay"]["passed"]
    assert part[5].args["angle"] == q.angle_deg
    assert part[2].args["properties"]["CADMCP_ARC_SHA256"] == r["trial"]["arc"]["sha256"]
    assert sheet[2].args["model"] == sheet[3].args["model"] == names[0]
    assert sheet[-1].args["expected_bend"] == sheet[-3].args
    assert sheet[1].args["properties"]["DesignedBy"] == "AI"
    sector = r["trial"]["sector"]
    t = math.radians(q.angle_deg)
    assert sector["drive_from_exit_mm"] == r["trial"]["drive_from_outlet_mm"]
    assert sector["drive_from_entry_mm"][2] == pytest.approx([0, -math.sin(t), math.cos(t),
                                                               q.tangent_mm[2]-q.radius_mm*math.sin(t)])
    assert plan["spec_sha256"] != prepare_bend_review(guide(revision="changed"), r)["spec_sha256"]


def test_failed_trial_different_step_or_opposite_direction(trial):
    q, r, _ = trial
    for report in (dict(reason="no_joint_clearance_and_bearing_bound"), copy.deepcopy(r)):
        if "trial" in report:
            report["trial"]["arc"]["sha256"] = "a"*64
        assert not prepare_bend_review(q, report)["operations"]
    changed = prepare_bend_review(guide(angle_deg=54), r)
    assert not changed["operations"] and not changed["source"]["passed"]


@pytest.mark.parametrize("fault", ["source", "proof", "dimension", "evidence"])
def test_cross_binding(trial, fault):
    plan = json.loads(json.dumps(trial[2]))
    sheet = plan["drawing"]["operations"]
    if fault == "source":
        sheet[3]["args"]["model"] = "Other.SLDPRT"
    elif fault == "proof":
        sheet[-1]["args"]["expected_bend"]["scale"] = 3
    elif fault == "dimension":
        sheet[5]["args"]["value"] += 2
    else:
        plan["difference"]["same_solid"] = False
    with pytest.raises(ValueError, match="binding mismatch"):
        compile_stages(plan)


@pytest.mark.parametrize("fault", ["ok", "source", "role", "projection", "scale", "detached", "override",
                                  "renamed", "value", "extra", "note", "missing"])
def test_reopen_reenumerates_views_and_dimension_ids(tmp_path, trial, fault):
    proof = trial[2]["drawing"]["operations"][-3]["args"]
    doc = tmp_path/("wrong.SLDPRT" if fault == "source" else proof["model"])
    bindings = {}
    views = []
    for role, (x, y) in proof["centers"].items():
        rows = []
        v = Obj(Name=role+"1", ReferencedDocument=Obj(GetPathName=lambda: str(doc)),
                Angle=math.pi if fault == "role" else 0, ScaleDecimal=2 if fault == "scale" else proof["scale"],
                GetOrientationName=lambda k=role: "*"+k.title(),
                GetOutline=lambda x=x, y=y: [(x-7)/1000, (y-7)/1000, (x+7)/1000, (y+7)/1000], rows=rows)
        views.append(v)
        for target in proof["targets"]:
            if target["view"] == role:
                key = target["ref"]+"@"+v.Name
                bindings[target["ref"]] = dict(role=role, view=v.Name, id=key)
                rows.append(dict(kind="linear", associative=fault != "detached", nominal=fault != "override",
                                 name=("new" if fault == "renamed" else "")+key+"@doc",
                                 value_mm=target["value"]+int(fault == "value")))
        if fault == "extra":
            rows.append(rows[0].copy())
    views[0].GetNextView = lambda: None if fault == "missing" else views[1]
    views[1].GetNextView = lambda: None
    model = Obj(GetCurrentSheet=lambda: Obj(GetProperties2=lambda: [0]*4+[int(fault != "projection")]+[0]*3),
                GetFirstView=lambda: Obj(GetNextView=lambda: views[0]))
    ex = Obj(model=model, out_dir=tmp_path, readback={"overall_dimension_bindings": bindings},
             _native_view_dimensions=lambda v: list(v.rows),
             drawing_technical_notes=lambda: [dict(page=1, text="\n".join(proof["expected_notes"])+
                                                  ("!" if fault == "note" else ""))])
    if fault == "ok":
        assert verify_bend_review(ex, **proof)["verified"] == 3
    else:
        with pytest.raises((OpFailed, ValueError)):
            verify_bend_review(ex, **proof)


def test_write_does_not_contaminate_json_or_leave_log_levels_changed(capfd):
    from OCP.Message import Message
    from cadmcp.learn.step_pair import _write_step

    def levels():
        return [p.GetTraceLevel() for p in Message.DefaultMessenger_s().Printers()]
    original = levels()
    assert _write_step(scene()[0]).startswith(b"ISO-10303-21")
    assert "Statistics on Transfer" not in capfd.readouterr().out
    assert levels() == original
