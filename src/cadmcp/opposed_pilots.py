"""Rectangular stock drilled symmetrically from both X ends, with Y pitch."""
import math

from .ir import PartSpec


def opposed_solid(length, width, thickness, pitch, diameter, depth, angle, *, row_pitch=None):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    body = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, 0), length, width, thickness).Solid()
    radius = diameter/2
    point = radius/math.tan(math.radians(angle/2))
    for side in (-1, 1):
        direction = gp_Dir(-side, 0, 0)
        rows = (0.,) if row_pitch is None else (-row_pitch/2, row_pitch/2)
        for y, z in ((y, thickness/2+d) for d in rows for y in (-pitch/2, pitch/2)):
            start = gp_Ax2(gp_Pnt(side*(length/2+1), y, z), direction)
            end = gp_Ax2(gp_Pnt(side*(length/2-depth), y, z), direction)
            for tool in (BRepPrimAPI_MakeCylinder(start, radius, depth+1),
                         BRepPrimAPI_MakeCone(end, radius, 0, point)):
                cut = BRepAlgoAPI_Cut(body, tool.Shape())
                if not cut.IsDone() or cut.Shape().IsNull():
                    raise ValueError("failed to reconstruct pilot profile")
                body = cut.Shape()
    return body


def opposed_part(length, profile, *, fit=None, **identity):
    rows = (["Stock/2"] if not profile.get("row_pitch") else
            ["(Stock-RowPitch)/2", "(Stock+RowPitch)/2"])
    part = PartSpec(
        **identity,
        parameters=dict(Height=float(length), Width=profile["width"], Stock=profile["thickness"],
                        Spacing=profile["pitch"], Pilot=profile["diameter"], Depth=profile["depth"]),
        base=dict(type="extrude", thickness="Stock", profile=dict(shape="rect", width="Height", height="Width")),
        features=[dict(feature="hole", name=key, type="tapped" if fit else "simple", face=side,
                       size=fit.thread if fit else "Pilot", depth="Depth", thread_depth="TapDepth" if fit else None,
                       drill_point_angle=profile["angle"], positions=[[y, z] for z in rows for y in ("-Spacing/2", "Spacing/2")])
                  for key, side in (("EndA", "left"), ("EndB", "right"))])
    if profile.get("row_pitch"):
        part.parameters["RowPitch"] = profile["row_pitch"]
    if fit:
        part.parameters["TapDepth"] = fit.thread_depth_mm
    return part
