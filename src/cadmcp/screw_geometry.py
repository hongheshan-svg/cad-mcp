"""Recover a cylindrical screw envelope from shared circular edges of one solid."""
from collections import defaultdict
import math
from typing import Literal

from pydantic import Field

from .ir.common import Strict
from .slot_layout import Length, Position


class RimFace(Strict):
    kind: Literal["plane", "cylinder", "torus", "cone"]
    mm2: float = Field(strict=True, gt=0, allow_inf_nan=False)
    rims: list[tuple[Position, Position, Position, Length]] = Field(min_length=1, max_length=2)


class ScrewGeometry(Strict):
    sha256: str = Field(pattern="^[a-fA-F0-9]{64}$")
    configuration: str = Field(min_length=1, max_length=128, pattern=r"\S")
    faces: list[RimFace] = Field(min_length=8, max_length=8, description="单实体所有带圆边的面，圆边填中心 XYZ 和半径，单位 mm")


def measure_screw(source: ScrewGeometry):
    """Trace top, outer transition, head, bearing plane, root, shank, tip bevel and end."""
    by_rim = defaultdict(list)
    for i, face in enumerate(source.faces):
        for rim in face.rims:
            by_rim[rim].append(i)
    if len(by_rim) != 7 or any(len(set(ids)) != 2 or len(ids) != 2 for ids in by_rim.values()):
        raise ValueError("expected seven circular edges shared by two distinct faces each")
    ends = [i for i, f in enumerate(source.faces) if f.kind == "plane" and len(f.rims) == 1]
    if len(ends) != 2:
        raise ValueError("expected two planar screw ends")
    i = max(ends, key=lambda j: source.faces[j].rims[0][3])
    chain, rims = [], []
    for kinds in (("plane",), ("cone", "torus"), ("cylinder",), ("plane",), ("torus",),
                  ("cylinder",), ("cone",), ("plane",)):
        face = source.faces[i]
        if i in chain or face.kind not in kinds:
            raise ValueError("unsupported or disconnected screw surface sequence")
        chain.append(i)
        if len(chain) < 8:
            edges = [e for e in face.rims if e not in rims]
            if len(edges) != 1:
                raise ValueError("ambiguous circular edge sequence")
            rims.append(edges[0])
            i, = [j for j in by_rim[rims[-1]] if j != i]
    start, end = rims[0][:3], rims[-1][:3]
    span = math.dist(start, end)
    if span <= 1e-6:
        raise ValueError("zero screw length")
    axis = [(b-a)/span for a, b in zip(start, end)]
    z = []
    for rim in rims:
        distance = sum((v-a)*n for v, a, n in zip(rim[:3], start, axis))
        if math.dist(rim[:3], [a+distance*n for a, n in zip(start, axis)]) > 1e-6:
            raise ValueError("noncoaxial screw rims")
        z.append(distance)
    top, head, shoulder, root, rod, stem, tip = [e[3] for e in rims]
    if not (0 < z[1] < z[2] and abs(z[2]-z[3]) <= 1e-7 and z[3] < z[4] < z[5] < span
            and top < head and head == shoulder > root > rod == stem > tip
            and abs(z[4]-z[3] - (root-rod)) <= 1e-6):
        raise ValueError("inconsistent screw steps or root fillet")
    # Check full walls, conical bevels, quarter-round root, bearing annulus and tip disk.
    fillet = root - rod
    if source.faces[chain[1]].kind == "torus":
        edge = head-top
        if abs(edge-z[1]) > 1e-6:
            raise ValueError("inconsistent head rounding")
        transition = math.tau*edge*(top*math.pi/2+edge)
    else:
        transition = math.pi*(top+head)*math.hypot(head-top, z[1])
    for j, area in ((1, transition),
                    (2, 2*math.pi*head*(z[2]-z[1])), (3, math.pi*(head**2-root**2)),
                    (4, 2*math.pi*fillet*(root*math.pi/2-fillet)),
                    (6, math.pi*(stem+tip)*math.hypot(stem-tip, span-z[5])),
                    (5, 2*math.pi*rod*(z[5]-z[4])), (7, math.pi*tip**2)):
        if not math.isclose(source.faces[chain[j]].mm2, area, rel_tol=1e-6, abs_tol=1e-7):
            raise ValueError("screw wall or bearing area does not match complete circular edges")
    return dict(head_diameter_mm=2*head, head_height_mm=z[2], root_mm=2*root, shank_mm=2*rod,
                local_top_mm=list(start), local_inward=axis, overall_length_mm=span,
                length_mm=span-z[2], tip_chamfer_mm=span-z[5], tip_diameter_mm=2*tip,
                face_order=chain, sha256=source.sha256, configuration=source.configuration)
