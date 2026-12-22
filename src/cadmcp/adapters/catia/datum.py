"""Mark and verify the origin of plate coordinates in the native top view."""
from __future__ import annotations

import math

from ...detailing import text_width
from ...errors import NATIVE_ERROR, CadError
from .dimensioning import _markers

ORIGIN_NAME = "CADMCP_CoordinateOrigin"
ORIGIN_TEXT = "X0 Y0"
ORIGIN_REFS = ("ord:top.x=0", "ord:top.y=0")
TOP_RIGHT = 7  # catTopRight in CatTextAnchorPosition
FONT_MM = 3.
GAP_MM = 3.


def author_origin(drawing, view, plan, bounds, dimensions):
    zeros = {dim.ref: dim for dim in plan.dims if dim.ref in ORIGIN_REFS and dim.kind == "ordinate"
             and dim.view == "top" and dim.value == 0}
    corner = (bounds[0], bounds[2])
    if (zeros.keys() != set(ORIGIN_REFS) or not all(dim.at and math.dist(dim.at, corner) <= .005 for dim in zeros.values())
            or not {"x", "y"} <= {info.get("axis") for info in dimensions.values() if info["view"] == "top"}):
        return False
    x = corner[0] * view.Scale2 + view.xAxisData
    y = corner[1] * view.Scale2 + view.yAxisData
    if x - GAP_MM - text_width(ORIGIN_TEXT, FONT_MM) < 5 or y - GAP_MM - FONT_MM < 5:
        return False
    gap = GAP_MM / view.Scale2
    text = view.Texts.Add(ORIGIN_TEXT, corner[0] - gap, corner[1] - gap)
    text.Name = ORIGIN_NAME
    text.AnchorPosition = TOP_RIGHT
    text.SetFontSize(0, 0, FONT_MM)
    text.Leaders.Add(*corner)
    drawing.Parameters.CreateString(ORIGIN_NAME, "top")
    return True


def read_origin(read_array, drawing, origins):
    marks = _markers(drawing, ORIGIN_NAME)
    if not marks and not origins:
        return None
    if marks != ["top"] or len(origins) != 1:
        raise CadError(NATIVE_ERROR, "CATIA drawing lost its coordinate origin or contains a duplicate")
    view, text = origins[0]
    if (view != "top" or text.Text != ORIGIN_TEXT or int(text.AnchorPosition) != TOP_RIGHT
            or text.Leaders.Count != 1):
        raise CadError(NATIVE_ERROR, "CATIA drawing coordinate origin lost its text, anchor or leader")
    tip = read_array("LeaderHead", text.Leaders.Item(1))
    position = [float(text.x) * 1e3, float(text.y) * 1e3]  # DrawingText properties use meters.
    if len(tip) != 2 or not all(math.isfinite(value) for value in position):
        raise CadError(NATIVE_ERROR, "CATIA drawing coordinate origin has invalid geometry")
    return {"view": view, "tip_mm": list(tip), "text_mm": position}


def verify_origin(origin, view, bounds, size):
    corner = (bounds[0], bounds[2])
    if math.dist(origin["tip_mm"], corner) > .05:
        raise CadError(NATIVE_ERROR, "CATIA coordinate origin no longer points to the plate datum corner")
    local = tuple(coord - GAP_MM / view["scale"] for coord in corner)
    if math.dist(origin["text_mm"], local) > .05:
        raise CadError(NATIVE_ERROR, "CATIA coordinate origin text moved away from the datum corner")
    x, y = (pos + coord * view["scale"] for pos, coord in zip(view["axis_on_sheet_mm"], local, strict=True))
    if x - text_width(ORIGIN_TEXT, FONT_MM) < 5 - .05 or y - FONT_MM < 5 - .05 or x >= size[0] or y >= size[1]:
        raise CadError(NATIVE_ERROR, "CATIA drawing coordinate origin does not fit the sheet")
