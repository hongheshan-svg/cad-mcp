"""方案阶段的对照检查：工艺量与机构能力、验收项、节拍关键路径、扳手空间、同时动作的互斥。"""
import pytest

from cadmcp.design import check, confirm, machine
from cadmcp.design.expand import expand_instance
from cadmcp.design.machine_check import check_machine
from cadmcp.design.model import Concept, Requirements, Stations
from cadmcp.ir.assembly_resolve import identity

CYL = dict(stroke_mm=50, thrust_N=100, pressure_MPa=0.5, load_rate=0.5, install_height_mm=200,
           side_load_N=0, needs_guide=False, speed_mm_s=100)


def q(value, unit):
    return dict(value=value, unit=unit, origin="assumed", basis="测试")


def requirements(quantities=None, acceptance=(), takt=30, after=()):
    def process(ident, needs, prior):
        return dict(id=ident, action="推", after=prior, input_state="前", output_state="后", functions=["push"],
                    anchors=["F1#P1"], quantities=needs)

    return Requirements.model_validate(dict(
        processes=[process("P1", quantities or {}, []), process("P2", {}, list(after))], takt=q(takt, "s"),
        acceptance=list(acceptance)))


def concept(covers=(), values=CYL):
    def instance(ident, process, rows):
        return dict(id=ident, template="module/pneumatic-push", reason="测试",
                    serves=[dict(process=process, function="push", covers=rows)],
                    inputs={k: dict(value=v, origin="assumed", basis="测试") for k, v in values.items()})

    return Concept.model_validate(dict(instances=[instance("A", "P1", list(covers)), instance("B", "P2", [])]))


def expanded(model):
    return {item.id: expand_instance(item) for item in model.instances}


def codes(findings):
    return {f["code"]: f for f in findings}


def labels(findings):
    return [f["message"] for f in findings if f["code"] == "not_checked"]


def covered(req, model):
    out = check.Findings()
    check._covers(out, req, model, expanded(model))
    return codes(out)


def cover(capability, quantity=None, acceptance=None):
    return dict(capability=capability, quantity=quantity, acceptance=acceptance)


def test_force_and_stroke_against_capability():
    req = requirements({"force": q(120, "N"), "stroke": q(40, "mm")})
    good = concept([cover("selected.cyl.available_N", "force"), cover("input.stroke_mm", "stroke")])
    found = covered(req, good)
    assert "capability_declared" in found and "capability_unresolved" not in found
    assert "P2" in found["capability_unchecked"]["message"]
    weak = concept([cover("input.thrust_N", "force"), cover("input.stroke_mm", "stroke")])
    found = covered(req, weak)
    assert found["capability_insufficient"]["level"] == "error" and "P1.force" in found["capability_insufficient"]["message"]


@pytest.mark.parametrize("quantity,capability,words", [
    (q(12, "kg"), "input.thrust_N", "单位不符"),
    (q(40, "mm"), "selected.cyl.stroke", "单位不符或未声明"),
    (q(40, "mm"), "derived.nothing", "缺数据"),
    (q(40, "mm"), None, "没有机构声明承担")])
def test_unit_or_data_gaps_stay_unresolved(quantity, capability, words):
    model = concept([cover(capability, "need")] if capability else [])
    found = covered(requirements({"need": quantity}), model)
    assert words in found["capability_unresolved"]["message"]
    assert "capability_declared" not in found and "capability_insufficient" not in found
    assert confirm.classify(found["capability_unresolved"]) == "confirm"


def test_exact_conversion_and_bad_reference():
    model = concept([cover("input.thrust_N", "force")])
    assert "capability_declared" in covered(requirements({"force": q(0.1, "kN")}), model)
    assert "cover_invalid" in covered(requirements({"other": q(1, "N")}), model)


def test_acceptance():
    rows = [dict(id="A1", criterion="推力不小于 150 N", limit=q(150, "N"), op=">="),
            dict(id="A2", criterion="不卡滞"), dict(id="A3", criterion="超行程不大于 0 mm", limit=q(0, "mm"), op="<=")]
    req = requirements(acceptance=rows)
    found = covered(req, concept([cover("selected.cyl.available_N", acceptance="A1")]))
    assert "A2" in found["acceptance_unchecked"]["message"] and "A1" not in found["acceptance_unchecked"]["message"]
    assert "A3" in found["acceptance_unresolved"]["message"]
    bad = concept([cover("input.thrust_N", acceptance="A1"), cover("derived.overtravel", acceptance="A3")])
    found = covered(req, bad)
    assert found["acceptance_not_met"]["level"] == "error"
    with pytest.raises(ValueError):
        requirements(acceptance=[dict(id="A1", criterion="x", op=">=")])


def takt(rows, model=None, req=None, **times):
    station = [dict(id=i, time=q(t, "s"), **({} if after is None else {"parallel": dict(after=after, basis="不同部位")}))
               for i, t, after in rows]
    stations = Stations.model_validate(dict(stations=[dict(id="S1", processes=station)], **times))
    out = check.Findings()
    req = req or requirements(takt=25)
    model = model or concept()
    together = check._takt(out, req, stations, model, expanded(model), set())
    return codes(out), together


