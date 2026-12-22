import pytest

from cadmcp.learn.stack_fit import StackStudy, _register, _screen, _pose, _points, fit_stack


def study():
    return StackStudy(kind="stack_fit", pilot_mm=5, clearance_mm=6.6, window_mm=30, parts=[
        dict(id=key, file=key+".step", sha256="a"*64, role=role)
        for key, role in zip("ABCDX", ["support", "support", "plate", "plate", "bridge"])])


def test_registration_uses_both_patterns_without_reusing_a_plate():
    square = [(x, y) for x in (-2, 2) for y in (-2, 2)]
    supports = {"A": (square, 10), "B": ([(x+50, y) for x, y in square], 10)}
    plates = {"C": (square, [(1, 0), (9, 0)], 0, 2),
              "D": (square, [(-6, 0), (2, 0)], 0, 2)}
    bridges = {"X": ([(1, 0), (9, 0), (44, 0), (52, 0)], 0)}
    options = _register(supports, plates, bridges)["X"]
    assert len(options) == 4
    assert {tuple(o["plates"]) for o in options} == {("C", "D"), ("D", "C")}
    assert all(o["poses"]["X"][2][-1] == 12 for o in options)
    bridges["X"][0][-1] = (52.1, 0)
    assert not _register(supports, plates, bridges)["X"]
    bridges["X"][0][-1] = (52, 0)
    supports["B"] = (supports["B"][0], 10.1)
    assert not _register(supports, plates, bridges)["X"]


def test_outward_growth_is_in_local_coordinates():
    parts = study().parts[2:4]
    bounds = {p.id: ((-5, -10, 0), (5, 10, 2)) for p in parts}
    poses = {"C": _pose(1, (0, 0), (0, 0), 0), "D": _pose(0, (0, 0), (16, 0), 0)}
    for size, status in [(0, "separated"), (1, "contact_band"), (2, "possible_overlap")]:
        parts[0].growth_mm = (0., 0., size, 0.)
        row, = _screen(parts, bounds, poses)
        assert row["gap_before_mm"] == 1 and row["after"] == status
    parts[0].growth_mm = (0., 0., 0., 2.)
    assert _screen(parts, bounds, poses)[0]["gap_after_mm"] == 1


def test_reject_unapproved_files_and_invalid_studies(tmp_path):
    model = study()
    with pytest.raises(ValueError, match="unapproved"):
        fit_stack(tmp_path, model, set())
    for change in [dict(file="../x.step"), dict(id="B"), dict(growth_mm=[0, 0, 1, 0]),
                   dict(role="plate"), dict(growth_mm=[0, -1, 0, 0])]:
        data = model.model_dump()
        data["parts"][0].update(change)
        with pytest.raises(ValueError):
            StackStudy.model_validate(data)


def test_blind_hole_direction_and_wall_length_required():
    rim = ((2, 4, 6), (0, 0, 1), 2.5)
    wall = dict(pilot=dict(inward=(0, 0, -1)), length_mm=4)
    geometry = ([rim], [wall])
    assert _points(geometry, 5, 6, blind=True) == [(2, 4)]
    assert not _points(geometry, 5, 6, span=5)
    wall["pilot"]["inward"] = (0, 0, 1)
    assert not _points(geometry, 5, 6, blind=True)


def test_stack_worker_obeys_manifest_policy_and_checks_every_digest(tmp_path, monkeypatch):
    from test_step_review_mcp import _scene, _sha, _call
    from cadmcp.gateway import step_review

    svc, manifest, _ = _scene(tmp_path, monkeypatch)
    model = study()
    for member in model.parts:
        path = manifest.parent / member.file
        path.write_bytes(member.id.encode())
        member.sha256 = _sha(path)
    manifest.write_text(model.model_dump_json(), "utf8")
    monkeypatch.setattr(step_review.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected worker"))
    assert _call(manifest)["error"]["code"] == "POLICY_DENIED"
    svc.policy.read_allow.append(manifest.parent)
    path.write_bytes(b"changed")
    assert _call(manifest)["error"]["code"] == "CHECKS_NOT_PASSED"
