import math
from itertools import product

import pytest

from cadmcp.changeset import _sha256
from cadmcp.drill_fixture import Contact, _corners
from cadmcp.drill_route import plan_drill_route
from cadmcp.gateway import server
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_drill_route import bound, request, setup, source


def layout(*, error=0., area=7., only=False, other=13):
    row = setup(bound())
    row["bounds"].clear()
    row["contacts"] = dict(pads={}, clamps={})
    for name, x, y in [("A", -16, -10.5), ("B", other, -10.5), ("C", 1, 10), ("L", -5.5, -6.5), ("R", 7, -6.5)]:
        if only and name == "R":
            continue
        pad = name in "ABC"
        row["bounds"][name] = bound(x-2.7, y-2.7, x+2.7, y+2.7, -13.45 if pad else 4)
        row["contacts"]["pads" if pad else "clamps"][name] = dict(
            center_mm=[x, y], diameter_mm=3.4, area_min_mm2=area if pad else 7, error_mm=error,
            mean_limit_mpa=10, capacity_n=75)
    return row


def loaded(setups=None, **changes):
    loads = dict(basis="test", weight_n=[10, 10], centroid_mm=[0, 0], centroid_error_mm=0,
                 thrust_n=[-6, 30], moment_abs_nmm=[0, 0], minimum_reaction_n=1,
                 clamp_range_n=[2, 55], clamp_error_n=0, increment_n=1, edge_reserve_mm=.2)
    return request(loads=loads | changes, radial_error_mm=0, setups=setups or dict(normal=layout()))


def screen(req):
    return plan_drill_route(source()[0], "Points", req)


def test_reactions_against_independent_force_and_moment_balance():
    report = screen(loaded())
    assert report["comparison"]["preferred"] == ["normal"]
    fixture = report["setups"]["normal"]["fixture"]
    assert fixture["status"] == "vertical_screen_passed"
    f = fixture["trial_per_clamp_n"]
    reactions = []
    for x, thrust in product([-9.5, 9.5], [-6, 0, 30]):
        total = 10 + thrust + 2*f
        # 绕 y=-10.5 取矩求 C，再绕 x=0 取矩分配 A、B
        c = (10.5*(10+thrust) + 2*f*4)/20.5
        b = (16*(total-c) + x*thrust + 1.5*f - c)/29
        reactions.append((total-b-c, b, c))
    for name, cases in zip("ABC", zip(*reactions)):
        row = fixture["reactions"][name]
        assert row["minimum_n"] == pytest.approx(min(cases))
        assert row["maximum_n"] == pytest.approx(max(cases))
        assert row["mean_max_mpa"] == pytest.approx(max(cases)/7)
    assert not fixture["production_release"]


def test_contact_peak_and_reverse_thrust_block_promising_route():
    too_small = layout(area=1.)
    too_small["residual_risk"] = 0
    r = screen(loaded(dict(cheap=too_small, remaining=layout())))
    assert r["comparison"]["preferred"] == ["remaining"]
    assert r["setups"]["cheap"]["status"] == "fixture_conflict"
    assert "visits" not in r["setups"]["cheap"]
    assert not screen(loaded(thrust_n=[-160, 30]))["comparison"]["preferred"]
    assert screen(loaded(increment_n=100))["setups"]["normal"]["fixture"]["status"] == "no_grid_setting"


def test_independent_tip_and_pad_errors_narrow_window():
    nominal = screen(loaded())["setups"]["normal"]["fixture"]
    req = loaded(dict(normal=layout(error=.2)), clamp_error_n=1, moment_abs_nmm=[5, 10])
    spread = screen(req)["setups"]["normal"]["fixture"]
    assert spread["support_corner_count"] == 64
    assert spread["lower"]["command_n"] > nominal["lower"]["command_n"]
    assert spread["upper"]["command_n"] < nominal["upper"]["command_n"]
    assert spread["trial_per_clamp_n"] % req.loads.increment_n == 0
    pads = list(req.setups["normal"].contacts.pads.values())
    pads[2].center_mm = (1, -10.4)
    assert not _corners(pads)


def test_land_and_required_bound_are_independent_of_route():
    edge = screen(loaded(dict(normal=layout(other=21.8))))["setups"]["normal"]["fixture"]
    assert edge["status"] == "contact_conflict" and edge["land_margin_mm"]["B"] < 0
    req = loaded()
    req.setups["normal"].bounds.pop("A")
    with pytest.raises(ValueError, match="cover contact"):
        screen(req)
    with pytest.raises(ValueError, match="loads and contacts"):
        request(setups=dict(normal=layout()))
    with pytest.raises(ValueError, match="effective area"):
        Contact(**layout(area=math.pi*3)["contacts"]["pads"]["A"])
    with pytest.raises(ValueError, match="top entry"):
        plan_drill_route(source("bottom")[0], "Points", loaded())


def test_fixture_from_workspace_requires_same_part_and_passed_loads(svc, monkeypatch):
    monkeypatch.setattr(server, "_svc", svc)
    svc.change_begin("Fixture")
    path = svc._session().work/"TestBlock.SLDPRT"
    path.write_bytes(b"fixture part")
    trial = dict(workpiece=dict(file=path.name, sha256=_sha256(path)), part_no="S1", revision="T1",
                 pad_height_mm=5.5, tip_height_mm=3.5)
    req = loaded()
    req = type(req)(**(req.model_dump() | dict(fixture_drawing=trial)))
    part = source()[0]
    r = server.cad_plan_drill_route(part, "Points", req)
    output = r["fixture_trial"]
    assert len(output["parts"]) == 2 and not output["production_release"]
    asm = AssemblySpec(**output["assembly"])
    assert len(asm.components) == 6 and asm.components[0].source == "file:"+path.name
    assert [c.place.offset[2] for c in asm.components[1:]] == [-5.5, -5.5, -5.5, 13.5, 13.5]
    assert DrawingSpec(**output["drawing"]).title_block["designer"] == "AI"
    assert [s["title_block"]["Quantity"] for s in output["gauge_drawings"]] == ["3", "2"]
    req.loads.thrust_n = (-300, 1000)
    assert "fixture_trial" not in server.cad_plan_drill_route(part, "Points", req)
    path.write_bytes(b"stale")
    assert "digest" in server.cad_plan_drill_route(part, "Points", req)["error"]["message"]


def test_detail_quantity_separates_diameters_and_contact_roles():
    req = loaded()
    req.setups["normal"].contacts.pads["C"].diameter_mm = 4.2
    drawing = dict(workpiece=dict(file="TestBlock.SLDPRT", sha256="a"*64), part_no="V1", revision="T2",
                   pad_height_mm=5.5, tip_height_mm=3.5)
    out = screen(type(req)(**(req.model_dump() | dict(fixture_drawing=drawing))))["fixture_trial"]
    sizes = {}
    for part, sheet in zip(out["parts"], out["gauge_drawings"], strict=True):
        spec = DrawingSpec(**sheet)
        model = resolve_part(PartSpec(**part))
        assert spec.model == model.name and "views" not in sheet
        plan = plan_part_drawing(spec, model, frame_left_mm=25)
        sizes[spec.model] = (spec.title_block["Quantity"], {d.axis: d.text for d in plan.dims})
    assert sizes == {"FixturePad1": ("2", {"x": "Φ3.4", "z": "5.5"}),
                     "FixturePad3": ("1", {"x": "Φ4.2", "z": "5.5"}),
                     "FixtureTip1": ("2", {"x": "Φ3.4", "z": "3.5"})}
