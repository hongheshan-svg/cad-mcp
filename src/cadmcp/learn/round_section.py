"""Compare STEP material to a specified annular or solid section at three stations."""
from __future__ import annotations

import hashlib
import io
from itertools import islice
import math

from pydantic import Field

from ..ir.common import Strict
from ..ring_plate import RingFile
from ..slot_layout import Length
from ..stock_conflict import StockCheck
from .locator_walls import _items
from .step_pair import _volume


class RoundSection(Strict):
    step: RingFile
    solid_index: int = Field(strict=True, ge=0, le=100000, description="STEP 展开实体序号，从 0 起")
    face_index: int = Field(strict=True, ge=0, le=100000, description="该实体外圆柱面序号，从 0 起")
    thickness_mm: Length = 1.0


def _at(shapes, index):
    shape = next(islice(shapes, index, index + 1), None)
    if shape is None:
        raise ValueError("STEP solid or face index out of range")
    return shape


def sample(data: bytes, selection: RoundSection, request: StockCheck) -> dict:
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.gp import gp_Ax2, gp_Vec

    if hashlib.sha256(data).hexdigest() != selection.step.sha256:
        raise ValueError("STEP content changed")
    if request.inner_mm is None or request.outer_mm is None:
        raise ValueError("provide both diameters to compare a finished STEP section")
    reader = STEPControl_Reader()
    if reader.ReadStream("section.step", io.BytesIO(data)) != IFSelect_RetDone or reader.TransferRoots() < 1:
        raise ValueError("cannot transfer STEP geometry")
    solid = _at(_items(reader.OneShape(), TopAbs_SOLID, "Solid"), selection.solid_index)
    if not BRepCheck_Analyzer(solid).IsValid() or _volume(solid) <= 0:
        raise ValueError("invalid STEP solid")
    face = _at(_items(solid, TopAbs_FACE, "Face"), selection.face_index)
    surface = BRepAdaptor_Surface(face)
    if surface.GetType() != GeomAbs_Cylinder:
        raise ValueError("expected a cylindrical outer face")
    radius = surface.Cylinder().Radius()
    if not math.isclose(radius * 2, request.outer_mm, rel_tol=0, abs_tol=1e-5):
        raise ValueError("selected face differs from the specified outside diameter")
    start, end = surface.FirstVParameter(), surface.LastVParameter()
    h, inner = selection.thickness_mm, request.inner_mm / 2
    if not math.isfinite(end-start) or h > (end-start) * .25 or min(h, radius-inner) < .001:
        raise ValueError("section too short or thin for three disjoint probes")
    axis = surface.Cylinder().Axis()
    origin, direction = axis.Location(), axis.Direction()
    expected = math.pi * (radius**2 - inner**2) * h
    # A numerical comparison of CAD solids, never a manufacturing tolerance.
    tol = max(1e-6, expected * 1e-7)
    if expected < 1000 * tol:
        raise ValueError("section too small for comparison")
    guard_radius = radius + min(1.0, radius / 4)

    def measure(frame, r):
        if not r:
            return 0.0
        probe = BRepPrimAPI_MakeCylinder(frame, r, h).Shape()
        common = BRepAlgoAPI_Common(solid, probe)
        if not common.IsDone() or common.Shape().IsNull() or not BRepCheck_Analyzer(common.Shape()).IsValid():
            raise ValueError("unresolved section intersection")
        return sum(_volume(piece) for piece in _items(common.Shape(), TopAbs_SOLID, "Solid"))

    samples = []
    for fraction in (.2, .5, .8):
        v = start + fraction * (end - start)
        center = origin.Translated(gp_Vec(direction) * v)
        frame = gp_Ax2(center.Translated(gp_Vec(direction) * (-h/2)), direction)
        # A displaced bore can preserve total area. Check the core and
        # surrounding annulus separately and flag extra material outside.
        core = measure(frame, inner)
        envelope = measure(frame, radius)
        outside = measure(frame, guard_radius) - envelope
        ring = envelope - core
        samples.append(dict(fraction=fraction, center_mm=list(center.Coord()), core_mm3=core,
                            material_mm3=ring, outside_delta_mm3=outside,
                            matches=max(abs(core), abs(outside), abs(ring-expected)) <= tol))
    return dict(step_sha256=selection.step.sha256, solid_index=selection.solid_index, face_index=selection.face_index,
                face_diameter_mm=2*radius, direction=list(direction.Coord()), thickness_mm=h, guard_radius_mm=guard_radius,
                expected_mm3=expected, numerical_tol_mm3=tol, samples=samples,
                all_sampled_match=all(row["matches"] for row in samples),
                whole_length_verified=False, stock_verified=False, production_release=False)
