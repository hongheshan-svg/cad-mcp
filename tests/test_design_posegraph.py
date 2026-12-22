"""整机布置与位姿求解。预期值由几何关系独立推出，不调用被测公式。"""
import math
import random

import pytest
from pydantic import ValidationError

from cadmcp.design.layout import Layout
from cadmcp.design.model import Concept
from cadmcp.design.posegraph import placement_of, solve
from cadmcp.errors import CadError

SRC = dict(origin="assumed", basis="测试")


def frame(origin=(0, 0, 0), z=(0, 0, 1), x=(1, 0, 0)):
    y = (z[1] * x[2] - z[2] * x[1], z[2] * x[0] - z[0] * x[2], z[0] * x[1] - z[1] * x[0])
    return [[x[i], y[i], z[i], origin[i]] for i in range(3)] + [[0, 0, 0, 1]]


def port(origin=(0, 0, 0), z=(0, 0, 1), x=(1, 0, 0), dof="fixed", moves=None):
    return dict(matrix=frame(origin, z, x), dof=dof, moves_with=moves)


UP, DOWN = (0, 0, 1), (0, 0, -1)
FRAMES = {"Push.base": port(z=DOWN), "Push.rod_end": port((0, 0, 226), moves="rod"),
          "Frame.base_face": port(z=DOWN, dof="planar"), "Frame.top_face": port((0, 0, 84))}
MOTIONS = {"Push": {"rod": dict(axis=[0, 0, 1], travel_mm=50, states={"retract": 0, "extend": 1},
                                default="retract")}}
STATES = [dict(id="home"), dict(id="out", set={"Push": "extend"})]


def concept(names, pairs=()):
    return Concept.model_validate(dict(
        instances=[dict(id=n, template="module/x", serves=[dict(process="p", function="f")], reason="r")
                   for n in names],
        interfaces=[dict(a=a, b=b, description="d") for a, b in pairs]))


def mate(a, b, offset=(0, 0), clock=0, **kw):
    return dict(SRC, a=a, b=b, offset_mm=None if offset is None else list(offset), clock_deg=clock, **kw)


def layout(mates=(), ground="Push.base", **kw):
    g = dict(SRC, port=ground, origin_mm=[0, 0, 0], rotate_deg=[0, 0, 0])
    return Layout.model_validate(dict(assembly=dict(name="m", part_no="M-1", title="整机"), ground=g,
                                      mates=list(mates), **kw))


PAIR = ("Push.rod_end", "Frame.base_face")
TWO = concept(["Push", "Frame"], [PAIR])
PRODUCT = dict(SRC, id="box", file="F1", bbox_mm=[0, 60, 0, 40, 0, 20],
               datums=[dict(SRC, id="D1", origin_mm=[30, 20, 0], normal=[0, 0, -1], x_dir=[1, 0, 0])])


def near(m, origin=None, x=None, z=None, tol=1e-7):
    for col, want in ((3, origin), (0, x), (2, z)):
        if want is not None:
            assert [m[i][col] for i in range(3)] == pytest.approx(list(want), abs=tol)


def codes(result, level="error"):
    return sorted({f["code"] for f in result["findings"] if f["level"] == level})


def test_stack_states_and_product():
    plan = layout([mate(*PAIR)], states=STATES, products=[PRODUCT],
                  placements=[dict(SRC, station="S1", product="box", datum="D1", on="Frame.top_face")])
    result = solve(plan, TWO, FRAMES, MOTIONS)
    assert not codes(result)
    for state, lift in (("home", 0), ("out", 50)):
        poses = result["poses"][state]
        near(poses["Push"], (0, 0, 0), (1, 0, 0), UP)
        near(poses["Frame"], (0, 0, 226 + lift), (1, 0, 0), UP)
        near(poses["box@S1"], (-30, -20, 310 + lift), (1, 0, 0), UP)
    assert [(r["child"], r["parent"]) for r in result["tree"]] == [("Push", "W"), ("Frame", "Push"),
                                                                   ("box@S1", "Frame")]
    assert set(solve(layout([mate(*PAIR)]), TWO, FRAMES, MOTIONS)["poses"]) == {"home"}


