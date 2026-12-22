import pytest

pytest.importorskip("OCP")  # 须在导入几何模块之前

from cadmcp.bank_reversal import BankGuides
from cadmcp.ir.assembly_resolve import translate
from cadmcp.learn.bank_guides import _aligned, _intervals, fit_guides
from test_guide_travel import box
from test_rest_slide import solids, source  # noqa: F401


def _axis():
    return dict(follower_at_retract_mm=-1.8, follower_at_extend_mm=34.4,
                follower_range_mm=[-2.1, 34.7])


def test_driven_endpoints_do_not_bound_free_play(solids):
    block, rail = solids
    result = _intervals(-6.5, -1, _axis(), 33., block, rail, 14.)
    assert result["working"]["end_gaps_mm"] == pytest.approx([15.15, 35.15])
    assert result["driven"]["end_gaps_mm"] == pytest.approx([13.75, 33.35])
    assert result["free"]["end_gaps_mm"] == pytest.approx([13.45, 33.05])
    assert result["free"]["shortfall_mm"] == pytest.approx([.55, 0.])
    assert result["rod_window_mm"][1] == pytest.approx(35.95)
    mirrored = _intervals(-19.5, 1, _axis(), 33., block, rail, 14.)
    assert mirrored["free"]["end_gaps_mm"] == pytest.approx([33.05, 13.45])
    assert mirrored["rod_window_mm"] == pytest.approx(result["rod_window_mm"])
    assert _intervals(-6.5, -1, _axis(), 33., block, rail, 44.)["rod_window_mm"] is None


def _example(solids):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from cadmcp.learn.bench_export import _roundtrip
    from cadmcp.learn.step_access import _cylinder

    def bore(shape, x, z, radius, y):
        tool = _cylinder((x, 0., z), (0., 1., 0.), radius, y, 22.)
        return BRepAlgoAPI_Cut(shape, tool).Shape()

    block, rail = solids
    backing = box(-16, -5, -61, 32, 5, 100)
    for z in (-50., -25., 0., 25.):
        rail = bore(bore(rail, 0., z, 1.75, -1.), 0., z, 3., 1.5)
        backing = bore(backing, 0., z, 1.25, -6.)
    fork = box(-15, 13, -23, 30, 5, 40)
    for x in (-10., 10.):
        for z in (-10.5, 4.5):
            fork = bore(fork, x, z, 1.7, 12.)
    mounts = [dict(occurrence="A", backing="base", rail_pose_mm=translate(0, 0, 0),
                   block_pose_mm=translate(0, 0, -3.))]
    spec = BankGuides(basis="test", rail=source("rail", "1"), block=source("block", "2"),
                      mounts=mounts, end_reserve_mm=.5, max_offset_mm=.01, rail_count=4,
                      rail_counterbore_mm=6., rail_clearance_mm=3.5, backing_pilot_mm=2.5,
                      block_bore_mm=3., fork_clearance_mm=3.4)
    drives = [dict(occurrence="A", followers=["fork"], fork="fork", axis=(0., 0., -1.),
                   working_range_mm=[1.8, 34.8], rod="rod", nut="nut", housing="housing")]
    data = [_roundtrip({"part": s})[1] for s in (rail, block)]
    return spec, data, dict(base=backing, fork=fork), drives, [_axis()]


def test_install_and_recheck_from_extended_position(solids):
    from cadmcp.learn.bank_stroke import _move
    from cadmcp.learn.bench_export import _roundtrip

    spec, data, items, drives, axes = _example(solids)
    report = fit_guides(spec, data, items, drives, axes)
    assert report["nominal_clear"]
    assert len(report["axes"][0]["rail_holes"]) == len(report["axes"][0]["block_holes"]) == 4
    for k in ("fork", "block/0"):
        items[k] = _move(items[k], (0., 0., -34.4))
    end, _ = _roundtrip(items)
    back = fit_guides(spec, None, end, drives, axes, extended=True)
    assert back["nominal_clear"]
    assert back["axes"][0]["ranges"]["free"]["end_gaps_mm"] == pytest.approx([16.95, 29.55])
    spec.end_reserve_mm = 18.
    rejected = fit_guides(spec, None, end, drives, axes, extended=True)
    assert not rejected["nominal_clear"]
    assert rejected["axes"][0]["profile"]["status"] == "end_reserve"
    end["fork"] = _move(end["fork"], (0., 0., .05))
    with pytest.raises(ValueError, match="installation hole"):
        fit_guides(spec, None, end, drives, axes, extended=True)


def test_reject_rail_error_and_wrong_axis(solids):
    spec, data, items, drives, axes = _example(solids)
    spec.rail_clearance_mm = 3.2
    with pytest.raises(ValueError, match="shoulder ring"):
        fit_guides(spec, data, items.copy(), [drives[0].copy()], axes)
    spec.rail_clearance_mm = 3.5
    drives[0]["axis"] = (1., 0., 0.)
    with pytest.raises(ValueError, match="parallel"):
        fit_guides(spec, data, items.copy(), [drives[0].copy()], axes)
    with pytest.raises(ValueError, match="reused"):
        _aligned([(1., 0.), (1.01, 0.)], [(1., 0.)], .02)
