"""不合理设计的检查：孔相切/重叠（R006）、回转件精确干涉（A007）。规则 error 挡住提交（policy.commit_requires）。"""
from cadmcp.ir import AssemblySpec, PartSpec


def _plate(pitch, d=20):
    return {"name": "PL", "part_no": "PL-1", "title": "座板", "material": "Q235",
            "base": {"type": "extrude", "profile": {"shape": "rect", "width": 120, "height": 80}, "thickness": 20},
            "features": [{"feature": "hole", "name": f"P{i}", "type": "simple", "size": d, "tolerance": "H7",
                          "positions": [[x, 0]]} for i, x in enumerate((-pitch, 0, pitch))]}


def _pin(name, head=26):
    return {"name": name, "part_no": name, "title": "销", "material": "45#",
            "base": {"type": "shaft", "chamfer": 1, "steps": [{"length": 30, "diameter": 20, "tolerance": "k6"},
                                                              {"length": 5, "diameter": head}]}}


def _r006(r):
    return [f for f in r["rules"]["findings"] if f["rule"] == "R006"]


def test_tangent_holes_are_error(svc):
    svc.change_begin("F")
    r = svc.build(PartSpec.model_validate(_plate(20)))  # Φ20 孔距 20：相切，孔间无壁
    assert [f["severity"] for f in _r006(r)] == ["error", "error"]
    assert "相切" in _r006(r)[0]["message"] and not r["rules"]["passed"]
    r = svc.build(PartSpec.model_validate({**_plate(21), "name": "PL2", "part_no": "PL-2"}))  # 壁厚 1 mm：警告
    assert [f["severity"] for f in _r006(r)] == ["warning", "warning"]


def _asm(svc, pitch):
    svc.change_begin("F")
    svc.build(PartSpec.model_validate(_plate(pitch)))
    for i in range(3):
        svc.build(PartSpec.model_validate(_pin(f"PN{i}")))
    return svc.build(AssemblySpec.model_validate({
        "name": "A", "part_no": "A-1", "title": "组件",
        "components": [{"id": "plate", "source": "part:PL"}] + [
            {"id": f"pin{i}", "source": f"part:PN{i}", "place": {"offset": [x, 0, -5]}}
            for i, x in enumerate((-pitch, 0, pitch))]}))


def test_revolve_interference_exact(svc):
    r = _asm(svc, 20)  # 销头 Φ26 中心距 20：真干涉
    a007 = [f for f in r["rules"]["findings"] if f["rule"] == "A007"]
    assert {f["target"] for f in a007} == {"pin0~pin1", "pin1~pin2"}
    assert all(f["severity"] == "error" for f in a007) and not r["rules"]["passed"]
    assert not [f for f in r["rules"]["findings"] if f["rule"] == "A001" and f["target"].startswith("pin")]
    assert svc.interference("A")["count"] >= 2


def test_revolve_clear_drops_aabb_warning(svc):
    """斜向放置：包围盒重叠（x、y 都差 20 < 26），实际中心距 28.3 > 26，不干涉 → 不报 A001/A007。"""
    svc.change_begin("F")
    for i in range(2):
        svc.build(PartSpec.model_validate(_pin(f"PN{i}")))
    r = svc.build(AssemblySpec.model_validate({
        "name": "A", "part_no": "A-1", "title": "组件",
        "components": [{"id": "pin0", "source": "part:PN0"},
                       {"id": "pin1", "source": "part:PN1", "place": {"offset": [20, 20, 0]}}]}))
    assert not [f for f in r["rules"]["findings"] if f["rule"] in ("A001", "A007")]
    assert svc.interference("A")["count"] == 0
