"""从两件的真实面里找出贴合的平面和同轴的孔，排成配合方案（与 CAD 无关）。

面用零件坐标、mm：
  {"kind": "plane", "normal": 外法向, "box": (x0, y0, z0, x1, y1, z1)}
  {"kind": "cylinder", "axis": 方向, "point": 轴上一点, "radius": r, "inner": 是否内孔, "box": ...}（只收整圈圆柱面）
rows 是 assembly_resolve.plane_mate_rows 的结果，同时给出两件的相对位姿：
目标坐标[axis] = ±本件坐标[own] + distance_mm。
"""
from __future__ import annotations

from typing import Any

POSITION_TOL = 1e-3  # mm，两面重合、两轴同轴
DIRECTION_TOL = 1e-6
MIN_OVERLAP = 0.5  # mm，贴合面在两个方向上至少重叠这么宽
MAX_HOLE_GAP = 3.0  # mm，孔口倒角会让两个孔壁隔开一段


def _along(vector) -> tuple[int, int] | None:
    """平行于坐标轴的方向 → (轴号, 正负)；斜的返回 None。"""
    axis = max(range(3), key=lambda i: abs(vector[i]))
    if any(abs(vector[i]) > DIRECTION_TOL for i in range(3) if i != axis):
        return None
    return axis, 1 if vector[axis] > 0 else -1


def _in_target(face: dict[str, Any], rows) -> dict[str, Any]:
    """把本件的面换到目标件坐标。"""
    def turn(v):
        return [(1 if r["aligned"] else -1) * v[r["own"]] for r in rows]

    def move(p):
        return [v + r["distance_mm"] for v, r in zip(turn(p), rows)]

    a, b = move(face["box"][:3]), move(face["box"][3:])
    out = {**face, "box": [*map(min, a, b), *map(max, a, b)]}
    for key, change in (("normal", turn), ("axis", turn), ("point", move)):
        if key in face:
            out[key] = change(face[key])
    return out


def _overlap(a, b, axis: int) -> float:
    return min(a[axis + 3], b[axis + 3]) - max(a[axis], b[axis])


def _touching_planes(target_faces, own_faces) -> dict[int, tuple[int, int]]:
    """每个轴向上重叠面积最大的一对贴合面：{轴: (目标件面序号, 本件面序号)}。"""
    best: dict[int, tuple[float, int, int]] = {}
    for i, a in enumerate(target_faces):
        if a["kind"] != "plane" or (side := _along(a["normal"])) is None:
            continue
        axis, sign = side
        for j, b in enumerate(own_faces):
            if (b["kind"] != "plane" or _along(b["normal"]) != (axis, -sign)
                    or abs(a["box"][axis] - b["box"][axis]) > POSITION_TOL):
                continue
            widths = [_overlap(a["box"], b["box"], k) for k in range(3) if k != axis]
            if min(widths) < MIN_OVERLAP:
                continue
            area = round(widths[0] * widths[1], 3)
            if axis not in best or area > best[axis][0]:
                best[axis] = area, i, j
    return {axis: (i, j) for axis, (_, i, j) in best.items()}


def _coaxial_holes(target_faces, own_faces) -> tuple[int, int, int, bool] | None:
    """最适合定位的一对同轴孔（或孔与轴）：直径最接近的优先（销孔、轴孔先于螺钉过孔），其次直径大的。"""
    found = []
    for i, a in enumerate(target_faces):
        if a["kind"] != "cylinder" or (along := _along(a["axis"])) is None:
            continue
        axis = along[0]
        for j, b in enumerate(own_faces):
            if b["kind"] != "cylinder" or not (a["inner"] or b["inner"]):
                continue
            other = _along(b["axis"])
            if (other is None or other[0] != axis or _overlap(a["box"], b["box"], axis) < -MAX_HOLE_GAP
                    or any(abs(a["point"][k] - b["point"][k]) > POSITION_TOL for k in range(3) if k != axis)):
                continue
            found.append((round(abs(a["radius"] - b["radius"]), 3), -round(min(a["radius"], b["radius"]), 3),
                          i, j, axis, other[1] == along[1]))
    if not found:
        return None
    _, _, i, j, axis, aligned = min(found)
    return axis, i, j, aligned


def contact_mates(target_faces, own_faces, rows) -> list[dict[str, Any]] | None:
    """三个配合正好约束住本件：
      - 有同轴孔：孔对孔 + 沿孔轴方向面贴面（没贴着就用基准面距离）+ 一个基准面平行防转；
      - 只有贴合面：贴着的方向面贴面，其余方向仍是基准面距离。
    既没有同轴孔也没有贴合面时返回 None。type：face | concentric | plane | parallel。"""
    moved = [_in_target(face, rows) for face in own_faces]
    planes, hole = _touching_planes(target_faces, moved), _coaxial_holes(target_faces, moved)
    if not planes and hole is None:
        return None

    def along(axis):
        if axis in planes:
            i, j = planes[axis]
            return {"type": "face", "axis": axis, "target_face": i, "own_face": j}
        return {"type": "plane", **rows[axis]}

    if hole is None:
        return [along(axis) for axis in range(3)]
    axis, i, j, aligned = hole
    return [{"type": "concentric", "axis": axis, "target_face": i, "own_face": j, "aligned": aligned},
            along(axis), {"type": "parallel", **rows[(axis + 1) % 3]}]
