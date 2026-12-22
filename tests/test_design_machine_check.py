"""整机包络检查。夹具手写，预期值按几何独立算出。"""
import json
import math
import random

from cadmcp.design.machine_check import check_machine

PRODUCT = "P@ST1"


def T(x=0.0, y=0.0, z=0.0, rz=0.0):
    c, s = math.cos(math.radians(rz)), math.sin(math.radians(rz))
    return [[c, -s, 0, x], [s, c, 0, y], [0, 0, 1, z], [0, 0, 0, 1]]


def leaf(path, box, matrix=None, solid=True, moves=None):
    return {"path": path, "bbox": list(box), "matrix": matrix or T(), "solid_is_box": solid, "moves_with": moves}


def inst(*leaves, motions=None, points=None):
    return {"leaves": list(leaves), "motions": motions or {}, "action_points": points or {}}


def block(x, y, z, **kw):
    return leaf("b", (0, x, 0, y, 0, z), **kw)


def codes(findings, code):
    return [f for f in findings if f["code"] == code]


def pairs(report, check="pair"):
    return {(r["a"], r["b"]): r for r in report if r["check"] == check}


def run(instances, poses=None, layout=None, products=None, **kw):
    if poses is None:
        poses = {"s0": {name: T() for name in instances}}
    return check_machine(layout or {}, poses, instances, products or {}, **kw)


# ---------------- 参考数据：Push 固定件 + Frame ----------------
def fixture():
    post = (-12.5, 12.5, -12.5, 12.5)
    push = inst(
        leaf("base", (-135, 135, -90, 90, 0, 15)),
        leaf("post1", (*post, 15, 200), T(-65, 40), solid=False),
        leaf("post2", (*post, 15, 200), T(65, -40), solid=False),
        leaf("plate", (-85, 85, -40, 40, 200, 212)),
        leaf("cylinder", (-23.5, 23.5, -23.5, 23.5, 52, 248), solid=False))
    frame = inst(
        leaf("bottom", (-90, 90, -60, 60, 0, 12)),
        *(leaf(f"col{i}", (*post, 12, 72), T(x, y), solid=False)
          for i, (x, y) in enumerate(((-65, -40), (65, -40), (-65, 40), (65, 40)))),
        leaf("top", (-90, 90, -60, 60, 72, 84)))
    return {"Push": push, "Frame": frame}


def test_reference_fixture():
    findings, report = run(fixture(), {"s0": {"Push": T(), "Frame": T(z=226)}})
    rows = pairs(report)
    assert len(rows) == 30
    assert sum(r["grade"] == "E0" for r in rows.values()) == 29
    bad = [r for r in rows.values() if r["grade"] != "E0"]
    assert [(r["a"], r["b"], r["grade"], r["overlap_mm"]) for r in bad] == [
        ("Frame/bottom", "Push/cylinder", "E1", [47.0, 47.0, 12.0])]
    assert rows["Frame/bottom", "Push/plate"]["gap_mm"] == 14.0
    assert not codes(findings, "solid_interference")
    [f] = codes(findings, "envelope_unresolved")
    assert f["level"] == "pending" and "未决，不能判定干涉或不干涉" in f["message"]
    [summary] = codes(findings, "envelope_summary")
    assert summary["message"].startswith("包络级：分离 29 对，未决 1 对，实体干涉 0 对；实体级未检查")


def test_reference_lift_sweep():
    findings, report = run(fixture(), {"s0": {"Push": T(), "Frame": T(z=226)},
                                       "s1": {"Push": T(), "Frame": T(z=276)}})
    swept = pairs(report, "sweep")
    assert [k for k, r in swept.items() if r["grade"] != "E0"] == [("Frame/bottom", "Push/cylinder")]
    assert not codes(findings, "sweep_unresolved")  # 端点状态已经报过
    assert "分离 29 对，未决 1 对" in codes(findings, "envelope_summary")[0]["message"]