def test_offset_clock_gap_and_reversed_order():
    result = solve(layout([mate(*PAIR, offset=(10, 5), clock=90, gap_mm=2)]), TWO, FRAMES, MOTIONS)
    # a 端接口系与 W 同向：平移 (10,5,2)；底面接口翻转后绕 +Z 转 90°，实例 X→+Y，Z 仍向上
    near(result["poses"]["home"]["Frame"], (10, 5, 228), (0, 1, 0), UP)
    # a、b 反写：offset 改在 Frame 底面接口系里量（Z 向下，Y = -W.Y）
    result = solve(layout([mate(*reversed(PAIR), offset=(10, 5), clock=0)]), TWO, FRAMES, MOTIONS)
    near(result["poses"]["home"]["Frame"], (-10, 5, 226), (1, 0, 0), UP)


def chain_case():
    frames = {**FRAMES, "Frame.side": port((40, 0, 30), (1, 0, 0), (0, 1, 0)),
              "Arm.root": port((0, 0, 0), (-1, 0, 0), (0, 1, 0)), "Arm.tip": port((100, 0, 0), (1, 0, 0), (0, 1, 0)),
              "Head.back": port((0, 0, 0), (-1, 0, 0), (0, 1, 0))}
    pairs = [PAIR, ("Frame.side", "Arm.root"), ("Arm.tip", "Head.back")]
    return frames, pairs, concept(["Push", "Frame", "Arm", "Head"], pairs)


def test_chain_independent_of_order():
    frames, pairs, con = chain_case()
    mates = [mate(*p) for p in pairs]
    result = solve(layout(mates), con, frames, MOTIONS)
    assert not codes(result)
    # root/back 与 side/tip 的 X 同为 +Y、法向相反，配对后 Y 轴相反 → 绕各自 X 翻转 180°，实例姿态不变
    near(result["poses"]["home"]["Arm"], (40, 0, 256), (1, 0, 0), UP)
    near(result["poses"]["home"]["Head"], (140, 0, 256), (1, 0, 0), UP)
    again = solve(layout(mates[::-1]), concept(["Head", "Arm", "Frame", "Push"], pairs[::-1]), frames, MOTIONS)
    assert again["poses"] == result["poses"] and again["tree"] == result["tree"]


def absolute(z, instance="Frame", rotate=(0, 0, 0)):
    return dict(SRC, instance=instance, origin_mm=[0, 0, z], rotate_deg=list(rotate))


def test_absolute_loop_consistent_and_off():
    result = solve(layout([mate(*PAIR)], absolute=[absolute(226)]), TWO, FRAMES, MOTIONS)
    assert not codes(result) and result["poses"]
    assert codes(result, "warning") == ["pose_absolute", "pose_redundant"]
    result = solve(layout([mate(*PAIR)], absolute=[absolute(226.5)]), TWO, FRAMES, MOTIONS)
    assert codes(result) == ["pose_loop_inconsistent"] and result["poses"] == {}
    [row] = [f for f in result["findings"] if f["code"] == "pose_loop_inconsistent"]
    assert "残差 0.5 mm" in row["message"] and "absolute:Frame" in row["fix"]
    assert "ground:Push.base" in row["message"] and row["gate"] == "concept"


def test_only_failing_state_dropped():
    result = solve(layout([mate(*PAIR)], absolute=[absolute(226)], states=STATES), TWO, FRAMES, MOTIONS)
    assert list(result["poses"]) == ["home"]
    [row] = [f for f in result["findings"] if f["level"] == "error"]
    assert "（状态：out）" in row["message"]


