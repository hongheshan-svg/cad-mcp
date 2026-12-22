from io import BytesIO
from types import SimpleNamespace

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.learn.cycle_solids import _partition
from cadmcp.translation_cycle import TranslationCycle, plan_translation_cycle
from test_translation_cycle import example


def check(start, end, distance, *, timing="independent", budget=65, gap=.5):
    spec = SimpleNamespace(timing=timing, sample_limit=budget, resolution_mm=.0625, distance_error_mm=.001)

    def sample(offsets):
        return dict(distance_mm=distance(*offsets), largest_body_overlap_mm3=0., conflicts=[])

    return _partition(spec, start, end, gap, sample)


def test_continuous_tail_is_conservative_and_does_not_erase_start_contact():
    r = check([[0]*3]*2, [[-2, 0, 0], [0]*3], lambda a, b: abs(a[0]-b[0]))
    assert r["status"] == "below_clearance"
    assert .501 <= -r["separated_tail"]["offsets_mm"][0][0] <= .565
    assert r["separated_tail"]["lower_mm"] >= .5
    assert any(c["status"] == "unresolved" for c in r["cells"])
    assert sum(c["progress_ranges"][0][1]-c["progress_ranges"][0][0] for c in r["cells"]) == 1


def test_equal_displacements_and_lag_are_different_domains():
    start, end = [[0]*3]*2, [[2, 0, 0]]*2

    def distance(a, b):
        return abs(1+b[0]-a[0])

    r = check(start, end, distance, timing="synchronized")
    assert r["status"] == "separated" and r["sample_count"] == 3
    assert r["separated_tail"]["from_progress"] == 0
    r = check(start, end, distance)
    assert r["status"] == "below_clearance" and r["progress_dimensions"] == 2
    assert r["separated_tail"] is None
    areas = []
    for c in r["cells"]:
        (x, u), (y, v) = c["progress_ranges"]
        areas.append((u-x)*(v-y))
        if c["status"] == "separated":
            assert max(0, 1+2*y-2*u, 2*x-1-2*v) >= .5
    assert sum(areas) == 1


def test_budget_exhaustion_does_not_certify_an_unsampled_collision():
    r = check([[0]*3]*2, [[8, 0, 0], [0]*3], lambda a, b: abs(a[0]-2), budget=3)
    assert r["status"] == "unresolved" and r["separated_tail"] is None
    assert all(s["status"] == "separated" for s in r["samples"])
    assert all(c["status"] == "budget_exhausted" for c in r["cells"])


def export(tmp_path, name, width=1):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    stream = BytesIO()
    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(float(width), 1., 1.).Shape(), STEPControl_AsIs)
    writer.WriteStream(stream)
    step, native = tmp_path/(name+".step"), tmp_path/(name+".SLDPRT")
    step.write_bytes(stream.getvalue())
    return dict(native=str(native), native_sha256=_sha256(native), configuration="part",
                step=str(step), sha256=_sha256(step))


def request(tmp_path):
    q, snap = example(tmp_path, dict(A=[0, 0, 0], B=[2, 0, 0]), dict(A=[4, 0, 0], B=[0]*3))
    q["solids"] = dict(stage="move", paths=["A", "B"], exports=[export(tmp_path, k) for k in "AB"],
                       distance_error_mm=.001, resolution_mm=.125, sample_limit=33,
                       pair_trial=dict(prefix="Bench", revision="T1"))
    return q, snap


def test_native_digest_bound_step_overlap_and_spec_replay(tmp_path, monkeypatch):
    q, _ = request(tmp_path)
    monkeypatch.setattr(server, "_svc", SimpleNamespace(policy=SimpleNamespace(check_read=lambda p: None)))
    r = server.cad_plan_translation_cycle(TranslationCycle(**q))
    assert r["ok"] and not r["motion_authorized"]
    result = r["stages"]["move"]["solids"]
    assert result["status"] == "overlap" and result["body_counts"] == [1, 1]
    samples = result["samples"]
    assert samples[0]["distance_mm"] == samples[-1]["distance_mm"] == 1.
    assert max(s["largest_body_overlap_mm3"] for s in samples) == pytest.approx(1.)
    poses = result["pair_trial"]["poses"]
    assert poses.keys() == {"Sample", "Tail", "End"}
    for key, pose in poses.items():
        a, b = AssemblySpec(**pose["assembly"]).components
        assert b.place.offset == (2, 0, 0)
        assert a.place.offset[0] == pose["offsets_mm"][0][0]
        if key == "Sample":
            assert a.place.offset == b.place.offset
        assert DrawingSpec(**pose["drawing"]).title_block["designer"] == "AI"
    (tmp_path/"B.step").write_bytes(b"changed")
    assert not server.cad_plan_translation_cycle(TranslationCycle(**q))["ok"]


@pytest.mark.parametrize("fault", ["digest", "config", "bounds", "duplicate", "stage", "same"])
def test_no_silent_substitution(tmp_path, fault):
    q, snap = request(tmp_path)
    spec = q["solids"]
    if fault == "digest":
        spec["exports"][0]["native_sha256"] = "a"*64
    elif fault == "config":
        spec["exports"][0]["configuration"] = "alternate"
    elif fault == "bounds":
        spec["exports"][0] = export(tmp_path, "A", 2)
    elif fault == "duplicate":
        spec["exports"][1] = spec["exports"][0]
    elif fault == "same":
        spec["paths"] = ["A", "A"]
    else:
        spec["stage"] = "other"
    with pytest.raises(ValueError):
        plan_translation_cycle(q, snap, lambda ref: (tmp_path/ref.step).read_bytes())


def test_shared_interior_conflict_stays_open(tmp_path, monkeypatch):
    from cadmcp.learn import step_pair

    q, snap = request(tmp_path)

    def conflict(*args):
        raise step_pair.ConflictingZero(dict(point_mm=[.5, .5, .5]))

    monkeypatch.setattr(step_pair, "_common", conflict)
    r = plan_translation_cycle(q, snap, lambda ref: (tmp_path/ref.step).read_bytes())
    result = r["stages"]["move"]["solids"]
    assert result["status"] == "conflicting_zero" and result["separated_tail"] is None
    assert all(v["distance_mm"] is None and v["conflicts"] for v in result["samples"])