def product_case(**extra):
    instances = {"Table": inst(leaf("top", (-100, 100, -100, 100, -10, 0)))}
    layout = {"placements": [{"station": "ST1", "product": "P"}], **extra}
    poses = {"s0": {"Table": T(), PRODUCT: T()}}
    return run(instances, poses, layout, {"P": {"bbox": [-30, 30, -20, 20, 0, 20]}})


def test_keepout_above_product_and_access():
    findings, report = product_case(
        keepouts=[{"id": "K1", "frame": PRODUCT, "box_mm": [-30, 30, -20, 20, 120, 220]}],
        access=[{"station": "ST1", "product": "P", "direction": "+Z", "travel_mm": 100}])
    assert pairs(report, "keepout")["禁区:K1", "Table/top"]["grade"] == "E0"
    row = pairs(report, "access")[PRODUCT, "Table/top"]
    assert (row["grade"], row["method"]) == ("E0", "exempt_support")
    assert not [f for f in findings if f["code"].startswith(("access_", "keepout_"))]
    assert any("夹爪" in f["message"] for f in codes(findings, "not_checked"))


def test_dragging_on_support_is_contact():
    findings, report = product_case(access=[{"station": "ST1", "product": "P", "direction": "+X", "travel_mm": 100}])
    assert pairs(report, "access")[PRODUCT, "Table/top"]["method"] == "sweep_contact"
    assert codes(findings, "access_contact")


def test_access_into_support_is_blocked():
    findings, _ = product_case(access=[{"station": "ST1", "product": "P", "direction": [0, 0, -1], "travel_mm": 5}])
    [f] = codes(findings, "access_unresolved")  # 产品不声明实心长方体，只能 E1
    assert f["level"] == "pending"


def test_keepout_intrusion_follows_states():
    instances = {"A": inst(block(10, 10, 10))}
    layout = {"keepouts": [{"id": "K", "frame": "W", "box_mm": [5, 20, 0, 10, 0, 10], "states": ["s1"]}]}
    findings, report = run(instances, {"s0": {"A": T()}, "s1": {"A": T()}}, layout)
    [f] = codes(findings, "keepout_intrusion")
    assert f["level"] == "error" and "状态：s1" in f["message"]
    assert pairs(report, "keepout")["禁区:K", "A/b"]["state"] == ["s1"]


def test_grades_and_contact():
    a, b = block(10, 10, 10), block(10, 10, 10)
    poses = {"s0": {"A": T(), "B": T(x=10)}}
    findings, report = run({"A": inst(a), "B": inst(b)}, poses)
    assert pairs(report)["A/b", "B/b"]["grade"] == "E0"  # 贴合
    findings, report = run({"A": inst(a), "B": inst(b)}, {"s0": {"A": T(), "B": T(x=8)}})
    assert pairs(report)["A/b", "B/b"]["grade"] == "S1"
    assert codes(findings, "solid_interference")[0]["level"] == "error"
    # 两件一起转 45°，仍是相对轴向对齐
    both = {"s0": {"A": T(rz=45), "B": T(8 * math.cos(math.pi / 4), 8 * math.sin(math.pi / 4), rz=45)}}
    assert pairs(run({"A": inst(a), "B": inst(b)}, both)[1])["A/b", "B/b"]["grade"] == "S1"


def test_rotated_boxes():
    instances = {"A": inst(leaf("b", (-50, 50, -5, 5, 0, 10))), "B": inst(leaf("b", (-5, 5, -5, 5, 0, 10)))}
    # 45° 长条的法向是 (-1,1)/√2；B 中心 (20,-20) 到长条轴线 28.3 > 5 + 7.07
    _, report = run(instances, {"s0": {"A": T(rz=45), "B": T(20, -20)}})
    row = pairs(report)["A/b", "B/b"]
    assert (row["grade"], row["method"]) == ("E0", "obb_sat")
    findings, report = run(instances, {"s0": {"A": T(rz=45), "B": T(20, 20)}})
    assert pairs(report)["A/b", "B/b"]["grade"] == "E1"  # 实心长方体但未轴向对齐
    assert not codes(findings, "solid_interference")


