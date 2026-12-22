import base64
import hashlib
import math

import pytest

from cadmcp.detailing import parameter_notes
from cadmcp.gateway import server
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.render_svg import _open_slot_rim
from test_adjuster_relief import invoke, site


def test_choose_adjuster_plate_before_build(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    plan = invoke("cad_plan_workflow", specs=[], activities=["adjuster-plate"])
    assert plan["activities"]["suggested_tools"] == ["cad_design_adjuster_plate", "cad_plan_trial_project"]
    content = str(invoke("cad_get_workflow", topics=plan["topics"]))
    assert "cad_design_adjuster_plate" in content and "revised" in content


@pytest.mark.parametrize("angle,center,length,face,depth,cut", [
    (90, [0, 25.75], 22.5, "top", 2, 12*9.5+18*math.pi),
    (180, [-13.75, 0], 22.5, "bottom", 2, 12*9.5+18*math.pi),
    (0, [2, 0], 60, "top", "through", 40*12),
    (90, [0, 22], 22, "top", 2, 120+36*math.pi-(12*math.pi-3*math.sqrt(27))),
])
def test_cut_volume_excludes_tool_overrun(angle, center, length, face, depth, cut):
    spec = PartSpec(name="Plate", material="Q235", title="Plate", part_no="TEST",
                    base=dict(type="extrude", thickness=5,
                              profile=dict(shape="rect", width=40, height=50, center=[2, 5])),
                    features=[dict(feature="pocket", name="Slot", face=face, depth=depth,
                                   profile=dict(shape="slot", width=12, length=length,
                                                angle=angle, center=center))])
    part = resolve_part(spec)
    assert part.volume_mm3 == pytest.approx(10000-cut*(5 if depth == "through" else depth))
    rim = _open_slot_rim(part, part.pockets[0])
    if center[1] == 25.75:
        assert rim[0] == (-6, 30) and rim[-1] == (6, 30)
        assert min(y for x, y in rim) == pytest.approx(14.5)
    else:
        assert rim is None


def design(site, **kwargs):
    request = dict(relief=site, project="Trial", part_no="TEST-01", title="调节试板",
                   material="45#", surface_treatment="待定")
    return invoke("cad_design_adjuster_plate", request=request, **kwargs)


def test_trial_job_reverses_x_and_rechecks_saved_file(site, tmp_path, svc):
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_shape
    from test_module_board import _write

    shape = _box(-32, 32, -46, 0, 0, 15)
    for x in [-18, 20]:
        shape = _solid(_cut_shape(shape, _cylinder((x, -7, 0), (0, 0, 1), 3.4, -1, 16)))
    site["board"] = _write(tmp_path/"plate.step", shape)
    r = design(site)
    assert r["ok"] and not r["issues"], r
    assert r["stock"]["passed"] and r["rebuilt"]["passed"]
    job, = r["jobs"]
    assert job["drawing"]["title_block"]["designer"] == "AI"
    assert job["part"]["parameters"]["SlotX"] == -1
    notes = job["drawing"]["notes"]
    params = job["part"]["parameters"]
    assert "俯视图槽中心距左端 31 mm。" in parameter_notes(notes, params)
    assert "俯视图槽中心距左端 32.125 mm。" in parameter_notes(notes, dict(params, SlotX=.125))
    assert job["part"]["features"][0]["positions"] == [[-20, 16], [18, 16]]
    assert not any(r[k] for k in ("native_verified", "purchase_authorized", "production_release"))
    path = tmp_path/"copy.step"
    path.write_bytes(base64.b64decode(r["rebuilt"]["step_base64"], validate=True))
    pin = dict(file=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    assert design(site, revised=pin)["revised"]["passed"]
    wrong = design(dict(site, allowance_mm=.15), revised=pin)
    assert wrong["issues"] == ["revised_geometry_mismatch"] and not wrong["jobs"]
    assert "step_base64" not in wrong["rebuilt"] and not wrong["uses"] and not svc.sessions


def test_unmodeled_pocket_blocks_cut(site, tmp_path):
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.step_change import _cut_shape
    from test_module_board import _write

    shape = _cut_shape(_box(-32, 32, -46, 0, 0, 15), _box(-25, -20, -34, -28, 10, 16))
    site["board"] = _write(tmp_path/"extra.step", shape)
    r = design(site)
    assert r["issues"] == ["unrecovered_stock"] and not r["jobs"] and "relief" not in r


def test_bad_source_or_cutter_never_queues(site):
    r = design(dict(site, export_cutter_mm=8))
    assert r["issues"] == ["cutter_too_narrow"] and not r["jobs"] and not r["uses"]
    site["board"]["sha256"] = "0"*64
    assert design(site)["error"]["code"] == "CHECKS_NOT_PASSED"
