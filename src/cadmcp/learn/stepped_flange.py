"""Recover a round plate with opposing recesses and a rectangular group of four seats."""
import math

from .locator_walls import _items

EPS = 1e-5


def compare(source, rebuilt):
    """Require empty cuts in both directions and independently compare volumes."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.TopAbs import TopAbs_SOLID
    from .step_pair import _volume

    def residual(a, b):
        op = BRepAlgoAPI_Cut(a, b)
        if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
            raise ValueError("could not verify flange difference")
        return [_volume(s) for s in _items(op.Shape(), TopAbs_SOLID, "Solid")]

    a, b = _volume(source), _volume(rebuilt)
    left, right = residual(source, rebuilt), residual(rebuilt, source)
    volume_match = min(a, b) > 0 and math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-8)
    return dict(source_mm3=a, rebuilt_mm3=b, volume_delta_mm3=b-a, volume_match=volume_match,
                source_only_mm3=left, rebuilt_only_mm3=right, matched=volume_match and not left and not right)
