import base64
import math

import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.stepped_plate import export_stepped_plate
from cadmcp.render_svg import _plate_outline, _shoulder_spans
from test_adjuster_relief import invoke, site


@pytest.fixture
def rear(site, tmp_path):
    from cadmcp.learn.slot_bridge import _box
    from cadmcp.learn.step_access import _cylinder
    from cadmcp.learn.step_change import _cut_shape
    from test_module_board import _write

    s = _box(-40, 40, -90, 0, 0, 15)
    for tool in [_box(-20, 20, -91, -45, -1, 16), _box(-41, 41, -91, -55, 12, 16),
                 _cylinder((30, -75, 0), (0, 0, 1), 2.1, -1, 16),
                 _cylinder((-31, -25, 0), (0, 0, 1), 2.1, -1, 16)]:
        s = _cut_shape(s, tool)
    site["board"] = _write(tmp_path/"rear.step", s)
    return dict(relief=site, stock_kind="stepped_polygon", title="试验板", project="Trial",
                part_no="TEST-01", material="Q235A", material_density_kg_m3=7850,
                surface_treatment="待定", threads=[dict(size="M5", basis="drawing", centers_mm=[[30, -75]])])


def test_dual_level_recovery_and_matching_pilot_is_not_enough(rear, svc):
    from cadmcp.adapters.solidworks.open_slot import planned
    from cadmcp.detailing import plan_part_drawing

    r = invoke("cad_design_adjuster_plate", request=rear)
    assert r["ok"] and r["jobs"] and not r["issues"], r
    assert not r["native_verified"] and not r["thread_verified"] and not r["production_release"]
    job, = r["jobs"]
    spec = PartSpec(**job["part"])
    part = resolve_part(spec)
    (tap,) = [h for h in part.holes if h.type == "tapped"]
    assert tap.instances[0].uv == (-30, -30)
    assert sum(h.type == "simple" for h in part.holes) == 1
    assert _shoulder_spans(_plate_outline(part), -10) == [(-40, -20), (20, 40)]
    assert len(planned(plan_part_drawing(DrawingSpec(**job["drawing"]), part), part)) == 1
    assert r["stock"]["volume_mm3"] == pytest.approx((80*90-40*45)*15-40*35*3-27*math.pi*2.1**2)
    assert r["rebuilt"]["through_count"] == 2 and r["rebuilt"]["step_depth_mm"] == 3
    raw = base64.b64decode(r["rebuilt"]["step_base64"])
    assert export_stepped_plate(part, raw)["passed"]
    spec.parameters["SlotX"] += 1
    wrong = export_stepped_plate(resolve_part(spec), raw)
    assert not wrong["passed"] and abs(wrong["difference"]["volume_delta_mm3"]) < 1e-6
    assert wrong["difference"]["added"]["volume_mm3"] > 0 and not svc.sessions


@pytest.mark.parametrize("fault", ["wrong_size", "missing", "duplicate"])
def test_registration_requires_exact_source_and_pitch(rear, fault):
    group, = rear["threads"]
    if fault == "wrong_size":
        group["size"] = "M6"
    if fault == "missing":
        group["centers_mm"][0][0] += .25
    if fault == "duplicate":
        rear["threads"].append(group.copy())
    assert invoke("cad_design_adjuster_plate", request=rear)["error"]["code"] == "SPEC_INVALID"


def test_concave_rounds_local_stock_and_slot_have_analytic_volume():
    pytest.importorskip("OCP")
    from cadmcp.learn.plate_bore_map import plate_bore_map

    points = [(-40, -45), (-20, -45), (-20, 0), (20, 0), (20, -45), (40, -45), (40, 45), (-40, 45)]
    spec = PartSpec(name="Plate", part_no="TEST-02", title="Fork", material="Q235",
                    base=dict(type="extrude", thickness=15, profile=dict(shape="polygon", points=points)),
                    features=[dict(feature="pocket", name="Step", face="bottom", depth=3,
                                   profile=dict(shape="rect", width=82, height=36, center=[0, -28])),
                              dict(feature="hole", type="slot", name="Adjust", size=5, slot_length=8,
                                   slot_angle=90, positions=[[-30, -30]]),
                              dict(feature="fillet", name="Corner", size=3, edges="points",
                                   points=[[-40, -45, 9], [-20, 0, 7.5]])])
    part = resolve_part(spec)
    r = export_stepped_plate(part)
    delta = 9*(1-math.pi/4)
    assert r["volume_mm3"] == pytest.approx((80*90-40*45)*15-(40*35-delta)*3-12*(40+6.25*math.pi))
    assert len(_plate_outline(part)) > len(points)
    raw = base64.b64decode(r["step_base64"])
    slot, = plate_bore_map(raw)["slots"]
    assert slot["span_mm"] == pytest.approx((3, 15))
    assert slot["angle_deg"] == pytest.approx(90)
    spec.features[-1].points[0] = (-40, -45, 7.5)
    with pytest.raises(ValueError):
        export_stepped_plate(resolve_part(spec))


def test_inward_search_respects_mirrors_and_neighbour_thread_envelope():
    from cadmcp.slot_insets import screen_insets

    points = [(-50, -50), (-25, -50), (-25, 0), (25, 0), (25, -50), (50, -50), (50, 50), (-50, 50)]
    spec = PartSpec(name="Plate", part_no="TEST-03", title="Fork", material="Q235",
                    base=dict(type="extrude", thickness=12, profile=dict(shape="polygon", points=points)),
                    features=[dict(feature="pocket", name="Step", face="bottom", depth=2,
                                   profile=dict(shape="rect", width=102, height=41, center=[0, -30.5])),
                              dict(feature="hole", type="slot", name="Slot", size=6, slot_length=8,
                                   positions=[[-41, -30], [41, -30]]),
                              dict(feature="hole", type="tapped", name="Tap", size="M5",
                                   positions=[[27.5, -30], [-27.5, -30]])])
    part = resolve_part(spec)
    r = screen_insets(part)
    assert not r["applied"] and not r["travel_verified"] and not r["mate_verified"]
    assert r["offsets_mm"] == [1.] and r["initial"]["limiting_wall_mm"] == 2.
    assert len(r["nominal_thread_warnings"]) == 2
    assert part.holes[0].instances[0].uv == (-41, -30)
    spec.features[1].positions.pop()
    assert not screen_insets(resolve_part(spec))["pattern_tested"]