def test_mate_cycle_tolerance():
    frames = {"A.base": port(z=DOWN), "A.r": port((0, 0, 10)), "A.t": port((50, 0, 10)),
              "B.l": port(z=DOWN), "B.r": port((50, 0, 0), z=DOWN)}
    pairs = [("A.r", "B.l"), ("A.t", "B.r")]
    con = concept(["A", "B"], pairs)
    for gap, errors in ((0, []), (0.0005, []), (0.5, ["pose_loop_inconsistent"])):
        result = solve(layout([mate(*pairs[0]), mate(*pairs[1], gap_mm=gap)], ground="A.base"), con, frames, {})
        assert codes(result) == errors


def test_underconstrained_overconstrained_unanchored():
    result = solve(layout([mate(*PAIR, offset=None, clock=None)]), TWO, FRAMES, MOTIONS)
    assert codes(result) == ["pose_unanchored", "pose_underconstrained"] and result["poses"] == {}
    assert any("dx、dy、clock" in f["message"] for f in result["findings"])
    result = solve(layout([mate(*PAIR, clock=None)]), TWO, FRAMES, MOTIONS)
    assert any(f["message"].endswith("缺自由度：clock") for f in result["findings"])
    fixed = {**FRAMES, "Frame.base_face": port(z=DOWN)}
    assert not codes(solve(layout([mate(*PAIR, offset=None, clock=None)]), TWO, fixed, MOTIONS))
    assert codes(solve(layout([mate(*PAIR, offset=(1, 0))]), TWO, fixed, MOTIONS)) == [
        "pose_overconstrained", "pose_unanchored"]
    result = solve(layout(), concept(["Push", "Frame"]), FRAMES, MOTIONS)
    assert codes(result) == ["pose_unanchored"] and result["poses"] == {}


def test_reference_errors():
    other = concept(["Push", "Frame"])
    assert "pose_mate_not_interface" in codes(solve(layout([mate(*PAIR)]), other, FRAMES, MOTIONS))
    assert "pose_unknown_port" in codes(solve(layout([mate(*PAIR)]), TWO, {"Push.base": FRAMES["Push.base"]}, {}))
    assert "pose_unknown_motion" in codes(solve(layout([mate(*PAIR)]), TWO, FRAMES, {}))
    bad = [dict(id="s", set={"Push": "nowhere"})]
    result = solve(layout([mate(*PAIR)], states=bad), TWO, FRAMES, MOTIONS)
    assert codes(result) == ["pose_unknown_state"] and result["poses"] == {}


@pytest.mark.parametrize("bad", [
    dict(products=[PRODUCT, PRODUCT]),
    dict(products=[dict(PRODUCT, datums=[dict(PRODUCT["datums"][0], x_dir=[0, 0, 1])])]),
    dict(products=[dict(PRODUCT, datums=[dict(PRODUCT["datums"][0], normal=[0, 0, 0])])]),
    dict(products=[dict(PRODUCT, bbox_mm=[0, 0, 0, 1, 0, 1])]),
    dict(placements=[dict(SRC, station="S1", product="box", datum="D1", on="Frame.top_face")]),
    dict(states=[dict(id=f"s{i}") for i in range(17)]),
    dict(keepouts=[dict(SRC, id="k", frame="box@S9", box_mm=[0, 1, 0, 1, 0, 1])]),
    dict(absolute=[dict(absolute(0), origin_mm=[0, 0, float("nan")])]),
    dict(absolute=[dict(absolute(0), origin="client")]),
    dict(mates=[mate(*PAIR), mate(*reversed(PAIR))]),
])
def test_model_rejects(bad):
    with pytest.raises(ValidationError):
        layout(**bad)


# ---------------- 独立矩阵运算 ----------------
def mul(a, b):
    return [[sum(x * y for x, y in zip(row, col)) for col in zip(*b)] for row in a]