TIMES = dict(transfer=q(3, "s"), buffer=q(0, "s"))


def test_takt_serial_unless_declared():
    found, together = takt([("P1", 15, None), ("P2", 12, None)], **TIMES)
    assert "takt_exceeded" in found and "takt_parallel" not in found and not together
    found, together = takt([("P1", 15, None), ("P2", 12, [])], **TIMES)
    assert "takt_exceeded" not in found and "串行 27 s" in found["takt_parallel"]["message"]
    assert together == {frozenset({"A", "B"})}


def test_parallel_declaration_cannot_override_prerequisite_or_shared_mechanism():
    found, _ = takt([("P1", 15, None), ("P2", 12, [])], req=requirements(takt=25, after=["P1"]), **TIMES)
    assert "takt_exceeded" in found
    one = concept()
    one.instances[0].serves.append(one.instances[1].serves[0])
    del one.instances[1]
    found, _ = takt([("P1", 15, None), ("P2", 12, [])], model=one, **TIMES)
    assert "takt_exceeded" in found
    found, _ = takt([("P1", 15, ["P2"]), ("P2", 1, None)], **TIMES)
    assert "parallel_invalid" in found


def test_missing_transfer_and_buffer_are_pending_not_zero():
    found, _ = takt([("P1", 5, None), ("P2", 5, None)])
    assert found["takt_time_missing"]["level"] == "pending" and "转运" in found["takt_time_missing"]["message"]
    assert "缓冲" in found["takt_time_missing"]["message"]
    found, _ = takt([("P1", 15, None), ("P2", 8, None)], transfer=q(3, "s"))
    assert "takt_exceeded" in found and "缓冲" in found["takt_time_missing"]["message"]
    found, _ = takt([("P1", 5, None), ("P2", 5, None)], **TIMES)
    assert "takt_time_missing" not in found


def test_socket_heads_are_recognised():
    model = concept()
    one = expanded(model)["A"]
    sources = {c["id"]: c["source"] for c in one["assembly"]["components"]}
    heads = [leaf for leaf in machine._socket_heads(one["leaves"], one["parts"], sources) if "tool" in leaf]
    assert len(heads) == sum("[" in leaf["path"] for leaf in one["leaves"]) > 0
    # 底板的立柱螺钉从下面拧（扳手朝 -Z），安装板上的朝 +Z
    signs = {(leaf["path"].split("/")[0], leaf["tool"]["sign"]) for leaf in heads if "/Post" in leaf["path"]}
    assert signs == {("base", -1), ("plate", 1)}


def machine_with(gap):
    """一个板件带 M8 沉头螺钉，正上方 gap mm 处另有一件。"""
    def leaf(path, box, **kw):
        return dict(path=path, bbox=box, matrix=identity(), solid_is_box=False, moves_with=None, **kw)

    head = leaf("plate/Fix[1]", [-6.5, 6.5, -6.5, 6.5, 2, 10], tool=dict(axis=2, sign=1, size="M8"))
    plate = leaf("plate", [-30, 30, -30, 30, 0, 10])
    above = leaf("lid", [-30, 30, -30, 30, 10 + gap, 20 + gap])
    data = dict(A=dict(leaves=[plate, head, above], motions={}, action_points={}))
    findings, report = check_machine(dict(states=[dict(id="home", set={})]), dict(home=dict(A=identity())), data, {})
    return codes(findings), labels(findings), report


def test_hex_key_space_along_screw_axis():
    found, rest, report = machine_with(30)  # M8 → s=6，短臂 38 mm
    blocked = found["tool_space_blocked"]
    assert blocked["level"] == "pending" and "A/lid" in blocked["message"] and "未决" in blocked["message"]
    assert [r["b"] for r in report if r["check"] == "tool_space"] == ["A/lid"]
    found, rest, _ = machine_with(40)
    assert "tool_space_blocked" not in found
    assert any("扳手回转" in text for text in rest)  # 只查了直段，其余仍列为未查


def moving(offset):
    """两个机构各有一个沿 X 走 100 mm 的滑块，B 在 X 向偏 offset。"""
    def data():
        return dict(leaves=[dict(path="slide", bbox=[0, 10, 0, 10, 0, 10], matrix=identity(), solid_is_box=True,
                                 moves_with="x")], action_points={},
                    motions=dict(x=dict(axis=[1, 0, 0], travel_mm=100, states=dict(a=0, b=1), default="a")))

    instances = dict(A=data(), B=data())
    motions = {k: v["motions"] for k, v in instances.items()}
    widened, added, pairs = machine._strokes(motions, {"home": {}}, ["home"])
    far = identity()
    far[0][3] = offset
    poses = {s.id: dict(A=identity(), B=far) for s in added}
    out, report = check.Findings(), []
    machine._check_concurrent(out, report, {frozenset({"A", "B"})}, pairs, poses,
                              {s.id: dict(s.set) for s in added}, widened, instances)
    return codes(out), report


def test_concurrent_mechanisms_with_overlapping_sweeps_are_unresolved():
    found, report = moving(50)
    assert found["motion_overlap"]["level"] == "pending" and report[0]["grade"] == "E1"
    found, report = moving(200)
    assert not found and report[0]["grade"] == "E0"
