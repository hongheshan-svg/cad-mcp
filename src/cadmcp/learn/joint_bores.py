"""Read axial evidence without sewing imported sheets or assuming a thread designation."""
import hashlib
import io
import math

from ..traverse_trial import _walls
from .locator_walls import _items
from .step_pair import _bounds

_EPS = 1.e-5


def _paths(shell, bounds, axis, center, diameter):
    """Use narrow, off-centre probes. The axis alone may miss a conical tip."""
    from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
    from OCP.gp import gp_Dir, gp_Lin, gp_Pnt

    query = IntCurvesFace_ShapeIntersector()
    query.Load(shell, 1.e-7)
    low, high = (point[axis] for point in bounds)
    direction = [0., 0., 0.]
    direction[axis] = 1.
    hits = []
    for dx, dy in ((1., 0.), (-1., 0.), (0., 1.), (0., -1.)):
        point = [center[0]+dx*diameter/8, center[1]+dy*diameter/8]
        point.insert(axis, low-1.)
        query.Perform(gp_Lin(gp_Pnt(*point), gp_Dir(*direction)), 0., high-low+2.)
        if not query.IsDone():
            return dict(status="unresolved")
        coords = [low-1.+query.WParameter(i+1) for i in range(query.NbPnt())]
        if not all(map(math.isfinite, coords)):
            raise ValueError("invalid axial intersection")
        hits.append([min(coords), max(coords)] if coords else None)
    status = "all_rays_blocked" if all(hits) else "mixed" if any(hits) else "all_rays_open"
    return dict(status=status, offset_mm=diameter/8, first_last_mm=hits)


def _joint_shells(data, max_sheets=8):
    from OCP.BRep import BRep_Tool
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID

    reader = STEPControl_Reader()
    if reader.ReadStream("joint.step", io.BytesIO(data)) != IFSelect_RetDone or reader.TransferRoots() != 1:
        raise ValueError("require one STEP transfer root")
    shape = reader.OneShape()
    if shape.IsNull() or not BRepCheck_Analyzer(shape).IsValid():
        raise ValueError("invalid joint topology")
    shells = list(_items(shape, TopAbs_SHELL, "Shell"))
    closed = [s for s in shells if BRep_Tool.IsClosed_s(s)]
    sheets = [s for s in shells if not BRep_Tool.IsClosed_s(s)]
    if len(closed) != 1 or len(sheets) > max_sheets:
        raise ValueError(f"require one closed shell and at most {max_sheets} open sheets")
    body, = closed
    def count(obj):
        return sum(1 for _ in _items(obj, TopAbs_FACE, "Face"))

    faces = count(shape)
    if faces != sum(map(count, shells)) or faces > 2048:
        raise ValueError("unsupported loose faces or excessive face count")
    return body, sheets, shape.ShapeType() == TopAbs_SOLID


def inspect_joint(data):
    body, sheets, solid = _joint_shells(data)
    bounds = _bounds(body)
    rows = []
    for i, axis in enumerate("XYZ"):
        notes = [(n, w) for n, s in enumerate(sheets) for inner in (True, False)
                 for w in _walls(s, i, inner=inner)]
        for a, b, d, start, end in _walls(body, i):
            if len(rows) >= 128:
                raise ValueError("too many candidate bores")
            matching = [dict(sheet=n, diameter_mm=w[2], interval_mm=w[3:])
                        for n, w in notes if math.dist(w[:2], (a, b)) <= _EPS
                        and min(w[4], end)-max(w[3], start) > _EPS]
            rows.append(dict(axis=axis, transverse_mm=[a, b], wall_mm=[start, end], diameter_mm=d,
                             probes=_paths(body, bounds, i, (a, b), d), coaxial_sheets=matching))
    return dict(sha256=hashlib.sha256(data).hexdigest(), solid_input=solid,
                sheet_count=len(sheets), bounds_mm=bounds, bores=rows, thread_confirmed=False,
                status="hold", production_release=False)