def rodrigues(axis, angle, origin=(0, 0, 0)):
    n = math.hypot(*axis)
    k = [v / n for v in axis]
    cross = [[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]]
    c, s = math.cos(angle), math.sin(angle)
    return [[c * (i == j) + s * cross[i][j] + (1 - c) * k[i] * k[j] for j in range(3)] + [origin[i]]
            for i in range(3)] + [[0, 0, 0, 1]]


def column(m, j):
    return [m[i][j] for i in range(3)]


def random_frame(rng):
    return rodrigues([rng.uniform(-1, 1) for _ in range(3)], rng.uniform(-math.pi, math.pi),
                     [rng.uniform(-500, 500) for _ in range(3)])


def test_random_chains_satisfy_joint_geometry():
    rng = random.Random(20261222)
    for _ in range(200):
        names = ["A", "B", "C", "D"]
        pairs = [(f"{p}.out", f"{c}.inp") for p, c in zip(names, names[1:])]
        frames = {r: dict(matrix=random_frame(rng), dof="planar", moves_with=None)
                  for r in ["A.base", *(e for p in pairs for e in p)]}
        rows = [mate(*p, offset=(rng.uniform(-50, 50), rng.uniform(-50, 50)), clock=rng.uniform(-180, 180),
                     gap_mm=rng.uniform(0, 5)) for p in pairs]
        result = solve(layout(rows, ground="A.base"), concept(names, pairs), frames, {})
        assert not codes(result)
        poses = result["poses"]["home"]
        # 接地：A.base 的世界坐标系原点在 W 原点、法向朝下、X 同 W.X
        base = mul(poses["A"], frames["A.base"]["matrix"])
        near(base, (0, 0, 0), (1, 0, 0), DOWN, tol=1e-6)
        for row in rows:
            pa = mul(poses[row["a"].split(".")[0]], frames[row["a"]]["matrix"])
            pb = mul(poses[row["b"].split(".")[0]], frames[row["b"]]["matrix"])
            x, y, z, o = (column(pa, j) for j in range(4))
            (dx, dy), c = row["offset_mm"], math.radians(row["clock_deg"])
            near(pb, [o[i] + dx * x[i] + dy * y[i] + row["gap_mm"] * z[i] for i in range(3)],
                 [math.cos(c) * x[i] + math.sin(c) * y[i] for i in range(3)], [-v for v in z], tol=1e-6)


def test_placement_round_trip():
    rng = random.Random(7)
    poses = [random_frame(rng) for _ in range(300)]
    for ry in (math.pi / 2, -math.pi / 2):
        for rz in (0.0, 0.3, math.pi / 2, -2.5):
            for rx in (0.0, 1.1, math.pi):
                m = mul(rodrigues((0, 0, 1), rz), mul(rodrigues((0, 1, 0), ry), rodrigues((1, 0, 0), rx)))
                m[0][3], m[1][3], m[2][3] = 12.5, -3.0, 700.0
                poses.append(m)
    for m in poses:
        out = placement_of(m)
        rx, ry, rz = map(math.radians, out["rotate"])
        back = mul(rodrigues((0, 0, 1), rz), mul(rodrigues((0, 1, 0), ry), rodrigues((1, 0, 0), rx)))
        for i in range(3):
            assert back[i][:3] == pytest.approx(m[i][:3], abs=1e-6)
            assert out["offset"][i] == pytest.approx(m[i][3], abs=1e-9)


def test_placement_self_check_rejects_non_rigid():
    with pytest.raises(CadError):
        placement_of([[2, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])


def test_ry90_through_solver():
    frames = {**FRAMES, "Push.rod_end": port((0, 0, 226), (1, 0, 0), (0, 0, -1))}
    result = solve(layout([mate(*PAIR)]), TWO, frames, MOTIONS)
    pose = result["poses"]["home"]["Frame"]
    # 立面朝 +X、X 轴朝下：Frame 绕 Y 转 90°
    near(pose, (0, 0, 226), (0, 0, -1), (1, 0, 0))
    assert placement_of(pose)["rotate"] == pytest.approx([0, 90, 0], abs=1e-5)