def test_thin_part_passing_through():
    instances = {"Blade": inst(block(1, 50, 50)), "Wall": inst(block(0.5, 50, 50))}
    poses = {"s0": {"Blade": T(), "Wall": T(x=100)}, "s1": {"Blade": T(x=300), "Wall": T(x=100)}}
    findings, report = run(instances, poses)
    assert all(r["grade"] == "E0" for r in pairs(report).values())
    [f] = codes(findings, "sweep_interference")
    assert f["level"] == "error" and "s0→s1" in f["message"]
    assert "实体干涉 1 对" in codes(findings, "envelope_summary")[0]["message"]


def test_motion_is_computed_from_states():
    motions = {"slide": {"axis": "X", "travel_mm": 300, "states": {"out": 1.0, "in": 0.0}, "default": "in"}}
    instances = {"Blade": inst(block(1, 50, 50, moves="slide"), motions=motions), "Wall": inst(block(2, 50, 50))}
    poses = {s: {"Blade": T(), "Wall": T(x=100)} for s in ("in", "out")}
    findings, _ = run(instances, poses, {"states": [{"id": "in"}, {"id": "out", "set": {"Blade": "out"}}]})
    assert codes(findings, "sweep_interference")
    findings, _ = run(instances, poses, {"states": [{"id": "in"}, {"id": "out", "set": {"Blade": "bad"}}]})
    assert codes(findings, "state_invalid")
    assert "没有查完" in codes(findings, "envelope_summary")[0]["message"]


def test_oblique_and_unsynchronized_are_not_checked():
    instances = {"A": inst(block(10, 10, 10)), "B": inst(block(10, 10, 10))}
    findings, _ = run(instances, {"s0": {"A": T(), "B": T(x=100)}, "s1": {"A": T(x=50, y=50), "B": T(x=100)}})
    assert "斜向" in codes(findings, "sweep_not_checked")[0]["message"]
    findings, report = run(instances, {"s0": {"A": T(), "B": T(x=100)}, "s1": {"A": T(x=100), "B": T()}})
    assert "不同步" in codes(findings, "sweep_not_checked")[0]["message"]
    assert not any("无干涉" in f["message"] + f["fix"] for f in findings)
    assert "无干涉" not in json.dumps(report, ensure_ascii=False)


def test_follower_moves_as_one_group():
    instances = {"A": inst(block(10, 10, 10)), "B": inst(block(10, 10, 10)), "C": inst(block(10, 10, 10))}
    poses = {"s0": {"A": T(), "B": T(z=10), "C": T(x=50)}, "s1": {"A": T(x=100), "B": T(100, 0, 10), "C": T(x=50)}}
    _findings, report = run(instances, poses)
    assert ("A/b", "B/b") not in pairs(report, "sweep")
    assert {k for k, r in pairs(report, "sweep").items() if r["grade"] == "S1"} == {("A/b", "C/b")}


def test_target_and_flow():
    instances = {"Press": inst(block(10, 10, 10), points={"tip": {"matrix": [[1, 0, 0, 0], [0, -1, 0, 0],
                                                                           [0, 0, -1, 50], [0, 0, 0, 1]]}})}
    target = {"id": "t", "action": "Press.tip", "product": "P", "station": "ST1", "point_mm": [0, 0, 20],
              "direction": "+Z", "tolerance_mm": 0.5, "state": "s0"}
    layout = {"placements": [{"station": "ST1", "product": "P"}, {"station": "ST2", "product": "P"}],
              "targets": [target], "flow": {"direction": "+X"}}
    poses = {"s0": {"Press": T(z=-30), PRODUCT: T(), "P@ST2": T(x=500)}}
    products = {"P": {"bbox": [0, 10, 0, 10, 100, 120]}}
    findings, _ = run(instances, poses, layout, products)
    assert not [f for f in findings if f["code"].startswith(("target_", "flow_"))]
    target["point_mm"], target["direction"] = [0, 0, 21], "-Z"
    layout["flow"]["direction"] = "-X"
    findings, _ = run(instances, poses, layout, products)
    assert {f["code"] for f in findings} >= {"target_offset", "target_direction", "flow_order"}
    del layout["flow"]
    assert codes(run(instances, poses, layout, products)[0], "flow_missing")


