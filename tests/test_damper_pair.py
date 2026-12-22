import math
from types import SimpleNamespace

import pytest

from cadmcp.damper_pair import DamperPair, _refine, _search, _sector
from cadmcp.ir.assembly_resolve import identity, rotate_xyz, translate
from test_damper_access import access


def profile(**kwargs):
    pair = DamperPair(**(dict(basis="model only", rear_deg=0, front_deg=0, radius_mm=9,
                               reach_mm=43, step_mm=1, steps=20) | kwargs))
    return access(pair=pair, length_mm=75, thickness_mm=2.5, nose_mm=6.8, throat_mm=8.2,
                  swing_deg=10, phase_error_deg=1, withdrawal_mm=20)


AXES = ((0, 0, 0), (14, 0, 0))
FAR = {"fixture": ((90, 80, 70), (95, 85, 75))}


def test_independent_withdrawal_needs_more_than_seated_clearance():
    report = _search(profile(), AXES, FAR)
    assert report["plate_gap_mm"] == 11.5 and not report["human_access_verified"]
    first, intermediate = report["candidates"][:3:2]
    assert first["seated_sphere_gap_mm"] == -4 and not intermediate["clear"]
    near = report["candidates"][-3]
    assert near["seated_sphere_gap_mm"] > 10 and near["swept_sphere_lower_mm"] < 0
    choice = report["selected"]
    assert (choice["rear_mm"], choice["front_mm"]) == (27, 59)
    assert choice["lower_mm"] == pytest.approx(math.hypot(14, 12)-18)
    assert _search(profile(steps=15), AXES, FAR)["selected"] is None
    assert _search(profile(front_deg=180), AXES, FAR)["selected"]["rear_mm"] == 43
    assert _search(profile(front_deg=355, rear_deg=5, steps=0), AXES, FAR)["selected"] is None


def test_sector_covers_quadrant_and_interior_and_swaps_hands():
    s = _sector((1, 2, 3), 355, 11, 27, 20)
    assert s[1][1] == pytest.approx(49)
    r = _search(profile(), AXES, {"peg": ((-1, 26, -1), (1, 28, 1))})
    assert r["selected"]["rear_mm"] == 59 and r["selected"]["front_mm"] == 27
    assert not _search(profile(), AXES, {"wall": ((-2, 40, -1), (16, 65, 1))})["selected"]
    with pytest.raises(ValueError, match="handle"):
        _search(profile(reach_mm=60), AXES, FAR)
    with pytest.raises(ValueError, match="axis"):
        _search(profile(), [(0, 0, 0), (14, 1, 0)], FAR)
    with pytest.raises(ValueError):
        profile(steps=65)


def test_refinement_covers_motion_and_containment():
    pytest.importorskip("OCP")
    from test_guide_travel import box

    assert _refine(AXES[0], 0, 11, 27, 20, box(-2, 10, -2, 4, 5, 4), 9.3) >= 9.3
    for peg in [box(-1, 36, -1, 2, 2, 2), box(-1, 45, 8, 2, 2, 2)]:
        assert _refine(AXES[0], 0, 11, 27, 20, peg, 9.3) < 9.3


def test_pair_requires_both_angles_and_a_matching_shared_nut():
    pytest.importorskip("OCP")
    from cadmcp.damper_access import check_access
    from cadmcp.guide_screw_check import RouteExport
    from cadmcp.learn.step_pair import _mounted
    from cadmcp.locknut_access import _blank
    from test_guide_travel import box
    from test_locknut_access import nut

    def source(name, char):
        return RouteExport(native=name+".SLDPRT", configuration="A", native_sha256=char*64,
                           step=name+".step", sha256=char*64)

    e = SimpleNamespace(reference_frame_mm=identity(), **{
        k: SimpleNamespace(path=k, source=source(k, str(i))) for i, k in enumerate(("seat", "stop", "damper", "collar"))})
    rear, front = nut(), _mounted(nut(), translate(14, 0, 0)[:3])
    q = access(withdrawal_mm=20, saved=source("gauge", "a"))
    gauge = _blank(q, 12.3)
    exemplar = _mounted(rear, rotate_xyz(-30, 0, 0)[:3])

    def run(**kwargs):
        p = profile(rear_deg=90, front_deg=90).pair.model_dump() | kwargs
        arg = access(withdrawal_mm=20, saved=q.saved, pair=p)
        return check_access(arg, e, rear, front, {"barrel": box(-10, -2, -2, 55, 4, 4)},
                            {"seat": ("f", "cfg", identity())}, {},
                            lambda ref, count: [gauge if ref == q.saved else exemplar])

    with pytest.raises(ValueError, match="individually"):
        run(front_deg=91)
    assert run(steps=0)["issues"] == ["paired_access_unproven"]
    trial = dict(part_no="P2", nut=source("nut", "b"))
    plan = run(trial=trial)["pair"]["trial"]
    assert len(plan["files"]) == 3 and len(plan["assembly"]["components"]) == 5
    assert plan["drawing"]["title_block"]["designer"] == "AI"
    exemplar = front
    with pytest.raises(ValueError, match="reference nut"):
        run(trial=trial)


def test_two_occurrences_per_file_need_separate_positions_and_clean_readback():
    from cadmcp.damper_pair import _review

    root = "TwinGauge.SLDASM"
    names = [s+".SLDPRT" for s in ("seat", "nut", "gauge", "nut", "gauge")]
    files = {name: dict(sha256=str(i)*64, configuration="A")
             for i, name in enumerate(names[:3])}
    digests = {root: "a"*64, **{name: f["sha256"] for name, f in files.items()}}
    native = [dict(path=[], definition=root+"|A")]
    locations, components = [], []
    for i, name in enumerate(names):
        label = f"Part{i}"
        row = dict(path=[label], definition=name+"|A")
        native.append(row)
        locations.append(dict(row, matrix_mm=translate(i, 0, 0)))
        components.append(dict(id=label, source="file:"+name, place=dict(offset=[i, 0, 0], rotate=[0]*3)))
    plan = dict(assembly=dict(components=components), files=files)
    capture = dict(ok=True, native=native, native_sha256=digests, configuration="A",
                   suppressed=[], locations=locations)
    check = dict(ok=True, file=root, native_sha256=digests, references=list(files),
                 method="exact", count=0, interferences=[], unconfirmed_interferences=[])
    trial = SimpleNamespace(printed_exports=None, readback=SimpleNamespace(
        configuration="A", assembly_sha256=digests[root]))

    def review():
        return _review(plan, trial, {}, dict(structure=capture, interference=check), None)

    assert len(review()["instances"]) == 5
    check.update(count=1, interferences=[{}])
    with pytest.raises(ValueError, match="interference"):
        review()
    check.update(count=0, interferences=[])
    locations[4]["matrix_mm"] = locations[2]["matrix_mm"]
    with pytest.raises(ValueError, match="placement"):
        review()
