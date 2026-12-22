import math

import pytest

from cadmcp.changeset import _sha256
from cadmcp.ir.assembly_resolve import matmul, translate
from cadmcp.row_contact_panel import _attach, _options, _other_rims
from test_module_board import _write
from test_row_registration import setup_rows  # noqa: F401


def _part(path, *, foot=False, half=11):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakeWire
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Ax2, gp_Circ, gp_Dir, gp_Pnt, gp_Vec

    size, thick = (19.5, 12) if foot else (66, 14)
    shape = BRepPrimAPI_MakeBox(gp_Pnt(-size, -17, 0), size*2, 34, thick).Shape()
    for offset in ([0] if foot else [-44, 0, 44]):
        for x in (offset-half, offset+half):
            for y in (-9, 9):
                axis = gp_Ax2(gp_Pnt(x, y, thick+1), gp_Dir(0, 0, -1))
                for r, depth in ([(2.75, thick+2), (5, 6.5)] if foot else [(2.1, thick+2)]):
                    c = gp_Circ(axis, r)
                    edges = [BRepBuilderAPI_MakeEdge(c, a, a+math.pi).Edge() for a in (0., math.pi)]
                    face = BRepBuilderAPI_MakeFace(BRepBuilderAPI_MakeWire(*edges).Wire()).Face()
                    tool = BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, -depth)).Shape()
                    shape = BRepAlgoAPI_Cut(shape, tool).Shape()
    return _write(path, shape)


@pytest.mark.parametrize("half", [11, 8.5])
def test_contact_panel_bound_to_every_nested_occurrence(setup_rows, half):
    root, rows, reg, plan = setup_rows
    def add(key, name, transforms):
        path = root/(name+".sldprt")
        path.write_text(name, encoding="utf-8")
        reg[key] = dict(model=str(path), configuration="A", native_sha256=_sha256(path),
                        step=_part(root/(name+".step"), foot=name=="foot", half=half))
        for prefix, matrix in transforms:
            rows.append(dict(instance=prefix+name+"-1", saved_path=str(path), loaded=str(path),
                             configuration="A", suppressed=False, transform_mm=matrix))

    add("work_seat", "seat", [("", rows[3]["transform_mm"])])
    add("work_contact", "foot", [(r["instance"]+"/", matmul(r["transform_mm"], translate(0, 0, 14)))
                                 for r in rows[:3]])
    panel = reg["contact_panel"] = dict(reg["gauge"], part_no="Panel", min_web_mm=3)
    def study():
        return plan()["work_seat"]["contact"]

    result = study()
    assert result["projected_gap_mm"] == pytest.approx(5)
    assert all(t["direct_reuse"] for t in result["options"])
    assert len(result["matches"]) == 3 and not result["issues"]
    assert len(result["mounting_sites"]) == 12
    assert all(s["web_mm"] == 6.5 and s["seat_depth_mm"] == 5.5 and s["drill_depth_mm"] == 14
               and s["inward"][2] == pytest.approx(-1) for s in result["mounting_sites"])
    trial = result["panel"]
    assert trial["job"]["drawing"]["title_block"]["designer"] == "AI"
    assert [r["station"] for r in trial["projection"]] == [1]*4+[2]*4+[3]*4
    assert trial["length_mm"] == 114+2*half and not trial["production_release"]
    assert len(trial["job"]["part"]["features"]) == (1 if half == 11 else 2)
    assert all(g["type"] == "simple" for g in trial["job"]["part"]["features"])
    reg["contact_thread"] = dict(size="M5", basis="through tap trial")
    threaded = study()["panel"]
    assert threaded["thread"]["count"] == 12 and not threaded["thread"]["verified_by_step"]
    assert all(g["type"] == "tapped" and g["size"] == "M5" for g in threaded["job"]["part"]["features"])
    reg["contact_thread"]["size"] = "M6"
    mismatch = study()["panel"]
    assert "job" not in mismatch and mismatch["issues"] == ["thread_interface_mismatch"]
    reg.pop("contact_thread")
    panel["margin_mm"] = 7
    rejected = study()["panel"]
    assert "foot_overhang" in rejected["issues"] and "job" not in rejected
    panel["margin_mm"] = 13
    panel["built"] = reg["work_seat"]["step"]
    assert study()["panel"]["issues"] == ["export_mismatch"]
    panel.pop("built")
    rows[-1]["transform_mm"][0][3] += .02
    assert study()["issues"] == ["contact_mismatch"]
    rows[-1]["suppressed"] = True
    assert plan()["error"]["code"] == "SPEC_INVALID"
    rows[-1]["suppressed"] = False
    (root/"foot.sldprt").write_text("modified", encoding="utf-8")
    assert plan()["error"]["code"] == "CHECKS_NOT_PASSED"