def test_missing_pose_is_reported():
    findings, _ = run({"A": inst(block(1, 1, 1)), "B": inst(block(1, 1, 1))}, {"s0": {"A": T()}})
    assert codes(findings, "pose_missing")
    assert "分离 0 对" in codes(findings, "envelope_summary")[0]["message"]
    assert "另有 1 对没有查完" in codes(findings, "envelope_summary")[0]["message"]


def test_pair_limit_is_announced():
    instances = {f"I{i}": inst(block(10, 10, 10)) for i in range(5)}
    findings, report = run(instances, max_pairs=3)
    assert "7 对没有查完" in codes(findings, "pairs_truncated")[0]["message"]
    assert report[0]["unchecked"] == 7 and report[0]["interfering"] == 3 and report[0]["separated"] == 0


def _inside(m, box, p, depth):
    """世界点 p 是否在盒内且离表面超过 depth。"""
    d = [p[i] - m[i][3] for i in range(3)]
    local = [sum(m[i][k] * d[i] for i in range(3)) for k in range(3)]
    return all(box[2 * k] + depth < local[k] < box[2 * k + 1] - depth for k in range(3))


def _rotation(rng):
    def axis(n, a):
        i, j = [(1, 2), (2, 0), (0, 1)][n]
        m = T()
        m[i][i] = m[j][j] = math.cos(a)
        m[i][j], m[j][i] = -math.sin(a), math.sin(a)
        return m

    def mul(a, b):
        return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]

    m = mul(axis(2, rng.uniform(0, 6.3)), mul(axis(1, rng.uniform(0, 6.3)), axis(0, rng.uniform(0, 6.3))))
    for i in range(3):
        m[i][3] = rng.uniform(-12, 12)
    return m


def test_random_separation_has_no_counterexample():
    rng = random.Random(20261222)
    separated = overlapping = 0
    for _ in range(250):
        boxes, matrices = [], []
        for _ in range(2):
            size = [rng.uniform(1, 25) for _ in range(3)]
            boxes.append([v for s in size for v in (-s / 2, s / 2)])
            matrices.append(_rotation(rng))
        _, report = run({n: inst(leaf("b", box)) for n, box in zip("AB", boxes)},
                        {"s0": dict(zip("AB", matrices))})
        if pairs(report)["A/b", "B/b"]["grade"] != "E0":
            overlapping += 1
            continue
        separated += 1
        m, box = matrices[0], boxes[0]
        for _ in range(600):
            q = [rng.uniform(box[2 * k], box[2 * k + 1]) for k in range(3)]
            p = [sum(m[i][k] * q[k] for k in range(3)) + m[i][3] for i in range(3)]
            assert not _inside(matrices[1], boxes[1], p, 0.01)
    assert separated > 50 and overlapping > 50


def test_no_adapter_import():
    import subprocess
    import sys
    code = "import sys,cadmcp.design.machine_check;print([m for m in sys.modules if m.startswith('cadmcp.adapters')])"
    assert subprocess.check_output([sys.executable, "-c", code], text=True).strip() == "[]"


def test_keepout_crossed_mid_motion():
    instances = {"A": inst(block(1, 10, 10))}
    zone = {"id": "K", "frame": "W", "box_mm": [100, 101, 0, 10, 0, 10]}
    poses = {"s0": {"A": T()}, "s1": {"A": T(x=300)}}
    findings, _ = run(instances, poses, {"keepouts": [zone]})
    assert codes(findings, "sweep_interference")[0]["level"] == "error"
    findings, _ = run(instances, poses, {"keepouts": [{**zone, "states": ["s0"]}]})
    assert codes(findings, "sweep_unresolved")[0]["level"] == "pending"
