from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.face_probe import FaceProbe, ProbeReadback, compare, plan_probe, probe_delta
from cadmcp.gateway.service import CadService, Target


def test_only_measure_changed_unresolved_or_now_out_of_tolerance_points():
    def sample(y, radius=3):
        return dict(center_mm=[0, y, 2], expected_radius_mm=radius)

    source = dict(native_sha256="a"*64, step_sha256="b"*64, configuration="A", normal=[0, 0, 1])
    old = FaceProbe(**source, samples=[sample(i) for i in range(4)])
    result = compare(old, [[3, 0, 2], [3.05, 1, 2], None, [3, 3, 2]], .1)
    evidence = ProbeReadback(ok=True, **result)
    current = FaceProbe(**source, samples=[sample(1), sample(0), sample(2), sample(3, 4), sample(5)])
    delta = probe_delta(current, old, evidence, .01)
    assert delta["history_verified"] and not delta["live_file_checked"]
    assert [s["center_mm"][1] for s in delta["reused"]] == [0]
    assert [s.center_mm[1] for s in FaceProbe(**delta["measure"]).samples] == [1, 2, 3, 5]
    subset = FaceProbe(**source, samples=[sample(1), sample(0)])
    assert probe_delta(subset, old, evidence, .1)["measure"] is None
    for change in (dict(configuration="B"), dict(normal=[0, 0, -1]), dict(native_sha256="f"*64),
                   dict(step_sha256="e"*64)):
        different = FaceProbe(**{**source, **change}, samples=[sample(0)])
        assert not probe_delta(different, old, evidence, .1)["reused"]
    evidence.samples[0].nearest_mm = (1., 0., 2.)
    assert not probe_delta(subset, old, evidence, .1)["reused"]
    evidence.samples.pop()
    assert not probe_delta(subset, old, evidence, .1)["history_verified"]


def test_sw_plane_axis_is_independent_of_plane_origin():
    from cadmcp.adapters.solidworks.face_probe import _hits

    probe = FaceProbe(native_sha256="a"*64, step_sha256="b"*64, configuration="A",
                      normal=[0, 1, 0], samples=[dict(center_mm=[0, 6.5, 4], expected_radius_mm=3)])
    plane = SimpleNamespace(IsPlane=lambda: True, PlaneParams=(0, -1, 0, .024, .0065, -.2))
    edge = SimpleNamespace(GetClosestPointOn=lambda *args: (.003, .0065, .004, .45))
    face = SimpleNamespace(GetSurface=lambda: plane, GetClosestPointOn=lambda *args: args,
                           GetEdges=lambda: [edge])
    body = SimpleNamespace(GetFaces=lambda: [face])
    ex = SimpleNamespace(_qi=lambda obj, name: obj, _k=lambda *args: 0,
                         model=SimpleNamespace(GetBodies2=lambda *args: [body]))
    assert _hits(ex, probe) == [[3., 6.5, 4.]]
    plane.PlaneParams = (0, 1, 0, .024, .007, -.2)
    assert _hits(ex, probe) == [None]


def test_probe_inverts_sw_pose_once_and_measures_in_part_coordinates():
    variant = SimpleNamespace(sha256="a"*64,
                              transform=[0, -1, 0, 0, 0, -1, 1, 0, 0, .02, .01, .004, 1, 0, 0, 0])
    source = SimpleNamespace(native_sha256="b"*64, configuration="A")
    c = dict(registered_point_mm=[25, 9, 2], point_mm=[-25, 11, 2], radius_mm=3.)
    probe = plan_probe(variant, source, [c, c])
    assert probe.normal == (0., -1., 0.)
    assert len(probe.samples) == 1 and probe.samples[0].center_mm == (1., 2., 5.)
    assert compare(probe, [[4, 2, 5]], 0.)["matched"]
    assert not compare(probe, [[4.1, 2, 5]], .01)["matched"]
    assert not compare(probe, [None], .1)["matched"]
    with pytest.raises(ValueError, match="outside probe plane"):
        compare(probe, [[1, 5, 5]], .01)
    with pytest.raises(ValueError, match="conflicting"):
        plan_probe(variant, source, [c, dict(c, radius_mm=4)])
    for change in (dict(normal=[0, 2, 0]), dict(samples=probe.samples*2)):
        with pytest.raises(ValidationError):
            FaceProbe(**{**probe.model_dump(), **change})


def test_native_probe_stale_before_and_after_measurement(tmp_path):
    path = tmp_path / "part.SLDPRT"
    path.write_bytes(b"part")
    probe = FaceProbe(native_sha256=_sha256(path), step_sha256="c"*64, configuration="A",
                      normal=[0, 0, 1], samples=[dict(center_mm=[0, 0, 2], expected_radius_mm=3)])
    service = CadService.__new__(CadService)
    service._session = lambda: SimpleNamespace(target_id="sw", work=tmp_path)
    adapter = SimpleNamespace(measure_face_clearance=lambda *_: [[3, 0, 2]])
    service.targets = {"sw": Target("sw", adapter)}
    assert service.measure_face_clearance(path.name, probe, .01)["matched"]
    with pytest.raises(CadError):
        service.measure_face_clearance("../outside.SLDPRT", probe, .01)

    def change(file, request):
        file.write_bytes(b"edited")
        return [[3, 0, 2]]

    adapter.measure_face_clearance = change
    with pytest.raises(CadError, match="changed"):
        service.measure_face_clearance(path.name, probe, .01)
    adapter.measure_face_clearance = lambda *_: pytest.fail("must check digest first")
    with pytest.raises(CadError, match="does not match"):
        service.measure_face_clearance(path.name, probe, .01)
