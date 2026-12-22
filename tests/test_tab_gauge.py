import hashlib

import pytest
from pydantic import ValidationError

from cadmcp.tab_gauge import TabGauge, _box, _layout, _measure, _shape, _window, plan_tab_gauge


def sample(name, width_error=.01):
    return dict(part_no=name, width_error_mm=width_error,
                source=dict(native=name+".SLDPRT", native_sha256="a"*64, configuration="Default",
                            step=name+".step", sha256="a"*64))


def request(**updates):
    data = dict(samples=[sample("A"), sample("B")], basis="trial only", part_no="T", revision="01",
                material="AL6061", treatment="trial", slot_error_mm=.005, wear_mm=.005,
                lateral_mm=.005, axial_mm=.2, clearance_mm=.005, reject_mm=.01,
                width_step_mm=.01, pitch_step_mm=1, pitch_error_mm=.1, min_contact_mm=1.5,
                lost_height_mm=.4, length_mm=48, width_mm=16, thickness_mm=3,
                spacing_mm=30, marker_mm=3, web_mm=3, bearing_mm=1.8)
    return TabGauge(**(data | updates))


def pair(q):
    return [(s, dict(width_mm=d, length_mm=2.3, height_mm=2.5, forward_mm=17, support_width_mm=10))
            for s, d in zip(q.samples, (4.4, 4.5))]


def test_limits_include_both_sides_wear_and_discrete_width():
    q = request()
    w = _window(q, pair(q))
    assert (w["min_mm"], w["max_mm"], w["sort_mm"], w["control_mm"]) == (4.435, 4.47, 4.45, 4.55)
    assert w["pitch_mm"] == 3 and w["pass_reserve_mm"] == .015 and w["reject_reserve_mm"] == .02
    assert w["max_equal_width_error_mm"] == .025 and w["max_lateral_mm"] == .0225
    assert not _layout(q, pair(q), w)
    q = request(lateral_mm=.0225)
    assert _window(q, pair(q))["sort_mm"] == 4.47
    q = request(samples=[sample("A", .05), sample("B", .05)])
    assert _window(q, pair(q))["extra_separation_mm"] == .05


@pytest.mark.parametrize("opts,reason", [
    (dict(lateral_mm=.022501), "width_overlap"), (dict(wear_mm=.05), "width_overlap"),
    (dict(width_step_mm=.1), "no_grid_point"), (dict(thickness_mm=1.8), "contact_height"),
    (dict(length_mm=66), "backing_step"), (dict(bearing_mm=3), "seat_width"),
    (dict(spacing_mm=44), "gauge_web"), (dict(width_mm=10), "gauge_web"),
    (dict(marker_mm=12), "gauge_web"),
])
def test_blocks_infeasible_dimensions(opts, reason):
    q = request(**opts)
    w = _window(q, pair(q))
    assert reason in ([w["issue"]] if "issue" in w else _layout(q, pair(q), w))


def test_keep_distinct_numbers():
    with pytest.raises(ValidationError):
        request(part_no="a")


def tab(width, offset=0.):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse

    return BRepAlgoAPI_Fuse(_box(-15, -5, 0, 27, 10, 3),
                            _box(-15, offset-width/2, 3, 2.3, width, 2.5)).Shape()


def test_exclude_noncentred_and_hollow_tabs():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut

    with pytest.raises(ValueError, match="centred"):
        _measure(tab(4.4, .1))
    hole = _box(-14.5, -3, 4, 1, 6, 1)
    with pytest.raises(ValueError, match="voids"):
        _measure(BRepAlgoAPI_Cut(tab(4.4), hole).Shape())


def test_both_tabs_both_slots_and_reversed_readback(tmp_path):
    pytest.importorskip("OCP")
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    def save(shape, ref):
        writer = STEPControl_Writer()
        writer.Transfer(shape, STEPControl_AsIs)
        path = tmp_path/ref.step
        writer.Write(str(path))
        ref.sha256 = hashlib.sha256(path.read_bytes()).hexdigest()

    def load(ref):
        return (tmp_path/ref.step).read_bytes()

    q = request(samples=[sample("B"), sample("A")])
    for s, d in zip(q.samples, (4.5, 4.4)):
        save(tab(d), s.source)
    plan = plan_tab_gauge(q, load)
    assert not plan["issues"] and plan["trial"]["drawing"]["title_block"]["designer"] == "AI"
    from cadmcp.detailing import _view_box, plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part

    trial = plan["trial"]
    layout = plan_part_drawing(DrawingSpec(**trial["drawing"]), resolve_part(PartSpec(**trial["part"])),
                               frame_left_mm=25)
    top, = [_view_box(v) for v in layout.views if v.type == "top"]
    slots = [a for a in layout.dims if a.kind == "callout" and a.ref in ("Sort", "Control")]
    assert len(slots) == 2 and all(a.extra["label"]["text_at"][1] > top[3] + 5 for a in slots)
    assert [s["part_no"] for s in plan["samples"]] == ["A", "B"]
    assert [t["overlap_mm3"] for t in plan["checks"]] == pytest.approx([0, 0, .2875, 0], abs=1e-7)
    assert not any(plan[k] for k in ("identity_verified", "production_release", "motion_authorized",
                                    "purchase_authorized"))
    q.readback = q.samples[0].source.model_copy(update={"step": "g.step"})
    w = plan["window"]
    save(_shape(q, w), q.readback)
    assert plan_tab_gauge(q, load)["readback"]["matched"]
    save(_shape(q, dict(w, sort_mm=w["control_mm"], control_mm=w["sort_mm"])), q.readback)
    wrong = plan_tab_gauge(q, load)
    assert wrong["issues"] == ["gauge_geometry"] and wrong["trial"] is None
    assert wrong["readback"]["source_mm3"] == pytest.approx(wrong["readback"]["rebuilt_mm3"])
