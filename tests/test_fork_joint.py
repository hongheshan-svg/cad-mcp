import math

import pytest



def part(*, bridge=False):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    stock = BRepPrimAPI_MakeBox(gp_Pnt(-13.5, -15, -5.9), 30, 30, 11.8).Shape()
    ax = gp_Ax2(gp_Pnt(0, 0, -7), gp_Dir(0, 0, 1))
    root = BRepPrimAPI_MakeCylinder(ax, 8.7, 14).Shape()
    block = BRepPrimAPI_MakeBox(gp_Pnt(0, -8.7, -7), 14 if bridge else 21, 17.4, 14).Shape()
    return BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(stock, root).Shape(), block).Shape()


def shoulders(land=21., travel=31., **changes):
    band = dict(diameter_mm=21., land_diameter_mm=21., thickness_mm=1.8)
    return dict(basis="trial", lower=band, upper=band | dict(land_diameter_mm=land),
                travel_mm=travel, edge_loss_mm=.05, min_patch_per_prong_mm2=2.) | changes
