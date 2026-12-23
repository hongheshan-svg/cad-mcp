import math
import re

import pytest

from cadmcp.learn.step_shoulders import measure_step_shoulders


def pierced(path, *, depth=12.75, angle=118, thickness=13.5):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakeCone
    from OCP.gp import gp_Pnt, gp_Dir, gp_Ax2
    from test_module_board import _write
    shape = BRepPrimAPI_MakeBox(gp_Pnt(-23, -17, 0), 46, 34, thickness).Shape()
    level = thickness-depth
    cap = 2.3/math.tan(math.radians(angle/2))
    for x in (-9.5, 9.5):
        for k in (1, -1):
            def axis(z):
                return gp_Ax2(gp_Pnt(x, 0, z), gp_Dir(0, 0, 1), gp_Dir(k, 0, 0))

            for tool in [BRepPrimAPI_MakeCylinder(axis(level), 2.3, depth+1, math.pi),
                         BRepPrimAPI_MakeCone(axis(level-cap), 0, 2.3, cap, math.pi)]:
                shape = BRepAlgoAPI_Cut(shape, tool.Shape()).Shape()
    _write(path, shape)
    return path.read_bytes()


def test_conical_exit_is_distinct_from_closed_tip_and_cylinder(tmp_path):
    data = pierced(tmp_path/"slab.step")
    study = measure_step_shoulders(data)
    assert len(study["point_exits"]) == 2
    assert not study["blind_pilots"] and not study["plane_to_plane_bores"]
    first, other = study["point_exits"]
    assert first["straight_depth_mm"] == 12.75 and first["cone_depth_mm"] == pytest.approx(.75)
    assert first["included_angle_deg"] == pytest.approx(118)
    assert first["exit_diameter_mm"] == pytest.approx(4.6-1.5*math.tan(math.radians(59)))
    assert first["axial_depth_mm"] == 13.5 and first["exit_center_mm"][2] == 0
    closed = measure_step_shoulders(pierced(tmp_path/"closed.step", depth=9.8))
    assert not closed["point_exits"]
    for face in (first["cone_faces"][0], first["exit_face"]):
        raw = re.search(rb"#%d\s*=\s*ADVANCED_FACE\([^;]+;" % face, data).group(0)
        flipped = raw.replace(b".F.", b".T.") if b".F." in raw else raw.replace(b".T.", b".F.")
        bad = measure_step_shoulders(data.replace(raw, flipped))
        assert first not in bad["point_exits"]
    mismatch = re.sub(rb"(CONICAL_SURFACE\([^;]*,)[0-9.]+\);", rb"\g<1>1.01);", data, count=1)
    assert len(measure_step_shoulders(mismatch)["point_exits"]) == 1
