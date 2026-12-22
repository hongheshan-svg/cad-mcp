import math

import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.ir import AssemblySpec
from cadmcp.ir.assembly_resolve import (Box, ResolvedRef, SourceInfo, apply, matmul, resolve_assembly,
                                        rotate_xyz, same_frame, translate)
from cadmcp.rotary_layout import RotaryLayout, plan_rotary_layout


def member(name, pose):
    return dict(id=name, source=f"file:{name}.SLDPRT", assembly_from_part_mm=pose)


def request(**changes):
    return dict(dict(basis="fixture", name="Layout", part_no="TEST", title="trial",
                     origin_mm=[10,20,30], axis=[0,0,1], direction=1, stations=4,
                     once=[member("Disk", translate(10,20,30))],
                     first_station=[member("Tray", translate(174,20,30)),
                                    member("Wear", matmul(translate(174,40,12), rotate_xyz(90,0,0)))]), **changes)


def resolved(result):
    def source(key):
        return SourceInfo(key, "part", key, key, None, 1., Box(-1,1,-1,1,-1,1),
                          {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0.,0.,0.), auto=True)})
    return resolve_assembly(AssemblySpec.model_validate(result["assembly"]), source)


def test_mcp_generates_one_disk_and_repeated_oriented_pairs(svc):
    api = init(svc)

    async def call():
        r = await api.call_tool("cad_plan_rotary_layout", {"request": request()})
        return r.structured_content

    result = anyio.run(call)
    assert not result["production_release"] and result["assembly"]["properties"]["Designer"] == "AI"
    model = resolved(result)
    assert sorted(r["qty"] for r in model.bom()) == [1,4,4]
    poses = {i.id: i.transform for i in model.instances}
    assert len(poses) == 9
    assert same_frame(poses["Disk"], translate(10,20,30))
    assert same_frame(poses["Tray_2"], matmul(translate(10,184,30), rotate_xyz(0,0,90)))
    assert same_frame(poses["Wear_2"], matmul(translate(-10,184,12), rotate_xyz(90,0,90)))


def test_negative_turn_oblique_axis_and_gimbal_lock_roundtrip():
    n = 1 / math.sqrt(3)
    req = request(axis=[n,n,n], direction=-1, stations=3, once=[],
                  first_station=[member("A", matmul(translate(11,20,30), rotate_xyz(0,90,0)))])
    model = resolved(plan_rotary_layout(RotaryLayout(**req)))
    a,b,c = [i.transform for i in model.instances]
    assert apply(a, (0,0,0)) == pytest.approx([11,20,30])
    assert apply(b, (0,0,0)) == pytest.approx([10,20,31])
    assert apply(c, (0,0,0)) == pytest.approx([10,21,30])
    assert apply(b, (0,0,1)) == pytest.approx([10,20,32])


@pytest.mark.parametrize("change", [
    dict(axis=[0,0,0]), dict(direction=0), dict(stations=1000),
    dict(first_station=[member("A", translate(10,20,0))]),
    dict(once=[member("tray_1", translate(1,2,3))]),
    dict(once=[dict(member("X", translate(1,2,3)), source="file:../part.SLDPRT")]),
    dict(once=[member("X", [[1,0,0,0],[0,-1,0,0],[0,0,1,0],[0,0,0,1]])]),
])
def test_invalid_layout(change):
    with pytest.raises(ValueError):
        plan_rotary_layout(RotaryLayout(**request(**change)))
