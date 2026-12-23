"""Register pad through bores and clip their back faces against a table STEP."""
import math


_EPS = 1e-5


def _area(shape):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(shape, props)
    result = props.Mass()
    if not math.isfinite(result) or result < 0:
        raise ValueError("invalid footprint area")
    return result


def _boolean(op):
    from OCP.BRepCheck import BRepCheck_Analyzer

    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid table contact operation")
    return op.Shape()
