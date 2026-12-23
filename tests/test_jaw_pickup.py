"""Registered products drive one nominal opening and a separately checked contact patch."""


def box(x=-39, y=-12, z=-3, length=4, width=24, height=6):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), length, width, height).Shape()
