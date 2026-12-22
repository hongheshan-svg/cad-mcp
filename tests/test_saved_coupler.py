"""Synthetic double-hex samples and a saved-display transport fixture."""
import hashlib
import math
import struct
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.saved_faces import saved_face_samples
from cadmcp.fork_joint import axial_fit
from cadmcp.learn.coupler_profile import coupler_profile
from test_fork_joint import fork, shoulders
from test_saved_poses import _archive


def _samples():
    directions = [(math.cos(i*math.pi/12), math.sin(i*math.pi/12)) for i in range(24)]
    neck = [(7.25*u, 7.25*v, z) for z in (-4.6, 8) for u, v in directions]
    yield neck, [(u, v, 0.) for u, v in directions]*2
    for z, end, sign in [(-4.6, -9.6, 1), (8, 10.4, -1)]:
        pts = [(r*u, r*v, z) for r in (7.25, 11) for u, v in directions]
        yield pts, [(0, 0, sign)]*len(pts)
        for u, v in directions[::4]:
            flat = [(11*u-t*v, 11*v+t*u, a) for a in (z, end) for t in (-11/math.sqrt(3), 11/math.sqrt(3))]
            yield flat, [(u, v, 0)]*len(flat)


def _encode(faces):
    def block(points, factor):
        return struct.pack("<4I", 12, 100, 2, len(points))+b"".join(
            struct.pack("<3f", *(x*factor for x in point)) for point in points)

    return b"".join(block(pts, .001)+block(ns, 1.) for pts, ns in faces)


def test_read_samples_and_compare_each_dimension_in_the_correct_direction():
    faces = saved_face_samples(_archive(_encode(_samples())))
    q = fork(neck_diameter_mm=13.5, shoulders=shoulders())
    r = coupler_profile(faces, q)
    assert not r["native_geometry_verified"] and not r["production_release"]
    assert r["trial"]["window_mm"] == [-4.6, 8]
    assert r["trial"]["neck_diameter_mm"] == 14.5
    assert r["trial"]["upper"] == dict(thickness_mm=2.4, diameter_mm=25.404, land_diameter_mm=22)
    assert r["trial"]["lower"]["thickness_mm"] == 5
    assert r["underestimated_risks"] == ["neck_diameter_mm", "window_mm", "lower.diameter_mm",
                                        "lower.thickness_mm", "upper.diameter_mm", "upper.thickness_mm"]
    band = dict(diameter_mm=26, thickness_mm=5.5, land_diameter_mm=22)
    q = fork(neck_diameter_mm=14.7, window_mm=(-4.4, 7.7),
             shoulders=shoulders(lower=band, upper=band | dict(land_diameter_mm=23)))
    assert coupler_profile(faces, q)["underestimated_risks"] == ["upper.land_diameter_mm"]


def test_reject_damaged_or_ambiguous_cache():
    faces = list(_samples())
    raw = _encode(faces)
    for sample in (raw[:-1], raw[:17], raw[:12]+struct.pack("<I", 999999)+raw[16:],
                   raw[:16]+struct.pack("<f", math.nan)+raw[20:]):
        with pytest.raises(ValueError):
            saved_face_samples(_archive(sample))
    for group in [faces[:-1], faces[1:], faces+faces[:1], faces+faces[1:2],
                  faces+[([(8., 0., 1.)]*3, [(1., 0., 0.)]*3)]]:
        with pytest.raises(ValueError):
            coupler_profile(group)
    faces[1][0].pop()
    with pytest.raises(ValueError):
        saved_face_samples(_archive(_encode(faces)))


def test_independent_joint_sensitivity_never_changes_the_fixed_fork_result():
    q = fork(window_mm=(-4.6, 8.))
    r = axial_fit(q, (-5.9, 5.9), None, 1e-5)
    assert not r["fits"]
    s = r["datum_sensitivity"]
    assert not s["adjustability_verified"]
    assert s["joint_shift_open_mm"] == pytest.approx([-2.04999, -1.35001])
    assert s["centered_shift_mm"] == pytest.approx(-1.7)
    assert "datum_sensitivity" not in axial_fit(q, (-6.4, 6.4), None, 1e-5)


def test_gateway_digest_identity_and_extension(tmp_path, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.policy import Policy

    model = tmp_path/"part.SLDPRT"
    data = _archive(_encode(_samples()))
    model.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    policy = Policy.load(None, str(tmp_path))
    monkeypatch.setattr(server, "_svc", SimpleNamespace(policy=policy))
    run = server.cad_inspect_saved_coupler
    assert run(str(model), digest)["ok"]
    assert not run(str(model), "0"*64)["ok"]
    assert not run(str(model.with_suffix(".SLDASM")), digest)["ok"]
    q = fork(identity=dict(source_sha256="1"*64, order_code="a", file_code="a", model_codes=["b"]))
    assert not run(str(model), digest, q)["ok"]
    model.write_bytes(b"missing")
    assert not run(str(model), hashlib.sha256(b"missing").hexdigest())["ok"]


def test_channel_requires_bound_evidence_and_stops_before_building_stale_gauge():
    from cadmcp.channel_plate import BackingNeighbor, _coupler_checks
    from cadmcp.ir.assembly_resolve import translate

    kwargs = dict(instance="fork", configuration="A", step="part.step", sha256="a"*64,
                  backing_from_part_mm=translate(0, 0, 0), min_seat_gap_mm=.2, saved_coupler="joint.sldprt")
    with pytest.raises(ValueError, match="identity"):
        BackingNeighbor(**kwargs, fork_joint=fork())
    identity = dict(source_sha256="b"*64, order_code="A", file_code="A", model_codes=["B"])
    n = BackingNeighbor(**kwargs, fork_joint=fork(identity=identity))

    def inspect(path, digest, joint):
        assert path == "joint.sldprt" and digest == "b"*64
        return dict(source_sha256=digest, **coupler_profile(list(_samples()), joint))

    with pytest.raises(ValueError, match="verified inspection"):
        _coupler_checks([n], None)
    with pytest.raises(ValueError, match="window_mm"):
        _coupler_checks([n], inspect)
    with pytest.raises(ValueError, match="source changed"):
        _coupler_checks([n], lambda *args: dict(source_sha256="a"*64))
    band = dict(diameter_mm=26, thickness_mm=5.5, land_diameter_mm=21)
    q = fork(window_mm=(-4.6, 8), shoulders=shoulders(lower=band, upper=band), identity=identity)
    record = _coupler_checks([BackingNeighbor(**kwargs, fork_joint=q)], inspect)["Neighbor1"]
    assert not record["underestimated_risks"]
    assert "conflicting_joint_codes" in record["identity"]["issues"]
