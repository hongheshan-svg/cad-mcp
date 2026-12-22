"""Change length by translating ends, never scaling the part or its features."""
import math

from ..ir.assembly_resolve import translate
from .channel_export import _solid
from .locator_walls import _items
from .step_pair import _bounds, _mounted

_EPS = 1e-6


def _mass(solid):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(solid, props, 1e-10, True, False)
    value = props.Mass()
    if not math.isfinite(value) or value <= 0:
        raise ValueError("indeterminate section volume")
    return value


def _clip(body, axis, start, end, bounds):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    a, b = bounds
    lo, hi = [x-1 for x in a], [x+1 for x in b]
    lo[axis], hi[axis] = start, end
    box = BRepPrimAPI_MakeBox(gp_Pnt(*lo), gp_Pnt(*hi)).Shape()
    op = BRepAlgoAPI_Common(body, box)
    if not op.IsDone():
        raise ValueError("cannot isolate resize band")
    return _solid(op.Shape())


def _join(first, second):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    op = BRepAlgoAPI_Fuse(first, second)
    if not op.IsDone():
        raise ValueError("cannot join translated ends")
    op.SimplifyResult(True, True)
    return _solid(op.Shape())


def _cap(band, axis, at):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE

    faces = [f for f in _items(band, TopAbs_FACE, "Face")
             if BRepAdaptor_Surface(f).GetType() == GeomAbs_Plane
             and max(abs(row[axis]-at) for row in _bounds(f)) < _EPS]
    if len(faces) != 1:
        raise ValueError("need one connected planar section at the band limit")
    return faces[0]


def _prism(face, axis, length):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Vec

    return _solid(BRepPrimAPI_MakePrism(face, gp_Vec(*_vector(axis, length))).Shape())


def _vector(axis, length):
    return tuple(length if i == axis else 0. for i in range(3))


def _move(body, axis, distance):
    return _mounted(body, translate(*_vector(axis, distance))[:3], copy=False)


def resize(body, spec):
    from .step_change import _difference

    axis = "XYZ".index(spec.axis)
    bounds = _bounds(body)
    low, high = bounds[0][axis], bounds[1][axis]
    delta = spec.high_shift_mm-spec.low_shift_mm
    half = max(0., -delta)/2
    a, b = spec.station_mm-half, spec.station_mm+half
    first, last = a-spec.guard_mm, b+spec.guard_mm
    if first <= low+_EPS or last >= high-_EPS:
        raise ValueError("resize band and guards must lie inside the part")

    # A hole, taper or slot between identical end profiles must still fail.
    band = _clip(body, axis, first, last, bounds)
    face = _cap(band, axis, first)
    ref = _prism(face, axis, last-first)
    if not _difference(band, ref)["same_solid"]:
        raise ValueError("resize band is not a constant section")
    area = _mass(ref)/(last-first)
    left = _move(_clip(body, axis, low-1, a, bounds), axis, spec.low_shift_mm)
    right = _move(_clip(body, axis, b, high+1, bounds), axis, spec.high_shift_mm)
    if delta > 0:
        fill = _move(_prism(face, axis, delta), axis, a+spec.low_shift_mm-first)
        left = _join(left, fill)
    changed = _join(left, right)
    after = _bounds(changed)
    for j, shift in enumerate((spec.low_shift_mm, spec.high_shift_mm)):
        expected = [x+y for x, y in zip(bounds[j], _vector(axis, shift))]
        if math.dist(expected, after[j]) > 1e-5:
            raise ValueError("unexpected extents after resize")
    actual = _mass(changed)-_mass(body)
    if not math.isclose(actual, area*delta, rel_tol=1e-7, abs_tol=1e-5):
        raise ValueError("resize volume disagrees with swept section")
    return changed, dict(name=spec.name, operation="resize", axis=spec.axis,
                         checked_interval_mm=[first, last], section_mm2=area, span_delta_mm=delta,
                         low_shift_mm=spec.low_shift_mm, high_shift_mm=spec.high_shift_mm,
                         volume_delta_mm3=actual, bounds_mm=after)
