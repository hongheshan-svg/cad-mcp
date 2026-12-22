from types import SimpleNamespace

import pytest

from cadmcp.errors import CadError
from cadmcp.gateway.checked_build import build_checked
from cadmcp.learn import assembly_contacts
from test_checked_workspace import setup_batch

pytest.importorskip("OCP")


@pytest.mark.parametrize("distance,status", [(6., "overlap"), (9.995, "overlap"),
                                              (10., "contact_review"), (10.1, "box_separated")])
def test_step_screen_includes_thin_overlap_and_touch(svc, tmp_path, monkeypatch, distance, status):
    request, calls, _ = setup_batch(svc, tmp_path, monkeypatch)
    step = request.steps[0]
    step.spec.components[1].place.offset = (distance, 0., 0.)
    row = build_checked(svc, request)["steps"][0]
    report = row["workspace_contacts"]
    assert report["complete"] and report["counts"] == {status: 1}
    assert not report["clearance_verified"] and not calls
    assert report["no_overlap_detected"] == (status != "overlap")
    if status == "overlap":
        pair, = report["pairs"]
        assert pair["overlap_mm3"] == pytest.approx((10-distance)*20)
        assert pair["a001"] == (distance == 6.)
        if distance == 6.:
            assert row["planned_warnings"][0]["target"] == "A~B"
        request.dry_run = False
        step.require_no_penetration = True
        with pytest.raises(CadError) as caught:
            build_checked(svc, request)
        assert caught.value.details["phase"] == "preflight"
        assert not calls and not svc._models()


def test_numerical_failure_does_not_approve_a_pair(svc, tmp_path, monkeypatch):
    request, calls, _ = setup_batch(svc, tmp_path, monkeypatch)
    step = request.steps[0]
    step.spec.components[1].place.offset = (1., 0., 0.)

    def fail(*args):
        raise ValueError("inconsistent solids")

    monkeypatch.setattr(assembly_contacts, "_overlap", fail)
    report = build_checked(svc, request)["steps"][0]["workspace_contacts"]
    assert not report["complete"] and not report["no_overlap_detected"]
    assert report["pairs"][0]["reason"] == "inconsistent solids"
    step.require_no_penetration = True
    with pytest.raises(CadError, match="incomplete"):
        build_checked(svc, request)
    assert not calls


def test_unchecked_sources_and_exhausted_budget_do_not_clear():
    def entry(key):
        return SimpleNamespace(id=key, source=SimpleNamespace(source=key))

    items = [entry(k) for k in "ABC"]
    report = assembly_contacts.inspect_contacts(items, {"A", "B"}, [{"rule": "A001", "target": "A~B"}],
                                               None, budget=0)
    assert report["total_pairs"] == 3 and report["outside_scope"] == 2
    assert report["counts"] == {"budget_exhausted": 1}
    assert not report["complete"] and not report["no_overlap_detected"]
