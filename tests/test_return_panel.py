import asyncio
import math

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.return_panel import ReturnPanel
from test_module_board import _write


def panel(pocket=False):
    """Four extruded U sections stop short of the corners. No corner correction."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    def box(a, b):
        return BRepPrimAPI_MakeBox(gp_Pnt(*a), gp_Pnt(*b)).Shape()

    part = box([0, 0, 0], [80, 60, 1])
    for axis, span in enumerate((80, 60)):
        for sign in (1, -1):
            def point(u, z, last=False):
                x = (span if sign > 0 else 0) + sign*u
                y = 140-span-6 if last else 6
                return [y, x, z] if axis else [x, y, z]

            def bend(z, start):
                direction = gp_Dir(axis, 1-axis, 0)
                path = gp_Ax2(gp_Pnt(*point(0, z)), direction)

                def cylinder(radius):
                    return BRepPrimAPI_MakeCylinder(path, radius, 140-span-12).Shape()

                shell = BRepAlgoAPI_Cut(cylinder(2), cylinder(1)).Shape()
                return BRepAlgoAPI_Common(shell, box(point(0, start), point(2, start+2, True))).Shape()

            for feature in [bend(2, 0), box(point(1, 2), point(2, 10, True)),
                            bend(10, 10), box(point(-4, 11), point(0, 12, True))]:
                part = BRepAlgoAPI_Fuse(part, feature).Shape()
    hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(20, 15, -1), gp_Dir(0, 0, 1)),
                                   3, 1.5 if pocket else 3).Shape()
    return BRepAlgoAPI_Cut(part, hole).Shape()


def plan(svc, shape):
    svc.change_begin("Development")
    source = _write(svc._session().work/"cover.step", shape)
    return ReturnPanel(source=source, basis="formed fixture", k_factor=.5)


def test_candidate_depends_on_measured_edges_and_never_replaces_original():
    from cadmcp.learn.return_panel import Fold, _corner_trial
    from cadmcp.return_panel import PanelCutList, compare_cutlist

    edges = []
    for sx in (-1, 1):
        for sy in (-1, 1):
            p = [10*sx, 10*sy]
            edges.append((Fold(0, sx, False), [p, [13*sx, 11*sy]], math.sqrt(10)))
            edges.append((Fold(1, sy, False), [[11*sx, 13*sy], p], math.sqrt(10)))
    ref = PanelCutList(basis="fixture", stock_mm=[60., 60.], thickness_mm=1., inner_radius_mm=1.,
                       k_factor=.5, net_area_mm2=3008., outer_cut_mm=240., inner_cut_mm=0.,
                       bends=8, openings=0)
    original = dict(ref.model_dump(exclude={"basis"}), net_area_mm2=3000.,
                    outer_cut_mm=240.+8*(math.sqrt(10)-2))
    args = ([[-12, -12, 0], [12, 12, 9]], 2, 3, original, ref)
    trial = _corner_trial(edges, *args)
    assert trial["cutlist_agrees"] and not trial["geometry_verified"] and not trial["production_release"]
    assert trial["area_change_mm2"] == 8
    assert not compare_cutlist(original, ref)["cutlist_agrees"]
    assert _corner_trial(edges[:-1], *args) is None
    assert compare_cutlist(original, None)["issues"] == ["missing_cutlist"]
