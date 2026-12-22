import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, translate
from cadmcp.learn.pair_learning import PairLearning, plan_pair_learning


def member(path, code, pose, configuration="std"):
    return dict(instance=path, sha256=code*64, configuration=configuration, pose=pose)


def station(name, base, x=8, angle=0):
    local = matmul(translate(x, 2, 0), rotate_xyz(0, angle, 0))
    return [member(name+"/base", "a", base), member(name+"/cover", "b", matmul(base, local))]


def capture(source, members, root=False):
    return dict(source=source, members=members, assembly_sha256="d"*64, configuration="run",
                evidence="saved_display", pair_at_root=root)


def run(*caps):
    ref = capture("ref", station("sample", identity()))
    return plan_pair_learning(PairLearning(reference=ref, anchor="sample/base", candidates=caps))


def test_changed_pair_is_studied_once_even_across_rotated_stations():
    rotated = matmul(translate(12, 30, -10), rotate_xyz(30, -48, 70))
    a = station("load", rotated) + station("line/press", rotated, 8.25)
    b = station("test", identity(), 8.25) + station("out", rotated, 8, 2)
    r = run(capture("A", a), capture("B", b))
    assert r["counts"] == dict(reuse=1, study=2, await_result=1, verify_input=0)
    original, shifted, repeated, tilted = r["comparisons"]
    assert original["reuse_from"]["source"] == "ref"
    assert shifted["origin_change_mm"] == pytest.approx([.25, 0, 0])
    assert repeated["reuse_from"]["mate"] == "line/press/cover"
    assert repeated["fingerprint"] == shifted["fingerprint"]
    assert tilted["angle_deg"] == pytest.approx(2)
    assert len(r["study"]) == 2 and r["design_checks_required"]
    assert not r["process_state_verified"] and not r["production_release"] and not r["source_verified"]


def test_versions_and_siblings_never_cross_pair():
    a = station("left", identity())
    b = station("right", identity())
    a[1]["configuration"] = "other"
    b[1]["sha256"] = "f"*64
    r = run(capture("A", a+b+[member("elsewhere/other", "b", identity())]))
    assert not r["comparisons"] and r["counts"]["verify_input"] == 5
    assert {x["reason"] for x in r["unresolved"]} == {
        "missing_anchor", "no_unique_mate", "unknown_version_or_configuration"}


def test_ambiguous_instances_and_unconfirmed_root_are_not_guessed():
    root = [member("base", "a", identity()), member("cover", "b", translate(8, 2, 0))]
    assert run(capture("A", root, True))["counts"]["reuse"] == 1
    for code in ("a", "b"):
        parts = station("group", identity())+[member("group/spare", code, identity())]
        r = run(capture("A", root+parts))
        assert not r["comparisons"] and r["counts"]["verify_input"] == 5


def test_two_variant_mates_remain_distinct_at_identical_transforms():
    parts = station("group", identity())+[member("group/other", "c", translate(8, 2, 0))]
    r = plan_pair_learning(PairLearning(reference=capture("ref", parts), anchor="group/base",
                                        candidates=[capture("A", parts)]))
    assert r["counts"]["reuse"] == 2
    assert len({row["fingerprint"] for row in r["comparisons"]}) == 2


@pytest.mark.parametrize("path", ["group/Base", "group/base/child", "/other", "group//x", "group/../x"])
def test_reject_unreliable_paths(path):
    with pytest.raises(ValidationError):
        run(capture("A", station("group", identity())+[member(path, "c", identity())]))


def test_invalid_frames_and_repeated_references():
    with pytest.raises(ValidationError):
        run(capture("A", [member("a", "a", [[0]*4]*4)]))
    repeated = station("ref", identity())+[member("ref/clone", "a", identity())]
    with pytest.raises(ValidationError, match="distinct part"):
        PairLearning(reference=capture("ref", repeated), anchor="ref/base", candidates=[capture("a", repeated)])


def test_offline_deltas_can_run_while_cad_is_busy(monkeypatch):
    from types import SimpleNamespace
    from cadmcp.face_probe import FaceProbe, ProbeReadback, compare
    from cadmcp.gateway import server
    from cadmcp.learn.delta import StudyUnit

    monkeypatch.setattr(server, "_jobs", SimpleNamespace(running=lambda: SimpleNamespace(id="1", tool="build")))
    monkeypatch.setattr(server, "_run_on_service_thread", lambda *args: pytest.fail("must not queue a CAD call"))
    ref = capture("ref", station("sample", identity()))
    request = PairLearning(reference=ref, anchor="sample/base", candidates=[capture("copy", ref["members"])])
    assert server.cad_plan_pair_learning(request)["counts"]["reuse"] == 1
    unit = StudyUnit(source="A", items={"size": dict(method="diameter", configuration="1", sha256="a"*64)})
    assert server.cad_plan_learning_delta([unit], [unit])["counts"]["reuse"] == 1
    probe = FaceProbe(native_sha256="a"*64, step_sha256="b"*64, configuration="std", normal=[0, 0, 1],
                      samples=[dict(center_mm=[0, 0, 0], expected_radius_mm=3)])
    prior = ProbeReadback(ok=True, **compare(probe, [[3, 0, 0]], .01))
    assert server.cad_plan_face_delta(probe, probe, prior, .01)["measure"] is None
    assert server.cad_measure_face_clearance("part.SLDPRT", probe, .01)["error"]["code"] == "TARGET_BUSY"
