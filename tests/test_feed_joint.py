"""An inboard joint must match the uncut support and both measured entries."""
import math

import pytest
from pydantic import ValidationError

pytest.importorskip("OCP")

from cadmcp.feed_joint import FeedJoint, _blank, _pedestal, _stand_part, trial_feed_joint
from cadmcp.ir.assembly_resolve import translate
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.socket_head import socket_head
from cadmcp.learn.step_pair import _mounted, _volume
from test_feed_index import index, station
from test_trial_feed_seat import config


def request(**updates):
    return FeedJoint(**(dict(basis="fictitious isolated carrier", feed=config(indexing=index()),
        floor_pitch_mm=24., stand_no="Stand01", assembly_no="Assembly01", stand_material="AL6061",
        rise_mm=28., step_mm=3., bevel_mm=1.5, thread="M4", tap_mm=10, pilot_mm=13,
        point_deg=118, wall_mm=2., entry_loss_mm=.5, runout_mm=.5,
        min_engagement_mm=5., axial_stack_mm=.2, radial_stack_mm=.1,
        tool_diameter_mm=10, tool_neck_mm=1., tool_reach_mm=40,
        screws=[dict(code=f"S{i}", file=f"screw{i}", sha256=c*64, full_start_mm=1., tip_loss_mm=.5)
                for i, c in [(12,"d"), (16,"e")]]) | updates))


def pedestal():
    spec = _stand_part(40, 60, 12, 28, 3, 1.5, [8, 32], "Stand01", "AL6061", "M4", 10, 13, 118)
    return _mounted(_blank(resolve_part(spec)), translate(-42., 0., -20.)[:3])


def test_installed_volume_depth_and_driver():
    q = request()
    work, parts = station()
    parts["platform"] = pedestal()
    for n in (12, 16):
        parts[f"screw{n}"] = socket_head(4., n, 7., 4., head_chamfer=.2, tip_chamfer=.3,
                                          key_width=3., key_depth=1.9, key_point=.8, bottom="relieved")
    r = trial_feed_joint(q, work, lambda ref: parts[ref.file])
    assert r["axes_yz_mm"] == [(0, -12), (0, 12)]
    assert r["pedestal"]["rules"]["passed"] and r["pedestal"]["source_matches"]
    assert r["bearing"]["area_mm2"] == pytest.approx(12*40-2*math.pi*2.25**2)
    rows = r["seat"]["trial"]["plate"]["mount_readback"]
    assert len(rows) == 2 and all(v["web_mm"] == pytest.approx(5.5) for v in rows)
    assert all(v["recess_depth_mm"] == pytest.approx(4.5) for v in rows)
    ok, long = r["candidates"]
    assert ok["layout"]["solid_count"] == 12 and not ok["issues"]
    assert ok["full_thread_lower_mm"] == pytest.approx(5.3)
    assert all("Product" in site["tool_overlap_mm3"] for site in ok["sites"])
    assert "tap_mm" in long["issues"] and long["margins"]["pilot_mm"] > 0
    assert "layout" not in long
    bundle = r["preflight_input"]
    assert bundle["assembly_drawing"]["title_block"]["designer"] == "AI"
    assert [v["entry_mm"] for v in bundle["required_mounting_sites"]] == [[30, 0, 8], [30, 0, 32]]
    assert not r["preferred"] and not r["jobs"] and not r["production_release"]


def test_recover_step_and_subtract_two_isolated_end_chamfers():
    q = request()
    report, _, h = _pedestal(q, pedestal())
    assert report["stations_mm"] == [8, 32]
    cut = 2*math.pi*(h.drill/2)**2*(13+h.drill_point_depth/3)
    expected = (60*12-32*3)*40 - 9*1.5**2
    assert _volume(pedestal()) == pytest.approx(expected)
    from cadmcp.ir import PartSpec
    p = resolve_part(PartSpec.model_validate(report["spec"]["part"]))
    assert p.volume_mm3 == pytest.approx(expected-cut, abs=1e-6)


@pytest.mark.parametrize("change", [dict(bevel_mm=1.6), dict(step_mm=2.9), dict(rise_mm=27)])
def test_different_source_cannot_be_drilled(change):
    with pytest.raises(ValueError, match="reconstructed blank"):
        _pedestal(request(**change), pedestal())


def test_side_taps_need_a_separate_chamfer_envelope():
    from cadmcp.ir.side_drills import side_drill_clearances

    spec = _stand_part(40, 60, 12, 28, 3, 1.5, [8, 32], "Stand01", "AL6061", "M4", 10, 13, 118)
    post = resolve_part(spec)
    assert len(side_drill_clearances(post)) == 2
    # Move an end finish away from the edge midpoint. A disjoint horizontal
    # cutting prism can no longer be proved from the available references.
    post.finishes[0]["edge_points"][0] = (-30., 0., 0.)
    assert side_drill_clearances(post) == []


def test_tool_body_cannot_follow_the_small_socket_into_the_recess():
    from cadmcp.feed_joint import _tool
    from cadmcp.feed_seat import _part
    from cadmcp.learn.channel_export import channel_solid

    q = request(tool_neck_mm=.25)
    part = resolve_part(_part(q.feed, 21, 24))
    plate = _mounted(channel_solid(part), [[0., 0., 1., -12.], [0., -1., 0., 0.], [1., 0., 0., 0.]])
    hit = _tool(q, (-6.5, 0., -12.), dict(head_height_mm=4., head_diameter_mm=7.), {"Plate": plate})
    assert hit["Plate"] > 0


@pytest.mark.parametrize("change", [dict(floor_pitch_mm=41), dict(stand_no="TEST-01"),
                                     dict(tap_mm=13), dict(axial_stack_mm=.01),
                                     dict(guides=[dict(overhang_mm=6, outside_mm=4, length_mm=6)])])
def test_inconsistent_evidence_and_missing_stock(change):
    with pytest.raises(ValidationError):
        request(**change)