def test_contact_hardware_screen_checks_other_stations_and_suppression(setup_rows):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    root, rows, reg, plan = setup_rows
    for name, key in [("seat", "work_seat"), ("foot", "work_contact"), ("bolt", "contact_hardware")]:
        path = root/(name+".sldprt")
        path.write_text(name, encoding="utf-8")
        step = root/(name+".step")
        source = (_write(step, BRepPrimAPI_MakeBox(3., 3., 4.).Shape()) if name == "bolt"
                  else _part(step, foot=name == "foot"))
        reg[key] = dict(model=str(path), configuration="A", native_sha256=_sha256(path), step=source)
        for parent in (rows[3:4] if name == "seat" else rows[:3]):
            prefix = "" if name == "seat" else parent["instance"]+"/"
            position = {"foot": (0, 0, 14), "seat": (0, 0, 0), "bolt": (0, 40, 17)}[name]
            rows.append(dict(instance=prefix+name+"-1", saved_path=str(path), loaded=str(path),
                             configuration="A", suppressed=False,
                             transform_mm=matmul(parent["transform_mm"], translate(*position))))

    def check():
        return plan()["work_seat"]["contact"]["hardware"]

    result = check()
    assert result["all_separate"] and result["pairs_checked"] == 36
    rows[-1]["suppressed"] = True
    rows[-3]["transform_mm"] = matmul(rows[1]["transform_mm"], translate(11, 9, 17))
    conflict = check()
    assert not conflict["all_separate"] and not conflict["installation_verified"]
    assert conflict["pairs_checked"] == 24
    hit, = [i for i in conflict["instances"] if i["unresolved_site_indices"]]
    assert hit["instance"] == rows[-3]["instance"] and hit["minimum_box_gap_mm"] == 0
    rows[-2]["configuration"] = "B"
    assert plan()["error"]["code"] == "SPEC_INVALID"


def test_filter_unknown_side_holes_and_unmeasured_stock():
    trial = dict(anchor="middle", first_shift_mm=-17,
                 missing=[dict(pattern_indices=[0, 2], stock=[dict(pattern_index=2, status="outside_bounds")])])
    option, = _options(dict(trials=[trial]), {0, 1})
    assert option["stock"] == {"unchecked": 1} and not option["direct_reuse"]
    assert not option["solid_at_all_new_axes"]


def test_contact_rejects_reversed_bore_or_reused_exit():
    hole = dict(entries_mm=[[0, 0, 5.5]], exits_mm=[[0, 0, 0]], shoulder_face=1, bore_diameter_mm=5.5)
    axis = dict(kind="through", start_local_mm=[0, 0, 0], end_local_mm=[0, 0, -9], diameter_mm=4.2)
    def match(holes):
        return _attach(holes, translate(16, 0, 0), [axis], [16, 0, 0])

    assert len(match([hole])) == 1 and not match([hole, hole])
    axis["end_local_mm"][2] = 9
    assert not match([hole])


def test_unexplained_opposing_rims_are_reported_without_assuming_a_pin():
    matches = {0: dict(normal=[0, 0, 1], point_mm=[18, 0, 7])}
    rim = dict(rim_center_mm=[6, 0, 0], inward=[0, 0, 1], pilot_diameter_mm=3, rim_edges=[1, 2])
    seat = dict(rim, rim_center_mm=[24, 0, 7], inward=[0, 0, -1])
    holes = [rim, dict(rim, rim_center_mm=[0, 0, 0]), dict(rim, rim_center_mm=[5, 0, 3])]
    row, = _other_rims(translate(18, 0, 7), matches, holes, [seat])
    assert row["seat_diameters_mm"] == [3] and not row["function_verified"]
    seat["inward"] = [0, 0, 1]
    assert not _other_rims(translate(18, 0, 7), matches, holes, [seat])[0]["seat_diameters_mm"]
