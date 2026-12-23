"""Nominal STEP readback of a tapped block, slotted plate and measured hex screws."""
import math


_EPS = 1e-5


def _slot(hole, inst, thickness):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.GC import GC_MakeArcOfCircle
    from OCP.gp import gp_Pnt, gp_Vec

    a, b, radius = hole.capsule(inst)
    scale = radius/math.dist(a, b)
    dx, dy = ((v-u)*scale for u, v in zip(a, b))

    def point(p, along, across):
        return gp_Pnt(p[0]+along*dx-across*dy, p[1]+along*dy+across*dx, -1.)

    wire = BRepBuilderAPI_MakeWire()
    for start, end, sign in [(a, b, 1), (b, a, -1)]:
        p, q = point(start, 0, -sign), point(end, 0, -sign)
        arc = GC_MakeArcOfCircle(q, point(end, sign, 0), point(end, 0, sign)).Value()
        wire.Add(BRepBuilderAPI_MakeEdge(p, q).Edge())
        wire.Add(BRepBuilderAPI_MakeEdge(arc).Edge())
    face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
    return BRepPrimAPI_MakePrism(face, gp_Vec(0., 0., thickness+2)).Shape()
