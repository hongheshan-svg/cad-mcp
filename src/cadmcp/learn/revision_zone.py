"""Screen changed material against protected regions and both revisions against neighbors."""
import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .pin_access import _placed_scene
from .step_pair import _bounds, _common, _volume
from .step_scene import EPS, Number, Occurrence


class ProtectedBox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"\S", max_length=128)
    low_mm: tuple[Number, Number, Number]
    high_mm: tuple[Number, Number, Number]
    expansion_mm: Number = Field(ge=0, le=1e5)

    @model_validator(mode="after")
    def bounds(self):
        if any(not -1e6 <= a < b <= 1e6 for a, b in zip(self.low_mm, self.high_mm)):
            raise ValueError("expected finite ordered box limits in assembly coordinates")
        return self


class RevisionZone(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["revision_zone"]
    parts: list[Occurrence] = Field(min_length=2, max_length=66)
    protected: list[ProtectedBox] = Field(default_factory=list, max_length=128)
    neighbor_clearance_mm: dict[str, Number] = Field(default_factory=dict, max_length=64)
    basis: str = Field(pattern=r"\S", max_length=1024)

    @model_validator(mode="after")
    def bindings(self):
        ids = [p.id for p in self.parts]
        reserved = {"before", "after"}
        neighbors = set(self.neighbor_clearance_mm)
        if (len(set(ids)) != len(ids) or reserved & neighbors or set(ids) != reserved | neighbors
                or any(not key.strip() or key.strip() != key for key in ids)):
            raise ValueError("expected unique before, after and all named neighbor occurrences")
        if not self.protected and not neighbors:
            raise ValueError("expected protected boxes or neighbor clearances")
        if any(not 0 <= gap <= 1e5 for gap in self.neighbor_clearance_mm.values()):
            raise ValueError("expected nonnegative neighbor clearances in mm")
        if len({p.name for p in self.protected}) != len(self.protected):
            raise ValueError("expected unique protected box names")
        return self


def _changes(first, second, kind):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    cut = BRepAlgoAPI_Cut(first, second)
    if not cut.IsDone() or cut.Shape().IsNull() or not BRepCheck_Analyzer(cut.Shape()).IsValid():
        raise ValueError("invalid STEP difference")
    solids = TopExp_Explorer(cut.Shape(), TopAbs_SOLID)
    rows = []
    while solids.More():
        solid = solids.Current()
        volume = _volume(solid)
        lo, hi = _bounds(solid)
        if (volume <= 0 or len(rows) >= 1024 or not all(math.isfinite(a) and math.isfinite(b)
                                                       and a < b for a, b in zip(lo, hi))):
            raise ValueError("unresolved STEP difference or too many fragments")
        rows.append(dict(kind=kind, volume_mm3=volume, low_mm=lo, high_mm=hi))
        solids.Next()
    return rows


def _review(box, changes):
    nearest = None
    for index, row in enumerate(changes):
        gaps = [max(0., a-d-box.expansion_mm, c-b-box.expansion_mm) for a, b, c, d in
                zip(box.low_mm, box.high_mm, row["low_mm"], row["high_mm"])]
        distance = math.hypot(*gaps)
        if nearest is None or distance < nearest["lower_bound_mm"]:
            nearest = dict(fragment=index, axis_gaps_mm=gaps, lower_bound_mm=distance)
    return dict(name=box.name, nearest=nearest, separated=nearest is None or nearest["lower_bound_mm"] > EPS)


def _proximity(part, neighbor, gap):
    """Report both interference and closest points. Coincidence needs joint review."""
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    overlap = _common(part, neighbor)
    if overlap > 0:
        return dict(status="interference", overlap_mm3=overlap, distance_mm=0., closest_mm=None)
    result = BRepExtrema_DistShapeShape(part, neighbor)
    if not result.IsDone() or not result.NbSolution() or result.InnerSolution():
        raise ValueError("unresolved STEP neighbor distance")
    distance = result.Value()
    points = [result.PointOnShape1(1).Coord(), result.PointOnShape2(1).Coord()]
    if (not math.isfinite(distance) or distance < 0
            or not math.isclose(math.dist(*points), distance, abs_tol=EPS)):
        raise ValueError("inconsistent STEP nearest points")
    if distance <= EPS:
        status = "contact_or_unresolved"
    elif distance <= gap + EPS:
        status = "within_clearance"
    else:
        status = "separated"
    return dict(status=status, overlap_mm3=0., distance_mm=distance, closest_mm=points)


def _neighbor_check(name, gap, before, after, neighbor):
    first = _proximity(before, neighbor, gap)
    second = _proximity(after, neighbor, gap)
    return dict(id=name, clearance_mm=gap, before=first, after=second,
                distance_change_mm=second["distance_mm"] - first["distance_mm"],
                overlap_change_mm3=second["overlap_mm3"] - first["overlap_mm3"],
                new_interference=first["overlap_mm3"] == 0 and second["overlap_mm3"] > 0,
                lost_clearance=first["status"] == "separated" and second["status"] != "separated",
                separated=first["status"] == second["status"] == "separated")


def check_revision_zone(root, scene, allowed):
    shapes, _ = _placed_scene(root, scene, allowed)
    before, after = shapes["before"], shapes["after"]
    removed = _changes(before, after, "removed")
    added = _changes(after, before, "added")
    changes = removed + added
    common = _common(before, after)
    volumes = dict(common_mm3=common)
    for name, solid, rows in (("before", before, removed), ("after", after, added)):
        total = _volume(solid)
        if not math.isclose(total, common + math.fsum(r["volume_mm3"] for r in rows),
                            abs_tol=1e-6, rel_tol=1e-9):
            raise ValueError("STEP change volumes do not reconcile")
        volumes[name+"_mm3"] = total
    checks = [_review(box, changes) for box in scene.protected]
    neighbors = [_neighbor_check(name, gap, before, after, shapes[name])
                 for name, gap in scene.neighbor_clearance_mm.items()]
    return dict(kind=scene.kind, basis=scene.basis, volumes=volumes, fragments=changes, checks=checks,
                neighbors=neighbors, status="screened" if all(r["separated"] for r in checks + neighbors) else "review",
                fit_verified=False, production_release=False)
